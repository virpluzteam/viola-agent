# Getting started

This guide takes you from an empty server to a WhatsApp number that answers with an AI
agent. One deployment serves one company.

You need:

- A server with Docker and Docker Compose v2 (`docker compose version`). Or Python 3.11–3.14
  if you want to run without Docker; see [Running without Docker](#running-without-docker).
- A **Twilio** account with a WhatsApp sender (the Twilio WhatsApp sandbox is fine for a
  first test).
- An **LLM** key from [OpenRouter](https://openrouter.ai) or UniAPI.
- A public **HTTPS** address that reaches the server, so Twilio can deliver messages.
- Optional: a **billing service** that records token usage.

Setup has three steps:

1. Fill in `.env`: credentials and deployment settings
2. Start the containers
3. Point Twilio at the webhook

An optional fourth step customises the agent (persona, tools, MCP servers).

---

## 1. Fill in `.env`

```bash
git clone https://github.com/virpluzteam/viola-agent.git && cd viola-agent
cp .env.example .env
chmod 600 .env          # it holds secrets
```

Open `.env` and fill in the values below. Lines you don't need can stay empty.

### Environment

| Variable | Required | What to put |
|---|---|---|
| `APP_ENV` | yes | `production` on a server. `development` relaxes two checks: Redis becomes optional and `PUBLIC_BASE_URL` is not required. Use it only on your own machine. |

### Twilio (WhatsApp)

| Variable | Required | What to put |
|---|---|---|
| `TWILIO_ACCOUNT_SID` | yes | Twilio Console → Account info → Account SID (`AC...`) |
| `TWILIO_AUTH_TOKEN` | yes | Twilio Console → Account info → Auth Token. It also verifies that inbound webhooks really come from Twilio. |
| `TWILIO_WHATSAPP_NUMBER` | one of these two | Your WhatsApp sender, written as `whatsapp:+<country code><number>`, e.g. `whatsapp:+85212345678` |
| `TWILIO_SERVICE_SID` | one of these two | A Messaging Service SID (`MG...`) if you send through a Messaging Service |
| `PUBLIC_BASE_URL` | yes in production | The public HTTPS address of this server, with no path and no trailing slash, e.g. `https://agent.example.com`. Twilio signs each request with the full URL it called, so this must match exactly what you enter in Twilio in step 3. |

If both `TWILIO_ACCOUNT_SID` and `TWILIO_AUTH_TOKEN` are empty, the WhatsApp channel is
off and only the API works.

### LLM

| Variable | Required | What to put |
|---|---|---|
| `LLM_PROVIDER` | yes | `openrouter` or `uniapi` |
| `LLM_API_KEY` | yes | The provider's API key |
| `LLM_API_BASE` | no | Leave the default unless your provider gives you another URL. Defaults: `https://openrouter.ai/api/v1` (OpenRouter), `https://hk.uniapi.io/v1` (UniAPI) |
| `LLM_MODEL_DEFAULT` | yes | The chat model, in the provider's naming, e.g. `openai/gpt-4o-mini` or `anthropic/claude-sonnet-4.5` on OpenRouter |
| `LLM_MODEL_TRANSCRIPTION` | no | Speech-to-text model for WhatsApp voice notes. If it's empty, voice notes are not transcribed. Model ids containing `whisper`, `stt`, `asr` or `transcribe` are sent to the provider's `/audio/transcriptions` endpoint. Any other id must be an audio-capable chat model (for example a GPT-4o audio or Gemini model), and the voice note is sent to it as audio input. Check your provider's model list. |
| `LLM_API_KEY_ID` | only with billing | The id under which this LLM key is registered in your billing service |

Older names still work: `OPENROUTER_API_KEY`, `OPENROUTER_API_KEY_ID` and
`OPENROUTER_API_BASE` are read when the `LLM_*` names are empty.

### Billing (optional)

Set **all five** of these values to record token usage, or **none of them** to turn
billing off. If only some are set, the server refuses to start.

| Variable | What to put |
|---|---|
| `BILLING_SERVICE_URL` | Base URL of the billing service |
| `BILLING_SERVICE_TOKEN` | Token the agent uses to call it |
| `BILLING_TENANT_ID` | Your tenant id in the billing service |
| `BILLING_CONSUMER` | Consumer name this deployment reports as |
| `LLM_API_KEY_ID` | See the LLM table above |

Usage is billed per user: WhatsApp users as `wa:<phone number>`, portal users as
`portal:<user>`. If the billing service is down, records wait in a local outbox and are
sent later.

### Infrastructure

| Variable | Required | What to put |
|---|---|---|
| `REDIS_URL` | yes in production | **Docker Compose:** leave it empty. Compose starts Redis and fills in `redis://redis:6379/0`. To use your own Redis instead, enter its URL. |
| `VIOLA_DATA_DIR` | no | **Docker Compose:** ignored, because the container always uses `/data`. Without Docker, this is where data is stored (default `~/.viola`). |

### Portal / server-to-server API (optional)

| Variable | What to put |
|---|---|
| `VIOLA_API_SERVER_KEY` | A long random secret that your backend uses to call `/v1/*`. Generate one with `openssl rand -base64 32`. If it's empty, every `/v1/*` route returns `404`. Never put this key in a browser or mobile app. |
| `VIOLA_API_SERVER_KEY_PREVIOUS` | Only while you rotate keys. Move the old key here, put the new key in `VIOLA_API_SERVER_KEY`, and remove the old one once every caller has switched. |

### Feature switches

Both switches are off by default. Each one makes background LLM calls, and those calls
are billed.

| Variable | What it does |
|---|---|
| `VIOLA_DREAM_ENABLED` | Periodically consolidates chat history into long-term memory |
| `VIOLA_HEARTBEAT_ENABLED` | Periodically runs the tasks you describe in `workspace/HEARTBEAT.md` |

### Docker Compose settings (optional)

You don't normally need these. They change how the containers are exposed, not what the
agent does. Add them to `.env` if needed.

| Variable | Default | What it does |
|---|---|---|
| `VIOLA_PORT` | `8900` | Host port the agent is published on |
| `VIOLA_BIND` | `127.0.0.1` | Host address the agent is published on. Keep `127.0.0.1` when a reverse proxy or tunnel runs on the same machine. |
| `VIOLA_DATA_PATH` | `./data` | Host folder mounted at `/data` |
| `VIOLA_IMAGE` | `ghcr.io/virpluzteam/viola-agent:latest` | Agent image. Pin a release (e.g. `ghcr.io/virpluzteam/viola-agent:0.2.3`) so updates happen only when you change it. |
| `COMPOSE_PROFILES` / `VIOLA_DOMAIN` | empty | Set `COMPOSE_PROFILES=caddy` and your domain to start the bundled HTTPS front (see [Expose it over HTTPS](#expose-it-over-https)). `VIOLA_PUBLIC_API=true` also publishes `/v1/*` through it. |

### A minimal production `.env`

```bash
APP_ENV=production

TWILIO_ACCOUNT_SID=ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TWILIO_AUTH_TOKEN=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TWILIO_WHATSAPP_NUMBER=whatsapp:+85212345678
PUBLIC_BASE_URL=https://agent.example.com

LLM_PROVIDER=openrouter
LLM_API_KEY=sk-or-v1-xxxxxxxx
LLM_MODEL_DEFAULT=openai/gpt-4o-mini
# optional: see the LLM table
LLM_MODEL_TRANSCRIPTION=
```

Keep comments on their own lines. Docker Compose (and systemd's `EnvironmentFile=`) do not
treat `KEY=   # comment` as empty: the comment text becomes the value.

---

## 2. Start the agent

```bash
docker compose up -d
docker compose ps        # both services should become "healthy" within about 30 s
docker compose logs -f viola
```

`docker compose up -d` pulls the released image (`VIOLA_IMAGE`, built for amd64 and arm64).
To run your own checkout of the code instead, use `docker compose up -d --build`.

This starts two containers:

- **`viola`**, the agent. It runs `viola serve`, with the Twilio webhook, the `/v1/*`
  API and `/health` all on one port.
- **`redis`**, which handles message de-duplication, rate limits, locks and the WhatsApp
  24-hour window. Its data is kept in a Docker volume.

At startup the agent prints a summary: Twilio webhook URL, model, billing on/off, Redis,
switches and the tools each channel may use. If a required value is missing, it prints
what to fix and exits; read it with `docker compose logs viola`.

Check that it's running:

```bash
curl http://127.0.0.1:8900/health          # {"status": "ok"}
```

### Check every credential: `viola doctor`

```bash
docker compose exec viola viola doctor
```

`viola doctor` tests each setting against the real service and prints one line per check:
`✓` ok, `!` warning, `✗` failure, `-` skipped. For each service it reports separately
whether the **credentials** are accepted and whether the **feature** works with them:

| Section | What it checks |
|---|---|
| Settings | Required `.env` values, the data folder is writable, `PUBLIC_BASE_URL` has the right form |
| Config | `config.json` loads; the tools each channel may use, flagging high-risk ones; MCP servers; shared skills |
| Twilio | Credentials accepted and account active; the WhatsApp number belongs to the account; the Messaging Service exists; how many templates are approved |
| LLM | One tiny request to `LLM_MODEL_DEFAULT`: is the key accepted, does the model answer; whether a transcription model is set |
| Billing | The service is reachable; whether any usage records were rejected or are still waiting |
| Redis | `PING` |
| Public URL | With `--public` only: calls `PUBLIC_BASE_URL/twilio/webhook` over the internet, the way Twilio will |

It changes nothing: no Twilio resources, no billing records, no files. The LLM check costs
a few tokens. It exits with code `1` if any check fails, so you can use it in scripts.
`--json` prints machine-readable results.

Run it after every change to `.env`. Run it inside the container as shown, so it sees the
same environment and Redis as the agent.

**Linux note.** The agent runs as UID 1000 and writes to `./data`. If it reports
`/data is not writable`, run `sudo chown -R 1000:1000 ./data`.

### Expose it over HTTPS

The agent listens only on `127.0.0.1:8900`. Twilio needs a public HTTPS URL. Pick one of
the options below, set `PUBLIC_BASE_URL` to that URL and run `docker compose up -d` again.

Only `/twilio/*` (and `/health`, if you monitor it) needs to be public. `/v1/*` is for
your own backend: keep it off the internet and call it over the Docker network or the
host's `127.0.0.1:8900` (see [Calling the agent from your backend](#calling-the-agent-from-your-backend)).

**Option A: the bundled Caddy** (a server with a public IP and a domain). Point the domain's
DNS at the server, make sure ports 80 and 443 are free and open, then add to `.env`:

```bash
COMPOSE_PROFILES=caddy
VIOLA_DOMAIN=agent.example.com
PUBLIC_BASE_URL=https://agent.example.com
```

`docker compose up -d` now also starts Caddy, which gets and renews the TLS certificate by
itself. It forwards only `/twilio/*` and `/health` to the agent and answers `404` to
everything else. If your backend really must reach `/v1/*` over the internet, add
`VIOLA_PUBLIC_API=true` (the server key still protects it). Skip this option if the server
already runs a web server on ports 80/443; configure that one instead, the same way: proxy
`/twilio/*` and `/health` to `127.0.0.1:8900`.

**Option B: Cloudflare Tunnel** (no open ports; the domain must be on Cloudflare). In the
Cloudflare dashboard, create a tunnel under *Zero Trust → Networks → Tunnels*, run the
connector command it shows on this server, and add a public hostname for your domain with
service `http://127.0.0.1:8900` and path `^/(twilio/.*|health)$`, so that only those routes
are published. `cloudflared tunnel --url ...` (a "quick tunnel") gets a new random address
on every restart: use it only for tests.

**Option C: ngrok** (tests only; the URL changes on every restart on free plans, and it
publishes every route):

```bash
ngrok http 8900
```

---

## 3. Connect Twilio

In the Twilio Console, open your WhatsApp sender. For the sandbox, that's
*Messaging → Try it out → Send a WhatsApp message → Sandbox settings*. Set:

- **When a message comes in:** `https://<your domain>/twilio/webhook`, method `POST`
- **Status callback URL** (optional): `https://<your domain>/twilio/status`

The webhook URL must start with exactly the value of `PUBLIC_BASE_URL`. If it doesn't,
signatures don't match and every message is rejected with `403`. The log then says
*"Rejected Twilio webhook with a bad or missing signature"* and shows the URL it expected.

Send a WhatsApp message to your number. The agent answers within a few seconds.

### Message templates (for messages the agent starts)

WhatsApp allows free-form messages only within 24 hours of the customer's last message.
Outside that window, only Meta-approved templates can be sent. This affects reminders,
`/v1/notify` and heartbeat messages. To create the bundled templates in your Twilio
account and submit them for approval:

```bash
docker compose exec viola viola templates sync --dry-run   # preview
docker compose exec viola viola templates sync             # create + submit to Meta
docker compose exec viola viola templates status           # check approval later
```

To change them, copy `viola/notify/templates.yaml` to `./data/templates.yaml`, edit it,
and run `templates sync` again. Approval usually takes from minutes to a day. Only
approved templates are used.

---

## 4. Customise the agent (optional)

Everything here lives in `./data` (`/data` in the container). Without Docker it's in
`$VIOLA_DATA_DIR`.

### Persona and instructions

On first start the agent creates `./data/workspace/` with these files:

| File | Purpose |
|---|---|
| `SOUL.md` | Personality, tone and core rules. By default it says *"Reply in the language the user writes in"*. Change that line to fix a reply language. |
| `AGENTS.md` | Operating instructions: what the agent is for and what it must or must not do |
| `USER.md` | Facts about your company or users that the agent should always know |
| `TOOLS.md` | Notes on how to use the tools you enable |

The agent reads these files on every message, so edits take effect on the next message
without a restart. Write them in plain Markdown.

To give every user the same know-how for a task, add skills in `./data/skills/`; see
[Shared skills](../README.md#shared-skills).

### `config.json`

The agent runs fine without `./data/config.json`. Create the file only for the settings
below. Values in `.env` always win over `config.json`. Restart after editing:
`docker compose restart viola`.

```json
{
  "channels": {
    "transcriptionLanguage": "yue"
  },
  "profiles": {
    "whatsapp": { "tools": ["web_search", "web_fetch"] },
    "portal":   { "tools": ["mcp:crm:*"] }
  },
  "tools": {
    "mcpServers": {
      "crm": {
        "url": "https://crm.example.com/mcp",
        "headers": { "Authorization": "Bearer <token>" }
      }
    }
  }
}
```

- **`channels.transcriptionLanguage`**: the main language of voice notes, as an ISO
  639 code (`en`, `zh`, `yue`, ...). The default is `yue` (Cantonese), which also
  transcribes Mandarin and English as spoken.
- **`channels.documentLocalPath`**, **`channels.pdfPageImages`**: give the agent the path
  of a document and images of PDF pages. Both are off by default; see
  [Documents and PDFs](../README.md#documents-and-pdfs).
- **`profiles`**: which tools the agent may use, per channel. `whatsapp` covers WhatsApp
  users; `portal` covers calls from your backend. **Both start with no tools**, so the
  agent only chats. List each tool by name, with a wildcard (`web_*`), or as
  `mcp:<server>:<tool or wildcard>`. High-risk tools (`exec`, `my`, `cron`, `spawn`,
  `notebook_edit`, and any MCP server started with a local `command`) must be listed by
  exact name. Wildcards never enable them. The startup log warns when any are on. See
  [phase5-channels.md](phase5-channels.md) for the full rules.
- **`tools.mcpServers`**: connect your own systems as MCP servers, either over HTTP
  (`url`) or as a local command (`command` and `args`). Once any MCP server is
  configured, the agent saves data only through MCP tools, not through shell commands or
  workspace files.

---

## Calling the agent from your backend

Set `VIOLA_API_SERVER_KEY` first. Your **backend** (never the browser) calls the
OpenAI-compatible endpoint:

```bash
curl https://agent.example.com/v1/chat/completions \
  -H "Authorization: Bearer $VIOLA_API_SERVER_KEY" \
  -H "Content-Type: application/json" \
  -d '{"user": "u_12345", "session_id": "support-1",
       "messages": [{"role": "user", "content": "Hello"}]}'
```

- `user` is required and must not contain `:`. Your backend vouches for who the user is;
  the agent does not check logins itself.
- Each `user` and `session_id` pair gets its own conversation history.

To send a WhatsApp message the agent starts, use `POST /v1/notify`; see the
[README](../README.md#calling-the-agent-from-your-backend) for an example. Every route, body
and status code is described in [openapi.json](openapi.json) (OpenAPI 3.1).

---

## Operating it

| Task | Command |
|---|---|
| View logs | `docker compose logs -f viola` |
| Restart after changing `.env` | `docker compose up -d` |
| Restart after changing `config.json` | `docker compose restart viola` |
| Update to a new version | Set `VIOLA_IMAGE` to the new tag (or keep `latest`), then `git pull && docker compose pull && docker compose up -d` |
| Stop | `docker compose down` (data in `./data` and the Redis volume is kept) |

### Backups

Back up the **`./data` folder**. It contains the chat history and memory (`workspace/`),
`config.json`, your templates and their ContentSids, media, and the SQLite files (billing
outbox, notification de-duplication). Stop the agent first so the SQLite files are
consistent:

```bash
docker compose stop viola
tar czf viola-data-$(date +%F).tgz data/
docker compose start viola
```

Redis holds only short-lived state: de-duplication, locks, rate limits and the 24-hour
windows. It doesn't need backups.

---

## Running without Docker

```bash
python3 -m venv .venv && .venv/bin/pip install 'viola-agent[twilio]'
cp .env.example .env              # APP_ENV=development, REDIS_URL may stay empty
.venv/bin/viola serve --port 8900
```

`viola serve` reads `.env` from the current directory, or from the path in
`$VIOLA_ENV_FILE`, and stores data in `$VIOLA_DATA_DIR` (default `~/.viola`). Without
Redis it falls back to in-memory state. That's fine for one local process, but production
requires Redis. Background tasks (cron, proactive delivery) are off unless you set
`VIOLA_API_BACKGROUND_TASKS=true`. Use `ngrok http 8900` to give Twilio a public URL.

To run a checkout of this repository instead of the release on PyPI, install it with
`.venv/bin/pip install -e ".[twilio]"`.

---

## Troubleshooting

Start with `docker compose exec viola viola doctor`. It finds most of the problems below.

| Symptom | Cause |
|---|---|
| Container exits right away, log says `Cannot start viola serve` | A required `.env` value is missing. The log lists which ones. |
| `Billing is partly configured` | Set all five billing values or none of them |
| Every WhatsApp message gets `403`, "signature" in logs | `PUBLIC_BASE_URL` doesn't match the URL configured in Twilio (check `https`, the host, trailing slashes) |
| No reply, nothing in the logs | Twilio can't reach the server. Open `https://<domain>/twilio/webhook` in a browser; it should answer. |
| `/v1/...` returns `404` | `VIOLA_API_SERVER_KEY` is not set |
| `/v1/...` returns `401` | Wrong or missing `Authorization: Bearer` header |
| Reminders aren't delivered, `template_required` | The customer's 24-hour window is closed and no approved template exists. Run `viola templates status`. |
| Voice notes are ignored | `LLM_MODEL_TRANSCRIPTION` is empty |
| `/data is not writable` | `sudo chown -R 1000:1000 ./data` |
