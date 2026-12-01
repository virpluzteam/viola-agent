# 阶段 5 设计说明：身份与工具权限

> 状态：**已确认**，可以直接实施
> 上级计划：[PLAN.md](../PLAN.md) 阶段 5
> 官网聊天（下一版）的设计在 [PLAN-webchat.md](../PLAN-webchat.md)，不在本文范围内

## 为什么要单独设计

一个新部署做出来，可能是一家公司能放心运行的 WhatsApp agent，也可能变成一个谁都能调用、带 shell 的 LLM 接口。差别全在这一阶段：谁能调用、调用者是谁、能用哪些工具。

现状（代码里已确认的问题）：

- `/v1/chat/completions` 直接使用请求体里的 `session_id`；没传就所有人共用 `api:default`（`viola/api/server.py:50, 412`）
- 计费用户取的是请求体里的 `body["user"]`，调用方可以随意填写
- 工具里包括 shell、自我修改（`MyTool`）、cron、web、MCP，`restrict_to_workspace` 默认是 `false`

本次发布的用户只有两类，都是已识别的用户：WhatsApp 用户和 portal 用户。匿名官网访客不进入 agent（见 [PLAN-webchat.md](../PLAN-webchat.md)）。

## 1. 两条信任路径

已确认：**portal 由它自己的后端代为调用 agent**，所以 agent 不处理 JWT。

```
portal 浏览器 ──(portal 自己的登录)──▶ portal 后端 ──(server key + user)──▶ agent /v1/chat/completions
```

| 路径 | 调用方 | 认证方式 | session key | 计费 user |
|---|---|---|---|---|
| WhatsApp | Twilio | Twilio 签名（`X-Twilio-Signature` + `TWILIO_AUTH_TOKEN` + `PUBLIC_BASE_URL`） | `wa:<E.164>`（来自验签后的 `From`） | `wa:<E.164>` |
| Portal | portal 后端 | `Authorization: Bearer <VIOLA_API_SERVER_KEY>` | `portal:<user>:<session_id>` | `portal:<user>` |

规则：

- **浏览器里永远不放 `VIOLA_API_SERVER_KEY`**；portal 前端只和 portal 后端通信
- 只有通过 server key 认证的请求，agent 才接受请求体里的 `user`；`user` 必填，缺少时返回 400
- 请求体里的 `session_id` 只用来区分同一个用户的不同对话：session key 里带着 `user`，所以不同用户即使传入同一个 `session_id`，也无法共用 session；没传 `session_id` 时用 `default`
- 渠道前缀（`wa:`、`portal:`，以后还有 `web:`）保证不同渠道的 id 不会冲突
- 删除共享的 `api:default` session：没有认证的请求直接返回 401
- `VIOLA_API_SERVER_KEY` 为空时 `/v1/*` 全部返回 404
- portal 后端负责确认当前登录用户、按用户限流（agent 这边也会按 user 限流作为兜底）
- server key 一旦泄露，持有者就能以任意 portal 用户的身份调用 agent。所以 key 只放在 portal 后端的 secret 里；轮换时同时配置 `VIOLA_API_SERVER_KEY` 和 `VIOLA_API_SERVER_KEY_PREVIOUS`，portal 后端切换完成后再删除旧 key

## 2. 渠道 profile 与工具权限

**原则：默认关闭。** 没有列进某个 profile 的工具，LLM 在这个 profile 下根本看不到。新注册的工具默认不属于任何 profile，所以忘记配置的后果是"用不了"，而不是"所有人都能用"。

### 默认工具

| Profile | 默认工具（不用配置就有） | 其他工具 |
|---|---|---|
| `whatsapp` | `knowledge_search`、`leave_contact` | 在 `config.json` 里明确列出才开启 |
| `portal` | `knowledge_search` | 同上 |

默认工具都只读或只写入联系方式，保证新部署开箱就能回答知识库里的问题，同时不会暴露任何危险能力。

### 配置示例

```json
{
  "profiles": {
    "whatsapp": {
      "tools": ["web_search", "mcp:crm:*"],
      "systemPromptAppend": "prompts/whatsapp.md"
    },
    "portal": {
      "tools": ["mcp:crm:*"]
    }
  }
}
```

`tools` 列出的是**默认工具之外**额外开启的工具。如果要关闭某个默认工具，用 `"disabledTools": ["leave_contact"]`。

### 高权限工具

下面这些工具能在本机执行命令或改变 agent 自身，必须在 `tools` 里**逐个写出名字**才开启（`*` 通配不包括它们），启动日志和 `viola doctor` 都会列出并警告：

- `shell`（exec）
- `MyTool`（自我修改）
- `cron`
- `spawn`（子 agent）
- `notebook`
- **用 stdio 命令启动的 MCP server**：它在本机以 agent 的权限运行任意命令，等同于 shell。HTTP / SSE 方式连接的 MCP 不在此列

### 实现

- 每次 turn 都带上 profile，用 contextvar 传递（和现在 `billing_context` 的做法一样）
- `ToolRegistry` 在把工具列表交给 LLM 之前，按 profile 过滤；执行工具时再检查一次（防止 LLM 编造一个不在列表里的工具名）
- 所有 profile 强制 `restrict_to_workspace=true`

## 3. 知识库

- 位置：`$VIOLA_DATA_DIR/knowledge/*.md`，由部署方自己写：公司介绍、产品、价格区间、FAQ、营业时间等
- 工具：`knowledge_search(query)`，只读，返回匹配的段落和来源文件名
- 检索：第一版用关键词加 BM25，不引入向量数据库；启动时建立索引，文件变化时重建
- 下一版的 webchat 会只读挂载同一个目录（见 [PLAN-webchat.md](../PLAN-webchat.md)）

## 4. 联系方式（`contacts` 模块）

- 入口：agent 里的 `leave_contact` 工具（下一版 webchat 通过 `/internal/contact` 复用同一个模块）
- 字段：`name`、`phone`、`email`（可选）、`intent`（`enquiry` / `demo` / `callback`）、`preferred_time`（可选）、`note`、`channel`（`whatsapp` / `portal` / `web`）、`source_session`、创建时间
- 存储：第一版**只写 SQLite**（`$VIOLA_DATA_DIR/viola.db` 的 `contacts` 表）
- 导出：`viola contacts export --csv`
- 以后再做：推送到外部 CRM（`CONTACT_WEBHOOK_URL`）、WhatsApp 通知员工
- 手机号只当联系方式：不会用来查询身份

## 5. 测试清单

- [ ] 不带认证调用 `/v1/chat/completions` → 401；不带认证时请求体里的 `user`、`session_id` 不会生效
- [ ] 带 server key 但缺少 `user` → 400
- [ ] 两个不同的 `user` 使用同一个 `session_id`，看不到对方的历史
- [ ] `VIOLA_API_SERVER_KEY` 为空时 `/v1/*` → 404；`VIOLA_API_SERVER_KEY_PREVIOUS` 在轮换期间可用
- [ ] WhatsApp 消息的 session 和计费 user 都是 `wa:<E.164>`
- [ ] 计费记录里的 `user_id` 和认证身份一致，并带有正确的渠道前缀
- [ ] 什么都不配置时，`whatsapp` 下 LLM 拿到的工具只有 `knowledge_search`、`leave_contact`；`portal` 下只有 `knowledge_search`
- [ ] 新注册但没配置的工具不出现在任何 profile 里
- [ ] `"tools": ["*"]` 不会开启高权限工具
- [ ] 开启 shell 或 stdio MCP 时，启动日志有警告，`viola doctor` 也会列出
- [ ] LLM 调用一个不在列表里的工具名 → 执行时被拒绝

## 已确认的默认值

| 问题 | 决定 |
|---|---|
| Portal 的调用方式 | 由 portal 后端代为调用，agent 不处理 JWT |
| 知识库检索 | 第一版只用关键词加 BM25 |
| 联系方式存储 | 第一版只写 SQLite，外部推送以后再做 |
| 官网聊天的留资方式、花费上限 | 已移到 [PLAN-webchat.md](../PLAN-webchat.md)：前端表单；上限按该文件里的默认值 |
