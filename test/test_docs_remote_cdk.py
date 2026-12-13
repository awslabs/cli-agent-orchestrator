"""Keep the optional remote-EC2 CDK instructions executable and recoverable."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "examples/remote/ec2"


def test_local_cdk_tests_do_not_inherit_root_pytest_addopts():
    readme = (SAMPLE / "README.md").read_text()
    local_steps = readme.split("To run the CDK tests locally", 1)[1]
    local_steps = local_steps.split("Without `aws_cdk`", 1)[0]

    assert "pytest==8.4.2" in local_steps
    assert "-m pytest examples/remote/ec2/tests/test_cdk.py -o addopts='' -q" in local_steps


def test_ami_change_restores_from_retained_bucket_without_new_role_access():
    readme = (SAMPLE / "cdk/README.md").read_text()
    replacement = readme.split("To change the AMI instead:", 1)[1]
    replacement = replacement.split("Pinning the ID", 1)[0]

    assert "aws s3 cp s3://<old-backup-bucket>/cao-box/" in replacement
    assert "--parameters BackupBucketName=<new-globally-unique-bucket-name>" in replacement
    assert "--parameters EnableBackups=false" in replacement
    assert "sudo /usr/local/lib/cao-box/restore.sh --live" in replacement


def test_cdk_setup_lists_prerequisites_and_deploy_steps_in_order():
    readme = (SAMPLE / "cdk/README.md").read_text()
    prerequisites = readme.index("## Prerequisites")
    deploy = readme.index("## Deploy")
    updates = readme.index("## Updates and AMI changes")
    assert prerequisites < deploy < updates

    setup = readme[deploy:updates]
    for step in range(1, 6):
        assert f"{step}. " in setup
