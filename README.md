# viola-agent

Lightweight personal AI assistant framework (`viola-ai`) — Python agent loop, multi-channel chat, tools, memory, and optional WhatsApp/Twilio webhook.

Designed to be consumed as a **git submodule** by host systems.

## Install

```bash
# From this repo (or your submodule path)
pip install -e ".[dev]"
# WhatsApp Twilio webhook extras:
pip install -e ".[whatsapp_webhook]"
```

Requires Python 3.11+.

## Quick start

```bash
# CLI
viola --help

# Twilio WhatsApp webhook server (see main.py)
python main.py
```

Docker: see `Dockerfile` and `docker-compose.yml`.

## Skills

Built-in skills live under `viola/skills/`. Product-specific skills are optional — for example `dn-al-document-analysis` is for Pacific sales-compliance DN/AL PDF intake via MCP and can be omitted by hosts that do not need it.

## Submodule

```bash
git submodule add https://github.com/virpluzteam/viola-agent.git viola-agent
```

Keep host MCP servers, compose wiring, and secrets in the parent repo; point the agent at them via config.

## License

MIT — see [LICENSE](LICENSE).
