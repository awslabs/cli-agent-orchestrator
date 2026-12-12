# Optional CDK Python setup for the remote EC2 box

The [manual commands](../README.md#quick-start) remain the primary setup. This optional AWS CDK v2 Python app creates the same resources, not CAO itself; you run the deployment with **your own credentials**. It needs no CDK bootstrap stack or bootstrap roles: the asset-free, inline template uses the caller's CloudFormation permissions. This gives up CDK's bootstrap asset publishing and deployment/execution roles: the current stack has no assets, but adding file or container assets later would require a bootstrapped account for asset staging or another publishing strategy. Your credentials need CloudFormation change-set and EC2 permissions, plus IAM permissions to create the role, policy and instance profile and `iam:PassRole` on the box role; enabling backups also requires S3 and KMS permissions. The caller uses these permissions directly rather than a bootstrap execution role. It does not create a VPC, subnet, routing, network endpoints, or install CAO. The subnet needs outbound internet (a NAT gateway, or a public IP with no inbound rules), or VPC endpoints for SSM, Bedrock and S3. The stack does not assign a public IP; the subnet's auto-assign setting applies. Access is SSM only: no key pair and no ingress rules.

Read the [IAM check-before-use notes](../iam/README.md) before deploying. Verify your Bedrock inference-profile and foundation-model ARNs (including model IDs and the `bedrock:InferenceProfileArn` condition) against current AWS documentation. Supply only the profiles and models needed; avoid wildcards. The role uses precisely the documented SSM, Bedrock and optional backup actions, not the broader SSM managed policy.

From this directory, create a virtual environment, install the pinned dependencies, and use your own AWS profile and region. First obtain and record the Ubuntu arm64 AMI ID for that region using the [manual image lookup](../../../../docs/remote.md#2-create-the-aws-resources). Pass that literal ID as `ImageId`; a later deploy reuses it rather than following Canonical's moving `current` pointer.

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements.txt -c constraints.txt
npx aws-cdk@2.1150.0 deploy CaoBox --profile <profile> --region <region> \
  --parameters VpcId=<vpc-id> \
  --parameters SubnetId=<subnet-id> \
  --parameters ImageId=<ami-id> \
  --parameters InferenceProfileArns=<comma-separated-profile-arns> \
  --parameters FoundationModelArns=<comma-separated-model-arns> \
  --parameters EnableBackups=false
```

CDK asks for confirmation before creating IAM resources. For backups, set `EnableBackups=true` and pass `--parameters BackupBucketName=<globally-unique-bucket-name>`; the stack requires a name when backups are enabled. You can also override `InstanceType` (allowed: `m8g.4xlarge`, `m7g.4xlarge`, `c8g.4xlarge`, `r8g.4xlarge`), `RootVolumeGiB`, and `DataVolumeGiB`. Defaults are `m8g.4xlarge` and 50/200 GiB of encrypted gp3 storage. `ImageId`, the two ARN lists and VPC/subnet IDs are required; backups default to disabled. CDK synthesis does not resolve the AMI or contact AWS.

Keep the same `ImageId` for updates and inspect `npx aws-cdk@2.1150.0 diff` before deploying. Changing the AMI or other replacement-only instance properties replaces the instance, destroys its root volume, changes its SSM instance ID and may fail to reattach the still-in-use data volume. Do not deploy a replacing update while the data volume is attached; arrange a deliberate stop/detach and recovery or a fresh stack instead. Pinning the ID prevents a moving SSM pointer from triggering this on an unrelated update.

Changing `SubnetId` to a subnet in another Availability Zone also replaces `DataVolume`, whose zone follows the instance. The old volume is retained; the stack attaches a new, empty volume and returns a new `DataVolumeId`. Locate and recover any needed data from the retained volume before re-bootstrapping with the new ID. Review `bootstrap.sh`'s `--format-new-volume` guard: formatting is only for a new, empty volume, never the retained one.

The stack creates a narrow EC2 role and instance profile, no-ingress security group, IMDSv2-only instance, encrypted gp3 root volume, and encrypted data volume attached at `/dev/sdf`. The separate data volume remains after termination. If enabled, backups use a private, versioned, KMS-encrypted bucket with policies denying plaintext transport, uploads without SSE-KMS, or uploads with a different key. No other services or IAM permissions are provisioned.

After deployment, use `InstanceId` for SSM and `DataVolumeId` as `DATA_VOLUME_ID` for `bootstrap.sh` in [step 3](../../../../docs/remote.md#3-set-up-the-box). `SecurityGroupId` and `RoleName` identify those resources; when enabled, `BackupBucketArn` and `BackupKeyArn` configure backups. Wait for SSM to show `Online` before bootstrapping.

To remove the stack, from this directory run:

```bash
npx aws-cdk@2.1150.0 destroy CaoBox --profile <profile> --region <region>
```

**Retained after destroy or replacement:** the data volume, and, if backups are enabled, the bucket and KMS key. They can incur charges and must be deleted separately when no longer needed. The instance, root volume, security group, role, and profile are not retained. Do not delete retained resources until you have recovered any needed data.
