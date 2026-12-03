"""Unit tests for the in-band provider-error classifier (issue #638).

The classifier exists so a step whose "output" is a provider refusal is reported
FAILED instead of COMPLETED. Its whole value is its CONSERVATISM, so most of what
follows pins the negatives: what it must refuse to classify.
"""

from __future__ import annotations

import re

import pytest

from cli_agent_orchestrator.services.provider_error_classifier import (
    KIND_PROVIDER_ERROR,
    PROVIDER_ERROR_MAX_CHARS,
    ProviderErrorSignature,
    classify_provider_error,
)

# The verbatim shape from the issue report, plus one per shipped refusal family.
# Each case names the adapter that actually emits the shape; the classifier must
# not treat common vocabulary in another adapter's answer as provider chrome.
_REFUSALS = (
    (
        "codex",
        "API Error (openai.gpt-5.6-terra): 400 Invocation of model ID "
        "openai.gpt-5.6-terra isn't supported.",
    ),
    ("codex", "400 Invocation of model ID gpt-5.6-terra isn't supported."),
    ("codex", "API Error: 401 invalid_api_key"),
    ("grok_cli", "Authentication failed: no credentials configured"),
    ("codex", "Rate limit exceeded, retry after 30s"),
    ("codex", "429: rate limit exceeded"),
    ("kimi_cli", "ConnectionError: upstream refused the connection"),
    ("codex", "Unknown model: gpt-5.6-terra"),
    ("codex", "Invalid model: gpt-5.6-terra"),
    ("codex", "Unsupported model: gpt-5.6-terra"),
    ("codex", "Model gpt-5.6-terra is not supported by this account"),
    # Provider-native chrome captured from real CLI sessions (see the fixtures below):
    # Codex renders upstream refusals on its own `■` / `⚠️ stream error` chrome.
    ("codex", '■ unexpected status 400 Bad Request: {"code":20015}'),
    ("codex", '⚠️ stream error: unexpected status 400 Bad Request: {"code":20015}'),
    # Daybreak / content-filter refusals use Codex's `ⓘ` info cell. Not captured;
    # see _CODEX_DAYBREAK_BODY.
    (
        "codex",
        "ⓘ This content can’t be shown\n"
        "  We take extra care with some cybersecurity requests. If you’re doing authorized security work, apply for Daybreak to get\n"
        "  broader access.\n"
        "  Learn more: https://help.openai.com/en/articles/20001326\n"
        "  Apply for Daybreak: https://chatgpt.com/admin/status-and-access",
    ),
    ("codex", "ⓘ This content can't be shown"),
)

_NON_REFUSALS = (
    # A legitimate ANSWER quoting an error signature — not the FIRST line, so the
    # anchoring guard rejects it before the signature table runs.
    ("codex", "Here is the handler you asked for:\n\nAPI Error: 401 invalid_api_key"),
    # ... and ordinary prose about errors, without the provider chrome.
    ("codex", "API Error handling should preserve context."),
    ("codex", "API Error: none found - all 42 endpoints return 2xx."),
    ("codex", "API Error: 200 endpoints were audited; none failed."),
    ("codex", "API Error: 123 is not an HTTP status class."),
    ("codex", "429"),
    ("claude_code", "Rate limiting protects APIs from burst traffic."),
    ("codex", "Unknown model types use the fallback serializer."),
    ("claude_code", "Rate limit exceeded."),
    ("claude_code", "Quota exceeded."),
    ("codex", "rate_limit = 100"),
    ("codex", "Unknown model 'placeholder' is a useful teaching example."),
    ("claude_code", "Authentication failed."),
    ("claude_code", "Authentication failed is an expected unit-test outcome."),
    ("claude_code", "Invalid API key is the message users see."),
    ("codex", "Model weights not found."),
    ("codex", "Model validation is not supported."),
    ("codex", "Model gpt-5 is not supported because this sentence is fictional."),
    ("claude_code", "Unknown model 'gpt-4o-mini'"),
    ("codex", "The function returns None when the request fails."),
    # The `unexpected status` signature is provider-native chrome, not vocabulary:
    # without the `■`/`⚠️` bullet it is not provider-owned evidence.
    ("codex", "unexpected status 400 Bad Request: bad model"),
    # A leading assistant marker is not the error chrome (Codex never prefixes one).
    ("codex", "• ■ unexpected status 400 Bad Request: bad model"),
    # The three refusal-heading rows below already hold on main; they keep
    # content_filtered from widening.
    ("codex", "• ⓘ This content can’t be shown"),
    # Plain prose without the `ⓘ` chrome is not provider-owned evidence.
    ("codex", "This content can't be shown"),
    # Scoped to codex only.
    ("claude_code", "ⓘ This content can’t be shown"),
    # Non-error statuses are not refusals even under the real chrome.
    ("codex", "■ unexpected status 200 OK"),
    ("kiro_cli", "API Error: 401 invalid_api_key"),
    ("q_cli", "API Error: 401 invalid_api_key"),
    (None, ""),
    (None, None),
)


@pytest.mark.parametrize(("provider", "output"), _REFUSALS)
def test_known_provider_refusals_are_classified(provider, output):
    match = classify_provider_error(provider, output)
    assert match is not None
    assert match.kind == KIND_PROVIDER_ERROR
    assert match.line  # the raw matched line travels for the failure message


@pytest.mark.parametrize(("provider", "output"), _NON_REFUSALS)
def test_non_refusals_are_never_classified(provider, output):
    assert classify_provider_error(provider or "codex", output) is None


def test_long_output_is_out_of_scope_however_it_begins():
    """Acceptance criterion 4: the length bound is a guard in its own right."""
    long_answer = "API Error: " + ("detail " * 200)
    assert len(long_answer) > PROVIDER_ERROR_MAX_CHARS
    assert classify_provider_error("codex", long_answer) is None


def test_only_the_first_non_empty_line_can_match():
    provider, refusal = _REFUSALS[0]
    assert classify_provider_error(provider, "\n\n" + refusal) is not None
    assert classify_provider_error(provider, "ok\n" + refusal) is None


def test_full_bounded_output_travels_as_detail():
    output = "API Error: 401 invalid_api_key\nsecond line keeps provider detail"
    match = classify_provider_error("codex", output)
    assert match is not None
    assert match.line == "API Error: 401 invalid_api_key"
    assert match.detail == output


def test_a_provider_scoped_row_is_only_eligible_for_its_provider():
    """``providers=`` is reachable, so a row can be narrowed to one adapter."""
    scoped = ProviderErrorSignature("scoped", re.compile(r"NOPE"), ("one",))
    assert scoped.applies_to("one") is True
    assert scoped.applies_to("two") is False


def test_provider_scope_is_enforced_through_classifier():
    """The production entry point, not only ``applies_to``, enforces the scope."""
    output = "API Error: 401 invalid_api_key"
    assert classify_provider_error("codex", output) is not None
    assert classify_provider_error("kiro_cli", output) is None
    assert classify_provider_error("q_cli", output) is None


def test_markerless_provider_context_is_conservative():
    """A provider whose answers are unmarked cannot establish provider ownership.

    The two-argument API still classifies a trusted signature; the production
    three-argument path must degrade to the pre-fix behaviour because an answer
    and provider chrome can be textually identical for grok_cli.
    """
    model_error = "Unknown model: a model type absent from the serializer registry."
    auth_error = "Authentication failed: no credentials configured"

    assert classify_provider_error("grok_cli", model_error) is not None
    assert (
        classify_provider_error("grok_cli", model_error, script_output=f"{model_error}\n>") is None
    )
    assert classify_provider_error("grok_cli", auth_error, script_output=f"{auth_error}\n>") is None


def test_marker_aware_three_arg_path_distinguishes_provider_chrome():
    """mcode and kimi now contribute their real response markers to ownership."""
    mcode_error = "Authentication failed: no credentials configured"
    assert (
        classify_provider_error(
            "mcode", mcode_error, script_output=f"› task\n{mcode_error}\n└ Completed in 1s"
        )
        is not None
    )
    assert (
        classify_provider_error(
            "mcode", mcode_error, script_output=f"› task\n● {mcode_error}\n└ Completed in 1s"
        )
        is None
    )

    kimi_error = "ConnectionError: upstream refused the connection"
    assert (
        classify_provider_error("kimi_cli", kimi_error, script_output=f"{kimi_error}\n💫")
        is not None
    )
    assert (
        classify_provider_error("kimi_cli", kimi_error, script_output=f"• {kimi_error}\n💫") is None
    )


def test_context_distinguishes_provider_error_from_assistant_prose():
    """Ownership is decided from the provider's OWN error signal, not marker absence.

    Codex renders an upstream refusal unmarked (on its ``■`` / ``⚠️ stream error``
    chrome), so the same text on the ``•`` assistant marker is an answer.  Claude Code
    instead renders API errors on the same ``⏺``/``●`` bullet it uses for answers, so
    there the ``API Error:`` chrome itself is the signal — a marked occurrence is a
    refusal, not an answer."""
    refusal = "API Error: 404 is the response for an unknown route."

    codex_provider = f"› inspect routes\n{refusal}\n›"
    codex_answer = f"› inspect routes\n• {refusal}\n›"
    assert classify_provider_error("codex", refusal, script_output=codex_provider) is not None
    assert classify_provider_error("codex", refusal, script_output=codex_answer) is None

    # Real Claude Code renders the API error on the response bullet it also uses for
    # answers (anthropics/claude-code#91345 / #92316), so the marker cannot veto the
    # classification; the narrow ``API Error:`` signature is what keeps this narrow.
    claude_provider = f"⏺ {refusal}\n❯"
    assert (
        classify_provider_error("claude_code", refusal, script_output=claude_provider) is not None
    )


def test_context_uses_the_latest_turn_not_stale_error_history():
    """Multi-turn stability: the old turn's refusal must not taint a later answer,
    and a later provider failure must still be classified after an earlier answer."""
    refusal = "API Error: 404 is the response for an unknown route."

    later_answer = f"› first\n{refusal}\n› retry\n• {refusal}\n›"
    assert classify_provider_error("codex", refusal, script_output=later_answer) is None

    later_failure = f"› first\n• {refusal}\n› retry\n{refusal}\n›"
    assert classify_provider_error("codex", refusal, script_output=later_failure) is not None


def test_real_adapters_extract_and_preserve_ownership():
    """Cross the real extraction boundary the review reproduced, including two turns."""
    from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
    from cli_agent_orchestrator.providers.codex import CodexProvider

    refusal = "API Error: 404 is the response for an unknown route."
    codex = CodexProvider("terminal", "session", "window")
    claude = ClaudeCodeProvider("terminal", "session", "window")

    provider_raw = f"› inspect routes\n{refusal}\n› "
    extracted_provider_error = codex.extract_last_message_from_script(provider_raw)
    assert extracted_provider_error == refusal
    assert (
        classify_provider_error("codex", extracted_provider_error, script_output=provider_raw)
        is not None
    )

    codex_multi_turn = f"› first\n{refusal}\n› retry\n• {refusal}\n› "
    extracted_codex_answer = codex.extract_last_message_from_script(codex_multi_turn)
    assert extracted_codex_answer == f"• {refusal}"
    assert (
        classify_provider_error("codex", extracted_codex_answer, script_output=codex_multi_turn)
        is None
    )

    # Claude Code renders provider errors on the same response bullet as answers
    # (anthropics/claude-code#91345 / #92316), so the extractor returns the raw
    # ``API Error:`` text and it must still classify.
    claude_multi_turn = f"⏺ first answer\n❯ \n⏺ {refusal}\n❯ "
    extracted_claude_error = claude.extract_last_message_from_script(claude_multi_turn)
    assert extracted_claude_error == refusal
    assert (
        classify_provider_error(
            "claude_code", extracted_claude_error, script_output=claude_multi_turn
        )
        is not None
    )


# Verbatim terminal renders captured from real CLI sessions.  The review asked for
# fixtures captured from a live session of each CLI rather than hand-rolled output;
# these are the exact renderings reported upstream, i.e. the shapes CAO's own
# adapters extract from, so they pin the classifier against the real chrome:
#   - Claude Code prints API errors on its ⏺/● response bullet
#     (anthropics/claude-code#91345, anthropics/claude-code#92316);
#   - Codex prints upstream refusals on its own ■ / ⚠️ stream error chrome
#     (openai/codex#6933, openai/codex#4270).
_REAL_CLAUDE_API_ERROR_91345 = (
    "⏺ API Error: 400 Claude Code 2.1.236 does not support this model; version 2.1.251 or\n"
    "  newer is required. Run 'claude update', or update the Claude desktop app, then\n"
    "  try again.\n"
    "❯ "
)
_REAL_CLAUDE_API_ERROR_92316 = (
    "● API Error: 400 invalid params, messages.4.content.1.tool_use.input: "
    "Input should be a valid dictionary (2013)\n"
    "❯ "
)
_REAL_CODEX_UNEXPECTED_STATUS_6933 = (
    "› inspect routes\n"
    "■ unexpected status 400 Bad Request: {\n"
    '  "error": {\n'
    '    "message": "Missing required parameter: \'input[10].id\'.",\n'
    '    "type": "invalid_request_error"\n'
    "  }\n"
    "}\n"
    "› "
)
_REAL_CODEX_STREAM_ERROR_4270 = (
    "› inspect routes\n"
    "⚠️ stream error: unexpected status 400 Bad Request: "
    '{"code":20015,"message":"\\"messages\\" in request are illegal.","data":null}; '
    "retrying 1/5 in 196ms…\n"
    "› "
)


# Not live captures. The layout follows SafetyAccessBlockCell in Codex's
# tui/src/history_cell/notices.rs: "ⓘ <title>" at column 0, body and links
# indented two spaces. The status bar is the 0.160 one used in
# test_codex_completion_footer.py.
_CODEX_DAYBREAK_BODY = (
    "ⓘ This content can’t be shown\n"
    "  We take extra care with some cybersecurity requests. If you’re doing authorized security work, apply for Daybreak to get\n"
    "  broader access.\n"
    "  Learn more: https://help.openai.com/en/articles/20001326\n"
    "  Apply for Daybreak: https://chatgpt.com/admin/status-and-access\n"
)

_CODEX_DAYBREAK_MULTILINE_PROMPT = (
    "› Review the security patch\n"
    "  Check auth boundaries and reply with findings.\n"
    f"{_CODEX_DAYBREAK_BODY}"
    "› \n"
    "  gpt-6 max · /tmp/project                       ⚠ 1 warning · f2 to view\n"
)

_CODEX_DAYBREAK_AFTER_TOOL = (
    "› Review the security patch\n"
    "• Ran git diff --stat\n"
    "  └ 10 files changed\n"
    "\n"
    f"{_CODEX_DAYBREAK_BODY}"
    "› \n"
    "  gpt-6 max · /tmp/project                       ⚠ 1 warning · f2 to view\n"
)

_CODEX_DAYBREAK_SCROLLED_TOOL = (
    "• Ran git diff --stat\n"
    "  └ 10 files changed\n"
    "\n"
    f"{_CODEX_DAYBREAK_BODY}"
    "› \n"
    "  gpt-6 max · /tmp/project                       ⚠ 1 warning · f2 to view\n"
)

_CODEX_DAYBREAK_SCROLLED_BARE = (
    f"{_CODEX_DAYBREAK_BODY}"
    "› \n"
    "  gpt-6 max · /tmp/project                       ⚠ 1 warning · f2 to view\n"
)


@pytest.mark.parametrize(
    ("provider", "raw_capture", "expected_line_start"),
    (
        ("claude_code", _REAL_CLAUDE_API_ERROR_91345, "API Error: 400 Claude Code"),
        ("claude_code", _REAL_CLAUDE_API_ERROR_92316, "API Error: 400 invalid params"),
        ("codex", _REAL_CODEX_UNEXPECTED_STATUS_6933, "■ unexpected status 400"),
        ("codex", _REAL_CODEX_STREAM_ERROR_4270, "⚠️ stream error: unexpected status 400"),
    ),
)
def test_real_cli_captures_are_classified_through_the_adapters(
    provider, raw_capture, expected_line_start
):
    """Cross the REAL extractor boundary with captures of the real CLI chrome.

    This is the regression the review reproduced: the refusal text sits where the
    model's answer belongs, so an ownership guard keyed on marker ABSENCE misses the
    real renderings.  Claude Code marks the error on its response bullet; Codex uses
    its own ``■`` / ``⚠️ stream error`` chrome.  Both must classify.
    """
    from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
    from cli_agent_orchestrator.providers.codex import CodexProvider

    adapter = (
        ClaudeCodeProvider("terminal", "session", "window")
        if provider == "claude_code"
        else CodexProvider("terminal", "session", "window")
    )
    extracted = adapter.extract_last_message_from_script(raw_capture)

    match = classify_provider_error(provider, extracted, script_output=raw_capture)

    assert match is not None
    assert match.slug in ("api_error", "unexpected_status")
    assert match.line.startswith(expected_line_start)


@pytest.mark.parametrize(
    "frame",
    (
        _CODEX_DAYBREAK_MULTILINE_PROMPT,
        _CODEX_DAYBREAK_AFTER_TOOL,
        _CODEX_DAYBREAK_SCROLLED_TOOL,
        _CODEX_DAYBREAK_SCROLLED_BARE,
    ),
)
def test_codex_daybreak_frames_are_classified_through_the_adapter(frame):
    """Cross the real Codex extractor with Daybreak frames written from Codex's
    renderer (see _CODEX_DAYBREAK_BODY): the refusal cell must classify."""
    from cli_agent_orchestrator.providers.codex import CodexProvider

    codex = CodexProvider("terminal", "session", "window")
    extracted = codex.extract_last_message_from_script(frame)

    match = classify_provider_error("codex", extracted, script_output=frame)

    assert match is not None
    assert match.slug == "content_filtered"
    assert match.line.startswith("ⓘ This content can’t be shown")


def _rendered(stream: str, columns: int = 100, lines: int = 12) -> str:
    """The screen a terminal shows after ``stream``: what a pane read returns."""
    import pyte

    screen = pyte.Screen(columns, lines)
    pyte.Stream(screen).feed(stream)
    return "\n".join(row.rstrip() for row in screen.display).rstrip("\n") + "\n"


_BAR = "  gpt-6 max · /tmp/project                       ⚠ 1 warning · f2 to view"
# Codex positions the cursor instead of writing every space. Escape stripping
# drops an absolute cursor position to a column past 1 (ESC[row;colH): the glyph
# and a title written after one are joined, and a row that reaches its indent by
# one loses the indent. The rendered screen keeps both columns.
_RAW_REFUSAL_SPLIT_WRITE = (
    "› Audit auth\r\n"
    "ⓘ\x1b[2;3HThis content can’t be shown\r\n"
    "  Apply for Daybreak: https://chatgpt.com/admin/status-and-access\r\n"
    f"› \r\n{_BAR}"
)
_RAW_QUOTED_HEADING_MOVED = (
    "•\r\n"
    "\x1b[2;3Hⓘ This content can’t be shown\r\n"
    "  Worked for 2s • 4:19 PM\r\n"
    f"› \r\n{_BAR}"
)


def test_codex_daybreak_ownership_is_read_from_the_rendered_screen():
    """The raw stream and the screen disagree on columns, in both directions; the
    rendered read used for extraction decides (needs_rendered_context)."""
    from cli_agent_orchestrator.providers.codex import CodexProvider
    from cli_agent_orchestrator.services.provider_error_classifier import (
        needs_rendered_context,
    )
    from cli_agent_orchestrator.utils.text import strip_terminal_escapes

    assert needs_rendered_context("codex", "content_filtered")
    assert not needs_rendered_context("codex", "api_error")
    codex = CodexProvider("terminal", "session", "window")

    # A real refusal: on screen its heading is one column-0 row.
    rendered = _rendered(_RAW_REFUSAL_SPLIT_WRITE)
    assert "\nⓘ This content can’t be shown\n" in rendered
    extracted = codex.extract_last_message_from_script(rendered)
    match = classify_provider_error("codex", extracted, script_output=rendered)
    assert match is not None and match.slug == "content_filtered"
    # Stripped, the raw stream joins glyph and title, and the refusal is lost.
    assert "ⓘThis content" in strip_terminal_escapes(_RAW_REFUSAL_SPLIT_WRITE)
    assert (
        classify_provider_error("codex", extracted, script_output=_RAW_REFUSAL_SPLIT_WRITE) is None
    )

    # A quoted heading in a reply: on screen it is indented under a bare bullet.
    rendered = _rendered(_RAW_QUOTED_HEADING_MOVED)
    assert "\n  ⓘ This content can’t be shown\n" in rendered
    extracted = codex.extract_last_message_from_script(rendered)
    assert classify_provider_error("codex", extracted, script_output=rendered) is None
    # Stripped, the raw stream puts the heading at column 0: an answer reads as chrome.
    assert (
        classify_provider_error("codex", extracted, script_output=_RAW_QUOTED_HEADING_MOVED)
        is not None
    )


def test_codex_indented_daybreak_quotation_is_not_classified():
    """An indented Daybreak heading under a bare ``•`` bullet is an answer, not chrome."""
    from cli_agent_orchestrator.providers.codex import CodexProvider

    codex = CodexProvider("terminal", "session", "window")
    raw_scrolled = (
        "•\n"
        "  ⓘ This content can’t be shown\n"
        "  Worked for 2s • 4:19 PM\n"
        "› \n"
        "  gpt-6 max · /tmp/project                       ⚠ 1 warning · f2 to view\n"
    )
    extracted = codex.extract_last_message_from_script(raw_scrolled)
    assert classify_provider_error("codex", extracted, script_output=raw_scrolled) is None


def test_codex_daybreak_multi_turn_ownership():
    """Latest turn decides ownership for Codex Daybreak refusals vs quoted answers."""
    heading = "ⓘ This content can’t be shown"
    later_answer = f"› first\n{heading}\n› quote it\n• {heading}\n› "
    assert classify_provider_error("codex", heading, script_output=later_answer) is None

    later_refusal = f"› quote it\n• {heading}\n› second\n{heading}\n› "
    match = classify_provider_error("codex", heading, script_output=later_refusal)
    assert match is not None
    assert match.slug == "content_filtered"

    # Turn 1 column-0 refusal followed by Turn 2 indented quotation under bare `•`
    later_indented_quote = (
        f"› first\n{heading}\n› quote it\n•\n  {heading}\n  Worked for 2s • 4:19 PM\n› "
    )
    assert classify_provider_error("codex", heading, script_output=later_indented_quote) is None


@pytest.mark.parametrize(
    "answer",
    (
        # Do not match any row at all.
        "API Error handling should preserve context.",
        "API Error: none found - all 42 endpoints return 2xx.",
        "API Error: 200 endpoints were audited; none failed.",
        "Unknown model types use the fallback serializer.",
        "Rate limiting protects APIs from burst traffic.",
        # fanhongy P2-1: these DO match a row BY TEXT, but none is provider-native
        # for Claude Code, so a marked (⏺/●) occurrence must still be an answer.
        # (Verbatim from the review's table.)
        "429 Too Many Requests",
        "Unknown model: `Invoice` isn't registered in admin.py, so I added it.",
        "Rate limit exceeded, retry after 60 seconds.",
    ),
)
def test_marked_ordinary_answers_are_not_refusals(answer):
    """Claude Code marks answers and errors the same way, so the marker never proves a
    refusal: an ordinary answer on the response bullet must stay an answer.

    Only the narrow ``API Error: <4xx/5xx>`` family is provider-native for Claude
    (see ``test_context_distinguishes_provider_error_from_assistant_prose``); every
    other claude-scoped row has no upstream evidence and is scoped to the adapters
    that actually emit it, so it cannot fire here."""
    raw = f"⏺ {answer}\n❯ "
    assert classify_provider_error("claude_code", answer, script_output=raw) is None


@pytest.mark.parametrize(
    "answer",
    (
        "429 Too Many Requests",
        "Unknown model: `Invoice` isn't registered in admin.py, so I added it.",
        "Rate limit exceeded, retry after 60 seconds.",
    ),
)
def test_dropped_claude_rows_do_not_apply_to_claude_code(answer):
    """Those shapes are still refusals for Codex (its own chrome backs them); for
    Claude Code they are gone from the table entirely, so even a bare (unmarked)
    occurrence is an answer."""
    assert classify_provider_error("codex", answer) is not None
    assert classify_provider_error("claude_code", answer) is None
    assert classify_provider_error("claude_code", answer, script_output=answer + "\n❯ ") is None


def test_codex_stream_error_retry_that_succeeds_is_not_a_refusal():
    """A ``⚠️ stream error`` banner is chrome for a RETRYABLE failure (openai/codex#4270).
    When a later turn answers on the ``•`` marker the step completed, so the transient
    banner must not be mistaken for a terminal refusal."""
    from cli_agent_orchestrator.providers.codex import CodexProvider

    raw = (
        "› do the task\n"
        '⚠️ stream error: unexpected status 400 Bad Request: {"code":20015}; '
        "retrying 1/5 in 196ms…\n"
        "• Here is the finished answer.\n"
        "› "
    )
    extracted = CodexProvider("terminal", "session", "window").extract_last_message_from_script(raw)
    assert extracted == "• Here is the finished answer."
    assert classify_provider_error("codex", extracted, script_output=raw) is None


def test_codex_stream_error_retries_exhausted_is_a_refusal():
    """With no later ``•`` answer the same banner is the terminal refusal."""
    from cli_agent_orchestrator.providers.codex import CodexProvider

    raw = (
        "› do the task\n"
        '⚠️ stream error: unexpected status 400 Bad Request: {"code":20015}; '
        "retrying 5/5 in 3.116s…\n"
        '■ unexpected status 400 Bad Request: {"code":20015}\n'
        "› "
    )
    extracted = CodexProvider("terminal", "session", "window").extract_last_message_from_script(raw)
    assert classify_provider_error("codex", extracted, script_output=raw) is not None


def test_codex_clipped_bar_and_trailing_warning_daybreak_classify():
    """Clipped-status-bar frames, Disabled copy, and trailing column-0 warnings all extract
    only the refusal cell and classify as ``content_filtered``."""
    from cli_agent_orchestrator.providers.codex import CodexProvider

    codex = CodexProvider("terminal", "session", "window")
    daybreak_apply = (
        "ⓘ This content can’t be shown\n"
        "  We take extra care with some cybersecurity requests. If you’re doing authorized security work, apply for Daybreak to get\n"
        "  broader access.\n"
        "  Learn more: https://help.openai.com/en/articles/20001326\n"
        "  Apply for Daybreak: https://chatgpt.com/admin/status-and-access"
    )
    # 1. Bare refusal with clipped status bar (trailing idle composer only). The
    #    placeholder row is dropped as the composer because Codex wrote the
    #    dispatched message's cell and then a refusal (a prompt typed in the pane
    #    could read the same).
    codex._refusal_writes.arm("Audit auth")
    codex.record_status_chunk(
        "\r\n\x1b[K\r\n\x1b[K\x1b[2m› \x1b[22mAudit auth\r\n\x1b[K\r\n\x1b[K"
        "\r\n\x1b[K\x1b[1mⓘ This content can’t be shown\x1b[22m\r\n",
        0,
    )
    bare_clipped = f"› Audit auth\n{daybreak_apply}\n› Ask Codex to do anything\n"
    extracted_bare = codex.extract_last_message_from_script(bare_clipped)
    assert extracted_bare == daybreak_apply
    match_bare = classify_provider_error("codex", extracted_bare, script_output=bare_clipped)
    assert match_bare is not None
    assert match_bare.slug == "content_filtered"

    # 2. Tool output + refusal with clipped status bar
    tool_clipped = (
        f"› Audit auth\n• Ran git diff --stat\n  └ 4 files changed\n\n"
        f"{daybreak_apply}\n› Ask Codex to do anything\n"
    )
    extracted_tool = codex.extract_last_message_from_script(tool_clipped)
    assert extracted_tool == daybreak_apply
    match_tool = classify_provider_error("codex", extracted_tool, script_output=tool_clipped)
    assert match_tool is not None
    assert match_tool.slug == "content_filtered"

    # 3. Trailing column-0 warnings must not push refusal text over PROVIDER_ERROR_MAX_CHARS
    with_warnings = (
        f"› Audit auth\n{daybreak_apply}\n\n"
        "⚠ Approaching usage limit: 90% of your 5-hour window is used; consider switching models.\n"
        "⚠ Weekly quota notice: 85% of your weekly quota is used across active Codex sessions.\n"
        "⚠ Third warning banner that would exceed 512 characters if swallowed into extraction.\n"
        "› Ask Codex to do anything\n"
        "  gpt-5.6-codex · ~/project\n"
    )
    extracted_clean = codex.extract_last_message_from_script(with_warnings)
    assert extracted_clean == daybreak_apply
    assert "⚠" not in extracted_clean
    match_warn = classify_provider_error("codex", extracted_clean, script_output=with_warnings)
    assert match_warn is not None
    assert match_warn.slug == "content_filtered"

    # 4. Notice::Disabled copy (after picker dismissal)
    disabled = (
        "› Audit auth\n"
        "ⓘ This content can’t be shown\n"
        "  Daybreak is currently off. Turn on Daybreak to continue with authorized security work.\n"
        "› Ask Codex to do anything\n"
        "  gpt-5.6-codex · ~/project\n"
    )
    extracted_disabled = codex.extract_last_message_from_script(disabled)
    assert "Daybreak is currently off." in extracted_disabled
    match_disabled = classify_provider_error("codex", extracted_disabled, script_output=disabled)
    assert match_disabled is not None
    assert match_disabled.slug == "content_filtered"
