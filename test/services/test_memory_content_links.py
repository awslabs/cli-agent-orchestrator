"""Content-authored links become producer-isolated relationship edges."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.cli.commands.memory import repair_cmd
from cli_agent_orchestrator.clients.database import MemoryRelationshipModel
from cli_agent_orchestrator.services import memory_relationship_service as relationship_module
from cli_agent_orchestrator.services.memory_content_links import (
    extract_content_link_targets,
    see_also_sections,
)
from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService
from cli_agent_orchestrator.services.memory_relationship_service import (
    MAX_EDGES_PER_MUTATION,
    MemoryRelationshipService,
)
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.services.wiki_compiler import CompileResult, RelatedResult
from cli_agent_orchestrator.services.wiki_lint import run_lint


def _run(coro):
    return asyncio.run(coro)


def _edges(engine) -> set[tuple[str, str, str]]:
    with sessionmaker(bind=engine)() as db:
        return {
            (row.source_key, row.target_key, row.origin)
            for row in db.query(MemoryRelationshipModel).all()
        }


def _enable_content_links(monkeypatch) -> None:
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: True)


def test_fresh_store_does_not_create_content_link_edges(tmp_path: Path, isolated_memory_db) -> None:
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("target", scope="global", key="target"))
    _run(service.store("See [[target]].", scope="global", key="source"))

    assert _edges(isolated_memory_db) == set()


def test_store_creates_content_link_edges_when_enabled(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("target", scope="global", key="target"))
    _run(service.store("other", scope="global", key="other"))

    _run(
        service.store(
            "See [[target]].\n\n## See Also\n- [Other](../global/other.md)",
            scope="global",
            key="source",
        )
    )

    assert _edges(isolated_memory_db) == {
        ("source", "other", "content_link"),
        ("source", "target", "content_link"),
    }


def test_see_also_parser_ignores_non_memory_reference_shapes() -> None:
    content = """\
## See Also
- [Design doc](https://example.test/docs/design.md)
- https://example.test/guides/setup/
- [Upstream README](mailto:docs@example.test)
- See the testing guide in the wiki
**bold**
```markdown
## See Also
- target
```
## Next
- later
"""

    assert extract_content_link_targets(content, MemoryService._sanitize_key) == []


@pytest.mark.parametrize(
    "bullet", ["- ...", "- —", "* * *", "- -->", "- ???", "+ !!", "- 参考資料"]
)
def test_keyless_bullet_does_not_hide_following_target(bullet) -> None:
    content = f"## See Also\n{bullet}\n- [[target]]\n"
    assert extract_content_link_targets(content, MemoryService._sanitize_key) == ["target"]


def test_see_also_boundaries_and_tilde_fences() -> None:
    content = "## See Also\n- [[first]]\n~~~\n[[hidden]]\n~~~\n# Next\n- [[outside]]\n"
    assert extract_content_link_targets(content, MemoryService._sanitize_key) == [
        "first",
        "outside",
    ]
    assert MemoryService._authored_see_also_lines(content) == [
        "- [[first]]",
        "~~~",
        "[[hidden]]",
        "~~~",
    ]
    assert "## See Also" not in MemoryService._strip_existing_see_also(content)


def test_sentence_case_see_also_is_not_a_generated_section() -> None:
    content = "A fact.\n\n## See also\nAn important runbook.\n"
    assert MemoryService._strip_existing_see_also(content) == content
    assert MemoryService._authored_see_also_lines(content) == []
    assert (
        extract_content_link_targets(content + "- [Other](other.md)", MemoryService._sanitize_key)
        == []
    )


def test_heading_with_extra_text_is_not_see_also() -> None:
    content = "## See Also more\n- [Other](other.md)\n"
    assert MemoryService._strip_existing_see_also(content) == content
    assert extract_content_link_targets(content, MemoryService._sanitize_key) == []


@pytest.mark.parametrize("whitespace", ["  ", "\t"])
def test_trailing_whitespace_heading_is_shared_by_all_section_callers(whitespace) -> None:
    heading = f"## See Also{whitespace}"
    content = f"Fact.\n{heading}\n- [[other]]\n- authored note\n## Next\n- outside\n"
    assert see_also_sections(content.splitlines()) == [(1, 4, {2, 3})]
    assert MemoryService._strip_existing_see_also(content) == "Fact.\n## Next\n- outside\n"
    assert MemoryService._strip_generated_see_also(content) == content
    assert MemoryService._authored_see_also_lines(content) == ["- [[other]]", "- authored note"]
    assert extract_content_link_targets(content, MemoryService._sanitize_key) == ["other"]


def test_indented_see_also_heading_is_not_a_section() -> None:
    """Pin the existing behavior that rejects indented headings."""
    content = " ## See Also  \n- other\n"
    assert see_also_sections(content.splitlines()) == []
    assert extract_content_link_targets(content, MemoryService._sanitize_key) == []


@pytest.mark.parametrize("whitespace", ["  ", "\t"])
def test_see_also_heading_with_trailing_whitespace_recall_and_compile(
    tmp_path, isolated_memory_db, monkeypatch, whitespace
) -> None:
    """Regress authored-section retention and generated-block replacement across compiles."""
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=("other",))
    _run(service.store("Other", scope="global", key="other"))
    heading = f"## See Also{whitespace}"
    stored = _run(
        service.store(
            f"Fact.\n\n{heading}\n- [[other]]\n- authored note", scope="global", key="source"
        )
    )
    recalled = _run(service.recall(scope="global", record_access=False))
    assert any(
        memory.key == "source" and f"{heading}\n- [[other]]\n- authored note" in memory.content
        for memory in recalled
    )
    assert _run(service.compact(key="source"))["source"] == "applied"
    compiled = Path(stored.file_path).read_text(encoding="utf-8")
    assert f"{heading}\n- [[other]]\n- authored note" in compiled
    generated = "## See Also\n- [other](../global/other.md)"
    assert generated in compiled
    assert _run(service.compact(key="source"))["source"] == "applied"
    compiled_again = Path(stored.file_path).read_text(encoding="utf-8")
    assert compiled_again.count(generated) == 1
    assert f"{heading}\n- [[other]]\n- authored note" in compiled_again
    assert ("source", "other", "content_link") not in _edges(isolated_memory_db)


def test_existing_behavior_exact_see_also_hidden_when_older_entry_has_trailing_heading(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    """Pin the base's exact-section recall behavior when an older heading trails whitespace."""
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("Old fact.\n\n## See Also \n- note", scope="global", key="source"))
    _run(
        service.store(
            "New fact.\n\n## See Also\n- Authored context for [[t]]",
            scope="global",
            key="source",
        )
    )
    source = next(
        memory
        for memory in _run(service.recall(scope="global", record_access=False))
        if memory.key == "source"
    )
    assert "New fact." in source.content
    assert "Authored context for [[t]]" not in source.content


@pytest.mark.parametrize("related_keys", [(), ("other",)])
@pytest.mark.parametrize("older_trailing_heading", [False, True])
def test_compact_exact_authored_see_also_with_or_without_related_targets(
    tmp_path, isolated_memory_db, monkeypatch, related_keys, older_trailing_heading
) -> None:
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=related_keys)
    if related_keys:
        _run(service.store("Other fact.", scope="global", key="other"))
    older = "Old fact.\n\n## See Also \n- note" if older_trailing_heading else "Old fact."
    _run(service.store(older, scope="global", key="source"))
    stored = _run(
        service.store(
            "New fact.\n\n## See Also\n- Authored context for [[t]]",
            scope="global",
            key="source",
        )
    )
    assert _run(service.compact(key="source"))["source"] == "applied"
    compiled = Path(stored.file_path).read_text(encoding="utf-8")
    assert ("## See Also\n- Authored context for [[t]]" in compiled) == (not related_keys)


def test_compact_removes_stale_generated_link_when_targets_drop_to_zero(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=("other",))
    _run(service.store("Other fact.", scope="global", key="other"))
    stored = _run(service.store("Fact.\n\n## See Also \n- note", scope="global", key="source"))
    assert _run(service.compact(key="source"))["source"] == "applied"
    assert "- [other](../global/other.md)" in Path(stored.file_path).read_text(encoding="utf-8")
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=())
    assert _run(service.compact(key="source"))["source"] == "applied"
    assert "- [other](../global/other.md)" not in Path(stored.file_path).read_text(encoding="utf-8")


def test_strip_exact_see_also_removes_whitespace_only_line_before_section() -> None:
    assert (
        MemoryService._strip_exact_see_also("a\n  \n## See Also\n- [x](../global/x.md)\n") == "a\n"
    )


def test_recall_without_see_also_does_not_load_content_link_settings(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    from cli_agent_orchestrator.services import settings_service

    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("Plain fact.", scope="global", key="source"))

    def unexpected_settings_read():
        raise AssertionError("plain topics must not reload content link settings")

    monkeypatch.setattr(
        settings_service, "is_memory_content_links_enabled", unexpected_settings_read
    )
    recalled = _run(service.recall(scope="global", record_access=False))
    assert any(memory.key == "source" for memory in recalled)


def test_recall_reads_content_link_settings_only_for_trailing_see_also(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    from cli_agent_orchestrator.services import settings_service

    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db)
    for index in range(5):
        _run(
            service.store(
                "Fact.\n\n## See Also\n- [t](../global/t.md)",
                scope="global",
                key=f"exact-{index}",
            )
        )

    original_setting = settings_service.is_memory_content_links_enabled
    setting_reads = 0

    def count_setting_reads():
        nonlocal setting_reads
        setting_reads += 1
        return original_setting()

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", count_setting_reads)
    _run(service.recall(scope="global", record_access=False))
    assert setting_reads == 0

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    _run(service.store("Fact.\n\n## See Also \n- authored note", scope="global", key="trailing"))
    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", count_setting_reads)
    _run(service.recall(scope="global", record_access=False))
    assert setting_reads > 0


@pytest.mark.parametrize("mode", ["compiled", "lenient"])
@pytest.mark.parametrize("links_enabled", [False, True])
def test_trailing_see_also_recall_modes(
    tmp_path, isolated_memory_db, monkeypatch, mode, links_enabled
) -> None:
    """Cover trailing-heading recall in both modes and link settings; all fail on the base."""
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: links_enabled)
    monkeypatch.setattr(settings_service, "is_memory_parser_lenient", lambda: True)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    stored = _run(service.store("Fact.", scope="global", key="source"))
    source_path = Path(stored.file_path)
    content = source_path.read_text(encoding="utf-8")
    if mode == "compiled":
        content = re.sub(
            r"(## \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)",
            "<" + r"!-- cao-compiled: 2026-01-01T00:00:00Z entries=1 -->\n\n\1",
            content,
            count=1,
        )
    elif mode == "lenient":
        content = re.sub(
            r"## (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)", r"### Entry \1", content, count=1
        )
    source_path.write_text(
        content + "\n## See Also \n- [other](../global/other.md)\n- authored note\n",
        encoding="utf-8",
    )
    source = next(
        memory
        for memory in _run(service.recall(scope="global", record_access=False))
        if memory.key == "source"
    )
    assert "Fact." in source.content
    if links_enabled:
        assert "See Also" not in source.content
        assert "authored note" not in source.content
    else:
        assert "## See Also \n- authored note" in source.content
        assert "[other](../global/other.md)" not in source.content


def test_recall_trailing_heading_after_older_unclosed_fence(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("```pytest -q``` runs tests.", scope="global", key="source"))
    _run(service.store("New fact.\n\n## See Also \n- authored note", scope="global", key="source"))

    source = next(
        memory
        for memory in _run(service.recall(scope="global", record_access=False))
        if memory.key == "source"
    )
    assert "New fact." in source.content
    assert "## See Also \n- authored note" in source.content


def test_compile_keeps_trailing_heading_added_by_model(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    from cli_agent_orchestrator.services import settings_service, wiki_compiler

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=("target",))
    _run(service.store("Target", scope="global", key="target"))
    stored = _run(service.store("Fact.", scope="global", key="source"))
    existing = Path(stored.file_path).read_text(encoding="utf-8")

    async def compile_with_heading(existing, new_entry, **kwargs):
        return CompileResult(existing + "\n## See Also \n- authored note\n", True, None, 0)

    monkeypatch.setattr(wiki_compiler, "compile", compile_with_heading)
    assert (
        _run(
            service._run_background_compile(
                scope="global",
                scope_id=None,
                key="source",
                new_entry="",
                pre_append_content=existing,
                newest_entry_at=None,
                fallback_updated_at=None,
                expected_content=existing,
                provider_hint=None,
            )
        )
        == "applied"
    )
    compiled = Path(stored.file_path).read_text(encoding="utf-8")
    assert "## See Also \n- authored note" in compiled
    assert compiled.count("## See Also\n- [target](../global/target.md)") == 1


def test_store_triggered_compile_preserves_trailing_heading_in_new_entry(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=("target",))
    _run(service.store("Target", scope="global", key="target"))
    stored = _run(service.store("Old fact.", scope="global", key="source"))
    existing = Path(stored.file_path).read_text(encoding="utf-8")
    new_entry = "New fact.\n\n## See Also \n- authored note"
    _run(service.store(new_entry, scope="global", key="source"))
    expected = Path(stored.file_path).read_text(encoding="utf-8")

    assert (
        _run(
            service._run_background_compile(
                scope="global",
                scope_id=None,
                key="source",
                new_entry=new_entry,
                pre_append_content=existing,
                newest_entry_at=None,
                fallback_updated_at=None,
                expected_content=expected,
                provider_hint=None,
            )
        )
        == "applied"
    )
    compiled = Path(stored.file_path).read_text(encoding="utf-8")
    assert "## See Also \n- authored note" in compiled
    assert compiled.count("## See Also\n- [target](../global/target.md)") == 1


@pytest.mark.parametrize("whitespace", ["  ", "\t"])
def test_see_also_heading_with_trailing_whitespace_links_and_compile(
    tmp_path, isolated_memory_db, monkeypatch, whitespace
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db)
    _run(service.store("Other", scope="global", key="other"))
    content = f"Fact.\n\n## See Also{whitespace}\n- [Other](../global/other.md)"
    assert extract_content_link_targets(content, MemoryService._sanitize_key) == ["other"]
    stored = _run(service.store(content, scope="global", key="source"))
    assert ("source", "other", "content_link") in _edges(isolated_memory_db)
    assert _run(service.compact(key="source"))["source"] == "applied"
    assert "## See Also\n- [Other](../global/other.md)" in Path(stored.file_path).read_text(
        encoding="utf-8"
    )
    assert ("source", "other", "content_link") in _edges(isolated_memory_db)


@pytest.mark.parametrize("last_line", ["x \t", "* \t"])
def test_strip_existing_see_also_keeps_last_authored_line_whitespace(last_line) -> None:
    content = f"Fact.\n{last_line}\n"
    assert MemoryService._strip_existing_see_also(content) == content


def test_strip_existing_see_also_removes_only_whitespace_only_tail() -> None:
    assert MemoryService._strip_existing_see_also("Fact.\nlast \t\n \t\n\n") == "Fact.\nlast \t\n"


@pytest.mark.parametrize("last_line", ["x \t", "* \t"])
def test_second_compile_keeps_last_authored_line_whitespace(
    tmp_path, isolated_memory_db, monkeypatch, last_line
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=("gen",))
    _run(service.store("Target", scope="global", key="gen"))
    body = f"~~~\n    ~~~\n- [gen](../global/gen.md)\n{last_line}\n# Top\n````"
    stored = _run(service.store(f"Fact.\n\n## See Also\n{body}", scope="global", key="source"))
    _run(service.compact(key="source"))
    _run(service.compact(key="source"))
    assert last_line in Path(stored.file_path).read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("scope", "scope_id", "folder"),
    [
        ("project", "project-a", "project-a"),
        ("project", "project-a", "project"),
        ("project", "project-a", ""),
        ("session", "sess-a", "sess-a"),
        ("agent", "dev", "dev"),
        ("global", None, "global"),
    ],
)
def test_same_scope_folder_is_a_content_link(scope, scope_id, folder) -> None:
    destination = f"../{folder}/other.md" if folder else "other.md"
    content = f"## See Also\n- [Other]({destination})\n"
    assert extract_content_link_targets(
        content, MemoryService._sanitize_key, scope, scope_id=scope_id
    ) == ["other"]


def test_different_scope_folder_is_not_a_content_link() -> None:
    content = "## See Also\n- [Other](../another/other.md)\n"
    assert (
        extract_content_link_targets(
            content, MemoryService._sanitize_key, "project", scope_id="project-a"
        )
        == []
    )
    assert extract_content_link_targets(
        content, MemoryService._sanitize_key, "project", scope_id="project-a", cross_scope_only=True
    ) == ["other"]


def test_lint_ignores_generated_lines_and_reports_authored_cross_scope(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    context = {"cwd": str(tmp_path / "project")}
    _run(service.store("Other", scope="project", key="other", terminal_context=context))
    _run(
        service.store(
            "## See Also\n- [ghost](../elsewhere/ghost.md)\n" "- [Other notes](../global/other.md)",
            scope="project",
            key="source",
            terminal_context=context,
        )
    )
    issues = _run(
        run_lint(
            "fixture",
            scope="project",
            max_pairs=0,
            base_dir=tmp_path,
            db_engine=isolated_memory_db,
        )
    )
    assert [issue.description for issue in issues if "content link" in issue.description] == [
        "content link crosses scope: other"
    ]


@pytest.mark.parametrize("scope", ["project", "session", "agent", "global"])
def test_scope_id_link_store_repair_and_lint(
    tmp_path, isolated_memory_db, monkeypatch, scope
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    context = {"cwd": str(tmp_path / "project"), "session_name": "sess-a", "agent_profile": "dev"}
    other = _run(service.store("Other", scope=scope, key="other", terminal_context=context))
    folder = other.scope_id or scope
    _run(
        service.store(
            f"## See Also\n- [Other notes](../{folder}/other.md)",
            scope=scope,
            key="source",
            terminal_context=context,
        )
    )
    assert ("source", "other", "content_link") in _edges(isolated_memory_db)
    MemoryReconciliationService(tmp_path, isolated_memory_db).apply()
    assert ("source", "other", "content_link") in _edges(isolated_memory_db)
    issues = _run(
        run_lint(
            "fixture",
            scope=scope,
            max_pairs=0,
            base_dir=tmp_path,
            db_engine=isolated_memory_db,
        )
    )
    assert not any("content link crosses scope: other" == issue.description for issue in issues)


def test_project_compile_does_not_duplicate_authored_scope_id_link(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=("other",))
    context = {"cwd": str(tmp_path / "project")}
    other = _run(service.store("Other", scope="project", key="other", terminal_context=context))
    bullet = f"- [Other notes](../{other.scope_id}/other.md)"
    stored = _run(
        service.store(
            f"## See Also\n{bullet}",
            scope="project",
            key="source",
            terminal_context=context,
        )
    )
    assert (
        _run(service.compact(key="source", scope="project", terminal_context=context))["source"]
        == "applied"
    )
    section = _see_also_section(stored.file_path)
    assert section.count("other.md") == 1
    assert bullet in section


@pytest.mark.parametrize("related_keys", [(), ("other",)])
def test_compile_preserves_fenced_see_also_lines(
    tmp_path, isolated_memory_db, monkeypatch, related_keys
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=related_keys)
    _run(service.store("Other", scope="global", key="other"))
    content = "## See Also\n- [[other]]\n```text\nkeep backticks\n```\n~~~text\nkeep tildes\n~~~"
    stored = _run(service.store(content, scope="global", key="source"))
    assert _run(service.compact(key="source"))["source"] == "applied"
    section = _see_also_section(stored.file_path)
    assert "```text\nkeep backticks\n```" in section
    assert "~~~text\nkeep tildes\n~~~" in section


@pytest.mark.parametrize(
    "body, expected",
    [
        ("    ```\ndup\ndup\ndup\n    ```\n- [[real]]", "dup\ndup\ndup"),
        (
            "- step\n\t```\n- [x](../global/x.md)\n- [a](../global/a.md)\n\t```\n- [[real]]",
            "- [x](../global/x.md)\n- [a](../global/a.md)",
        ),
        ("- step\n    ```\nx\n\n\nx\n    ```\n- [[real]]", "x\n\n\nx"),
        (
            "````\n```bash\nnpm i\n```\n````\n````\n```python\nprint()\n```\n````",
            "```python\nprint()\n```\n````",
        ),
    ],
)
def test_fallback_keeps_every_legacy_fenced_line(body, expected) -> None:
    assert expected in "\n".join(MemoryService._authored_see_also_lines("## See Also\n" + body))


def test_fallback_canonical_nested_fence_does_not_create_edge() -> None:
    body = "- ~~~\n  - [x](../global/x.md)\n  ~~~\n- [[real]]"
    visible = MemoryService._strip_generated_see_also("## See Also\n" + body)
    assert "x" not in extract_content_link_targets(visible, MemoryService._sanitize_key)


def test_fallback_legacy_fence_openers_cannot_create_new_edges() -> None:
    content = "## See Also\n ``` x`y\n\t\t\ttext [[c]]\n\t"
    assert extract_content_link_targets(content, MemoryService._sanitize_key) == []


@pytest.mark.parametrize("whitespace", ["\u00a0", "\u3000"])
def test_fallback_heading_does_not_strip_non_commonmark_whitespace(whitespace) -> None:
    content = f"## See Also{whitespace}\n- real"
    assert MemoryService._authored_see_also_lines(content) == []
    assert extract_content_link_targets(content, MemoryService._sanitize_key) == []


def test_fallback_inline_marker_retains_main_see_also_edges() -> None:
    content = "## See Also\n```npm i``` installs it.\n- [[first]]\n- second"
    assert extract_content_link_targets(content, MemoryService._sanitize_key) == []


def test_fallback_repeated_and_distinct_blocks_keep_all_markers_across_contents() -> None:
    first = "## See Also\n````\n```bash\nnpm i\n```\n````"
    second = "## See Also\n````\n```python\nprint()\n```\n````"
    assert MemoryService._authored_see_also_lines(first, second, first) == (
        first.splitlines()[1:] + second.splitlines()[1:] + first.splitlines()[1:]
    )


@pytest.mark.parametrize("related_keys", [(), ("other",)])
def test_compile_preserves_repeated_fence_markers_and_blank_lines(
    tmp_path, isolated_memory_db, monkeypatch, related_keys
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=related_keys)
    _run(service.store("Other", scope="global", key="other"))
    fenced = "```\nfirst\n\nstill first\n```\n```\nsecond\n\nstill second\n```"
    content = f"## See Also\n- [[other]]\n{fenced}\n"
    assert MemoryService._authored_see_also_lines(content) == [
        "- [[other]]",
        *fenced.splitlines(),
    ]
    stored = _run(service.store(content, scope="global", key="source"))
    assert _run(service.compact(key="source"))["source"] == "applied"
    assert fenced in _see_also_section(stored.file_path)


def test_repeated_store_and_compile_keeps_identical_fenced_blocks(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db)
    _run(service.store("Other", scope="global", key="other"))
    block = "```text\nkeep once\n```"
    entry = f"Fact.\n\n## See Also\n- [[other]]\n{block}"
    for repetition in range(1, 4):
        stored = _run(service.store(entry, scope="global", key="source"))
        assert _run(service.compact(key="source"))["source"] == "applied"
        assert _see_also_section(stored.file_path).count(block) == repetition


def test_sentence_case_heading_survives_compact_with_setting_off(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=("other",))
    _run(service.store("Other", scope="global", key="other"))
    stored = _run(
        service.store("A fact.\n\n## See also\nAn important runbook.", scope="global", key="source")
    )
    recalled = _run(service.recall(scope="global", record_access=False))
    assert any(
        "## See also\nAn important runbook." in memory.content
        for memory in recalled
        if memory.key == "source"
    )
    assert _run(service.compact(key="source"))["source"] == "applied"
    text = Path(stored.file_path).read_text(encoding="utf-8")
    assert "## See also\nAn important runbook." in text
    assert "## See Also\n- [other](../global/other.md)" in text


def test_unclosed_fence_does_not_erase_earlier_section_links() -> None:
    content = "## See Also\n- [[first]]\n~~~\n[[hidden]]\n"
    assert extract_content_link_targets(content, MemoryService._sanitize_key) == ["first"]


def test_markdown_link_title_and_cross_scope_are_not_misread() -> None:
    content = '## See Also\n- [Design](design.md "Design doc")\n- [Fed](../federated/foo.md)\n'
    assert extract_content_link_targets(content, MemoryService._sanitize_key, "global") == [
        "design"
    ]


def test_cross_scope_link_does_not_resolve_same_named_local_note(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("local", scope="global", key="foo"))
    _run(service.store("remote", scope="federated", key="foo"))
    _run(service.store("## See Also\n- [Fed](../federated/foo.md)", scope="global", key="source"))
    assert _edges(isolated_memory_db) == set()
    issues = _run(
        run_lint(
            "fixture", scope="global", max_pairs=0, base_dir=tmp_path, db_engine=isolated_memory_db
        )
    )
    assert any(issue.description == "content link crosses scope: foo" for issue in issues)


@pytest.mark.parametrize(
    "bullet", ["- ...", "- —", "* * *", "- -->", "- ???", "+ !!", "- 参考資料"]
)
def test_keyless_bullet_keeps_store_repair_lint_and_compile_working(
    tmp_path, isolated_memory_db, monkeypatch, bullet
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    monkeypatch.setattr(service, "_schedule_background_compile", lambda **kwargs: None)
    _run(service.store("target", scope="global", key="target"))
    stored = _run(
        service.store(
            f"[[ghost]]\n\n## See Also\n{bullet}\n- [[target]]\n", scope="global", key="source"
        )
    )
    assert ("source", "target", "content_link") in _edges(isolated_memory_db)
    MemoryReconciliationService(tmp_path, isolated_memory_db).apply()
    assert ("source", "target", "content_link") in _edges(isolated_memory_db)
    issues = _run(
        run_lint(
            "fixture", scope="global", max_pairs=0, base_dir=tmp_path, db_engine=isolated_memory_db
        )
    )
    assert any(
        "content link references missing key: ghost" == issue.description for issue in issues
    )
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db)
    assert _run(service.compact(key="source"))["source"] == "applied"
    assert bullet in Path(stored.file_path).read_text(encoding="utf-8")


def test_markdown_link_pattern_is_linear_on_open_brackets() -> None:
    from cli_agent_orchestrator.services.memory_content_links import _MARKDOWN_LINK

    assert r"[^\[\]\n]" in _MARKDOWN_LINK.pattern
    assert (
        extract_content_link_targets("## See Also\n- " + "[a" * 50000, MemoryService._sanitize_key)
        == []
    )


@pytest.mark.parametrize(
    "bullet",
    [
        "- [Other](../global/other.md)",
        "* [Other notes](../global/other.md)",
        "- [[other]]",
        "- Context for [[other]]",
    ],
)
@pytest.mark.parametrize("model_action", ["keep", "drop", "alter"])
def test_real_compile_keeps_authored_lines_out_of_model_input(
    tmp_path, isolated_memory_db, monkeypatch, bullet, model_action
) -> None:
    from cli_agent_orchestrator.services import wiki_compiler

    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    monkeypatch.setattr(service, "_schedule_background_compile", lambda **kwargs: None)
    monkeypatch.setattr(wiki_compiler, "_build_llm_client", lambda *args, **kwargs: object())

    async def model(client, system, user, *, timeout_s):
        assert bullet not in user
        assert "## See Also" not in user
        identifier = re.search(r"<!-- id: [^>]+ -->", user)
        assert identifier is not None
        body = {
            "keep": "Fact about other.",
            "drop": "A compiled fact about other.",
            "alter": "An updated fact about other.",
        }[model_action]
        return f"# source\n{identifier.group()}\n\n{body}\n"

    async def no_related(*args, **kwargs):
        return RelatedResult([], False, "disabled", 0)

    monkeypatch.setattr(wiki_compiler, "_llm_call", model)
    monkeypatch.setattr(wiki_compiler, "find_related", no_related)
    _run(service.store("Other fact", scope="global", key="other"))
    stored = _run(
        service.store(
            "Fact about other.\n\n## See Also\n" + bullet + "\n", scope="global", key="source"
        )
    )
    assert _run(service.compact(key="source"))["source"] == "applied"
    assert bullet in Path(stored.file_path).read_text(encoding="utf-8")


def test_real_compile_with_content_links_off_uses_original_input_and_drops_authored_lines(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    from cli_agent_orchestrator.services import settings_service, wiki_compiler

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    monkeypatch.setattr(service, "_schedule_background_compile", lambda **kwargs: None)
    monkeypatch.setattr(wiki_compiler, "_build_llm_client", lambda *args, **kwargs: object())
    bullet = "- [Other](../global/other.md)"

    async def model(client, system, user, *, timeout_s):
        assert bullet in user
        identifier = re.search(r"<!-- id: [^>]+ -->", user)
        assert identifier is not None
        return f"# source\n{identifier.group()}\n\nThe compiled fact.\n"

    async def no_related(*args, **kwargs):
        return RelatedResult([], False, "disabled", 0)

    monkeypatch.setattr(wiki_compiler, "_llm_call", model)
    monkeypatch.setattr(wiki_compiler, "find_related", no_related)
    stored = _run(service.store("Fact.\n\n## See Also\n" + bullet, scope="global", key="source"))
    assert _run(service.compact(key="source"))["source"] == "applied"
    assert bullet not in Path(stored.file_path).read_text(encoding="utf-8")


def test_authored_target_is_not_rendered_twice_when_related_edge_is_active(
    tmp_path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=("other",))
    _run(service.store("Other", scope="global", key="other"))
    stored = _run(
        service.store("## See Also\n- Context for [[other]]", scope="global", key="source")
    )
    assert _run(service.compact(key="source"))["source"] == "applied"
    section = _see_also_section(stored.file_path)
    assert section.count("[[other]]") == 1
    assert "- [other](../global/other.md)" not in section


def test_see_also_parser_rejects_each_non_memory_rule() -> None:
    cases = (
        "- [External](https://example.test/key.md)",
        "- [Mail](mailto:docs@example.test)",
        "- [Absolute](/docs/key.md)",
        "-not-a-bullet",
        "```markdown\n## See Also\n- target\n```",
        "- prose words are not a key",
        "- [[../target]]",
    )

    for bullet in cases:
        content = f"## See Also\n{bullet}\n"
        assert extract_content_link_targets(content, MemoryService._sanitize_key) == []


def test_missing_and_cross_scope_links_are_not_edges_and_lint_reports_missing(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("private", scope="global", key="global-only"))
    ctx = {"cwd": str(tmp_path / "project")}
    _run(
        service.store(
            "Broken [[missing-note]] and cross-scope [[global-only]].",
            scope="project",
            key="source",
            terminal_context=ctx,
        )
    )

    assert _edges(isolated_memory_db) == set()
    issues = _run(
        run_lint(
            "fixture",
            scope="project",
            max_pairs=0,
            base_dir=tmp_path,
            db_engine=isolated_memory_db,
        )
    )
    descriptions = [issue.description for issue in issues]
    assert (
        descriptions.count("content link references missing key: missing-note") == 1
    ), descriptions
    assert any(
        "content link crosses scope: global-only" in text for text in descriptions
    ), descriptions


def test_repair_replaces_deleted_content_link_but_preserves_human_edge(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    for key in ("kept-by-human", "deleted-from-text"):
        _run(service.store(key, scope="global", key=key))
    source = _run(
        service.store(
            "[[deleted-from-text]]",
            scope="global",
            key="source",
        )
    )
    factory = sessionmaker(bind=isolated_memory_db)
    monkeypatch.setattr(relationship_module, "SessionLocal", factory)
    MemoryRelationshipService().create(
        "global",
        None,
        "source",
        "kept-by-human",
        "relates_to",
        "human",
    )
    source_path = Path(source.file_path)
    source_path.write_text(
        source_path.read_text(encoding="utf-8").replace("[[deleted-from-text]]", "plain text"),
        encoding="utf-8",
    )

    MemoryReconciliationService(tmp_path, isolated_memory_db).apply()

    assert _edges(isolated_memory_db) == {
        ("source", "kept-by-human", "human"),
    }


def test_fresh_repair_builds_links_after_all_endpoint_metadata(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("target", scope="global", key="target"))
    _run(service.store("[[target]]", scope="global", key="source"))
    with sessionmaker(bind=isolated_memory_db)() as db:
        from cli_agent_orchestrator.clients.database import MemoryMetadataModel

        db.query(MemoryRelationshipModel).delete()
        db.query(MemoryMetadataModel).delete()
        db.commit()

    MemoryReconciliationService(tmp_path, isolated_memory_db).apply()

    assert _edges(isolated_memory_db) == {("source", "target", "content_link")}


def test_repair_strips_generated_see_also_lines_from_content_link_edges(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("target", scope="global", key="target"))
    source = _run(service.store("plain text", scope="global", key="source"))
    path = Path(source.file_path)
    path.write_text(
        path.read_text(encoding="utf-8") + "\n## See Also\n- [target](../global/target.md)\n",
        encoding="utf-8",
    )

    MemoryReconciliationService(tmp_path, isolated_memory_db).apply()

    assert _edges(isolated_memory_db) == set()


def test_content_links_false_preserves_recall_and_writes_no_edges(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("target", scope="global", key="target"))
    before = [
        memory.model_dump(mode="json")
        for memory in _run(service.recall(scope="global", record_access=False))
    ]
    _run(service.store("See [[target]].", scope="global", key="source"))
    after = [
        memory.model_dump(mode="json")
        for memory in _run(service.recall(scope="global", record_access=False))
    ]

    assert _edges(isolated_memory_db) == set()
    assert [item for item in after if item["key"] == "target"] == before


def test_content_links_false_keeps_identical_stores_as_distinct_entries(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)

    stored = _run(service.store("same fact", scope="global", key="source"))
    _run(service.store("same fact", scope="global", key="source"))

    rendered = Path(stored.file_path).read_text(encoding="utf-8")
    assert rendered.count("same fact") == 2


def test_content_links_flag_does_not_change_recall_shape(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    from cli_agent_orchestrator.services import settings_service

    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("target", scope="global", key="target"))
    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    _run(service.store("[[target]]", scope="global", key="source-off"))
    off = _run(service.recall(scope="global", record_access=False))
    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: True)
    _run(service.store("[[target]]", scope="global", key="source-on"))
    on = _run(service.recall(scope="global", record_access=False))

    assert {
        (memory.key.removesuffix("-off").removesuffix("-on"), memory.content) for memory in off
    } == {
        (memory.key.removesuffix("-off").removesuffix("-on"), memory.content)
        for memory in on
        if memory.key != "source-off"
    }


def test_store_drops_dangling_targets_before_capping_valid_edges(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    targets = [f"target-{index:02d}" for index in range(MAX_EDGES_PER_MUTATION + 1)]
    for target in targets:
        _run(service.store(target, scope="global", key=target))

    missing = [f"missing-{index:02d}" for index in range(8)]
    body = " ".join(f"[[{target}]]" for target in [*missing, *targets])
    _run(service.store(body, scope="global", key="source"))

    edges = sorted(
        target
        for source, target, origin in _edges(isolated_memory_db)
        if source == "source" and origin == "content_link"
    )
    assert len(edges) == MAX_EDGES_PER_MUTATION
    assert set(edges) == set(targets[:MAX_EDGES_PER_MUTATION])


def test_edge_sync_failure_is_best_effort_and_retry_is_edge_idempotent(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("target", scope="global", key="target"))
    original_sync = service._sync_content_link_edges

    def broken_sync(*args, **kwargs):
        raise RuntimeError("relationship table unavailable")

    monkeypatch.setattr(service, "_sync_content_link_edges", broken_sync)
    stored = _run(service.store("[[target]]", scope="global", key="source"))
    monkeypatch.setattr(service, "_sync_content_link_edges", original_sync)
    _run(service.store("[[target]]", scope="global", key="source"))

    rendered = Path(stored.file_path).read_text(encoding="utf-8")
    assert rendered.count("[[target]]") == 2
    assert _edges(isolated_memory_db) == {("source", "target", "content_link")}


def test_mixed_see_also_strips_generated_lines_but_keeps_authored_links(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("generated", scope="global", key="generated"))
    _run(service.store("authored", scope="global", key="authored"))

    _run(
        service.store(
            "## See Also\n"
            "- [generated](../global/generated.md)\n"
            "- Authored context for [[authored]]\n",
            scope="global",
            key="source",
        )
    )

    assert _edges(isolated_memory_db) == {
        ("source", "authored", "content_link"),
    }


def test_compact_preserves_authored_see_also_links_through_store_and_repair(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    """Identity compile must not turn authored See Also links into generated-only links."""
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    monkeypatch.setattr(service, "_schedule_background_compile", lambda **kwargs: None)
    monkeypatch.setattr(
        relationship_module,
        "SessionLocal",
        sessionmaker(bind=isolated_memory_db),
    )

    async def identity_compile(existing, new_entry, **kwargs):
        return CompileResult(
            compiled_content=existing if not new_entry else f"{existing}\n{new_entry}",
            used_llm=True,
            fallback_reason=None,
            elapsed_ms=0,
        )

    async def no_related(*args, **kwargs):
        return RelatedResult([], True, None, 0)

    from cli_agent_orchestrator.services import wiki_compiler

    monkeypatch.setattr(wiki_compiler, "compile", identity_compile)
    monkeypatch.setattr(wiki_compiler, "find_related", no_related)
    for key in ("authored", "body-link", "plain-key"):
        _run(service.store(key, scope="global", key=key))
    stored = _run(
        service.store(
            "[[body-link]]\n\n## See Also\n"
            "- Authored context for [[authored]]\n"
            "- plain-key\n",
            scope="global",
            key="source",
        )
    )
    expected = {
        ("source", "authored", "content_link"),
        ("source", "body-link", "content_link"),
        ("source", "plain-key", "content_link"),
    }
    assert _edges(isolated_memory_db) == expected

    assert _run(service.compact(key="source"))["source"] == "applied"
    assert "Authored context for [[authored]]" in Path(stored.file_path).read_text(encoding="utf-8")
    assert _edges(isolated_memory_db) == expected

    _run(service.store("second entry", scope="global", key="source"))
    assert _edges(isolated_memory_db) == expected
    assert _run(service.compact(key="source"))["source"] == "applied"

    reconciliation = MemoryReconciliationService(tmp_path, isolated_memory_db)
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.memory_reconciliation.MemoryReconciliationService",
        lambda: reconciliation,
    )
    result = CliRunner().invoke(repair_cmd, ["--apply"])

    assert result.exit_code == 0, result.output
    assert _edges(isolated_memory_db) == expected


def test_generated_see_also_does_not_become_a_self_sustaining_content_edge(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _run(service.store("target", scope="global", key="target"))
    source = _run(service.store("source", scope="global", key="source"))
    factory = sessionmaker(bind=isolated_memory_db)
    monkeypatch.setattr(relationship_module, "SessionLocal", factory)
    relationships = MemoryRelationshipService()
    human = relationships.create(
        "global",
        None,
        "source",
        "target",
        "relates_to",
        "human",
    )
    source_path = Path(source.file_path)
    source_path.write_text(
        source_path.read_text(encoding="utf-8")
        + "\n## See Also\n- [target](../global/target.md)\n",
        encoding="utf-8",
    )

    _run(service.store("plain second entry", scope="global", key="source"))
    relationships.soft_delete(human.id)

    assert relationships.active_targets("global", None, "source") == []
    assert not any(origin == "content_link" for _, _, origin in _edges(isolated_memory_db))


def _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=()) -> None:
    from cli_agent_orchestrator.services import wiki_compiler

    monkeypatch.setattr(service, "_schedule_background_compile", lambda **kwargs: None)
    monkeypatch.setattr(relationship_module, "SessionLocal", sessionmaker(bind=isolated_memory_db))

    async def identity_compile(existing, new_entry, **kwargs):
        return CompileResult(
            compiled_content=existing if not new_entry else f"{existing}\n{new_entry}",
            used_llm=True,
            fallback_reason=None,
            elapsed_ms=0,
        )

    async def related(*args, **kwargs):
        return RelatedResult(list(related_keys), True, None, 0)

    monkeypatch.setattr(wiki_compiler, "compile", identity_compile)
    monkeypatch.setattr(wiki_compiler, "find_related", related)


def _see_also_section(path: str) -> str:
    text = Path(path).read_text(encoding="utf-8")
    return text.split("## See Also", 1)[1] if "## See Also" in text else ""


def test_authored_see_also_lines_are_deduped_in_first_seen_order_and_skip_blanks() -> None:
    first = (
        "# k\n\n## See Also\n- Authored context for [[a]]\n\n"
        "- [b](../global/b.md)\n   \n- plain-key\n"
    )
    second = "## See Also\n- plain-key\n- Authored context for [[a]]\n- another [[c]]\n"

    lines = MemoryService._authored_see_also_lines(first, second)

    assert lines == ["- Authored context for [[a]]", "- plain-key", "- another [[c]]"]


def test_repeated_compiles_do_not_grow_the_authored_see_also_section(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    _enable_content_links(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db)
    for key in ("authored", "body-link", "plain-key"):
        _run(service.store(key, scope="global", key=key))
    stored = _run(
        service.store(
            "[[body-link]]\n\n## See Also\n"
            "- Authored context for [[authored]]\n\n"
            "- plain-key\n",
            scope="global",
            key="source",
        )
    )
    expected = {
        ("source", "authored", "content_link"),
        ("source", "body-link", "content_link"),
        ("source", "plain-key", "content_link"),
    }
    sections = []
    for cycle in range(3):
        assert _run(service.compact(key="source"))["source"] == "applied"
        sections.append(_see_also_section(stored.file_path))
        assert _edges(isolated_memory_db) == expected
        _run(service.store(f"entry {cycle}", scope="global", key="source"))

    assert sections[1] == sections[2]
    assert sections[0].count("\n") == sections[2].count("\n")
    assert sections[2].count("Authored context for [[authored]]") == 1
    assert sections[2].count("- plain-key") == 1


def test_compile_with_content_links_off_replaces_authored_see_also_as_before(
    tmp_path: Path, isolated_memory_db, monkeypatch
) -> None:
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: False)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    _identity_compile_stubs(service, monkeypatch, isolated_memory_db, related_keys=["target"])
    _run(service.store("target", scope="global", key="target"))
    stored = _run(
        service.store(
            "body\n\n## See Also\n- Authored context for [[target]]\n- plain-key\n",
            scope="global",
            key="source",
        )
    )

    assert _run(service.compact(key="source"))["source"] == "applied"

    text = Path(stored.file_path).read_text(encoding="utf-8")
    assert "Authored context" not in text
    assert "plain-key" not in text
    assert "- [target](../global/target.md)" in text
