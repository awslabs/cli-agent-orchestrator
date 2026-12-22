"""Optional, offline-synthesizable infrastructure for the remote EC2 sample."""

import jsii
from aws_cdk import (
    CfnCondition,
    CfnOutput,
    CfnParameter,
    CfnRule,
    CfnRuleAssertion,
    Fn,
    LegacyStackSynthesizer,
    RemovalPolicy,
    Size,
    Stack,
    Tags,
)
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_s3 as s3
from constructs import Construct


@jsii.implements(ec2.IMachineImage)
class ParameterImage:
    """Pass the unresolved CloudFormation AMI parameter through L2 without a lookup."""

    def __init__(self, image_id: str) -> None:
        self.image_id = image_id

    def get_image(self, scope: Construct) -> ec2.MachineImageConfig:
        return ec2.MachineImageConfig(
            image_id=self.image_id,
            os_type=ec2.OperatingSystemType.LINUX,
            user_data=ec2.UserData.for_linux(),
        )


class CaoBoxStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs: object) -> None:
        super().__init__(scope, construct_id, synthesizer=LegacyStackSynthesizer(), **kwargs)

        # Typed CloudFormation parameters keep the offline app independent of account lookups.
        vpc_id = CfnParameter(self, "VpcId", type="AWS::EC2::VPC::Id")
        subnet_id = CfnParameter(self, "SubnetId", type="AWS::EC2::Subnet::Id")
        instance_type = CfnParameter(
            self,
            "InstanceType",
            default="m8g.4xlarge",
            allowed_values=["m8g.4xlarge", "m7g.4xlarge", "c8g.4xlarge", "r8g.4xlarge"],
        )
        image = CfnParameter(
            self,
            "ImageId",
            type="AWS::EC2::Image::Id",
        )
        root_size = CfnParameter(self, "RootVolumeGiB", type="Number", default=50, min_value=1)
        data_size = CfnParameter(self, "DataVolumeGiB", type="Number", default=200, min_value=1)
        profiles = CfnParameter(
            self,
            "InferenceProfileArns",
            type="CommaDelimitedList",
            allowed_pattern=r"^arn:aws[a-z-]*:bedrock:[a-z0-9-]+:\d+:inference-profile/[A-Za-z0-9.:-]+$",
        )
        models = CfnParameter(
            self,
            "FoundationModelArns",
            type="CommaDelimitedList",
            allowed_pattern=r"^arn:aws[a-z-]*:bedrock:[a-z0-9-]*::foundation-model/[A-Za-z0-9.:-]+$",
        )
        backups = CfnParameter(
            self, "EnableBackups", default="false", allowed_values=["true", "false"]
        )
        bucket_name = CfnParameter(self, "BackupBucketName", default="")
        enabled = CfnCondition(
            self, "BackupsEnabled", expression=Fn.condition_equals(backups.value_as_string, "true")
        )
        # CDK has no L2 equivalent for this deploy-time cross-parameter assertion.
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
        role = iam.Role(
            self,
            "BoxRole",
            assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            inline_policies={
                "cao-box": iam.PolicyDocument(
                    statements=[
                        iam.PolicyStatement(
                            sid="SessionManagerOnly",
                            actions=[
                                "ssm:UpdateInstanceInformation",
                                "ssmmessages:*",
                                "ec2messages:*",
                            ],
                            resources=["*"],
                        ),
                        iam.PolicyStatement(
                            sid="InvokeNamedProfiles",
                            actions=invoke,
                            resources=profiles.value_as_list,
                        ),
                        iam.PolicyStatement(
                            sid="InvokeModelsOnlyThroughThoseProfiles",
                            actions=invoke,
                            resources=models.value_as_list,
                            conditions={
                                "StringLike": {
                                    "bedrock:InferenceProfileArn": profiles.value_as_list
                                }
                            },
                        ),
                    ]
                )
            },
        )
        # L2 hashes its child IDs; preserve the template IDs for drift checks and updates.
        role.node.default_child.override_logical_id("BoxRole")

        key = kms.Key(
            self,
            "BackupKey",
            description="CAO box backups",
            enable_key_rotation=True,
            policy=iam.PolicyDocument(
                statements=[
                    iam.PolicyStatement(
                        sid="EnableAccountIamPolicies",
                        actions=["kms:*"],
                        resources=["*"],
                        principals=[iam.AccountRootPrincipal()],
                    )
                ]
            ),
            removal_policy=RemovalPolicy.RETAIN,
        )
        key_resource = key.node.default_child
        key_resource.override_logical_id("BackupKey")
        # L2 resources do not expose the CloudFormation condition; only create backups on opt-in.
        key_resource.cfn_options.condition = enabled

        bucket = s3.Bucket(
            self,
            "BackupBucket",
            bucket_name=bucket_name.value_as_string,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            versioned=True,
            encryption=s3.BucketEncryption.KMS,
            encryption_key=key,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.RETAIN,
        )
        bucket_resource = bucket.node.default_child
        bucket_resource.override_logical_id("BackupBucket")
        # L2 buckets do not expose the CloudFormation condition; keep backup resources opt-in.
        bucket_resource.cfn_options.condition = enabled
        object_arn = Fn.sub("${BackupBucket.Arn}/*")
        bucket.add_to_resource_policy(
            iam.PolicyStatement(
                sid="DenyPutsWithoutTheBackupKey",
                effect=iam.Effect.DENY,
                principals=[iam.AnyPrincipal()],
                actions=["s3:PutObject"],
                resources=[object_arn],
                conditions={
                    "StringNotEqualsIfExists": {
                        "s3:x-amz-server-side-encryption-aws-kms-key-id": key.key_arn
                    }
                },
            )
        )
        bucket.add_to_resource_policy(
            iam.PolicyStatement(
                sid="DenyPutsWithoutKms",
                effect=iam.Effect.DENY,
                principals=[iam.AnyPrincipal()],
                actions=["s3:PutObject"],
                resources=[object_arn],
                conditions={"StringNotEquals": {"s3:x-amz-server-side-encryption": "aws:kms"}},
            )
        )
        bucket_policy = bucket.policy.node.default_child
        bucket_policy.override_logical_id("BackupBucketPolicy")
        # L2 renders equivalent principals/ARNs differently; preserve the documented policy shape.
        bucket_policy.add_property_override("PolicyDocument.Statement.0.Sid", "DenyPlainHttp")
        bucket_policy.add_property_override(
            "PolicyDocument.Statement.0.Resource", [bucket.bucket_arn, object_arn]
        )
        for statement_index in range(3):
            bucket_policy.add_property_override(
                f"PolicyDocument.Statement.{statement_index}.Principal", "*"
            )
        # L2 bucket policies do not expose the CloudFormation condition.
        bucket_policy.cfn_options.condition = enabled

        backup_policy = iam.Policy(
            self,
            "BackupRolePolicy",
            policy_name="cao-box-backup",
            roles=[role],
            statements=[
                iam.PolicyStatement(
                    sid="WriteAndReadBackupsOnly",
                    actions=["s3:PutObject", "s3:GetObject"],
                    resources=[Fn.sub("arn:${AWS::Partition}:s3:::${BackupBucketName}/cao-box/*")],
                ),
                iam.PolicyStatement(
                    sid="BackupKey",
                    actions=["kms:GenerateDataKey", "kms:Decrypt"],
                    resources=[key.key_arn],
                ),
            ],
        )
        backup_policy_resource = backup_policy.node.default_child
        backup_policy_resource.override_logical_id("BackupRolePolicy")
        # L2 policies do not expose the CloudFormation condition.
        backup_policy_resource.cfn_options.condition = enabled

        # L2 requires an AZ for subnet selection; this is only a placeholder, not the subnet AZ.
        vpc = ec2.Vpc.from_vpc_attributes(
            self,
            "Vpc",
            vpc_id=vpc_id.value_as_string,
            availability_zones=[Fn.select(0, Fn.get_azs())],
        )
        # L2's imported subnet needs an AZ even though the actual subnet AZ is only known at deploy.
        subnet = ec2.Subnet.from_subnet_attributes(
            self,
            "Subnet",
            subnet_id=subnet_id.value_as_string,
            availability_zone=Fn.select(0, Fn.get_azs()),
        )
        security_group = ec2.SecurityGroup(
            self,
            "BoxSecurityGroup",
            vpc=vpc,
            description="CAO box: no inbound",
            allow_all_outbound=True,
        )
        # Keep the existing logical ID rather than replacing the no-ingress security group.
        security_group.node.default_child.override_logical_id("BoxSecurityGroup")
        required_metadata = ec2.HttpTokens.REQUIRED
        instance = ec2.Instance(
            self,
            "BoxInstance",
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnets=[subnet]),
            instance_type=ec2.InstanceType(instance_type.value_as_string),
            machine_image=ParameterImage(image.value_as_string),
            role=role,
            security_group=security_group,
            # require_imdsv2 creates a launch template; L2 metadata options keep this one instance.
            http_tokens=required_metadata,
            http_put_response_hop_limit=1,
            http_endpoint=True,
            ssm_session_permissions=False,
            block_devices=[
                ec2.BlockDevice(
                    device_name="/dev/sda1",
                    volume=ec2.BlockDeviceVolume.ebs(
                        root_size.value_as_number,
                        volume_type=ec2.EbsDeviceVolumeType.GP3,
                        encrypted=True,
                    ),
                )
            ],
        )
        Tags.of(instance).add("Name", "cao-box")
        instance_resource = instance.node.default_child
        # Keep the documented instance and profile logical IDs under L2's construct tree.
        instance_resource.override_logical_id("BoxInstance")
        instance.node.find_child("InstanceProfile").override_logical_id("BoxProfile")
        # L2 copies the placeholder subnet AZ to the instance; CloudFormation must choose its real AZ.
        instance_resource.add_deletion_override("Properties.AvailabilityZone")
        # L2 emits empty Linux user data; the documented instance has no user data.
        instance_resource.add_deletion_override("Properties.UserData")

        data_volume = ec2.Volume(
            self,
            "DataVolume",
            availability_zone=instance_resource.attr_availability_zone,
            size=Size.gibibytes(200),
            volume_type=ec2.EbsDeviceVolumeType.GP3,
            encrypted=True,
            removal_policy=RemovalPolicy.RETAIN,
        )
        data_volume_resource = data_volume.node.default_child
        # Retain the stable ID so the protected disk is not replaced by a construct refactor.
        data_volume_resource.override_logical_id("DataVolume")
        # L2 requires a literal Size, but must use the user's GiB parameter instead of that placeholder.
        data_volume_resource.add_property_override("Size", data_size.value_as_number)
        # L2 adds an unnecessary default that the documented volume does not set.
        data_volume_resource.add_deletion_override("Properties.MultiAttachEnabled")
        # L2 Volume has no attachment construct; attach the separate retained disk without new IAM.
        ec2.CfnVolumeAttachment(
            self,
            "DataAttachment",
            device="/dev/sdf",
            instance_id=instance.instance_id,
            volume_id=data_volume.volume_id,
        )
        CfnOutput(self, "InstanceId", value=instance.instance_id)
        CfnOutput(self, "DataVolumeId", value=data_volume.volume_id)
        CfnOutput(self, "SecurityGroupId", value=security_group.security_group_id)
        CfnOutput(self, "RoleName", value=role.role_name)
        bucket_output = CfnOutput(self, "BackupBucketArn", value=bucket.bucket_arn)
        bucket_output.condition = enabled
        key_output = CfnOutput(self, "BackupKeyArn", value=key.key_arn)
        key_output.condition = enabled
