"""Loop shape — raw HTTP, NO shim (Q2=A shim-optionality proof, FR-6.1).

Demonstrates that the shim is a convenience, not a requirement: this script
reads the SAME three identity env vars ``cao workflow run`` injects and posts
to ``/terminals/run-step`` with stdlib ``urllib`` directly, with no
``cao_workflow`` import at all. Compare against ``loop_example.py`` — same
shape, same env contract, no shim.

When the server has API authentication on, ``cao workflow run`` also sets
``CAO_WORKFLOW_RUN_TOKEN``, and the request must send it as a bearer. The shim
does that for you; here it is done by hand. The request goes through an opener
that refuses redirects: ``urllib``'s default one follows a redirect and sends
the ``Authorization`` header on to wherever it points.

Run standalone by copying it into the workflows directory and running it by its
stem — ``cao workflow run`` resolves a bare name, and rejects a path outside
that directory::

    cp docs/examples/loop_raw_http_example.py ~/.aws/cli-agent-orchestrator/workflows/
    cao workflow validate ~/.aws/cli-agent-orchestrator/workflows/loop_raw_http_example.py
    cao workflow run loop_raw_http_example
"""

from __future__ import annotations

import json
import os
from typing import Any
from urllib.request import HTTPRedirectHandler, Request, build_opener

ITERATIONS = 3


class _NoRedirect(HTTPRedirectHandler):
    """Refuses every redirect, so the run token only ever goes to ``CAO_API_BASE_URL``."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_opener = build_opener(_NoRedirect)


def main() -> None:
    run_id = os.environ["CAO_WORKFLOW_RUN_ID"]
    generation = os.environ["CAO_WORKFLOW_GENERATION"]
    base_url = os.environ["CAO_API_BASE_URL"]

    headers = {"Content-Type": "application/json"}
    run_token = os.environ.get("CAO_WORKFLOW_RUN_TOKEN")  # set only when authentication is on
    if run_token:
        headers["Authorization"] = f"Bearer {run_token}"

    outputs = []
    for i in range(ITERATIONS):
        body = {
            "provider": "kiro_cli",
            "agent": "reviewer",
            "prompt": f"summarize item {i}",
            "env_vars": {
                "CAO_WORKFLOW_RUN_ID": run_id,
                "CAO_WORKFLOW_GENERATION": generation,
                "CAO_WORKFLOW_STEP_ID": f"call-{i + 1}",
            },
        }
        request = Request(
            f"{base_url}/terminals/run-step",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with _opener.open(request, timeout=630.0) as response:
            data = json.loads(response.read().decode("utf-8"))
        outputs.append(data["last_message"])

    print(f"CAO_WORKFLOW_OUTPUT:{json.dumps({'iterations': ITERATIONS, 'outputs': outputs})}")


if __name__ == "__main__":
    main()
