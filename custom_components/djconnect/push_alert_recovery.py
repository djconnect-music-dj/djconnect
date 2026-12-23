"""Recovery before a committed alert enters its once-only dispatch."""

import asyncio


def schedule_committed_alert(coroutine, *schedulers):
    """Offer the same unstarted alert to another HA scheduler after refusal."""
    for schedule in schedulers:
        if not callable(schedule):
            continue
        try:
            schedule(coroutine)
        except RuntimeError:
            continue
        return True
    coroutine.close()
    return False


async def reserve_alert_challenge(reserve, *, verify, deadline, clock):
    """Retry a transient reservation failure within the original alert deadline."""
    for delay in (0.25, 0.75):
        await verify()
        reply = await reserve()
        if reply.status not in {429, 502, 503, 504} or clock() + delay >= deadline:
            return reply
        await asyncio.sleep(delay)
    await verify()
    return await reserve()
