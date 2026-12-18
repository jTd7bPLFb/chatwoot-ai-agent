# chatwoot-ai-agent

A small customer-facing AI agent for **Chatwoot Community Edition**. It attaches
to Chatwoot as an *Agent Bot*, answers incoming customer messages using your
**Help Center articles** as the only knowledge source, and hands the conversation
over to a human when it cannot answer.

- ~600 lines of Python (FastAPI + httpx), no framework beyond that
- Works with any OpenAI-compatible LLM (DeepSeek, OpenAI, …)
- Knowledge lives in Chatwoot's own Help Center portal — editors never touch code
- Everything else (no Docker required)

```
customer message → Chatwoot inbox → Agent Bot webhook → this service → LLM
                                                        → POST reply as AgentBot
                                                        → or toggle_status open (handoff)
```

---

## 1. What it does, exactly

For each incoming webhook the bot checks, in order:

| Gate | Rule | Result if it fails |
|---|---|---|
| 1 | `event == "message_created"` | ignored |
| 2 | sender is a **Contact** (not an agent / bot), `message_type == "incoming"`, not `private` | ignored |
| 3 | conversation has an id | ignored |
| 4 | conversation `status != "open"` (a human has not taken over) | ignored |
| 5 | message has text | ignored |

Then it takes the conversation history from the webhook payload, loads the
knowledge (portal articles), calls the LLM, and posts the answer back with
`sender_type: AgentBot`. If the model answers `HANDOFF`, the bot tells the
customer (`HANDOFF_TEXT`) and sets the conversation to `open`.

**After a handoff** the bot stays silent until someone sets the conversation back
to `pending` — then it resumes. Setting it to `open` again silences it.

---

## 2. Install

Target: a Debian 13 (Trixie) LXC or VM, Python 3.10+, systemd.

### 2.1 Files

Copy the repository to `/opt/chatwoot-bot` on the machine that will run the bot
(can be the Chatwoot host or a separate one):

```bash
sudo mkdir -p /opt/chatwoot-bot
sudo cp bot.py start.py requirements.txt env.example chatwoot-bot.service /opt/chatwoot-bot/
cd /opt/chatwoot-bot
```

### 2.2 Virtualenv

```bash
apt-get install -y python3-venv
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Do not `pip install` into the system Python — Debian blocks it (PEP 668).

### 2.3 `.env`

```bash
cp env.example .env
nano .env
```

Minimum:

```
CHATWOOT_URL=https://chatwoot.example.com
AGENT_BOT_TOKEN=<bot access token>
AGENT_BOT_ID=<bot id>
PORTAL_SLUG=<your help-center portal slug>
LLM_API_KEY=sk-...
LLM_BASE_URL=https://api.deepseek.com
LLM_MODEL=deepseek-flash
```

Leave `HOST=127.0.0.1`, `PORT=8099`.

> **Tip about `.env`:** never write `KEY= ` (value with a trailing space) — it is
> truthy in Python and breaks `…_URL` fallbacks. Use `KEY=` or `#KEY=`.

### 2.4 Test in the foreground

`start.py` reads `.env` itself, so nothing has to be sourced:

```bash
cd /opt/chatwoot-bot
.venv/bin/python start.py
```

You should see:

```
chatwoot-bot: loaded N vars from /opt/chatwoot-bot/.env
INFO cwbot config: chatwoot=https://chatwoot.example.com account=2 bot_id=1 portal=my-portal llm=https://api.deepseek.com
INFO:     Uvicorn running on http://127.0.0.1:8099
```

If `AGENT_BOT_TOKEN is EMPTY` appears — .env is not being read or is incomplete.

Health check: `curl -s http://127.0.0.1:8099/healthz` → `{"ok":true,...}`

### 2.5 systemd

```bash
sudo cp chatwoot-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now chatwoot-bot
journalctl -u chatwoot-bot -f
```

`start.py` loads `/opt/chatwoot-bot/.env` itself — the unit deliberately has **no
`EnvironmentFile=`**. Do not add one: systemd's `EnvironmentFile` parser keeps
inline comments and trailing whitespace verbatim, while `start.py`'s loader
strips them. A line such as

```
WEBHOOK_SECRET=abc123      # from the bot page
```

gives the service the secret `abc123      # from the bot page` — every webhook
would then fail with `signature verification failed` while the same file works
when you run the bot from a terminal. One loader, one meaning.

If you do keep `EnvironmentFile=` for some reason: never put a comment or
trailing space on a `KEY=value` line.

### 2.6 Expose `/webhook`

**If the bot and Chatwoot are on the same host** — no proxy needed.

Put the bot on a resolvable path and expose it via the reverse proxy already
serving Chatwoot (Caddy, nginx), e.g.:

- Caddy:
  ```
  bot.example.com {
      reverse_proxy 127.0.0.1:8099
  }
  ```
  (there is a `Caddyfile.snippet` in the repo)
- nginx:
  ```
  location /webhook {
      proxy_pass http://127.0.0.1:8099;
      proxy_set_header Host $host;
  }
  ```

The webhook URL must be reachable from the **Chatwoot container/host**.

> **Chatwoot side note:** Chatwoot's webhook delivery goes through `SsrfFilter`
> and **blocks private-network targets** (127.x, 10.x, 192.168.x) unless the env
> `SAFE_FETCH_ALLOW_PRIVATE_NETWORK=true` is set in Chatwoot. Use a public name
> (e.g. a subdomain behind Cloudflare or Caddy) or set that flag.

#### Addresses when Chatwoot runs in Docker and the bot does not

This is the single most confusing part of the setup. There are two directions and
`127.0.0.1` means a different machine in each:

| Direction | Who calls whom | What `127.0.0.1` means |
|---|---|---|
| **bot → Chatwoot** (`CHATWOOT_URL`, portal fetch, posting replies) | bot process (host) → Chatwoot | the **host** |
| **Chatwoot → bot** (webhook, `outgoing_url`) | Chatwoot (inside container) → bot | **the container itself** — never the bot |

So:

- `CHATWOOT_URL` / `PORTAL_BASE_URL` must be an address the host can open: the
  published port (`http://<host>:3000`), or the public URL
  (`https://chatwoot.example.com`). If `docker compose ps` shows no `3000->3000`
  mapping, the port is not published and only the public/reverse-proxied URL works.
- The **bot's** webhook URL must be something a container can resolve. Three ways,
  in order of preference:
  1. a public hostname (`https://bot.example.com/webhook`) — works everywhere;
  2. `extra_hosts` on the `rails` and `sidekiq` services in `docker-compose.yaml`:
     ```yaml
     extra_hosts:
       - "bot.internal:host-gateway"
     ```
     then `http://bot.internal:8099/webhook` (plus
     `SAFE_FETCH_ALLOW_PRIVATE_NETWORK=true` in Chatwoot, see above);
  3. `host.docker.internal` — only exists where Docker provides it (Docker
     Desktop); on Docker Engine for Linux add the `extra_hosts` line anyway.

An `/etc/hosts` entry on the host does **not** help direction 2: containers have
their own `/etc/hosts`. The symptom is `getaddrinfo(3): Name does not resolve` in
`docker compose logs sidekiq`, and Chatwoot marks the conversation open with
"error with the agent bot".

#### `3000/tcp` is not a published port

`docker compose ps` prints two different things:

```
ports
3000/tcp                   <- EXPOSED only: reachable inside the docker network, NOT from the host
0.0.0.0:3000->3000/tcp     <- PUBLISHED: reachable from the host on 127.0.0.1:3000
```

The Chatwoot compose file typically publishes 80/443 (Caddy) and leaves 3000
unpublished. In that case `http://127.0.0.1:3000` can only fail — from the host
AND from the container — and the only correct value is the public URL of the
Chatwoot instance.

#### Chatwoot rejects local addresses either way (SSRF guard)

Even with the port published, a host/loopback URL may be refused: Chatwoot's
outgoing webhook fetches go through `SsrfFilter`, which blocks private targets
(127.x, 10.x, 192.168.x, hostnames resolving to them) unless the Chatwoot env
has `SAFE_FETCH_ALLOW_PRIVATE_NETWORK=true`. The failure appears in
`docker compose logs sidekiq` as `Invalid webhook URL … : UnsafeUrlError` (or as
`Net::OpenTimeout` when the address simply does not resolve/connect).

The reliable setup is therefore: give both sides **public hostnames**.

- Chatwoot's public URL for the bot: `CHATWOOT_URL=https://chatwoot.example.com`
- the bot's public URL for Chatwoot: webhook `https://bot.example.com/webhook`

### 2.7 Register the bot in Chatwoot

Dashboard → **Settings → Bots → Add Bot**:

- Name: `Support AI`
- **Webhook URL**: `https://bot.example.com/webhook`

Save, then copy the bot's **access token** and **id** from the bot page into
`.env` (`AGENT_BOT_TOKEN`, `AGENT_BOT_ID`) and `systemctl restart chatwoot-bot`.

Then attach the bot to the inbox: **Settings → Inboxes → your inbox → Bot
configuration → select the bot → Save**.

New conversations in that inbox now start as `pending` and the bot answers.

### 2.8 Verify

Send a message in the widget / WhatsApp / etc. and watch the log:

```
INFO cwbot event=message_created
INFO cwbot replied conversation=17 chars=84
```

If it prints `IGNORED status='open'` — a human owns that conversation; start a
new one.

---

## 3. Knowledge: Chatwoot Help Center

The bot reads the **published** articles of one portal:

```
GET {CHATWOOT_URL}/hc/{PORTAL_SLUG}/{PORTAL_LOCALE}/articles?per_page=100&page=N
   -> {"payload":[{id, slug, title, content, …}], "meta": {"articles_count": N}}
```

- only *published* articles are returned — a draft never reaches the bot
- content is HTML; tags are stripped, `<img alt="…">` becomes `[image: alt text]`
- every article gets a `## Title` heading and a `URL:` line, which the model is
  told to cite at the end of its reply
- the result is cached in-process for `PORTAL_CACHE_TTL` seconds (default 300)
  — an edit is visible after the TTL, or immediately with `0`, or on restart
- if the fetch fails the last good knowledge is reused (or `faq.md`)

**Who can edit:** Chatwoot's `ArticlePolicy` requires an *administrator* account
user for creating/updating articles; agents can read only.

**Faster updates:** set `PORTAL_CACHE_TTL=0` in `.env` (one extra HTTP call per
message) or restart the bot after editing.

---

## 4. Running two bots (one per company)

If you serve several companies from one Chatwoot account (one Help Center portal
per company), the clean way is **one bot process per company** — not a mapping.
Each process has its own `.env` with its own portal, its own Chatwoot bot token,
possibly its own LLM key, and is attached only to that company's inboxes.
Isolation is structural: company A's bot cannot read company B's portal, because
they are different processes with different `PORTAL_SLUG`.

### Layout

```
/opt/chatwoot-bot-tours/
    bot.py  start.py  requirements.txt  .venv/
    .env    ->  CHATWOOT_URL=...      PORTAL_SLUG=tours      PORT=8101
                AGENT_BOT_TOKEN=<token A>  AGENT_BOT_ID=<bot A>
                LLM_API_KEY=<key A>        COMPANY_NAME="Tours"

/opt/chatwoot-bot-rental/
    bot.py  start.py  requirements.txt  .venv/
    .env    ->  CHATWOOT_URL=...      PORTAL_SLUG=car-rental PORT=8102
                AGENT_BOT_TOKEN=<token B>  AGENT_BOT_ID=<bot B>
                LLM_API_KEY=<key B>        COMPANY_NAME="Rent a Car"
```

The code is the same in both — only `.env` differs. A second `.venv` can be
the same directory symlinked, or a fresh `python3 -m venv .venv`.

### Steps

1. Copy the tree to the second directory, create its `.env`:
   **different `PORT`** if both run on the same host (8101 / 8102), the other
   company's `PORTAL_SLUG`, `COMPANY_NAME`, LLM key.
2. In Chatwoot **Settings → Bots → Add Bot** a *second* bot with its own
   webhook URL, e.g. `https://bot-rental.example.com/webhook` (or another path
   on the same hostname). Copy **its** access token and id into the second
   `.env` — never reuse the first bot's token.
3. Attach bot A to the tours inboxes, bot B to the rental inboxes:
   **Inbox → Bot configuration → select the bot**.
4. Second systemd unit:

   ```ini
   [Unit]
   Description=Chatwoot AgentBot (Rent a Car)
   After=network-online.target
   Wants=network-online.target

   [Service]
   Type=simple
   WorkingDirectory=/opt/chatwoot-bot-rental
   ExecStart=/opt/chatwoot-bot-rental/.venv/bin/python /opt/chatwoot-bot-rental/start.py
   Restart=always
   RestartSec=5
   NoNewPrivileges=true
   ProtectSystem=full
   ProtectHome=read-only
   PrivateTmp=true

   [Install]
   WantedBy=multi-user.target
   ```

   (same as `chatwoot-bot.service`, only `WorkingDirectory` and `ExecStart`
   change — and again, no `EnvironmentFile=`; `start.py` loads its own `.env`.)

5. Each instance needs its own public reach. On one host with one reverse proxy,
   either a second hostname or a path:

   ```
   bot-rental.example.com { reverse_proxy 127.0.0.1:8102 }
   ```

### Why this rather than a per-inbox map

A map inside one process (`INBOX_CONFIG`, keyed on `event["inbox"]["id"]`) was
considered and **not implemented**. The two-process setup above is preferred:

- separate Chatwoot bot tokens — each bot can only post as itself;
- a wrong-portal answer is impossible by construction (no shared prompt);
- the two companies can be deployed, restarted, upgraded or disabled
  independently, and one crashing does not take the other's bot down;
- no code change: same `bot.py`, only `.env` differs.

The cost is two processes to keep alive and two places to edit `.env`.

---

## 5. Configuration reference

| Variable | Default | Meaning |
|---|---|---|
| `CHATWOOT_URL` | `http://127.0.0.1:3000` | Chatwoot base URL **as seen by the bot** — published port or public URL, not container-local |
| `CHATWOOT_ACCOUNT_ID` | `1` | fallback only — the real id comes from the payload |
| `AGENT_BOT_TOKEN` | — | the bot's access token (Bearer) |
| `AGENT_BOT_ID` | `1` | bot id used as `sender_id` when posting |
| `WEBHOOK_SECRET` | empty | HMAC secret for verifying webhook signatures; empty = accept anything |
| `HANDOFF_LABEL` | empty | optional label added on handoff |
| `HANDOFF_TEXT` | "I don't have an answer for that. Let me connect you…" | message sent before handoff |
| `PORTAL_SLUG` | empty | portal slug; empty = use `FAQ_FILE` |
| `PORTAL_LOCALE` | `en` | article locale |
| `PORTAL_CACHE_TTL` | `300` | seconds; `0` = fetch per message |
| `PORTAL_PER_PAGE` | `100` | max 100 (Chatwoot caps it) |
| `PORTAL_BASE_URL` | `CHATWOOT_URL` | optional: where to fetch the portal from (must be reachable by the bot) |
| `HELP_CENTER_URL` | `CHATWOOT_URL` | optional: public origin of the help-center link |
| `INCLUDE_LINKS` | `true` | tell the model to cite the article URL |
| `FORCE_LINK_ON_ANSWER` | `true` | append the URL if the model forgot |
| `LLM_BASE_URL` | `https://api.deepseek.com` | OpenAI-compatible endpoint |
| `LLM_MODEL` | `deepseek-flash` | model name |
| `LLM_API_KEY` | — | empty = no model, everything hands off |
| `COMPANY_NAME` | `our service` | name used in the system prompt |
| `MAX_HISTORY` | `10` | messages of history sent to the model |
| `FAQ_FILE` | `./faq.md` | local markdown fallback |
| `HOST` / `PORT` | `127.0.0.1` / `8099` | listen address |

---

## 6. Tests (offline)

```bash
.venv/bin/python selftest.py      # webhook filter, handoff, LLM failure
.venv/bin/python test_portal.py   # portal fetch: pagination, HTML strip, cache
.venv/bin/python test_links.py    # article URL injection and matching
```

No network: Chatwoot and the LLM are stubbed with `httpx.MockTransport`.

---

## 7. Lessons from the field (things that actually broke)

These are the pitfalls that cost real time while building this — worth knowing
before you debug:

1. **Agent-bot payloads have no `sender.type` for contacts.** `Contact#webhook_data`
   has no `type` key at all (only `User` has `type: 'user'`). Detect the customer
   by `message_type == "incoming"` and absence of a non-contact type.
2. **`GET …/conversations/{id}/messages` is user-scoped** — an agent-bot token
   gets **401** there. Use the `messages[]` array inside the webhook payload
   instead.
3. **The account id comes from the payload** (`event["account"]["id"]`), not from
   the env — a stale `CHATWOOT_ACCOUNT_ID` silently 404s.
4. **Chatwoot's SSRF guard blocks private-network webhooks** (`SsrfFilter`
   → `Net::OpenTimeout` or "Invalid webhook URL … `UnsafeUrlError`"). Either set
   `SAFE_FETCH_ALLOW_PRIVATE_NETWORK=true` in Chatwoot or use a public hostname.
5. **Chatwoot gives the webhook 5 seconds** (`WEBHOOK_TIMEOUT`). The handler runs
   the LLM call inline today → a slow model can cause a timeout and the
   conversation gets marked open. (Fix: return 200 first, do the work in a
   background task — not implemented yet.)
6. **`Accept: application/json`** is required on the portal endpoint — without it
   Rails renders the HTML portal page.
7. **Webhook signing:** Chatwoot signs `sha256=HMAC(secret, "{ts}.{body}")` with
   the bot's `secret`. A missing signature must be **rejected** when a secret is
   configured; an "accept if no header" fallback is a bypass.
8. **`.env` whitespace:** `KEY= ` (space) is a non-empty string. It silently
   breaks `A or B` fallbacks — `.strip()` all values.
9. **`start.py` is what loads `.env`.** Running `bot.py` directly without it
   leaves every variable empty. Do **not** also use systemd's `EnvironmentFile=`:
   it parses differently (keeps inline comments) and a `WEBHOOK_SECRET` line with
   a trailing `# comment` makes the service fail every signature check while the
   terminal run works.
10. **Cache:** article edits are visible after `PORTAL_CACHE_TTL` (default 5 min)
    or immediately with `0` / restart.
11. **`3000/tcp` in `docker compose ps` is not a published port.** It means
    *exposed* (docker network only). A published one reads `0.0.0.0:3000->3000/tcp`.
    With only 80/443 published, `http://127.0.0.1:3000` cannot work from any side —
    use the public Chatwoot URL for `CHATWOOT_URL`.
12. **Chatwoot refuses local/private targets for outgoing webhooks** even when
    reachable: `SsrfFilter` blocks 127.x / 10.x / 192.168.x unless
    `SAFE_FETCH_ALLOW_PRIVATE_NETWORK=true`. Public hostnames for both sides is the
    reliable setup.
13. **Token usage is logged per reply.** `_llm` reads the `usage` block of the
    response and logs `llm usage: prompt=… completion=… cache_hit=… cache_miss=…`
    (DeepSeek also returns the two cache counters). Grep the journal to total
    what the bot spent:
    `journalctl -u chatwoot-bot | grep 'llm usage'`.

---

## 8. Files

| File | Purpose |
|---|---|
| `bot.py` | the whole bot |
| `start.py` | launcher; loads `.env`, runs uvicorn |
| `requirements.txt` | fastapi, uvicorn, httpx |
| `env.example` | configuration template |
| `chatwoot-bot.service` | systemd unit |
| `Caddyfile.snippet` | reverse-proxy example |
| `faq.md` | local-knowledge fallback |
| `selftest.py`, `test_portal.py`, `test_links.py` | offline tests |
| `LICENSE` | MIT |

## 9. Not implemented / known limits

- per-inbox → portal mapping inside one process (see §4 — running one bot per company is the supported way)
- background processing of the webhook (5 s Chatwoot timeout, see §7.5)
- sending article images as attachments (only a link is sent)
- email inbox specifics (quoted-reply stripping, debounce)
