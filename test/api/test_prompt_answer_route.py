import re
from pathlib import Path
from test.providers.test_hermes_provider_unit import HERMES_WAITING_CLARIFY_OUTPUT
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.api.main import _answered_generations
from cli_agent_orchestrator.services.prompt_answer_service import prompt_chip_answers


def test_hermes_boxed_choices_and_terminal_escapes(client):
    for output in (
        HERMES_WAITING_CLARIFY_OUTPUT,
        HERMES_WAITING_CLARIFY_OUTPUT.replace("│ ❯ 1.", "│ \x1b[31m❯ 1.\x1b[0m").replace(
            "│   2.", "\x1b[2K│   2."
        ),
    ):
        assert prompt_chip_answers("hermes", output) == ["1", "2", "3"]
        with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
            service.get_terminal.return_value = {
                "status": "waiting_user_answer",
                "provider": "hermes",
                "status_generation": 7,
            }
            service.get_output.return_value = output
            response = client.post(
                "/terminals/abcd1234/answer", json={"answer": "2", "status_generation": 7}
            )
            assert response.status_code == 200
            assert [call.args[1] for call in service.send_special_key.call_args_list] == [
                "Down",
                "Enter",
            ]
            _answered_generations.clear()


def test_hermes_digit_from_second_row_selects_tapped_row(client):
    terminal_id = "a" * 8
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "Hermes needs your input\n  1. One\n❯ 2. Two\n  3. Three"
        response = client.post(
            f"/terminals/{terminal_id}/answer", json={"answer": "2", "status_generation": 7}
        )
        assert response.status_code == 200
        assert [call.args[1] for call in service.send_special_key.call_args_list] == ["Enter"]


def test_hermes_partial_redraw_refuses_stale_cursor(client):
    terminal_id = "a" * 8
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = (
            "Hermes needs your input\n❯ 1. One\n  2. Two\n  3. Three\n"
            "\x1b[5A\x1b[2C \x1b[1B\x1b[1D❯"
        )
        response = client.post(
            f"/terminals/{terminal_id}/answer", json={"answer": "2", "status_generation": 7}
        )
        assert response.status_code == 409
        service.send_special_key.assert_not_called()


def test_hermes_cursor_glyph_after_footer_refuses_redraw(client):
    terminal_id = "a" * 8
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = HERMES_WAITING_CLARIFY_OUTPUT + "\n❯"
        response = client.post(
            f"/terminals/{terminal_id}/answer", json={"answer": "2", "status_generation": 7}
        )
        assert response.status_code == 409
        service.send_special_key.assert_not_called()


def test_hermes_partial_window_ghost_refuses_cursor(client):
    terminal_id = "a" * 8
    rows = "❯ 1. ghost\n1. One\n2. Two\n3. Three\n"
    tail = rows + "z" * (32768 - len(rows))
    output = "Hermes needs your input\n" + "z" * 100 + tail
    assert output[-32768:].startswith("❯ 1. ghost")
    assert prompt_chip_answers("hermes", output) == ["1", "2", "3"]
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = output
        response = client.post(
            f"/terminals/{terminal_id}/answer", json={"answer": "3", "status_generation": 7}
        )
        assert response.status_code == 409
        service.send_special_key.assert_not_called()


@pytest.mark.parametrize(
    "output,answer,keys",
    [
        ("Hermes needs your input\n❯ 1. One\n2. Two\n3. Three", "3", ["Down", "Down", "Enter"]),
        ("Hermes needs your input\n1. One\n❯ 2. Two\n3. Three", "1", ["Up", "Enter"]),
        ("Hermes needs your input\n1. One\n2. Two\n❯ 3. Three", "2", ["Up", "Enter"]),
        ("1. One\n❯ 2. Two\n↑/↓ to select", "1", ["Up", "Enter"]),
    ],
)
def test_hermes_full_repaint_moves_from_visible_row(client, output, answer, keys):
    terminal_id = "a" * 8
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = output
        response = client.post(
            f"/terminals/{terminal_id}/answer", json={"answer": answer, "status_generation": 7}
        )
        assert response.status_code == 200
        assert [call.args[1] for call in service.send_special_key.call_args_list] == keys
        _answered_generations.clear()


def test_hermes_digit_without_cursor_refuses_to_guess(client):
    terminal_id = "a" * 8
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "Hermes needs your input\n1. One\n2. Two"
        response = client.post(
            f"/terminals/{terminal_id}/answer", json={"answer": "2", "status_generation": 7}
        )
        assert response.status_code == 409
        assert "cursor" in str(response.json()["detail"]).lower()
        service.send_special_key.assert_not_called()
        service.get_output.return_value = "Hermes needs your input\n❯ 1. One\n2. Two"
        retry = client.post(
            f"/terminals/{terminal_id}/answer", json={"answer": "2", "status_generation": 7}
        )
        assert retry.status_code == 200


def test_hermes_digit_from_third_row_moves_up(client):
    terminal_id = "a" * 8
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "Hermes needs your input\n  1. One\n  2. Two\n❯ 3. Three"
        response = client.post(
            f"/terminals/{terminal_id}/answer", json={"answer": "2", "status_generation": 7}
        )
        assert response.status_code == 200
        assert [call.args[1] for call in service.send_special_key.call_args_list] == ["Up", "Enter"]


def test_hermes_other_with_double_space_is_not_a_chip():
    output = "Hermes needs your input\n1. One\n2. Two\n3. Three\n4.  Other (type your answer)"
    assert prompt_chip_answers("hermes", output) == ["1", "2", "3"]


@pytest.mark.parametrize("indent", [100, 242, 250, 253])
def test_hermes_other_with_long_indent_is_not_a_chip(indent):
    output = (
        "Hermes needs your input\n1. One\n2. Two\n3. Three\n"
        + " " * indent
        + "4. Other (type your answer)"
    )
    assert prompt_chip_answers("hermes", output) == ["1", "2", "3"]


def test_hermes_window_does_not_turn_partial_line_into_choice():
    header = "Hermes needs your input\nprose prose "
    rows = "\n1. One\n2. Two\n3. Three\n4. Other (type your answer)"
    filler = "w" * (32768 - len("4. stale\n") - len(rows) - 1) + "\n"
    output = header + "4. stale\n" + filler + rows
    assert output[-32768:].startswith("4. stale\n")
    assert prompt_chip_answers("hermes", output) == ["1", "2", "3"]


def test_hermes_uses_latest_picker():
    old = "Hermes needs your input\n1. One\n2. Two\n3. Three\n4. Four\n"
    new = "Hermes needs your input\n1. New one\n2. New two\n"
    assert prompt_chip_answers("hermes", old + new) == ["1", "2"]


@pytest.mark.parametrize(
    "body",
    [
        " " * 32000,
        "\t" * 32000,
        "\n".join([" " * 255] * 127),
        "\n".join(["│" + " " * 254] * 127),
    ],
)
def test_hermes_long_whitespace_is_bounded(client, body):
    output = "Hermes needs your input\n" + body + "\n1. One\n2. Two\n"
    original_finditer = re.finditer
    examined = []

    def count_input(pattern, text, *args, **kwargs):
        examined.append(text)
        return original_finditer(pattern, text, *args, **kwargs)

    with patch(
        "cli_agent_orchestrator.services.prompt_answer_service.re.finditer", side_effect=count_input
    ):
        assert prompt_chip_answers("hermes", output) == ["1", "2"]
    assert len(examined) == 1
    assert len(examined[0]) <= 32768
    assert max(map(len, examined[0].splitlines())) <= 256
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = output
        response = client.get("/terminals/abcd1234/answer-options")
        assert response.json() == {"answers": ["1", "2"]}


def test_hermes_footer_does_not_admit_stale_numbered_prose():
    assert (
        prompt_chip_answers(
            "hermes", "1. Old\n2. Old\n3. Old\n" + "progress\n" * 30 + "↑/↓ to select"
        )
        == []
    )


def test_codex_p_only_on_current_modal():
    fixture = Path(__file__).parents[1] / "providers/fixtures/codex_approval_edits_raw.txt"
    edits = fixture.read_text()
    stale = "› 1. Yes, proceed (y)\n  2. Yes, and don't ask again (p)\n  3. No, and tell Codex what to do differently (esc)\n  Press enter to confirm or esc to cancel\n"
    assert "p" not in prompt_chip_answers("codex", stale + edits)
    two_row = "› 1. Yes, proceed (y)\n  2. No, and tell Codex what to do differently (esc)\n  Press enter to confirm or esc to cancel"
    assert prompt_chip_answers("codex", stale + two_row) == ["y", "n"]


@pytest.fixture(autouse=True)
def clear_answered_generations():
    _answered_generations.clear()
    yield
    _answered_generations.clear()


@pytest.mark.parametrize(
    ("provider", "answer", "output", "keys", "inputs"),
    [
        (
            "hermes",
            "1",
            "Hermes needs your input\n❯ 1. One\n2. Two\n3. Three\n4. Four",
            ["Enter"],
            [],
        ),
        (
            "hermes",
            "2",
            "Hermes needs your input\n❯ 1. One\n2. Two\n3. Three\n4. Four",
            ["Down", "Enter"],
            [],
        ),
        (
            "hermes",
            "3",
            "Hermes needs your input\n❯ 1. One\n2. Two\n3. Three\n4. Four\n↑/↓ to select",
            ["Down", "Down", "Enter"],
            [],
        ),
        (
            "hermes",
            "4",
            "Hermes needs your input\n❯ 1. One\n2. Two\n3. Three\n4. Four",
            ["Down", "Down", "Down", "Enter"],
            [],
        ),
        ("hermes", "o", "[o]nce | [s]ession", [], ["o"]),
        (
            "codex",
            "n",
            "› 1. Yes, proceed (y)\n  2. Yes, and don't ask again (p)\n  3. No, and tell Codex what to do differently (esc)\n  Press enter to confirm or esc to cancel",
            ["Escape"],
            [],
        ),
        (
            "codex",
            "p",
            "› 1. Yes, proceed (y)\n  2. Yes, and don't ask again (p)\n  3. No, and tell Codex what to do differently (esc)\n  Press enter to confirm or esc to cancel",
            ["p"],
            [],
        ),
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


def test_unknown_provider_never_pastes_an_answer(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "unknown",
            "status_generation": 7,
        }
        response = client.post(
            "/terminals/abcd1234/answer", json={"answer": "n", "status_generation": 7}
        )
        assert response.status_code == 422
        assert response.json()["detail"]["kind"] == "unsupported_prompt_answer"
        service.dispatch_input.assert_not_called()
        service.send_special_key.assert_not_called()


def test_no_chip_on_real_codex_approval_modal_sends_escape_only(client):
    output = (
        Path(__file__).resolve().parents[1] / "providers/fixtures/codex_approval_modal_raw.txt"
    ).read_text(encoding="utf-8")
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "codex",
            "status_generation": 7,
        }
        service.get_output.return_value = output
        response = client.post(
            "/terminals/abcd1234/answer", json={"answer": "n", "status_generation": 7}
        )
        assert response.status_code == 200
        service.send_special_key.assert_called_once_with("abcd1234", "Escape")
        service.dispatch_input.assert_not_called()


def test_historical_codex_modal_is_not_an_active_chip(client):
    output = (
        Path(__file__).resolve().parents[1] / "providers/fixtures/codex_approval_modal_raw.txt"
    ).read_text(encoding="utf-8")
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "codex",
            "status_generation": 7,
        }
        service.get_output.return_value = output + "\n› ready to type\n"
        response = client.post(
            "/terminals/abcd1234/answer", json={"answer": "n", "status_generation": 7}
        )
        assert response.status_code == 422
        service.send_special_key.assert_not_called()


def test_real_claude_permission_menu_refuses_number_instead_of_entering_first_row(client):
    output = (
        Path(__file__).resolve().parents[1]
        / "providers/fixtures/claude_code_2332_write_permission_prompt_raw.txt"
    ).read_text(encoding="utf-8")
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "claude_code",
            "status_generation": 7,
        }
        service.get_output.return_value = output
        response = client.post(
            "/terminals/abcd1234/answer", json={"answer": "3", "status_generation": 7}
        )
        assert response.status_code == 422
        assert response.json()["detail"]["kind"] == "unsupported_prompt_answer"
        service.send_special_key.assert_not_called()
        service.dispatch_input.assert_not_called()


@pytest.mark.parametrize(
    "provider,output,expected",
    [
        (
            "hermes",
            "Hermes needs your input\n1. One\n2. Two\n3. Three\n4. Four",
            ["1", "2", "3", "4"],
        ),
        ("hermes", "Hermes needs your input\n1. One\n2. Two", ["1", "2"]),
        ("hermes", "[o]nce | [s]ession", ["o"]),
        ("hermes", "Choice [o/s/D]:", ["o"]),
        ("claude_code", "❯ 1. Yes\n  2. Yes, and remember\n  3. No", []),
        ("unknown", "Hermes needs your input", []),
        ("codex", "Continue? y/n", []),
    ],
)
def test_answer_options_are_from_the_server_mapping(client, provider, output, expected):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": provider,
            "status_generation": 7,
        }
        service.get_output.return_value = output
        response = client.get("/terminals/abcd1234/answer-options")
        assert response.status_code == 200
        assert response.json() == {"answers": expected}


def test_stale_clarify_does_not_override_new_approval(client):
    output = "Hermes needs your input\n1. Alpha\n2. Beta\nOther (type below)\nChoice [o/s/a/D]:"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = output
        response = client.get("/terminals/abcd1234/answer-options")
        assert response.json() == {"answers": ["o"]}


def test_answer_options_require_waiting_status(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "processing",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "Choice [o/s/D]:"
        response = client.get("/terminals/abcd1234/answer-options")
        assert response.json() == {"answers": []}
        service.get_output.assert_not_called()


def test_web_chip_labels_equal_server_answer_vocabulary():
    from cli_agent_orchestrator.services.prompt_answer_service import prompt_chip_answers

    source = (
        Path(__file__).resolve().parents[2] / "web/src/components/mobile/MessageBar.tsx"
    ).read_text()
    web_answers = set(
        re.findall(
            r"text: '([^']+)'", source.split("const ANSWERS:", 1)[1].split("const KEYS:", 1)[0]
        )
    )
    codex_modal = (
        Path(__file__).resolve().parents[1] / "providers/fixtures/codex_approval_modal_raw.txt"
    ).read_text(encoding="utf-8")
    server_answers = set(prompt_chip_answers("codex", codex_modal))
    server_answers.update(
        prompt_chip_answers("hermes", "Hermes needs your input\n1. One\n2. Two\n3. Three\n4. Four")
    )
    server_answers.update(prompt_chip_answers("hermes", "Choice [o/s/D]:"))
    assert web_answers == server_answers


@pytest.mark.parametrize("answer", ["3", "no"])
def test_real_claude_menu_refuses_typed_answer_without_any_send(client, answer):
    output = (
        (
            Path(__file__).resolve().parents[1]
            / "providers/fixtures/claude_code_2332_write_permission_prompt_raw.txt"
        )
        .read_bytes()
        .decode("utf-8")
    )
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "claude_code",
            "status_generation": 7,
        }
        service.get_output.return_value = output
        response = client.post(
            "/terminals/abcd1234/answer", json={"answer": answer, "status_generation": 7}
        )
        assert response.status_code == 422
        service.dispatch_input.assert_not_called()
        service.send_special_key.assert_not_called()


def test_blocked_key_does_not_spend_generation(client):
    from cli_agent_orchestrator.services.terminal_service import TerminalInputBlockedError

    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.send_special_key.side_effect = [TerminalInputBlockedError("blocked"), True]
        first = client.post(
            "/terminals/abcd1234/answer", json={"key": "Enter", "status_generation": 7}
        )
        retry = client.post(
            "/terminals/abcd1234/answer", json={"key": "Enter", "status_generation": 7}
        )
        assert (first.status_code, retry.status_code) == (409, 200)


def test_navigation_does_not_spend_generation(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        navigate = client.post(
            "/terminals/abcd1234/answer", json={"key": "Down", "status_generation": 7}
        )
        commit = client.post(
            "/terminals/abcd1234/answer", json={"key": "Enter", "status_generation": 7}
        )
        replay = client.post(
            "/terminals/abcd1234/answer", json={"key": "Enter", "status_generation": 7}
        )
        assert (navigate.status_code, commit.status_code, replay.status_code) == (200, 200, 409)


def test_refusal_before_send_does_not_spend_generation(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "[o]nce | [s]ession"
        service.dispatch_input.side_effect = [ValueError("blocked"), None]
        answers = [
            client.post("/terminals/abcd1234/answer", json={"answer": "o", "status_generation": 7})
            for _ in range(2)
        ]
        assert [response.status_code for response in answers] == [404, 200]


def test_registry_failure_before_dispatch_does_not_spend_generation(client):
    with (
        patch("cli_agent_orchestrator.api.main.terminal_service") as service,
        patch("cli_agent_orchestrator.api.main.get_plugin_registry") as registry,
    ):
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "[o]nce | [s]ession"
        registry.side_effect = [RuntimeError("registry unavailable"), object()]
        first = client.post(
            "/terminals/abcd1234/answer", json={"answer": "o", "status_generation": 7}
        )
        second = client.post(
            "/terminals/abcd1234/answer", json={"answer": "o", "status_generation": 7}
        )
        assert (first.status_code, second.status_code) == (500, 200)
        service.dispatch_input.assert_called_once()


def test_possible_partial_send_is_typed_500_and_spends_generation(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "[o]nce | [s]ession"
        service.dispatch_input.side_effect = RuntimeError("tmux failed")
        first = client.post(
            "/terminals/abcd1234/answer", json={"answer": "o", "status_generation": 7}
        )
        retry = client.post(
            "/terminals/abcd1234/answer", json={"answer": "o", "status_generation": 7}
        )
        assert first.status_code == 500
        assert isinstance(first.json()["detail"], str)
        assert retry.status_code == 409


def test_hermes_key_failure_mid_sequence_spends_generation(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "Hermes needs your input\n❯ 1. One\n2. Two"
        service.send_special_key.side_effect = [True, RuntimeError("tmux failure")]
        failed = client.post(
            "/terminals/abcd1234/answer", json={"answer": "2", "status_generation": 7}
        )
        retry = client.post(
            "/terminals/abcd1234/answer", json={"answer": "2", "status_generation": 7}
        )
        assert (failed.status_code, retry.status_code) == (500, 409)
        assert [call.args[1] for call in service.send_special_key.call_args_list] == [
            "Down",
            "Enter",
        ]


def test_answer_double_tap_is_refused(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "codex",
            "status_generation": 7,
        }
        service.get_output.return_value = "› 1. Yes, proceed (y)\n  3. No, and tell Codex what to do differently (esc)\n  Press enter to confirm or esc to cancel"
        first = client.post(
            "/terminals/abcd1234/answer", json={"answer": "y", "status_generation": 7}
        )
        second = client.post(
            "/terminals/abcd1234/answer", json={"answer": "y", "status_generation": 7}
        )
        assert first.status_code == 200
        assert second.status_code == 409
        service.send_special_key.assert_called_once_with("abcd1234", "y")


def test_prompt_keys_are_bound_to_generation(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "codex",
            "status_generation": 7,
        }
        response = client.post(
            "/terminals/abcd1234/answer", json={"key": "Enter", "status_generation": 6}
        )
        assert response.status_code == 409
        service.send_special_key.assert_not_called()


@pytest.mark.parametrize(
    "answer,provider,output",
    [
        ("3", "claude_code", "❯ 1. Yes\n  2. Yes, and remember\n  3. No"),
        (
            "o",
            "codex",
            "› 1. Yes, proceed (y)\n  3. No, and tell Codex what to do differently (esc)\n  Press enter to confirm or esc to cancel",
        ),
        ("n", "codex", "Continue? y/n"),
    ],
)
def test_unmapped_dialog_answer_is_refused(client, answer, provider, output):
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
        assert response.status_code == 422
        assert response.json()["detail"]["kind"] == "unsupported_prompt_answer"
        service.dispatch_input.assert_not_called()
        service.send_special_key.assert_not_called()


def test_keys_allowlist_and_mutual_exclusivity(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        for body in (
            {"key": "C-c"},
            {"key": "Enter", "answer": "key:Enter"},
            {"answer": "x", "key": "Down"},
        ):
            response = client.post(
                "/terminals/abcd1234/answer", json={**body, "status_generation": 7}
            )
            assert response.status_code == 400
        service.send_special_key.assert_not_called()


def test_concurrent_double_tap_sends_only_once(client):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import sleep

    started = Event()
    release = Event()
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "[o]nce | [s]ession"

        def blocked_send(*args, **kwargs):
            started.set()
            assert release.wait(5)

        service.dispatch_input.side_effect = blocked_send
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(
                client.post,
                "/terminals/abcd1234/answer",
                json={"answer": "o", "status_generation": 7},
            )
            assert started.wait(5)
            second = executor.submit(
                client.post,
                "/terminals/abcd1234/answer",
                json={"answer": "o", "status_generation": 7},
            )
            sleep(0.1)
            release.set()
            assert sorted([first.result().status_code, second.result().status_code]) == [200, 409]
        service.dispatch_input.assert_called_once()
