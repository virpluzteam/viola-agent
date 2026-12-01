# viola-agent

A self-hosted WhatsApp AI agent. A company deploys one copy, fills in its own Twilio,
LLM (OpenRouter or UniAPI) and optional billing credentials, and gets an assistant its
customers and staff can message on WhatsApp.

> **Status:** being generalised from an internal project. See [PLAN.md](PLAN.md) for the
> roadmap. A full setup guide (Docker Compose, `.env`, Twilio templates) arrives in
> phase 6; until then the notes below describe the current layout.

## Layout

- `viola/` — agent package. `viola serve` runs everything on one port: the Twilio
  WhatsApp webhook, an OpenAI-compatible API and `/health`
- `bridge/` — experimental WhatsApp Web bridge (Node.js, off by default)
- `tests/` — pytest suite

## Run locally

```bash
python3.13 -m venv .venv && .venv/bin/pip install -e ".[twilio,dev]"
cp .env.example .env   # fill in Twilio, LLM and (optionally) billing values
.venv/bin/viola serve --port 8900
```

`viola serve` reads `.env` from the current directory (or `$VIOLA_ENV_FILE`) and stores
its data — `config.json`, the workspace with chat history, media, the billing outbox — in
`$VIOLA_DATA_DIR` (default `~/.viola`). Without `REDIS_URL` it uses in-memory dedup and rate
limits, which is fine for one local process; `APP_ENV=production` requires Redis.

Twilio must reach the webhook over public HTTPS. For development, run `ngrok http 8900`,
set `PUBLIC_BASE_URL=https://<ngrok-host>` in `.env`, and set Twilio's "A message comes in"
URL to `https://<ngrok-host>/twilio/webhook`. Requests whose `X-Twilio-Signature` does not
match `PUBLIC_BASE_URL` + path are rejected with `403`.

Routes:

- `POST /twilio/webhook` — Twilio inbound; verifies the signature, ignores repeated
  `MessageSid`s, rate-limits per sender, replies `202` and answers in the background
- `GET /twilio/webhook` — plain-text probe
- `POST /twilio/status` — optional Twilio status callback (acknowledged)
- `POST /v1/chat/completions` — OpenAI-compatible API for server-to-server callers
- `GET /health` — JSON health

## Development

```bash
.venv/bin/ruff check viola/
.venv/bin/pytest
```

## License

MIT — see [LICENSE](LICENSE).
