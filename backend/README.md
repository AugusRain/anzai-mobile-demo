# Anzai backend

`python backend/run.py --port 8787` 能从零跑到“家属端点接手、长者端聊 AI、两端互通”。
标准库实现（Python 3.9+、`sqlite3`、`http.server`），没有第三方依赖，也没有构建步骤。

## 运行

```powershell
# 仓库根目录
python backend/run.py --port 8787

# 选项
python backend/run.py --host 0.0.0.0 --port 8787 --data-dir D:\anzai-data
```

默认监听 `127.0.0.1:8787`，页面在 `/`、`/elder`、`/family`。
数据目录默认 `backend/data/`（SQLite、家书音频、签名密钥）。该目录已在 `.gitignore` 里。

没有后端时，静态页面仍然可用；但页面里没有 `anzai-session` meta 时，桥接层不会发起任何 API 请求。

## 配置

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `ANZAI_HOST` / `ANZAI_PORT` | `127.0.0.1` / `8787` | 监听地址（可被 `--host/--port` 覆盖） |
| `ANZAI_DATA_DIR` | `backend/data` | SQLite 与媒体目录（可被 `--data-dir` 覆盖） |
| `ANZAI_HOUSEHOLD_ID` | `h1` | 当前进程服务的唯一一户 |
| `ANZAI_PAIR_CODE` | 空 | 设置后允许 `POST /api/v1/auth/pair`；不设置则关闭配对 |
| `ANZAI_DEMO_AUTO_SESSION` | `1` | 每次打开 `/elder`、`/family` 自动发一个会话令牌并写入该页 HTML；生产应设为 `0` |
| `ANZAI_TOKEN_TTL_SECONDS` | `43200` | 会话有效期 |
| `ANZAI_AI_PROVIDER` | `openai_compat` | `openai_compat` 或 `gemini` |
| `ANZAI_AI_BASE_URL` | 按 provider | OpenAI 兼容的 `/v1` 基础地址，或 Gemini 的 `/v1beta` 基础地址 |
| `ANZAI_AI_API_KEY` | 空 | 只存在后端；为空时 AI 返回 503，前端继续离线示范 |
| `ANZAI_AI_MODEL` | `gpt-4o-mini` / `gemini-2.5-flash` | 上游模型 |
| `ANZAI_AI_TIMEOUT_S` | `25` | 上游请求超时秒数 |
| `ANZAI_AI_RATE_LIMIT_PER_MIN` | `30` | 按户计的 AI 请求数上限（按分钟滑动窗口） |
| `ANZAI_ALLOWED_ORIGINS` | 空 | 允许跨源调用的 Origin，逗号分隔；影响 CORS 与预检 |
| `ANZAI_MAX_AUDIO_BYTES` | `8388608` | 单条家书录音上限 |

请求体上限还有两个固定值：JSON 1 MB、AI 请求 128 KB；在 `anzai_backend/config.py` 里改。

## API

除 `/health`、`/auth/pair`、签名媒体外，都要求 `Authorization: Bearer <token>`。角色写在会话里。

- `GET /api/v1/health` — 服务与 AI 是否配置、demo/配对开关。
- `GET /api/v1/state?since=<version>` — 当前户的完整 state 与版本；`since` 等于当前版本时只返回 `{upToDate:true}`。
- `POST /api/v1/state/sync` — 提交 `{"changes":{...}}`；返回新版本和合并后的 state。
- `GET /api/v1/audit?limit=50` — 操作记录（仅家属角色）。
- `POST /api/v1/auth/pair` — `{"code":"...","role":"family"}`；`role` 只接受 `family` / `elder`，返回 token。
- `POST /api/v1/auth/logout` — 吊销当前 token。
- `POST /api/v1/letters/{letterId}/audio` — 原始音频字节，`Content-Type` 为 `audio/webm` / `ogg` / `mp4` / `mpeg` / `wav` / `aac`。
- `GET /api/v1/media/{id}?sig=...` — 无需 Bearer，凭 HMAC 签名取音频；支持 `Range`。
- `POST /api/v1/ai/v1/chat/completions` — OpenAI 兼容形状（服务端拼系统提示，忽略客户端 provider/model/密钥）。
- `POST /api/v1/ai/gemini/v1beta/models/{model}:generateContent` — Gemini 形状（同样由服务端决定上游和系统提示）。

`/api/v1/state` 返回的 `state` 已把 `aiSettings` 覆盖为服务端配置：
`provider`、相对地址 `baseUrl`（`/api/v1/ai/...`）、`model`，以及非空占位 `apiKey=server-managed`。
真实密钥永远不会出现在响应、HTML 或日志里。

### 状态合并

`changes` 的顶层键如下。服务端只合入自己有权限且通过校验的字段，其余忽略。

| 变更键 | 谁可以提交 | 行为 |
|---|---|---|
| `alertsCreate` | elder | 新告警；`status` 强制为 `pending`，只保留白名单字段 |
| `alertsUpdate` | family | 改 `status` / `escalationStage`；写入 `acked_at` / `acked_by` / `escalated_at` / `closed_at` |
| `chatMessages` | elder | 按 id 追加；最多保留 500 条 |
| `memories` | elder | 按 id 前置插入；最多 300 条 |
| `lettersCreate` | elder | 按 id 前置插入；`audioUrl` 必须是本户已上传媒体的签名地址 |
| `lettersReply` | family | 写入 `familyReply` |
| `songs` | family | 改 `pushedBy` / `pushedMessage` / `pushedAt` |
| `songPushes` | family | 往 `pushedSongQueue` 前置插入（按 `songId + time` 去重） |
| `queuePlayed` | elder | 把对应队列项标为已播；最多 200 项 |
| `moodSummary` | elder | 替换摘要；做字段和长度裁剪 |
| `elderName` | elder | AI 系统提示里的长者称呼 |

合并是实体级、不是整包替换：没有变化的字段不会被覆盖。版本号在每次真正落库的变更后加一。
请求里的 `baseVersion` 目前只是诊断信息，服务端不做条件写入；并发下同一告警的
`acked`/`false_alarm` 是后写入者胜出。真要做多家属冲突需另加条件更新或操作序号。

状态数组有固定上限：告警 200、聊天 500、家书 300、记忆 300、推送队列 200、操作记录 2000。
超限时按各表的保留方向裁剪（例如聊天丢最旧，家书丢最旧）。

### 角色与鉴权

- 演示模式（默认）下，`/elder`、`/family` 的 HTML 由服务端注入 `anzai-role` 和
  一次性会话令牌；每个页面加载生成一个 token，存数据库的只是 SHA-256。HTML 响应 `no-store`。
- 生产模式：`ANZAI_DEMO_AUTO_SESSION=0` + `ANZAI_PAIR_CODE=...`，客户端调
  `POST /api/v1/auth/pair` 换 token。当前前端没有配对界面，需要宿主注入 token
  （见根 README 的 `window.__ANZAI__`）或在后续版本补登录屏。
- 配对接口按 IP 10 次/分钟限流；AI 按户 30 次/分钟。AI 请求在令牌校验之后、上游调用之前计数。
- 这是一个单户进程：`ANZAI_HOUSEHOLD_ID` 是唯一一户，没有 household 建户/切换 API。
- 页面响应带 CSP（`script-src 'self'`、`connect-src 'self' blob:`、`frame-ancestors 'self'` 等）、
  `X-Content-Type-Options`、`Referrer-Policy`、`X-Frame-Options: SAMEORIGIN`。
  `frame-ancestors 'self'` 是为了让 `/` 封面页可以同源嵌入两个终端页。

## AI 代理

`ANZAI_AI_PROVIDER` 决定实际出站的上游形状，路由决定返回给前端的形状；两者可以不同。
例如上游是 Gemini，但客户端通过 OpenAI 路由请求，服务端仍会回 OpenAI 形状。

- 服务端总是用自己的系统提示，丢弃客户端传来的 `system` / `systemInstruction`。
- 只接收 `user` / `assistant` 消息；单条最多 4000 字，最多保留最近 20 条，
  总长超过 24000 字时从最旧开始丢。
- 输出 token 被截到 400，温度截到 `[0,1]`。
- 客户端的 model 字段被忽略，始终使用服务端配置的模型。
- 预构建前端会把当前用户消息同时放进历史末尾和“当前消息”，服务端会折叠结尾完全相同的
  user 重复项（观察到的每次请求都有）；这是对前端缺陷的兜底，不是前端修复。
- 上游错误返回 JSON 错误体（OpenAI 路由或 Gemini 路由的调用方只读 `response.ok` / 文本），
  不返回密钥；服务端不记录聊天内容，但聊天消息会通过 `state/sync` 入库。
- 无 `ANZAI_AI_API_KEY` 时返回 503；前端因占位 key 为空而走离线示范。

## 家书录音

`POST /api/v1/letters/{letterId}/audio` 把原始音频写到 `data/media/`。同一 `letterId`
重复上传会覆盖同一份媒体并复用同一个 `mediaId`，所以桥接层重试不会产生重复文件。
接口返回的 `url` 是 `/api/v1/media/<id>?sig=<HMAC-SHA256>`，媒体接口只认签名，
不要求 Bearer；这让 `new Audio(url)` 这种不能带请求头的播放方式可用。
签名不过期；拿到 URL 的人可以一直访问。对公网部署若要更严，应加过期时间或改成短期 token。
客户端提交的家书只能引用本户已上传媒体，外部 URL 会被丢弃。

## 测试

```powershell
python -m unittest discover -s backend/tests -v
node backend/tests/browser_smoke.mjs
```

接口测试起一个假的 AI 上游和临时数据目录，覆盖：页面/静态/CSP 头、令牌与配对、
角色约束、增量同步、持久化重启、AI 形状归一和错误、限流、音频上传/覆盖/签名/Range。
浏览器冒烟测试需要 Node 22+ 和 Chrome/Edge/Chromium，自己起后端与浏览器，
不依赖本机正在运行的服务；找不到浏览器会打印 `SKIP` 并退出 0。

## 已知边界

- **前端源码缺失。** 这个仓库只有构建产物；`assets/anzai-boot.js` 是兼容层。
  原包里的硬编码指标、假呼叫文案、安全关键词误判、AI 设置界面等只能等拿到源码后改。
  重新构建前端后要更新 `elder.html` / `family.html` 里的 `anzai-app-entry` 路径。
- **桥接只支持当前构建包。** 它用字符串查找、function shape 对 `localStorage` 状态做 diff，
  并直接导入哈希文件；不是生产级前端架构。
- **演示令牌在 HTML 里。** 生产必须关闭自动会话；否则拿到页面就能拿到该户的 token。
- **告警来源是客户端。** 没有传感器鉴权/签名；接真网关时应该在服务端新增设备入口，
  不要开放浏览器创建任意证据链。
- **没有 HTTPS、推送、撤单/过期机制。** 生产需要反向代理、TLS、WeChat/短信推送与数据保留策略。
- **单户。** 目前只服务一个 `ANZAI_HOUSEHOLD_ID`；多户要扩 schema 和配对。
