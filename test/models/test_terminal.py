"""Terminal API model tests."""

from cli_agent_orchestrator.models.terminal import Terminal


def test_display_name_defaults_to_none() -> None:
    terminal = Terminal(id="abcd1234", name="w", provider="kiro_cli", session_name="cao-demo")

    assert terminal.display_name is None
    assert terminal.model_dump()["display_name"] is None


def test_display_name_round_trips_independent_of_profile() -> None:
    terminal = Terminal(
        id="abcd1234",
        name="w",
        provider="kiro_cli",
        session_name="cao-demo",
        agent_profile="developer",
        display_name="Toast",
    )

    assert terminal.display_name == "Toast"
    assert terminal.agent_profile == "developer"
