# 安在·乐居 移动端（长者端 / 家属端）

仓库里原本只有一份 Vite 构建产物：长者端、家属端、封面页和媒体素材。2026-12 补上了后端
与前端桥接，让原本只存在 `localStorage` 里的告警、歌曲、家书、聊天和记忆可以跨设备同步，
AI 也改由服务端托管。

没有后端时，`family.html` / `elder.html` 仍然是原来的离线演示，行为不变；
GitHub Pages 的静态站点也照常可用。

## 跑起来

需要 Python 3.9+，只使用标准库。

```powershell
python backend/run.py --port 8787
# 打开 http://127.0.0.1:8787/
```

后端会同时提供页面、API 和 SQLite 持久化，默认数据目录是 `backend/data/`。
第一次启动时用 `backend/seed/demo_state.json` 作为演示种子。

### 接上 AI

不设置密钥时，长者端走原来的离线示范回复。设置后，浏览器只拿到一个表示“由服务端托管”
的占位值，真正的密钥只存在后端进程里。

```powershell
$env:ANZAI_AI_PROVIDER='openai_compat'   # 或 gemini
$env:ANZAI_AI_API_KEY='sk-...'
$env:ANZAI_AI_MODEL='deepseek-chat'
$env:ANZAI_AI_BASE_URL='https://api.deepseek.com/v1'
python backend/run.py --port 8787
```

Gemini 时把 `ANZAI_AI_PROVIDER` 设为 `gemini`，`ANZAI_AI_BASE_URL` 留空即可
（默认 `https://generativelanguage.googleapis.com/v1beta`，默认模型 `gemini-2.5-flash`）。
环境变量在进程启动时读取，没有 `.env` 加载；请不要把密钥写进仓库文件。

## 新增了什么

- `backend/` — HTTP 服务、SQLite 存储、状态同步、AI 代理、会话/配对、家书录音上传与签名媒体地址。
  细节见 [backend/README.md](backend/README.md)。
- `assets/anzai-boot.js` — 前端桥接。它先向后端拉取状态写入 `localStorage`，再把原构建包
  作为模块动态导入；之后把页面里的变更按实体同步，并定时拉取另一端的变化。
  原包里的直连 AI 请求也会被路由到后端代理。服务端没有令牌时（例如 GitHub Pages），
  桥接层什么都不做，直接加载原页面。
- `elder.html` / `family.html` — 改为由桥接模块负责加载原来的入口包；入口包路径写在
  `<meta name="anzai-app-entry">` 里。以后重新构建前端时，需要同步更新这个路径。
- `backend/tests/` — 15 项接口测试和 12 项无头浏览器冒烟检查。
- [REVIEW.md](REVIEW.md) — 对原仓库的审阅记录，包括已修与未修的边界。

## 验证

```powershell
python -m compileall -q backend
python -m unittest discover -s backend/tests -v

# 需要 Node 22+ 和 Chrome/Edge/Chromium
node backend/tests/browser_smoke.mjs
```

浏览器冒烟测试会自己起一个假的 AI 上游、Python 后端和无头浏览器，验证：

- 家属页从后端水合；点「确认接手」后，告警在 SQLite 里变成 `acked`；
- 长者端聊天走到后端 AI 代理，上游收到的是服务器密钥，不是浏览器里的占位值；
- 设置面板的 API Key 输入框已被禁用；
- 服务端新建的告警会通过轮询到达已经打开的家属页；
- 页面没有未捕获异常 / console error，家属页没有横向溢出。

手动验证过的 Gemini 路线（`ANZAI_AI_PROVIDER=gemini`）也走同一条桥接代理，结果与
OpenAI 兼容路线一致；接口测试覆盖两种上游形状与错误路径。

## APK / WebView

这个仓库里没有 Android 工程，也没有 `.apk` 文件；它是网页。若团队用 WebView 壳分发，
把入口指向本服务的 `/elder` 或 `/family`。用 `file://` 加载拿不到后端注入的会话令牌；
除非宿主自己注入 `__ANZAI__`，否则桥接层不会启用。

对于“页面由宿主自己托管、宿主自己注入登录态”的情况，桥接层读取：

```js
window.__ANZAI__ = { role: 'elder', token: '<配对得到的 token>', apiBase: '/api/v1' };
```

`apiBase` 可以写成绝对地址指向另一个源的后端，但要同时在后端配置
`ANZAI_ALLOWED_ORIGINS`，并让宿主的 CSP 放行该 API 源。后端自己发出的页面
`connect-src` 仍是 `'self'`。

## 安全与边界

- 默认的“页面加载即发一个 demo 会话令牌并写进 HTML”只适合演示。生产请设
  `ANZAI_DEMO_AUTO_SESSION=0`，用 `POST /api/v1/auth/pair`（配 `ANZAI_PAIR_CODE`）发令牌；
  当前前端没有配对界面，需要宿主注入令牌或后续补一个登录屏。
- 一个进程目前只服务一个 `ANZAI_HOUSEHOLD_ID`，单户演示够用；多户需要扩 store 和配对。
- 告警是客户端上报的，服务端只做形状校验和角色约束，不代表传感器真实证据；接真传感器时
  应让网关用独立凭据上报，而不是让浏览器创建告警。
- 家书录音的签名 URL 不过期；录音与聊天会落库，AI 对话会发给上游模型厂商。
  上线前需要隐私告知、留存期限与清理策略。
- `REVIEW.md` 里列出的硬编码指标、假呼叫文案、安全关键词误判为跌倒等问题，
  需要拿到前端源码后修，桥接层没有替它们改口。

## 目录

```
backend/                  服务端（Python 3.9+，标准库）
  anzai_backend/          config / store / ai / http
  seed/demo_state.json    从原构建包提取的演示状态
  tests/                  接口测试 + 浏览器冒烟
assets/anzai-boot.js      后端桥接
elder.html, family.html   长者端 / 家属端入口
index.html                双端展示封面
media/, assets/           原构建产物与图标
```
