# Viola Webchat — 官网聊天计划（下一版）

> 状态：计划阶段。**等第一版（[PLAN.md](PLAN.md)）发布、WhatsApp 路径稳定之后再开始**
> 日期：2026-12-01
> 前提：PLAN.md 阶段 0–7 已完成（单进程 agent、`contacts` 模块、知识库、计费 outbox、`/data` volume 都已经有了）

## 目标

让公司官网的访客（没有登录、可能没有 WhatsApp 记录）也能和 AI 简单聊天：

- 回答 FAQ、介绍产品
- 留下联系方式、预约 demo
- 引导访客转到 WhatsApp 继续聊

## 已确定的决策

| 问题 | 决策 |
|---|---|
| 放在哪里 | **不放进 agent**。做成同一份镜像里的单独进程 `viola webchat`，同一个 compose 项目，同一个仓库 |
| 为什么分开 | 官网访客的输入不可信，而 agent 进程里有 Twilio、Billing、MCP 的凭据，还有 shell、自我修改、cron 这些工具。分开之后，访客碰不到这些东西，靠的是**进程边界**，而不是同一进程里的白名单。官网需要的功能（FAQ、留资、`wa.me` 链接）也不需要 agent 循环 |
| webchat 能拿到什么 | 只有：LLM key、`WEB_CHAT_*` 配置、Redis、**只读挂载**的 `knowledge/` 目录 |
| webchat 拿不到什么 | Twilio、Billing、MCP 凭据，`VIOLA_API_SERVER_KEY`，`/data` 的其他内容（workspace、聊天记录、SQLite），WhatsApp 会话 |
| 工具 | **没有**。每次请求就是一次 LLM 调用，没有工具调用循环 |
| 访客手机号 | **只当联系方式记录**，不做 OTP 验证，不能当作身份使用，也不会和已有的 WhatsApp 用户关联 |
| 访客 session | 服务端签发的 token，放在请求头里，不用 cookie（嵌入的组件属于跨站请求，第三方 cookie 会被浏览器屏蔽） |
| 留资方式 | **前端表单**：LLM 只负责判断时机并在回复里输出标记，组件弹出表单；不让 LLM 从对话里提取联系方式（更容易被访客的输入操纵） |
| 计费 | webchat 没有 Billing 凭据，把用量上报给 agent，由 agent 写进计费 outbox，计费 user 为 `web:<sid>` |
| agent 内部接口 | `/internal/contact`、`/internal/usage` 放在 agent 的**第二个端口**（例如 8901），只在 compose 内部网络可达，不对外发布；只接受 `WEB_CHAT_INTERNAL_KEY` |
| 默认状态 | `VIOLA_WEB_CHAT_ENABLED=false`；compose 里的 `webchat` service 放在 compose profile `webchat` 下，默认不启动 |
| 以后的升级路径 | 如果官网访客将来需要和 WhatsApp 用户一样使用业务工具，再改成让官网访客走 agent，而不是给 webchat 加工具 |

## 架构

```
                                   ┌──────────── agent（viola serve）──────────────────────────────┐
                                   │ :8900 对外：/twilio/webhook、/v1/*、/health                    │
                                   │ :8901 只在 compose 内部：/internal/contact、/internal/usage    │──▶ Billing、Twilio
                                   └───────────────▲────────────────────────────────────────────────┘
                                                   │ WEB_CHAT_INTERNAL_KEY
                                   ┌───────────────┴──── webchat（viola webchat）───────────────────┐
官网访客 ──(嵌入的 JS 组件)───────▶ │ /web/session、/web/chat、/web/contact                           │──▶ LLM（只有 LLM key）
                                   │ 提示词 + 知识库（只读挂载）+ 最近几轮历史 → 一次 LLM 调用         │
                                   └───────────────┬─────────────────────────────────────────────────┘
                                                   └── Redis（webchat:* 前缀：session 历史、限流、花费计数）
```

## `.env` 新增变量

```bash
# --- 官网聊天 ---
VIOLA_WEB_CHAT_ENABLED=false
WEB_CHAT_ALLOWED_ORIGINS=          # 逗号分隔，例如 https://www.example.com
WEB_CHAT_SESSION_SECRET=           # 签发访客 session token 用（只给 webchat）
WEB_CHAT_INTERNAL_KEY=             # webchat 调用 agent /internal/* 用（两边都要配置）
WEB_CHAT_DAILY_TOKEN_BUDGET=2000000
AGENT_INTERNAL_URL=http://viola:8901
```

compose 里只把 LLM 相关变量、`WEB_CHAT_*`、`REDIS_URL`、`AGENT_INTERNAL_URL` 传给 webchat。

## 对话流程

1. 组件加载时调用 `POST /web/session`
   - 校验 `Origin` 是否在 `WEB_CHAT_ALLOWED_ORIGINS` 里
   - 按 IP 限流
   - 服务端生成随机的 `sid`，返回 `token = sid.expiry.HMAC(WEB_CHAT_SESSION_SECRET)`，有效期 24 小时
2. 组件把 token 存在 `sessionStorage`，每次请求带上 `Authorization: Bearer <token>`
3. `POST /web/chat`
   - 校验 token 签名和有效期，从 token 里取出 `sid`（客户端不能自己选 sid）
   - 检查花费上限
   - 固定提示词 + 知识库内容 + `webchat:hist:<sid>` 里最近 N 轮 + 访客消息 → 一次 LLM 调用
   - 知识库小于大约 20KB 时整份放进提示词；更大时先做关键词检索，只放入相关段落
   - 提示词要求：只根据知识库回答，没有答案就说不知道，并引导留资或转到 WhatsApp
   - 回复后调用 agent 的 `/internal/usage` 上报用量
4. CORS：只对白名单里的 origin 返回 `Access-Control-Allow-Origin`，不使用 `*`，也不允许携带凭据

## 留资和预约 demo

1. 组件里有固定的"留下联系方式 / 预约 demo"按钮
2. LLM 判断时机合适时，在回复里输出标记（例如 `[[CONTACT_FORM:demo]]`），组件看到后弹出表单，标记本身不显示给访客
3. 表单字段：`name`、`phone`、`email`（可选）、`intent`（`enquiry` / `demo` / `callback`）、`preferred_time`（可选）、`note`
4. 提交到 webchat 的 `POST /web/contact`：校验 token、格式、长度；同一个 session 最多提交 3 次
5. webchat 转发给 agent 的 `POST /internal/contact`，agent 用第一版已有的 `contacts` 模块写进 SQLite（`channel=web`）

## 跟进

访客从来没有给这个 WhatsApp 号发过消息，所以**永远不在 24 小时窗口内**。跟进方式：

- **最好的方式**：组件里的"转到 WhatsApp 继续聊"按钮（`wa.me/<号码>?text=<预填文字>`），由访客自己发第一条消息，打开 24 小时窗口，之后由 agent 正常接手
- 员工人工联系
- 由 agent 发已审核的模板（例如 `follow_up`）

## 花费上限

只按 IP 限流管不住 LLM 花费，所以要按 token 数量设上限（已确认的默认值，可在 webchat 配置里调整）：

| 上限 | 默认值 |
|---|---|
| 每条消息最大长度 | 1000 字符 |
| 每个 session 最多轮数 | 30 轮 |
| 每个 session 最多 token | 50k |
| 每个 IP 每小时最多 session | 10 |
| 每天总 token 预算（`WEB_CHAT_DAILY_TOKEN_BUDGET`） | 2M |
| 单次回复的 `max_tokens` | 800 |

- 计数存在 Redis（按 session、IP、日期分别存，并设置 TTL）
- 超出上限时不再调用 LLM，返回固定提示（"今天的在线咨询已满，请留下联系方式或转到 WhatsApp"），同时显示留资表单和 WhatsApp 按钮

## agent 内部接口

| 接口 | 作用 | 限制 |
|---|---|---|
| `POST /internal/contact` | 写入联系方式 | 只接受 `WEB_CHAT_INTERNAL_KEY`；字段格式和长度校验；`channel` 固定为 `web` |
| `POST /internal/usage` | 上报 token 用量：`{session_id, model, input_tokens, output_tokens, cached_tokens, request_id}` | 只接受 `WEB_CHAT_INTERNAL_KEY`；计费 user 固定为 `web:<session_id>`，不能冒充其他渠道的用户；`request_id` 做幂等 |

- 两个接口只监听第二个端口，compose 不对外发布这个端口
- `WEB_CHAT_INTERNAL_KEY` 不能调用 `/v1/*`，也不能发任何 WhatsApp 消息
- `VIOLA_WEB_CHAT_ENABLED=false` 时第二个端口不启动
- webchat 上报用量失败时，在 Redis 里暂存并重试

## 阶段

### W1：agent 侧

- [ ] 第二个端口（默认 8901），只注册 `/internal/*`；`VIOLA_WEB_CHAT_ENABLED=false` 时不启动
- [ ] `/internal/contact`：复用 `contacts` 模块
- [ ] `/internal/usage`：写进计费 outbox，user 为 `web:<session_id>`，`request_id` 幂等
- [ ] 测试：key 错误 → 401；`WEB_CHAT_INTERNAL_KEY` 调用 `/v1/*` → 401；计费 user 一定带 `web:` 前缀

### W2：webchat 进程

- [ ] `viola webchat` 命令：单独的 aiohttp 进程；**不导入** agent 循环、工具注册表、MCP、session 管理、`viola/notify`、`viola/billing`
- [ ] 启动时如果发现 `TWILIO_*`、`BILLING_*`、`VIOLA_API_SERVER_KEY` 这些环境变量，打印警告（说明 compose 配错了）
- [ ] `/web/session`、`/web/chat`、`/web/contact`
- [ ] 花费上限和限流
- [ ] 知识库加载（只读）和关键词检索
- [ ] 如果需要额外依赖，加 `web` extra

### W3：前端组件

- [ ] 可嵌入的 JS 聊天组件（一段 `<script>` 即可放进官网），不依赖前端框架
- [ ] 留资表单、"转到 WhatsApp 继续聊"按钮
- [ ] 超出上限时的提示界面

### W4：部署与文档

- [ ] compose：`webchat` service 放在 profile `webchat` 下；只传入需要的环境变量；只读挂载 `/data/knowledge`；agent 的 8901 端口只在内部网络
- [ ] `viola doctor` 增加：webchat 能连上 agent 内部端口、`WEB_CHAT_ALLOWED_ORIGINS` 已配置
- [ ] README：如何开启官网聊天、嵌入代码、调整花费上限
- [ ] OpenAPI 文档加上 `/web/session`、`/web/chat`、`/web/contact`

## 测试清单

- [ ] webchat 进程里导入不到 agent 循环和工具注册表（import 检查测试）
- [ ] 两个不同的 web token 看不到对方的历史
- [ ] 篡改或过期的 token → 401
- [ ] 不在白名单里的 Origin → 不返回 CORS 头，也不签发 session
- [ ] 超出 session、IP、每天预算的各项上限 → 返回固定提示，没有调用 LLM
- [ ] 同一个 session 第 4 次提交联系方式 → 拒绝
- [ ] 从外部访问 agent 的 8901 端口 → 连不上
- [ ] `VIOLA_WEB_CHAT_ENABLED=false` 时 agent 不监听 8901

## 暂不做

- 访客 OTP 手机验证
- 访客使用业务工具（真有需要时改成走 agent）
- 联系方式推送到外部 CRM、WhatsApp 通知员工（和第一版一样放到以后）
