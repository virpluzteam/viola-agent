# Viola Agent — 通用化与发布计划（第一版发布）

> 状态：阶段 0–7 已完成。`v0.2.1` 已发布（PyPI、GHCR、GitHub release）；阶段 6 的 README 和 OpenAPI 在发布之后完成，随下一个版本发布
> 日期：2026-12-01（根据两轮评审意见修订）
>
> 相关文档：
> - 阶段 5 详细设计：[docs/phase5-channels.md](docs/phase5-channels.md)

## 目标

把 viola-agent 做成**任何公司都能自己部署的 WhatsApp AI agent**。部署方只需要填三组信息：

1. **Twilio**：WhatsApp 收发消息
2. **LLM**：OpenRouter 或 UniAPI 的 key
3. **Billing**：把 token 用量记录到计费服务（可选，不填就不计费）

本次发布的用户入口只有两个：**WhatsApp**（经 Twilio）和 **portal**（由 portal 后端代为调用）。

## 已确定的决策

| 问题 | 决策 |
|---|---|
| 部署模式 | **每家公司自己部署，一个部署只服务一个租户**（以后可以在外面再包一层做成多租户 SaaS） |
| 打包方式 | **Docker 为主**（给普通用户），**pip 为辅**（给开发者）。两者读同一种 `.env` 格式，部署方二选一。`.env` 由部署方在自己的机器上填写，不会放进包里 |
| 目录结构 | 开源仓库的根目录 = 现在 `agentic-ai/viola-agent/` 里的内容（用 `git mv` 搬上来）。根目录现有的 `main.py`、`Dockerfile` 等是旧副本，删除；根目录的 `PLAN.md`、`docs/` 保留。**阶段 0 之后的路径都相对于这个新的根目录** |
| 进程模型 | **agent 单进程**：把 `main.py` 里的 Twilio webhook 并进 `viola serve`（aiohttp），一个端口对外提供 `/twilio/webhook`、`/v1/*`、`/health`。不再需要 FastAPI。`viola gateway` 留在代码里给其他渠道用，不属于这个部署 |
| 容器运行方式 | 容器启动命令是 `viola serve`；监听 `0.0.0.0`（现在 `api.host` 默认是 `127.0.0.1`，Twilio 会访问不到）；`api.background_tasks=true`，这样定时任务和 `notify.send` 才会运行（Dream、Heartbeat 仍由各自的开关控制，默认关闭） |
| 信任路径 | agent 只有两条路径：**Twilio 签名**（WhatsApp）和 **`VIOLA_API_SERVER_KEY`**（服务端到服务端，portal 后端走这条）。agent 不处理 JWT；浏览器里永远不放 server key |
| 身份前缀 | session 和计费 user 一律由服务端决定，并带渠道前缀，避免不同渠道的 id 冲突：WhatsApp `wa:<E.164>`；portal session `portal:<user>:<session_id>`，计费 user `portal:<user>` |
| 工具权限 | **默认关闭**：新增的工具不属于任何 profile。每个 profile 默认没有任何工具，所有工具都要在 `config.json` 里明确列出 |
| Redis | **生产环境必须有**：`APP_ENV=production` 且没有 `REDIS_URL` 时启动直接失败；运行中 Redis 报错时，限流和定时任务锁**拒绝**而不是放行。本地开发可以不用 Redis，自动改用内存实现，并打印警告 |
| 配置分工 | `.env` 只放 **secret、部署相关的值、功能开关**；agent 的**行为配置**（system prompt、回复语言、转写语言、MCP、profile 工具列表）放在 `config.json`。两者冲突时环境变量优先 |
| 持久化数据 | 全部放在 `$VIOLA_DATA_DIR`（Docker 中为 `/data` volume）：`config.json`、`workspace/`（包括聊天记录）、媒体、日志、SQLite（计费 outbox、通知幂等）、ContentSid 映射 |
| 业务代码（EcoGreenGroup HR） | **直接删除**，删除前先存档到私有的 legacy 分支和 tag |
| Node bridge（Baileys） | **删除**（`bridge/` 和 `viola/channels/whatsapp.py`）。WhatsApp 统一走 Twilio 官方 API |
| notification-service | **不单独建服务**，并进 agent，做成 `viola/notify/` 模块 |
| platform-contracts | **删除**，模板目录移进 agent；对外的接口契约用自动生成的 OpenAPI 文档 |
| Dream / Heartbeat | 做成开关，**默认关闭**（它们会在后台消耗 token，而且算进用户账单） |
| 主动消息 | 24 小时窗口内发普通文字；窗口外发 Meta 审核过的模板；窗口外又没有已审核的模板时，不发送并记录原因。定时任务和 heartbeat 也遵守同一规则 |
| 官网聊天（匿名外部访客） | **不做**，已从计划中删除。agent 只服务已识别的用户：WhatsApp 用户和内部 portal 用户 |

## 架构概览

```
一个部署 = 一家公司 = 一个 compose 项目

                                   ┌──────────── agent 进程（viola serve，监听 0.0.0.0）─────────────────┐
WhatsApp 用户 ──Twilio──────────▶ │ /twilio/webhook   验签 → 去重 → 限流 → 先返回 202 → 后台回复           │──▶ LLM（OpenRouter / UniAPI）
Portal 后端（server key）────────▶ │ /v1/chat/completions（portal profile，user 由后端传入）               │──▶ Billing 服务
                                   │ /v1/notify ──▶ viola/notify                                            │──▶ Twilio
                                   │ 工具、MCP、记忆、定时任务；可选 Dream / Heartbeat                      │
                                   └──────────────────────────────┬─────────────────────────────────────────┘
                                                                  ├── Redis（去重、session 锁、定时任务锁、24 小时窗口、限流）
                                                                  └── /data volume（config.json、workspace、SQLite、ContentSid 映射）
```

### 渠道 profile（详见 [docs/phase5-channels.md](docs/phase5-channels.md)）

| Profile | 用户身份 | 默认工具 | 其他工具 |
|---|---|---|---|
| `whatsapp` | 验签后的发送方手机号 → `wa:<E.164>` | 无 | 在 `config.json` 里明确列出才开启 |
| `portal` | portal 后端传入的 user（请求已通过 server key 认证） | 无 | 同上 |

## 配置分工

| 放在哪里 | 内容 |
|---|---|
| `.env` | Twilio、LLM、Billing 的 key；`REDIS_URL`；`VIOLA_DATA_DIR`；`VIOLA_API_SERVER_KEY`；`PUBLIC_BASE_URL`；功能开关；`APP_ENV` |
| `$VIOLA_DATA_DIR/config.json` | system prompt 和人设（SOUL）、默认回复语言、语音转写语言、MCP servers、每个 profile 的工具列表、模型参数、Dream / Heartbeat 的间隔等细节。workspace 默认是 `$VIOLA_DATA_DIR/workspace` |

部署方按 [docs/getting-started.md](docs/getting-started.md) 手动填写 `.env`；`config.json` 可选，需要时手写（见阶段 6）。

## `.env` 目标格式

```bash
APP_ENV=production             # production | development

# --- Twilio ---
TWILIO_ACCOUNT_SID=
TWILIO_AUTH_TOKEN=
TWILIO_SERVICE_SID=            # Messaging Service（MG...），可选
TWILIO_WHATSAPP_NUMBER=whatsapp:+1xxxxxxxxxx
PUBLIC_BASE_URL=               # 对外的 https 地址，用来校验 Twilio 签名

# --- LLM ---
LLM_PROVIDER=openrouter        # openrouter | uniapi
LLM_API_KEY=
LLM_API_KEY_ID=                # 计费服务里登记的 provider key id
LLM_API_BASE=https://openrouter.ai/api/v1
LLM_MODEL_DEFAULT=
LLM_MODEL_TRANSCRIPTION=

# --- Billing（可选：任意一项为空就关闭计费）---
BILLING_SERVICE_URL=
BILLING_SERVICE_TOKEN=
BILLING_TENANT_ID=
BILLING_CONSUMER=

# --- 基础设施 ---
REDIS_URL=redis://redis:6379/0 # production 必填
VIOLA_DATA_DIR=/data           # config.json、workspace 等都在这里

# --- 服务端到服务端 ---
VIOLA_API_SERVER_KEY=          # 给 portal 后端用，不能放进浏览器；为空时 /v1/* 全部关闭
VIOLA_API_SERVER_KEY_PREVIOUS= # 轮换 key 时临时保留旧 key，可选

# --- 功能开关（默认全部关闭）---
VIOLA_DREAM_ENABLED=false
VIOLA_HEARTBEAT_ENABLED=false
```

为了兼容旧配置，`OPENROUTER_API_KEY`、`OPENROUTER_API_KEY_ID`、`OPENROUTER_API_BASE` 继续作为别名读取。

---

## 阶段

### 阶段 0：留档与仓库清理

> ✅ 2026-12-01 完成，已推送到 `main`。存档在本地分支 `egg-hr-legacy` 和同名 tag（commit `d8c6af2`）。

每一步单独一个 commit。**本阶段搬目录之前，路径仍然是旧路径**（带 `agentic-ai/viola-agent/` 前缀）。

- [x] 把未提交的 `agentic-ai/viola-agent/viola/billing.py`、`agentic-ai/viola-agent/viola/providers/base.py` 改动单独 commit 到 `main`（这是新方向，要保留）
- [x] 把以后要用的文件先复制到 `main`（放在临时位置，阶段 4 再移进 `viola/notify/`）：
  - [x] `platform-contracts/whatsapp_templates.yaml`
  - [x] `notification-service/scripts/create_content_templates.py`
- [x] 新建 `egg-hr-legacy` 分支，把未提交的 `packages/`、`platform-contracts/`、`notification-service/` commit 到这个分支，再打 tag `egg-hr-legacy`。切回 `main` 时这些目录会自动消失，但内容不会丢失。**这个分支和 tag 只能推送到私有 remote**
- [x] 单独一个 commit：从 git 中移除 `agentic-ai/viola-agent/bridge/node_modules/`（约 1800 个文件）；在 `agentic-ai/viola-agent/.gitignore` 里加上 `node_modules/`（现在只忽略了 `webui/node_modules/`）
- [x] 删除 `agentic-ai/mcp/`（`hr-service/`、`identity-service/`）。**必须在 `git mv` 之前做**，否则搬完之后没有步骤负责这个目录
- [x] 删除根目录所有**被 git 跟踪的旧副本**。下面每一项在 `agentic-ai/viola-agent/` 里都有同名文件，不先删的话 `git mv` 会因为目标已存在而失败：
  - [x] 文件：`main.py`、`Dockerfile`、`pyproject.toml`、`entrypoint.sh`、`CLAUDE.md`、`README.md`、`LICENSE`、`COMMUNICATION.md`、`.dockerignore`、`.gitattributes`、`.gitignore`
  - [x] 目录：`.agent/`、`.github/`（根目录和包里的 `ci.yml` 内容不同，**保留包里的那份**，让它成为整个仓库的 CI，阶段 7 要用）
  - [x] `LICENSE`：两份内容相同，保留包里的那份
  - [x] 保留：`PLAN.md`、`docs/`、`infra/`（下面单独处理）
  - [x] 核对方法：`git ls-files --directory -- . ':!agentic-ai' ':!infra' ':!docs' ':!PLAN*.md'` 结果为空
- [x] `git mv` 把 `agentic-ai/viola-agent/` 下被跟踪的内容搬到根目录，删除空的 `agentic-ai/`
- [x] 删除 `infra/deployment/` 里属于旧平台的内容（Mongo、HKID、HKO 天气、薪资库、多服务 compose）
- [x] 确认根目录没有遗留：`git ls-files` 里只剩新根目录应有的内容。以下是本机的本地文件，**不提交**，也不算遗留：`venv/`、`.venv/`、`__pycache__/`、`.pytest_cache/`、`.ruff_cache/`，以及切回 `main` 后 `packages/`、`notification-service/` 可能剩下的 `__pycache__`（可以直接删掉）。确认新的 `.gitignore` 忽略了 `venv/`、`.venv/`、`__pycache__/`
- [x] **在任何公开推送之前**，用 gitleaks 或 trufflehog 扫描整个 git 历史。（2026-12-01：本机没有这两个工具，已用 pattern 扫描所有分支的完整历史，未发现真实凭据；公开发布前建议再用 gitleaks 跑一次）发现 secret 的话：轮换这个 secret，然后用 `git filter-repo` 清理，或者用新仓库重新开始。注意：tag 一旦公开推送，再用 `filter-repo` 也无法收回已经公开的历史

### 阶段 1：删除业务代码

> ✅ 2026-12-01 完成，已推送到 `main`。

（路径相对于新的根目录）

- [x] `main.py`：删除请假快捷回复和二维码、打卡链接、mutation guard、`BUSINESS_SERVICE_INTERNAL_URL` 发送者校验和 JWT 换取、报价单和邮件模板变量
  - **已保留**：限流、媒体和语音消息处理（转写）、typing 提示、先返回 202 再在后台生成回复（Twilio 只等约 15 秒，不会等 LLM）
  - **发现**：原来的 `main.py` 其实**没有** Twilio 签名校验，也**没有**按 MessageSid 去重，已移到阶段 2
- [x] `viola/agent/loop.py`：删除 `BACKEND_BEARER`、`BUSINESS_SERVICE_INTERNAL_URL`、attendance 和 check_in_link 的特殊处理
- [x] `viola/config/loader.py`、`viola/agent/context.py`、`viola/cli/commands.py`、`viola/api/whatsapp_response_template.py`：删除对 identity 和 business service 的引用；`viola/utils/tenant_timezone.py`（从 identity service 读时区）整个删除
- [x] 删除 MCP fragment 自动注册机制（`viola/mcp_fragments.py` 和 `loader.py`、`context.py` 里的相关代码）：它会自动注册已安装包声明的 stdio MCP，只有 HR 包在用，而且和阶段 5"stdio MCP 必须显式列出"冲突
- [x] `context.py`：删除根据 HR MCP 生成的业务提示词（领域表、CRUD 规则、粤语默认）以及写入 workspace `SOUL.md` 的生成段落，换成一段通用的渠道说明
- [x] 补救阶段 0 的遗漏：agent 依赖 `packages/redis` 里的 `redis_runtime`（阶段 0 的检查命令在 zsh 下报错，结果为空，被误判为"没有依赖"）。已把它放进 `viola/infra/redis/runtime/`，并删除 `pyproject.toml` 里的路径依赖
- [x] `viola/providers/registry.py:455`：这一行只是被批量替换弄坏的注释，改回 `NVIDIA NIM (NVIDIA Inference Microservices)`
- [x] `viola/templates/SOUL.md`：改成通用人设。删除报价单、发票和"MCP 写操作"这些业务规则；默认回复语言不再写死粤语，改成读 `config.json`
- [x] `viola/templates/memory/MEMORY.md`：把"不要存储项目、客户、报价单"这段业务措辞改成通用说明
- [x] 删除测试：`test_leave_*`、`test_check_in_link_reply.py`、`tests/agent/test_backend_bearer.py`、`tests/runtime/test_template_variables.py`（测的是报价单模板变量）、`tests/utils/test_tenant_timezone.py`、`tests/test_billing.py`（测的是旧计费 API，已经和 WIP 代码对不上，阶段 2 重写）
- [x] `Dockerfile`、`docker-compose.yml`、`.dockerignore`、`start_*_local.sh`：修正搬目录后失效的路径，删除 HR MCP 包的安装步骤；`README.md` 换成简短的占位版本（阶段 6 重写）
- [x] `docker-compose.yml`：删除 Arteland MCP 的注释和相关变量（第 43–44 行附近）。compose 要到阶段 6 才重写，但下面的 grep 检查会先发现它
- [x] `start_webhook_local.sh`：删除对 `BUSINESS_SERVICE_INTERNAL_URL` 的检查（第 27–31 行）；阶段 2 删除 `main.py` 后，再决定这个脚本保留还是删除
- [x] 检查 `chatbot_audit_ctx.py`、`start_viola_local.sh`、`core_agent_lines.sh`：`chatbot_audit_ctx.py` 已无调用方，删除；另外两个保留
- [x] `grep -ri "ecogreen\|arteland\|leave_\|attendance\|quotation\|BUSINESS_SERVICE\|BACKEND_BEARER"` 结果为空（排除 `PLAN*.md`、`docs/`）
- [ ] `ruff check viola/` 和 `pytest` 全部通过 —— **部分完成**：
  - ruff：49 个错误，和阶段 1 之前完全一样（都是旧问题），阶段 1 没有新增；清理放到阶段 2
  - pytest：77 通过、6 失败、2 个文件无法导入。6 个失败在阶段 1 之前就存在（`/new` 不清空 session、UniAPI base URL 环境变量）；2 个无法导入来自未完成的计费代码（`llm_end_user`）。都放到阶段 2

### 阶段 2：进程、配置、Redis 与计费

> ✅ 2026-12-01 完成，已推送到 `main`。`ruff check viola/` 全部通过，pytest 142 个全部通过；另外用假凭据实际启动 `viola serve` 跑通了 webhook 全流程（验签 → 202 → 去重 → 调 LLM → Twilio 发送）。

- [x] **单进程**：Twilio webhook 移到 `viola/api/twilio_webhook.py`（aiohttp），由 `viola serve` 提供：`POST /twilio/webhook`、`GET /twilio/webhook`（探测）、`POST /twilio/status`（状态回调）。webhook 在进程内直接调用 agent，不再 HTTP 自调用。已删除 `main.py`、`start_webhook_local.sh`、FastAPI / uvicorn 依赖。只有配置了 `TWILIO_ACCOUNT_SID` 和 `TWILIO_AUTH_TOKEN` 时才注册这些路由
- [x] **补上原来就没有的安全措施**：
  - `X-Twilio-Signature` 校验，签名 URL = `PUBLIC_BASE_URL` + 路径（本地没设时用请求 URL）；失败返回 403。算法自己实现，测试里用 Twilio 官方 SDK 对照
  - 按 `MessageSid` 去重（Redis `SET NX`，TTL 24 小时），重复的返回 200 不处理
- [x] **启动日志**写明入口（`viola serve` / `viola gateway`）、监听地址、webhook 公网地址、provider、数据目录、计费和 Redis 状态。非 `--verbose` 时也保留 WARNING 以上的日志（原来是全部关掉）
- [x] **配置**：
  - [x] 新增 `viola/settings.py`：一个 Pydantic `Settings` 读取所有 `.env` 变量（含 `OPENROUTER_*`、`UNI_API_*`、`MODEL_PROVIDER_DEFAULT` 等旧名字作为别名）。CLI 启动时把 `.env`（当前目录或 `$VIOLA_ENV_FILE`）读进环境变量，不覆盖已有的值。`viola serve` 启动前检查配置，有问题逐条列出并退出
  - [x] 配置文件默认路径改为 `$VIOLA_DATA_DIR/config.json`（没设时仍是 `~/.viola`）
  - [x] `agents.defaults.workspace` 默认值改为 `$VIOLA_DATA_DIR/workspace`
  - [x] 语音转写语言：`channels.transcriptionLanguage` 本来就在 `config.json` 里（默认 `yue`），无需改动；`viola onboard` 询问和 README 说明留到阶段 6
- [x] **Redis**（`viola/infra/redis/guards.py`）：
  - [x] production 没有 `REDIS_URL` 时启动失败；development 没有 Redis 时去重和限流改用内存实现，并打印一次警告
  - [x] production 运行中 Redis 出错时，限流、去重、session 锁、定时任务锁都**拒绝**（抛 `GuardUnavailableError`，HTTP 返回 503）。development 下 Redis 出错仍放行
  - [x] 顺带修好：定时任务的 Redis 锁原来拿不到也照样写（并没有互斥），key 还会变成 `None:viola:lock:cron`；现在最多等 5 秒，拿不到就拒绝写入
- [x] `LLM_PROVIDER`（openrouter / uniapi）决定 provider，`LLM_API_KEY`、`LLM_API_BASE` 写进所选 provider；两者都走 OpenAI-compatible provider
  - 顺带修好：之前的批量替换把 UniAPI 的默认地址改成了 OpenRouter 的地址，环境变量名也改成了 `OPENROUTER_API_KEY`，已改回 `https://hk.uniapi.io/v1` 和 `UNI_API_KEY`
- [x] **计费**不再绑定 OpenRouter：
  - [x] 完成 `viola/billing.py`：每次成功的 LLM 调用和每次语音转写都先写进 SQLite outbox（`$VIOLA_DATA_DIR/billing_outbox.db`），再在后台发送；幂等 key 用上游返回的 response id；服务不可用时保留重发，4xx 标记为 rejected 保留备查
  - [x] `enabled()` 检查 `LLM_API_KEY_ID`（兼容 `OPENROUTER_API_KEY_ID`）
  - [x] `provider` 字段跟随 `LLM_PROVIDER`
  - [x] 计费 user 由服务端决定：WhatsApp `wa:<E.164>`；`/v1/chat/completions` 只有带有效 `VIOLA_API_SERVER_KEY` 时才用请求里的 `user`（记为 `portal:<user>`），否则记为 `api:anonymous`；后台任务记为 `system`。不再把用户 id 作为 `user` 字段发给上游 LLM（避免把手机号发给 OpenRouter）
- [x] 重写 `tests/test_billing.py`；新增 webhook 测试（验签、去重、202、限流、503、fallback）、`Settings` 测试、Redis guard 测试、`/v1` 计费 user 测试
- [x] 修好阶段 1 之前就失败的 6 个测试：`/new` 的 3 个是测试的 mock 没接上 `runtime_for_session_key`（代码本身是对的）；UniAPI 的 3 个是上面说的批量替换问题，按正确的行为重写
- [x] ruff：`ruff check viola/` 全部通过。`viola/cli/commands.py` 的 17 个 E402 是有意为之（先设置 Windows stdio 和日志，再导入会在导入时打日志的模块），在 `pyproject.toml` 里只对这个文件忽略 E402。顺带修好 `loop.py` 里重复定义的 `TurnState`
- [x] pip extras：删除 `api`、`whatsapp_webhook`；`aiohttp`、`python-dotenv` 改为核心依赖；只保留 `twilio`
- [x] 提前做了阶段 6 的一项：新增 `.env.example`（就是上面的目标格式），README 的本地运行说明已更新

### 阶段 3：功能开关

> ✅ 2026-12-01 完成。`ruff check viola/` 全部通过，pytest 164 个全部通过（新增 `tests/config/test_feature_switches.py`）；用假凭据启动 `viola serve`，启动摘要里能看到每个开关的状态。

- [x] `DreamConfig` 加 `enabled: bool = False`。Dream 在**两个地方**无条件注册，两处都要判断：
  - [x] `viola/runtime/background_tasks.py`（`viola serve`，容器里实际运行的是这一处）
  - [x] `viola/cli/commands.py`（`viola gateway`）
  - [x] 关闭时启动日志打印 `Dream: disabled`
  - 两处都改为调用同一个 `configure_dream()`。关闭时还会把之前运行留在 cron store 里的 `dream` 任务删掉（cron store 是持久化的，只是不注册的话旧任务照样会触发）；两处的 cron 回调在关闭时也会跳过 Dream
- [x] `HeartbeatConfig.enabled` 默认值改成 `False`
- [x] `api.background_tasks`：只控制后台任务（定时任务、主动发送）是否启动，Dream 和 Heartbeat 仍然各自受开关控制；已写进 `ApiConfig` 的字段说明。Docker 镜像里设为 `true` 留到阶段 6
- [x] 把 `VIOLA_DREAM_ENABLED`、`VIOLA_HEARTBEAT_ENABLED` 映射到对应配置（`viola/config/loader.py`）：环境变量优先，没设或为空时保留 `config.json` 的值，无法识别的值打印警告并忽略。没有直接用 `Settings` 里的同名字段，因为它们分不出"没设"和"false"，没法让 `config.json` 生效
- [x] ~~`VIOLA_WHATSAPP_BRIDGE_ENABLED` 开关~~：后来改为**直接删除** Node bridge（`bridge/`、`viola/channels/whatsapp.py`、开关、Docker 镜像里的 Node）。`ChannelManager` 仍然先检查 `enabled` 再导入渠道模块，但这个 fork 已经没有内置渠道
- [x] 启动日志列出每个开关的状态：`viola serve` 的启动摘要多了 `Bg tasks`、`Dream`、`Heartbeat` 三行；开关打开但后台任务没开时会提示"on, but not running"。`viola gateway` 的 Heartbeat 也改为关闭时显示 disabled

### 阶段 4：通知模块（替代 notification-service）

> ✅ 2026-12-01 完成，已推送到 `main`。`ruff check viola/` 全部通过，pytest 221 个全部通过（新增 `tests/notify/`，Twilio 全部 mock）。新增 `viola/notify/`（`catalog`、`window`、`store`、`service`、`twilio_content`），已删除 `docs/imported/`。和计划不同或计划没写到的地方：
> - **幂等**：只有 `sent` 会原样返回第一次的结果；没有真正发出去的（`422`、`502`、生产环境 Redis 故障的 `503`）记为 `failed`，同一个 key、同样的内容可以重试（否则调用方只能换 key）。同一个 key 还在 `sending` 时再来请求返回 `409 in_progress`；进程在发送中途崩溃留下的 `sending` 不会被接管（宁可不发也不重复发），7 天后随记录一起过期
> - SQLite 放在 `$VIOLA_DATA_DIR/viola.db` 的 `notify_idempotency` 表，可以用 `VIOLA_DB_PATH` 改位置
> - **窗口**：Redis key 是 `<prefix>:viola:last_inbound:<E.164>`，值是入站时间，TTL 24 小时；最后 60 秒按"已关闭"处理（避免消息到达 Meta 时刚好超时）。验签之后、去重之前记录，所以重复的 `MessageSid` 也会刷新窗口；生产环境 Redis 出错时 webhook 返回 503（和去重、限流一样）
> - **发送规则补充**：窗口内但没有给 `fallback_text` 时，也会用已审核的模板；请求的 `locale` 没有已审核的模板时，退回 `en` 模板；模板变量可以按序号（`"1"`）或按名字（`"reminder_text"`）传，换行会被压成空格（WhatsApp 不允许）
> - `/v1/notify`：没有配置 `VIOLA_API_SERVER_KEY` 时返回 404（提前做了阶段 5 的规则）；缺少必填字段、未知模板、模板变量不全都返回 400
> - **模板目录**：`$VIOLA_DATA_DIR/templates.yaml` 存在时优先用它，部署方不用改包里的文件。`content_sid_map.json` 每项记录 `sid`、`friendly_name`、`status`、`rejection_reason`、`updated_at`（旧 notification-service 只有 SID 的格式也能读）。`sync` 不删除 map 里多出来的项；yaml 里改了 `friendly_name` 的模板会重新创建（Twilio 模板不能修改）。`status` 把 Twilio 的 `received` / `submitted` 显示为 pending
> - **定时任务**：key 为 `cron:<job_id>:<next_run_at_ms>`；窗口外用 `reminder` 模板（变量是任务内容），部署方的模板目录里没有这个模板时只在窗口内发送。**heartbeat**：key 为 `heartbeat:<session>:<第几个间隔>`，没有模板，窗口外不发送
> - 顺带修好：webhook 的 session key 是 `wa:+<E.164>`，但 cron 工具和 heartbeat 只认 `api:<digits>`，所以从 WhatsApp 对话里建提醒会报 "no WhatsApp session"；`whatsapp_recipient` 显式写成 `+852...` 时会丢掉 `+`

**WhatsApp 规则：** 客户最后一条入站消息之后 **24 小时内**，企业可以发任意文字（包括主动发起的消息）；**超过 24 小时**只能发 Meta 审核通过的模板。

**产品规则：** `notify.send` 先看是否在窗口内：在窗口内发文字，否则发模板。定时任务和 heartbeat 也遵守这条规则，所以窗口内不需要等模板审核。窗口外如果没有已审核的模板，这条消息不发送，记录原因并打印日志。

- [x] `viola/notify/templates.yaml`：模板目录，格式沿用原来的（`template_id`、变量、`en` / `zh_HK`）。只附带几个通用示例：欢迎、提醒、跟进、通用通知（模板不能只有变量，要有固定文字，否则 Meta 会拒绝）
- [x] `viola templates sync`：读取 yaml，在部署方自己的 Twilio 账号里创建 Content 模板并提交审核；把 ContentSid **和审核状态**写进 `$VIOLA_DATA_DIR/content_sid_map.json`（属于持久化数据，必须放在 volume 里）
- [x] `viola templates status`：从 Twilio 查询每个模板的审核状态（approved / pending / rejected）
- [x] 24 小时窗口：每条入站消息都在 Redis 里记下 `last_inbound:<号码>`，TTL 设为 24 小时
- [x] `notify.send(to, template_id, variables, locale, fallback_text, idempotency_key)`：复用现有的 `send_whatsapp_template_message_back`
- [x] `POST /v1/notify`：用 `VIOLA_API_SERVER_KEY` 鉴权，**只给服务端调用**（portal 后端可以调用，portal 前端不能）
- [x] **返回状态要能区分原因**：
  - `200`：已发送（文字或模板）
  - `422 template_required`：窗口已关闭，而且没有已审核的模板（规则不允许发送，不是故障）
  - `502 twilio_error`：Twilio 发送失败
  - `409`：同一个幂等 key，但请求内容不同
- [x] **幂等**：HTTP 调用方必须传 `idempotency_key`；定时任务和 heartbeat 自动生成固定的 key（例如 `cron:<job_id>:<计划执行时间>`）。在 SQLite 里记录 `idempotency_key`、请求内容的 hash、状态（`sending` / `sent` / `failed`）、Twilio message SID、时间，保留 7 天。同一个 key 再次请求时直接返回第一次的结果。不要沿用旧 notification-service 的做法（Redis 锁 120 秒后过期，幂等只能保证 2 分钟）
- [x] 定时任务和 heartbeat 主动发消息时统一调用 `notify.send`

### 阶段 5：agent 的身份与工具权限

详细设计见 [docs/phase5-channels.md](docs/phase5-channels.md)（已确认，不需要再设计一轮）。

> ✅ 2026-12-01 完成，已推送到 `main`。`ruff check viola/` 全部通过，pytest 274 个全部通过（新增 `tests/agent/test_profiles.py`、`tests/api/test_api_identity.py`，删除 `tests/api/test_api_billing_user.py`）；另外用假凭据实际启动 `viola serve` 确认了 401 / 200 / 400 和启动摘要。和计划不同或计划没写到的地方：
> - **profile 从 session key 推出**，不是在每个入口分别设置：`wa:` / 旧的 `api:<号码>` → `whatsapp`，`portal:` → `portal`。这样用户的定时任务跑起来也在用户自己的 profile 下。没有 profile 的 turn（CLI、gateway、Dream、heartbeat）不过滤
> - **工具写法**：完整名字、通配（`web_*`、`*`）、`mcp:<server>:<通配>`。高权限工具只认完整名字；stdio MCP server 的工具只认写明这个 server 的 `mcp:<server>:...` 或完整名字
> - **`restrict_to_workspace`**：在 `viola serve` 启动时强制打开（工具在启动时读取这个值，没法按 turn 切换）；gateway 和 CLI 不受影响
> - **`/v1/*`**：用一个 middleware 统一处理 404（没配 key）和 401（key 不对）；`/v1/media/{token}` 例外，用签名 token 认证。`user` 不能有 `:`，避免 session key 冲突
> - **portal 按 user 限流兜底**：每个 `portal:<user>` 60 秒 30 次，超过返回 429
> - 设计稿配置示例里的 `systemPromptAppend` 没有做，已从示例里删除
> - `viola doctor` 的警告留到阶段 6，目前只在启动时打印

- [x] **profile**：只有 `whatsapp` 和 `portal`。每次 turn 都带上 profile（用 contextvar 传递，和现在 `billing_context` 的做法一样），`ToolRegistry` 按 profile 过滤
- [x] **工具默认关闭**：`whatsapp` 和 `portal` 默认都没有任何工具，所有工具必须在 `config.json` 里明确列出；新注册的工具不属于任何 profile
- [x] **高权限工具**要显式写出来才开启，启动时打印警告：shell、自我修改（`MyTool`）、cron、spawn、notebook，以及**用 stdio 命令启动的 MCP server**（它和 shell 一样能在本机执行命令）
- [x] 所有 profile 强制 `restrict_to_workspace=true`
- [x] **WhatsApp 身份**：session 和计费 user 都是 `wa:<E.164>`（来自验签后的 `From`）
- [x] **Portal 身份**：portal 后端用 server key 调用 `/v1/chat/completions`，请求体必须带 `user`（缺少时返回 400）；session 为 `portal:<user>:<session_id>`，计费 user 为 `portal:<user>`；portal 后端负责确认当前登录用户，agent 不处理 JWT
- [x] 删除共享的 `api:default` session：没有认证的请求返回 401
- [x] `VIOLA_API_SERVER_KEY` 为空时 `/v1/*` 全部返回 404；支持 `VIOLA_API_SERVER_KEY_PREVIOUS`，方便轮换

### 阶段 6：上手体验

- [x] ~~改造 `viola onboard` 为交互式向导~~ → **改为写文档**（2026-12-01 决定：不做交互式向导）：[docs/getting-started.md](docs/getting-started.md) 逐项说明 `.env` 每个变量（必填/可选、去哪里拿、Docker 下哪些不用填）、启动、暴露公网、接 Twilio、模板、可选的 `config.json`（转写语言、profile 工具、MCP）和 workspace 人设文件、备份、排错；README 顶部链接过去。`config.json` 不是必需的，部署方只在需要时手写。现有的 `viola onboard` 保持不变（gateway / 其他渠道用）
- [x] `viola doctor`：逐项检查并报告结果，"凭据能用"和"功能能用"分开报告：
  > ✅ 2026-12-01 完成：`viola/cli/doctor.py`，`viola doctor [--public] [--json]`，有失败时退出码 1。所有检查只读（不在 Twilio 创建资源、不发计费记录、不改 `$VIOLA_DATA_DIR` 下的文件；为此把 `templates status` 的查询拆出只读的 `approval_statuses`，计费 outbox 用只读方式统计）。和计划不同或计划没写到的地方：
  > - 多了 Settings（`.env` 必填项、data 目录可写、`PUBLIC_BASE_URL` 格式）和 Config（`config.json` 能否加载、每个 profile 的工具）两组
  > - Twilio：账号状态必须是 active；号码不在 IncomingPhoneNumbers 里只给警告（WhatsApp sender 可能是别的方式注册的），沙盒号码 `+14155238886` 也是警告；配了 `TWILIO_SERVICE_SID` 才检查 Messaging Service
  > - LLM：用 `LLM_MODEL_DEFAULT` 发一次 `max_tokens=16` 的请求，401/403/402 算凭据失败，400/404/422 算模型失败；转写模型只检查有没有设置（需要音频，不实际调用）
  > - Billing：计费服务没有约定的健康检查接口，先试 `GET /health`，404 视为"能连上"；token 是否有效只能靠 outbox 里有没有被拒绝的记录来判断
  > - 公网地址：只有加 `--public` 才检查，调用 `PUBLIC_BASE_URL/twilio/webhook`
  > - 测试：`tests/command/test_doctor.py`（31 个，HTTP 全部 mock）；用假凭据实际跑过本机和容器内（容器内 Redis PING 成功）
  - Twilio：凭据有效 / 号码属于这个账号 / 每个模板的审核状态
  - LLM：发一次请求成功
  - Billing：健康检查通过 / 计费已开启还是已关闭
  - Redis：能连上
  - 公网地址：`PUBLIC_BASE_URL` 能从外部访问（可选）
  - 高权限工具：列出开启了哪些
- [x] `docker-compose.yml`：`viola`（agent，启动命令 `viola serve`，监听 `0.0.0.0`，`api.background_tasks=true`）和 `redis`；挂载 `/data` volume；healthcheck 用 `/health`
  - 只剩 `viola` 和 `redis` 两个服务；删除 gateway / cli 服务、`SYS_ADMIN`、`seccomp=unconfined` 和 `TOOL_PERSISTENCE_VIA_MCP_ONLY`；改为 `cap_drop: ALL` + `no-new-privileges`（bwrap 沙箱默认不开，不需要特权）
  - `/data` 是 bind mount `${VIOLA_DATA_PATH:-./data}`（仓库里放 `data/.gitkeep`，方便部署方直接编辑 `config.json` 和备份）；Redis 数据用命名 volume，挂载 `infra/redis/redis.conf`（AOF、`noeviction`），不对外开端口
  - 容器内固定 `VIOLA_DATA_DIR=/data`、`VIOLA_API_BACKGROUND_TASKS=true`；`APP_ENV` 默认 `production`，`REDIS_URL` 默认 `redis://redis:6379/0`，`.env` 里写了就用 `.env` 的值
  - 宿主机端口默认只绑 `127.0.0.1:8900`（前面接反向代理或 tunnel），`VIOLA_BIND` / `VIOLA_PORT` 可改；`VIOLA_ENV_FILE` 可以指定别的 env 文件
  - Dockerfile：`CMD serve --host 0.0.0.0 --port 8900`，`EXPOSE 8900`，`VOLUME /data`，内置 `HEALTHCHECK`；entrypoint 检查 `$VIOLA_DATA_DIR` 是否可写
  - 冒烟测试：用假凭据 `docker compose up --build`，两个服务都是 healthy；`/health` 200，`/v1/models` 无 key 401 / 有 key 200，未签名的 webhook 403，容器内 Redis ping 成功，进程以 UID 1000、无 capability 运行
- [x] `.env.example`：只保留上面的目标格式（阶段 2 已提前完成）
- [x] **可选的 Caddy（compose profile `caddy`）**（2026-12-01 加入）：设置 `COMPOSE_PROFILES=caddy` 和 `VIOLA_DOMAIN` 后，`docker compose up -d` 会多启动一个 Caddy，自动申请 HTTPS 证书，**只把 `/twilio/*` 和 `/health` 转发给 agent**，其他路径返回 404；`/v1/*` 只有设置 `VIOLA_PUBLIC_API=true` 才对外开放（server key 仍然生效）。默认不启用，不影响已经有反向代理的部署方。配置在 `infra/caddy/Caddyfile`，以 `cap_drop: ALL` + `NET_BIND_SERVICE` 运行
  - 文档改为三种方式：自带 Caddy、Cloudflare **named** tunnel（只路由 `/twilio/*` 和 `/health`）、ngrok（仅测试）。原来文档里的 `cloudflared tunnel --url` 是临时 tunnel，每次重启地址都会变
  - 2026-12-01 已用 Caddy 2.11.9 在本机实测（`VIOLA_DOMAIN=localhost`，Caddy 自签证书）：`/health` 200；带正确签名的 `/twilio/webhook` 202（说明经过 Caddy 后签名 URL 仍是 `https://<域名>/twilio/webhook`）；不带签名 403；`/`、`/webui/`、`/api/*`、`/v1/*` 都返回 Caddy 的 404；http 308 跳转到 https；`VIOLA_PUBLIC_API=true` 后 `/v1/models` 不带 key 401、带 key 200
  - 实测发现并修复：`VIOLA_DOMAIN` 为空时 Caddy 不会使用 `{$VIOLA_DOMAIN:默认值}` 里的默认值，导致 Caddyfile 解析失败。占位值改由 compose 提供，并加了测试
  - ⚠️ 还没测过 Let's Encrypt 签发真实证书：**发布前要用真实域名跑一次**
- [x] **修复 `.env.example` 的行尾注释问题**（2026-12-01，发布前发现）：`KEY=   # 注释` 在 Docker Compose 和 systemd 下会把注释当成值（python-dotenv 不会，所以 pip 路径没出问题）。后果：`VIOLA_API_SERVER_KEY` 变成仓库里公开的注释文字，`/v1/*` 等于用公开的 key 开放；`REDIS_URL`、`PUBLIC_BASE_URL`、`TWILIO_SERVICE_SID` 也被注释覆盖。修法：
  - `.env.example` 和文档里的注释都放到单独一行；`APP_ENV` 默认改为 `production`（原来 `.env.example` 里的 `development` 会覆盖 compose 的 production 默认值，Docker 部署实际跑在 development 模式）
  - 启动时把值是注释（`# ...`）的设置当作空值，并打印警告；`Settings` 忽略空值（顺带修好：`VIOLA_DREAM_ENABLED=` 这样的空开关原来会让 `Settings()` 报错、`viola serve` 无法启动）
  - 测试：`.env.example`、README、指南里不允许出现 `KEY=<空白>#`
- [x] 顺带：`viola doctor` 的 Twilio 号码 / Messaging Service / 模板检查，某一项连不上时不再跳过其余几项；`SECURITY.md` 改为新包名；compose 注释说明本地构建要设 `VIOLA_IMAGE=viola-agent:local`，否则会被 `docker compose pull` 覆盖
- [x] README：快速开始、Twilio webhook 配置（`https://<域名>/twilio/webhook`）、如何把 webhook 暴露到公网（cloudflared / ngrok / 反向代理）、模板同步、功能开关、备份 `/data`
- [x] 从代码自动生成 OpenAPI 文档（`/v1/chat/completions`、`/v1/notify`），作为对外的接口契约
  > ✅ 2026-12-01 完成（在 `v0.2.1` 之后，不在这个版本里）：
  > - `viola/api/openapi.py`：请求和响应写成 Pydantic 模型，加上从代码读取的限制和状态码（`MAX_ID_LENGTH`、portal 和 WhatsApp 的限流、`notify.service.HTTP_STATUS`、文件大小上限），生成 OpenAPI 3.1。覆盖 `viola serve` 的全部路由（`/v1/*`、`/health`、`/twilio/*`），不只是计划里的两个
  > - `viola openapi [--output]` 输出文档；提交的副本在 `docs/openapi.json`
  > - handler 的校验**没有改**，模型只描述格式，所以错误信息和状态码不变。代价是模型和 handler 之间靠测试保持一致：`tests/api/test_openapi.py`（12 个）检查文档是合法的 OpenAPI 3.1、`docs/openapi.json` 是最新的、`create_app` 注册的路由和文档完全一致、`/v1/*` 都要 server key（`/v1/media` 除外）、notify 的状态和字段与 `NotifyResult` 一致，以及真实的响应（chat completion、SSE chunk、models、health、401 错误）能通过对应模型的校验
  > - 文档里带版本号，所以改版本号时要重新生成（README 的发布步骤已写明；忘了的话测试会失败）
  > - dev 依赖新增 `openapi-spec-validator`
  > - README 重写：快速开始（Docker / pip）、暴露到公网的四种方式、Twilio 配置、模板、从后端调用（chat + notify）、配置分工、功能开关、数据和备份、更新、开发和发布

### 阶段 7：发布

> ✅ 2026-12-01 `v0.2.1` 已发布：PyPI `viola-agent 0.2.1`（wheel + sdist）、GHCR `ghcr.io/virpluzteam/viola-agent` 的 `0.2.1` / `0.2` / `latest`（amd64 + arm64）、GitHub release。第一次 CI 失败过一次（`setup-uv` 没有 `v10` 这种主版本 tag；`.gitleaksignore` 的注释里引用了被忽略的值，被 gitleaks 当成泄露），已修复。和计划不同或计划没写到的地方：
> - **镜像**推送到 GHCR：`ghcr.io/virpluzteam/viola-agent`，tag 为 `0.2.1`、`0.2`、`latest`（预发布版本不打 `latest`），带 provenance 和 SBOM。`docker-compose.yml` 默认用这个镜像（`VIOLA_IMAGE` 可以固定版本），`docker compose up -d --build` 仍然可以从源码构建
> - **包名**改为 `viola-agent`，版本 `0.2.1`。`dev` 从 extras 移到 PEP 735 的 `[dependency-groups]`，发布出去的包信息里只有 `[twilio]`。删除了 `wecom`、`weixin`、`msteams`、`matrix`、`discord`、`langsmith`、`pdf`、`olostep`（内置渠道早已删除；PDF 和 Olostep 的代码按需导入，缺包时会提示 `pip install`）
> - **Dockerfile** 改为两阶段：第一阶段 `uv build --wheel`，第二阶段安装这个 wheel（`viola_agent-*.whl[twilio]`），运行镜像里没有源码。依赖单独一层，只在 `pyproject.toml` 变化时重装
> - **CI**（`ci.yml`）：ruff 改为完整的 `ruff check viola/`（原来只查 `F`）；pytest 的 Python 矩阵改为 3.11–3.13（原来含 3.14，但 `requires-python` 是 `<3.14`，装不上）；去掉 `libolm-dev`；新增 gitleaks 全历史扫描（误报放 `.gitleaksignore`）、构建 wheel 并检查能安装运行、构建镜像并跑冒烟测试（`.github/scripts/smoke-image.sh`：`/health` 200、`/v1/models` 无 key 401 / 有 key 200、未签名 webhook 403）
> - **发布**（`release.yml`，推送 `v*` tag 触发）：检查 tag 和 `pyproject.toml` 的版本一致 → 跑完整 CI → PyPI（trusted publishing，不存 token）和多架构镜像并行发布 → 创建 GitHub release 并附上 wheel 和 sdist。镜像在同一个 commit 上重新构建 wheel，内容和发布到 PyPI 的一致
> - gitleaks 本地扫描全部历史（含所有分支）：只有一个误报（README 示例里的 `idempotency_key`），已加入 `.gitleaksignore`
> - 2026-12-01 准备 `0.2.2`：包含 `v0.2.1` 之后的 README 重写、OpenAPI 文档和 `viola openapi`、gitleaks 白名单、Python 3.14 支持；`docs/openapi.json` 已按新版本号重新生成，文档里固定镜像版本的示例改为 `0.2.2`
> - 2026-12-01 补充：支持 Python 3.14（`requires-python` 改为 `>=3.11,<3.15`，加 3.14 classifier，CI 矩阵加 3.14；PR 跑 3.11 和 3.14）。本机用 Python 3.14.3 装好全部依赖（含 `[twilio]` 和 dev），334 个测试全部通过，没有 3.14 特有的弃用警告。Docker 镜像仍然用 Python 3.12
> - 顺带：`viola/__init__.py` 按新包名读版本；`update-setup` skill、bug report 模板改为新包名和现有渠道

- [x] Docker 镜像（多架构：amd64 / arm64），推送到 GHCR
- [x] pip 包 `viola-agent`，extras 只有 `[twilio]`；Docker 镜像就用这个包构建
- [x] CI：lint、测试、secret 扫描、构建镜像、打 tag 时自动发布
- [x] 发布前需要人工做的：
  - [x] 在 PyPI 上为 `viola-agent` 添加 trusted publisher（仓库 `virpluzteam/viola-agent`，workflow `release.yml`，environment `pypi`）
  - [x] 在 GitHub 仓库建 `pypi` environment（可以加上需要人工批准）
  - [x] 推送到 `main`，确认 CI 全绿
  - [x] `git tag v0.2.1 && git push origin v0.2.1`
  - [ ] ~~第一次推送后，把 GHCR 的 `viola-agent` package 改成 public~~ → 2026-12-01 决定：仓库**暂时保持 private**，镜像也保持 private（只有组织成员或带 `read:packages` token 的人能拉取）；仓库公开时再改成 public
  - 注意：PyPI 发布**照常保留**（已决定），所以打 tag 后 wheel 和 sdist（含全部 `viola/` 源码）会在 PyPI 上公开，即使仓库是 private

---

## 暂不做（以后再考虑）

- 多租户 SaaS（网页上填 key、加密存储凭据、按号码路由到不同租户）
- portal 前端直接调用 agent（需要 agent 校验 JWT）；现在由 portal 后端代为调用
- WhatsApp 以外的渠道（Telegram、Slack 等代码保留，但不在本计划内测试）
