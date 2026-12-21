"""Template checks for the optional remote EC2 CDK stack, shared by two test files.

Each check takes a synthesized CloudFormation template as a plain dict and
imports nothing from aws_cdk, so the same checks run on:

- the committed snapshot, in test_cdk_snapshot.py, which needs no CDK and runs in CI;
- a live synth of the stack, in test_cdk.py, which needs the CDK venv.

test_cdk.py's drift test catches a change to cao_box_stack.py committed with
an old snapshot. CI's remote-ec2-cdk job runs it, with the pinned CDK, whenever
the sample changes, and fails if it skips; it also runs locally.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

SAMPLE = Path(__file__).resolve().parents[1]
SNAPSHOT = SAMPLE / "cdk" / "snapshot" / "CaoBox.template.json"
REGENERATE = "examples/deploy/ec2/cdk/.venv/bin/python examples/deploy/ec2/cdk/update_snapshot.py"


def load_snapshot() -> dict:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def check_no_bootstrap_or_metadata_in_template(template: dict) -> None:
    resources = template["Resources"]
    assert "CDKMetadata" not in resources
    assert len(resources) == 10
    assert "BootstrapVersion" not in template.get("Parameters", {})
    assert "CheckBootstrapVersion" not in template.get("Rules", {})
    text = json.dumps(template)
    assert "cdk-hnb659fds" not in text
    assert "aws:cdk:" not in text
    assert "aws:asset:" not in text


def check_only_documented_resource_types_and_counts(template: dict) -> None:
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


def check_no_ingress_and_strict_metadata(template: dict) -> None:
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


def check_ami_is_pinned_across_stack_updates(template: dict) -> None:
    assert template["Parameters"]["ImageId"]["Type"] == "AWS::EC2::Image::Id"
    assert "Default" not in template["Parameters"]["ImageId"]
    assert template["Resources"]["BoxInstance"]["Properties"]["ImageId"] == {"Ref": "ImageId"}


def check_arn_parameters_reject_wildcards(template: dict) -> None:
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


def check_parameter_rules_and_volume_sizes(template: dict) -> None:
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


def check_instance_role_trust_is_ec2_only(template: dict) -> None:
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


def check_backup_key_policy_and_rotation(template: dict) -> None:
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


def check_encrypted_volumes_and_retention(template: dict) -> None:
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


def check_role_actions_and_resources_match_documented_policy(template: dict) -> None:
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


def check_backup_protections(template: dict) -> None:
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


def check_no_fixed_aws_identity(template: dict) -> None:
    text = json.dumps(template)
    assert not re.search(r"(?<![0-9])[0-9]{12}(?![0-9])", text)
    assert not re.search(r"arn:aws(?:-\w+)?:", text)
    assert not re.search(r"\b(?:ap|eu|us|sa|ca|af|me|il)-[a-z]+-\d\b", text)
    assert "AWS::AccountId" in text
    assert "AWS::Partition" in text


CHECKS: tuple[Callable[[dict], None], ...] = (
    check_no_bootstrap_or_metadata_in_template,
    check_only_documented_resource_types_and_counts,
    check_no_ingress_and_strict_metadata,
    check_ami_is_pinned_across_stack_updates,
    check_arn_parameters_reject_wildcards,
    check_parameter_rules_and_volume_sizes,
    check_instance_role_trust_is_ec2_only,
    check_backup_key_policy_and_rotation,
    check_encrypted_volumes_and_retention,
    check_role_actions_and_resources_match_documented_policy,
    check_backup_protections,
    check_no_fixed_aws_identity,
)


def check_id(check: Callable[[dict], None]) -> str:
    return check.__name__.removeprefix("check_")
