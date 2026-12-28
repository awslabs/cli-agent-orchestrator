"""Tests for MemoryGraphProvider (U2, Issue #348).

Covers AC 1-6: topic nodes from the index, related_keys + contradiction
edges, cross-scope edge filtering, empty-scope behaviour, and a SOFT
timing assertion for NFR-1. Fixtures use a real tmp_path wiki + SQLite
engine (no mocking of the memory internals); the lint LLM is stubbed.
"""

import asyncio
import json
import time
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients.database import Base, MemoryMetadataModel
from cli_agent_orchestrator.graph.cache import GraphViewCache
from cli_agent_orchestrator.graph.models import EdgeType, GraphView, Node
from cli_agent_orchestrator.graph.providers import get_provider
from cli_agent_orchestrator.graph.providers import memory as memory_provider_module
from cli_agent_orchestrator.graph.providers.memory import MemoryGraphProvider
from cli_agent_orchestrator.services import settings_service, wiki_lint
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.services.vault.binding import (
    NativeBinding,
    VaultBinding,
    VaultConfigUnavailableError,
)
from cli_agent_orchestrator.services.vault.config import FolderMapping
from cli_agent_orchestrator.services.wiki_lint import LintIssue

BODY = "A reasonably long article body so contradiction pairing engages." + " filler" * 10


@pytest.fixture
def db_engine(tmp_path):
    db_path = tmp_path / "test.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    return engine


@pytest.fixture
def svc(tmp_path, db_engine):
    return MemoryService(base_dir=tmp_path, db_engine=db_engine)


def _write_topic(svc: MemoryService, key: str, *, content: str = BODY) -> str:
    path = svc.get_wiki_path("global", None, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return str(path)


def _write_index(svc: MemoryService, keys: list) -> None:
    index_path = svc.get_index_path("global", None)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Memory Index", "", "## global", ""]
    for key in keys:
        lines.append(
            f"- [{key}](global/{key}.md) — type:project tags:t ~10tok "
            f"updated:2026-01-01T00:00:00Z"
        )
    index_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _insert_row(db_engine, key: str, file_path: str, *, tags: str = "t", related_keys=None):
    Session = sessionmaker(bind=db_engine)
    session = Session()
    try:
        session.add(
            MemoryMetadataModel(
                key=key,
                memory_type="project",
                scope="global",
                scope_id=None,
                file_path=file_path,
                tags=tags,
                related_keys=related_keys,
            )
        )
        session.commit()
    finally:
        session.close()


def _insert_relationship(
    db_engine,
    source_key,
    target_key,
    type_="relates_to",
    origin="compiler",
    status="active",
    scope="global",
    scope_id="",
):
    """Seed a row in the memory_relationships STORE (issue #511). scope_id "" is
    the global-scope sentinel used by the relationship table."""
    import uuid as _uuid

    from cli_agent_orchestrator.clients.database import MemoryRelationshipModel

    Session = sessionmaker(bind=db_engine)
    session = Session()
    try:
        session.add(
            MemoryRelationshipModel(
                id=str(_uuid.uuid4()),
                scope=scope,
                scope_id=scope_id,
                source_key=source_key,
                target_key=target_key,
                type=type_,
                origin=origin,
                status=status,
            )
        )
        session.commit()
    finally:
        session.close()


@pytest.fixture
def populated_scope(svc, db_engine, monkeypatch):
    """Three global topics; a→b as an ACTIVE relates_to edge in the relationship
    STORE (issue #511 — the provider reads the store, not related_keys). The
    related_keys column is still set as the compiler's computation-state marker
    but is NO LONGER the graph edge source."""
    paths = {key: _write_topic(svc, key) for key in ("a", "b", "c")}
    _write_index(svc, ["a", "b", "c"])
    _insert_row(db_engine, "a", paths["a"], tags="t", related_keys="b")
    _insert_row(db_engine, "b", paths["b"], tags="t")
    _insert_row(db_engine, "c", paths["c"], tags="other")
    # Store edge a→b (compiler origin). This is what the provider projects now.
    _insert_relationship(db_engine, "a", "b", type_="relates_to", origin="compiler")

    # run_lint AND the relationship service both construct SessionLocal()
    # internally — point them at the test engine.
    _patch_lint_env(monkeypatch, db_engine, svc)
    return svc


def _patch_lint_env(monkeypatch, db_engine, svc) -> None:
    from cli_agent_orchestrator.clients import database as db_mod
    from cli_agent_orchestrator.services import memory_relationship_service as mrs_mod
    from cli_agent_orchestrator.services import memory_service as ms_mod

    session_factory = sessionmaker(bind=db_engine)
    monkeypatch.setattr(db_mod, "SessionLocal", session_factory)
    # The relationship service imported SessionLocal into its own namespace.
    monkeypatch.setattr(mrs_mod, "SessionLocal", session_factory)
    monkeypatch.setattr(ms_mod, "MEMORY_BASE_DIR", svc.base_dir)
    # Hermeticity: run_lint short-circuits on is_memory_enabled() — pin it so
    # a CAO_MEMORY_ENABLED=0 environment can't fail these tests (N3).
    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: True)


def _stub_llm_contradicts(monkeypatch) -> None:
    """Make the contradiction detector report every pair as contradictory."""
    monkeypatch.setattr(wiki_lint, "_build_llm_client", lambda: object())

    async def _fake(_client, system, user, *, timeout_s):
        return json.dumps({"contradicts": True, "summary": "a and b disagree."})

    monkeypatch.setattr(wiki_lint, "_llm_call", _fake)


def _disable_llm(monkeypatch) -> None:
    monkeypatch.setattr(wiki_lint, "_build_llm_client", lambda: None)


class TestMemoryProviderHappyPath:
    @pytest.mark.asyncio
    async def test_nodes_edges_from_populated_scope(self, populated_scope, monkeypatch):
        """AC 1-4, updated for issue #511: topic nodes for every index key; the
        relates_to edge now comes from the relationship STORE (attrs.source is
        the row ORIGIN, not "related_keys"); a store contradiction edge is
        projected when present; no edge outside the scope's node set.

        DELIBERATE EXPECTATION CHANGE (issue #511): edges are sourced from the
        durable store, not related_keys / projection-time lint. attrs.source is
        the provenance origin. A contradiction now requires a stored row, not a
        live-lint stub."""
        # The fixture already seeded the ACTIVE relates_to a→b store edge
        # (origin=compiler). No contradiction is stored here, so none projects —
        # a separate test covers store-sourced contradictions.
        # Without this, projection's lint pass ran the contradiction check
        # through whichever coding-agent CLI was on PATH (`claude -p`), with the
        # developer's own login when HOME was the real one.
        _disable_llm(monkeypatch)
        provider = MemoryGraphProvider(memory_service=populated_scope)

        view = await provider.project(scope="global")

        assert {n.id for n in view.nodes} >= {"a", "b", "c"}
        assert all(n.kind == "topic" for n in view.nodes)
        assert all(n.status.value == "active" for n in view.nodes)
        related = [e for e in view.edges if e.type == EdgeType.RELATES_TO]
        assert [(e.source, e.target) for e in related] == [("a", "b")]
        # attrs.source is now the row ORIGIN (provenance), not "related_keys".
        assert related[0].attrs["source"] == "compiler"
        # No relevance score is invented (FR-4.3).
        assert "score" not in related[0].attrs and "relevance" not in related[0].attrs

        node_ids = {n.id for n in view.nodes}
        for edge in view.edges:
            assert edge.source in node_ids and edge.target in node_ids

    @pytest.mark.asyncio
    async def test_resolvable_from_registry(self):
        assert isinstance(get_provider("memory"), MemoryGraphProvider)

    @pytest.mark.asyncio
    async def test_graph_attributes_do_not_expose_paths(self, populated_scope, monkeypatch):
        """Node and edge attrs are flags/provenance, never vault path data."""
        _disable_llm(monkeypatch)
        provider = MemoryGraphProvider(memory_service=populated_scope)

        view = await provider.project(scope="global")

        def values(value):
            if isinstance(value, dict):
                for child in value.values():
                    yield from values(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    yield from values(child)
            else:
                yield value

        for item in [*view.nodes, *view.edges]:
            for value in values(item.attrs):
                if isinstance(value, str):
                    assert "/" not in value
                    assert "\\" not in value
                    assert not value.endswith(".md")


class TestMemoryProviderEdgeCases:
    @pytest.mark.asyncio
    async def test_empty_scope_returns_empty_view(self, svc):
        """AC 5: a scope with no wiki on disk → empty GraphView, not an error."""
        provider = MemoryGraphProvider(memory_service=svc)

        view = await provider.project(scope="project", scope_id="nonexistent123")

        assert isinstance(view, GraphView)
        assert view.nodes == [] and view.edges == []

    @pytest.mark.asyncio
    async def test_invalid_scope_id_returns_empty_view(self, svc):
        """get_index_path raises ValueError for a scope_id containing a path
        separator (validate_path_component rejects it before any join); the
        ValueError branch must degrade to an empty GraphView, not raise.
        """
        provider = MemoryGraphProvider(memory_service=svc)

        view = await provider.project(scope="project", scope_id="../evil")

        assert isinstance(view, GraphView)
        assert view.nodes == [] and view.edges == []

    @pytest.mark.asyncio
    async def test_cross_scope_related_key_does_not_leak(self, svc, db_engine, monkeypatch):
        """AC 4: a related_keys row pointing outside (scope, scope_id) must
        not produce a cross-scope edge.
        """
        path_a = _write_topic(svc, "a")
        _write_index(svc, ["a"])
        # "other-scope-key" exists only in a different scope's index — from
        # this scope's perspective it is not a node, so no edge may appear.
        _insert_row(db_engine, "a", path_a, related_keys="other-scope-key")
        _disable_llm(monkeypatch)
        _patch_lint_env(monkeypatch, db_engine, svc)
        provider = MemoryGraphProvider(memory_service=svc)

        view = await provider.project(scope="global")

        assert {n.id for n in view.nodes} >= {"a"}
        assert view.edges == []

    @pytest.mark.asyncio
    async def test_stored_edge_to_out_of_node_set_target_is_dropped(
        self, svc, db_engine, monkeypatch
    ):
        """FR-2.3a: the node-set query bound must NOT replace the target check.

        The provider now passes ``source_keys=<node set>`` to bound the rows
        FETCHED, but that bounds only the SOURCE side. Here source "a" IS in the
        node set while its target "ghost" is NOT (no index entry), so the row is
        fetched and must still be dropped in Python. Without the surviving
        both-endpoints check this would emit an edge to a non-existent node,
        breaking GraphView's endpoint validation and FR-9's no-cross-scope-edge
        guarantee — i.e. a performance fix turning into a correctness bug.
        """
        path_a = _write_topic(svc, "a")
        _write_index(svc, ["a"])
        _insert_row(db_engine, "a", path_a, tags="t")
        # A real, ACTIVE store row whose target is outside this scope's node set.
        _insert_relationship(db_engine, "a", "ghost", type_="relates_to", origin="compiler")
        _disable_llm(monkeypatch)
        _patch_lint_env(monkeypatch, db_engine, svc)
        provider = MemoryGraphProvider(memory_service=svc)

        view = await provider.project(scope="global")

        assert {n.id for n in view.nodes} == {"a"}
        assert view.edges == [], "an edge whose target is outside the node set must be dropped"

    @pytest.mark.asyncio
    async def test_edge_written_by_run_lint_is_visible_in_the_same_projection(
        self, populated_scope, db_engine, monkeypatch
    ):
        """Human review (PR #524): the relationship read must happen AFTER
        run_lint, because run_lint persists its contradiction findings into the
        same store.

        Reading first made a contradiction detected during THIS projection absent
        from the graph it produced — invisible for a full cache window, then
        appearing later with no apparent cause. Here a stubbed run_lint writes a
        real store row for a pair already in the node set; the returned view must
        contain that edge.
        """
        written = {"n": 0}

        async def _lint_that_writes(project_hash, scope=None, **kw):
            # Stands in for _persist_contradictions: a real row, written while
            # run_lint is executing.
            _insert_relationship(db_engine, "b", "c", type_="contradiction", origin="wiki_lint")
            written["n"] += 1
            return []

        monkeypatch.setattr(wiki_lint, "run_lint", _lint_that_writes)
        _disable_llm(monkeypatch)
        provider = MemoryGraphProvider(memory_service=populated_scope)

        view = await provider.project(scope="global")

        assert written["n"] == 1, "run_lint must have run"
        contra = [(e.source, e.target) for e in view.edges if e.type == EdgeType.CONTRADICTION]
        assert contra == [("b", "c")], (
            "an edge run_lint wrote during this projection must appear in it; "
            f"got contradiction edges {contra}"
        )

    @pytest.mark.asyncio
    async def test_dream_relationship_types_are_projected(self, svc, db_engine, monkeypatch):
        for key in ("a", "b"):
            path = _write_topic(svc, key)
            _insert_row(db_engine, key, path, tags="t")
        _write_index(svc, ["a", "b"])
        _insert_relationship(db_engine, "a", "b", type_="derived_from", origin="dream")
        _insert_relationship(db_engine, "b", "a", type_="part_of", origin="dream")
        _disable_llm(monkeypatch)
        _patch_lint_env(monkeypatch, db_engine, svc)

        view = await MemoryGraphProvider(memory_service=svc).project(scope="global")

        assert {edge.type for edge in view.edges} == {EdgeType.DERIVED_FROM, EdgeType.PART_OF}

    @pytest.mark.asyncio
    async def test_relationship_read_is_bounded_to_the_node_set(
        self, populated_scope, db_engine, monkeypatch
    ):
        """FR-2.3a (efficiency): the provider must push the node-set filter INTO
        the query, not fetch every active row and discard the surplus in Python.

        This is an over-read, so a correctness test cannot catch it: filtering
        in Python yields exactly the same graph, just after reading the whole
        (scope, scope_id). The guard therefore asserts on the CALL at the
        service boundary — that ``source_keys`` is passed and carries this
        projection's node set. ``list_relationships`` accepting the parameter is
        a different (already covered) claim; nothing else proved the provider
        actually uses it.
        """
        from cli_agent_orchestrator.services import memory_relationship_service as _mrs

        seen = {}
        real = _mrs.MemoryRelationshipService.list_relationships

        def _recording(self, scope, scope_id, **kw):
            seen["source_keys"] = kw.get("source_keys", "MISSING")
            return real(self, scope, scope_id, **kw)

        monkeypatch.setattr(_mrs.MemoryRelationshipService, "list_relationships", _recording)
        _disable_llm(monkeypatch)
        provider = MemoryGraphProvider(memory_service=populated_scope)

        view = await provider.project(scope="global")

        assert seen.get("source_keys") not in (
            "MISSING",
            None,
        ), "the relationship read must be bounded by source_keys, not load the whole scope"
        assert set(seen["source_keys"]) == {
            "a",
            "b",
            "c",
        }, f"source_keys must carry this projection's node set, got {seen['source_keys']}"
        # And the bound must not have cost us the real edge.
        assert [(e.source, e.target) for e in view.edges] == [("a", "b")]

    @pytest.mark.asyncio
    async def test_session_scope_id_filters_shared_index(self, svc, db_engine, monkeypatch):
        """FR-9(c): session/agent entries live in the shared global index
        with scope_id embedded in the entry path; projecting one session
        must not surface another session's keys.
        """
        index_path = svc.get_index_path("session", "term-a")
        index_path.parent.mkdir(parents=True, exist_ok=True)
        index_path.write_text(
            "\n".join(
                [
                    "# Memory Index",
                    "",
                    "## session",
                    "",
                    "- [k1](session/term-a/k1.md) — type:project tags:t ~10tok "
                    "updated:2026-01-01T00:00:00Z",
                    "- [k2](session/term-b/k2.md) — type:project tags:t ~10tok "
                    "updated:2026-01-01T00:00:00Z",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        _disable_llm(monkeypatch)
        _patch_lint_env(monkeypatch, db_engine, svc)
        provider = MemoryGraphProvider(memory_service=svc)

        view = await provider.project(scope="session", scope_id="term-a")

        # term-b's k2 must not leak into term-a's graph.
        assert {n.id for n in view.nodes} == {"k1"}

    @pytest.mark.asyncio
    async def test_lint_finding_mapping(self, populated_scope, monkeypatch):
        """orphan_page/graph_density become node attrs (not edges);
        stale_claim/poison_frequency/lint_error are dropped (ADR-2);
        contradiction findings from another container are filtered (FR-9).
        """

        async def _fake_run_lint(project_hash, *, scope=None, **kw):
            return [
                LintIssue(issue_type="orphan_page", key="lonely", scope_id=None),
                LintIssue(issue_type="graph_density", key="a", description="hub"),
                LintIssue(issue_type="stale_claim", key="a", description="drop me"),
                LintIssue(issue_type="poison_frequency", key="b", severity="error"),
                LintIssue(issue_type="lint_error", key="run_lint", severity="info"),
                # Same-key contradiction from ANOTHER container — must not leak.
                LintIssue(
                    issue_type="contradiction",
                    key="a",
                    related_key="b",
                    severity="error",
                    scope_id="other-container",
                ),
            ]

        monkeypatch.setattr(wiki_lint, "run_lint", _fake_run_lint)
        provider = MemoryGraphProvider(memory_service=populated_scope)

        view = await provider.project(scope="global")

        by_id = {n.id: n for n in view.nodes}
        assert by_id["lonely"].attrs["is_orphan"] is True
        assert by_id["lonely"].kind == "topic"
        assert by_id["a"].attrs["is_hub"] is True
        # Contradictions no longer come from live lint (issue #511) — the store
        # holds none here — so only the store relates_to edge (a→b) remains.
        assert [e.type for e in view.edges] == [EdgeType.RELATES_TO]
        # EdgeType has no orphan/hub/stale/poison members.
        assert {t.value for t in EdgeType} == {
            "relates_to",
            "contradiction",
            "supersedes",
            "derived_from",
            "part_of",
        }

    @pytest.mark.asyncio
    async def test_project_completes_under_two_seconds(self, populated_scope, monkeypatch):
        """AC 6 / NFR-1: SOFT timing assertion (not a hard CI gate) — a small
        scope with the LLM detector disabled projects well under 2s.
        """
        _disable_llm(monkeypatch)
        provider = MemoryGraphProvider(memory_service=populated_scope)

        start = time.monotonic()
        await provider.project(scope="global")
        elapsed = time.monotonic() - start

        # Soft NFR-1 bound; loosen rather than gate CI on it if it flakes.
        assert elapsed < 2.0, f"project() took {elapsed:.2f}s (soft NFR-1 bound)"

    @pytest.mark.asyncio
    async def test_run_lint_failure_degrades_to_lint_free_graph(self, populated_scope, monkeypatch):
        """A run_lint failure must degrade to a lint-free graph (topic nodes
        still returned) with meta["lint_error"] set, rather than raising.
        """

        async def _raise_runtime_error(project_hash, *, scope=None, **kw):
            raise RuntimeError("lint backend unavailable")

        monkeypatch.setattr(wiki_lint, "run_lint", _raise_runtime_error)
        provider = MemoryGraphProvider(memory_service=populated_scope)

        view = await provider.project(scope="global")

        assert {n.id for n in view.nodes} >= {"a", "b", "c"}
        assert view.meta["lint_error"] == "RuntimeError"

    @pytest.mark.asyncio
    async def test_run_lint_cancelled_error_propagates(self, populated_scope, monkeypatch):
        """asyncio.CancelledError from run_lint must propagate, not be
        swallowed by the general lint-failure handler.
        """

        async def _raise_cancelled(project_hash, *, scope=None, **kw):
            raise asyncio.CancelledError()

        monkeypatch.setattr(wiki_lint, "run_lint", _raise_cancelled)
        provider = MemoryGraphProvider(memory_service=populated_scope)

        with pytest.raises(asyncio.CancelledError):
            await provider.project(scope="global")

    @pytest.mark.asyncio
    async def test_lint_disabled_skips_run_lint_and_keeps_related_topology(
        self, populated_scope, monkeypatch
    ):
        run_lint = AsyncMock(return_value=[])
        monkeypatch.setattr(wiki_lint, "run_lint", run_lint)
        provider = MemoryGraphProvider(
            memory_service=populated_scope,
            lint_enabled=lambda: False,
        )

        view = await provider.project(scope="global")

        run_lint.assert_not_called()
        assert {n.id for n in view.nodes} >= {"a", "b", "c"}
        assert [(e.source, e.target, e.type) for e in view.edges] == [
            ("a", "b", EdgeType.RELATES_TO)
        ]
        assert view.meta["lint_enabled"] is False
        assert view.meta["lint_enrichment"] == "disabled_by_setting"
        assert set(view.meta["disabled_enrichments"]) == {
            "orphan_page",
            "contradiction",
            "stale_claim",
            "poison_frequency",
            "graph_density",
        }
        by_id = {n.id: n for n in view.nodes}
        assert "is_hub" not in by_id["a"].attrs
        assert all(e.type != EdgeType.CONTRADICTION for e in view.edges)

    @pytest.mark.asyncio
    async def test_unavailable_vault_binding_fails_closed(self, populated_scope, monkeypatch):
        """Unknown vault ownership must not expose a retained native projection."""
        run_lint = AsyncMock(return_value=[])
        monkeypatch.setattr(wiki_lint, "run_lint", run_lint)

        def unavailable_binding(*_args):
            raise VaultConfigUnavailableError("invalid vault configuration")

        provider = MemoryGraphProvider(
            memory_service=populated_scope,
            lint_enabled=lambda: True,
            binding_resolver=unavailable_binding,
        )

        view = await provider.project(scope="global")

        run_lint.assert_not_awaited()
        assert view.nodes == []
        assert view.edges == []
        assert view.meta["boundary_cause"] == "vault_config_unavailable"

    @pytest.mark.asyncio
    async def test_index_disabled_vault_binding_has_empty_graph_with_boundary_cause(
        self, populated_scope, tmp_path
    ):
        mapping = FolderMapping(folder="Mapped", scope="global", index=False)
        resolved = VaultBinding(
            scope="global",
            scope_id=None,
            vault_id="vault",
            root=str(tmp_path),
            mapping=mapping,
        )
        provider = MemoryGraphProvider(
            memory_service=populated_scope,
            lint_enabled=lambda: True,
            binding_resolver=lambda *_args: resolved,
        )

        view = await provider.project(scope="global")

        assert view.nodes == []
        assert view.edges == []
        assert view.meta["boundary_cause"] == "not_indexable"

    @pytest.mark.asyncio
    async def test_graph_cache_key_changes_when_vault_binding_becomes_not_indexable(
        self, populated_scope, tmp_path, monkeypatch
    ):
        """Current binding policy must not reuse an authorized warm graph."""
        monkeypatch.setattr(memory_provider_module, "_CACHE", GraphViewCache())
        mapping = FolderMapping(folder="Mapped", scope="global", index=True)
        current = {
            "binding": VaultBinding(
                scope="global",
                scope_id=None,
                vault_id="vault",
                root=str(tmp_path),
                mapping=mapping,
                managed_folder="CAO",
                exclude=("Mapped/Private/**",),
            )
        }
        provider = MemoryGraphProvider(
            memory_service=populated_scope,
            lint_enabled=lambda: True,
            binding_resolver=lambda *_args: current["binding"],
        )
        fingerprints = [memory_provider_module.binding_fingerprint(current["binding"])]
        assert fingerprints[0] == memory_provider_module.binding_fingerprint(
            replace(current["binding"])
        )

        async def build(_scope, _scope_id, _lint_enabled, resolved_binding):
            if (
                isinstance(resolved_binding, VaultBinding)
                and resolved_binding.index
                and resolved_binding.mapping.folder == "Mapped"
                and resolved_binding.exclude == ("Mapped/Private/**",)
            ):
                return GraphView(
                    nodes=[Node(id="authorized", kind="topic", label="authorized")],
                    edges=[],
                    meta={"provider": "memory"},
                )
            boundary = (
                {"boundary_cause": "not_indexable"}
                if isinstance(resolved_binding, VaultBinding)
                else {}
            )
            return GraphView(nodes=[], edges=[], meta={"provider": "memory", **boundary})

        monkeypatch.setattr(provider, "_build", AsyncMock(side_effect=build))

        first = await provider.project(scope="global")
        warm = await provider.project(scope="global")
        current["binding"] = VaultBinding(
            scope="global",
            scope_id=None,
            vault_id="vault",
            root=str(tmp_path),
            mapping=mapping.model_copy(update={"folder": "Mapped/Public"}),
            managed_folder="CAO",
            exclude=("Mapped/Private/**",),
        )
        fingerprints.append(memory_provider_module.binding_fingerprint(current["binding"]))
        narrowed = await provider.project(scope="global")
        current["binding"] = VaultBinding(
            scope="global",
            scope_id=None,
            vault_id="vault",
            root=str(tmp_path),
            mapping=mapping,
            managed_folder="CAO",
            exclude=("Mapped/**",),
        )
        fingerprints.append(memory_provider_module.binding_fingerprint(current["binding"]))
        excluded = await provider.project(scope="global")
        current["binding"] = VaultBinding(
            scope="global",
            scope_id=None,
            vault_id="vault",
            root=str(tmp_path),
            mapping=mapping.model_copy(update={"index": False}),
            managed_folder="CAO",
            exclude=("Mapped/Private/**",),
        )
        fingerprints.append(memory_provider_module.binding_fingerprint(current["binding"]))
        revoked = await provider.project(scope="global")
        current["binding"] = NativeBinding(scope="global", scope_id=None)
        fingerprints.append(memory_provider_module.binding_fingerprint(current["binding"]))
        disabled = await provider.project(scope="global")

        assert ([node.id for node in first.nodes], first.meta["cached"]) == (
            ["authorized"],
            False,
        )
        assert ([node.id for node in warm.nodes], warm.meta["cached"]) == (
            ["authorized"],
            True,
        )
        assert narrowed.nodes == []
        assert narrowed.meta["cached"] is False
        assert excluded.nodes == []
        assert excluded.meta["cached"] is False
        assert revoked.nodes == []
        assert revoked.edges == []
        assert revoked.meta["cached"] is False
        assert revoked.meta["boundary_cause"] == "not_indexable"
        assert disabled.nodes == []
        assert disabled.edges == []
        assert disabled.meta["cached"] is False
        assert len(set(fingerprints)) == len(fingerprints)
        assert provider._build.await_count == 5
