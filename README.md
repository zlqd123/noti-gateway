# noti-gateway

<p align="center"><img src="docs/brand/icon-128.png" width="128" alt="noti-gateway"></p>

统一通知网关。**一个端口（默认 `10086`）同时接收 curl / HTTP / Webhook / WebSocket / 文件分片上行，并提供 SSE 事件订阅流**（出站回执 + QQ 入站消息/按钮回调），支持多个客户端并发长连接，按配置扇出到 **QQ 官方机器人（文本/markdown/ark/raw 透传/图片文件视频音频）/ 任意 Webhook / 出站 WebSocket 连接池**。

> 接入方式、连接协议细节、服务器部署与排错见 **[接入文档.md](接入文档.md)**。

## 为什么需要它

散落在各处的 WebSocket 推送会有四个真实问题：

1. **QQ 的主动消息限流是共享配额**（未认证 30 条/分钟，单关系 20 条/分钟，1000 条/群/天）。多个服务各自推送 = 互相抢配额，表现为"随机丢通知"。
2. **发送失败是静默的**：QQ 失败也返回 HTTP 200，错误在 body 的 `code` 里。只判断 HTTP 状态码就永远发现不了。
3. **多个 Gateway 连接**要各自配对 `shard` 和 `intents`，配错静默漏收；断网后 N 个服务同时重连会触发限流。
4. **没有持久化和重试**：进程重启/部署时飞行中的消息全部丢失。

本网关把这些问题收口到一个进程里解决。

## 快速开始

```bash
cd noti-gateway
pip install -r requirements.txt
cp config.example.yaml config.yaml   # 然后填 keys.conf 密钥表（HMAC v1）与 bots 段（app_id / client_secret / targets.user_openid）
python -m noti_gateway.server
```

等价于：

```bash
uvicorn "noti_gateway.server:get_app" --factory --host 0.0.0.0 --port 10086
```

systemd 部署：

```ini
[Unit]
Description=noti-gateway
After=network-online.target

[Service]
WorkingDirectory=/opt/noti-gateway
Environment=NOTI_CONFIG=/opt/noti-gateway/config.yaml
ExecStart=/usr/bin/python3 -m noti_gateway.server
Restart=always
RestartSec=5
# 停止时先排空队列
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
```

## 调用方式

> **鉴权**：**HMAC v1 签名**为主（密钥表 `keys.conf` 实时读取，随时增删改即生效，
> 详见 `接入文档.md` §3）；共享 Token（`auth.token` + `allow_query_token`）作为兼容保留。
> 签名速记模板见接入文档 §3。

### curl（最常见）

```bash
# 异步：立刻返回 202，消息已落盘，网关后台慢慢发
body=$(printf '%s' "构建失败"); ts=$(date +%s); nonce=$(openssl rand -hex 8)
sig=$(printf 'POST\n/n/ci\n%s\n%s\n%s' "$ts" "$nonce" \
      "$(printf '%s' "$body" | sha256sum | awk '{print $1}')" \
      | openssl dgst -sha256 -hmac "$SECRET" | awk '{print $NF}')
curl -X POST "http://IP:10086/n/ci" --data-binary "$body" -H "X-Source: ci" \
     -H "X-Noti-Signature: v1=$sig" -H "X-Noti-Timestamp: $ts" \
     -H "X-Noti-Nonce: $nonce" -H "X-Noti-Key-Id: zcode"

# 同步：?wait=1 等平台真实回执，拿到每个 target 的成败（签名同上，略）
# => {"ok":true,"results":{"qq:me":{"ok":true,"code":0,...}}}

# 兼容：token 走 query（配置 auth.token + allow_query_token 后可用）
curl "http://IP:10086/n/ci?token=<token>&level=error&title=标题" -d "正文"
```

### JSON / 表单 / 纯文本都吃

```bash
# 以下示例省略 HMAC 鉴权头（同上）

# JSON
curl -X POST "http://IP:10086/n/ci" -H "X-Source: ci" \
     -H "Content-Type: application/json" \
     -d '{"level":"error","title":"MySQL 主库宕机","body":"10.0.0.5:3306","tags":["prod"]}'

# 表单
curl -X POST "http://IP:10086/n/ci" \
     -d "title=磁盘将满&body=/dev/sda1 91%"

# 纯文本：第一行当标题，其余当正文
curl -X POST "http://IP:10086/n/ci" \
     -H "Content-Type: text/plain" --data-binary $'备份完成\n耗时 12m'
```

### Webhook 风格

```bash
curl -X POST "http://IP:10086/webhook/ci?token=<t>" \
     -H "X-Source: ci" -d '{"title":"CI failed"}'
```

### WebSocket 上行（多客户端并发）

```js
const ws = new WebSocket("ws://IP:10086/ws?token=<t>&source=ci");
ws.onopen = () => ws.send(JSON.stringify({ level: "error", title: "异常", body: "详情" }));
ws.onmessage = (e) => console.log(JSON.parse(e.data)); // {"event_id":"...","queued":true,...}
```

支持任意多客户端同时在线（全局/单 source 上限可配 `ingest.*`，超限关闭码 4429）；空闲时服务端发 `{"type":"ping"}` 心跳；JSON 数组一次批量提交；单条消息加 `"_wait": true` 可拿同步回执。详见接入文档。

### SSE 订阅流

`GET /stream` 以 `text/event-stream` 实时推送事件，`&types=`（逗号分隔）与 `&source=` 过滤，浏览器 `EventSource` 原生可用：

| types | 内容 |
|---|---|
| `submitted / receipt / dead / suppressed` | 出站投递流水（入队/回执/死信/抑制） |
| `reminder` | 定时提醒 fired / missed / error |
| `qq_event` | **QQ 入站事件**：C2C 消息、群 @ 消息、按钮回调 INTERACTION_CREATE（回调回应由网关自动完成，QQ 客户端不转圈） |

`qq_event` 事件负载：`{"event": "INTERACTION_CREATE", "bot": "<appid>", "data": {原始 dispatch}}`。监听类调用方订阅它即可实现"按钮点击 → 本地动作"的零直连闭环，完整示例见 `platform/zcode/qq-bot-listener.py`。

## 密钥用途与密钥管理页

`keys.conf` 每行可写 `scope=push`、`scope=receive` 或两者（省略 = 两者皆可，兼容旧表）：

- `push`：发送与入站（`/n`、`/hook`、`/ws`、`/u`、`/f`、`/v1/compose`、`/schedule`）
- `receive`：设备订阅与收件箱（`/v1/*` 的读取、`/stream`）

`/gate/keys` 提供 Web 管理（先过 TOTP，再过固定密码）：两栏展示推送/接收密钥，可拖动或点箭头切换用途、启用/停用、删除，也可以输入名称与 ≥6 位字母数字口令生成新密钥（PBKDF2-HMAC-SHA256，盐 = 毫秒时间戳 + 随机后缀）。改动写回 `keys.conf` 后立即生效，无需重启。

固定密码配置：

```bash
python -m noti_gateway.keyadmin hash-password   # 输出 pbkdf2_sha256$...
# 填进 config.yaml:
# keyadmin: {enabled: true, password_hash: "pbkdf2_sha256$...", unlock_minutes: 30}
```

## Android 设备收件箱（/v1）

自建推送：Android 设备主动连网关（SSE 长连接 + 游标补课），**不用 FCM、不用厂商推送**。设备既是路由上的 `type: device` target，也是订阅者；离线消息留在收件箱，重连不丢。

```yaml
targets:
  - id: device:all
    type: device
    device: "*"          # 设备 id / group:<名> / cap:<能力> / *

routes:
  - source: [dsh, zcode]
    targets: [device:all]
```

接口：`/v1/devices/register|me|revoke`、`/v1/inbox`、`/v1/stream`（SSE）、`/v1/ack`、`/v1/sources`、`/v1/actions/{event_id}`、`/v1/compose`。鉴权同 HMAC v1，设备接口额外带 `X-Device-Id`；`/_receipt/{event_id}` 会列出每台设备的 accepted/acked 时间。完整协议见 [接入文档.md](接入文档.md) §9。

客户端为同目录的 `noti-android`：SSE 前台服务（`remoteMessaging`）、本地收件箱、焦点通知/任务岛、桌面小组件、卡片渲染与 WorkManager 兜底。

## 文件与消息投递（对接 QQ）

**接收入口**（多种形态，统一持久化后转换发送）：

| 入口 | 用法 | 适用 |
|---|---|---|
| 内联文件 | `/n/{route}` body 带 `file.b64`（请求体 ≤16MB） | 常规小文件 |
| 分片收件 | `/u/init` → `/u/{id}/part/{i}` → `/u/{id}/complete`，再 `file.ref` 引用发送 | 大文件（≤190MB） |
| multipart | `/n/{route}` 或 `/f/{src}` 以 `multipart/form-data` 传文件+字段 | curl -F / 现成工具 |
| 裸二进制 | `POST /f/{src}?name=a.zip&mime=...`，body 为原始字节；`&send=1&title=...` 直接构造成通知发送 | 脚本直传 |
| URL 代下载 | `file.url` 填 http(s) 地址，网关代下载后转存发送 | 对端只有下载链接 |

**发送到 QQ**：任意入口的文件统一转换成官方机器人可接受的通道——≤5MB 先走 sgroup `/files` 直传，失败自动降级 `upload_prepare → PUT 分片 → part_finish → /files 合并`（image/video/audio/file 全覆盖，`msg_type=7` 富媒体）。消息类型支持 `msg_type 0/2/3/4/7`：文本、markdown+keyboard 按钮卡、模板 markdown、ark、`raw_qq` 原始载荷透传。端点细节见 `接入文档.md` §2.6。

## 返回码含义

| 码 | 含义 |
|---|---|
| `202` | **已入队**。注意：这只代表"记下来了"，不代表平台已收到 |
| `200` | 同步模式（`wait=1`）拿到了各 target 的真实回执，看 `ok` 和 `results` |
| `401` | token 缺失/错误 |
| `403` | 来源 IP 不在白名单 |
| `404` | 没有路由匹配到（检查 `routes` 是否漏了 `source: "*"` 兜底） |
| `429` | 该来源超过 `per_source_per_minute` |

## 投递语义

**默认异步**：入队先落 SQLite 再返回 202，进程崩溃/重启不丢；后台 worker 按 target 独立消费、指数退避重试（默认最多 5 次），不可重试的错误直接进死信。

| 平台返回 | 判定 | 行为 |
|---|---|---|
| HTTP 429 / 5xx / 网络异常 | 可重试 | 退避重试 |
| QQ `code=100001`（频控） | 可重试 | 退避重试 |
| QQ `code=100007/100016/10004` | 不可重试 | 直接死信 |
| QQ HTTP 200 但 `code != 0` | 按 code 判定 | 同上 |
| 通用 webhook `code/errcode != 0` | 按业务码判定 | 同上 |

`?wait=1` 的同步路径在超时时（默认 5s，`dispatch.sync_timeout`）仍返回已知的部分结果。

## 配置

见 `config.example.yaml`。要点：

- `routes` **按顺序匹配，第一条命中即生效**，务必把 `source: "*"` 放最后兜底。
- `source` 来自 **`X-Source` 头**（不是 body），配合共享 Token 用；不可信的调用方不要给它伪造 source 的机会，或用不同 Token 区分。
- `dedup` 按 `(source, level, title)` 在窗口内只发一次。**QQ 配额下这不是优化项而是必需项**。
- `limits.per_target_per_minute` 建议不超过 QQ 侧配额（未认证群 30/min）。
- 每个 target 可单独 `rate_per_minute` 覆盖。

## 观测

| 接口 | 说明 |
|---|---|
| `GET /_health` | 各 target 连通性（**免鉴权**） |
| `GET /_stats?token=` | 计数器 + 队列积压 + WS 连接状态 |
| `GET /_receipt/{event_id}?token=` | 单条通知各 target 的投递回执 |
| `GET /_failures?token=` | 死信列表（排查"到底丢没丢"） |

`/_stats` 返回的 `targets.<id>.connections` 会显示每条出站 WS 的 `state` / `sent` / `uptime_s`，可以确认连接池是否真的活着。

## 关于出站 WebSocket

`type: ws` 的 target 支持**同时维持多条连接**（`pool: N`），round-robin 分配，每条连接有独立的：

- 重连循环（指数退避 + jitter，多连接不会同时重连造成惊群）
- 应用层心跳（`ping_payload`，如 OneBot 可填 `{"action":"ping"}`）
- ack 等待（`ack_timeout`，用 `echo` 或 `status/retcode` 匹配回执）

**但先问一句：那条 WS 有人回话吗？** 如果只是"连上只管发"（你现在散落各处的就是这种），建议直接换成 `type: webhook` 或 QQ 原生 HTTP——更快、更稳、不用管心跳和重连。WS 唯一不可替代的价值是双向。

## 私聊消息归档（chatdownload）

对标 nonebot_plugin_chatdownload。**本插件是纯订阅者**：WS 长连接由 `qqws` 插件独占，
chatdownload 订阅框架的事件结算钩子（`ctx.event_settled`，同一份 access_token 缓存），实时落盘：

| 产出 | 说明 |
|---|---|
| `quest/chat.txt` | 归档文本，一行一条（原始行，不分类、不滚动） |
| `quest/media/` | 图片/文件/视频即时下载到同一子目录（附件 URL 是临时 rkey，过期即失效，必须马上下载） |
| `quest/events.jsonl` | 归档消息的原始事件流水（append-only），**先落盘后下载**——附件下载失败也不丢消息本体 |
| `quest/error.jsonl` | 下载失败记录（不重试，人工复查） |

- **筛选（`skip_handled`，默认开启）**：只归档没有被其他插件接管/响应的内容。框架在单次事件分发中通过 `ctx.claim_event(event, plugin)` 记录认领者：命中的指令（`command:<名称>`，即使处理器选择不回复）、进行中的多轮会话（`session`）、AI 触发词（`ai`）以及已成功投递的回复（`reply`）。分发结束后 `ctx.event_settled` 钩子拿到认领集合，非空则跳过归档；`skip_handled: false` 恢复旧行为（全部归档）。`/_stats` 的 `chatdownload` 段同时给出 `received` / `archived` / `skipped`。
- 配置见 `config.example.yaml` 的 `chatdownload` 一节；白名单 `target_users` 填 **user_openid**（不是 QQ 号），空 = 归档全部单聊。
- 归档器本身不回消息；白名单用户的消息先经过框架分发（指令、会话、AI 等），无人接管时才归档。
- 归档器随 app 启停，状态见 `/_health` 与 `/_stats` 的 `chatdownload` 段；连接状态在 `qqws` 段（state/session/received/uptime）。

**硬限制（QQ 开放平台无对应 API）**：没有历史消息补抓——离线/重启期间消息永久丢失；没有合并转发展开（`get_forward_msg` 等价物不存在）。

## 每日新闻（dailynews 插件）

按 cron 抓取固定 RSS/Atom 源，去重后推送 QQ。默认**不调用模型**，只做抓取与去重。

- **调度**：`schedule` 为 5 段 cron，固定按东八区解释（与提醒一致），由框架 `Scheduler` 触发；非法表达式在启动时即报错且不注册任务。
- **来源**：`sources` 为 RSS/Atom URL 清单，仅接受 `http(s)`；单个源上限 2MB，超时/解析失败只跳过该源，不影响其他源。
- **去重**：按链接优先（其次 guid、标题）识别，状态写入 `data_dir/seen.json`（原子替换，保留 30 天）；**投递成功后**才标记，发送失败下一轮自动重试。
- **新鲜度与数量**：丢弃超过 `max_age_hours` 的条目（没有发布时间的不丢），按发布时间倒序取 `max_items` 条。
- **推送**：构造 `Notification(source=dailynews.source)` 交给 `Dispatcher.submit`，由 `routes` 决定发到哪些 QQ 目标；没配对应路由时会投递失败并在日志里说明。
- **可选摘要**：`summary: true` 时复用网关已配置的 AI 客户端生成 3–5 句中文摘要；未配置模型或调用失败时自动回退为标题列表。
- **观测**：`/_health` 与 `/_stats` 的 `dailynews` 段（`last_run` / `last_count` / `last_error` / `sent` / `tracked`）。

```yaml
plugins: ["qqws", "chatdownload", "reminders", "agents", "dailynews"]
dailynews:
  enabled: true
  schedule: "0 8 * * *"       # 每天 08:00（东八区）
  sources: ["https://example.com/feed.xml"]
  source: news               # routes 里给 news 配目标
  max_items: 8
  max_age_hours: 48
  summary: false             # true 才会调用模型
  data_dir: "dailynews"
```

## 插件机制

功能按插件组织在 `noti_gateway/plugins/`（一个功能一个模块，`_` 开头为内部助手），
**连接与业务分层**（机制借鉴 NoneBot / Koishi / AstrBot；连接、路由和调度不依赖 AI，AI 聊天为可选插件）：

- **`qqws`** 独占 QQ 官方 WS 长连接（一个 appid 只有一条事件流，必须收口）：
  连接/心跳/重连/Resume，收到 dispatch 事件后广播给 `ctx.event_listeners`
  （C2C/群@消息与按钮回调同时经 hub 以 `qq_event` 广播给 SSE 订阅者，按钮回调的
  PUT /interactions 回应由网关自动完成），并登记 msg_id 供**被动回复**；
- **其他插件都是纯消费者**：chatdownload 在事件结算后归档（只保存未被其他插件接管的内容）；
  reminders 等用 **声明式指令**做交互——彼此互不感知、可插拔；
- **声明式指令（学 Koishi）**：`ctx.command("提醒", hint="<时间> <内容>",
  usage=_HELP, handler=fn, aliases=("别名",))`——按「前缀后第一个词」匹配，别名不重复出现在帮助总览，回复由框架统一发送；
  `#<指令> 帮助` 或空参数自动回 usage；**`#帮助` 总览由框架按已注册指令自动生成**，
  帮助文本只写一份；priority 控制同名冲突；
- **通知中间件（学 AstrBot pipeline）**：`ctx.notification_middleware` 在 submit 入队前
  依次改写/丢弃通知（agents 插件：静默时段、per-source 模板、来源统计）；
- **多轮会话（学 NoneBot got）**：`ctx.sessions.open(openid, handler)`——指令开启会话后，
  用户下一条消息（**无需前缀**）交给会话处理器，返回 `Pending("下一个问题")` 继续追问，
  「算了/取消」退出，5 分钟超时失效；
- **定时任务服务（学 NoneBot APScheduler）**：`ctx.schedule(name, fn, cron=... 或 interval=...)`，
  框架统一调度，插件不自己开循环；
- **被动回复（QQ 平台机制）**：收到用户消息后 4 分钟内的回复自动带 `msg_id/msg_seq`
  （同一条消息最多 5 条），**不占主动消息配额**；超窗自动降级主动消息；
- **事件结算与认领（chatdownload 用）**：监听者在处理事件时可用
  `ctx.claim_event(event, "名称")` 声明已接管；一次分发结束时 `ctx.event_settled`
  钩子收到 `(事件类型, 事件, 认领集合)`，chatdownload 只归档认领集合为空的消息；
- 插件元信息：模块暴露 `META = PluginMeta(name, desc, version)`，`#插件` 指令与
  `/_stats` 的 `plugins` 段展示；框架自带 `#状态`（运行摘要）与 `#插件` 指令；
- 插件不直连 QQ 发送 API：一律走 `Dispatcher.submit` 进持久化队列，复用路由/限流/重试/回执；
- 启用清单 `config.yaml` 的 `plugins`，缺省 `["qqws", "chatdownload", "reminders", "agents"]`
  （顺序即插件加载顺序；归档在事件结算后执行，webchat 面板为可选加载）。

## Agent 通知卡片（agents 插件）

`agents` 在网关入队前处理 `zcode / opencode / dsh / workbuddy` 的通知。开启卡片后，任务完成及其他通知的标题、正文、字段和来源时间会组成 QQ Markdown；客户端插件无需修改。自带 Markdown、Ark、`raw_qq` 或富媒体的通知保留原载荷。

```yaml
# config.yaml：保留 plugins 原有项，确保其中包含 agents
agents:
  enabled: true
  sources: [zcode, opencode, dsh, workbuddy]
  quiet_hours: ""            # 如需静默，可填东八区 "23:00-07:30"
  quiet_levels: [info]
  templates: {}
  md_card: true
  md_card_sources: []         # 空 = 同 sources；自定义来源需同时加入 sources
```

卡片最多 3000 个字符。QQ 以 HTTP 400 拒绝 Markdown、键盘或模板格式时，发送侧尝试一次纯文本降级；主动消息权限等无关错误仍按原错误处理。`/_stats` 的 `agents` 段保留来源计数。

## 统一 Web 入口（Gate）

启用现有 `webchat` 插件后，访问 `http://<host>:10086/gate/`。Gate 复用 WebChat 的 TOTP 密钥、会话签名、同源检查和登录限速；登录一次后，可在以下页面之间切换：

| 页面 | 功能 |
|---|---|
| `/gate/` | 网关状态、投递队列、来源统计及功能入口 |
| `/gate/webchat` | 现有完整 WebChat：实时消息、历史、头像和媒体、手动发送 |
| `/gate/reminders` | 创建提醒、按状态查看、取消活动提醒；统一使用 Asia/Shanghai 时区 |
| `/gate/ai` | AI 会话与历史、角色预设、会话覆盖、供应商和全局参数配置 |

总览、提醒、AI、WebChat 及旧 `/webchat/` 入口在同源、同一标签页中共用一份 `sessionStorage` 会话；切换页面、刷新和前进后退无须重复输入 TOTP。每次恢复先向服务端验证，单次会话按令牌签发时间计算，最长 3 小时且活动不续期。显式退出、过期或收到 401 时清除标签页会话。HTTP 使用 `X-Webchat-Token`，浏览器 WebSocket 使用子协议传递令牌；私有图片通过带认证头的请求加载。Cookie、localStorage 和 URL 不保存浏览器登录凭据，API Key 也不写入会话存储。存储被浏览器禁用时退回当前文档内存，刷新需重新验证。提醒 HTTP/HMAC API 保留原样。

输入满 6 位动态码后自动校验一次：正确则登录，错误时保留输入、不显示错误；点击按钮或按 Enter 时按普通流程显示错误与限流提示。两种方式共用服务端验证和防爆破限制；输入变化后忽略此前未完成校验的结果。

关闭标签页或浏览器后，普通新开页面需重新验证。浏览器“恢复关闭的标签页”“复制标签页”或“恢复上次会话”可能复制或恢复 `sessionStorage`，三小时内仍可能保留登录；普通网页无法可靠区分这些恢复与刷新。因此不能承诺所有浏览器恢复模式都在关闭后强制重验，需要立即结束会话时应先点击“退出登录”。

AI 页面使用独立于 QQ 用户的网页会话，网页提问的回答只显示在网页。供应商或模型未配置、AI 未启用时，页面仍可管理会话和配置，但不能发送模型请求。API Key 只接受写入，配置查询只显示是否已设置；界面中留空表示保留，显式勾选清除才删除。配置保存会持久化到实际服务配置文件并保留其他配置和 QQ 用户准入名单。角色预设和会话覆盖遵循全局 → 预设 → 会话的优先级；搜索能力仍取决于供应商及其有效参数。

AI 页面采用参考 [DeepSeek chat-demo](https://github.com/deepseek-ai/chat-demo) 的侧栏、居中对话和底部输入区，并复用其他管理页的深色配色。输入区的模型菜单可按名称搜索，按供应商分组；切换只改变当前会话的供应商和模型，保留其余参数覆盖。设置参考 DSH 的分页组织为“模型、通用、联网与角色、当前会话”，使用原生 HTML、CSS、JavaScript，不加载前端框架、远程资源，不后台轮询或自动探测模型。

![AI 聊天页：逐条消息时间与发言人/时间段筛选（截图使用合成消息，文本已模糊）](docs/screenshots/ai-chat.png)

“模型”页可新增、编辑和删除 OpenAI Chat Completions 兼容供应商，维护模型 ID、显示名称和顺序，并选择新会话默认模型。原配置自动作为“现有连接”使用，无需重新填写端点和 Key；密钥留空保留，明确勾选清除才删除，关闭设置清除未保存的密钥草稿。新会话保存当时的默认供应商和模型，已有会话不会随默认值切换。删除供应商或移除模型后，仍引用它的会话会提示重新选择并阻止发送，不自动改用其他连接。网页默认模型与 QQ 的原有默认配置分别维护，设置保存本身不调用供应商。接入协议写在供应商的 `protocol` 字段，可选 `chat`（Chat Completions，`/chat/completions`）、`response`（OpenAI Responses，`/responses`）和 `oc-response`（Responses 加 OpenCode 请求头）；历史省略时默认 `chat`，未知值会标记为未配置，需重新选择后保存。

`oc-response` 使用普通 OpenCode provider 分支的四个会话头 `x-session-affinity`、`X-Session-Id`、`originator: opencode`、`session_id`，以及 `User-Agent: opencode/2.5.1 (OS release; arch)`；会话值由网关生成稳定的匿名标识。头部依据 [OpenCode request.ts](https://github.com/anomalyco/opencode/blob/846d548154390433f9a5b63d6ca12dac64fcc55b/packages/opencode/src/session/llm/request.ts) 和 [OpenAI hook](https://github.com/anomalyco/opencode/blob/51e310c9/packages/opencode/src/plugin/codex.ts) 的官方源码，不包含 Zen 专用 `x-opencode-*` 头。DeepSeek `_deepseek_web` 的显式 `server`/`api` 模式仅用于 `chat`；Responses 协议使用供应商原生工具字段（通过 `extra_body`）而不自动转换。

发送按钮旁的“深度思考”“联网搜索”仅控制本轮请求，不改全局或会话默认值；新打开会话时搜索开关按生效配置初始化。用户消息立即显示，回答、供应商返回的思考内容和实际观测到的工具事件逐步更新；停止、连接中断或失败会标记本轮未保存，可原位重试。Enter 发送、Shift+Enter 换行，也保留 Ctrl+Enter。手机端侧栏可收起。

网页使用带 TOTP 认证的 `POST /gate/api/ai/sessions/{sid}/stream` 事件流。成功结束后，问答与思考、工具元数据一起保存；旧历史与 QQ 的非流式接口保持兼容，元数据不进入后续模型上下文。思考耗时表示从首次收到思考内容到首次收到回答或请求结束的观测时间；供应商未返回思考或工具信息时不推测展示。搜索开关需要先配置供应商支持的搜索参数；思考开关通过兼容的 `thinking.type` 扩展传递，具体支持取决于供应商和模型。浏览器只请求本网关，不直接连接供应商或保存 API Key。

## 网页消息面板（webchat 插件）

网页版 QQ 风格消息面板（迁移自 bison2 的 nonebot_plugin_webchat）：

![WebChat 消息面板：bot 消息居左、好友消息居右，带完整时间与发言人/时间段筛选（截图使用合成消息，文本已模糊）](docs/screenshots/webchat-panel.png)

手机端（390×844）：

![WebChat 手机端会话视图（合成消息，文本已模糊）](docs/screenshots/webchat-mobile.png)

- **实时查看** bot 收发的全部单聊消息：进站挂 `qqws` 事件广播，出站经
  `targets.register_send_observer` 记录全部 QQ 投递（告警/提醒/面板手动发送都能看到）；
  WebSocket 实时推送，每会话内存保留最近 N 条，jsonl 落盘重启恢复；
- **手动发送**：面板以 bot 身份发文本/图片/文件；被动回复自动带 `msg_id/msg_seq`
  （不占主动配额，窗口外自动降级主动）；媒体复用 targets 分块上传通道；
- **用户资料**：按需调用 QQ `GET /v2/users/{user_openid}/info`，展示官方昵称、头像和主动消息权限；本地备注优先于官方昵称。成功结果缓存 6 小时，失败短暂缓存，并合并同一用户的并发拉取；登录后可调用 `GET /webchat/api/user_info?openid=<user_openid>`；
- **Markdown 展示**：消息面板识别出站卡片的标题、引用、列表、代码等常用格式，并转义 HTML 内容；头像使用既有图片代理；
- **图片代理**：消息内 QQ CDN 图由服务端无 Referer 回源中转，不受 rkey 时效与防盗链影响；
- **安全**：TOTP 动态码登录签发 HMAC 会话令牌（重启不失效）、同源校验挡 CSRF、
  登录限速防爆破、图片域名白名单防 SSRF。

访问 `http://<host>:<port>/webchat/`，用验证器 App 的 TOTP 动态码登录。
`webchat.totp_secret` 留空时自动生成并持久到 `webchat/webchat_totp_secret.txt`（启动日志打印一次）；
面板数据目录 `webchat/`（messages.jsonl + 密钥文件）**已列入 .gitignore，不入库**。

```yaml
# config.yaml：plugins 清单加 "webchat"，再加如下段落
webchat:
  enabled: true
  totp_secret: ""          # 留空自动生成（绑定验证器用）
  session_days: 7          # 兼容旧配置；实际强制上限 3 小时，同标签页刷新免验证
  max_per_chat: 300        # 每会话内存保留条数
  persist: true            # jsonl 落盘
  data_dir: "webchat"      # 落盘目录（相对运行目录）
```

限制：仅单聊（qqws 当前只订阅 C2C）；图片+说明文字拆成「图+文」两条消息；视频/音频按文件发送。

## AI 聊天（ai 插件，可选）

仅 QQ 单聊里以 `AI` 或 `ai` 开头的消息触发；也支持 `#AI`、`#ai`（`/`、`@`、`＠` 前缀等价）及 `AI你好`、`#AI你好`。普通消息、`airplane`、`AI2` 不触发。AI 不接管之后的普通消息，每次提问都需带触发词。

先在 `config.yaml` 保留 `plugins` 现有项并追加 `ai`，配置接口和自己的 `user_openid`，再将 `enabled` 改为 `true`。空白准入名单表示没有 QQ 用户可用；供应商配置也可在 TOTP 登录后的 `/gate/ai` 页面维护，不通过 QQ 聊天命令修改。网页配置不会改变 QQ 准入名单。

```yaml
ai:
  enabled: false
  api_base: "https://api.example.com/v1"  # OpenAI 兼容根地址，也可填完整 /chat/completions
  api_key: "REPLACE_WITH_YOUR_API_KEY"    # 本地无鉴权接口可留空
  model: "REPLACE_WITH_YOUR_MODEL"
  system: "你是一个简洁、准确、友好的中文助手。"
  temperature: 0.7
  # top_p: 0.9
  # max_tokens: 4096
  timeout: 90
  hint_seconds: 12
  history_turns: 12                     # 最近消息条数，用户与助手合计
  allow_openids: ["REPLACE_WITH_YOUR_USER_OPENID"]
  presets:
    写作:
      desc: "润色与改写"
      system: "你是中文写作编辑，保留原意并改善表达。"
      temperature: 0.6
      search: false
  search_body: {}                       # 按所用供应商填写其原生搜索参数
```

| 指令 | 作用 |
|---|---|
| `AI <问题>` | 在当前会话提问；首次使用自动创建默认会话 |
| `AI 新会话 [名字]` / `AI 会话 [关键词]` | 新建并切换；列出会话，`*` 标记当前会话 |
| `AI 切换 <名字或序号>` | 切换会话，各自保存历史与配置 |
| `AI 重命名 <新名字>` | 重命名当前会话；也支持 `AI 重命名 <旧名字> <新名字>` |
| `AI 删除 <名字或序号>` / `AI 清空` | 删除指定会话；清空当前消息并保留配置。至少保留一个会话 |
| `AI 预设 [名字]` | 查看或切换预设；内置通用、翻译、代码、总结，YAML 可覆盖或新增 |
| `AI 预设 重置` | 取消预设，使用全局默认值；保留会话覆盖 |
| `AI 配置` | 查看当前会话的生效配置，不展示 API 密钥 |
| `AI 配置 温度 0.6` / `AI 配置 设定 <提示词>` | 修改模型、温度、`top_p`、`max_tokens`、设定、联网或上下文条数 |
| `AI 配置 温度 默认` / `AI 配置 重置` | 移除单项覆盖；移除当前会话全部覆盖 |
| `AI 模型 [名称]` / `AI 联网 [开或关]` | 查看或修改当前模型及联网开关 |
| `AI 帮助` | 查看完整用法 |

配置优先级为全局默认 → 会话预设 → 会话覆盖。切换预设保留历史和已设的会话覆盖；需要新话题时新建会话，需要采用预设全部参数时先执行 `AI 配置 重置`。会话、消息和覆盖配置存于网关 SQLite，重启后保留；会话名为 1–20 个字符，不能含空格或为纯数字。

`config.example.yaml` 提供可复制的通用、翻译、代码、总结四种本地角色预设，默认关闭联网；采样值是本地选择，不是官方 demo 默认。配置预设库不会自动选中预设：新会话使用全局设定，需要时执行 `AI 预设 翻译`。供应商、模型与凭据配置完成前保持 `ai.enabled: false` 和个人准入名单。

已参考 [DeepSeek 官方聊天 demo](https://github.com/deepseek-ai/chat-demo/tree/cdf9617c5f265d58e0e1805635b2c10a3d41284d)：该版本以固定身份提示词及思考、搜索开关组织会话，没有上述命名角色预设库。它使用 Anthropic 兼容 Messages 请求；本网关仍使用 OpenAI 兼容 Chat Completions。不要把 demo 的身份声明、模型名、流式开关和供应商扩展参数直接复制到通用预设；当前配置也不代表已启用其搜索、网页阅读或引用展示。

**联网搜索与网页抓取**参考 [DeepSeek Search API](https://api-docs.deepseek.com/zh-cn/guides/search/) 和 [服务端网页工具](https://api-docs.deepseek.com/zh-cn/guides/web_tools/)。`ai.search` 设置全局默认值；预设和会话的 `search` 可覆盖，关闭时不附加工具。通用供应商继续将 `search_body` 并入单次请求。

DeepSeek 显式配置示例（沿用原有端点和 Key，原生工具使用文档支持的模型）：

```yaml
ai:
  model: deepseek-flash
  search: true
  search_body:
    _deepseek_web:
      mode: server  # 原生工具；由模型判断何时搜索/阅读
      search: true
      read_url: true
      count: 3
```

`server` 模式启用 `deepseek_web_search` 与 `deepseek_read_url`，使用响应中的引用生成来源链接，不可与 `web_search_options` 混用。供应商/模型须支持这些工具。显式 `api` 模式使用同一鉴权调用 `/v1/tools/search` 或 `/v1/tools/fetch`：提问有公开 URL 时最多抓取两页，否则检索一次，再请求模型整理；失败不自动切换或追加付费调用。检索结果作为不可信参考材料，来源只保留 HTTP(S) 地址。

模型请求在后台执行，同一用户同时只处理一个问题；超时会提示，较慢时先发送思考提示。回答经调度器持久化队列发送为 Markdown，平台格式不支持时自动降级纯文本；长回答分片并补齐代码围栏。入队成功不等于 QQ 已送达，可通过网关回执排查。模型调用次数、失败次数和在飞数可在 `/_stats` 的 `ai` 段查看。

## 定时提醒（reminders 插件）

一次性 / 每天 / 每周（多天）/ 工作日 / 周末 / 每月 / 每年 / 间隔 / cron 提醒，可在 **`/gate/reminders` 页面、手机 QQ 指令或 HTTP API** 中创建。时间统一为 **Asia/Shanghai（UTC+8，北京时间）**，不受设备或服务器系统时区影响。

Gate 的“什么时候”与 HTTP `when` 字段只填时间表达式（最多 120 字符），标题、内容分别填写；不带 `#提醒` 或正文。页面表单旁的“支持的时间格式与重复规则”可展开查看下表及边界说明。

| 类型 | 可直接填写的时间表达式 | 解释 |
|---|---|---|
| 相对时长 | `30分钟后`、`半小时后`、`10s`、`5m`、`2h`、`3d`、`in 5min` | 从创建时刻起计算；支持整数秒、分、小时、天，可省略“后”；复合时长请换成单一单位，如 `90分钟后` |
| 一次性时刻 | `18:00`、`9点15`、`9点15分`、`9点半`、`九点十五`、`二十一点半` | 今天未过用今天，已过（含恰好当前时刻）用明天；小时 0–23，分钟 0–59 |
| 时段词 | `凌晨2点`、`早上7点`、`上午9:00`、`中午1点`、`下午3点`、`晚上8点半` | 支持凌晨／清晨／早上／早晨／上午／中午／午后／下午／傍晚／黄昏／晚上／夜里／夜晚／深夜／半夜／午夜；中午 1 点为 13:00，下午 3 点为 15:00。24 小时制直接写 `15:00`，不要写“下午15点” |
| 相对日期 | `今天 18:00`、`今晚 20:00`、`明天 09:00`、`后天 09:00`、`大后天 10:00` | 分别为今天及之后 1／2／3 天；明确“今天／今晚”且时刻已过会报错 |
| 一次性星期 | `周三 09:00`、`星期五 18:00`、`下周一 09:00`、`下下周三 10:00` | 裸星期取下一次对应星期，今天未过也算今天；“下周／下下周”按自然周指定日期，不表示重复 |
| 数字日期 | `2027-01-15 09:00`、`2027-01-15 09:00:30`、`11-20 09:00` | 完整日期可带秒，短日期为当年；日期与时刻间须留空格 |
| 中文日期 | `2027年1月15日 9点`、`27年1月15号 9点`、`11月20日 9点` | 年、月、日使用阿拉伯数字；“日／号”均可；两位年份按 20xx 年，省略年份按当年 |
| 紧凑日期 | `20270115 9点`、`270115 9点`、`1120 9点` | 依次为 YYYYMMDD／YYMMDD／MMDD，后用空格接时刻；两位年为 20xx 年，无年为当年 |
| 每天 | `每天 09:00`、`每日 9点`、`每天 下午3点` | 每日指定时刻重复 |
| 每周／周末 | `每周一三五 10:00`、`每周一至周五 09:00`、`每周六、日 10:00`、`周末 10:00` | 星期可用一至六、日／天或 1–7；列表也可用顿号、逗号、和、斜线，范围可用“至／到”；“周末／每周末”固定周六、周日 |
| 工作日 | `工作日 09:00` | 节假日感知的工作日规则；首次时间、补班与数据缺失的边界见下文 |
| 每月 | `每月1号 09:00`、`每月1、15号 09:00`、`每月最后一天 09:00`、`每月末 09:00` | 日期为 1–31 或月末；`每月 09:00` 为每月 1 号；没有指定日期的月份会跳过，不自动改为月末 |
| 每年 | `每年11月20日 09:00`、`每年2月29日 09:00` | 指定月日重复；2 月 29 日仅在闰年触发，不存在的日期报错 |
| 分钟／小时重复 | `每分钟`、`每15分钟`、`每30分钟`、`每半小时`、`每小时`、`每小时30分`、`每小时第15分`、`每隔2小时`、`每两小时` | 分钟数需整除 60；小时数 1–23；按日历对齐，不从创建时刻开始倒计时 |
| 按天／月重复 | `每3天 09:00`、`每2个月 9点`、`每半个月 9点`、`每半年 9点` | 天数 1–31，月数 1–12，须指定时刻；天从每月 1 号起，月从 1 月的 1 号起；半个月为每月 1、15 号，半年为 1、7 月的 1 号 |
| 自定义 cron | `0 9 * * *`、`cron 0 9 L * *`、`0 9 1 1,4,7,10 *` | 五段“分 时 日 月 周”；依次为每天、每月最后一天、每季度首月 1 号的 09:00；开头 `cron ` 可省略 |

QQ 指令在时间前加 `#提醒`（前缀 `/`、`@`、`＠` 等价），后接事项内容：

```text
#提醒 30分钟后 喝水
#提醒 明天 09:00 交报告
#提醒 每周一三五 10:00 站会
#提醒 0 9 1 1,4,7,10 * 季度对账
#提醒 列表 ｜ #提醒 取消 12 ｜ #提醒 帮助
```

`#帮助`（help/? 同义）是**框架级指令总览**，由框架按已注册指令自动生成（含框架自带的 `#状态`/`#插件`）；`#<指令名> 帮助` 或空参数回该指令的用法详情。

每条命令都会收到确认回复（含解析出的规则与下次触发时间，看一眼即可发现理解偏差）。

HTTP API（HMAC 鉴权同其它端点）：

```bash
POST   /schedule          {"title": "...", "body": "...", "when": "每天 09:00"}
                          when 语法同 QQ 命令；也可用 "at": ISO8601/epoch 或 "cron": "0 9 * * *"
GET    /schedule?state=active    列表（state: active|done|cancelled|missed|all）
DELETE /schedule/{id}            取消
```

**日期顺延与过去时刻**：裸时刻当天已过会用明天；裸星期当天已过会用下周。明确日期（含无年份的短日期、中文日期、紧凑日期）保持所写日期，不自动推到下一年。日期必须带时刻；`1115` 会按 11 月 15 日提示补时刻，想写时刻请用 `11:15`。“下周”必须带具体星期，不支持“下周末”。`晚上12点` 按 00:00 解析，不隐含加一天，跨日请写 `明天 00:00`。

过去的绝对时刻仍可被创建：在 `reminders.grace_seconds` 补发窗口内可能立即补发，超窗的一次性提醒转为 `missed`（已错过），重复提醒跳过错过次数再算下一次。裸时刻只支持时、分；完整 `YYYY-MM-DD HH:MM:SS` 可带秒。斜线日期、ISO 的 `T`／`Z`／时区偏移和 epoch 不属于页面／`when` 语法；ISO 8601 或 epoch 秒需通过 HTTP `/schedule` 的 `at` 字段提交，无时区的 `at` 按北京时间。

**重复规则与 cron**：所有重复表达式最终按日历对齐。`每15分钟` 在每小时的 00／15／30／45 分，`每隔2小时` 从每日 00:00 起；`每3天 09:00` 是每月 1／4／7／… 号，跨月重新从 1 号起，并非从设置时间开始每隔 72 小时。`每2个月 9点` 从 1 月的 1 号起，`每半个月` 为每月 1、15 号，`每半年` 为 1、7 月的 1 号。小时步长不整除 24 时，跨日间隔也会缩短。分钟重复须整除 60；秒级重复、每 45 分钟、每 2 周、每 2 年不支持。季度提醒请使用实际可创建的五段 `0 9 1 1,4,7,10 *`，当前自然语言“每季度”不能创建有效规则。

cron 仅支持五段，顺序和范围如下；重复提醒总是计算严格晚于当前时刻的下一次：

| 分 | 时 | 日 | 月 | 周 |
|---|---|---|---|---|
| 0–59 | 0–23 | 1–31；`L` 为最后一天 | 1–12 | 0–7，1 为周一，0 和 7 均为周日 |

各段支持 `*`、单值、逗号列表、区间 `1-5`、步长 `*/15`／`9-17/2`／`5/10`；日字段的 `L` 可组合为 `1,L`。日和周同时受限取“或”（`0 9 13 * 1` 为每月 13 号或每周一 09:00）。每月 31 号会跳过不足 31 天的月份；每年 2 月 29 日只在闰年触发。不存在的日月组合或约 1,500 天内没有下一次匹配会被拒绝。不支持秒／年字段、月份英文名、`@daily`／`@reboot`、`?`／`W`／`#`、`L-3` 或 `L/2`。

**节假日感知**：`工作日` 后续日期按 `noti_gateway/data/holidays-<年份>.json`（holiday-cn 格式）推进，跳过放假日、纳入调休补班；周末补班的额外检查由 `reminders.holidays_enabled` 控制。缺少对应年份或日期安排时回退按周一至周五。**新建后的首次时间仍按周一至周五计算，可能落在法定假日，请核对页面列表的下次时间。** `每周一至周五` 和自定义 `0 9 * * 1-5` 始终仅按星期，不具有节假日调整，即使显示为“工作日”也不等同于 `工作日 09:00`。
`#节假日` 查看未来 7 天的休/班安排。每年官方发布次年安排后，从
[holiday-cn](https://github.com/NateScarlet/holiday-cn) 下载对应 json 放进 data/ 即可。

## 服务器看门狗（watchdog 插件）

周期采样 psutil（内存/交换/磁盘/CPU），**状态机去抖**后经 Dispatcher 投递告警与恢复通知
（复用路由/限流/静默——夜间告警可被 agents 静默拦截或按 level 放行）：

- 连续 `confirm` 次超标才告警（默认 3 次），连续 `recover_confirm` 次回落才报恢复（默认 5 次）；
- 内存告警附带占用 TOP N 进程现场；超阈值 10 个百分点以上升级为 error 级；
- `/_stats` 的 watchdog 段暴露当前读数与告警状态；`/stream` 可订阅 `&types=watchdog`。

```yaml
plugins: ["qqws", "chatdownload", "reminders", "agents", "watchdog"]
watchdog:
  enabled: true
  mem_pct: 85            # swap_pct / cpu_pct / disk_pct 同理
  disks: {"/data": 85}   # 额外挂载点（根分区走 disk_pct）
  check_interval: 60
  confirm: 3
  recover_confirm: 5
  proc_top: 5
```

依赖 psutil（requirements.txt 已含）。

投递语义：

- 到点经 `Dispatcher.submit` 进持久化队列，复用路由/限流/重试/回执；**崩溃最多重复一次、不丢提醒**（at-least-once）；
- 提醒是用户主动创建的离散事件，提交时绕过去重窗口（`dedup=False`）；
- **错过补发**：停机跨过触发点，重启后 `reminders.grace_seconds`（默认 900s）内补发并在正文注明原定时间；更久远的一次性提醒转 `missed`，重复提醒跳过错过的次数直接算下一次；
- 时间统一东八区，不依赖服务器系统时区；cron 为 5 段常用子集（`*/步长`、列表、区间、日与周「或」语义），由内置 120 行引擎解析，无新依赖；
- 事件进 SSE：`GET /stream?types=reminder` 可订阅 fired/missed/error。

## ZCode 钩子脚本（platform/zcode/）

本机 ZCode 钩子套件，全部只与网关对话（**零 QQ 直连**；密钥经环境变量注入，仓库副本为占位符）：

| 脚本 | 职责 |
|---|---|
| `qq-notify.sh` | 任务完成通知 / 权限确认卡（允许·拒绝回调按钮）/ 选择题远程代答（挂起等 QQ 应答） |
| `qq-bot-listener.py` | 常驻 SSE 监听（`/stream?types=qq_event`）：写按钮点击与消息文件供钩子轮询 |
| `qq-ask-once.py` | 一次性监听器：先等 SSE 就绪再发多题按钮卡（多选累加 / 自定义回答），收齐即退出 |
| `qq-send-file.sh` | 发文件：≤12MB 内联 b64，更大走 `/u/*` 分片，再经 `/n/zcode` 引用发送 |
| `qq-choice-parse.py` / `qq-choice-watch.py` | 选择题解析与双端并行监视（opt-in） |
| `hooks/` | 会话回合监视等 ZCode hook 机制脚本 |

接入协议、HMAC 签名速记与端点一览见 `接入文档.md`。

## 已知边界

- **单机单实例**设计。队列是本地 SQLite，多副本部署需要换 Redis。
- 关闭时会排空队列（`TimeoutStopSec` 要给够时间），但排空超时后未发完的会留在 SQLite 里，下次启动自动恢复。
- QQ **频道（子频道）** 场景官方要求机器人保持 WebSocket 在线。单聊收消息（chatdownload 归档）、群聊 @机器人 消息、按钮交互（INTERACTION 自动回应 + `qq_event` 广播）已接；频道消息仍未接。
- 鉴权为 HMAC 多密钥签名（`keys.conf` 实时生效）；来源 IP 白名单 `auth.ip_allow` 公网部署建议开启。

## 测试

```bash
python tests/selftest.py              # 全链路 25 项：鉴权/异步/同步/WS池/去重/路由/格式/回执
python tests/test_retry.py            # 重试与死信语义 9 项
python tests/test_connections.py      # 多客户端并发/心跳/批量/_wait/SSE 22 项
python tests/test_reminders.py        # 定时提醒 58 项：解析/cron/HTTP全链路/命令/错过补发
python tests/test_media.py            # 富媒体：内联/分片/双通道上传与降级
python tests/test_receive_variants.py # 接收形态 13 段：multipart/裸二进制/url 代下载/GBK 字段
python tests/test_qq_events.py        # qq_event：fake QQ WS → SSE 广播 + 交互自动回应
python tests/test_auth.py             # HMAC v1：canonical/防重放/多密钥
python tests/test_config_bots.py      # bots/targets 配置解析
python tests/test_dispatch_order.py   # 多 target 分发顺序与保序
python tests/test_agents.py           # Markdown 卡片/跳过特殊载荷/纯文本降级/出站观察
python tests/test_webchat.py          # 面板鉴权/用户资料缓存/头像代理/前端 Markdown 输出（有 Node 时检查）
python tests/test_ai.py               # 假模型接口：触发/白名单/多会话/预设/配置/联网参数/异常与分片
python -m pytest -q tests/test_chatdownload.py  # 归档筛选：只保存未被其他插件接管/响应的消息
python -m pytest -q tests/test_holidays.py tests/test_watchdog.py
```

全部自带 mock 服务，不需要真实 QQ 凭证、不需要联网。

## 各平台接入脚本（客户端侧，不入服务器部署）

把不同 Agent CLI/客户端接入本网关（QQ 官方机器人单聊通知 + 按钮卡片）的各平台适配实现。
统一行为：**纯文本/Markdown 推送优先经网关**（统一配额、落盘、重试），网关不可达自动回退直连 QQ；**带按钮的交互卡片始终直连**（需与 QQ 事件监听器闭环）。

## 目录

| 平台 | 文件 | 部署位置 | 说明 |
|---|---|---|---|
| **ZCode** | `zcode/qq-notify.sh` | `~/.zcode/qq-notify.sh` | Stop/PermissionRequest 钩子脚本：任务完成文本通知（走网关+直连兜底）、权限确认按钮卡片（直连，配合 QQ 事件 WebSocket 监听器等待点击） |
| | `zcode/hooks.example.json` | `~/.zcode/cli/config.json` 的 `hooks` 节 | 钩子注册模板。**command 必须用 bash.exe 绝对路径**（Windows 钩子运行器不解析裸命令） |
| **OpenCode** | `opencode/index.ts` | `~/.config/opencode/plugins/gate-notify/index.ts` | 插件本体：任务完成/出错/提问文本通知走网关，审批卡片直连 + WS 监听按钮回调执行审批 |
| | `opencode/config.example.jsonc` | `~/.config/opencode/gate-notify.jsonc` | 配置模板 |
| | `opencode/probe-openid.mjs` `send-test.mjs` `README.md` | 同插件目录 | 辅助：探测 openid / 发送测试 |
| **DSH** | `dsh/`（完整插件源码包） | 见 `dsh/README.md` | `dsh-notifier-gate`：在 dsh-notifier 基础上给 `qq-bot` 适配器加了网关模式（`gatewayUrl/gatewaySecret/gatewayKeyId/gatewaySource` 四个字段；旧 `gatewayToken` 通道已废弃），通道配置在 profile 的 `cordis.patch.yml` |
| **WorkBuddy** | `workbuddy/qq_notifier_mcp.py` `notify_qq.py` | 自选目录（MCP args 指向） | MCP 服务 `gate-notify`：notify_me / notify_me_markdown 走网关，notify_me_card（提问卡片+等待点击）直连 |
| | `workbuddy/mcp.example.json` | `~/.workbuddy/mcp.json` | MCP 注册模板，凭据全部走 env |

## 需要填写的值

- `<q.qq.com 开放平台 AppID / AppSecret>`：[q.qq.com](https://q.qq.com) → 机器人开发设置
- `<你的用户 openid>`：私聊机器人一次，从 `C2C_MESSAGE_CREATE` 事件里取（`opencode/probe-openid.mjs` 可辅助）
- 网关地址与鉴权（HMAC 密钥，`keys.conf` 的 `kind=hmac` 行）：本网关服务端的 `config.yaml` / `keys.conf`；模板中网关地址以 `<网关地址>` 占位，请按自己的部署填写
- ZCode 钩子的 `<bash.exe 绝对路径>`：Windows 下钩子运行器要求可执行文件绝对路径（如 Git Bash 的 `D:/Git/bin/bash.exe`）

## 品牌资源

图标是「枢纽 + 提示点」：中心向三个节点扇出，右上角一个未读点。noti-gateway 与 Android 收件端 noti-android 共用。

| 文件 | 用途 |
|---|---|
| `docs/brand/icon.svg` | 母版（108 画布，青绿渐变底） |
| `docs/brand/icon-foreground.svg`、`icon-monochrome.svg` | 透明底的前景层、单色层 |
| `docs/brand/icon-<size>.png` | 16 / 24 / 32 / 48 / 64 / 96 / 128 / 180 / 192 / 256 / 512 / 1024 |
| `docs/brand/favicon.ico` | 16 / 32 / 48 三合一 |

- Gate 页头部 logo、favicon、apple-touch-icon 用的是 `noti_gateway/plugins/gate/static/` 下的 `icon.svg`、`favicon.ico`、`apple-touch-icon.png`。
- Android 端的自适应图标（背景、前景、单色三层）和通知小图标用的是同一份路径数据，见 noti-android 的 `res/drawable/ic_launcher_*.xml` 与 `res/mipmap-anydpi-v26/`。

## 隐私约定

本目录所有文件均为模板/源码，**不含任何真实凭据、openid、服务器 IP 与本机用户路径**；真实配置文件（`config.yaml`、`gate-notify.jsonc`、`mcp.json`、ZCode `cli/config.json`）只存在于各机器本地。

> 目录统一在根目录 `noti_plugin/` 下：`noti_plugin/zcode`、`noti_plugin/dsh`、`noti_plugin/opencode`、`noti_plugin/workbuddy`。
