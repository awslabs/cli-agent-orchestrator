"""The needs-you acceptance rule and the late setting (#1648 slice 3, part 3a-2)."""

import pytest

ARTIFACT = {"kind": "artifact_present@1", "path": "artifact"}
PERSON = {"kind": "person_accepted@1", "who": "local-operator", "ask": "Review"}
SOMEONE = PERSON | {"who": "someone-else"}


@pytest.mark.parametrize(
    ("check", "failed", "expected"),
    [
        # `failed` counts every failing leaf, the unmet person leaves included.
        (PERSON, 1, True),
        ({"all": [ARTIFACT, PERSON]}, 1, True),
        ({"all": [ARTIFACT, PERSON]}, 2, False),
        ({"all": [PERSON, {"any": [PERSON]}]}, 2, True),
        ({"all": [ARTIFACT, PERSON, PERSON]}, 2, True),
        ({"all": [ARTIFACT, PERSON, PERSON]}, 3, False),
        ({"any": [ARTIFACT, PERSON]}, 2, True),
        ({"any": [ARTIFACT, {"all": [PERSON, PERSON]}]}, 3, True),
        ({"any": [ARTIFACT, {"all": [ARTIFACT, PERSON]}]}, 3, False),
        ({"all": [PERSON, SOMEONE]}, 2, False),
        (SOMEONE, 1, False),
        ({"any": [SOMEONE, PERSON]}, 2, True),
        (ARTIFACT, 1, False),
        (ARTIFACT, 0, False),
    ],
)
def test_accepting_can_change_the_outcome(check, failed, expected):
    from cli_agent_orchestrator.services.backlog.person_rows import acceptance_matters

    assert acceptance_matters(check, failed) is expected


def test_the_late_hours_reach_the_wake_settings_in_milliseconds():
    from cli_agent_orchestrator.services.backlog.wakes import WakeSettings

    numbers = {
        "wake_mode": "dry_run",
        "wake_reason": None,
        "wake_max_per_episode": 3,
        "wake_spacing_seconds": 1_800,
        "wake_min_interval_seconds": 300,
        "wake_max_items": 3,
        "wake_late_ready_hours": 5,
        "wake_needs_you_feed": True,
    }
    assert WakeSettings.from_numbers(numbers).late_ready_ms == 5 * 3_600_000
    assert WakeSettings("dry_run").late_ready_ms == 6 * 3_600_000
    assert WakeSettings.from_numbers(numbers).needs_you_feed is True
    assert WakeSettings("dry_run").needs_you_feed is False


def test_an_action_never_reads_a_key_as_an_option():
    from cli_agent_orchestrator.services.backlog.person_rows import command

    assert command("accept", "demo", "b-117") == "cao backlog accept --workplace demo b-117"
    assert command("accept", "demo", "--json") == "cao backlog accept --workplace demo -- --json"
