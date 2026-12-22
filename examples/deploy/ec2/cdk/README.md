# Optional CDK Python setup for the remote EC2 box

The [manual commands](../README.md#quick-start) remain the primary setup. This optional AWS CDK v2 Python app creates the remote box's EC2 instance, role and profile, security group, and encrypted data volume; backups optionally add an S3 bucket and KMS key. It does not install CAO or create a VPC, subnet, routing, or network endpoints. Access is SSM only: no key pair and no ingress rules.

## Prerequisites

- Install Node.js 22 (including `npm`/`npx`) and ensure `node` is on `PATH`: the pinned CDK CLI uses `npx`, and Python CDK synthesis uses the Node.js-based jsii runtime.
- Use your own AWS profile and region. Your credentials need CloudFormation change-set and EC2 permissions, plus IAM permissions to create the role, policy and instance profile and `iam:PassRole` on the box role; enabling backups also requires S3 and KMS permissions. The caller uses these permissions directly rather than a bootstrap execution role.
- No CDK bootstrap stack or bootstrap roles are needed: the asset-free, inline template uses the caller's CloudFormation permissions. This gives up CDK's bootstrap asset publishing and deployment/execution roles: the current stack has no assets, but adding file or container assets later would require a bootstrapped account for asset staging or another publishing strategy.
- Choose a subnet with outbound internet (a NAT gateway, or a public IP with no inbound rules), or VPC endpoints for SSM, Bedrock and S3. The stack does not assign a public IP; the subnet's auto-assign setting applies.

Read the [IAM check-before-use notes](../iam/README.md) before deploying. Verify your Bedrock inference-profile and foundation-model ARNs (including model IDs and the `bedrock:InferenceProfileArn` condition) against current AWS documentation. Supply only the profiles and models needed; avoid wildcards. The role uses precisely the documented SSM, Bedrock and optional backup actions, not the broader SSM managed policy.

## Deploy

1. From this directory, create a virtual environment and install the pinned dependencies:

   ```bash
   python3 -m venv .venv
   . .venv/bin/activate
   python3 -m pip install -r requirements.txt -c constraints.txt
   ```

2. Obtain and record the Ubuntu arm64 AMI ID for your region using the [manual image lookup](../../../../docs/remote.md#2-create-the-aws-resources). Pass that literal ID as `ImageId`; a later deploy reuses it rather than following Canonical's moving `current` pointer.
3. Deploy with your own AWS profile and region:

   ```bash
   npx aws-cdk@2.1150.0 deploy CaoBox --profile <profile> --region <region> \
     --parameters VpcId=<vpc-id> \
     --parameters SubnetId=<subnet-id> \
     --parameters ImageId=<ami-id> \
     --parameters InferenceProfileArns=<comma-separated-profile-arns> \
     --parameters FoundationModelArns=<comma-separated-model-arns> \
     --parameters EnableBackups=false
   ```

   CDK asks for confirmation before creating IAM resources. For backups, set `EnableBackups=true` and pass `--parameters BackupBucketName=<globally-unique-bucket-name>`; the stack requires a name when backups are enabled. You can also override `InstanceType` (allowed: `m8g.4xlarge`, `m7g.4xlarge`, `c8g.4xlarge`, `r8g.4xlarge`), `RootVolumeGiB`, and `DataVolumeGiB`. Defaults are `m8g.4xlarge` and 50/200 GiB of encrypted gp3 storage. `ImageId`, the two ARN lists and VPC/subnet IDs are required; backups default to disabled. CDK synthesis does not resolve the AMI or contact AWS.

4. Wait for the deployed `InstanceId` to show `Online` in SSM. `SecurityGroupId` and `RoleName` identify those resources; when enabled, `BackupBucketArn` and `BackupKeyArn` configure backups.
5. Use `DataVolumeId` as `DATA_VOLUME_ID` for `bootstrap.sh` in [step 3](../../../../docs/remote.md#3-set-up-the-box).

## Updates and AMI changes

Keep the same `ImageId` for updates. Before deploying, inspect the diff from this directory, in the virtual environment:

```bash
. .venv/bin/activate
npx aws-cdk@2.1150.0 diff CaoBox --profile <profile> --region <region>
```

Changing the AMI or other replacement-only instance properties replaces the instance, destroys its root volume, changes its SSM instance ID and may fail to reattach the still-in-use data volume. **In-place instance replacement is unsupported.** Do not manually detach the volume to force an update: that leaves CloudFormation's `DataAttachment` out of sync. To change the AMI instead:

1. Back up the database and any other files you need, verify the backup, and preserve a copy of `/etc/cao-box/box.env` before destroying the root volume. See [Backups and restore](../README.md#backups-and-restore); a database-only backup does not preserve all files on the volume. If backups are in S3, record the **old** `BackupBucketName` and the backup object's key. From your laptop, download the verified backup before destroying the stack (or afterwards while the retained bucket and key still exist):

   ```bash
   aws s3 cp s3://<old-backup-bucket>/cao-box/cao-<stamp>.db.gz ./cao-<stamp>.db.gz --profile <profile> --region <region>
   ```

   The laptop's credentials need `s3:GetObject` on the old bucket and `kms:Decrypt` on its retained key. Keep this local copy private.
2. Record the old `InstanceId` and `DataVolumeId` and, if backups were enabled, the old `BackupKeyArn`; stop the instance, and destroy the old stack using [Remove the stack](#remove-the-stack). Keep the retained volume, bucket and key until recovery is complete. Do not redeploy with the old `BackupBucketName`: the retained bucket already has that name.
3. From this directory, deploy a fresh `CaoBox` stack in the virtual environment, using the new AMI and a new bucket name:

   ```bash
   . .venv/bin/activate
   npx aws-cdk@2.1150.0 deploy CaoBox --profile <profile> --region <region> \
     --parameters VpcId=<vpc-id> \
     --parameters SubnetId=<subnet-id> \
     --parameters ImageId=<new-ami-id> \
     --parameters InferenceProfileArns=<comma-separated-profile-arns> \
     --parameters FoundationModelArns=<comma-separated-model-arns> \
     --parameters EnableBackups=true \
     --parameters BackupBucketName=<new-globally-unique-bucket-name>
   ```

   Use `--parameters EnableBackups=false` and no bucket name if backups are not needed. The new role can access only its **new** bucket and key, not the retained ones. For an S3 restore, enable backups with a new bucket and copy the saved database into it from the laptop, using the new stack's `BackupKeyArn` output:

   ```bash
   aws s3 cp ./cao-<stamp>.db.gz s3://<new-backup-bucket>/cao-box/cao-<stamp>.db.gz --profile <profile> --region <region> --sse aws:kms --sse-kms-key-id <new-backup-key-arn>
   ```

   The laptop's credentials need `s3:PutObject` on the new bucket and `kms:GenerateDataKey` on the new key. The bucket policy requires SSE-KMS with this key.
4. Wait for the new instance to show `Online` in SSM and bootstrap its **new, empty** data volume using the new outputs in [step 3](../../../../docs/remote.md#3-set-up-the-box). Restore the uploaded database from the new bucket on the new box, using the [restore procedure](../README.md#backups-and-restore):

   ```bash
   /usr/local/lib/cao-box/restore.sh --drill s3://<new-backup-bucket>/cao-box/cao-<stamp>.db.gz
   sudo /usr/local/lib/cao-box/restore.sh --live s3://<new-backup-bucket>/cao-box/cao-<stamp>.db.gz --yes
   ```

   Run the drill as the box user and the live restore as root from the admin shell. If you chose `EnableBackups=false`, first transfer your local copy to the new box by a secure channel and restore it as a local file in the box user's home; the new box has no S3 backup access. Recover other files from your separate backup. Do not format the old retained volume. Review and delete retained resources separately only after validating recovery.

Pinning the ID prevents a moving SSM pointer from triggering replacement on an unrelated update.

Changing `SubnetId` to a subnet in another Availability Zone also replaces `DataVolume`, whose zone follows the instance. The old volume is retained; the stack attaches a new, empty volume and returns a new `DataVolumeId`. Locate and recover any needed data from the retained volume before re-bootstrapping with the new ID. Review `bootstrap.sh`'s `--format-new-volume` guard: formatting is only for a new, empty volume, never the retained one.

Changing `EnableBackups` to `false` retains the old bucket and KMS key and removes their bucket policy. Changing `BackupBucketName` on a live stack retains the old bucket and removes its old policy, but the existing KMS key stays in the stack for the new bucket. Without that policy, the retained bucket loses its TLS-only and SSE-KMS/key-only upload deny rules; do not rely on those rules for old backups. Record the old bucket name and `BackupKeyArn` before updating. To keep the retained bucket, restore equivalent TLS and SSE-KMS/key-only deny rules manually before using it; otherwise, after recovering every needed backup, empty all versions and delete markers and run the bucket cleanup command in [Remove the stack](#remove-the-stack). Schedule deletion of the old key only if backups have been disabled or the stack removed and no other bucket or backups need it; **do not delete the key after a bucket-name change while the new bucket still uses it.** Do not reuse the old bucket name when re-enabling backups: the retained bucket still owns it and a new stack resource cannot create it. Actual update behavior and cleanup must be verified in your AWS account.

## Remove the stack

Before removing the stack, save any data you need, then stop the instance and wait for it to stop (use the deployed `InstanceId` output). CloudFormation deletes `DataAttachment` before the instance; stopping the box first avoids detaching a mounted filesystem while it runs, as the [manual teardown](../README.md#teardown-and-cost) terminates the box before deleting its data volume.

```bash
aws ec2 stop-instances --profile <profile> --region <region> --instance-ids <instance-id>
aws ec2 wait instance-stopped --profile <profile> --region <region> --instance-ids <instance-id>
```

Then, from this directory, in the virtual environment, run:

```bash
. .venv/bin/activate
npx aws-cdk@2.1150.0 destroy CaoBox --profile <profile> --region <region>
```

**Retained after stack destroy or resource replacement:** the data volume, and, if backups were enabled, the bucket and KMS key when removed from the stack. On a bucket-name change alone, the old bucket is retained but the key remains in use by the new bucket. Retained resources can incur charges and must be deleted separately when no longer needed. The instance, root volume, security group, role, and profile are not retained. Do not delete retained resources until you have recovered any needed data.

Once you have verified recovery and no longer need the old backups, permanently empty **all versions and delete markers** in the old versioned bucket (for example, in the S3 console), then remove that empty bucket. Schedule deletion of its **old** key using the old `BackupKeyArn` you recorded only if no remaining bucket or backups use it; when only `BackupBucketName` changed, the current bucket still uses this key, so skip the KMS command:

```bash
aws s3api delete-bucket --bucket <old-backup-bucket> --profile <profile> --region <region>
aws kms schedule-key-deletion --key-id <old-backup-key-arn> --pending-window-in-days 30 --profile <profile> --region <region>
```

These are irreversible for the bucket; the key becomes unusable during its deletion window. Do not schedule key deletion while any backup encrypted with it is still needed. Delete the old retained data volume separately only after you have recovered any needed data.

## Template snapshot

[`snapshot/CaoBox.template.json`](snapshot/CaoBox.template.json) is the template this app synthesizes. CI checks it with `test_cdk_snapshot.py`, which needs no CDK: the IAM, KMS and S3 policies, no ingress, IMDSv2, encryption and retention. After any change to `cao_box_stack.py`, regenerate it from the repository root with the CDK venv and Node.js on `PATH`, and commit it with the change, so the review shows the template diff:

```bash
examples/deploy/ec2/cdk/.venv/bin/python examples/deploy/ec2/cdk/update_snapshot.py
```

Only the full CDK tests in `test_cdk.py` compare the stack code with the snapshot, and they fail when the two differ. A CI job runs them when anything in the sample changes, with the pinned CDK requirements, and fails if they skip, so a stack change committed with an old snapshot fails CI. You can also run them locally ([how](../README.md#testing-this-sample)).
