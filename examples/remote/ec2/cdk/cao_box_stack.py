"""Optional, offline-synthesizable infrastructure for the remote EC2 sample."""

from aws_cdk import (
    BootstraplessSynthesizer,
    CfnCondition,
    CfnOutput,
    CfnParameter,
    CfnRule,
    CfnRuleAssertion,
    Fn,
    RemovalPolicy,
    Stack,
)
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_s3 as s3
from constructs import Construct


class CaoBoxStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs: object) -> None:
        super().__init__(scope, construct_id, synthesizer=BootstraplessSynthesizer(), **kwargs)

        vpc = CfnParameter(self, "VpcId", type="AWS::EC2::VPC::Id")
        subnet = CfnParameter(self, "SubnetId", type="AWS::EC2::Subnet::Id")
        instance_type = CfnParameter(
            self,
            "InstanceType",
            default="m8g.4xlarge",
            allowed_values=["m8g.4xlarge", "m7g.4xlarge", "c8g.4xlarge", "r8g.4xlarge"],
        )
        image = CfnParameter(
            self,
            "ImageId",
            type="AWS::SSM::Parameter::Value<AWS::EC2::Image::Id>",
            default="/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id",
        )
        root_size = CfnParameter(self, "RootVolumeGiB", type="Number", default=50, min_value=1)
        data_size = CfnParameter(self, "DataVolumeGiB", type="Number", default=200, min_value=1)
        profiles = CfnParameter(self, "InferenceProfileArns", type="CommaDelimitedList")
        models = CfnParameter(self, "FoundationModelArns", type="CommaDelimitedList")
        backups = CfnParameter(
            self, "EnableBackups", default="false", allowed_values=["true", "false"]
        )
        bucket_name = CfnParameter(self, "BackupBucketName", default="")
        enabled = CfnCondition(
            self, "BackupsEnabled", expression=Fn.condition_equals(backups.value_as_string, "true")
        )
        CfnRule(
            self,
            "RequireBackupBucket",
            rule_condition=Fn.condition_equals(backups.value_as_string, "true"),
            assertions=[
                CfnRuleAssertion(
                    assert_=Fn.condition_not(Fn.condition_equals(bucket_name.value_as_string, "")),
                    assert_description="Supply BackupBucketName when backups are enabled.",
                )
            ],
        )

        invoke = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
        role = iam.CfnRole(
            self,
            "BoxRole",
            assume_role_policy_document={
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"Service": "ec2.amazonaws.com"},
                        "Action": "sts:AssumeRole",
                    }
                ],
            },
            policies=[
                iam.CfnRole.PolicyProperty(
                    policy_name="cao-box",
                    policy_document={
                        "Version": "2012-10-17",
                        "Statement": [
                            {
                                "Sid": "SessionManagerOnly",
                                "Effect": "Allow",
                                "Action": [
                                    "ssm:UpdateInstanceInformation",
                                    "ssmmessages:*",
                                    "ec2messages:*",
                                ],
                                "Resource": "*",
                            },
                            {
                                "Sid": "InvokeNamedProfiles",
                                "Effect": "Allow",
                                "Action": invoke,
                                "Resource": profiles.value_as_list,
                            },
                            {
                                "Sid": "InvokeModelsOnlyThroughThoseProfiles",
                                "Effect": "Allow",
                                "Action": invoke,
                                "Resource": models.value_as_list,
                                "Condition": {
                                    "StringLike": {
                                        "bedrock:InferenceProfileArn": profiles.value_as_list,
                                    }
                                },
                            },
                        ],
                    },
                )
            ],
        )
        key = kms.CfnKey(
            self,
            "BackupKey",
            description="CAO box backups",
            enable_key_rotation=True,
            key_policy={
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Sid": "EnableAccountIamPolicies",
                        "Effect": "Allow",
                        "Principal": {
                            "AWS": Fn.sub("arn:${AWS::Partition}:iam::${AWS::AccountId}:root")
                        },
                        "Action": "kms:*",
                        "Resource": "*",
                    }
                ],
            },
        )
        key.cfn_options.condition = enabled
        key.apply_removal_policy(RemovalPolicy.RETAIN)
        bucket = s3.CfnBucket(
            self,
            "BackupBucket",
            bucket_name=bucket_name.value_as_string,
            public_access_block_configuration=s3.CfnBucket.PublicAccessBlockConfigurationProperty(
                block_public_acls=True,
                ignore_public_acls=True,
                block_public_policy=True,
                restrict_public_buckets=True,
            ),
            versioning_configuration=s3.CfnBucket.VersioningConfigurationProperty(status="Enabled"),
            bucket_encryption=s3.CfnBucket.BucketEncryptionProperty(
                server_side_encryption_configuration=[
                    s3.CfnBucket.ServerSideEncryptionRuleProperty(
                        server_side_encryption_by_default=s3.CfnBucket.ServerSideEncryptionByDefaultProperty(
                            sse_algorithm="aws:kms",
                            kms_master_key_id=key.attr_arn,
                        )
                    )
                ]
            ),
        )
        bucket.cfn_options.condition = enabled
        bucket.apply_removal_policy(RemovalPolicy.RETAIN)
        object_arn = Fn.sub("${BackupBucket.Arn}/*")
        bucket_policy = s3.CfnBucketPolicy(
            self,
            "BackupBucketPolicy",
            bucket=bucket.ref,
            policy_document={
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Sid": "DenyPlainHttp",
                        "Effect": "Deny",
                        "Principal": "*",
                        "Action": "s3:*",
                        "Resource": [bucket.attr_arn, object_arn],
                        "Condition": {
                            "Bool": {
                                "aws:SecureTransport": "false",
                            }
                        },
                    },
                    {
                        "Sid": "DenyPutsWithoutTheBackupKey",
                        "Effect": "Deny",
                        "Principal": "*",
                        "Action": "s3:PutObject",
                        "Resource": object_arn,
                        "Condition": {
                            "StringNotEqualsIfExists": {
                                "s3:x-amz-server-side-encryption-aws-kms-key-id": key.attr_arn
                            },
                        },
                    },
                    {
                        "Sid": "DenyPutsWithoutKms",
                        "Effect": "Deny",
                        "Principal": "*",
                        "Action": "s3:PutObject",
                        "Resource": object_arn,
                        "Condition": {
                            "StringNotEquals": {"s3:x-amz-server-side-encryption": "aws:kms"},
                        },
                    },
                ],
            },
        )
        bucket_policy.cfn_options.condition = enabled
        backup_role_policy = iam.CfnPolicy(
            self,
            "BackupRolePolicy",
            policy_name="cao-box-backup",
            roles=[role.ref],
            policy_document={
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Sid": "WriteAndReadBackupsOnly",
                        "Effect": "Allow",
                        "Action": ["s3:PutObject", "s3:GetObject"],
                        "Resource": Fn.sub(
                            "arn:${AWS::Partition}:s3:::${BackupBucketName}/cao-box/*"
                        ),
                    },
                    {
                        "Sid": "BackupKey",
                        "Effect": "Allow",
                        "Action": ["kms:GenerateDataKey", "kms:Decrypt"],
                        "Resource": key.attr_arn,
                    },
                ],
            },
        )
        backup_role_policy.cfn_options.condition = enabled
        profile = iam.CfnInstanceProfile(self, "BoxProfile", roles=[role.ref])
        security_group = ec2.CfnSecurityGroup(
            self,
            "BoxSecurityGroup",
            group_description="CAO box: no inbound",
            vpc_id=vpc.value_as_string,
        )
        instance = ec2.CfnInstance(
            self,
            "BoxInstance",
            image_id=image.value_as_string,
            instance_type=instance_type.value_as_string,
            subnet_id=subnet.value_as_string,
            security_group_ids=[security_group.attr_group_id],
            iam_instance_profile=profile.ref,
            metadata_options=ec2.CfnInstance.MetadataOptionsProperty(
                http_tokens="required",
                http_put_response_hop_limit=1,
                http_endpoint="enabled",
            ),
            block_device_mappings=[
                ec2.CfnInstance.BlockDeviceMappingProperty(
                    device_name="/dev/sda1",
                    ebs=ec2.CfnInstance.EbsProperty(
                        volume_size=root_size.value_as_number,
                        volume_type="gp3",
                        encrypted=True,
                    ),
                )
            ],
            tags=[{"key": "Name", "value": "cao-box"}],
        )
        data_volume = ec2.CfnVolume(
            self,
            "DataVolume",
            availability_zone=instance.attr_availability_zone,
            size=data_size.value_as_number,
            volume_type="gp3",
            encrypted=True,
        )
        data_volume.apply_removal_policy(RemovalPolicy.RETAIN)
        ec2.CfnVolumeAttachment(
            self,
            "DataAttachment",
            device="/dev/sdf",
            instance_id=instance.ref,
            volume_id=data_volume.ref,
        )
        CfnOutput(self, "InstanceId", value=instance.ref)
        CfnOutput(self, "DataVolumeId", value=data_volume.ref)
        CfnOutput(self, "SecurityGroupId", value=security_group.attr_group_id)
        CfnOutput(self, "RoleName", value=role.ref)
        bucket_output = CfnOutput(self, "BackupBucketArn", value=bucket.attr_arn)
        bucket_output.condition = enabled
        key_output = CfnOutput(self, "BackupKeyArn", value=key.attr_arn)
        key_output.condition = enabled
