"""Offline drift checks for the optional remote EC2 CDK stack."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("aws_cdk")
from aws_cdk import App, assertions

SAMPLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SAMPLE / "cdk"))
from cao_box_stack import CaoBoxStack  # noqa: E402


@pytest.fixture
def template():
    return assertions.Template.from_stack(
        CaoBoxStack(App(analytics_reporting=False), "CaoBox")
    ).to_json()


def test_no_bootstrap_roles_or_metadata(tmp_path):
    subprocess.run(
        [sys.executable, str(SAMPLE / "cdk" / "app.py")],
        check=True,
        env={
            **os.environ,
            "CDK_OUTDIR": str(tmp_path),
            "CDK_CONTEXT_JSON": json.dumps({"aws:cdk:version-reporting": True}),
        },
    )
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    properties = manifest["artifacts"]["CaoBox"]["properties"]
    assert "assumeRoleArn" not in properties
    assert "cloudFormationExecutionRoleArn" not in properties
    assert "cdk-hnb659fds" not in json.dumps(manifest)
    deployed = json.loads((tmp_path / properties["templateFile"]).read_text())
    assert "CDKMetadata" not in deployed["Resources"]
    assert len(deployed["Resources"]) == 10


def test_only_documented_resource_types_and_counts(template):
    expected = {
        "BoxRole": "AWS::IAM::Role",
        "BackupRolePolicy": "AWS::IAM::Policy",
        "BoxProfile": "AWS::IAM::InstanceProfile",
        "BoxSecurityGroup": "AWS::EC2::SecurityGroup",
        "BoxInstance": "AWS::EC2::Instance",
        "DataVolume": "AWS::EC2::Volume",
        "DataAttachment": "AWS::EC2::VolumeAttachment",
        "BackupKey": "AWS::KMS::Key",
        "BackupBucket": "AWS::S3::Bucket",
        "BackupBucketPolicy": "AWS::S3::BucketPolicy",
    }
    assert {name: resource["Type"] for name, resource in template["Resources"].items()} == expected
    assert len(template["Resources"]["BoxRole"]["Properties"]["Policies"]) == 1
    assert "ManagedPolicyArns" not in template["Resources"]["BoxRole"]["Properties"]


def test_no_ingress_and_strict_metadata(template):
    resources = template["Resources"]
    assert "SecurityGroupIngress" not in resources["BoxSecurityGroup"]["Properties"]
    assert resources["BoxSecurityGroup"]["Properties"]["SecurityGroupEgress"] == [
        {
            "CidrIp": "0.0.0.0/0",
            "Description": "Allow all outbound traffic by default",
            "IpProtocol": "-1",
        }
    ]
    assert not any(
        resource["Type"] == "AWS::EC2::SecurityGroupIngress" for resource in resources.values()
    )
    assert resources["BoxInstance"]["Properties"]["MetadataOptions"] == {
        "HttpTokens": "required",
        "HttpPutResponseHopLimit": 1,
        "HttpEndpoint": "enabled",
    }
    assert "UserData" not in resources["BoxInstance"]["Properties"]
    assert "KeyName" not in resources["BoxInstance"]["Properties"]
    assert "NetworkInterfaces" not in resources["BoxInstance"]["Properties"]


def test_ami_is_pinned_across_stack_updates(template):
    assert template["Parameters"]["ImageId"]["Type"] == "AWS::EC2::Image::Id"
    assert "Default" not in template["Parameters"]["ImageId"]
    assert template["Resources"]["BoxInstance"]["Properties"]["ImageId"] == {"Ref": "ImageId"}


def test_arn_parameters_reject_wildcards(template):
    account_id = "123456" * 2
    assert template["Parameters"]["InferenceProfileArns"]["AllowedPattern"] == (
        r"^arn:aws[a-z-]*:bedrock:[a-z0-9-]+:\d+:inference-profile/[A-Za-z0-9.:-]+$"
    )
    assert template["Parameters"]["FoundationModelArns"]["AllowedPattern"] == (
        r"^arn:aws[a-z-]*:bedrock:[a-z0-9-]*::foundation-model/[A-Za-z0-9.:-]+$"
    )
    for parameter, valid_arn, wildcard_arn in (
        (
            "InferenceProfileArns",
            f"arn:aws:bedrock:ap-southeast-2:{account_id}:inference-profile/au.anthropic.claude-3",
            f"arn:aws:bedrock:ap-southeast-2:{account_id}:inference-profile/*",
        ),
        (
            "FoundationModelArns",
            "arn:aws:bedrock:ap-southeast-2::foundation-model/anthropic.claude-3",
            "arn:aws:bedrock:ap-southeast-2::foundation-model/*",
        ),
    ):
        pattern = template["Parameters"][parameter]["AllowedPattern"]
        assert re.fullmatch(pattern, valid_arn)
        assert re.fullmatch(pattern, wildcard_arn) is None


def test_parameter_rules_and_volume_sizes(template):
    assert template["Rules"]["RequireBackupBucket"] == {
        "RuleCondition": {"Fn::Equals": [{"Ref": "EnableBackups"}, "true"]},
        "Assertions": [
            {
                "Assert": {"Fn::Not": [{"Fn::Equals": [{"Ref": "BackupBucketName"}, ""]}]},
                "AssertDescription": "Supply BackupBucketName when backups are enabled.",
            }
        ],
    }
    assert template["Parameters"]["InstanceType"]["AllowedValues"] == [
        "m8g.4xlarge",
        "m7g.4xlarge",
        "c8g.4xlarge",
        "r8g.4xlarge",
    ]
    resources = template["Resources"]
    assert resources["DataVolume"]["Properties"]["Size"] == {"Ref": "DataVolumeGiB"}
    assert "AvailabilityZone" not in resources["BoxInstance"]["Properties"]
    root = resources["BoxInstance"]["Properties"]["BlockDeviceMappings"]
    assert root[0]["Ebs"]["VolumeSize"] == {"Ref": "RootVolumeGiB"}


def test_instance_role_trust_is_ec2_only(template):
    assert template["Resources"]["BoxRole"]["Properties"]["AssumeRolePolicyDocument"] == {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Action": "sts:AssumeRole",
                "Effect": "Allow",
                "Principal": {"Service": "ec2.amazonaws.com"},
            }
        ],
    }


def test_backup_key_policy_and_rotation(template):
    key = template["Resources"]["BackupKey"]["Properties"]
    assert key["EnableKeyRotation"] is True
    assert key["KeyPolicy"] == {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "EnableAccountIamPolicies",
                "Action": "kms:*",
                "Effect": "Allow",
                "Principal": {
                    "AWS": {
                        "Fn::Join": [
                            "",
                            [
                                "arn:",
                                {"Ref": "AWS::Partition"},
                                ":iam::",
                                {"Ref": "AWS::AccountId"},
                                ":root",
                            ],
                        ]
                    }
                },
                "Resource": "*",
            }
        ],
    }


def test_encrypted_volumes_and_retention(template):
    resources = template["Resources"]
    root = resources["BoxInstance"]["Properties"]["BlockDeviceMappings"]
    assert root[0]["Ebs"]["Encrypted"] is True
    assert root[0]["Ebs"]["VolumeType"] == "gp3"
    data = resources["DataVolume"]
    assert data["Properties"]["Encrypted"] is True
    assert data["Properties"]["VolumeType"] == "gp3"
    assert data["DeletionPolicy"] == data["UpdateReplacePolicy"] == "Retain"
    assert resources["DataAttachment"]["Properties"] == {
        "Device": "/dev/sdf",
        "InstanceId": {"Ref": "BoxInstance"},
        "VolumeId": {"Ref": "DataVolume"},
    }
    assert template["Outputs"]["DataVolumeId"]["Value"] == {"Ref": "DataVolume"}
    assert not any(mapping["DeviceName"] == "/dev/sdf" for mapping in root)


def test_role_actions_and_resources_match_documented_policy(template):
    example = json.loads((SAMPLE / "iam" / "instance-role-policy.json.example").read_text())
    resources = template["Resources"]
    actual = list(resources["BoxRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"])
    backup = resources["BackupRolePolicy"]
    assert backup["Condition"] == "BackupsEnabled"
    actual += backup["Properties"]["PolicyDocument"]["Statement"]
    expected = {statement["Sid"]: statement for statement in example["Statement"]}
    assert {statement["Sid"] for statement in actual} == set(expected)
    for statement in actual:
        source = expected[statement["Sid"]]
        assert statement["Effect"] == source["Effect"] == "Allow"
        assert set(statement["Action"]) == set(source["Action"])
        assert (statement["Resource"] == "*") == (source["Resource"] == "*")
        if statement["Sid"] == "InvokeModelsOnlyThroughThoseProfiles":
            assert statement["Condition"]["StringLike"]["bedrock:InferenceProfileArn"] == {
                "Ref": "InferenceProfileArns"
            }
        if statement["Sid"] == "WriteAndReadBackupsOnly":
            assert statement["Resource"] == {
                "Fn::Sub": "arn:${AWS::Partition}:s3:::${BackupBucketName}/cao-box/*"
            }
        if statement["Sid"] == "BackupKey":
            assert statement["Resource"] == {"Fn::GetAtt": ["BackupKey", "Arn"]}


def test_backup_protections(template):
    resources = template["Resources"]
    assert template["Conditions"]["BackupsEnabled"] == {
        "Fn::Equals": [{"Ref": "EnableBackups"}, "true"]
    }
    for name in ("BackupKey", "BackupBucket", "BackupBucketPolicy", "BackupRolePolicy"):
        assert resources[name]["Condition"] == "BackupsEnabled"
    for name in ("BackupKey", "BackupBucket"):
        assert (
            resources[name]["DeletionPolicy"] == resources[name]["UpdateReplacePolicy"] == "Retain"
        )
    bucket = resources["BackupBucket"]["Properties"]
    assert bucket["VersioningConfiguration"]["Status"] == "Enabled"
    assert all(bucket["PublicAccessBlockConfiguration"].values())
    encryption = bucket["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]
    assert encryption["ServerSideEncryptionByDefault"] == {
        "SSEAlgorithm": "aws:kms",
        "KMSMasterKeyID": {"Fn::GetAtt": ["BackupKey", "Arn"]},
    }
    example = json.loads((SAMPLE / "iam" / "backup-bucket-policy.json.example").read_text())
    statements = resources["BackupBucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]
    assert {entry["Sid"] for entry in statements} == {
        entry["Sid"] for entry in example["Statement"]
    }
    assert {
        entry["Sid"]: (entry["Effect"], entry["Principal"], entry["Action"], entry["Condition"])
        for entry in statements
    } == {
        "DenyPlainHttp": ("Deny", "*", "s3:*", {"Bool": {"aws:SecureTransport": "false"}}),
        "DenyPutsWithoutTheBackupKey": (
            "Deny",
            "*",
            "s3:PutObject",
            {
                "StringNotEqualsIfExists": {
                    "s3:x-amz-server-side-encryption-aws-kms-key-id": {
                        "Fn::GetAtt": ["BackupKey", "Arn"]
                    }
                }
            },
        ),
        "DenyPutsWithoutKms": (
            "Deny",
            "*",
            "s3:PutObject",
            {"StringNotEquals": {"s3:x-amz-server-side-encryption": "aws:kms"}},
        ),
    }
    assert statements[0]["Resource"] == [
        {"Fn::GetAtt": ["BackupBucket", "Arn"]},
        {"Fn::Sub": "${BackupBucket.Arn}/*"},
    ]
    assert all(
        entry["Resource"] == {"Fn::Sub": "${BackupBucket.Arn}/*"} for entry in statements[1:]
    )


def test_no_fixed_aws_identity(template):
    text = json.dumps(template)
    assert not re.search(r"(?<![0-9])[0-9]{12}(?![0-9])", text)
    assert not re.search(r"arn:aws(?:-\w+)?:", text)
    assert not re.search(r"\b(?:ap|eu|us|sa|ca|af|me|il)-[a-z]+-\d\b", text)
    assert "AWS::AccountId" in text
    assert "AWS::Partition" in text
