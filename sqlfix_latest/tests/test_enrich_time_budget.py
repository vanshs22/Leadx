"""Optional enrichment stages must yield to a time budget so a lead returns what it already found."""
import asyncio

from app.integrations.prod import enricher


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


async def _slow(seconds, value="done"):
    await asyncio.sleep(seconds)
    return value


def test_without_a_budget_stages_run_normally():
    assert _run(enricher._within_budget(_slow(0.01), need=5.0)) == "done"


def test_stage_is_skipped_when_not_enough_time_remains():
    async def go():
        token = enricher.set_enrich_budget(2.0)
        try:
            return await enricher._within_budget(_slow(0.01), need=5.0, default="skipped")
        finally:
            enricher.reset_enrich_budget(token)
    assert _run(go()) == "skipped"


def test_slow_stage_is_capped_and_returns_default():
    async def go():
        token = enricher.set_enrich_budget(4.0)
        try:
            return await enricher._within_budget(_slow(30), need=1.0, keep=2.0, default="capped")
        finally:
            enricher.reset_enrich_budget(token)
    import time
    t = time.monotonic()
    assert _run(go()) == "capped"
    assert time.monotonic() - t < 6


def test_budget_is_scoped_to_the_context():
    async def go():
        token = enricher.set_enrich_budget(1.0)
        enricher.reset_enrich_budget(token)
        return enricher._time_left()
    assert _run(go()) == float("inf")
