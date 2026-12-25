"""BackendFactory — constructs the configured TerminalBackend at startup.

Reads `terminal.backend` via ConfigService (CLI flag > CAO_TERMINAL_BACKEND
env var > settings.json > "tmux" default). "herdr" and "herdr-app" are opt-in
and experimental; "remote" (terminals on cao-runner processes, #745) is opt-in
and experimental.
"""

import logging
from typing import Optional

from cli_agent_orchestrator.backends.base import TerminalBackend
from cli_agent_orchestrator.services.config_service import ConfigService

logger = logging.getLogger(__name__)


class ConfigurationError(Exception):
    """Raised when the backend configuration is invalid."""

    pass


class BackendFactory:
    """Factory that reads config and returns the appropriate backend instance."""

    @staticmethod
    def create(backend_override: Optional[str] = None) -> TerminalBackend:
        """Create a TerminalBackend based on configuration.

        Args:
            backend_override: Explicit backend name that takes precedence over
                both the ``CAO_TERMINAL_BACKEND`` env var and the config file
                (e.g. from ``cao-server --terminal herdr``). Other keys (such
                as ``herdr_session``) are still resolved normally.

        Returns:
            A configured TerminalBackend instance

        Raises:
            ConfigurationError: If terminal_backend value is unrecognized
        """
        backend_name = ConfigService.get(
            "terminal.backend", default="tmux", override=backend_override
        )

        if backend_name == "tmux":
            from cli_agent_orchestrator.backends.tmux_backend import (
                DEFAULT_PANE_WINDOW,
                SPAWN_MODES,
                TmuxBackend,
            )
            from cli_agent_orchestrator.clients.tmux import (
                DEFAULT_PANE_LAYOUT,
                PANE_LAYOUTS,
            )

            spawn_mode = ConfigService.get("terminal.spawn_mode", default="window")
            if spawn_mode not in SPAWN_MODES:
                logger.warning(
                    f"Unknown terminal.spawn_mode '{spawn_mode}'; expected one of "
                    f"{', '.join(sorted(SPAWN_MODES))}. Falling back to 'window'."
                )
                spawn_mode = "window"

            pane_layout = ConfigService.get("terminal.pane_layout", default=DEFAULT_PANE_LAYOUT)
            if pane_layout not in PANE_LAYOUTS:
                logger.warning(
                    f"Unknown terminal.pane_layout '{pane_layout}'; expected one of "
                    f"{', '.join(sorted(PANE_LAYOUTS))}. Falling back to '{DEFAULT_PANE_LAYOUT}'."
                )
                pane_layout = DEFAULT_PANE_LAYOUT

            return TmuxBackend(
                spawn_mode=spawn_mode,
                pane_window=ConfigService.get("terminal.pane_window", default=DEFAULT_PANE_WINDOW),
                pane_layout=pane_layout,
            )
        elif backend_name == "herdr":
            from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend

            herdr_session = ConfigService.get("terminal.herdr_session", default="cao")
            herdr_auto_start = ConfigService.get("terminal.herdr_auto_start", default=True)
            logger.info(
                "[EXPERIMENTAL] terminal_backend='herdr' is experimental. "
                "Report issues at https://github.com/awslabs/cli-agent-orchestrator/issues"
            )
            return HerdrBackend(herdr_session=herdr_session, auto_start=herdr_auto_start)
        elif backend_name == "herdr-app":
            from cli_agent_orchestrator.backends.herdr_app_backend import HerdrAppBackend

            session = ConfigService.get("terminal.herdr_app_session", default="cao")
            if session == "default":
                raise ConfigurationError(
                    "terminal.herdr_app_session is 'default', the herdr-core session "
                    "the Herdr app opens for your own terminals. CAO starts that "
                    "session's core, writes its app layout, and kills terminals in it, "
                    "so it needs a session of its own. Set another name, such as 'cao'."
                )
            logger.info(
                "[EXPERIMENTAL] terminal_backend='herdr-app' is experimental. "
                "Report issues at https://github.com/awslabs/cli-agent-orchestrator/issues"
            )
            return HerdrAppBackend(herdr_app_session=session)
        elif backend_name == "remote":
            from cli_agent_orchestrator.backends.remote_backend import (
                DEFAULT_REMOTE_PROVIDERS,
                RemoteBackend,
            )

            configured = ConfigService.get(
                "terminal.remote_providers", default=",".join(sorted(DEFAULT_REMOTE_PROVIDERS))
            )
            providers = frozenset(p.strip() for p in str(configured).split(",") if p.strip())
            refused = sorted(providers - DEFAULT_REMOTE_PROVIDERS)
            if refused:
                logger.error(
                    f"terminal.remote_providers names {', '.join(refused)}, which the remote "
                    "backend cannot launch: their launch does execution-host work on this "
                    "server. They are ignored; the setting can only narrow "
                    f"{', '.join(sorted(DEFAULT_REMOTE_PROVIDERS))}."
                )
            logger.info(
                "[EXPERIMENTAL] terminal_backend='remote': terminals run on cao-runner "
                "processes connected to this server"
            )
            # No hub here: only cao-server hosts one (its lifespan attaches it). A
            # client that mirrors the server's backend gets explicit errors instead.
            return RemoteBackend(supported_providers=providers)
        else:
            raise ConfigurationError(
                f"Unknown terminal_backend: '{backend_name}'. "
                f"Valid options are: 'tmux', 'herdr' [EXPERIMENTAL], 'herdr-app' [EXPERIMENTAL], "
                f"'remote' [EXPERIMENTAL]"
            )
