"""The CDK stack's template checks, on the committed snapshot. No CDK needed: runs in CI.

test_cdk.py runs the same checks on a live synth and fails when the stack code
and this snapshot differ; CI skips it, so only a local run or the optional
CDK job catches that drift.
"""

import json

import pytest
from remote_ec2_cdk_checks import CHECKS, REGENERATE, SNAPSHOT, check_id, load_snapshot


@pytest.mark.parametrize("check", CHECKS, ids=check_id)
def test_snapshot(check):
    check(load_snapshot())


def test_snapshot_is_stable_json():
    text = SNAPSHOT.read_text(encoding="utf-8")
    assert (
        text == json.dumps(json.loads(text), indent=2, sort_keys=True) + "\n"
    ), f"{SNAPSHOT.name} is not in the stable form. Regenerate it with: {REGENERATE}"
