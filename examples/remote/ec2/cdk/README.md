# Optional CDK Python setup for the remote EC2 box

The [manual commands](../README.md#quick-start) remain the primary setup. This optional AWS CDK v2 Python app creates the same resources, not CAO itself; you run the deployment with **your own credentials**. It does not create a VPC, subnet, routing, network endpoints, or install CAO. Choose a subnet with outbound connectivity and no inbound security-group rules.

Read the [IAM check-before-use notes](../iam/README.md) before deploying. Verify your Bedrock inference-profile and foundation-model ARNs (including model IDs and the `bedrock:InferenceProfileArn` condition) against current AWS documentation. Supply only the profiles and models needed; avoid wildcards. The role uses precisely the documented SSM, Bedrock and optional backup actions, not the broader SSM managed policy.

From this directory, create a virtual environment, install the pinned dependencies, and use your own AWS profile and region:

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements.txt
npx aws-cdk@2 deploy CaoBox --profile <profile> --region <region> \
  --parameters VpcId=<vpc-id> \
  --parameters SubnetId=<subnet-id> \
  --parameters InferenceProfileArns=<comma-separated-profile-arns> \
  --parameters FoundationModelArns=<comma-separated-model-arns> \
  --parameters EnableBackups=false
```

CDK asks for confirmation before creating IAM resources. For backups, set `EnableBackups=true` and pass `--parameters BackupBucketName=<globally-unique-bucket-name>`; the stack requires a name when backups are enabled. You can also override `InstanceType` (allowed: `m8g.4xlarge`, `m7g.4xlarge`, `c8g.4xlarge`, `r8g.4xlarge`), `ImageId` (public SSM AMI parameter name), `RootVolumeGiB`, and `DataVolumeGiB`. Defaults are `m8g.4xlarge`, Canonical Ubuntu 24.04 arm64 via `/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id`, and 50/200 GiB of encrypted gp3 storage. The two ARN lists and VPC/subnet IDs are required; backups default to disabled. CDK synthesis does not resolve the AMI or contact AWS; CloudFormation resolves it during deployment.

The stack creates a narrow EC2 role and instance profile, no-ingress security group, IMDSv2-only instance, encrypted gp3 root volume, and encrypted data volume attached at `/dev/sdf`. The separate data volume remains after termination. If enabled, backups use a private, versioned, KMS-encrypted bucket with policies denying plaintext transport, uploads without SSE-KMS, or uploads with a different key. No other services or IAM permissions are provisioned.

After deployment, use `InstanceId` for SSM and `DataVolumeId` as `DATA_VOLUME_ID` for `bootstrap.sh` in [step 3](../../../../docs/remote.md#3-set-up-the-box). `SecurityGroupId` and `RoleName` identify those resources; when enabled, `BackupBucketArn` and `BackupKeyArn` configure backups. Wait for SSM to show `Online` before bootstrapping.

To remove the stack, from this directory run:

```bash
npx aws-cdk@2 destroy CaoBox --profile <profile> --region <region>
```

**Retained after destroy or replacement:** the data volume, and, if backups are enabled, the bucket and KMS key. They can incur charges and must be deleted separately when no longer needed. The instance, root volume, security group, role, and profile are not retained. Do not delete retained resources until you have recovered any needed data.
