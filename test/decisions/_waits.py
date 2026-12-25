"""Shared wait budget for the fake deciders in test/decisions."""

import asyncio

STARTUP_WAIT_SECONDS = 30.0


async def wait_started(event: asyncio.Event) -> None:
    """Wait until a fake decider sets ``event``.

    The cap is generous on purpose. The wait is event-driven, so a healthy run returns in
    milliseconds and only a hang pays the full cap. A loaded CI runner can take longer than
    a second to start the decider, which is why a tight budget made these tests flaky.
    """
    await asyncio.wait_for(event.wait(), STARTUP_WAIT_SECONDS)
