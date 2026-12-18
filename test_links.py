#!/usr/bin/env python3
"""Article-link tests (no network): .venv/bin/python test_links.py"""
from __future__ import annotations

import asyncio
import os

os.environ["PORTAL_SLUG"] = "handbook"
os.environ["PORTAL_LOCALE"] = "en"
os.environ["CHATWOOT_URL"] = "http://cw.local"
os.environ["PORTAL_CACHE_TTL"] = "0"
os.environ["PORTAL_PER_PAGE"] = "100"
os.environ["AGENT_BOT_TOKEN"] = "t"

import httpx  # noqa: E402

import bot as b  # noqa: E402

PAGE = {"payload": [
    {"id": 11, "slug": "create-account", "title": "How do I create an account?",
     "content": "<p>Open example.com and click <b>Sign up</b>.</p>"},
    {"id": 12, "slug": "reset-password", "title": "Reset a password",
     "content": "<p>Use <i>Forgot password</i>.</p>"},
], "meta": {"articles_count": 2}}


def transport():
    return httpx.MockTransport(lambda r: httpx.Response(200, json=PAGE))


async def fetch():
    async with httpx.AsyncClient(transport=transport()) as c:
        return await b._fetch_portal_text(c)


async def main():
    ok = True
    text = await fetch()
    print(text)
    print("--- checks ---")

    checks = {}
    checks["URL line per article"] = text.count("URL: http://cw.local/hc/handbook/articles/") == 2
    checks["exact article url"] = "URL: http://cw.local/hc/handbook/articles/create-account" in text
    checks["url sits under its title"] = ("## How do I create an account?\nURL: "
                                          in text)

    # model already cited the right link -> leave untouched
    a = "Open example.com and click Sign up.\nhttp://cw.local/hc/handbook/articles/create-account"
    checks["model-supplied link untouched"] = b._ensure_link(a) == a

    # model dropped the link -> appended by title match. _portal_cache is
    # populated by _knowledge(); _fetch_portal_text() alone does not fill it.
    b._portal_cache["handbook"] = (0.0, text)
    a2 = "Open example.com and click Sign up. How do I create an account?"
    out = b._ensure_link(a2)
    checks["missing link appended"] = out.endswith(
        "\nhttp://cw.local/hc/handbook/articles/create-account")
    checks["appended only once"] = out.count("create-account") == 1

    # answer about a different article -- but the title must appear in the
    # answer for the heuristic to match; otherwise no link is added (correct:
    # never guess a wrong article).
    a3 = "Reset a password: reset a password works via Forgot password."
    checks["other article matched"] = b._ensure_link(a3).endswith(
        "\nhttp://cw.local/hc/handbook/articles/reset-password")
    a3b = "Use Forgot password on the login page."
    checks["no title in answer -> no guessed link"] = b._ensure_link(a3b) == a3b

    # no knowledge cached -> no link invented
    b._portal_cache.clear()
    checks["no cache -> no invented link"] = b._ensure_link("hello") == "hello"

    # a link inside the answer for another article is not duplicated
    b._portal_cache["handbook"] = (0.0, text)
    a4 = "See http://cw.local/hc/handbook/articles/reset-password"
    checks["existing hc link respected"] = b._ensure_link(a4) == a4

    for k, v in checks.items():
        print(f"{'PASS' if v else 'FAIL'}  {k}")
        ok &= v
    print("\nALL PASS" if ok else "\nSOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
