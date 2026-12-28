"""Agent principals on backlog requests behind ``backlog.mcp.enabled`` (#1648 slice 2c)."""

import json
import sqlite3
from test.api.test_backlog import (  # noqa: F401
    ARTIFACT,
    WORKPLACE,
    add,
    approval,
    client,
    isolated,
    refresh,
    show,
    status,
    submit,
)
from test.api.test_backlog_attempts import rows
from test.api.test_backlog_conductor import (  # noqa: F401
    CONDUCTOR,
    assign,
    bind,
    cao,
    conducted,
    conductor,
    conductor_put,
    end_launch,
    next_id,
    started,
    terminal,
    worker,
)
from uuid import uuid4

import pytest

from cli_agent_orchestrator.services import event_store

KEY_CANARY = "roadmap:agentcanary"
TITLE_CANARY = "Agent title canary 7c1d"


def configure(settings, mcp=True, *, attempts=True, max_heavy=None, events=True):
    block: dict = {"enabled": True, "attempts": {"enabled": attempts}}
    if mcp is not None:
        block["mcp"] = {"enabled": mcp}
    if max_heavy is not None:
        block["max_heavy"] = max_heavy
    settings.write_text(
        json.dumps({"backlog": block, "tasks": {"enabled": True}, "events": {"enabled": events}})
    )


@pytest.fixture
def agents(cao):
    database, settings, engines = cao
    configure(settings)
    return database, settings, engines


def agent_post(api, caller, kind, *, request_key=None, path=WORKPLACE, **fields):
    return api.post(
        f"{path}/requests",
        params={"caller_id": caller},
        json={"kind": kind, **fields},
        headers={"Idempotency-Key": request_key or uuid4().hex},
    )


def agent_submit(api, caller, kind, **fields):
    response = agent_post(api, caller, kind, **fields)
    assert response.status_code in {200, 202}, response.text
    return response.json()


def request_count(database):
    ((count,),) = rows(database, "SELECT COUNT(*) FROM backlog_requests")
    return count


def actor_of(database, receipt):
    ((actor,),) = rows(
        database,
        "SELECT actor FROM backlog_requests WHERE request_id=?",
        receipt["request_id"],
    )
    return actor


def item_row(database, key):
    ((created_by, approved_at, approved_by, trust),) = rows(
        database,
        """SELECT created_by, approved_at, approved_by, approval_trust FROM backlog_items
           WHERE item_key=?""",
        key,
    )
    return created_by, approved_at, approved_by, trust


def approved_events(database, item_id):
    return [
        json.loads(payload)
        for (payload,) in rows(
            database,
            "SELECT payload FROM backlog_history WHERE kind='backlog.approved' AND item_id=?",
            item_id,
        )
    ]


def group_approved(api, group="feature"):
    """An operator item in the group and the operator's group approval, applied."""
    add(api, "operator-base", group=group)
    submit(api, "approve", group=group)
    refresh(api)


# ------------------------------------------------------------------ flag off is exactly 2b


def _caller_setup(api, tmp_path, *, bound=True):
    from test.api.test_backlog import register

    register(api, tmp_path)
    launch = terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
    if bound:
        bind(api)
    worker_id, _ = worker(launch)
    return worker_id


@pytest.mark.parametrize("variant", ["absent", "false", "string"])
@pytest.mark.parametrize("who", ["conductor", "worker", "empty"])
def test_flag_off_with_attempts_on_refuses_caller_id_with_zero_rows(cao, tmp_path, variant, who):
    database, settings, _ = cao
    configure(settings, mcp={"absent": None, "false": False, "string": "true"}[variant])
    with client() as api:
        worker_id = _caller_setup(api, tmp_path)
        add(api, "one")
        approval(api, "one")
        refresh(api)
        item = show(api, "one")
        caller = {"conductor": CONDUCTOR, "worker": worker_id, "empty": ""}[who]
        before = request_count(database)
        # Recording it as the operator's would misattribute an agent's request: refuse it.
        for kind, fields in (
            ("add", {"key": "two", "title": "Item two", "check": ARTIFACT}),
            ("unpark", {"key": "one"}),
            ("approve", {"key": "one"}),
        ):
            response = agent_post(api, caller, kind, **fields)
            assert response.status_code == 403, (kind, response.text)
            assert response.json()["detail"] == "backlog agent requests are off"
        accepted = api.post(
            f"{WORKPLACE}/items/{item['item_id']}/accept",
            params={"caller_id": caller},
            json={"check_hash": item["check_hash"]},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert accepted.status_code == 403, accepted.text
        assert accepted.json()["detail"] == "backlog agent requests are off"
        assert request_count(database) == before
        # Without caller_id, the operator's own requests are 2b's.
        assert actor_of(database, add(api, "three")) == "local-operator"


@pytest.mark.parametrize("variant", ["attempts_off", "attempts_invalid"])
def test_attempts_off_ignores_caller_id_as_slice_1_does(cao, tmp_path, variant):
    database, settings, _ = cao
    if variant == "attempts_off":
        configure(settings, mcp=True, attempts=False)
    else:
        configure(settings, mcp=True, max_heavy=99)
    with client() as api:
        worker_id = _caller_setup(api, tmp_path, bound=False)
        # A worker's add would be 403 with the flag on; here caller_id is ignored entirely.
        receipt = agent_submit(api, worker_id, "add", key="one", title="Item one", check=ARTIFACT)
        assert actor_of(database, receipt) == "local-operator"
        # An operator-only kind with caller_id is the operator's own request, as in slice 1.
        approved = agent_submit(api, worker_id, "approve", key="one")
        refresh(api)
        assert status(api, approved)["status"] == "applied"
        assert item_row(database, "one")[0] == "local-operator"
        item = show(api, "one")
        accepted = api.post(
            f"{WORKPLACE}/items/{item['item_id']}/accept",
            params={"caller_id": worker_id},
            json={"check_hash": item["check_hash"]},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert accepted.status_code in {200, 202}, accepted.text
        assert actor_of(database, accepted.json()) == "local-operator"


def test_status_reports_agents_only_when_the_server_honours_caller_id(cao, tmp_path):
    _, settings, _ = cao
    for mcp, expected in ((True, "effective"), (False, None), (None, None)):
        configure(settings, mcp=mcp)
        with client() as api:
            body = api.get("/backlog/status").json()
            assert body.get("agents") == expected, mcp
            assert body["attempts"] == "effective"


@pytest.mark.parametrize("mode", ["effective", "read_only", "off", "invalid_settings"])
@pytest.mark.parametrize("flag", [True, False])
def test_agents_are_active_only_with_the_flag_and_writable_attempts(mode, flag):
    from cli_agent_orchestrator.services.backlog.refresh import AttemptSettings

    assert AttemptSettings(mode, agents=flag).agents_active is (flag and mode == "effective")


def test_flag_on_in_an_idp_installation_honours_no_caller_id(agents, tmp_path, monkeypatch):
    from test.api.test_backlog_conductor import idp

    from cli_agent_orchestrator.services import settings_service

    database, _, _ = agents
    with client() as api:
        conducted(api, tmp_path)
    headers = idp(monkeypatch)
    # The server's rule: no agent principals outside a local installation.
    assert settings_service.get_backlog_activation_settings(False)[2]["mcp_enabled"] == 0
    # The MCP server can't tell, so it still registers the tools (docs/backlog.md says so).
    assert settings_service.is_backlog_mcp_enabled() is True
    with client() as api:
        body = api.get("/backlog/status", headers=headers).json()
        assert body["attempts"] == "read_only"
        assert "agents" not in body
        before = request_count(database)
        response = api.post(
            f"{WORKPLACE}/requests",
            params={"caller_id": CONDUCTOR},
            json={"kind": "propose", "key": "idea", "title": "Idea"},
            headers={**headers, "Idempotency-Key": uuid4().hex},
        )
        assert response.status_code == 202, response.text
        assert request_count(database) == before + 1
        # caller_id is ignored: the IdP caller files it, never the conductor's launch.
        actor = actor_of(database, response.json())
        assert actor != "local-operator" and not actor.startswith("launch:")
        ((trust,),) = rows(
            database,
            "SELECT trust FROM backlog_requests WHERE request_id=?",
            response.json()["request_id"],
        )
        assert trust == "authenticated"
        item_id = rows(database, "SELECT item_id FROM backlog_items WHERE item_key='one'")[0][0]
        started = api.post(
            f"{WORKPLACE}/items/{item_id}/start",
            params={"caller_id": CONDUCTOR},
            json={"expected_output": "Build"},
            headers={**headers, "Idempotency-Key": uuid4().hex},
        )
        assert started.status_code == 403
        assert started.json()["detail"] == "agent identity unavailable"
        assert request_count(database) == before + 1


# ------------------------------------------------------------------ roles on the route


def test_conductor_add_into_an_approved_group_is_approved_via_inherited(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        conducted(api, tmp_path)
        group_approved(api)
        launch_principal = (
            f"launch:{rows(database, 'SELECT launch_id FROM backlog_conductors')[0][0]}"
        )
        receipt = agent_submit(
            api, CONDUCTOR, "add", key="child", title="Child", group="feature", check=ARTIFACT
        )
        refresh(api)
        assert status(api, receipt)["status"] == "applied"
        created_by, approved_at, approved_by, trust = item_row(database, "child")
        assert created_by == launch_principal
        assert approved_at is not None
        # The group receipt's actor and trust, not the conductor's.
        assert (approved_by, trust) == ("local-operator", "advisory")
        item = show(api, "child")
        assert (item["state"], item["rule"]) == ("ready", "eligible")
        events = approved_events(database, item["item_id"])
        assert [event.get("via") for event in events] == ["inherited"]
        assert events[0]["check_hash"] == item["check_hash"]
        # The history row carries the stored receipt's actor and trust, as an operator's does.
        assert events[0]["trust"] == trust
        ((actor, actor_trust),) = rows(
            database,
            "SELECT actor, actor_trust FROM backlog_history WHERE kind='backlog.approved' "
            "AND item_id=?",
            item["item_id"],
        )
        assert (actor, actor_trust) == (approved_by, trust)


def test_inheritance_needs_an_approved_group_a_valid_check_and_an_add(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        conducted(api, tmp_path)
        group_approved(api)
        agent_submit(
            api, CONDUCTOR, "add", key="other", title="Other", group="other", check=ARTIFACT
        )
        agent_submit(api, CONDUCTOR, "add", key="nocheck", title="No check", group="feature")
        agent_submit(api, CONDUCTOR, "add", key="nogroup", title="No group", check=ARTIFACT)
        proposed = agent_submit(
            api, CONDUCTOR, "propose", key="proposal", title="Prop", group="feature", check=ARTIFACT
        )
        refresh(api)
        assert status(api, proposed)["status"] == "applied"
        for key in ("other", "nocheck", "nogroup", "proposal"):
            assert item_row(database, key)[1] is None, key
            assert show(api, key)["rule"] == "approval_required", key
            assert approved_events(database, show(api, key)["item_id"]) == [], key


def test_inheritance_sees_a_group_approval_applied_earlier_in_the_same_pass(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        conducted(api, tmp_path)
        add(api, "operator-base", group="feature")
        submit(api, "approve", group="feature")
        agent_submit(
            api, CONDUCTOR, "add", key="child", title="Child", group="feature", check=ARTIFACT
        )
        refresh(api)
        assert item_row(database, "child")[1] is not None
        assert show(api, "child")["rule"] == "eligible"


def test_a_group_approval_in_another_workplace_is_not_inherited(agents, tmp_path):
    from test.api.test_backlog import register

    database, _, _ = agents
    other = "/backlog/workplaces/beta"
    roots = tmp_path / "a", tmp_path / "b"
    for root in roots:
        root.mkdir()

    def rule_in(path, key):
        listed = api.get(f"{path}/items", params={"key": key})
        assert listed.status_code == 200, listed.text
        return listed.json()["items"][0]["rule"]

    with client() as api:
        # The user approves group `feature` in workplace A only.
        register(api, roots[0])
        group_approved(api)
        # Workplace B has the same group name and its own bound, live conductor.
        register(api, roots[1], slug="beta")
        terminal(CONDUCTOR, profile="cao_conductor", cwd=str(roots[1]))
        bound = api.put(
            f"{other}/conductor",
            json={"session": "cao-conductor"},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert bound.status_code in {200, 202}, bound.text
        assert api.post(f"{other}/refresh").status_code == 200
        assert api.get(f"{other}/conductor").json()["conductor"] == "live"
        receipt = agent_submit(
            api,
            CONDUCTOR,
            "add",
            path=other,
            key="beta-child",
            title="Beta child",
            group="feature",
            check=ARTIFACT,
        )
        assert api.post(f"{other}/refresh").status_code == 200
        applied = api.get(f"{other}/requests/{receipt['request_id']}").json()
        assert applied["status"] == "applied"
        # A's receipt never approves B's add: it stays a draft.
        assert item_row(database, "beta-child")[1] is None
        assert rule_in(other, "beta-child") == "approval_required"
        # Once B's own group is approved, B's next add inherits, so the draft above is A's doing.
        submit(api, "approve", group="feature", path=other)
        assert api.post(f"{other}/refresh").status_code == 200
        agent_submit(
            api,
            CONDUCTOR,
            "add",
            path=other,
            key="beta-later",
            title="Beta later",
            group="feature",
            check=ARTIFACT,
        )
        assert api.post(f"{other}/refresh").status_code == 200
        assert item_row(database, "beta-later")[1] is not None
        assert rule_in(other, "beta-later") == "eligible"


def test_an_add_from_a_launch_no_longer_bound_creates_a_draft(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        conducted(api, tmp_path)
        group_approved(api)
        receipt = agent_submit(
            api, CONDUCTOR, "add", key="child", title="Child", group="feature", check=ARTIFACT
        )
        # The conductor relaunches before the add applies: the old launch isn't the conductor.
        terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
        refresh(api)
        assert status(api, receipt)["status"] == "applied"
        assert item_row(database, "child")[1] is None
        assert show(api, "child")["rule"] == "approval_required"


def test_worker_propose_is_accepted_and_stays_a_draft(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        launch = conducted(api, tmp_path)
        group_approved(api)
        worker_id, worker_launch = worker(launch)
        receipt = agent_submit(
            api, worker_id, "propose", key="idea", title="Idea", group="feature", check=ARTIFACT
        )
        refresh(api)
        assert status(api, receipt)["status"] == "applied"
        created_by, approved_at, _, _ = item_row(database, "idea")
        assert created_by == f"launch:{worker_launch}"
        assert approved_at is None
        assert show(api, "idea")["rule"] == "approval_required"


def test_worker_add_is_403_with_zero_rows(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        launch = conducted(api, tmp_path)
        group_approved(api)
        worker_id, _ = worker(launch)
        before = request_count(database)
        response = agent_post(
            api, worker_id, "add", key="child", title="Child", group="feature", check=ARTIFACT
        )
        assert response.status_code == 403, response.text
        assert request_count(database) == before


@pytest.mark.parametrize(
    "kind, fields",
    [
        ("approve", {"key": "one"}),
        ("cancel", {"key": "one"}),
        ("set_weight", {"key": "one", "weight": "light"}),
        (
            "observe_source",
            {"source_key": "feed", "source_generation": 1, "source_health": "healthy"},
        ),
        (
            "observe_attempt",
            {
                "key": "one",
                "source_key": "feed",
                "source_generation": 1,
                "external_ref": "w1",
                "observation": "open",
            },
        ),
        ("close_attempt", {"key": "one", "attempt_id": "0" * 64}),
        ("add", {"key": "sourced", "title": "Sourced", "source_key": "feed"}),
    ],
)
@pytest.mark.parametrize("role", ["conductor", "worker"])
def test_operator_only_kinds_with_caller_id_are_403_with_zero_rows(
    agents, tmp_path, kind, fields, role
):
    database, _, _ = agents
    with client() as api:
        launch = conducted(api, tmp_path)
        caller = CONDUCTOR if role == "conductor" else worker(launch)[0]
        before = request_count(database)
        response = agent_post(api, caller, kind, **fields)
        assert response.status_code == 403, response.text
        assert request_count(database) == before


@pytest.mark.parametrize("role", ["conductor", "worker"])
def test_accept_with_caller_id_is_403_with_zero_rows(agents, tmp_path, role):
    database, _, _ = agents
    with client() as api:
        launch = conducted(api, tmp_path)
        caller = CONDUCTOR if role == "conductor" else worker(launch)[0]
        item = show(api, "one")
        before = request_count(database)
        response = api.post(
            f"{WORKPLACE}/items/{item['item_id']}/accept",
            params={"caller_id": caller},
            json={"check_hash": item["check_hash"]},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert response.status_code == 403, response.text
        assert request_count(database) == before


@pytest.mark.parametrize("mcp", [True, False])
def test_register_and_refresh_with_caller_id_are_403_while_agents_are_on(cao, tmp_path, mcp):
    database, settings, _ = cao
    configure(settings, mcp=mcp)
    other = tmp_path / "other"
    other.mkdir()
    with client() as api:
        launch = conducted(api, tmp_path)
        worker_id, _ = worker(launch)
        for caller in (CONDUCTOR, worker_id, ""):
            registered = api.post(
                "/backlog/workplaces",
                params={"caller_id": caller},
                json={"slug": "other", "root": str(other)},
            )
            refreshed = api.post(f"{WORKPLACE}/refresh", params={"caller_id": caller})
            if mcp:
                # The operator's own routes, as on accept and the conductor routes.
                for response in (registered, refreshed):
                    assert response.status_code == 403, response.text
                    assert response.json()["detail"] == "advisory local operator required"
                assert rows(database, "SELECT slug FROM backlog_workplaces") == [("demo",)]
            else:
                # The flag off is exactly 2b: caller_id is ignored.
                assert registered.status_code in {200, 201}, registered.text
                assert refreshed.status_code == 200, refreshed.text
        if not mcp:
            assert rows(database, "SELECT slug FROM backlog_workplaces ORDER BY slug") == [
                ("demo",),
                ("other",),
            ]


def test_worker_set_weight_light_on_a_heavy_item_at_max_heavy_is_403(cao, tmp_path):
    database, settings, _ = cao
    configure(settings, max_heavy=1)
    with client() as api:
        launch = conducted(api, tmp_path, "one", "two", weight="heavy")
        started(api, "one")
        worker_id, _ = worker(launch)
        before = request_count(database)
        response = agent_post(api, worker_id, "set_weight", key="two", weight="light")
        assert response.status_code == 403, response.text
        assert request_count(database) == before
        assert show(api, "two")["weight"] == "heavy"


@pytest.mark.parametrize(
    "kind, fields",
    [
        ("depend", {"key": "one", "dependency_key": "two"}),
        ("undepend", {"key": "one", "dependency_key": "two"}),
        ("park", {"key": "one", "reason": "Later"}),
        ("unpark", {"key": "one"}),
        ("prioritise", {"key": "one", "priority": 5}),
        ("set_check", {"key": "one", "check": ARTIFACT}),
    ],
)
def test_conductor_only_kinds_from_a_worker_are_403_with_zero_rows(agents, tmp_path, kind, fields):
    database, _, _ = agents
    with client() as api:
        launch = conducted(api, tmp_path, "one", "two")
        worker_id, _ = worker(launch)
        before = request_count(database)
        response = agent_post(api, worker_id, kind, **fields)
        assert response.status_code == 403, response.text
        assert request_count(database) == before


def test_unbound_workplace_is_403(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        from test.api.test_backlog import register

        register(api, tmp_path)
        terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
        before = request_count(database)
        response = agent_post(api, CONDUCTOR, "propose", key="idea", title="Idea")
        assert response.status_code == 403, response.text
        assert request_count(database) == before


def test_unknown_and_unlaunched_callers_are_403(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        conducted(api, tmp_path)
        stranger = next_id()
        loose = next_id()
        terminal(loose)
        end_launch(loose)
        before = request_count(database)
        for caller in (stranger, loose, ""):
            response = agent_post(api, caller, "propose", key="idea", title="Idea")
            assert response.status_code == 403, (caller, response.text)
        assert request_count(database) == before


def test_a_root_terminal_that_is_not_the_bound_conductor_is_403(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        conducted(api, tmp_path)
        other = next_id()
        terminal(other, "cao-other")
        response = agent_post(api, other, "propose", key="idea", title="Idea")
        assert response.status_code == 403, response.text


def test_workers_of_a_binding_that_is_not_live_are_403(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        launch = conducted(api, tmp_path)
        worker_id, _ = worker(launch)
        assert agent_post(api, worker_id, "propose", key="a", title="A").status_code == 202
        # The conductor relaunches: the bound launch is over, so its lineage is not live.
        terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
        before = request_count(database)
        for caller in (worker_id, CONDUCTOR):
            response = agent_post(api, caller, "propose", key="b", title="B")
            assert response.status_code == 403, (caller, response.text)
        assert request_count(database) == before


def test_lineage_reaches_eight_hops_and_no_further(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        launch = conducted(api, tmp_path)
        chain = []
        parent = (CONDUCTOR, launch)
        for _ in range(9):
            terminal_id = next_id()
            child_launch = terminal(terminal_id, parent=parent)
            chain.append(terminal_id)
            parent = (terminal_id, child_launch)
        assert agent_post(api, chain[7], "propose", key="eight", title="Eight").status_code == 202
        response = agent_post(api, chain[8], "propose", key="nine", title="Nine")
        assert response.status_code == 403, response.text


def test_a_grandchild_whose_middle_edge_was_pruned_is_403(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        launch = conducted(api, tmp_path)
        middle, middle_launch = worker(launch)
        grandchild = next_id()
        terminal(grandchild, parent=(middle, middle_launch))
        assert agent_post(api, grandchild, "propose", key="a", title="A").status_code == 202
        connection = sqlite3.connect(database)
        try:
            connection.execute("DELETE FROM spawn_edges WHERE launch_id=?", (middle_launch,))
            connection.commit()
        finally:
            connection.close()
        before = request_count(database)
        response = agent_post(api, grandchild, "propose", key="b", title="B")
        assert response.status_code == 403, response.text
        assert request_count(database) == before


# ------------------------------------------------------------------ not_own_item at apply


@pytest.mark.parametrize("kind", ["undepend", "unpark", "prioritise"])
def test_conductor_change_of_an_operator_item_is_not_own_item(agents, tmp_path, kind):
    database, _, _ = agents
    with client() as api:
        conducted(api, tmp_path, "one", "two")
        submit(api, "depend", key="one", dependency_key="two")
        submit(api, "park", key="one", reason="The user parked it")
        refresh(api)
        fields = {
            "undepend": {"dependency_key": "two"},
            "unpark": {},
            "prioritise": {"priority": 9},
        }[kind]
        receipt = agent_submit(api, CONDUCTOR, kind, key="one", **fields)
        refresh(api)
        assert status(api, receipt)["reason"] == "not_own_item"
        item = show(api, "one")
        assert item["priority"] == 0
        assert item["park_reason"] == "The user parked it"
        assert rows(database, "SELECT COUNT(*) FROM backlog_dependencies")[0][0] == 1


def test_conductor_change_of_its_own_item_is_applied(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        conducted(api, tmp_path, "two")
        agent_submit(api, CONDUCTOR, "add", key="mine", title="Mine", check=ARTIFACT)
        refresh(api)
        receipts = [
            agent_submit(api, CONDUCTOR, "depend", key="mine", dependency_key="two"),
            agent_submit(api, CONDUCTOR, "park", key="mine", reason="Not yet"),
        ]
        refresh(api)
        assert [status(api, r)["status"] for r in receipts] == ["applied", "applied"]
        receipts = [
            agent_submit(api, CONDUCTOR, "undepend", key="mine", dependency_key="two"),
            agent_submit(api, CONDUCTOR, "unpark", key="mine"),
            agent_submit(api, CONDUCTOR, "prioritise", key="mine", priority=7),
            agent_submit(
                api,
                CONDUCTOR,
                "set_check",
                key="mine",
                check={"kind": "artifact_present@1", "path": "other"},
            ),
        ]
        refresh(api)
        assert [status(api, r)["status"] for r in receipts] == ["applied"] * 4
        item = show(api, "mine")
        assert item["priority"] == 7 and item["park_reason"] is None
        assert item["check"] == {"kind": "artifact_present@1", "path": "other"}


def test_conductor_set_check_of_an_operator_draft_is_not_own_item(agents, tmp_path):
    _, _, _ = agents
    with client() as api:
        conducted(api, tmp_path)
        add(api, "draft")
        refresh(api)
        receipt = agent_submit(
            api,
            CONDUCTOR,
            "set_check",
            key="draft",
            check={"kind": "artifact_present@1", "path": "other"},
        )
        refresh(api)
        assert status(api, receipt)["reason"] == "not_own_item"
        assert show(api, "draft")["check"] == ARTIFACT


def test_conductor_blockers_apply_to_any_item_and_release_only_its_own_holds(agents, tmp_path):
    _, _, _ = agents
    with client() as api:
        conducted(api, tmp_path, "one", "two")
        operator_hold = submit(api, "hold", key="two", who="user", on="none", ask="Operator hold")
        receipts = [
            agent_submit(api, CONDUCTOR, "depend", key="one", dependency_key="two"),
            agent_submit(api, CONDUCTOR, "park", key="two", reason="Conductor park"),
            agent_submit(api, CONDUCTOR, "hold", key="one", who="user", on="none", ask="Ask"),
        ]
        refresh(api)
        assert [status(api, r)["status"] for r in receipts] == ["applied"] * 3
        own = agent_submit(api, CONDUCTOR, "release", key="one", hold_id=receipts[2]["request_id"])
        other = agent_submit(
            api, CONDUCTOR, "release", key="two", hold_id=operator_hold["request_id"]
        )
        refresh(api)
        assert status(api, own)["status"] == "applied"
        assert status(api, other)["reason"] == "hold_refused"


def test_worker_hold_only_on_its_own_attempt_item(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        launch = conducted(api, tmp_path, "one", "two")
        body = started(api, "one")
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        assert show(api, "one")["rule"] == "attempt_active"
        own = agent_submit(api, worker_id, "hold", key="one", who="user", on="none", ask="Need you")
        other = agent_submit(api, worker_id, "hold", key="two", who="user", on="none", ask="Hide")
        idle_id, _ = worker(launch)
        idle = agent_submit(api, idle_id, "hold", key="one", who="user", on="none", ask="Not mine")
        refresh(api)
        assert status(api, own)["status"] == "applied"
        assert status(api, other)["reason"] == "not_own_item"
        assert status(api, idle)["reason"] == "not_own_item"
        assert show(api, "two")["state"] == "ready"
        released = agent_submit(api, worker_id, "release", key="one", hold_id=own["request_id"])
        refresh(api)
        assert status(api, released)["status"] == "applied"


# ------------------------------------------------------------------ events and leaks


@pytest.mark.parametrize("events", [True, False])
def test_agent_events_carry_no_terminal_id_key_title_or_principal(cao, tmp_path, events):
    database, settings, _ = cao
    configure(settings, events=events)
    with client() as api:
        launch = conducted(api, tmp_path)
        group_approved(api)
        worker_id, _ = worker(launch)
        agent_submit(
            api,
            CONDUCTOR,
            "add",
            key=KEY_CANARY,
            title=TITLE_CANARY,
            group="feature",
            check=ARTIFACT,
        )
        agent_submit(api, worker_id, "propose", key="idea", title=TITLE_CANARY)
        refresh(api)
        receipt = agent_submit(api, CONDUCTOR, "unpark", key="one")
        refresh(api)
        assert status(api, receipt)["reason"] == "not_own_item"
    mirrored = rows(database, "SELECT kind, payload FROM cao_events WHERE kind GLOB 'backlog.*'")
    assert bool(mirrored) is events
    if events:
        kinds = {kind for kind, _ in mirrored}
        assert "backlog.approved" in kinds
        payloads = [json.loads(p) for k, p in mirrored if k == "backlog.approved"]
        assert any(payload.get("via") == "inherited" for payload in payloads)
    for _, payload in mirrored + rows(database, "SELECT kind, payload FROM backlog_history"):
        for canary in (CONDUCTOR, worker_id, KEY_CANARY, TITLE_CANARY, "launch:", str(tmp_path)):
            assert canary not in payload, (canary, payload)
        assert len(payload.encode()) < 4096


def test_event_store_mirror_has_the_inherited_approval(agents, tmp_path):
    with client() as api:
        conducted(api, tmp_path)
        group_approved(api)
        agent_submit(
            api, CONDUCTOR, "add", key="child", title="Child", group="feature", check=ARTIFACT
        )
        refresh(api)
        item_id = show(api, "child")["item_id"]
    # Read through the event store's own reader, as a consumer of the mirror would.
    mirrored = event_store.read(
        kinds=["backlog.approved"], subject_type="backlog_item", subject_id=item_id
    )["events"]
    assert [event["payload"].get("via") for event in mirrored] == ["inherited"]
    assert mirrored[0]["correlation_id"] == "demo"


def test_operator_approvals_keep_their_base_payload(agents, tmp_path):
    database, _, _ = agents
    with client() as api:
        conducted(api, tmp_path)
        group_approved(api)
        item_id = show(api, "one")["item_id"]
        assert all("via" not in event for event in approved_events(database, item_id))
        base = show(api, "operator-base")["item_id"]
        assert all("via" not in event for event in approved_events(database, base))


# ------------------------------------------------------------------ MCP tools end to end


class _Shim:
    """Route the MCP tools' HTTP calls to the in-process API, as a live server would."""

    def __init__(self, api, base):
        self.api, self.base = api, base

    def get(self, url, params=None, headers=None, timeout=None):
        return self.api.get(url.removeprefix(self.base), params=params, headers=headers)

    def post(self, url, params=None, json=None, headers=None, timeout=None):
        return self.api.post(url.removeprefix(self.base), params=params, json=json, headers=headers)


def test_mcp_tools_against_the_routes_enforce_roles_on_the_server(agents, tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from cli_agent_orchestrator.mcp_server import backlog_tools

    database, _, _ = agents
    with client() as api:
        launch = conducted(api, tmp_path, "one")
        worker_id, _ = worker(launch)
        shim = _Shim(api, backlog_tools.API_BASE_URL)
        monkeypatch.setattr(
            backlog_tools,
            "requests",
            SimpleNamespace(get=shim.get, post=shim.post, RequestException=OSError),
        )
        monkeypatch.setenv("CAO_TERMINAL_ID", worker_id)
        before = request_count(database)
        refused = asyncio.run(backlog_tools.backlog_start("demo", "one", "Write the file"))
        assert (refused["ok"], refused["status_code"]) == (False, 403)
        added = asyncio.run(backlog_tools.backlog_request("demo", "add", "w", title="W"))
        assert (added["ok"], added["status_code"]) == (False, 403)
        assert request_count(database) == before
        proposed = asyncio.run(backlog_tools.backlog_request("demo", "propose", "w", title="W"))
        assert proposed["ok"] is True and proposed["request"]["status"] == "pending"

        monkeypatch.setenv("CAO_TERMINAL_ID", CONDUCTOR)
        first = asyncio.run(backlog_tools.backlog_start("demo", "one", "Write the file"))
        assert first["ok"] is True, first
        assert first["next"] == f"assign(task_id={first['task_id']})"
        again = asyncio.run(backlog_tools.backlog_start("demo", "one", "Write the file"))
        assert (again["ok"], again["reason"]) == (False, "attempt_live")
        assert again["task_id"] == first["task_id"]
        item = asyncio.run(backlog_tools.backlog_get("demo", "one"))
        assert item["item"]["attempt"]["task_id"] == first["task_id"]
        listed = asyncio.run(backlog_tools.backlog_list("demo", state="working"))
        assert [entry["key"] for entry in listed["items"]] == ["one"]
        assert listed["next_cursor"] is None


# ------------------------------------------------------------------ the plan, directly


def _plan_snapshot(tmp_path, principal, kind="add", conductor_launch=7):
    from cli_agent_orchestrator.services.backlog.models import (
        Add,
        Pending,
        Snapshot,
        Workplace,
    )

    snapshot = Snapshot(Workplace("demo", str(tmp_path), 0, 0, 1, None, None, None, None))
    snapshot.group_approvals = {"feature": ("local-operator", "advisory")}
    snapshot.conductor_launch = conductor_launch
    intent = Add(kind=kind, key="child", title="Child", group="feature", check=ARTIFACT)
    snapshot.pending = [Pending("ab" * 32, intent, principal, 1)]
    return snapshot


@pytest.mark.parametrize(
    "identity, kind, inherited",
    [
        ("launch:7", "add", True),
        ("launch:7", "propose", False),
        ("launch:8", "add", False),
        ("local-operator", "add", False),
    ],
    ids=["conductor-add", "conductor-propose", "worker-add", "operator-add"],
)
def test_only_the_bound_conductors_add_inherits_in_the_plan(tmp_path, identity, kind, inherited):
    from cli_agent_orchestrator.services.backlog import requests as backlog_requests
    from cli_agent_orchestrator.services.backlog.models import Principal

    principal = Principal(identity, "advisory", "http")
    plan = backlog_requests.plan_requests(_plan_snapshot(tmp_path, principal, kind), 5)
    (outcome,) = plan.outcomes
    assert outcome.reason is None
    item = plan.snapshot.items["child"]
    assert (item.approved_at is not None) is inherited
    assert bool(outcome.approved) is inherited
    if inherited:
        assert (item.approved_by, item.approval_trust, item.approved_at) == (
            "local-operator",
            "advisory",
            5,
        )
        assert item.check_hash is not None


# ------------------------------------------------------------------ a pending bind or clear


@pytest.fixture
def held_loop(monkeypatch):
    """Keep the background loop from applying a queued bind or clear between two submits."""
    from cli_agent_orchestrator.services.backlog import refresh as runtime

    monkeypatch.setattr(runtime, "DEBOUNCE_SECONDS", 3600)
    monkeypatch.setattr(runtime, "REFRESH_SECONDS", 3600)


def queue_clear(api):
    response = api.delete(f"{WORKPLACE}/conductor", headers={"Idempotency-Key": uuid4().hex})
    assert response.status_code == 202, response.text
    return response.json()


def conductor_add(api, key):
    return agent_submit(api, CONDUCTOR, "add", key=key, title=key, group="feature", check=ARTIFACT)


def test_an_add_after_a_pending_clear_stays_a_draft(agents, tmp_path, held_loop):
    database, _, _ = agents
    with client() as api:
        conducted(api, tmp_path)
        group_approved(api)
        cleared = queue_clear(api)
        # The clear is still pending, so the route still resolves the old conductor.
        receipt = conductor_add(api, "child")
        refresh(api)
        assert status(api, cleared)["status"] == "applied"
        assert status(api, receipt)["status"] == "applied"
        assert item_row(database, "child")[1] is None
        assert show(api, "child")["rule"] == "approval_required"
        assert approved_events(database, show(api, "child")["item_id"]) == []
        assert conductor(api)["conductor"] == "unbound"


def test_an_add_before_a_pending_clear_keeps_its_binding(agents, tmp_path, held_loop):
    database, _, _ = agents
    with client() as api:
        conducted(api, tmp_path)
        group_approved(api)
        receipt = conductor_add(api, "child")
        queue_clear(api)
        refresh(api)
        assert status(api, receipt)["status"] == "applied"
        assert item_row(database, "child")[1] is not None
        events = approved_events(database, show(api, "child")["item_id"])
        assert [event.get("via") for event in events] == ["inherited"]
        assert conductor(api)["conductor"] == "unbound"


def test_adds_after_a_pending_bind_stay_drafts_for_both_launches(agents, tmp_path, held_loop):
    from cli_agent_orchestrator.services.backlog.models import agent_principal, parse_intent

    database, _, engines = agents
    other = next_id()
    with client() as api:
        conducted(api, tmp_path)
        group_approved(api)
        launch_b = terminal(other, "cao-conductor-b", profile="cao_conductor", cwd=str(tmp_path))
        response = conductor_put(api, {"terminal_id": other})
        assert response.status_code == 202, response.text
        from_a = conductor_add(api, "from-a")
        # B is not bound yet, so the route refuses it: file it as the route would after binding.
        intent = parse_intent(
            {"kind": "add", "key": "from-b", "title": "B", "group": "feature", "check": ARTIFACT}
        )
        from_b = engines[-1].enqueue("demo", uuid4().hex, intent, agent_principal(launch_b))
        refresh(api)
        assert [status(api, r)["status"] for r in (from_a, from_b)] == ["applied", "applied"]
        assert item_row(database, "from-a")[1] is None
        assert item_row(database, "from-b")[1] is None
        assert conductor(api)["binding"]["terminal_id"] == other


def test_a_conductor_hold_after_a_pending_clear_is_checked_as_a_workers(
    agents, tmp_path, held_loop
):
    with client() as api:
        conducted(api, tmp_path, "one", "two")
        before = agent_submit(api, CONDUCTOR, "hold", key="one", who="user", on="none", ask="A")
        queue_clear(api)
        after = agent_submit(api, CONDUCTOR, "hold", key="two", who="user", on="none", ask="B")
        refresh(api)
        assert status(api, before)["status"] == "applied"
        assert status(api, after)["reason"] == "not_own_item"
        assert show(api, "two")["state"] == "ready"
