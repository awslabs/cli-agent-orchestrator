"""CAO Shelf for Hermes.

The desktop page and the dashboard API do the work. Nothing here is a tool
the agent can call: steering CAO stays on the page, behind its confirmations.
"""


def register(ctx) -> None:
    """Present so Hermes loads the plugin. No tools, hooks or commands."""
    return None
