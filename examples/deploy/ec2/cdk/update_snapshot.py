"""Synthesize the CaoBox stack and write its template snapshot.

CI checks snapshot/CaoBox.template.json without the CDK, and its remote-ec2-cdk
job runs the CDK tests, which compare the snapshot with the stack code, whenever
the sample changes. After a stack change, run from the repository root with the
CDK venv and Node.js on PATH:

    examples/deploy/ec2/cdk/.venv/bin/python examples/deploy/ec2/cdk/update_snapshot.py

Synthesis is offline: it calls no AWS API and needs no credentials.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SNAPSHOT = HERE / "snapshot" / "CaoBox.template.json"


def synth_template() -> dict:
    """Return the template that app.py synthesizes for the CaoBox stack."""
    sys.path.insert(0, str(HERE))
    from aws_cdk import App
    from cao_box_stack import CaoBoxStack

    with tempfile.TemporaryDirectory() as outdir:
        app = App(analytics_reporting=False, outdir=outdir)
        CaoBoxStack(app, "CaoBox")
        return app.synth().get_stack_by_name("CaoBox").template


def render(template: dict) -> str:
    """Stable JSON: sorted keys, 2-space indent and a final newline."""
    return json.dumps(template, indent=2, sort_keys=True) + "\n"


def main() -> int:
    text = render(synth_template())
    SNAPSHOT.parent.mkdir(exist_ok=True)
    SNAPSHOT.write_text(text, encoding="utf-8")
    print(f"wrote {SNAPSHOT.relative_to(HERE.parents[3])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
