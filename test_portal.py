#!/usr/bin/env python3
"""Portal-knowledge test: no network, stubs /hc/.../articles.

  .venv/bin/python test_portal.py
"""
from __future__ import annotations

import asyncio
import json
import os

os.environ["PORTAL_SLUG"] = "handbook"
os.environ["PORTAL_LOCALE"] = "en"
os.environ["CHATWOOT_URL"] = "http://cw.local"
os.environ["PORTAL_CACHE_TTL"] = "0"
os.environ["PORTAL_PER_PAGE"] = "2"          # force pagination
os.environ["AGENT_BOT_TOKEN"] = "t"
os.environ["LLM_API_KEY"] = "k"

import httpx  # noqa: E402

import bot as botmod  # noqa: E402

PAGES = {
    1: {"payload": [
        {"id": 11, "slug": "create-account", "title": "How do I create an account?",
         "content": "<p>Open example.com and click <b>Sign up</b>.</p>"
                    "<p><img src='/x.png' alt='Sign up button'></p>"},
        {"id": 12, "slug": "reset-password", "title": "Reset a password",
         "content": "<p>Use <i>Forgot password</i>.</p>"},
    ], "meta": {"articles_count": 3}},
    2: {"payload": [
        {"id": 13, "slug": "refunds", "title": "Refunds",
         "content": "<ul><li>Contact support</li><li>Include order id</li></ul>"},
    ], "meta": {"articles_count": 3}},
}

calls: list[str] = []


def handler(request: httpx.Request) -> httpx.Response:
    calls.append(str(request.url))
    page = int(request.url.params.get("page", "1"))
    body = PAGES.get(page, {"payload": [], "meta": {"articles_count": 3}})
    return httpx.Response(200, json=body)


async def main():
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        text = await botmod._fetch_portal_text(client)

    print("--- knowledge text ---")
    print(text)
    print("--- requests ---")
    for c in calls:
        print(" ", c)
    print("--- assertions ---")
    checks = {
        "fetched 2 pages": len(calls) == 2,
        "no html tags leak": "<p>" not in text and "<b>" not in text,
        "title kept": "## How do I create an account?" in text,
        "bold text kept": "Sign up" in text,
        "image alt surfaced": "[image: Sign up button]" in text,
        "list items kept": "Contact support" in text,
        "third article present": "## Refunds" in text,
        "no draft/archived fields relied on": "status" not in text,
    }
    ok = True
    for name, cond in checks.items():
        print(f"{'PASS' if cond else 'FAIL'}  {name}")
        ok &= cond

    # cache: second call inside TTL must not hit the network
    botmod.PORTAL_CACHE_TTL = 300
    botmod._portal_cache.clear()
    transport2 = httpx.MockTransport(handler)
    calls.clear()
    async with httpx.AsyncClient(transport=transport2) as client:
        a = await botmod._knowledge(client)
        n_after_first = len(calls)
        b = await botmod._knowledge(client)
    cached = len(calls) == n_after_first and a == b
    print(f"{'PASS' if cached else 'FAIL'}  second call served from cache "
          f"(requests first={n_after_first} total={len(calls)})")
    ok &= cached

    # portal failure -> falls back to stale cache, not to an empty prompt
    transport3 = httpx.MockTransport(lambda r: httpx.Response(500))
    async with httpx.AsyncClient(transport=transport3) as client:
        c = await botmod._knowledge(client)
    fallback = c == a and "create an account" in c
    print(f"{'PASS' if fallback else 'FAIL'}  5xx on portal -> stale cache used")
    ok &= fallback

    print("\nALL PASS" if ok else "\nSOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
