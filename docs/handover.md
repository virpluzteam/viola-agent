# Handover: shared custom skills and PDF support

Written 2026-12-16 against `main` at `39c6e4e` (release 0.2.2). Nothing here is implemented yet. File and line references are to that commit.

## Goal

Let a project that runs the released image do two things without extra code of its own:

1. **Shared custom skills:** mount a folder of skills that applies to every user.
2. **PDF support:** give the model a document's local path and images of PDF pages.

Both should be additive, so projects already on 0.2.2 (such as `ki`) see no change until they opt in. Suggested release: 0.2.3.

## Why

`pacific-sales-compliance` used to carry its own copy of viola-agent. It now runs `ghcr.io/virpluzteam/viola-agent:0.2.2` (change not committed yet). Its main flow is: a user sends a delivery note or acceptance letter PDF on WhatsApp, the model checks it for signatures and company chops, then an MCP tool uploads the file by path.

0.2.2 lacks three things the old copy had, so that project works around them:

| Missing in 0.2.2 | Workaround in `pacific-sales-compliance` |
|---|---|
| A place for skills shared by all users | The DN/AL skill is plain text in `infra/viola/dn-al-document-analysis.md`, joined into `AGENT_EXTRA_SYSTEM_PROMPT` by the Compose entrypoint |
| `Local path:` for documents whose text was extracted | `agentic-ai/whatsapp-webhook/attachments.py` downloads the media to `/data/inbound/<phone>/` and adds the line |
| PDF pages as images | The same file renders the first 3 pages at 150 DPI and uploads them with the PDF |

The workaround passed an end-to-end run with a mock LLM and mock backend. It has not been tested with real Twilio messages or a real model.

## Part 1: shared custom skills

### How it works today

- `SkillsLoader` (`viola/agent/skills.py`) reads two folders: `<workspace>/skills`, then the built-in `viola/skills`. A workspace skill replaces a built-in one of the same name.
- With `PER_USER_PER_WORKSPACE=true` each user has their own workspace (`AgentLoop._workspace_for_user_key`, `loop.py:571`), so `/data/workspace/skills` is not seen by those users.
- Skills with `always: true` go into the system prompt in full. Other skills are only listed, and the prompt tells the model to open them with `read_file`.

### Proposed change

Add a shared folder, `$VIOLA_DATA_DIR/skills` (`/data/skills` in Docker). Order of precedence:

1. `<workspace>/skills`
2. `$VIOLA_DATA_DIR/skills` (new)
3. built-in `viola/skills`

A missing folder means no change in behaviour. A project would mount its skills read-only:

```yaml
volumes:
  - viola-data:/data
  - ../viola/skills:/data/skills:ro
```

### Code to change

| File | Change |
|---|---|
| `viola/config/paths.py` | Add a helper for the folder, based on `get_config_path().parent` so `--config` still works. Do not create the folder: the mount may be read-only |
| `viola/agent/skills.py` | Add the folder to `list_skills` (with source `shared`) and `load_skill`. Keep one ordered list of folders so the two cannot disagree |
| `viola/agent/context.py:144`, `viola/agent/subagent.py:306` | Both build a `SkillsLoader`; make sure both see the shared folder |
| `viola/agent/memory.py:834-875` | Dream lists skills and allows reads from the workspace and built-in folders only; add the shared one |
| `viola/agent/tools/workspace_paths.py:81-88` | Add the folder to the extra read paths used when the workspace is restricted |
| `viola/cli/doctor.py`, startup summary | List the shared skills found, so a wrong mount is easy to spot |

### Watch out: only `always: true` skills work fully

`read_file` is registered only for Dream (`memory.py:845`). The interactive agent has no such tool, although `viola/templates/agent/skills_section.md` tells the model to use it. So a shared skill without `always: true` is listed, but the model has no `read_file` to open it. This already affects the built-in skills.

Decide one of:

- **Support `always: true` only in 0.2.3 (recommended to start)**, and say so in the docs. This covers the DN/AL skill.
- **Add a small `read_skill(name)` tool** that only reads skill folders. It must go through the channel profiles (`viola/agent/profiles.py`), where tools are off until listed. This is better than exposing a general `read_file` to WhatsApp users.

## Part 2: PDF support

### How it works today

- `extract_documents` (`viola/utils/document.py:313`) appends `[File: <name>]` and the extracted text. It includes `Local path:` only for audio and for files it cannot read.
- `_prepare_inbound_media` (`viola/agent/loop.py:1642`) returns that text plus the image paths. PDFs are not rendered, so a scanned PDF gives the model almost nothing.
- All channels go through `_prepare_inbound_media`: the Twilio webhook, `/v1/chat/completions`, and messages that arrive during a turn (`loop.py:968`). One change there covers them all.

### Proposed change

Two settings in `config.json`, both off by default. The names are suggestions:

```json
{
  "channels": {
    "documentLocalPath": true,
    "pdfPageImages": 3
  }
}
```

- `documentLocalPath`: add `Local path: <path>` under `[File: <name>]`. Off by default because it shows server paths to the model, which may repeat them to users.
- `pdfPageImages`: how many pages to render per PDF; `0` means none. Off by default because images cost tokens, which are billed, and the chosen model must accept images.

`ChannelsConfig` allows unknown keys, so a misspelled setting is silently ignored. Declare both as real fields with limits (for example 0 to 10 pages).

### Code to change

| File | Change |
|---|---|
| `viola/config/schema.py` | The two fields |
| `viola/utils/document.py` | Path line in `extract_documents`; a `pdf_to_images(path, max_pages, dpi=150)` helper that returns an empty list and logs a warning when a file cannot be rendered |
| `viola/agent/loop.py` | Call both from `_prepare_inbound_media`. Render in a thread (`asyncio.to_thread`) so a large PDF does not block other chats |
| `pyproject.toml`, `uv.lock` | The PDF renderer, see below |

The old implementation is in the `pacific-sales-compliance` history and can be a starting point. Run this in that repository:

```bash
git show a4b1b92:agentic-ai/viola-agent/viola/utils/document.py
```

`_prepare_inbound_media` in `agentic-ai/viola-agent/viola/agent/loop.py` at the same commit shows how it was called.

### Decision: which PDF renderer

- **`pypdfium2` (recommended):** permissive licence (BSD / Apache).
- **`pymupdf`:** used by the old code, and already a dev dependency here. It is AGPL or commercial. This project is MIT and publishes a wheel and an image, so shipping it needs a licence decision first.

Check that the chosen package has wheels for Python 3.11 to 3.14, Linux amd64 and arm64, and Windows, since CI and the release cover those. The image must have the renderer installed, or the setting does nothing: the Dockerfile installs only the base dependencies and the `twilio` extra.

### Also consider

- Where page images are saved. The old code wrote them next to the PDF in `/data/media/api`. I found no cleanup of that folder, so rendered pages would add to its growth.
- `/v1/chat/completions` accepts up to 20 MB per request and 10 MB per file. Rendering inside the agent avoids sending page images over HTTP.

## Tests and done criteria

Tests:

- Skills: the shared folder is used; the workspace wins over shared, and shared wins over built-in; a missing folder changes nothing; `disabledSkills` still applies; two per-user workspaces both see the same shared skill.
- PDF: with both settings off, output is identical to 0.2.2; the path line appears when on; the page limit is respected; a broken PDF still delivers the message.
- The path is still available on the next turn. The DN/AL flow asks the user to confirm, then uploads the file in a later message.

Done when:

- `ruff check viola/` and `pytest tests/` pass.
- README (Configuration) describes the shared folder and both settings.
- The version is bumped, `docs/openapi.json` is regenerated, and the tag is pushed (README, "Releasing").

## After the release: simplify `pacific-sales-compliance`

1. Set `VIOLA_IMAGE` and the default in `infra/deployment/docker-compose.agentic-ai.yml`, and the default in `agentic-ai/whatsapp-webhook/Dockerfile`, to the new version.
2. Move `infra/viola/dn-al-document-analysis.md` to `infra/viola/skills/dn-al-document-analysis/SKILL.md`. Restore the frontmatter with `metadata.viola.always: true`, change its "Locate the file" section back to the `[File: ...]` block, and update the matching line in `infra/viola/instructions.md`.
3. Mount `infra/viola/skills` at `/data/skills`, and remove the file from the entrypoint and the mounts.
4. Turn on both PDF settings in `infra/viola/config.json`.
5. Delete `attachments.py`, its tests and `pymupdf` from the webhook, and send `[media:...]` lines to the agent as before. The agent then needs `TWILIO_ACCOUNT_SID` and `TWILIO_AUTH_TOKEN` to download media, plus `TWILIO_WHATSAPP_NUMBER` or `TWILIO_SERVICE_SID`, and `PUBLIC_BASE_URL` in production. Setting them also registers the agent's own `/twilio/webhook`; keep nginx from exposing it.
6. Add a new file in `docs/prompt-model-versions/`, as that repository requires for prompt changes.

The MCP servers must keep running inside the agent container (stdio), or share its `/data` volume, because they open files by path.

## Not covered here

- **Reminders from a project's own webhook.** The `cron` tool refuses sessions that do not start with `wa:` or `api:`, and chats sent through `/v1/chat/completions` use `portal:`. Both `ki` and `pacific-sales-compliance` are affected.
- **Message debouncing.** 0.2.2 has no debounce for consecutive WhatsApp messages. `pacific-sales-compliance` keeps its own `whatsapp_debounce.py`.
