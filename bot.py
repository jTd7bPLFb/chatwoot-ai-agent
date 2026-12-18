#!/usr/bin/env python3
"""
Chatwoot AgentBot -- customer-facing AI reply bot.

Flow:
    Chatwoot inbox (WhatsApp / website widget / ...)
        -> AgentBot webhook (POST /webhook)
        -> filter: incoming message from a Contact only, in a pending conversation
        -> LLM (OpenAI-compatible: DeepSeek, OpenAI, ... or FAQ mode)
        -> POST /api/v1/accounts/{acct}/conversations/{id}/messages as AgentBot
        -> optionally toggle_status -> open  (human handoff)

Run:  uvicorn bot:app --host 127.0.0.1 --port 8099
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
from typing import Any

import re

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("cwbot")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
def _env_int(name: str, default: int) -> int:
    """int(os.getenv) but a bad value warns and falls back instead of
    killing the process at import time ("1 # comment" style mistakes)."""
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        log.error("env %s=%r is not an integer - using %d", name, raw, default)
        return default


# Config
# --------------------------------------------------------------------------
CHATWOOT_URL = os.getenv("CHATWOOT_URL", "http://127.0.0.1:3000").rstrip("/")
ACCOUNT_ID = _env_int("CHATWOOT_ACCOUNT_ID", 1)
AGENT_BOT_TOKEN = os.getenv("AGENT_BOT_TOKEN", "").strip()   # AgentBot access_token
AGENT_BOT_ID = _env_int("AGENT_BOT_ID", 1)
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()     # verify incoming payloads
HANDOFF_LABEL = os.getenv("HANDOFF_LABEL", "").strip()       # optional label on handoff
# What the customer is told when the bot cannot answer and opens the
# conversation for a human. Empty string = say nothing (old behaviour).
HANDOFF_TEXT = os.getenv(
    "HANDOFF_TEXT",
    "I don't have an answer for that. Let me connect you with a member of our team.")


# LLM (OpenAI-compatible). Leave LLM_API_KEY empty to run in FAQ-only mode.
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com")
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-flash")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")

FAQ_FILE = os.getenv("FAQ_FILE", os.path.join(os.path.dirname(__file__), "faq.md"))

# Knowledge source: Chatwoot Help Center (portal) articles.
# PORTAL_SLUG empty -> fall back to the local FAQ_FILE.
PORTAL_SLUG = os.getenv("PORTAL_SLUG", "")            # e.g. "handbook"
PORTAL_LOCALE = os.getenv("PORTAL_LOCALE", "en")
PORTAL_BASE_URL = os.getenv("PORTAL_BASE_URL", "").strip().rstrip("/")  # optional, default = CHATWOOT_URL
PORTAL_CACHE_TTL = _env_int("PORTAL_CACHE_TTL", 300)   # seconds
PORTAL_PER_PAGE = _env_int("PORTAL_PER_PAGE", 100)
# Public origin of the help center, i.e. what the customer clicks.
# Default: same as the Chatwoot host (HELPCENTER_URL / FRONTEND_URL in Chatwoot).
HELP_CENTER_URL = os.getenv("HELP_CENTER_URL", "").strip().rstrip("/")
# Static link to WhatsApp/website widget replies; the model only writes the
# "see <url>" part when INCLUDE_LINKS is true.
INCLUDE_LINKS = os.getenv("INCLUDE_LINKS", "true").lower() in ("1", "true", "yes")
# Append the same link as a separate last line if the model forgot it.
FORCE_LINK_ON_ANSWER = os.getenv("FORCE_LINK_ON_ANSWER", "true").lower() in ("1", "true", "yes")

SYSTEM_PROMPT = os.getenv(
    "SYSTEM_PROMPT",
    "You are a customer support assistant for {company}. Reply in the customer's "
    "language, briefly (max 3 sentences, plain text, no markdown).\n"
    "Greetings, thanks, small talk and questions about you (who you are, what you "
    "can do) are NOT support questions: answer them yourself in a friendly sentence "
    "without using the knowledge below and without a URL.\n"
    "For any factual support question answer ONLY from the knowledge below. If the "
    "answer is not there, reply with exactly the token HANDOFF and nothing else.\n"
    "Each knowledge entry has the URL of its help-center article. When you answer "
    "from an entry, end your reply with that URL on its own line, copied exactly "
    "as written. Do not invent URLs and do not write any other link. The URL is a "
    "literal string: never write a variable name or placeholder such as "
    "CHATWOOT_URL, HELP_CENTER_URL or PORTAL_SLUG. If you cannot reproduce the "
    "URL exactly, write no link at all.\n\n{faq}",
)
COMPANY_NAME = os.getenv("COMPANY_NAME", "our service")
MAX_HISTORY = _env_int("MAX_HISTORY", 10)       # messages sent to the LLM

# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
app = FastAPI()


def _load_faq() -> str:
    """Local markdown fallback, used only when PORTAL_SLUG is not set."""
    try:
        with open(FAQ_FILE, "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


# --- Help Center (portal) knowledge --------------------------------------
# The portal API only documents GET for portals (list) and PUBLISHED articles
# are served by the public help-center endpoints:
#   GET {base}/hc/{slug}/{locale}/articles?per_page=100[&page=N]
#   -> {"payload": [{title, description, content, slug, ...}], "meta": {...}}
# Drafts are never returned there, which is what we want: only what an editor
# publishes reaches the bot.
_portal_cache: dict[str, tuple[float, str]] = {}
# Title -> URL map kept across cache expiries, so link recovery still works
# after the TTL runs out or a refresh fails.
_link_index: dict[str, list[tuple[str, str]]] = {}


def _portal_base() -> str:
    return PORTAL_BASE_URL or CHATWOOT_URL


_URL_RE = re.compile(r"https?://[^\s)\]]+", re.I)
# Placeholder tokens the model must never emit (it sometimes invents
# "CHATWOOT_URL/hc/..." instead of the literal URL).
_PLACEHOLDER_RE = re.compile(
    r"\b(CHATWOOT_URL|HELP_CENTER_URL|PORTAL_SLUG|HELPCENTER_URL|FRONTEND_URL|"
    r"LLM_BASE_URL|API_URL)\b", re.I)


def _ensure_link(answer: str) -> str:
    """The model is told to cite the matching article URL. If it drops it, put
    the link on its own last line rather than letting the customer lose it.
    Single article only: if the answer already carries exactly one link from
    the help center, leave it alone."""
    if not INCLUDE_LINKS or not FORCE_LINK_ON_ANSWER or not PORTAL_SLUG:
        return answer
    # Keep only lines that are a URL - if the model echoed a comment or a
    # "# ..." line instead of the link, drop it before appending the real one.
    lines = [ln for ln in answer.splitlines()
             if not ln.lstrip().startswith("#")]
    # Drop any line that uses an env-variable name instead of the URL: the
    # customer must never see "CHATWOOT_URL/hc/...". That line is replaced by
    # the real URL appended below.
    lines = [ln for ln in lines if not _PLACEHOLDER_RE.search(ln)]
    answer = "\n".join(lines).strip()
    links = _URL_RE.findall(answer)
    hc = [u for u in links if f"/hc/{PORTAL_SLUG}/articles/" in u]
    if len(hc) == 1:
        return answer
    url = _link_for_answer(answer)
    if not url:
        return answer
    if url in answer:
        return answer
    return f"{answer}\n{url}".strip()


def _link_for_answer(answer: str) -> str:
    """Best-effort match of the answer against the cached article titles/slugs.

    If only one article exists in the knowledge, that one is the answer's
    source; with several, require a title match. Never guesses across
    articles.
    """
    hit = _portal_cache.get(PORTAL_SLUG)
    if not hit:
        hit = None
    if hit is None and not _link_index.get(PORTAL_SLUG):
        return ""
    low = answer.lower()
    urls: list[str] = []
    chunks = hit[1].split("\n## ") if hit else []
    for chunk in chunks:
        m = re.search(r"^URL:\s*(\S+)", chunk, re.M)
        if not m:
            continue
        urls.append(m.group(1))
        title = chunk.split("\n", 1)[0].lstrip("# ").strip()
        if title and _title_match(title, low):
            return m.group(1)
    if len(urls) == 1:
        return urls[0]
    # stale-index fallback: title match survives a cache expiry or a failed
    # refresh, when _portal_cache is empty.
    for title, url in _link_index.get(PORTAL_SLUG, []):
        if _title_match(title, low):
            return url
    return ""


def _title_match(title: str, low_answer: str) -> bool:
    """Article title vs the answer text, tolerant of the trailing suffix the
    dashboard adds ("How to register and why (customers)")."""
    t = title.lower().strip()
    if not t:
        return False
    if t in low_answer:
        return True
    base = re.sub(r"\s*\([^)]*\)\s*$", "", t).strip()
    return bool(base and len(base) > 8 and base in low_answer)


def _help_center_origin() -> str:
    """Public origin the customer can open: HELP_CENTER_URL, else the
    Chatwoot host. Chatwoot's own HELPCENTER_URL/FRONTEND_URL is the same thing."""
    return (HELP_CENTER_URL or CHATWOOT_URL).rstrip("/")


def _article_url(origin: str, slug: str | None) -> str:
    """Public help-center article URL. Chatwoot route:
    GET /hc/:slug/articles/:article_slug (no locale in the path).
    The .md twin exists too: /hc/:slug/articles/:article_slug.md"""
    if not slug:
        return ""
    return f"{origin}/hc/{PORTAL_SLUG}/articles/{slug}"


_TAG_RE = re.compile(r"<[^>]+>")
_IMG_RE = re.compile(r"<img[^>]*alt=[\"']([^\"']*)[\"'][^>]*>", re.I)
_WS_RE = re.compile(r"[ \t]+\n?")


def _strip_html(html: str) -> str:
    """Help Center article bodies are HTML (markdown rendered by the portal).
    Keep the words, keep img alt text as a hint, drop the markup."""
    if not html:
        return ""
    s = html
    s = _IMG_RE.sub(lambda m: f"[image: {m.group(1).strip()}]" if m.group(1).strip() else "", s)
    s = re.sub(r"</(p|div|li|h[1-6]|tr|br)>?", "\n", s, flags=re.I)
    s = _TAG_RE.sub(" ", s)
    s = s.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
    s = _WS_RE.sub(" ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


async def _fetch_portal_text(client: httpx.AsyncClient) -> str:
    """All published articles of the portal, flattened to markdown-ish text."""
    url = f"{_portal_base()}/hc/{PORTAL_SLUG}/{PORTAL_LOCALE}/articles"
    out: list[str] = []
    seen: set[str] = set()
    page = 1
    origin = _help_center_origin()
    while page <= 50:  # hard stop; 50*100 = 5000 articles is not a realistic help center
        # Accept: application/json matters - without it Rails renders the HTML
        # portal page (text/html) instead of the JSON payload.
        r = await client.get(url, params={"per_page": PORTAL_PER_PAGE, "page": page},
                             headers={"Accept": "application/json"})
        r.raise_for_status()
        try:
            data = r.json()
        except ValueError:
            log.error("portal returned non-JSON (%s) for %s",
                      r.headers.get("content-type"), r.url)
            break
        items = data.get("payload") or []
        if not items:
            break
        new = 0
        for a in items:
            key = f"{a.get('slug')}|{a.get('id')}"
            if key in seen:
                continue
            seen.add(key)
            new += 1
            title = (a.get("title") or "").strip()
            body = _strip_html(a.get("content") or "")
            if not body:
                continue
            link = _article_url(origin, a.get("slug"))
            head = f"## {title}"
            if link:
                head += f"\nURL: {link}"
            out.append(f"{head}\n{body}")
        total = (data.get("meta") or {}).get("articles_count")
        if new == 0:
            break  # server ignored `page` and re-sent the same page
        if total is not None and len(seen) >= int(total):
            break
        if len(items) < PORTAL_PER_PAGE:
            break
        page += 1
    return "\n\n".join(out)


async def _knowledge(client: httpx.AsyncClient) -> str:
    """Portal articles if configured (cached), else the local FAQ file."""
    if not PORTAL_SLUG:
        return _load_faq()
    now = time.time()
    hit = _portal_cache.get(PORTAL_SLUG)
    if hit and now - hit[0] < PORTAL_CACHE_TTL and PORTAL_CACHE_TTL > 0:
        return hit[1]
    try:
        text = await _fetch_portal_text(client)
    except Exception as exc:  # noqa: BLE001
        log.error("portal fetch failed (%s); using stale cache", exc)
        return hit[1] if hit else _load_faq()
    _portal_cache[PORTAL_SLUG] = (now, text)
    _remember_links(PORTAL_SLUG, text)
    log.info("portal knowledge refreshed: %d chars", len(text))
    return text


def _remember_links(portal: str, knowledge: str) -> None:
    pairs: list[tuple[str, str]] = []
    for chunk in knowledge.split("\n## "):
        m = re.search(r"^URL:\s*(\S+)", chunk, re.M)
        if not m:
            continue
        title = chunk.split("\n", 1)[0].lstrip("# ").strip()
        if title:
            pairs.append((title.lower(), m.group(1)))
    if pairs:
        _link_index[portal] = pairs


def _cw_headers() -> dict[str, str]:
    # v4.19+ prefers Bearer; api_access_token header still works but is deprecated.
    return {"Authorization": f"Bearer {AGENT_BOT_TOKEN}",
            "Content-Type": "application/json"}


def _verify(raw: bytes, headers: dict[str, str]) -> bool:
    """Chatwoot signs with sha256=HMAC-SHA256(secret, '{timestamp}.{raw_body}').

    With WEBHOOK_SECRET set, a request MUST carry a valid signature. A
    missing signature is a rejection, not a pass - otherwise anyone could
    bypass verification by simply not sending the header.
    """
    if not WEBHOOK_SECRET:
        return True  # signing not configured
    sig = headers.get("x-chatwoot-signature")
    ts = headers.get("x-chatwoot-timestamp")
    if not sig or not ts:
        return False
    msg = f"{ts}.".encode() + raw
    expected = "sha256=" + hmac.new(WEBHOOK_SECRET.encode(), msg,
                                    hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return False
    # reject stale deliveries (replay protection)
    try:
        if abs(time.time() - int(ts)) > 300:
            log.warning("webhook timestamp too old: %s", ts)
            return False
    except ValueError:
        return False
    return True


async def _get_messages(client: httpx.AsyncClient, conversation_id: int,
                        account_id: int | None = None) -> list[dict]:
    acct = account_id or ACCOUNT_ID
    r = await client.get(
        f"{CHATWOOT_URL}/api/v1/accounts/{acct}/conversations/{conversation_id}/messages",
        headers=_cw_headers())
    r.raise_for_status()
    data = r.json()
    return data.get("payload", data if isinstance(data, list) else [])


def _history(messages: list[dict]) -> list[dict[str, str]]:
    """Turn Chatwoot messages into OpenAI chat turns, oldest last-N."""
    out: list[dict[str, str]] = []
    for m in messages:
        if m.get("private"):
            continue
        if m.get("message_type") == 2:   # activity
            continue
        content = (m.get("content") or "").strip()
        if not content:
            continue
        sender = m.get("sender") or {}
        sender_type = (m.get("sender_type") or sender.get("type") or "").lower()
        if sender_type in ("contact", "") and not sender.get("type"):
            # Contact senders have no "type" key in Chatwoot payloads
            sender_type = "contact"
        if sender_type == "contact":
            out.append({"role": "user", "content": content})
        elif sender_type in ("user", "agentbot", "agent_bot", "captain::assistant"):
            out.append({"role": "assistant", "content": content})
    return out[-MAX_HISTORY:]


async def _llm(client: httpx.AsyncClient, history: list[dict[str, str]]) -> str:
    knowledge = await _knowledge(client)
    if not knowledge.strip():
        knowledge = "(knowledge base is empty - answer greetings and small talk, " \
                    "but reply HANDOFF for every factual support question)"
    sysmsg = SYSTEM_PROMPT.format(company=COMPANY_NAME, faq=knowledge)
    payload = {"model": LLM_MODEL,
               "messages": [{"role": "system", "content": sysmsg}, *history],
               "temperature": 0.2}
    r = await client.post(f"{LLM_BASE_URL}/chat/completions", json=payload,
                          headers={"Authorization": f"Bearer {LLM_API_KEY}"},
                          timeout=60)
    r.raise_for_status()
    data = r.json()
    u = data.get("usage") or {}
    # prompt cache accounting (DeepSeek returns these two extra fields)
    hit = u.get("prompt_cache_hit_tokens")
    miss = u.get("prompt_cache_miss_tokens")
    if hit is not None or miss is not None:
        log.info("llm usage: prompt=%s completion=%s cache_hit=%s cache_miss=%s",
                 u.get("prompt_tokens"), u.get("completion_tokens"), hit, miss)
    else:
        log.info("llm usage: prompt=%s completion=%s",
                 u.get("prompt_tokens"), u.get("completion_tokens"))
    return (data["choices"][0]["message"]["content"] or "").strip()


async def _post_reply(client: httpx.AsyncClient, conversation_id: int, text: str,
                      account_id: int | None = None):
    acct = account_id or ACCOUNT_ID
    r = await client.post(
        f"{CHATWOOT_URL}/api/v1/accounts/{acct}/conversations/{conversation_id}/messages",
        headers=_cw_headers(),
        json={"content": text, "message_type": "outgoing", "private": False,
              "content_type": "text", "sender_type": "AgentBot",
              "sender_id": AGENT_BOT_ID})
    r.raise_for_status()


async def _handoff(client: httpx.AsyncClient, conversation_id: int,
                   account_id: int | None = None, say: str | None = None):
    """Hand the conversation to a human.

    Without a message the customer sees nothing at all - the bot just goes
    quiet. HANDOFF_TEXT is what they get told before the conversation is
    opened, so use it when the bot gives up (not when a human already took
    over, where the customer is talking to a person).
    """
    acct = account_id or ACCOUNT_ID
    if say:
        await _post_reply(client, conversation_id, say, acct)
    await client.post(
        f"{CHATWOOT_URL}/api/v1/accounts/{acct}/conversations/{conversation_id}/toggle_status",
        headers=_cw_headers(), json={"status": "open"})
    if HANDOFF_LABEL:
        await client.post(
            f"{CHATWOOT_URL}/api/v1/accounts/{acct}/conversations/{conversation_id}/labels",
            headers=_cw_headers(), json={"labels": [HANDOFF_LABEL]})


# --------------------------------------------------------------------------
# Webhook
# --------------------------------------------------------------------------
@app.post("/webhook")
async def webhook(request: Request):
    raw = await request.body()
    if not _verify(raw, {k.lower(): v for k, v in request.headers.items()}):
        log.warning("signature verification failed")
        return JSONResponse({"error": "bad signature"}, status_code=401)

    event = json.loads(raw or b"{}")
    log.info("event=%s", event.get("event"))

    # account id: the payload always carries the real one. Prefer it over the
    # env value, so a wrong CHATWOOT_ACCOUNT_ID can no longer break the reply.
    account_id = (event.get("account") or {}).get("id") or ACCOUNT_ID

    # 1. Only react to a new message...
    if event.get("event") != "message_created":
        return {"ok": True, "ignored": "event"}

    # 2. ...that came FROM the customer (Contact), never our own / agent messages
    # 2. ...that came FROM the customer (Contact), never our own / agent messages.
    #
    # Chatwoot's payload shape (Message#webhook_data -> sender.webhook_data):
    #   Contact sender -> NO "type" key; has contact_type / identifier
    #   User sender    -> {"type": "user"}
    #   AgentBot       -> push_event_data with type "agent_bot"
    # So "sender.type == 'contact'" never happens; detect by absence of a
    # known non-contact type plus message_type incoming.
    sender = event.get("sender") or {}
    sender_type = (event.get("sender_type") or sender.get("type")
                   or ("contact" if ("contact_type" in sender or "identifier" in sender) else None))
    is_customer = (
        sender_type in ("Contact", "contact", None)
        and sender.get("type") not in ("user", "agent_bot", "captain_assistant")
        and event.get("message_type") == "incoming"
        and not event.get("private")
    )
    if not is_customer:
        log.info("IGNORED sender=%r message_type=%r private=%r",
                 sender_type, event.get("message_type"), event.get("private"))
        return {"ok": True, "ignored": "not incoming customer message"}

    conversation = event.get("conversation") or {}
    conversation_id = conversation.get("id") or event.get("conversation_id")
    status = conversation.get("status")
    if not conversation_id:
        return {"ok": True, "ignored": "no conversation"}

    # 3. A human agent has taken over -> stay out of the way
    if status == "open":
        log.info("IGNORED status=%r conversation=%s", status, conversation_id)
        return {"ok": True, "ignored": "assigned to human"}

    text = (event.get("content") or "").strip()
    if not text:
        log.info("IGNORED empty content")
        return {"ok": True, "ignored": "empty content"}

    try:
        async with httpx.AsyncClient(timeout=60) as client:
            # 4. Build context from the conversation history. The webhook payload
            #    already carries the conversation's messages; the GET endpoint is
            #    user-scoped, so an agent-bot token gets 401 there. Prefer the
            #    payload and only fall back to the API if it has no messages.
            payload_msgs = (event.get("messages")
                            or (event.get("conversation") or {}).get("messages")
                            or [])
            if payload_msgs:
                messages = payload_msgs
            else:
                messages = await _get_messages(client, conversation_id, account_id)
            history = _history(messages)
            if not history or history[-1]["content"] != text:
                history.append({"role": "user", "content": text})

            if LLM_API_KEY:
                try:
                    answer = await _llm(client, history)
                except Exception as exc:  # noqa: BLE001
                    log.exception("llm failed: %s", exc)
                    answer = "HANDOFF"
            else:
                # FAQ-only mode: no model, no cost. Answer only if FAQ has a matching entry.
                answer = "HANDOFF"

            if not answer or "HANDOFF" in answer.upper():
                await _handoff(client, conversation_id, account_id, say=HANDOFF_TEXT)
                log.info("handoff conversation=%s", conversation_id)
                return {"ok": True, "handoff": True}

            answer = _ensure_link(answer)

            await _post_reply(client, conversation_id, answer, account_id)
            log.info("replied conversation=%s chars=%d", conversation_id, len(answer))
    except Exception as exc:  # noqa: BLE001
        # Never leave Chatwoot with a 500: it would mark the conversation open
        # with "error with the agent bot". Log it and hand off instead.
        log.exception("conversation=%s failed: %s", conversation_id, exc)
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                await _handoff(client, conversation_id, account_id)
        except Exception:  # noqa: BLE001
            log.exception("handoff after failure also failed")
        return {"ok": False, "error": str(exc)}

    return {"ok": True}


@app.get("/healthz")
async def healthz():
    return {"ok": True, "time": int(time.time())}


@app.on_event("startup")
async def _startup_check():
    """Fail loudly on the mistakes that otherwise show up as a traceback per message."""
    if not AGENT_BOT_TOKEN.strip():
        log.error("AGENT_BOT_TOKEN is EMPTY - every Chatwoot API call will fail. "
                  "Copy the bot's access token from Settings -> Bots into .env")
    elif AGENT_BOT_TOKEN != AGENT_BOT_TOKEN.strip():
        log.error("AGENT_BOT_TOKEN has leading/trailing whitespace - strip it in .env")
    if not PORTAL_SLUG:
        log.warning("PORTAL_SLUG is empty - knowledge comes from the local FAQ file, "
                    "not from the Help Center portal")
    if not LLM_API_KEY:
        log.warning("LLM_API_KEY is empty - every conversation will be handed off "
                    "(FAQ-only mode)")
    log.info("config: chatwoot=%s account=%s bot_id=%s portal=%s llm=%s",
             CHATWOOT_URL, ACCOUNT_ID, AGENT_BOT_ID, PORTAL_SLUG or "(faq file)",
             LLM_BASE_URL)
