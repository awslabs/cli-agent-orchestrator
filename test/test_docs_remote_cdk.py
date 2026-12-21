"""Keep the optional remote-EC2 CDK instructions executable and recoverable."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "examples/deploy/ec2"


def test_local_cdk_tests_do_not_inherit_root_pytest_addopts():
    readme = (SAMPLE / "README.md").read_text()
    local_steps = readme.split("To run the CDK tests locally", 1)[1]
    local_steps = local_steps.split("Without `aws_cdk`", 1)[0]

    assert "pytest==8.4.2" in local_steps
    assert "-m pytest examples/deploy/ec2/tests/test_cdk.py -o addopts='' -q" in local_steps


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
    removal = readme.index("## Remove the stack")
    assert prerequisites < deploy < updates < removal
    assert "[Remove the stack](#remove-the-stack)" in readme[updates:removal]
    assert "aws ec2 stop-instances" in readme[removal:]
    assert "npx aws-cdk@2.1150.0 destroy" in readme[removal:]
    assert "**Retained after stack destroy or resource replacement:**" in readme[removal:]

    setup = readme[deploy:updates]
    for step in range(1, 6):
        assert f"{step}. " in setup


def test_manual_instructions_distinguish_optional_deploy():
    readme = (SAMPLE / "README.md").read_text()
    guide = (ROOT / "docs/remote.md").read_text()
    readme_intro = readme.split("## Contents", 1)[0]
    guide_step = guide.split("### 2. Create the AWS resources", 1)[1].split("**The box type", 1)[0]

    for text, cdk_link in (
        (readme_intro, "](cdk/README.md)"),
        (guide_step, "](../examples/deploy/ec2/cdk/README.md)"),
    ):
        assert "manual commands" in text
        assert "primary setup" in text
        assert text.count(cdk_link) == 1
        assert "Alternatively" not in text
    for text in (readme, guide):
        assert "Nothing here creates AWS resources by itself" not in text
        assert "Nothing in the sample creates AWS resources for you" not in text


def test_backup_update_describes_retention_policy_loss_and_cleanup():
    readme = (SAMPLE / "cdk/README.md").read_text()
    updates = readme.split("## Updates and AMI changes", 1)[1].split("## Remove the stack", 1)[0]

    assert "EnableBackups=false" in updates
    assert "BackupBucketName" in updates
    assert "retains the old bucket and KMS key" in updates
    assert "existing KMS key stays in the stack for the new bucket" in updates
    assert "do not delete the key after a bucket-name change" in updates
    assert "bucket policy" in updates
    assert "TLS" in updates
    assert "[Remove the stack](#remove-the-stack)" in updates
    assert "delete-bucket" in readme
    assert "schedule-key-deletion" in readme
    assert "old bucket name" in updates


def test_optional_cdk_app_has_added_fragment():
    path = ROOT / "changelog.d/1673.Added.md"
    if not path.exists():
        pytest.skip("the fragment was consumed by a release")
    fragment = path.read_text()
    assert fragment.startswith("- ")
    assert len(fragment.splitlines()) == 1
    assert "remote" in fragment.lower() and "CDK" in fragment


@pytest.mark.parametrize(
    ("fragment", "expected_error"),
    [
        (None, pytest.skip.Exception),
        ("- Remote EC2 CDK deployment.\n", None),
        ("Remote EC2 CDK deployment.\n", AssertionError),
    ],
)
def test_optional_cdk_app_fragment_release_states(monkeypatch, tmp_path, fragment, expected_error):
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    if fragment is not None:
        directory = tmp_path / "changelog.d"
        directory.mkdir()
        (directory / "1673.Added.md").write_text(fragment)

    if expected_error is None:
        test_optional_cdk_app_has_added_fragment()
    else:
        with pytest.raises(expected_error):
            test_optional_cdk_app_has_added_fragment()
