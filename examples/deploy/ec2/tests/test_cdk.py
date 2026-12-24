"""Offline drift checks for the optional remote EC2 CDK stack, on a live synth.

These need the CDK venv (see the sample README). The template checks are shared
with test_cdk_snapshot.py, which runs them on the committed snapshot. CI's
remote-ec2-cdk job runs this file, when the sample changes, with
CAO_MUST_RUN=remote-ec2-cdk: there a skip, including the module skip when
aws_cdk is missing, fails the job.
"""

import json
import os
import subprocess
import sys

import pytest

pytestmark = pytest.mark.must_run("remote-ec2-cdk")

pytest.importorskip("aws_cdk")
from remote_ec2_cdk_checks import (  # noqa: E402
    CHECKS,
    REGENERATE,
    SAMPLE,
    SNAPSHOT,
    check_id,
)

sys.path.insert(0, str(SAMPLE / "cdk"))
from update_snapshot import render, synth_template  # noqa: E402


@pytest.fixture(scope="module")
def template():
    return synth_template()


def test_no_bootstrap_roles_or_metadata(tmp_path):
    # This one needs the CDK app: it runs app.py as the CDK CLI would, with
    # version reporting on, and reads the cloud assembly manifest, which the
    # template snapshot does not hold.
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


@pytest.mark.parametrize("check", CHECKS, ids=check_id)
def test_template(template, check):
    check(template)


def test_snapshot_matches_the_stack_code(template):
    assert SNAPSHOT.read_text(encoding="utf-8") == render(template), (
        f"{SNAPSHOT.name} is out of date with cao_box_stack.py. "
        f"Regenerate it from the repository root with: {REGENERATE}"
    )
