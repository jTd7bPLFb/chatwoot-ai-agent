#!/usr/bin/env python3
"""Offline self-test: runs the webhook handler against a stub Chatwoot + stub LLM.

No network, no real Chatwoot needed:  .venv/bin/python selftest.py
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os

os.environ.setdefault("AGENT_BOT_TOKEN", "test-token")
os.environ.setdefault("AGENT_BOT_ID", "7")
os.environ.setdefault("CHATWOOT_ACCOUNT_ID", "1")
os.environ.setdefault("WEBHOOK_SECRET", "s3cret")
os.environ.setdefault("HANDOFF_LABEL", "needs_human")
os.environ["LLM_API_KEY"] = "test-llm-key"
os.environ["FAQ_FILE"] = os.path.join(os.path.dirname(__file__), "faq.md")

import httpx  # noqa: E402

import bot as botmod  # noqa: E402


def _attached(resp: httpx.Response, req: httpx.Request) -> httpx.Response:
    """Responses built by hand need the request attached for raise_for_status()."""
    resp.request = req
    return resp


class Recorder:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.llm_fails = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/messages" in url and request.method == "GET":
            self.calls.append(("GET", url, {}))
            return httpx.Response(200, json={"payload": [
                {"id": 1, "content": "hi", "message_type": 0,
                 "sender_type": "Contact", "private": False},
                {"id": 2, "content": "Hello! How can I help?",
                 "message_type": 1, "sender_type": "AgentBot", "private": False},
                {"id": 3, "content": "how do I create an account?",
                 "message_type": 0, "sender_type": "Contact", "private": False},
            ]})
        if url.endswith("/messages") and request.method == "POST":
            body = json.loads(request.content)
            self.calls.append(("POST", url, body))
            return httpx.Response(200, json={"id": 99})
        if "/toggle_status" in url:
            self.calls.append(("POST", url, json.loads(request.content)))
            return httpx.Response(200, json={"payload": {"success": True}})
        if "/labels" in url:
            self.calls.append(("POST", url, json.loads(request.content)))
            return httpx.Response(200, json={"ok": True})
        if url.endswith("/chat/completions"):
            self.calls.append(("LLM", url, json.loads(request.content)))
            if self.llm_fails:
                return httpx.Response(500, json={"error": "boom"})
            return httpx.Response(200, json={"choices": [{"message": {
                "content": "Open example.com and click Sign up."}}],
                "usage": {"prompt_tokens": 1800, "completion_tokens": 42,
                          "prompt_cache_hit_tokens": 1500,
                          "prompt_cache_miss_tokens": 300}})
        raise AssertionError(f"unexpected {request.method} {url}")


def sign(raw: bytes, ts: str) -> str:
    return "sha256=" + hmac.new(b"s3cret", f"{ts}.".encode() + raw,
                               hashlib.sha256).hexdigest()


def make_event(**over):
    # Real Chatwoot agent-bot payload for a customer message:
    #   sender has NO "type" key (Contact#webhook_data), the top-level
    #   "sender_type" does not exist either. See Message#webhook_data.
    ev = {
        "event": "message_created",
        "id": 3,
        "content": "how do I create an account?",
        "message_type": "incoming",
        "private": False,
        "sender": {"id": 55, "name": "customer", "contact_type": "visitor",
                   "identifier": "abc", "phone_number": "+1555"},
        "conversation": {"id": 42, "display_id": 42, "status": "pending"},
        "account": {"id": 1},
    }
    ev.update(over)
    return ev


async def case(name, event, recorder: Recorder, expect_calls: int):
    raw = json.dumps(event).encode()
    ts = str(int(__import__("time").time()))
    headers = {"x-chatwoot-signature": sign(raw, ts), "x-chatwoot-timestamp": ts,
               "content-type": "application/json"}

    async def fake_post(self, url, **kw):
        headers_in = kw.get("headers", {})
        u = str(url)
        if ("/messages" in u or "/toggle_status" in u or "/labels" in u
                or u.endswith("/chat/completions")):
            body = b"" if kw.get("json") is None else json.dumps(kw["json"]).encode()
            req = httpx.Request("POST", url, headers=headers_in, content=body)
            return _attached(recorder.handler(req), req)
        raise AssertionError(url)

    recorder.calls.clear()
    for meth in ("post",):
        setattr(httpx.AsyncClient, meth, fake_post)
    orig_get = httpx.AsyncClient.get

    async def fake_get(self, url, **kw):
        req = httpx.Request("GET", url, headers=kw.get("headers", {}))
        return _attached(recorder.handler(req), req)
    httpx.AsyncClient.get = fake_get
    try:
        req = httpx.Request("POST", "http://test/webhook", headers=headers, content=raw)
        resp = await botmod.webhook(RequestShim(req, raw, headers))
    finally:
        httpx.AsyncClient.get = orig_get

    n = len(recorder.calls)
    ok = n == expect_calls
    print(f"{'PASS' if ok else 'FAIL'}  {name:44s} calls={n} resp={resp}")
    for c in recorder.calls:
        print("        ", c[0], str(c[1]).split("/".join(["/api/v1/accounts/1"]))[-1][:60],
              json.dumps(c[2])[:160])
    return ok


class RequestShim:
    """Minimal Starlette-FastAPI Request stand-in."""

    def __init__(self, req: httpx.Request, raw: bytes, headers: dict):
        self._raw = raw
        self.headers = headers

    async def body(self):
        return self._raw


async def main():
    r = Recorder()
    results = []

    # 1. happy path: incoming customer msg in pending conversation -> LLM -> reply
    results.append(await case("incoming customer message -> LLM reply",
                              make_event(), r, expect_calls=3))

    # 2. bot's own outgoing message must be ignored (no loop)
    results.append(await case("outgoing message from AgentBot -> ignored",
                              make_event(message_type="outgoing",
                                         sender={"id": 7, "type": "agent_bot"}),
                              r, expect_calls=0))

    # 2b. an agent's message in the same conversation (User sender)
    results.append(await case("agent (User) message -> ignored",
                              make_event(message_type="outgoing",
                                         sender={"id": 2, "name": "agent",
                                                 "type": "user"}),
                              r, expect_calls=0))

    # 2c. agent private note must not be answered either
    results.append(await case("private note -> ignored",
                              make_event(private=True), r, expect_calls=0))

    # 2d. history from the payload when present (no GET needed)
    results.append(await case("history taken from payload (no GET)", make_event(
        messages=[
            {"id": 1, "content": "hi", "message_type": 0, "sender_type": "Contact",
             "private": False},
            {"id": 2, "content": "Hello! How can I help?", "message_type": 1,
             "sender_type": "AgentBot", "private": False},
            {"id": 3, "content": "how do I create an account?", "message_type": 0,
             "sender_type": "Contact", "private": False},
        ]), r, expect_calls=2))

    # 3. human agent took over (status open) -> ignored
    results.append(await case("pending->open (human owns it) -> ignored",
                              make_event(conversation={"id": 42, "status": "open"}),
                              r, expect_calls=0))

    # 4. wrong event type
    results.append(await case("message_updated event -> ignored",
                              make_event(event="message_updated"), r, expect_calls=0))

    # 5. LLM says HANDOFF -> toggle_status open + label
    orig_llm = botmod._llm

    async def handoff_llm(client, history):
        return "HANDOFF"
    botmod._llm = handoff_llm
    # now: reply (HANDOFF_TEXT) + toggle_status + label = 3 calls
    results.append(await case("LLM returns HANDOFF -> reply + status open + label",
                              make_event(), r, expect_calls=4))
    botmod._llm = orig_llm

    # 6. LLM blows up -> handoff, no crash
    r.llm_fails = True
    # LLM call (recorded) + reply + toggle_status + label = 4.
    results.append(await case("LLM HTTP 500 -> handoff, no crash",
                              make_event(), r, expect_calls=5))
    r.llm_fails = False

    print("\nALL PASS" if all(results) else "\nSOME FAILED")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
