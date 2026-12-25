"""CAO Shelf for Hermes.

The desktop page and the dashboard API do the work. Nothing here is a tool
the agent can call: steering CAO stays on the page, behind its confirmations.
"""


def register(ctx) -> None:
    """Serve the page's calls as ``plugin.cao-shelf.<name>`` RPC methods (``dashboard/plugin_rpc.py``).

    The page uses them to read and steer this machine's CAO when Hermes Desktop has several
    machines connected. They are gateway methods for the page, not tools: the agent cannot call
    them. A Hermes without plugin RPC (no ``ctx.register_rpc``) gets none. Its gateway then
    answers "method not found": the page reads this machine over the REST routes when
    ``pluginCtx.rest()`` reaches it (it is the focused agent's machine, or the window's own), and
    else says that the plugin is not enabled on this machine. The methods refuse with
    ``runtime_elsewhere`` in a process that does not run the profile's REST routes (a secondary
    profile's plugin RPC in the gateway; ``plugin_rpc._not_owner``), and the page treats that the
    same way, with the refusal's text on the other machines.
    """
    register_rpc = getattr(ctx, "register_rpc", None)
    if register_rpc is None:
        return None
    from .dashboard import plugin_api, plugin_rpc

    for name, handler in plugin_rpc.methods(plugin_api).items():
        register_rpc(name, handler)
    return None
