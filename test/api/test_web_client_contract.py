"""The shipped Web UI's request shapes are accepted by the routes they target.

Round 4 of PR #948: the in-session create started requiring ``caller_id`` and the
Web UI's "Add Agent" button kept posting without one. Both sides had green tests,
because the client test asserted the URL the client builds and the server test
asserted the route refuses that URL: client/server drift the suite could not see.

This module closes that class structurally. It reads the request each client
function builds FROM ``web/src/api.ts`` (the template literal handed to
``fetchJSON``), renders it with sample values the same way the browser would,
and sends it through the real FastAPI app with only the service layer mocked.
A route tightening that breaks a first-party UI action now fails here, in the
Python suite, and a client change that points at a route the server does not
serve fails here too. The parser is deliberately strict: when it cannot find or
read a client function the test fails rather than passing vacuously.
"""

from __future__ import annotations

import re
import urllib.parse
from pathlib import Path
from typing import Dict, Tuple
from unittest.mock import AsyncMock, patch

import pytest

from cli_agent_orchestrator.models.terminal import Terminal

API_TS = Path(__file__).resolve().parents[2] / "web" / "src" / "api.ts"
_TS = "cli_agent_orchestrator.services.terminal_service"


def _template_literal(src: str, start: int) -> Tuple[str, int]:
    """Return the body of the template literal whose opening backtick is at ``start``.

    Tracks ``${ ... }`` nesting and nested template literals, so an optional
    query fragment written as ``${x ? `&k=${x}` : ''}`` is kept whole.
    """
    assert src[start] == "`", src[start : start + 20]
    i, depth, out = start + 1, 0, []
    while i < len(src):
        ch = src[i]
        if depth == 0 and ch == "`":
            return "".join(out), i
        if src.startswith("${", i):
            depth += 1
            out.append("${")
            i += 2
            continue
        if ch == "`" and depth > 0:
            inner, end = _template_literal(src, i)
            out.append("`" + inner + "`")
            i = end + 1
            continue
        if ch == "}" and depth > 0:
            depth -= 1
        out.append(ch)
        i += 1
    raise AssertionError("unterminated template literal")


def client_request(name: str) -> Tuple[str, str]:
    """``(method, url_template)`` for the ``api.<name>`` client function.

    The create calls are ``async`` since they await ``createBudgetMs()`` for
    their deadline (#1047), so the arrow may carry that keyword.
    """
    src = API_TS.read_text(encoding="utf-8")
    head = re.search(
        rf"^\s*{re.escape(name)}:\s*(?:async\s+)?\(.*?\)\s*=>\s*fetchJSON<[^>]*>\(\s*",
        src,
        re.M | re.S,
    )
    assert head, f"api.{name} not found in {API_TS.name}; update this parser with the client"
    template, end = _template_literal(src, head.end())
    tail = src[end : src.find("\n", end)]
    method = re.search(r"method:\s*'([A-Z]+)'", tail)
    return (method.group(1) if method else "GET"), template


def _split_ternary(expr: str) -> Tuple[str, str, str]:
    q = expr.index("?")
    cond, rest = expr[:q], expr[q + 1 :]
    depth = 0
    for i, ch in enumerate(rest):
        if ch == "`":
            depth ^= 1
        elif ch == ":" and depth == 0:
            return cond.strip(), rest[:i].strip(), rest[i + 1 :].strip()
    raise AssertionError(f"ternary without ':' in {expr!r}")


def render(template: str, values: Dict[str, object]) -> str:
    """Render ``template`` as the browser would for ``values`` (missing = undefined)."""
    out, i = [], 0
    while i < len(template):
        if template.startswith("${", i):
            depth, j = 1, i + 2
            while depth:
                if template[j] == "`":
                    _, j = _template_literal(template, j)
                elif template.startswith("${", j):
                    depth += 1
                    j += 1
                elif template[j] == "}":
                    depth -= 1
                j += 1
            out.append(_evaluate(template[i + 2 : j - 1].strip(), values))
            i = j
        else:
            out.append(template[i])
            i += 1
    return "".join(out)


def _evaluate(expr: str, values: Dict[str, object]) -> str:
    if "?" in expr:
        cond, yes, no = _split_ternary(expr)
        branch = yes if values.get(cond) else no
        if branch.startswith("`"):
            return render(branch[1:-1], values)
        return branch.strip("'\"")
    call = re.fullmatch(r"encodeURIComponent\((\w+)\)", expr)
    name = call.group(1) if call else expr
    assert re.fullmatch(r"\w+", name), f"unsupported client expression {expr!r}"
    assert name in values, f"no sample value for client argument {name!r}"
    value = str(values[name])
    return urllib.parse.quote(value, safe="") if call else value


def _created() -> Terminal:
    return Terminal(id="c0ffee01", name="w", provider="claude_code", session_name="cao-sess")


class TestAddAgentButton:
    """``AgentPanel.handleAddAgent`` -> ``api.addTerminalToSession``."""

    def test_the_client_targets_the_operator_form(self):
        method, template = client_request("addTerminalToSession")
        assert method == "POST"
        assert template.startswith("/sessions/${sessionName}/terminals:operator?")
        assert "caller_id" not in template and "caller_ceiling" not in template

    @pytest.mark.parametrize("working_directory", [None, "/home/user/project"])
    def test_the_shipped_request_is_accepted_by_the_real_route(self, client, working_directory):
        method, template = client_request("addTerminalToSession")
        url = render(
            template,
            {
                "sessionName": "cao-sess",
                "provider": "claude_code",
                "agentProfile": "developer",
                **({"workingDirectory": working_directory} if working_directory else {}),
            },
        )
        with patch(f"{_TS}.create_terminal", new=AsyncMock(return_value=_created())) as create:
            response = client.request(method, url)
        assert response.status_code == 201, (url, response.text)
        kwargs = create.call_args.kwargs
        assert kwargs["session_name"] == "cao-sess"
        assert kwargs["agent_profile"] == "developer"
        assert kwargs["provider"] == "claude_code"
        assert kwargs["working_directory"] == working_directory
        # The UI is the operator: it names no caller and the server records the
        # profile's declared ceiling, exactly as POST /sessions does.
        assert not {"caller_id", "delegating_terminal_id", "caller_ceiling"} & set(kwargs)
        # #724, contract ruled on PR #1036: creation is per request and the
        # dashboard opts in, but only when the operator actually typed a path.
        assert kwargs["create_working_directory"] is bool(working_directory)
        assert ("create_working_directory=true" in url) is bool(working_directory)


class TestNewSessionForm:
    """``api.createSession`` -> ``POST /sessions`` (the operator launch)."""

    @pytest.mark.parametrize("working_directory", [None, "/home/user/project"])
    def test_the_shipped_request_is_accepted_by_the_real_route(self, client, working_directory):
        method, template = client_request("createSession")
        url = render(
            template,
            {
                "provider": "claude_code",
                "agentProfile": "developer",
                **({"workingDirectory": working_directory} if working_directory else {}),
            },
        )
        assert method == "POST"
        with patch(
            "cli_agent_orchestrator.api.main.session_service.create_session",
            new=AsyncMock(return_value=_created()),
        ) as create:
            response = client.request(method, url)
        assert response.status_code == 201, (url, response.text)
        kwargs = create.call_args.kwargs
        assert kwargs["agent_profile"] == "developer"
        assert kwargs["working_directory"] == working_directory
        # #724, contract ruled on PR #1036: see TestAddAgentButton above.
        assert kwargs["create_working_directory"] is bool(working_directory)
        assert ("create_working_directory=true" in url) is bool(working_directory)


def test_the_two_create_calls_are_the_only_opt_ins_to_directory_creation():
    """#724: the flag defaults to false server-side, and the fail-fast contract
    the MCP tools document depends on nobody else sending it. Pinned over the
    whole client, so a third opt-in has to be a deliberate decision recorded
    here rather than a silent widening."""
    sending = [
        name
        for name in ("createSession", "addTerminalToSession")
        if "create_working_directory=true" in client_request(name)[1]
    ]
    assert sending == ["createSession", "addTerminalToSession"]
    # The ampersand form appears only in a query string, never in a comment.
    assert API_TS.read_text(encoding="utf-8").count("&create_working_directory=true") == 2


def test_the_parser_fails_loudly_on_an_unknown_client_function():
    with pytest.raises(AssertionError, match="not found"):
        client_request("noSuchClientFunction")


# The keys the phone answer bar sends, read from the component itself so a
# renamed or added key is checked against the route's allowlist here.
MESSAGE_BAR_TSX = API_TS.parent / "components" / "mobile" / "MessageBar.tsx"
PHONE_KEYS = re.findall(r"key: '([A-Za-z0-9-]+)'", MESSAGE_BAR_TSX.read_text(encoding="utf-8"))


class TestPhoneAnswerBarKeys:
    """``MessageBar``'s guarded key replies -> ``api.answerPrompt`` -> ``/answer``."""

    @pytest.fixture(autouse=True)
    def isolate_answered_generation(self):
        from cli_agent_orchestrator.api.main import _answered_generations

        terminal_id = "c0ffee" + "01"
        _answered_generations.pop(terminal_id, None)
        yield
        _answered_generations.pop(terminal_id, None)

    def test_the_client_posts_the_key_route(self):
        method, template = client_request("answerPrompt")
        assert method == "POST"
        assert template == "/terminals/${encodeURIComponent(id)}/answer"
        source = API_TS.read_text(encoding="utf-8")
        assert "body: JSON.stringify({ ...action, status_generation: statusGeneration })" in source
        assert (
            "api.answerPrompt(terminalId, { key: k.key, ...(promptBinding ?? {}) }, statusGeneration)"
            in MESSAGE_BAR_TSX.read_text(encoding="utf-8")
        )
        assert "prompt_digest" in source and "server_run_id" in source

    def test_the_options_route_is_the_bars_only_chip_source(self, client):
        method, template = client_request("getPromptOptions")
        assert (method, template) == ("GET", "/terminals/${encodeURIComponent(id)}/answer-options")
        assert "api.getPromptOptions(terminalId)" in MESSAGE_BAR_TSX.read_text(encoding="utf-8")
        with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
            service.get_terminal.return_value = {
                "status": "waiting_user_answer",
                "provider": "unknown",
                "status_generation": 7,
            }
            service.get_output.return_value = ""
            response = client.get(render(template, {"id": "c0ffee01"}))
            assert response.status_code == 200
            assert response.json()["answers"] == []
            assert response.json()["prompt_digest"]
            assert response.json()["server_run_id"]

    def test_the_answer_bar_sends_the_keys_a_phone_keyboard_lacks(self):
        # Guards the regex above: if it stops matching, the route test below
        # would silently check nothing.
        assert sorted(PHONE_KEYS) == ["Down", "Enter", "Escape", "Up"]

    @pytest.mark.parametrize("key", PHONE_KEYS)
    def test_the_shipped_request_is_accepted_by_the_real_route(self, client, key):
        method, template = client_request("answerPrompt")
        url = render(template, {"id": "c0ffee01"})
        with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
            service.get_terminal.return_value = {
                "status": "waiting_user_answer",
                "provider": "hermes",
                "status_generation": 7,
            }
            service.get_output.return_value = ""
            options = client.get(url.removesuffix("/answer") + "/answer-options").json()
            response = client.request(
                method,
                url,
                json={
                    "key": key,
                    "status_generation": 7,
                    "prompt_digest": options["prompt_digest"],
                    "server_run_id": options["server_run_id"],
                },
            )
        assert response.status_code == 200, (url, response.text)
        assert response.json()["success"] is True
        service.send_special_key.assert_called_once_with("c0ffee01", key)

    def test_answered_generation_does_not_leak_between_cases(self):
        from cli_agent_orchestrator.api.main import _answered_generations

        assert "c0ffee" + "01" not in _answered_generations

    def test_missing_binding_is_a_stale_prompt_conflict(self, client):
        method, template = client_request("answerPrompt")
        url = render(template, {"id": "c0ffee" + "01"})
        with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
            service.get_terminal.return_value = {
                "status": "waiting_user_answer",
                "provider": "hermes",
                "status_generation": 7,
            }
            response = client.request(method, url, json={"key": "Enter", "status_generation": 7})
            assert response.status_code == 409
            assert response.json()["detail"] == "The visible prompt has changed"
            service.send_special_key.assert_not_called()

    def test_a_key_outside_the_tmux_names_is_refused(self, client):
        # Why the bar sends "Escape", not the "Esc" it shows: the route takes
        # tmux key names only and refuses anything else before touching tmux.
        method, template = client_request("answerPrompt")
        url = render(template, {"id": "c0ffee01"})
        with patch("cli_agent_orchestrator.api.main.terminal_service") as service:
            response = client.request(method, url, json={"key": "Esc", "status_generation": 7})
        assert response.status_code == 400, response.text
        service.send_special_key.assert_not_called()
