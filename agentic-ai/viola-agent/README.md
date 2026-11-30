# viola-agent (ARTELAND)

Python package **viola-ai** plus **Twilio WhatsApp** webhook (`main.py`) used by this repo.

## Docker

Build **from the repo root** (Compose overlay uses `context: ../..`, `dockerfile: agentic-ai/viola-agent/Dockerfile`):

```bash
docker build -f agentic-ai/viola-agent/Dockerfile .
```

`README.md` must remain next to `pyproject.toml` — both are copied into the image. The Dockerfile also installs **`mcp_service/mcp_arteland`** (`arteland-projects-mcp`) so MCP stdio servers are available inside the image.

Note: **`EXPOSE 18790`** in the Dockerfile is for the standalone **gateway** port; the agentic-AI overlay binds **`serve` on `8900`** via the container command.

## Twilio webhook (local probe)

- `GET http://127.0.0.1:8800/webhook` — health-style probe (browser)
- `POST /webhook` — Twilio inbound (form POST)
- `GET /health` — JSON health

Run `viola serve` separately (e.g. port **8900**); set **`VIOLA_API_BASE`** on the webhook service (Compose default targets the `viola-agent-serve` container).

### Twilio Console URL **cannot** be `localhost`

Twilio runs on the public internet. A webhook like `http://localhost:8800/webhook` is **never** reachable by Twilio (you get **error 11200** / HTTP **502** / “HTTP retrieval failure”). You must expose the service with a **public HTTPS URL**, for example:

- **Dev:** run `uvicorn main:app --port 8800` locally (or Docker publish **8800**), then run **`ngrok http 8800`**. Ngrok gives a URL like `https://abcd-123.ngrok-free.app` — it already forwards to your machine’s port 8800. Set Twilio’s **“when a message comes in”** webhook to **`https://<that-host>/webhook`** with **no extra port** (❌ not `https://host.ngrok-free.app:8800/webhook`). Putting `:8800` on the ngrok hostname makes Twilio connect to **port 8800 on ngrok’s servers**, where nothing is listening → timeout / fetch failure.
- **Prod (this repo’s nginx layout):** `infra/nginx/nginx.proxy-locations.conf` proxies **`/webhook`** to the webhook container — use **`https://<YOUR_DOMAIN>/webhook`** on standard **443** (no `:8800` on the public host). Optionally route Twilio **message status callbacks** to **`POST /api/twilio-message-status`** on the **same origin** (**`https://<YOUR_DOMAIN>/api/twilio-message-status`**), since nginx proxies that path to **`viola-twilio-webhook`** as well.

Do **not** add URL fragments (`#...`) to the webhook URL in Twilio.

### Twilio 11200 / ngrok 502 troubleshooting

If Twilio shows **error 11200** with **HTTP 502** from ngrok, ngrok could not get a valid response from your local webhook. Check in order:

1. **Webhook container up:** `curl -sS http://127.0.0.1:8800/health` and `curl -sS http://127.0.0.1:8800/webhook` should return JSON/`ok` within a second.
2. **Ngrok target:** run `ngrok http 127.0.0.1:8800` (or `ngrok http 8800`). Twilio URL must be `https://<ngrok-host>/webhook` with **no** `:8800` suffix on the ngrok hostname.
3. **Docker port wedge (macOS):** if `curl` connects to `127.0.0.1:8800` but hangs with no bytes, recreate the webhook container:
   `docker compose -f docker-compose.chatbot-agent.yml up -d --force-recreate viola-twilio-webhook`
4. **Ngrok inspector:** open `http://127.0.0.1:4040` — upstream `status_code: 0` means ngrok never reached your app (steps 1–3).

Twilio recommends responding quickly with **2xx**; this repo returns **202 Accepted** immediately and sends WhatsApp replies via the REST API in the background.

## Full-stack Compose (`infra/deployment/docker-compose.yml`)

From the deployment directory (agent and webhook are included by default):

```bash
cd infra/deployment
docker compose up -d --build
```

Chat services load **`infra/deployment/.env`** via `env_file` (see compose header comments).


- Compose sets **`MODEL_PROVIDER_DEFAULT`** from **`MODEL_PROVIDER_DEFAULT`** (default **`openrouter`**) and **`LLM_MODEL_DEFAULT`** from **`CHATGPT_MODEL`** (default **`openai/gpt-4o-mini`**) so defaults match Compose without editing `~/.viola/config.json`.
- **`MODEL_PROVIDER_DEFAULT`** selects the chat provider and the speech-to-text provider. It is required and must be `openrouter`, `uniapi`, `openai`, or `groq`; startup fails with a clear error otherwise. **`LLM_MODEL_TRANSCRIPTION`** sets the speech model (no default) and **`TRANSCRIPTION_LANGUAGE`** the language hint.
- **`VIOLA_API_BASE`** on **`viola-twilio-webhook`** defaults to **`http://viola-agent-serve:8900`** (`serve` hostname on the Compose network).

Services: **`viola-agent`** (`serve` on **8900**) and **`viola-twilio-webhook`** (**8800**).

Standalone **Viola + OpenRouter JoJo bridge** (no ARTELAND backend in that file): **`deployment/docker-compose.chatbot-agent.yml`**.

### Arteland MCP and WhatsApp verification

Without MCP tools registered, the model may **say** it created entities even though **no API call** ran.

Flow: **`viola-twilio-webhook`** calls **`POST /api/whatsapp-auth/token`** (with **`INTERNAL_SECRET`**) to mint a JWT per sender, injects **`[Arteland-Bearer: …]`** into the message context, and Viola MCP tools call **`/api/*`** with **`Authorization: Bearer`**. Internal CRUD shortcuts under **`/api/whatsapp-auth/`** have been removed except **`/verify`** and **`/token`**.

For full-stack Compose, set in **`infra/deployment/.env`**:

- **`BUSINESS_SERVICE_INTERNAL_URL`** — HTTP base for MCP + webhook → backend (agentic-AI overlay defaults to internal gateway **`http://nginx:8080`**).
- **`INTERNAL_SECRET`** — must match the backend; used only for **`POST /api/whatsapp-auth/verify`** / **`/token`** from the webhook (and empty internal secret disables the check in dev). **Not** passed into MCP subprocesses.
- **`PUBLIC_URL`** — optional public origin for quotation PDF links and related output (avoid Docker-only hostnames in user-facing URLs).
- **`VIOLA_TOOLS_ARTELAND_PROJECTS_MCP=false`** — disable the projects MCP.
- **`VIOLA_TOOLS_ARTELAND_CLIENTS_MCP=false`** — disable the clients MCP.
- **`VIOLA_TOOLS_ARTELAND_QUOTATIONS_MCP=false`** — disable the quotations MCP.
- **`VIOLA_TOOLS_ARTELAND_INVOICES_MCP=false`** — disable the invoices MCP.
- **`VIOLA_TOOLS_ARTELAND_PROGRESS_MCP=false`** — disable the progress payments MCP.

**Registered MCP servers** are declared in **`mcp_service/mcp_arteland/mcp_common/fragment.json`** and auto-registered at startup — adding a new server only requires an entry in that file, no changes to `loader.py`. Each server needs **`BUSINESS_SERVICE_INTERNAL_URL`**; the progress payments server additionally needs **`INTERNAL_SECRET`**; **`PUBLIC_URL`** is forwarded when set. Runtime servers take the **Bearer token from the model’s tool args** (fed from **`[Arteland-Bearer: …]`** in context), not from an env var.

Non-Docker: `pip install ./mcp_service/mcp_arteland` makes `loader.py` discover and auto-register all servers, **or** manually merge **`mcp_service/mcp_arteland/mcp_common/fragment.json`** into `~/.viola/config.json` under `tools.mcpServers`.

Viola **`channel=api`** (WhatsApp bridge → **`/v1/chat/completions`**) always receives extra system instructions: **do not claim DB/API success unless an MCP tool was invoked and its output confirms success.**

**No local workspace persistence:** Compose enables **`TOOL_PERSISTENCE_VIA_MCP_ONLY=true`** (default). That turns off **`exec`**, **`notebook_edit`**, blocks **`my`** workspace mutations, and skips Dream’s MEMORY/SOUL file edits (history cursor still advances). Turn off only if you explicitly want local shell/workspace writes: set **`TOOL_PERSISTENCE_VIA_MCP_ONLY=false`**.

Optional: **`AGENT_EXTRA_SYSTEM_PROMPT`** — appended to that API system prompt (operator overrides).

**Project tool constraints:** project creation expects a valid **`client_id`**. **`contract_sum`** is required as a decimal string — use `0` or `0.00` when the total is still unknown.

**Quotations (WhatsApp success replies):** Successful **`quotation_create`** / update / new-version tool JSON from **`arteland-quotations`** MCP includes **`pdf_download_markdown`** (and **`pdf_url`**). The model is instructed to paste that markdown line into the same outbound message after the summary (no need for the user to ask for the PDF). Set **`PUBLIC_URL`** in `.env` so links use the browser-facing host, not Docker internal names.
