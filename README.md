# chatwoot-ai-agent

A small customer-facing AI agent for **[Chatwoot](https://www.chatwoot.com/) Community
Edition**.

It attaches to Chatwoot as an **Agent Bot**, answers incoming customer messages using
your **Help Center articles** as the only knowledge source, and hands the conversation
over to a human when it cannot answer.

- ~600 lines of Python (FastAPI + httpx). No Docker, no framework, no database.
- Any OpenAI-compatible LLM (DeepSeek, OpenAI, …) — it is just a base URL and a key.
- Knowledge lives in Chatwoot's own Help Center: whoever edits articles never touches
  code, and published changes reach the bot automatically.
- Works with any Chatwoot inbox: website widget, WhatsApp, email, …

```
customer message → Chatwoot inbox
                 → Agent Bot webhook → this service → LLM
                                                    ↘ POST reply as the AgentBot
                                                    ↘ or open the conversation (handoff)
```

## What it does

For each webhook the bot checks, in order:

| Gate | Rule | If it fails |
|---|---|---|
| 1 | `event == "message_created"` | ignored |
| 2 | the sender is the customer (a **Contact**), `message_type == "incoming"`, not a private note | ignored |
| 3 | the conversation has an id | ignored |
| 4 | the conversation is not `open` — no human has taken over | ignored |
| 5 | the message has text | ignored |

It then takes the conversation history from the webhook payload, loads the knowledge,
calls the model, and posts the answer back as the AgentBot. When the model answers
`HANDOFF` the bot sends a short "let me connect you with a human" message and marks the
conversation `open`; an agent can later set it back to `pending` to hand it to the bot
again.

## Knowledge: a Chatwoot Help Center portal

The bot reads the **published** articles of one portal through Chatwoot's public
help-center API:

```
GET {CHATWOOT_URL}/hc/{PORTAL_SLUG}/{PORTAL_LOCALE}/articles?per_page=100&page=N
```

- drafts never reach the bot — publishing in the portal UI is the whole edit workflow
- article HTML is stripped to text; `## Title` and a `URL:` line are added per article
- the model ends its reply with that URL so the customer gets a link to the source
- the result is cached for `PORTAL_CACHE_TTL` seconds (default 300; `0` = every message)
- if the fetch fails, the last good knowledge is reused

No token is needed for this path — the `/hc/...` endpoints are public. Editing articles
requires a Chatwoot **administrator** account (Chatwoot's `ArticlePolicy`).

## Quick start

```bash
sudo mkdir -p /opt/chatwoot-bot && cd /opt/chatwoot-bot
# copy the files here
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp env.example .env && nano .env            # CHATWOOT_URL, AGENT_BOT_TOKEN, AGENT_BOT_ID, PORTAL_SLUG, LLM_API_KEY
.venv/bin/python start.py                   # listens on 127.0.0.1:8099, reads .env itself
```

Then in Chatwoot: **Settings → Bots → Add Bot**, webhook URL
`https://<your-host>/webhook`, copy the bot's access token into `.env`; and
**Inboxes → your inbox → Bot configuration** → select the bot.

Full instructions, a configuration reference and the list of gotchas:
**[INSTALL.md](INSTALL.md)**.

## Tests

Offline, no network — Chatwoot and the LLM are stubbed with `httpx.MockTransport`:

```bash
.venv/bin/python selftest.py       # webhook gates, handoff, LLM failure
.venv/bin/python test_portal.py    # portal fetch: pagination, HTML strip, cache
.venv/bin/python test_links.py     # article URL injection and matching
```

## Things that will bite you (short version)

- Agent-bot payloads carry **no `sender.type`** for contacts — detect the customer by
  `message_type == "incoming"` and absence of a non-contact type.
- `GET …/conversations/{id}/messages` is **user-scoped**: an agent-bot token gets 401.
  Use the `messages[]` array inside the webhook payload.
- The **account id comes from the payload** — a stale `CHATWOOT_ACCOUNT_ID` silently 404s.
- Chatwoot's webhook delivery goes through an **SSRF filter that blocks private-network
  URLs** unless you set `SAFE_FETCH_ALLOW_PRIVATE_NETWORK=true` or use a public hostname.
- Chatwoot waits only **5 seconds** for the webhook (`WEBHOOK_TIMEOUT`); a slow LLM call
  can time out and the conversation gets marked open.
- The article endpoint needs **`Accept: application/json`** — otherwise Rails renders HTML.
- Set `WEBHOOK_SECRET` to the bot's secret; a missing signature must be rejected.

The full list, with symptoms and causes, is in
**[INSTALL.md §7](INSTALL.md#7-lessons-from-the-field-things-that-actually-broke)**.

## Several companies

One bot process per company — same code, different `.env` (`PORTAL_SLUG`,
`AGENT_BOT_TOKEN`, `PORT`, `LLM_API_KEY`), each attached to its own company's
inboxes. Isolation is structural: each bot reads only its own portal.
See [INSTALL.md §4](INSTALL.md#4-running-two-bots-one-per-company).

## Not implemented

- per-inbox → portal mapping inside one process (the one-bot-per-company setup
  above is the supported answer)
- background processing of the webhook (the LLM call runs inline today)
- sending article images as attachments (only a link is sent)
- email-inbox specifics (quoted-reply stripping, debounce)

## License

MIT — see [LICENSE](LICENSE).
