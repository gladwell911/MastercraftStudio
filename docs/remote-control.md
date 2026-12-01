# 双电脑远程身份配置

2026-10-26：日常台式机 default 已由用户重包，实体 RC 使用正式双来源编译配置并保数据覆盖安装；双方 notification-feed-v1 身份与日常数据库一致。旧的“RC 无 startup override”是 2026-10-19 版本状态，不能用于当前包。台式机继续使用既有 external/frp/Caddy 入口；笔记本未在本轮重部署。当前验收和限制见 [交接](handoff.md)。

## 当前认证与升级要求（2026-10-17）

新协议 broker 使用独立 mc/mobile 用户，手机以 mobile 为用户名、该机器原 token 为密码；不再使用旧 auth_token。身份、域名与 token 的持久化规则保持不变。电脑源码更新不代表运行中的 broker 已升级，必须在用户退出旧 MC 后重新打包启动，再核对认证、hello/readiness 与列表读取。手机私有编译参数也须与正式入口配套，不能只修改持久偏好。

2026-10-17 笔记本已从 CZ 临时测试切回正式 CX：用户重包后，直连、桥接和正式公网认证/PONG 指向同一 broker；实体手机恢复正式构建后连接及聊天列表通过，重开自动恢复。新版本真实模型问答、文件下载和长时稳定性仍未验收，详见 [交接](handoff.md)。

截至 2026-10-09，实体手机已分别通过公网连接台式机与笔记本 MC。机器身份固定：台式机 `default`，笔记本 `laptop`；每台配置自己的公开地址与固定 token，不能用地址或 token 作为聊天身份。

桌面 Alt+A 绑定按键时可见的聊天。手机清除由请求指定聊天，两端沿用 MC 的持久化清除操作、单调修订和已读代次。同一请求重放不会清掉后来接受的回合。手机先显示已同步的离线历史，连接后由当前来源的 MC 确认变化。跨端验收范围见 [当前交接](handoff.md#2026-11-23-聊天交互语音和退出)。

## MC 配置

2026-11-02 源码新增台式机旧 external 入口的启动迁移：当身份为 `default`、隧道模式为 `external`，且没有非空白的显式 DOMAIN/HOST/PORT 环境覆盖时，旧默认 `wss://rc.tingyou.cc/nats` 会迁移为 `wss://mc-desktop-test.tingyou.cc:8443/nats`。机器配置原子保存，app_state 沿现有保存流程同步，原 token 保留；文件公网来源为 `https://mc-desktop-test.tingyou.cc:8443`。笔记本、自定义域、显式环境地址及 cloudflared 模式不迁移。此逻辑只在新源码/新包启动时生效，不改变已运行实例；2026-11-02日常新入口及实体97MB完整下载已验证；稍后空白DOMAIN补丁部署仍待核实，速度瓶颈未知，见[交接](handoff.md)。

首次启动笔记本前，在其运行环境中设置：

```powershell
$env:REMOTE_CONTROL_PAIR_ID = 'laptop'
$env:REMOTE_CONTROL_DOMAIN = 'wss://your-laptop.example/nats'
$env:REMOTE_CONTROL_TOKEN = '<private-laptop-token>'
```

这些值只是配置示例。`CLAUDECODE_REMOTE_CONTROL_*` 同名变量仍兼容，`REMOTE_CONTROL_*` 优先。机器身份的优先级为显式 `PAIR_ID` 环境变量、计算机名、持久值、`default`：`emperorComputer` 自动识别为 `default`，`emperorLaptop` 自动识别为 `laptop`，名称忽略大小写和首尾空格；其他名称沿用持久身份或旧默认。`DOMAIN`跳过空白主变量、继续兼容别名，再沿用同身份持久值；`TOKEN`显式空值仍清除凭据。身份切换会丢弃另一身份的持久地址和 token，笔记本不会继承台式凭据；改名后若识别为新身份，需要单独配置该机器的地址和 token。配置保存到 `app_data_dir/remote_machine.json`，不要把该文件或真实 token 提交到 Git。

`DOMAIN` 可输入域名或 ws/wss/http/https/nats URL；HTTP 转为对应 WebSocket，WebSocket 路径规范为 `/nats`。传输主题、执行游标、已读事件、复制连接 URL 与公开文件 URL 均采用该机器配置。公开文件 base URL 使用其对应 HTTP(S) 来源。

## 三家 CLI 共享会话

PowerShell 入口及模型选择见 [MC 使用说明](../README.txt)。每台电脑使用自己的 CLI 版本、Windows 账号、认证和存储。RC 通过对应电脑的 NATS 连接访问该来源由 MC 创建的聊天。已有 MC 聊天与供应商终端关联后，可以同步该会话的历史并续聊。可继续的原生身份由提供方、存储来源和原生会话 ID 确定，主机与账号决定可访问的范围。

- AGY 由 MC 使用 Google ACP 启动。每台电脑记住最近一次通过校验的项目目录，后续新建可重新选择，恢复会话沿用原目录。供应商能力由运行电脑公布。若自动发现不到已安装的 CLI，可在该机配置 `MC_AGY_EXECUTABLE` 为可执行文件路径。由 MC 托管的 AGY 使用 Windows 当前账号访问文件，跳过工具审批，仍允许两端回复补充问题。
- 托管回合的执行步骤、工具输出、最终回复与可用控制按来源、聊天、会话和活动请求归属。审批和补充问题由当前有效请求接纳，支持的动作由各提供方决定。普通独立终端可以打开已关联的 MC 聊天并轮流续聊。实时控制由托管运行时提供，独立进程占用时等待其释放。
- Codex 与 Kimi 的应用改名写回受支持的原生会话。原生标题事件在在线时更新，外部改名也可在历史刷新时读回。AGY 的中文默认标题和应用手动标题用于 MC 与 RC 的显示，终端原生标题单独保留并回读。桌面新建 AGY 时，项目准备期间即可在问题框输入，聊天就绪后才能发送。
- 从应用历史移除会隐藏对应原生会话。永久删除通过单独的确认处理。Codex 与受支持的 Kimi 版本使用官方删除入口。AGY 1.5.17 和 1.5.18 由终端 F4 原生删除，再由 MC 在原账号与存储中按 ACP 查询能力核对同一会话。
- 已有历史在首次发现时只进入历史。观察到具有可信完成身份的新终答时，RC 按来源、原生回合及消息去重并保留点击归属。

## AGY 聊天信息与待发送设置

- MC 的 Alt+Y 或 RC 聊天的「更多 → 聊天信息」显示 AGY 的八行信息，包括当前上下文、会话累计、当前与累计缓存命中、四行账号额度。累计命中率按有完整统计的输入 token 加权，并显示覆盖回合数。缺分母时保留已知命中数和缺失原因。额度由当前连接电脑的 AGY 账号异步刷新。Codex 显示周额度，账号身份继续用于刷新相应额度。
- 执行中的 AGY 可以继续发送指令。MC 的 Alt+C 发送「好的，继续」。收到 ACP 的可靠确认后，追加按发送顺序显示，并播放一次桌面发送音。两端的执行页只显示中文公开过程和需处理的提示，CLI watch 仍可查相关工具步骤。明确成功的终答落库后才进入问答列表及完成通知链。
- MC 的 Alt+A 或 RC 的「更多 → 清除上下文」可中断 AGY 当前回合并清空上下文，保留聊天标题、项目目录和待发送设置。自动重发首问或下一次提问时才建立新原生会话。
- 在 MC 工具栏选择 Codex、AGY 或 Kimi Code 设置。电脑端保存每种工具的默认设置，两端新建聊天时按所选电脑继承。RC 可用「更多 → 工具设置」修改当前聊天，选项以当前电脑提供的目录为准。目录已退役的选项会按可用目录回退并提示；若旧 Codex 聊天首发还在读取目录，待提示后重试原草稿。

## 首问自动命名

无名 Codex、Kimi Code 和 AGY 聊天由运行该会话的 MC 请求豆包方舟生成首问标题。将有对应模型权限的 `ARK_API_KEY` 注入该电脑的 MC 启动进程。缺配置、鉴权失败、欠费和暂时故障会显示脱敏状态。确认配置或服务恢复后可再尝试。手动命名优先，自动标题保存后同步给 RC。真实方舟验收状态见 [当前交接](handoff.md#2026-12-01-agy-首发终答方舟标题与跨端附件)。

## RC 聊天附件

当前配套源码协商 `chat-attachments-v1` 后，RC 可仅发送文件，也可将文件和指令作为一轮提交到已选电脑的聊天。支持 Codex、Kimi Code 和 OpenRouter Claude 各自可读取的附件类型，以及 AGY 会话按 ACP 公布可接受的附件类型。MC 只解析当前协商来源、聊天及发送请求拥有的托管文件编号。RC 区分上传准备、HTTP 上传、文件确认和消息接收。回执不明时用同一发送 ID 重试，回执由 SQLite 记录。清空后失效的请求可在手机存到文件管理。从双方历史核对一轮已送达及附件原文。 [协议契约](remote-slim-protocol.md#chat-attachments)

兼容构建先升级 MC，再升级 RC。旧 MC 和外部 Copyparty 进程模式下，RC 提供本地文件管理去向。部署状态见 [交接](handoff.md)。

## 升级、换目录与私有配置

GitHub 只保存程序与示例，不包含实际机器 token、隧道凭据或手机私有构建 JSON。MC 身份保存在安装父目录的 `history/remote_machine.json`；当前 CX 为 `D:/code/cx/history/remote_machine.json`。原目录升级保留整个 history，用户先退出旧 MC，然后在源码目录执行：

```powershell
.\package_mc.ps1 -DistPath D:\code\cx
```

目标程序是 `D:/code/cx/mc`，DistPath 是其父目录。成功后默认自动启动一次。新目录不自动继承身份；搬迁原电脑安装时，安全迁移对应 history 和运行配置，确认环境变量没有覆盖它，且隧道 origin 指向新实例。只复制程序目录不等于迁移数据；新电脑应使用自身独立身份/地址/token，不能直接冒用另一台机器。

RC 以正式私有参数构建，再覆盖安装；打包方法和换手机边界见 [RC 配置文档](https://github.com/gladwell911/remoteControl/blob/master/docs/current/dual-computer-control.md)。带私有参数的 APK 含连接凭据，也须私下保管。换手机的系统权限和本地数据需另行处理。

## 手机与隧道

手机设置分别保存两台电脑；笔记本使用 `wss://laptop.tingyou.cc/nats` 和独立应用 token，台式机沿用自己的地址和 token。两台电脑使用独立 cloudflared named tunnel 与 DNS，笔记本转发整条路径到本机 `127.0.0.1:18080` origin bridge。2026-10-09 笔记本 NATS 直连、MC 桥接与公网三处 `INFO`/`PING/PONG` 的 server ID 一致；文件 URL 的实际授权下载另待验。token 与隧道凭据均只存私有本地配置，不入 Git。

手机的标签、未读定义、完整部署步骤与 Local 测试入口维护在 [RC 双电脑文档](https://github.com/gladwell911/remoteControl/blob/master/docs/current/dual-computer-control.md)。共享笔记/常用命令同步不修改；两台 MC 可保持连接，用户保证不同时写入 OneDrive 数据。

## 验证边界

2026-10-11：新增 V2 全局命令 `readiness`，hello 宣告 `lightweight-readiness` 能力；使用既有 device/session/epoch 校验，直接返回 `{ready: true}`，旧 epoch 正常拒绝。不进入 wx 路由、不读取历史、不重新 hello、不旋转 epoch。台式机与笔记本使用各自 pair 主题。新手机仅在能力宣告后使用 PONG 加此命令；旧 MC 兼容 PONG-only。它只证明远程协议可用，不表示 Codex 执行已经开始。纯协议/传输定向 47 项通过，实体弱网及 TalkBack 听验仍待验证；本轮没有重启日常 MC 或重新打包。

MC 配置与真实 ChatFrame 启动、pair 主题及 URL 有定向回归；私有双 broker 的 Android 通知与读清零链路已通过。用户自行重包并手动重启笔记本 MC 后，实体 ARM64 手机对两台电脑各完成一次真实问答，来源过滤与已读隔离通过。实体文件下载、单机断连、锁屏通知点击和 TalkBack 听验仍待验。当前结论与接续见 [交接](handoff.md)。

2026-10-20 笔记本 FRP 部署入口见 [笔记本部署](../deploy/mc-relay/LAPTOP.md)。私有 bundle 在仓库外；普通权限运行 setup-laptop.ps1，原目录保留 history，先由用户退出旧 MC。以后升级也使用 setup 入口；原 package 默认启动不保证 external 模式。2026-10-20记录中手机已覆盖安装内置双FRP配置的版本，但这不证明笔记本已完成本机部署；后续按现场认证/列表核验及RC当前交接继续，default来源保持不变。
