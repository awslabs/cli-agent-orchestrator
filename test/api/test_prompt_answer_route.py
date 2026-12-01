from unittest.mock import patch

import pytest

from cli_agent_orchestrator.api.main import _answered_generations


@pytest.fixture(autouse=True)
def clear_answered_generations():
    _answered_generations.clear()
    yield
    _answered_generations.clear()


@pytest.mark.parametrize(
    ("provider", "answer", "output", "keys", "inputs"),
    [
        ("hermes", "1", "Hermes needs your input", ["Enter"], []),
        ("hermes", "2", "Hermes needs your input", ["Down", "Enter"], []),
        ("hermes", "3", "Hermes needs your input\n↑/↓ to select", ["Down", "Down", "Enter"], []),
        ("hermes", "4", "Hermes needs your input", ["Down", "Down", "Down", "Enter"], []),
        ("hermes", "o", "[o]nce | [s]ession", [], ["o"]),
        ("claude_code", "2", "Choose one:", [], ["2"]),
        ("codex", "y", "Continue? y/n", [], ["y"]),
    ],
)
def test_answer_provider_mapping(client, provider, answer, output, keys, inputs):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": provider,
            "status_generation": 7,
        }
        service.get_output.return_value = output
        response = client.post(
            "/terminals/abcd1234/answer", json={"answer": answer, "status_generation": 7}
        )
        assert response.status_code == 200
        assert [call.args[1] for call in service.send_special_key.call_args_list] == keys
        assert [call.args[1] for call in service.dispatch_input.call_args_list] == inputs


def test_answer_refuses_stale_or_changed_prompt(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        for status, generation in (("idle", 7), ("waiting_user_answer", 8)):
            service.get_terminal.return_value = {
                "status": status,
                "provider": "codex",
                "status_generation": generation,
            }
            response = client.post(
                "/terminals/abcd1234/answer", json={"answer": "y", "status_generation": 7}
            )
            assert response.status_code == 409
            service.dispatch_input.assert_not_called()
            service.send_special_key.assert_not_called()


def test_answer_double_tap_is_refused(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "codex",
            "status_generation": 7,
        }
        service.dispatch_input.return_value = 7
        first = client.post(
            "/terminals/abcd1234/answer", json={"answer": "y", "status_generation": 7}
        )
        second = client.post(
            "/terminals/abcd1234/answer", json={"answer": "y", "status_generation": 7}
        )
        assert first.status_code == 200
        assert second.status_code == 409
        service.dispatch_input.assert_called_once()


def test_prompt_keys_are_bound_to_generation(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "codex",
            "status_generation": 7,
        }
        response = client.post(
            "/terminals/abcd1234/answer", json={"answer": "key:Enter", "status_generation": 6}
        )
        assert response.status_code == 409
        service.send_special_key.assert_not_called()
