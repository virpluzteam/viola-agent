# viola-agent

A self-hosted WhatsApp AI agent. A company deploys one copy, fills in its own Twilio,
LLM (OpenRouter or UniAPI) and optional billing credentials, and gets an assistant its
customers and staff can message on WhatsApp.

> **Status:** being generalised from an internal project. See [PLAN.md](PLAN.md) for the
> roadmap. A full setup guide (Docker Compose, `.env`, Twilio templates) arrives in
> phase 6; until then the notes below describe the current layout.

## Layout

- `viola/` — agent package (`viola serve` exposes an OpenAI-compatible API on port 8900)
- `main.py` — Twilio WhatsApp webhook (FastAPI); forwards messages to `viola serve`
- `bridge/` — experimental WhatsApp Web bridge (Node.js, off by default)
- `tests/` — pytest suite

## Run locally

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[api,twilio,whatsapp_webhook]"
.venv/bin/viola serve --port 8900
.venv/bin/uvicorn main:app --port 8800
```

Twilio must reach the webhook over public HTTPS. For development, run `ngrok http 8800`
and set Twilio's "when a message comes in" URL to `https://<ngrok-host>/webhook` (no port
suffix on the ngrok host).

Webhook routes:

- `POST /webhook` — Twilio inbound (form POST); replies `202` and answers in the background
- `GET /check-webhook` — plain-text probe
- `GET /health` — JSON health
- `POST /api/twilio-message-status` — optional Twilio status callback

## Development

```bash
.venv/bin/ruff check viola/
.venv/bin/pytest
```

## License

MIT — see [LICENSE](LICENSE).
