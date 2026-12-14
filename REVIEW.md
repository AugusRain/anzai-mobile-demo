# anzai-mobile-demo 审阅记录

日期：2026-12-14

对象：<https://github.com/AugusRain/anzai-mobile-demo>，`main` 上唯一提交 `a89db42`（"Deploy Anzai Leju elder and family mobile demos"）

公开站点：<https://augusrain.github.io/anzai-mobile-demo/>

**先说结论：仓库里没有 APK，也没有 Android 工程。** 它是 Vite/Vue 构建后的 dist，
只有 `index.html`、`elder.html`、`family.html`、哈希命名的 `assets/` 和 `media/`。
如果团队口中的 "APK" 是一个 WebView 壳，那壳的 `AndroidManifest`、权限、签名、
更新通道都不在这里，本次没有审阅到。下面的审阅与改动都针对这份 Web 手机端。

## 1. 原仓库的状态

- 没有 `package.json`、源码、构建配置、README、测试、LICENSE 或 CI。
  `assets/*.js` 是压缩后的构建包，`src-BEoEToxK.js` 里是 Vue 运行时和共享状态。
- 没有 `.apk`、`gradle`、`AndroidManifest.xml`，也没有 Release 资产。
- GitHub Pages 是 public，直接从 `main` 发布。里面的数据是虚构演示数据，
  但这意味着任何拿到网址的人都能看到它。

### 1.1 数据与跨端同步

状态全都定义在 `src-BEoEToxK.js` 的 `Yo()` 里，持久化到
`localStorage["anzai_leju_frontend_state_v1"]`。告警、歌曲、家书、记忆、情绪摘要、
聊天记录都在这一包里。家属包里没有 `fetch` / XHR 数据请求。

- 同浏览器的多个标签页靠 `BroadcastChannel("anzai-leju-sync-v1")` 和 `storage`
  事件互通；换一台设备、换一个浏览器就看不到。
- 家属端点「确认接手 / 转备用 / 误报」只是改本地对象；长者端触发的新告警、
  推歌、家书回复都不会到达另一台设备。原来没有任何服务端或账号概念。
- `localStorage` 里还保存了 `aiSettings.apiKey`，以及用户的 AI 服务商 / Base URL / 模型。
  这些都是每个浏览器各存一份。

### 1.2 AI 与服务端边界

- 长者端直接 `fetch` 到 `api.openai.com`、`api.deepseek.com`、Gemini 等地址；
  OpenAI 兼容路线把 key 放进 `Authorization`，Gemini 路线把 key 放进 URL 的 `?key=`。
- 设置界面写了「填入 API Key 後…（金鑰僅存本機）」。密钥确实只在浏览器里，
  所以它也会被 XSS、共享设备、浏览器同步或调试日志带走。
- 没有任何请求限流、服务端审计、供应商密钥轮换或错误归一；上游的 CORS 也会影响可用性。
- AI 的系统提示是浏览器里拼的。客户端可以改掉它；原来的实现也没有在服务端保留
  任何“不可被替换”的规则。
- 预构建前端每次聊天会把**当前这条用户消息发两遍**：`Le()` 先从历史里取最近 8 条，
  再 `push` 当前消息。实际抓到的上游 prompt 末尾是两条相同的 user 消息。
  这会让模型看到重复输入，浪费 token。本次在后端做了尾部重复折叠兜底，
  治本要改前端源码。

### 1.3 界面上会误导人的地方（高优先）

- 安全关键词（胸口痛、头晕、食错药、想死、好辛苦等）在 `elder` 包里共用一个正则，
  命中后统一调用 `oe("fall")`。长者说「胸口痛，好辛苦」实际生成的是
  **「疑似客厅跌倒（实时触发）」**。这是把一个安全/医疗事件误标成跌倒，
  既不准确，也可能让家属按错误方向核实。本次没有改这个前端逻辑。
- 「呼叫母親」「立即呼叫母親」只播放提示音并改本地状态；页面里没有电话、VoIP
  或真正的双向语音。标题和提示文案暗示“正在接通 / 已通知”，实际没有接通。
- 首页「紧急平安钟」只触发同一条本地告警；没有呼叫任何紧急联系人/机构。
- 「模拟」按钮、`LIVE` 状态和「本地拦截 72%」等演示数字并置。演示数据没有
  明确的持久徽标，家属容易把「今天 09:12」这种固定时间当成实时。
- 歌曲只有 `melodyPreset` 和合成音高，没有真实录音；界面却标了
  「公版自錄」「曲社授權」等。对外宣传前需要核对素材权属与措辞。

### 1.4 指标是写死的

家属页的「昨夜在床 8.4 h」「夜间起夜 2 次」「日间活动 5.1 h」在
`family-…js` 的 `Jt` 里是常量，不是从 `features` 或告警聚合出来的。
接入后端后，页面上的这些数字仍然不会变化。这是原文的问题，不是这次同步造成的。

### 1.5 WebView / 无障碍 / 语音

- 老年人端的「超大字」、大按钮是正向的设计；本次没有做完整的对比度、读屏、
  触控尺寸审计。
- 语音输入用 `SpeechRecognition` / `webkitSpeechRecognition`，语音输出用
  `speechSynthesis`，家书录音用 `MediaRecorder` 和 `getUserMedia`。
  这些在 Android WebView 里并不保证可用，WebView 还需要处理录音权限请求；
  仓库里没有这些原生代码。若 APK 是 WebView 壳，这部分需要另行测试。
- 录音还必须运行在安全上下文；`http://` 的非 localhost 地址会让麦克风不可用。

## 2. 本次补的后端

新增 `backend/`，标准库 Python 3.9+、SQLite、无第三方依赖：

- `GET /api/v1/state`：把整户状态给前端，AI 设置被覆盖为服务端托管值。
- `POST /api/v1/state/sync`：按实体增量合并告警、聊天、记忆、家书、推歌队列、
  情绪摘要和长者称呼；角色有约束，版本号递增。
- `POST /api/v1/letters/{id}/audio`：家书音频上传，同 id 重复上传会覆盖复用；
  返回 HMAC 签名 URL，支持 Range。
- AI 代理：OpenAI 兼容与 Gemini 两种上游/两种返回形状，系统提示由服务端固定，
  密钥只在服务端，带超时、限流和错误归一。
- 会话：演示模式按页面注入 bearer token；生产模式可用 `ANZAI_PAIR_CODE`
  调 `POST /api/v1/auth/pair` 换取 token。
- `GET /api/v1/audit`：动作审计（告警确认、转备用、误报、推歌、家书回复、录音）。
- 页面安全头：CSP、`no-store`、`nosniff`、`X-Frame-Options: SAMEORIGIN`。
- 单进程单户：`ANZAI_HOUSEHOLD_ID`；JSON 1 MB、音频默认 8 MB 上限。

前端新增 `assets/anzai-boot.js`：

1. 先拉 `/api/v1/state`，写入 `localStorage`，再动态导入原构建包，确保应用启动时
   读到的是服务端状态；
2. 包住 `localStorage.setItem`，按实体 diff 后提交 `state/sync`，每 5 秒轮询另一端变化；
3. 包住 `fetch`，把原包对外部 AI 地址的请求路由到同源 `/api/v1/ai/...`，并补上会话令牌；
4. 禁用原来的 API Key 输入框，把「金鑰僅存本機」改成“由後端托管”的说明；
5. 没有服务端令牌时（GitHub Pages 静态站）不做任何网络请求，原离线演示照常运行。

后端接口细节与限制见 [backend/README.md](backend/README.md)，运行方式见 [README.md](README.md)。

## 3. 修了与没修的

已能在本地跑通并有自动化测试或手工验证的：

- 家属确认告警 → SQLite 里 `acked`，并记录 `acked_at` / `acked_by`；
- 长者端聊天 → 后端 AI 代理 → 上游收到的是服务器密钥，浏览器只看到占位值；
- 服务端创建的告警 → 已打开的家属页通过 5 秒轮询收到；
- 家书音频上传、覆盖、签名读取、Range；
- 两端角色约束、配对、登出、审计、限流、错误路径；
- 两套 provider（OpenAI 兼容 / Gemini）的请求与响应归一；
- 静态托管下的离线回退（手工验证：没有 token 时不发 API 请求）。

没有修、需要源码或更高层决定才成立的：

- 硬编码指标、假呼叫文案、安全关键词误判、`模拟`/`LIVE` 混淆、歌曲授权措辞；
- 前端的 provider/base URL/模型设置仍然可见并可点，虽然后端会忽略；
  前端每次重复发送当前消息也没有从前端修；
- WebView 的权限、语音 API、签名与更新通道；
- 多户（当前只一户）、真正登录屏（当前演示页自动会话）、推送通知、HTTPS 终端、
  数据保留与同意界面；
- 真实传感器接入：现在的告警是浏览器上报并做形状校验，不是设备认证后的证据。
  接硬件的下一步应是让 `demo/sensorlab` 那类网关用独立凭据上报，
  不要把“创建告警”权限继续留给老人端浏览器。

## 4. 验证记录

```text
python -m unittest discover -s backend/tests -v
  Ran 15 tests — OK

node backend/tests/browser_smoke.mjs
  12 checks, 0 failed
```

浏览器检查实际做了：家属页水合、点击告警并点「确认接手」后读后端、长者端
AI 聊天经过假上游并读回渲染文本、设置面板密钥框禁用、用长者 token 从服务端
建一条告警并等已打开的家属页通过轮询收到、两端无 console error、
家属页无横向溢出。另手工验证了 Gemini 路线同样经过后端代理并回前端。

## 5. 建议的下一步

1. 找回并提交前端源码；这一步之前，本次所有前端改动都只能停留在构建产物兼容层。
2. 把硬编码指标和跨端同步接到真实数据；把安全关键词事件和跌倒分开建模。
3. 把「呼叫」「紧急」按钮改成真的电话/推送，或者明确标成“演示（不会拨号）”。
4. 长者端上线前补：同意与隐私说明、录音/聊天留存策略、删除入口、多户隔离、
   设备凭据、HTTPS、推送与值班流程。
5. 把浏览器冒烟测试加进 CI；重构前端时保留 `anzai-app-entry` 与桥接约定直到被替代。
