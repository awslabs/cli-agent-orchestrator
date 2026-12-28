"""``memory.store_similar``: the reply to a new note names the similar notes that exist (#1335)."""

import asyncio
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from test.fixtures.vault_factory import build_vault_fixture

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import (
    Base,
    MemoryMetadataModel,
    MemoryRelationshipModel,
)
from cli_agent_orchestrator.mcp_server import server
from cli_agent_orchestrator.services import (
    memory_gateway,
    memory_relationship_service,
    memory_service,
    memory_similar,
    settings_service,
)
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.services.memory_similar import find_similar
from cli_agent_orchestrator.services.vault import reader, reconcile
from cli_agent_orchestrator.services.vault.config import VaultConfig

LEASE = "The cobalt release lease belongs to the build worker and expires after thirty minutes."
CURATOR = "memory_manager"


def run(awaitable):
    return asyncio.run(awaitable)


@pytest.fixture
def service(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'memory.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    for module in (memory_relationship_service, reader, reconcile):
        monkeypatch.setattr(module, "SessionLocal", factory)
    monkeypatch.setattr(memory_service, "MEMORY_BASE_DIR", tmp_path / "memory")
    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: True)
    monkeypatch.setattr(settings_service, "is_memory_store_similar_enabled", lambda: True)
    monkeypatch.setattr(settings_service, "get_approved_note_rulings", lambda: [])
    monkeypatch.delenv("CAO_TERMINAL_ID", raising=False)
    monkeypatch.delenv("CAO_MEMORY_API_URL", raising=False)
    yield MemoryService(tmp_path / "memory", engine)
    engine.dispose()


def save(service, key, content=LEASE, *, scope="global", context=None, **kwargs):
    return run(service.store(content, scope=scope, key=key, terminal_context=context, **kwargs))


def similar_keys(service, stored, context=None):
    return [item.key for item in run(find_similar(service, stored, context))]


@pytest.fixture
def mcp_store(service, monkeypatch):
    monkeypatch.setattr(server, "_get_terminal_context_from_env", lambda: None)
    tool = getattr(server.memory_store, "fn", server.memory_store)

    def store(key, content=LEASE):
        return run(tool(content=content, scope="global", memory_type="project", key=key, tags=None))

    return store


def test_near_duplicate_is_listed_and_another_subject_is_not(service):
    save(service, "release-lease")
    save(service, "garden-lease", "The garden lease belongs to the city and expires in spring.")
    assert similar_keys(service, save(service, "worker-lease")) == ["release-lease"]


@pytest.mark.parametrize("content", ["Always use tabs here.", "Always use pytest here and there."])
def test_short_notes_that_share_only_filler_words_are_not_similar(service, content):
    save(service, "indentation", "Always use spaces here.")
    assert similar_keys(service, save(service, "other-rule", content)) == []


def test_short_duplicate_is_listed(service):
    save(service, "widgets-database", "Use DynamoDB for widgets-api; never SQL.")
    stored = save(service, "database-choice", "For widgets-api use DynamoDB, never a SQL database.")
    assert similar_keys(service, stored) == ["widgets-database"]


def test_words_in_another_script_count(service):
    names = "memory store server conductor"
    save(
        service,
        "one",
        f"{names} 部署之前必须 先询问用户 然后写入记录 最后检查结果 并且通知团队 必要时可回滚 每次都要留档",
    )
    stored = save(
        service,
        "two",
        f"{names} 夜间备份任务 会删除旧文件 每周清理一次 空间不足报警 并且压缩日志 失败后会重试 管理员收邮件",
    )
    assert similar_keys(service, stored) == []


def test_at_most_three_the_closest_first(service):
    for index in (2, 0, 3, 1):
        extra = " It renews itself whenever another waiting job needs more time."[: 21 * index]
        save(service, f"far-{index}", LEASE + extra)
    assert similar_keys(service, save(service, "far")) == ["far-0", "far-1", "far-2"]


def test_hook_is_one_line_of_at_most_160_characters(service):
    fits = LEASE + " " + "x" * (159 - len(LEASE))
    save(service, "fits", fits)
    save(service, "long", LEASE + "\n\n- " + "x" * 160)
    found = run(find_similar(service, save(service, "short"), None))
    assert [item.model_dump() for item in found] == [
        {"key": "fits", "hook": fits},
        {"key": "long", "hook": f"{LEASE} - {'x' * 160}"[:159] + "…"},
    ]
    assert [len(item.hook) for item in found] == [160, 160]


def test_only_a_new_note_gets_a_list(service):
    save(service, "release-lease")
    save(service, "worker-lease")
    assert similar_keys(service, save(service, "worker-lease")) == []


def test_superseded_note_is_left_out(service):
    save(service, "old-lease")
    save(service, "current-lease")
    with service._get_db_session() as db:
        db.add(
            MemoryRelationshipModel(
                scope="global",
                scope_id="",
                source_key="current-lease",
                target_key="old-lease",
                type="supersedes",
                status="active",
                origin="human",
            )
        )
        db.commit()
    assert similar_keys(service, save(service, "new-lease")) == ["current-lease"]


def test_no_list_when_superseded_notes_cannot_be_looked_up(service, mcp_store, monkeypatch, caplog):
    mcp_store("release-lease")

    def broken(self, *args, **kwargs):
        raise OSError("database is locked")

    monkeypatch.setattr(
        memory_relationship_service.MemoryRelationshipService, "superseded_targets", broken
    )
    result = mcp_store("worker-lease")
    assert result["success"] is True and "similar" not in result
    assert LEASE in service.get_wiki_path("global", None, "worker-lease").read_text()
    assert "No similar notes" in caplog.text


@pytest.mark.parametrize(
    ("kind", "expected"),
    [(None, ["a-fact", "a-plain"]), ("ruling", ["a-fact", "a-plain"]), ("state", ["a-state"])],
)
def test_state_notes_and_lasting_notes_are_never_offered_for_each_other(service, kind, expected):
    save(service, "a-fact", kind="fact")
    save(service, "a-plain")
    save(service, "a-state", kind="state")
    assert sorted(similar_keys(service, save(service, "new", kind=kind))) == expected


def test_approved_ruling_is_left_out_because_a_store_to_it_is_refused(service, monkeypatch):
    save(service, "standing-rule", kind="ruling")
    save(service, "plain")
    monkeypatch.setattr(settings_service, "get_approved_note_rulings", lambda: ["standing-rule"])
    assert similar_keys(service, save(service, "new")) == ["plain"]


@pytest.mark.parametrize("scope", ["session", "agent"])
def test_private_notes_of_another_caller_are_not_listed(service, tmp_path, scope):
    mine = {"cwd": str(tmp_path), "session_name": "mine", "agent_profile": "developer"}
    other = {"cwd": str(tmp_path), "session_name": "other", "agent_profile": "reviewer"}
    save(service, "theirs", scope=scope, context=other)
    assert similar_keys(service, save(service, "new", scope=scope, context=mine), mine) == []
    save(service, "own", scope=scope, context=mine)
    assert similar_keys(service, save(service, "newer", scope=scope, context=mine), mine) != []


def test_notes_of_other_scopes_are_not_listed(service, tmp_path):
    context = {"cwd": str(tmp_path), "session_name": "mine", "agent_profile": "developer"}
    for scope in ("project", "session", "agent", "federated"):
        save(service, f"in-{scope}", scope=scope, context=context)
    assert similar_keys(service, save(service, "new", context=context), context) == []


def test_curator_gets_no_list_where_its_recall_shows_nothing(service, tmp_path):
    curator = {"cwd": str(tmp_path), "session_name": "mine", "agent_profile": CURATOR}
    save(service, "agent-note", scope="agent", context=curator)
    save(service, "state-note", scope="session", context=curator, kind="state")
    new = save(service, "new-agent-note", scope="agent", context=curator)
    assert similar_keys(service, new, curator) == []
    new = save(service, "new-state-note", scope="session", context=curator, kind="state")
    assert similar_keys(service, new, curator) == []


def test_the_search_does_not_count_as_a_recall(service):
    save(service, "release-lease")
    assert similar_keys(service, save(service, "worker-lease")) == ["release-lease"]
    with service._get_db_session() as db:
        assert {row.access_count or 0 for row in db.query(MemoryMetadataModel)} == {0}


def test_mcp_reply_lists_similar_notes_and_a_plain_reply_is_unchanged(mcp_store):
    first = mcp_store("release-lease")
    assert list(first) == ["success", "key", "scope", "scope_id", "file_path", "action"]
    second = mcp_store("worker-lease")
    assert second.pop("similar") == [{"key": "release-lease", "hook": LEASE}]
    assert list(second) == list(first)


def test_setting_off_searches_nothing_and_leaves_the_reply_alone(mcp_store, monkeypatch):
    monkeypatch.setattr(settings_service, "is_memory_store_similar_enabled", lambda: False)
    searches = []
    real = MemoryService.recall

    def recall(self, **kwargs):
        searches.append(kwargs)
        return real(self, **kwargs)

    monkeypatch.setattr(MemoryService, "recall", recall)
    mcp_store("release-lease")
    assert "similar" not in mcp_store("worker-lease")
    assert searches == []


@pytest.fixture
def remote_replies(service, monkeypatch):
    """Send the MCP tool's stores through the memory owner's HTTP route."""
    client = TestClient(main.app, base_url="http://localhost")
    replies = []

    def post(path, body):
        response = client.post(path, json=body)
        assert response.status_code == 200, response.text
        replies.append(response.json())
        return replies[-1]

    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://memory-owner:9889")
    monkeypatch.setattr(main, "_get_memory_service", lambda: service)
    monkeypatch.setattr(memory_gateway, "_post", post)
    return replies


def test_remote_store_passes_the_owners_list_through(remote_replies, mcp_store):
    assert "similar" not in mcp_store("release-lease")
    assert list(remote_replies[0]) == ["memory", "action"]
    assert mcp_store("worker-lease")["similar"] == [{"key": "release-lease", "hook": LEASE}]


@pytest.mark.parametrize("malformed", [[{"key": "no-hook"}], ["text"], [None], {"key": "k"}, "x"])
def test_malformed_remote_list_is_ignored_and_the_store_stays_a_success(
    service, remote_replies, mcp_store, monkeypatch, malformed
):
    post = memory_gateway._post
    monkeypatch.setattr(
        memory_gateway, "_post", lambda path, body: {**post(path, body), "similar": malformed}
    )
    result = mcp_store("release-lease")
    assert result["success"] is True and "similar" not in result
    assert LEASE in service.get_wiki_path("global", None, "release-lease").read_text()


@pytest.mark.parametrize("remote", [False, True])
def test_failed_search_still_reports_the_saved_note(
    request, service, mcp_store, monkeypatch, caplog, remote
):
    if remote:
        request.getfixturevalue("remote_replies")
    mcp_store("release-lease")

    async def recall(self, **kwargs):
        raise OSError("disk")

    monkeypatch.setattr(MemoryService, "recall", recall)
    result = mcp_store("worker-lease")
    assert result["success"] is True and "similar" not in result
    assert LEASE in service.get_wiki_path("global", None, "worker-lease").read_text()
    assert "the search failed or took too long" in caplog.text


def test_hanging_search_holds_up_neither_replies_nor_the_shared_pool(
    service, mcp_store, monkeypatch
):
    mcp_store("release-lease")
    release = threading.Event()
    started, finished = [], []
    real = MemoryService.recall

    async def recall(self, **kwargs):
        started.append(kwargs)
        release.wait(30)
        finished.append(kwargs)
        return await real(self, **kwargs)

    monkeypatch.setattr(MemoryService, "recall", recall)
    monkeypatch.setattr(memory_similar, "SEARCH_SECONDS", 0.05)

    async def store(key):
        return await server.memory_store(
            content=LEASE, scope="global", memory_type="project", key=key, tags=None
        )

    async def three_saves():
        # One worker: a search in the shared pool would block everything after it.
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        replies = [await store("over-the-limit")]
        # From here a save that waits for the running search fails the test.
        monkeypatch.setattr(memory_similar, "SEARCH_SECONDS", 60)
        for key in ("second", "third"):
            replies.append(await asyncio.wait_for(store(key), 10))
        shared = await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 10)
        return replies, shared, list(finished)

    try:
        replies, shared, finished_before_the_replies = run(three_saves())
    finally:
        release.set()
    assert all(reply["success"] and "similar" not in reply for reply in replies)
    assert shared == "free"
    assert len(started) == 1 and finished_before_the_replies == []
    for key in ("over-the-limit", "second", "third"):
        assert LEASE in service.get_wiki_path("global", None, key).read_text()

    assert memory_similar._running.acquire(timeout=10), "the finished search kept its lock"
    memory_similar._running.release()
    assert mcp_store("after-the-hang")["similar"]


def test_hanging_search_does_not_hold_up_shutdown(tmp_path):
    script = """
import asyncio, time
from types import SimpleNamespace
from cli_agent_orchestrator.services import memory_similar, settings_service

async def recall(**kwargs):
    print("searching", flush=True)
    time.sleep(300)

settings_service.is_memory_store_similar_enabled = lambda: True
memory_similar.SEARCH_SECONDS = 0.5
note = SimpleNamespace(key="k", content="c", scope="global", kind=None, action="created")
print(asyncio.run(memory_similar.find_similar(SimpleNamespace(recall=recall), note, None)))
"""
    done = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "CAO_HOME_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["searching", "[]"]


def test_vault_note_is_listed(service, tmp_path, monkeypatch):
    vault = build_vault_fixture(tmp_path).vault
    monkeypatch.setattr(
        settings_service, "get_vault_config", lambda: VaultConfig(enabled=True, vaults=[vault])
    )
    first = save(service, "release-lease")
    assert first.source_kind == "vault"
    assert similar_keys(service, save(service, "worker-lease")) == ["release-lease"]
