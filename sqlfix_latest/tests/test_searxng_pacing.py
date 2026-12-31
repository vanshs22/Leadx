"""Bursts make the engines behind the free search service refuse, so requests to it are limited."""
import asyncio

from app.integrations.prod import web_search


def test_only_a_few_searches_run_at_once(monkeypatch):
    running, most = 0, 0

    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return {"results": []}

    class Client:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, *_, **__):
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.01)
            running -= 1
            return Reply()

    monkeypatch.setenv("SEARXNG_URL", "http://search.test")
    monkeypatch.setattr(web_search.httpx, "AsyncClient", Client)

    async def many():
        await asyncio.gather(*(web_search.searxng_search(f"query {n}", 1) for n in range(8)))

    asyncio.run(many())
    assert most == 2
