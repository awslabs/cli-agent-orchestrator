import re
from pathlib import Path
from unittest.mock import call, patch

import pytest

from cli_agent_orchestrator.api.main import _answered_generations
from cli_agent_orchestrator.services.prompt_answer_service import prompt_chip_answers

TERMINAL_ID = "abcd" + "1234"


def bound_post(client, url, *, json):
    if "prompt_digest" not in json and url.endswith("/answer"):
        options = client.get(url.removesuffix("/answer") + "/answer-options")
        if options.status_code == 200 and "prompt_digest" in options.json():
            json = {
                **json,
                "prompt_digest": options.json()["prompt_digest"],
                "server_run_id": options.json()["server_run_id"],
            }
    return client.post(url, json=json)


def test_hermes_numbered_clarify_has_no_answer_chips():
    assert prompt_chip_answers("hermes", "Hermes needs your input\n1. One\n2. Two\n3. Three") == []


def test_stale_prompt_binding_refuses_new_prompt_with_same_generation(client):
    terminal_id = "abcd" + "1234"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
            "output_generation": 11,
        }
        service.get_output.return_value = "Approve command A? Choice [o/s/a/D]:"
        options = client.get(f"/terminals/{terminal_id}/answer-options")
        assert options.status_code == 200
        assert options.json()["answers"] == ["o"]
        binding = {
            "prompt_digest": options.json()["prompt_digest"],
            "server_run_id": options.json()["server_run_id"],
        }
        service.get_output.return_value = "Approve command B? Choice [o/s/a/D]:"
        response = bound_post(
            client,
            f"/terminals/{terminal_id}/answer",
            json={"answer": "o", "status_generation": 7, **binding},
        )
        assert response.status_code == 409
        assert response.json()["detail"] == "The visible prompt has changed"
        service.send_special_key.assert_not_called()
        service.dispatch_input.assert_not_called()


def test_arrow_repaint_requires_rebinding_before_enter(client):
    terminal_id = "abcd" + "1234"
    terminal = {
        "status": "waiting_user_answer",
        "provider": "hermes",
        "status_generation": 7,
        "output_generation": 11,
    }
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.side_effect = lambda _: terminal.copy()
        service.get_output.return_value = "Hermes needs your input\n1. One\n2. Two"
        initial = client.get(f"/terminals/{terminal_id}/answer-options").json()
        old_binding = {
            "prompt_digest": initial["prompt_digest"],
            "server_run_id": initial["server_run_id"],
        }
        down = bound_post(
            client,
            f"/terminals/{terminal_id}/answer",
            json={"key": "Down", "status_generation": 7, **old_binding},
        )
        assert down.status_code == 200
        terminal["output_generation"] = 12
        service.get_output.return_value = "Hermes needs your input\n1. One\n❯ 2. Two"
        stale = bound_post(
            client,
            f"/terminals/{terminal_id}/answer",
            json={"key": "Enter", "status_generation": 7, **old_binding},
        )
        assert stale.status_code == 409
        current = client.get(f"/terminals/{terminal_id}/answer-options").json()
        assert current["prompt_digest"] != old_binding["prompt_digest"]
        enter = bound_post(
            client,
            f"/terminals/{terminal_id}/answer",
            json={
                "key": "Enter",
                "status_generation": 7,
                "prompt_digest": current["prompt_digest"],
                "server_run_id": current["server_run_id"],
            },
        )
        assert enter.status_code == 200
        assert service.send_special_key.call_args_list == [
            call(terminal_id, "Down"),
            call(terminal_id, "Enter"),
        ]


def test_prompt_binding_refuses_same_text_replayed_or_server_restart(client):
    terminal_id = "abcd" + "1234"
    terminal = {
        "status": "waiting_user_answer",
        "provider": "hermes",
        "status_generation": 7,
        "output_generation": 11,
    }
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.side_effect = lambda _: terminal.copy()
        service.get_output.return_value = "Choice [o/s/a/D]:"
        options = client.get(f"/terminals/{terminal_id}/answer-options").json()
        binding = {
            "prompt_digest": options["prompt_digest"],
            "server_run_id": options["server_run_id"],
        }
        terminal["output_generation"] = 12
        for changed in ({}, {"server_run_id": "different-run"}):
            response = bound_post(
                client,
                f"/terminals/{terminal_id}/answer",
                json={"key": "Enter", "status_generation": 7, **binding, **changed},
            )
            assert response.status_code == 409
            assert response.json()["detail"] == "The visible prompt has changed"
        service.send_special_key.assert_not_called()
        terminal["output_generation"] = 11
        response = bound_post(
            client,
            f"/terminals/{terminal_id}/answer",
            json={"key": "Enter", "status_generation": 7, **binding},
        )
        assert response.status_code == 200
        service.send_special_key.assert_called_once_with(terminal_id, "Enter")


def test_server_run_id_refuses_unchanged_output_and_generation(client):
    terminal_id = "abcd" + "1234"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
            "output_generation": 11,
        }
        service.get_output.return_value = "Choice [o/s/a/D]:"
        options = client.get(f"/terminals/{terminal_id}/answer-options").json()
        response = client.post(
            f"/terminals/{terminal_id}/answer",
            json={
                "key": "Enter",
                "status_generation": 7,
                "prompt_digest": options["prompt_digest"],
                "server_run_id": "different-run",
            },
        )
        assert response.status_code == 409
        assert response.json()["detail"] == "The visible prompt has changed"
        service.send_special_key.assert_not_called()


@pytest.mark.parametrize(
    "binding",
    [
        {},
        {"prompt_digest": "digest"},
        {"server_run_id": "run"},
    ],
)
def test_missing_or_partial_binding_refused_before_send(client, binding):
    terminal_id = "abcd" + "1234"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "Choice [o/s/a/D]:"
        response = client.post(
            f"/terminals/{terminal_id}/answer",
            json={
                "answer": "o",
                "status_generation": 7,
                **binding,
            },
        )
        assert response.status_code == 409
        assert response.json()["detail"] == "The visible prompt has changed"
        service.dispatch_input.assert_not_called()
        service.send_special_key.assert_not_called()


def test_chip_mapping_uses_the_same_output_read_as_its_digest(client):
    terminal_id = "abcd" + "1234"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        initial = "Choice [o/s/a/D]:"
        service.get_output.side_effect = [initial, initial, "Proceed? [y/N]"]
        options = client.get(f"/terminals/{terminal_id}/answer-options").json()
        response = client.post(
            f"/terminals/{terminal_id}/answer",
            json={
                "answer": "o",
                "status_generation": 7,
                "prompt_digest": options["prompt_digest"],
                "server_run_id": options["server_run_id"],
            },
        )
        assert response.status_code == 200
        assert service.get_output.call_count == 2
        service.dispatch_input.assert_called_once()


def test_stale_hermes_approval_does_not_offer_once_for_live_yes_no(client):
    output = (
        "Choice [o/s/a/D]: o\n✓ Allowed once\nDone\nseparator\nmodel\n"
        "status\nfooter\nready\nmore\nProceed with action? [y/N]"
    )
    assert prompt_chip_answers("hermes", output) == []
    assert prompt_chip_answers("hermes", output + "\nChoice [o/s/a/D]:") == ["o"]
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = output
        response = bound_post(
            client,
            f"/terminals/{'abcd' + '1234'}/answer",
            json={"answer": "o", "status_generation": 7},
        )
        assert response.status_code == 422
        assert response.json()["detail"]["kind"] == "unsupported_prompt_answer"
        service.dispatch_input.assert_not_called()


def test_recent_answered_hermes_approval_does_not_answer_live_yes_no(client):
    terminal_id = "abcd" + "1234"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        for intervening in ("", "✓ Allowed once\n", "✓ Allowed once\nDone\n"):
            output = "Choice [o/s/a/D]: o\n" + intervening + "Proceed with action? [y/N]"
            service.get_output.return_value = output
            assert prompt_chip_answers("hermes", output) == []
            options = client.get(f"/terminals/{terminal_id}/answer-options")
            assert options.status_code == 200
            assert options.json()["answers"] == []
            response = bound_post(
                client,
                f"/terminals/{terminal_id}/answer",
                json={"answer": "o", "status_generation": 7},
            )
            assert response.status_code == 422
            assert response.json()["detail"]["kind"] == "unsupported_prompt_answer"
        service.dispatch_input.assert_not_called()


def test_recent_hermes_approval_does_not_override_other_yes_no_questions(client):
    terminal_id = "abcd" + "1234"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        for token in ("[y/N]", "[Y/n]", "(y/n)", "(yes/no)", "(YES/NO)"):
            output = "Choice [o/s/a/D]: o\n✓ Allowed once\nOverwrite file? " + token + "  "
            service.get_output.return_value = output
            assert prompt_chip_answers("hermes", output) == []
            options = client.get(f"/terminals/{terminal_id}/answer-options")
            assert options.status_code == 200
            assert options.json()["answers"] == []
            response = bound_post(
                client,
                f"/terminals/{terminal_id}/answer",
                json={"answer": "o", "status_generation": 7},
            )
            assert response.status_code == 422
            assert response.json()["detail"]["kind"] == "unsupported_prompt_answer"
        service.dispatch_input.assert_not_called()


def test_hermes_approval_does_not_override_later_yes_no_with_suffix(client):
    terminal_id = "abcd" + "1234"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        for prompt in (
            "Proceed with deletion? [y/N]: ",
            "Proceed with deletion? (y/N):",
            "Proceed with deletion? [y/N] (default: n)",
            "Overwrite file? y/N",
        ):
            output = "Choice [o/s/a/D]: o\n✓ Allowed once\n" + prompt
            service.get_output.return_value = output
            assert prompt_chip_answers("hermes", output) == []
            options = client.get(f"/terminals/{terminal_id}/answer-options")
            assert options.status_code == 200
            assert options.json()["answers"] == []
            response = bound_post(
                client,
                f"/terminals/{terminal_id}/answer",
                json={"answer": "o", "status_generation": 7},
            )
            assert response.status_code == 422
            assert response.json()["detail"]["kind"] == "unsupported_prompt_answer"
        service.dispatch_input.assert_not_called()


def test_later_yes_no_blocks_once_even_without_answered_approval(client):
    terminal_id = "abcd" + "1234"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        for prompt in (
            "Overwrite file? [y/N]: ",
            "Overwrite file? (y/N):",
            "Overwrite file? [y/N] (default: n)",
            "Overwrite file? y/N",
        ):
            output = "Choice [o/s/a/D]:\n" + prompt
            service.get_output.return_value = output
            assert prompt_chip_answers("hermes", output) == []
            response = bound_post(
                client,
                f"/terminals/{terminal_id}/answer",
                json={"answer": "o", "status_generation": 7},
            )
            assert response.status_code == 422
            assert response.json()["detail"]["kind"] == "unsupported_prompt_answer"
        service.dispatch_input.assert_not_called()


def test_answered_hermes_approval_alone_never_offers_once(client):
    output = "Choice [o/s/a/D]: o\n✓ Allowed once"
    assert prompt_chip_answers("hermes", output) == []
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = output
        response = bound_post(
            client,
            f"/terminals/{'abcd' + '1234'}/answer",
            json={"answer": "o", "status_generation": 7},
        )
        assert response.status_code == 422
        assert response.json()["detail"]["kind"] == "unsupported_prompt_answer"
        service.dispatch_input.assert_not_called()


def test_old_hermes_approval_cannot_authorize_new_unmarked_prompt(client):
    terminal_id = "abcd" + "1234"
    output = (
        "Choice [o/s/a/D]: o\n✓ Allowed once\n"
        + "\n".join(f"output line {index}" for index in range(9))
        + "\nAllow once   Allow always   Reject"
    )
    assert prompt_chip_answers("hermes", output) == []
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = output
        options = client.get(f"/terminals/{terminal_id}/answer-options")
        assert options.status_code == 200
        assert options.json()["answers"] == []
        response = bound_post(
            client,
            f"/terminals/{terminal_id}/answer",
            json={"answer": "o", "status_generation": 7},
        )
        assert response.status_code == 422
        assert response.json()["detail"]["kind"] == "unsupported_prompt_answer"
        service.dispatch_input.assert_not_called()


def test_codex_approval_with_terminal_escapes_has_chips():
    for footer in (
        "Press \x1b[1menter\x1b[0m to confirm or esc to cancel",
        "Press enter to\x1b[2Cconfirm or esc to cancel",
    ):
        output = (
            "› 1. Yes, proceed (y)\n  2. No, and tell Codex what to do differently (esc)\n" + footer
        )
        assert prompt_chip_answers("codex", output) == ["y", "n"]


@pytest.mark.parametrize("answer", ["1", "2", "3", "4"])
def test_hermes_numbered_digit_refuses_without_spending_generation(client, answer):
    terminal_id = "abcd" + "1234"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = (
            "\x1b[32mHermes needs your input\x1b[0m\n1. One\n2. Two\n3. Three"
        )
        response = bound_post(
            client,
            f"/terminals/{terminal_id}/answer",
            json={"answer": answer, "status_generation": 7},
        )
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert detail["kind"] == "hermes_numbered_answer_unavailable"
        assert "arrow keys" in detail["message"]
        assert "live terminal" in detail["message"]
        service.send_special_key.assert_not_called()
        service.dispatch_input.assert_not_called()
        retry = bound_post(
            client, f"/terminals/{terminal_id}/answer", json={"key": "Down", "status_generation": 7}
        )
        assert retry.status_code == 200
        service.send_special_key.assert_called_once_with(terminal_id, "Down")


def test_old_hermes_clarify_does_not_mislabel_live_approval_digit(client):
    terminal_id = "abcd" + "1234"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "Hermes needs your input\n1. One\nChoice [o/s/a/D]:"
        response = bound_post(
            client,
            f"/terminals/{terminal_id}/answer",
            json={"answer": "1", "status_generation": 7},
        )
        assert response.status_code == 422
        assert response.json()["detail"]["kind"] == "unsupported_prompt_answer"
        service.send_special_key.assert_not_called()
        service.dispatch_input.assert_not_called()


def test_old_hermes_clarify_outside_window_does_not_mislabel_digit(client):
    terminal_id = "abcd" + "1234"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = (
            "Hermes needs your input\n1. One\n"
            + "\n".join(f"output line {index}" for index in range(31))
            + "\nReady for the next command."
        )
        response = bound_post(
            client,
            f"/terminals/{terminal_id}/answer",
            json={"answer": "1", "status_generation": 7},
        )
        assert response.status_code == 422
        assert response.json()["detail"]["kind"] == "unsupported_prompt_answer"
        service.send_special_key.assert_not_called()
        service.dispatch_input.assert_not_called()


def test_hermes_numbered_marker_split_by_sgr_still_refuses_digit(client):
    terminal_id = "abcd" + "1234"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "\x1b[32mHermes needs\x1b[0m your input\n1. One\n2. Two"
        response = bound_post(
            client,
            f"/terminals/{terminal_id}/answer",
            json={"answer": "1", "status_generation": 7},
        )
        assert response.status_code == 422
        assert response.json()["detail"]["kind"] == "hermes_numbered_answer_unavailable"
        service.send_special_key.assert_not_called()
        service.dispatch_input.assert_not_called()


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
        response = bound_post(
            client,
            f"/terminals/{TERMINAL_ID}/answer",
            json={"answer": answer, "status_generation": 7},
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
            response = bound_post(
                client,
                f"/terminals/{TERMINAL_ID}/answer",
                json={"answer": "y", "status_generation": 7},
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
        service.get_output.return_value = ""
        response = bound_post(
            client, f"/terminals/{TERMINAL_ID}/answer", json={"answer": "n", "status_generation": 7}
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
        response = bound_post(
            client, f"/terminals/{TERMINAL_ID}/answer", json={"answer": "n", "status_generation": 7}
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
        response = bound_post(
            client, f"/terminals/{TERMINAL_ID}/answer", json={"answer": "n", "status_generation": 7}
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
        response = bound_post(
            client, f"/terminals/{TERMINAL_ID}/answer", json={"answer": "3", "status_generation": 7}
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
            [],
        ),
        ("hermes", "Hermes needs your input\n1. One\n2. Two", []),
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
        response = client.get(f"/terminals/{TERMINAL_ID}/answer-options")
        assert response.status_code == 200
        assert response.json()["answers"] == expected
        assert response.json()["prompt_digest"]
        assert response.json()["server_run_id"]


def test_stale_clarify_does_not_override_new_approval(client):
    output = "Hermes needs your input\n1. Alpha\n2. Beta\nOther (type below)\nChoice [o/s/a/D]:"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = output
        response = client.get(f"/terminals/{TERMINAL_ID}/answer-options")
        assert response.json()["answers"] == ["o"]


def test_answer_options_require_waiting_status(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "processing",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "Choice [o/s/D]:"
        response = client.get(f"/terminals/{TERMINAL_ID}/answer-options")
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
        response = bound_post(
            client,
            f"/terminals/{TERMINAL_ID}/answer",
            json={"answer": answer, "status_generation": 7},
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
        service.get_output.return_value = ""
        first = bound_post(
            client,
            f"/terminals/{TERMINAL_ID}/answer",
            json={"key": "Enter", "status_generation": 7},
        )
        retry = bound_post(
            client,
            f"/terminals/{TERMINAL_ID}/answer",
            json={"key": "Enter", "status_generation": 7},
        )
        assert (first.status_code, retry.status_code) == (409, 200)


def test_navigation_does_not_spend_generation(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = ""
        navigate = bound_post(
            client, f"/terminals/{TERMINAL_ID}/answer", json={"key": "Down", "status_generation": 7}
        )
        commit = bound_post(
            client,
            f"/terminals/{TERMINAL_ID}/answer",
            json={"key": "Enter", "status_generation": 7},
        )
        replay = bound_post(
            client,
            f"/terminals/{TERMINAL_ID}/answer",
            json={"key": "Enter", "status_generation": 7},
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
            bound_post(
                client,
                f"/terminals/{TERMINAL_ID}/answer",
                json={"answer": "o", "status_generation": 7},
            )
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
        first = bound_post(
            client, f"/terminals/{TERMINAL_ID}/answer", json={"answer": "o", "status_generation": 7}
        )
        second = bound_post(
            client, f"/terminals/{TERMINAL_ID}/answer", json={"answer": "o", "status_generation": 7}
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
        first = bound_post(
            client, f"/terminals/{TERMINAL_ID}/answer", json={"answer": "o", "status_generation": 7}
        )
        retry = bound_post(
            client, f"/terminals/{TERMINAL_ID}/answer", json={"answer": "o", "status_generation": 7}
        )
        assert first.status_code == 500
        assert isinstance(first.json()["detail"], str)
        assert retry.status_code == 409


@pytest.mark.parametrize(
    "kind, retry_status",
    [
        # The key types nothing: the same prompt can be answered again.
        ("invalid_params", 200),
        ("not_found", 200),
        # It may have been typed (``unavailable`` is known only for terminal.send): the answer
        # counts as spent.
        ("unavailable", 409),
        ("internal", 409),
    ],
)
def test_a_key_the_herdr_core_refuses_to_type_leaves_the_prompt_answerable(
    client, kind, retry_status
):
    """Through the real ``HerdrAppBackend.send_special_key`` over a fake herdr-core."""
    from test.backends.fake_hc import FakeHc

    from cli_agent_orchestrator.backends.herdr_app_backend import (
        HerdrAppBackend,
        cao_home_label,
    )
    from cli_agent_orchestrator.clients.hc_rpc import HcRpcError

    hc = FakeHc()
    hc.add_terminal(
        {
            "cao.managed": "1",
            "cao.home": cao_home_label(),
            "cao.session": "cao-a",
            "cao.window": "w1",
            "cao.terminal_id": TERMINAL_ID,
        },
        name=f"cao-{TERMINAL_ID}",
    )
    real_call = hc.call
    refusals = [HcRpcError(kind, "terminal.keys refused")]

    def call(method, params=None, timeout=10.0):
        if method == "terminal.keys" and refusals:
            raise refusals.pop()
        return real_call(method, params, timeout)

    hc.call = call  # type: ignore[method-assign]
    backend = HerdrAppBackend(herdr_app_session="cao", client=hc)

    def send_special_key(terminal_id, key):
        backend.send_special_key("cao-a", "w1", key)
        return True

    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = ""
        service.send_special_key.side_effect = send_special_key
        first = bound_post(
            client,
            f"/terminals/{TERMINAL_ID}/answer",
            json={"key": "Enter", "status_generation": 7},
        )
        retry = bound_post(
            client,
            f"/terminals/{TERMINAL_ID}/answer",
            json={"key": "Enter", "status_generation": 7},
        )
    assert first.status_code == 500
    assert retry.status_code == retry_status


def test_answer_double_tap_is_refused(client):
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "codex",
            "status_generation": 7,
        }
        service.get_output.return_value = "› 1. Yes, proceed (y)\n  3. No, and tell Codex what to do differently (esc)\n  Press enter to confirm or esc to cancel"
        first = bound_post(
            client, f"/terminals/{TERMINAL_ID}/answer", json={"answer": "y", "status_generation": 7}
        )
        second = bound_post(
            client, f"/terminals/{TERMINAL_ID}/answer", json={"answer": "y", "status_generation": 7}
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
        response = bound_post(
            client,
            f"/terminals/{TERMINAL_ID}/answer",
            json={"key": "Enter", "status_generation": 6},
        )
        assert response.status_code == 409
        service.send_special_key.assert_not_called()


@pytest.mark.parametrize(
    "answer,provider,output",
    [
        ("3", "claude_code", "❯ 1. Yes\n  2. Yes, and remember\n  3. No"),
        ("typed answer", "hermes", "Hermes needs your input\n1. One\n2. Other (type your answer)"),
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
        response = bound_post(
            client,
            f"/terminals/{TERMINAL_ID}/answer",
            json={"answer": answer, "status_generation": 7},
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
            response = bound_post(
                client, f"/terminals/{TERMINAL_ID}/answer", json={**body, "status_generation": 7}
            )
            assert response.status_code == 400
        service.send_special_key.assert_not_called()


def test_concurrent_double_tap_sends_only_once(client):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event

    from cli_agent_orchestrator.api.main import _hold_prompt_answer_lock

    started = Event()
    second_acquiring = Event()
    release = Event()
    acquire_count = 0

    @contextmanager
    def observed_lock(terminal_id):
        nonlocal acquire_count
        acquire_count += 1
        if acquire_count == 2:
            second_acquiring.set()
        with _hold_prompt_answer_lock(terminal_id):
            yield

    with (
        patch("cli_agent_orchestrator.api.main.terminal_service") as service,
        patch("cli_agent_orchestrator.api.main._hold_prompt_answer_lock", observed_lock),
    ):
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
        options = client.get(f"/terminals/{TERMINAL_ID}/answer-options").json()
        answer_body = {
            "answer": "o",
            "status_generation": 7,
            "prompt_digest": options["prompt_digest"],
            "server_run_id": options["server_run_id"],
        }
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(
                client.post,
                f"/terminals/{TERMINAL_ID}/answer",
                json=answer_body,
            )
            assert started.wait(5)
            second = executor.submit(
                client.post,
                f"/terminals/{TERMINAL_ID}/answer",
                json=answer_body,
            )
            try:
                assert second_acquiring.wait(5)
            finally:
                release.set()
            assert sorted([first.result().status_code, second.result().status_code]) == [200, 409]
        service.dispatch_input.assert_called_once()


def test_answers_to_different_terminals_do_not_wait_for_each_other(client):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    first_started = Event()
    release_first = Event()
    first_id = "abcd" + "1234"
    second_id = "beef" + "1234"
    with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
        service.get_terminal.return_value = {
            "status": "waiting_user_answer",
            "provider": "hermes",
            "status_generation": 7,
        }
        service.get_output.return_value = "[o]nce | [s]ession"

        def blocked_send(terminal_id, *_args, **_kwargs):
            if terminal_id == first_id:
                first_started.set()
                assert release_first.wait(5)

        service.dispatch_input.side_effect = blocked_send
        options = client.get(f"/terminals/{first_id}/answer-options").json()
        answer_body = {
            "answer": "o",
            "status_generation": 7,
            "prompt_digest": options["prompt_digest"],
            "server_run_id": options["server_run_id"],
        }
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(
                client.post,
                f"/terminals/{first_id}/answer",
                json=answer_body,
            )
            try:
                assert first_started.wait(5)
                second = executor.submit(
                    client.post,
                    f"/terminals/{second_id}/answer",
                    json=answer_body,
                )
                assert second.result(timeout=2).status_code == 200
            finally:
                release_first.set()
            assert first.result(timeout=5).status_code == 200
