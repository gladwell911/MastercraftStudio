# 当前交接

更新日期 2026-12-04。源码工作树为 `D:/code/sj/mc`，`main` 跟踪 `origin/main`。日常 MC 运行自 `D:/code/cx/mc/mc.exe`。

## 桌面网页版工具与直连问答

2026-12-03，MC 源码已实现“ChatGPT 网页版”的完整桌面链路：用户只需在专用 Chrome（默认 `127.0.0.1:9222`，或通过 `MC_CHATGPT_CDP_URL` 指定）中打开并登录 `https://chatgpt.com/`，即可在 MC 选择「ChatGPT 网页版」直接新建聊天、发送中文/多行问题、等待流式生成完成并自动回填完整 Markdown 回复，并支持同会话续聊与右键只读补回。站点模型/推理强度选择、RC 手机端完整问答、附件与冻结包留待后续，日常安装包未更新。

### 已完成内容（2026-12-03）

- **MC 直连 ChatGPT 网页提问、续聊与自动回填**：
  - `web_chat_worker.py` + `mc_frame_tool_settings.py` + `main.py`：实现原子 `(mode, reason)` 状态快照与后台异步 CDP 探测刷新（wx 主线程 `allow_network=False` 零同步网络阻塞；切工具、聚焦模型框或激活 MC 窗口时后台自动发现 `127.0.0.1:9222` 中的 `chatgpt.com` 页面并切换为「ChatGPT 网页默认 / 网页默认」；未配置且未打开 `chatgpt.com` 时保留未就绪提示与草稿）。
  - `chatgpt_web_reader.py` + `worker_launcher.py --submit-chatgpt-web` + `web_chat_worker.py::DesktopWebSubmitWorker`（Windows Job Object 管理）：实现两阶段 `prepare → admit → send / cancel → reconcile` 协议：
    - `prepare`：新建聊优先复用首页 `/` 空白页（跳过 `/gpts`、`/library` 等非对话子路径与被其他在途聊占用的 `target_id`），已有旧对话则经 `Target.createTarget` 新开独立标签页不污染旧对话；续聊复用或重开原 `/c/<id>` 并等待历史 `turns` 加载完成；提交前拦截 Cloudflare 挑战、未登录、页面正忙或缺少输入框，保留草稿且不建轮。
    - `send`：发前复查新聊未被切入旧会话并同步 `prior_turn_count`；不碰剪贴板填入 ProseMirror `contenteditable` 或 `<textarea>`（规避 `beforeinput` 重复输入，兼容空框延迟渲染 `send-button` 与 `Input.insertText` + `Shift+Enter` / Enter 回退）；发出后绝不自动重发，复用流式等待、连续稳定采样与 DOM→Markdown 提取回填原轮次。
    - 零 DOM 派发前（`dispatched=False`）失败时，经 `chat_store.py::mark_desktop_web_undispatched_failed` 标记未派发失败轮（不破坏 `canonical_turns`、续聊自动跳过不锁死聊天）并在输入框为空时自动恢复草稿。
  - `mc_frame_requests.py` + `mc_frame_answers.py` + `chat_store.py`：支持切聊保草稿与键盘焦点、并发多聊天标签页互斥、SQLite 写锁有界重试、旧代次迟到回调状态栏隔离、重复读取幂等与冲突保护，以及右键菜单「从 ChatGPT 网页读取回答」只读补回。
  - `tests/conftest.py`：默认隔离 `MC_CHATGPT_*`、`DEFAULT_CDP_URL` 与探测缓存，防止测试套件连上用户本机已登录 Chrome 误发内容。
- **两轮独立审查与修复**：
  - 只读读取回填阶段：11 项审查发现已全部修复（见[读取回填计划](../_bmad-output/plan-chatgpt-web-answer-readback.md)与[11 项修复记录](../_bmad-output/plan-chatgpt-web-readback-review-fixes.md)）。
  - 直连提问与续聊阶段：18 项审查发现（High 6 / Medium 9 / Low 3）已全部修复并勾选（见[直连提问计划](../_bmad-output/plan-chatgpt-web-live-submit.md)与[18 项修复记录](../_bmad-output/plan-chatgpt-web-live-submit-review-fixes.md)）。
- **本机 Chrome 受控测试模式（保留兼容）**：设置 `$env:MC_LOCAL_WEB_CHAT_TEST = "1"` 仍可按原流程运行本地测试页回归。前期记录见[桌面计划](../_bmad-output/plan-web-desktop-vertical.md)、[修复验证](../_bmad-output/plan-web-desktop-review-remediation.md)与[延期记录](../_bmad-output/deferred-work.md)。

### 已验证内容与当前边界

- 2026-12-03 串行运行以下完整验证套件：
  - 新增 `tests/test_chatgpt_web_live_submit.py`：**29/29 全部通过**（真实 Chrome + 真实 CDP + 可交互仿真 `chatgpt.com` + 真实 wx + 临时 SQLite，覆盖默认无环境变量自动发现、新建/续聊/同问续聊、多聊天并发标签页互斥、延迟 `send-button` / `Input.insertText` 多行与 Enter 回退、Cloudflare/未登录/busy/未派发失败恢复草稿、切聊保焦点、超时右键补回、真实 `_on_close` 回收 Worker 及测试隔离防误发）。
  - 新增 `tests/test_chatgpt_web_answer_readback.py`：**8/8 全部通过**。
  - 完整串行结果：**144 通过，2 跳过，2 失败**（124.91 秒）。2 跳过为独立 Codex 运行时用例；2 失败为既有 `tests/test_local_web_chat_ui_automation.py` 两条 `press_alt_a` 用例在当前无交互前台桌面会话返回 `GetForegroundWindow() == None`。
- **真实 `chatgpt.com` 实机验收已完成（2026-12-04）**：可见专用 Chrome（`ChromeAutomationProfile`，`127.0.0.1:9222`）人工完成 Cloudflare 验证与登录后，全自动完成新建聊天、带唯一标记的多行中文提问、自动回填与同会话续问。首验发现 ChatGPT 前端改版：消息节点不再使用 `data-message-author-role`，读取器识别到 0 条消息，轮次卡在「网页处理结果待确认」。修复 `chatgpt_web_reader.py`：新增 `[data-user-message-bubble]`（用户）、`[data-chatgpt-assistant-response]`（助手）与 `[data-response-body]`（正文容器与消息 ID）选择器并保留旧选择器兼容，新 DOM 节点加可见性过滤排除导航栏隐藏镜像，流式判断新增 `[data-talvt-turn-state]`（非 `complete` 视为生成中）。修复后：协议级读取返回 `ok/completed` 且 Markdown 完整（段落、加粗列表）；两套测试 37/37 通过无回归；GUI 首问约 9 秒自动回填真实回答；续问经 CDP 确认复用同一 `/c/<id>` 标签页未新开并正常回填。
- 验收附带观察（未计入产品缺陷）：被拒续聊的草稿在点「新聊天」后短时间内仍留在输入框，快速连续操作会污染新问题；UIA 右键未弹出上下文菜单、长轮询出现过一次查询卡死，均为自动化层现象。

```powershell
.venv/Scripts/python.exe -m pytest -q -rs -p no:faulthandler tests/test_chatgpt_web_live_submit.py tests/test_chatgpt_web_answer_readback.py tests/test_local_web_chat_ui_automation.py tests/test_chatgpt_web_admission.py tests/test_worker_launcher.py tests/test_chat_tool_settings_ui_automation.py tests/test_main_remote_routes.py::test_remote_model_list_returns_visible_combo_order
```

### 下一步

1. **补回首验挂起轮次**：首个聊天中遗留一条「网页处理结果待确认」轮次，可在 MC 右键菜单选「从 ChatGPT 网页读取回答」手动补回（协议层已验证可行）。
2. **在已解锁桌面复跑两条 `press_alt_a` 既有回归**：`.venv/Scripts/python.exe -m pytest -q -p no:faulthandler tests/test_local_web_chat_ui_automation.py -k alt_a`。
3. 站点模型/推理强度选择、RC 手机端完整问答、附件与冻结包仍待后续；日常安装包未更新。

## 2026-12-01 AGY 首发、终答、方舟标题与跨端附件

候选源码为 MC `5575903ea5a8075aa2cfbb339ee3b49022da98c8`、RC `06d4485a63ea61a75e25788cda48a3f93347fa1e`。日常 MC 安装的 AGY 相关模块已核对与 `ce65084` 一致，日常 RC APK 记录为 `421c596`。本轮仅验证源码。手机功能与旧横滑候选见 [RC 交接](../../rc/docs/handoff.md#2026-12-01-手机导航读屏与附件发送)。

- AGY 新建准备期间，采纳最新一次明确提交的文字和附件，准备完成后只提交一次。取消、失败、切走和仅编辑时保留适用草稿。设置改变后的独立队列使用已冻结的请求，先结算前一轮，再认领后一轮。
- AGY 续问从权威聊天状态恢复 revision。补回旧终答时核对当前 revision、会话证据、相同提问、唯一匹配和原生终态。成功落库后更新同一聊天的可见回答或历史预览，保留当前选择和焦点。
- 无名的 Codex、Kimi Code、AGY 聊天共享首问命名。MC 从启动进程读取私有 `ARK_API_KEY`，区分缺配置、鉴权、欠费、暂时性故障和无效成功响应。可重试的任务释放后可再执行，成功落库才更新两端，手动标题优先。旧日常包曾返回 HTTP 401。
- 手机可仅发送文件，也可将文件与指令一起提交。MC 按来源、聊天、发送 ID 和 revision 核对托管文件与回执。两端操作见 [RC 聊天附件](remote-control.md#rc-聊天附件)，消息契约见 [远程协议](remote-slim-protocol.md#chat-attachments)。

最终共享回环使用实际 Flutter RC、MC、本地 NATS/HTTP 与 AGY ACP 替身，两入口各含纯附件及带指令，分别注入上传准备、HTTP、文件确认和首次成功回执丢失。最终 1 项通过（31.75 秒），目标聊天四轮、其他聊天零轮、附件原文一致。Quick 补丁独立定向 29 项通过，复审修补阶段独立定向 46 项通过。两个旧 AGY 执行步骤等待和一个工作区流式中间态在精确基线同错。

在 MC 源码根串行复跑，使用临时聊天与笔记数据，配对 RC 位于 `../rc`。

```powershell
.\.venv\Scripts\python.exe -m pytest -q --tb=short -p no:faulthandler tests/test_agy_attachments_ui_automation.py -k share_and_library
```

现场验收先用有效的私有方舟配置测试固定短句，再从 MC 和 RC 分别新建 Codex、Kimi Code 和 AGY 隔离聊天，重开确认标题。AGY 旧终答仍需真实供应商回读，实体 TalkMan 和两路真实 NATS 断开及重连仍待验。工作区阶段材料见 [首轮计划](../../_bmad-output/implementation-artifacts/plan-mc-rc-followup-20261201.md)、[独立审查](../../_bmad-output/implementation-artifacts/review-mc-rc-followup-20261201.md)和[复审修补记录](../../_bmad-output/implementation-artifacts/plan-mc-rc-review-fixes-20261201.md)。

## 2026-11-30 MC 与 RC 无障碍、同步及 AGY 修复

配套源码为 MC `ce6508478a6b4b142d594cab138c43c825945915` 与 RC `d06612ab7fc8bf4920765f14ce2a20ee80e37479`。MC 基线为 `030e90a1dc475fada485113e8736e8f2a6f73c33`，录音对照为 `ed094f532be7243ce5bab31886aae3f583e3b66d`，RC 基线为 `564b27db180a70553acbe987d71a484d77bc9f5f`。

AGY 采用 ACP 确认追加，桌面与手机共用落库的终答和顺序。执行页显示中文公开过程与需处理的提示，CLI watch 仍可查工具步骤。桌面可在独立窗口打开提取的文件，文本附件预检支持 UTF-8、带 BOM 的 UTF-16 和 GB18030。双 Ctrl 的物理松键校验和录音收尾预算已修补。见 [使用说明](../README.txt) 和 [AGY 跨端操作](remote-control.md#agy-聊天信息与待发送设置)。

独立验证 MC 定向 179 项通过，最终差异再验 10 项通过。真实本地 NATS 回环 2 项通过，使用合成供应商覆盖拒绝及消息顺序。MC 广组 236 项通过，5 项与精确基线同错，其中语音时序问题有基线复现日志。命令与分段证据见 [实施计划](../_bmad-output/implementation-artifacts/plan-mc-rc-accessibility-agy-20261130.md#verification) 和 [独立审查修补](../_bmad-output/implementation-artifacts/plan-mc-rc-accessibility-agy-review-repair-20261130.md#auto-run-result)。

日常 MC 本轮未重启，当前源码尚未部署。2026-11-30 实体测试期间，Flutter 工具卸载了日常 RC。手机已恢复 11 月 28 日正式 APK，验证台式机在线及服务端可见内容，但 Android 无可用恢复集，手机独有数据无法验证恢复。实体候选已有长答节点和首正文焦点证据。实际 TalkBack 发音、双指切换、正式通知，以及物理双 Ctrl 和争渡音效仍待现场验收。笔记本关机，用户确认本轮不测。实体设备禁止直接运行 Flutter 安装或集成测试命令。见 [RC 交接](../../rc/docs/handoff.md#2026-11-30-mc-与-rc-无障碍同步及-agy-修复)。

## 2026-11-29 Windows Codex 历史刷新进程回收

源码在 `7842b80` 和 `ef8ad41` 完成 Windows Codex stdio 进程回收和审查修补。基线 `d82cc6b` 调用 `close()` 后仍留两个已确认存活的后代。修复后，历史扫描创建的每个临时 App Server 在该次读取结束时回收。已验证的关闭顺序和进程归属见 [Codex App Server 维护](runtime-maintenance.md#codex-app-server-进程回收)。

源码串行回归 156 项通过。真实 npm shim 连续扫描两个隔离 home 共 10 轮，每轮所属进程全部退出，新增历史被读回，独立 Codex 仍运行。共享 TUI 连接与恢复用例通过。独立工程师分别复验首轮 2 项和审查修补 3 项，均通过。两个历史远程发送用例的 `409 tool_catalog_unavailable` 在 `d82cc6b` 同样出现，因此未计入 156 项。

隔离 onedir 的桌面入口导入两个 home 的历史，worker 就绪后读取隔离会话并正常退出。共 9 个被跟踪的 `cmd.exe`、`node.exe` 和 `codex.exe` 句柄进入退出状态。本机管理员令牌触发 `package_mc.ps1 -BuildOnly` 的用户权限门槛，因此候选沿用同一 `zgwd.spec` 和 PyInstaller 参数构建。日常 MC 未更新或启动，既有遗留进程由用户另行处理。后续部署时以实际安装版本和自有进程句柄复核。

从源码重跑核心进程矩阵可执行以下命令。真实历史与共享 TUI 的配置、用例和证据范围见 [实施计划](../_bmad-output/implementation-artifacts/plan-fix-codex-app-server-process-leak.md#verification)。

```powershell
.\.venv\Scripts\python.exe -m pytest -q -p no:faulthandler tests/test_codex_app_server_process_windows.py
```

## 2026-11-29 跨端复审修补

MC 历史续页沿用首页排除的当前聊天 ID，翻页间切换桌面聊天时各项只出现一次。旧续页游标通过既有 409 响应要求重载列表。桌面后台发送文件时，删除已完成的文件不会创建邀约。发布提交期间远程删除返回可重试冲突，外部移除文件或传输拒绝提交时桌面报告失败。文件发布的本机受理结果与服务端投递分别核对。见 [远程协议](remote-slim-protocol.md)。

复审覆盖 MC 自 `0b4813c` 与 RC 自 `b6e1bfd` 的改动。MC 最终定向 157 项通过，包含文件发送、历史持久化与分页、AGY 就绪前输入与防误发、通知相关场景。扩展套件 208 项通过，15 项在修补前基线 `e8349e6` 同样失败，其中 9 项历史和 6 项通知合同。两仓配对验证见 [RC 测试说明](../../rc/docs/current/testing.md#2026-11-29-跨端复审修补)。

收尾在 MC 仓库独立复跑文件、AGY 和续页 64 项，全部通过。

```powershell
$env:PYTHONUTF8='1'
.\.venv\Scripts\python.exe -m pytest -q -p no:faulthandler tests/test_file_manager_ui_unit.py tests/test_agy_workspace.py tests/test_history_ui_automation.py::test_remote_history_collection_keeps_first_page_owner_during_selection_change
```

下一步用配套候选在实体设备验证争渡、TalkBack、锁屏通知及点击后的已读，并用正式 NATS 验证通知与文件实际送达。RC 离屏回焦和既有异步文件送达边界仍待现场证据。

## 2026-11-29 AGY 跨端与统一工具设置

AGY 跨端能力与统一工具设置已汇入两仓主分支源码。以下历史候选验证对应 MC `11ce023` 与 RC `5a73d2d`。日常安装沿用现有版本。

合并候选复验中，MC 定向 138 项通过、7 项跳过，配套 RC 和回环 NATS 的端到端用例 2 项通过。

- AGY 在两端显示八行聊天信息，异步刷新用量与本机当前 AGY 账号额度。MC 和 RC 保持同一中文显示标题。清除保留聊天标识、标题、目录及待发送设置，退休旧原生会话，首问重发或下一次提问才新建原生会话。
- Codex、AGY、Kimi Code 分别记忆桌面工具默认设置，由两端新聊继承。单聊待发送设置独立保存。已运行 Codex 回合继续使用提交配置，设置实质变化后的提问独立排队。旧 Codex 冷目录在实际启动前校验模型及档位，暂未受理的手机提交恢复草稿和附件引用。
- 01–06 完成，07 的四项跨端验收通过，宽回归门禁待完成。两项真实回环 NATS 用例运行实际 MC 与 Flutter RC，供应商为合成 AGY ACP 1.5.19 与 Codex App Server。AGY 删除确认以 ACP 能力为门槛，真实供应商、正式连接与实体读屏待单独验收。

收尾复跑 `tests/test_agy_parity_nats_e2e.py tests/test_agy_information.py`，共 6 项通过。

历史候选宽跑 MC 223 项通过、11 项失败、7 项跳过。11 项在 `a0b5953` 复现，分为 NATS 5 项、AGY 运行中清除 2 项和旧 Codex 审批默认迁移 4 项。

接续修复 RC 的四项失败后，RC 宽跑 156 项全部通过。配对 MC `cdd7111` 复跑下列套件，225 项通过、9 项失败、7 项跳过，包含两项通过的本地 NATS 回环。剩余失败为 NATS 5 项和旧 Codex 审批默认迁移 4 项。RC 的诊断与复验见 [RC 测试说明](../../rc/docs/current/testing.md#2026-11-29-agy-跨端与统一工具设置)。

在 MC 源码工作树用以下命令复跑。保持同批 RC 为 `../rc`，已解析 Flutter 依赖，串行运行 wx 测试。只复跑回环时，仅保留第一项测试路径。

```powershell
$env:ZGWD_NATS_SERVER_PATH = 'D:/code/sj/mc/tools/nats-server/nats-server.exe'
& D:/code/sj/mc/.venv/Scripts/python.exe -B -m pytest -p no:faulthandler -q `
  tests/test_agy_parity_nats_e2e.py tests/test_chat_tool_settings_ui_automation.py `
  tests/test_codex_worker_process.py tests/test_main_remote_nats_unit.py `
  tests/test_agy_settings_ui_automation.py tests/test_agy_attachments_ui_automation.py `
  tests/test_agy_clear_context.py tests/test_kimi_chat_settings_ui_automation.py `
  tests/test_codex_command_approval_ui_automation.py tests/test_native_session_removal.py --tb=short
```

## 2026-11-28 纯终端会话通知积压

MC `379cd73` 配对 RC `8cfd12e`。纯终端聊天的可见通知停止新建和补发，原生会话和历史可继续使用。MC 自建聊天即使关联原生会话仍可通知。升级重建旧通知快照，保留快照水位、发布游标和独立的已读游标。见 [远程协议](remote-slim-protocol.md#recovery-and-migration)。

MC 复审修复后定向 67 项通过。隔离模拟器与本地真实 JetStream 的 7 项测试覆盖旧重放、正常新通知和控制事件。正式 NATS、日常手机锁屏和实体 TalkBack 随 RC 配套验收。日常包和生产库沿用现状。见 [RC 测试说明](../../rc/docs/current/testing.md#2026-11-28-读屏与终端通知积压)。

## 2026-11-26 三家 CLI 共享会话

### T13 本机验收

该轮候选从 MC `1ba49dd`（应用源码 `fea9a35`）与 RC `b5f1381` 接续。原失败证据对应 RC `8b9c92f`。使用隔离 MC 数据、NATS、真实账号及合成会话。专用 Android 35 模拟器通过原生桥运行 `arm64-v8a` RC。复验记录两仓提交与 APK SHA-256。

#### 已验收

1. **Codex 新建首发已通过。** RC 候选 `4b066dd` 配对 MC `fea9a35`，真实账号单击首发提交一次，RC 显示首答，桌面在同一原生 ID 续聊。见 [RC 实施及验收记录](../../rc/_bmad-output/implementation-artifacts/plan-t13-codex-first-send.md)。
2. **通知定位已通过。** RC 候选 `b5f1381` 在真实账号上验证 Codex、Kimi Code 和 AGY 的后台及锁屏点击。三家都打开新到的对应终答、确认同一序号已读并清除通知。锁屏保持正文遮罩直到解锁。见 [通知验收记录](../../rc/_bmad-output/implementation-artifacts/plan-t13-notification-tap.md)。

#### 2026-11-27 本机续验

- Codex 审批卡按原生提供的常规决定显示按钮。默认 420 dpi 的 ARM64 候选对同一真实请求返回 200，原生拒绝路径取消了原回合。真实 Plan 选择并提交 Yellow 后，同一回合的方案由 MC 持久保存并在 RC 显示。
- AGY 原回合追加已在 RC 显示终答，停止控件随终结撤下。本机 `default` 的真实会话按稳定聊天 ID 改名，重开后的来源、原生 ID 和原正文一致。应用改名更新 MC 显示名。
- Kimi Code 2.6.3 在默认 420 dpi 下通过真实审批点按和追加提交。两种队列顺序和直接追加均回读到新的原生回合。试验性源码已撤回。

[本机续验证据、两仓提交、APK 哈希和未通过条件](../../.build-work/mc-rc-three-cli-shared-sessions/candidate-final/automated-t13/t13-local-20261127.md)。本节限定在隔离本机候选与 ARM64 模拟器。实体笔记本和物理双机改名回读已经移出本机 T13。正式 NATS 整体验收及 TalkBack 发音专项沿用此前范围。下文较早批次只记录当时状态。

**Kimi Code 2.6.3 同回合追加延期。** 固定版本接受直接追加和排队后 Steer，原生转录均将追加记为新回合的 `opener`。真实账号审批场景结果一致。候选继续按下一轮排队，旧 2.5.3 沿用原协议。[原生复验与裁决](../../.build-work/mc-rc-three-cli-shared-sessions/candidate-final/automated-t13/t13-older-notification-and-kimi-20261127.md#kimi-code-同回合追加裁决)

**较早离屏通知已通过本机候选验收。** RC `037f9fd` 配对 MC `48fb873`。同一长聊天中，点击第 4 条终答的通知后，RC 显示对应消息，MC 确认已读到第 4 条，系统清除旧通知，第 24 条终答保持未读，系统通知仍保留。见 [候选结果和 APK 校验](../../.build-work/mc-rc-three-cli-shared-sessions/candidate-final/automated-t13/t13-older-notification-and-kimi-20261127.md)。

#### 本机验收结论

按用户决定，Kimi 同回合追加延期，本机 T13 按其余范围验收完成。较早终答通知的实装配对为 MC `48fb873`、RC `037f9fd`，QA ARM64 APK SHA-256 为 `EF92C41EDC56545529223B44148D0D763744D79505F2540632C4B3D947606783`。其他通过场景各自使用其证据所列的候选。重启该延期项前，先取得追加属于同一原生回合的证据，再做真实账号审批和 RC 终答的跨端验收。

#### T00–T13 深度审查与修补

2026-11-27 逐项审查完成，确认 10 项产品问题和 2 项验证缺口。 [实施计划](../../_bmad-output/implementation-artifacts/plan-t00-t13-shared-cli-review-fixes.md#auto-run-result)

- MC 修复 PowerShell 参数边界、忙碌会话隐藏及标题持久化顺序。AGY 以同一原生身份合并后续历史与执行步骤。旧 Codex App Server 释放回退通过 worker 子进程测试。
- MC 在候选根目录串行复跑下列六个文件，93 项通过，4 项依赖供应商环境的可选用例跳过。较早的 Windows 冻结包证据仍对应原构建。

```powershell
D:/code/sj/mc/.venv/Scripts/python.exe -m pytest -q -p no:faulthandler tests/test_shared_terminal.py tests/test_agy_native_history.py tests/test_native_session_removal.py tests/test_native_title_sync.py tests/test_terminal_reply_notifications.py tests/test_codex_worker_process.py
```

AGY 1.5.18 的实测历史回放能读回正文，缺少用于区别正常完成和取消的终态。MC 收到明确终态时先保存再发布；没有明确终态时保留「未知」，桌面可查看此前收到的部分正文。AGY 同回合追加的重放形态另待原生证据。

#### AGY 终态保存与部分回答

候选提交 b15d78c 包含 AGY 两轮修补。MC 先把明确终态写入 SQLite，再更新界面及共享终端。AGY 中断后已收到的正文可在正常退出、重开原聊天后查看，部分回答不计为终答、已读或完成通知。写入前强制结束 MC 及实体读屏未验证。

[终态持久化验证](../_bmad-output/implementation-artifacts/plan-agy-terminal-durability.md) · [部分回答验证](../_bmad-output/implementation-artifacts/plan-agy-partial-answer.md)

#### 早期候选记录

- T01–T12 已合入本地双仓候选。历史首批候选记录如下。Windows x86-64 冻结包对应 MC `948e72dd4a797204da2e439966379f15b8247ba4`，同批 RC 严格 ARM64 QA 包对应 `8fde55f9261623d8ffb252dfb50165fd6c078036`。日常安装和本批正式发布仍待安排。功能和限制见 [共享会话](remote-control.md#三家-cli-共享会话)。
- 本机工作区 `D:/code/sj` 下，`_bmad-output/implementation-artifacts/mc-rc-three-cli-shared-sessions-acceptance.md` 逐项记录 A-01 至 A-12 和复现指令，`.build-work/mc-rc-three-cli-shared-sessions/candidate-final` 保存构建脚本、产物哈希、冻结演练和隔离证据。文档提交后重建该批产物仍使用上述源码提交。
- 从候选工作树用 `package_mc.ps1 -BuildOnly`，并为 `-DistPath`、`-WorkPath` 指定隔离目录。最终包并发运行三家 `--list` 只启动一个 MC，热态复用。用包内 NATS 和 ACP 替身读到了同工具行的执行中、完成与终答。冒烟使用隔离目录并关闭真实 HKCU 注册。
- 最终源码以实际 Codex 0.171.0 和 Kimi 2.5.3、2.6.3 CLI 配合本地模型替身验证原生历史、继续和适用控制。实际 AGY 1.5.17 通过隔离本地 NATS 验证了同原生 ID 的工具进度、跨临时目录免逐次工具审批和补充问题。此处手机角色的协议探针与 RC 界面验收分别计入。2026-11-26 文档核对另跑 `python -m pytest tests/test_shared_terminal.py tests/test_agy_workspace.py -q -p no:cacheprovider -p no:faulthandler`，使用 `PYTHONUTF8=1`，7 项通过。
- 同批 RC 的隔离 ARM64 QA 包已读到 AGY 种子终答。第二个终端回合的用户问题进入手机执行页，实际工具和终答待复现，重试遇到供应商新建超时和模拟器未恢复连接。先确认 RC 到隔离 NATS 及业务握手就绪，再按同一来源、原生 ID、回合、工具身份和最终答复逐段比对宿主与界面证据。固定夹具用于复现，真实 AGY 用于复验。
- 待办还包括两台真实电脑、干净 Windows 用户实际注册和升级、真实 NATS 与供应商、Windows 物理键盘和争渡、实体 ARM64 手机和 TalkBack、同批附件与通知的完整验收。使用合成数据，避免让空 Android 配置命中既有默认来源。隔离 APK 的细节和阻塞见 RC 的交接、测试说明与工作区验收报告。

- T13 随后从真实 AGY 1.5.17 发现 Windows ACP 清单的 /D:/ 盘符形式，修复提交 b234cf482ebce304fed366f7b0ee5098a4c8489f。21 项定向通过，固定 AGY 输入路径能读原答并用同一 ID 续聊，真实终端 F2 改名、F4 取消及确认删除由独立原生读回验证。已重建隔离 Windows 包，冻结版本通过 /D:/ 原生历史、单进程冷启复用及 NATS 实时工具行，证据位于 candidate-final/mc-agy-cwd-rebuild/。真实 Codex App Server 和原生终端也在同一云端线程续聊通过，详见工作区 T13 自动化续验。

- AGY 1.5.18 的真实原生 F4 删除及精确原生回读与 1.5.17 一致，MC 候选 84dbe97 纳入这一版本，保留原账号、目录、来源和双重缺失门槛。18 项定向通过，BuildOnly 冻结包经 NATS 同一目标在仍存在时拒绝、确认缺失后移除。实际 Windows 文件选择器发送 PNG 和 UTF-8 文本到真实 AGY，独立 SQLite 回读同一终答。真实 Kimi 2.6.3 原生 CLI、共享 PowerShell 与本机 NATS 同 ID 续聊和精确停止通过。两路正式 WSS 的 TLS、mobile 认证 PING/PONG 与不同 server ID 已验证，同批实际双机部署仍待。
- MC 候选 `fea9a35` 在实时结算和原生历史回读中区分 Kimi `cancelled` 与 `failed`。普通账户冻结包验证 Kimi 2.6.3 精确停止、前一轮终答和 AGY 1.5.18 缺失确认。隔离 Android 使用 RC `8b9c92f` 一键停止，MC 与同一 Kimi 服务实例都记录 `cancelled`。桌面云端 PowerShell 同 ID 续问后通过 NATS 核对同样终态。正式双机应用链路仍待。

## 2026-11-23 聊天切换与争渡播报

- `c96c3c0` 将已验收的原生列表试验合入源码。Ctrl+↑/↓ 的标题复用语音上屏的争渡通道。连续切换以当前打开会话为基准，最新标题正常结束才定位到最后一条有正文的回答或未答提问。返回或操作历史列表时再同步已打开的聊天。原生回答列表首次入焦可播报「回答：列表」，自动定位不确认已读。使用入口见 [语音与导航](voice-input.md#聊天标题播报)。
- `0bfe30d` 落实四层顺序独立审查确认的修复。鼠标历史菜单使用实际点中的聊天，远程新建失败时恢复可用视图，跨刷新或清空的旧回答手势失效。导航取消仅在 SDK 已接纳过当前切换序列的标题时停止共用通道。末尾定位跳过空白占位。审查裁决、故障注入和三项延期见 [初版规格](../_bmad-output/implementation-artifacts/spec-mc-chat-shortcut-screen-reader.md) 与 [审查修复规格](../_bmad-output/implementation-artifacts/spec-mc-chat-navigation-review-fixes.md)。
- 最终规格套件 86 项通过、2 项失败。`test_native_history_navigation_defers_current_completion_reorder` 和 `test_register_global_hotkey_registers_backslash_variants` 均在固定基线 `6d1bc189` 以同一断言复现。远程及本地新建定向 16 项通过，私有 Windows 桌面末轮定向 10 项通过。SQLite 写锁和原生 Win32 手势探针通过。模拟播报的 WinEvent 对照记录了标题期间和显式进入历史列表时的原生事件。
- 已验收的独立原生列表试验保留。`%TEMP%/mc-chat-shortcut-candidate-81e9fde2/dist/mc/mc.exe` 对应 `c96c3c0`。最终补丁 `0bfe30d` 尚未进入日常包。后续使用单独输出和隔离数据构建最终候选，在实体争渡中复听连续切换以及外部按键或播报打断后的焦点，再由用户安排日常进程退出和切换。

在 MC 根目录串行复现最终定向验证。

```powershell
.venv/Scripts/python.exe -m pytest -q -p no:faulthandler tests/test_desktop_navigation_ui_automation.py tests/test_zdsr_tts_unit.py tests/test_zdsr_tts_packaged_unit.py tests/test_main_voice.py
.venv/Scripts/python.exe -m pytest -q -p no:faulthandler tests/test_main_remote_routes.py tests/test_main_requests.py tests/test_main_codex.py tests/test_main_chat_information.py -k 'remote_new_chat or new_chat_broadcasts_remote_history_changed'
```

## 2026-11-23 本机 Kimi 2.6.3 与 Codex 代理

- `1380852` 接入本机 Kimi 2.6.3 Server API，保留 2.5.3 协议兼容。该源码构建使用用户安装的 CLI，配置与恢复入口见 [Kimi 运行时](kimi-runtime.md)。日常 KimiCode 2.6.3 重新登录后，从正在使用的桌面 MC 实际提交一次提问，约 4.5 秒收到 `KIMI_MC_OK_58D424AC`。聊天切换批次范围为桌面导航。
- 独立隔离验证中，真实 wx 聊天和审批 2 项通过，最终定向 43 项通过、3 项已知基线失败。隔离 `-BuildOnly` 退出 0，产物位于 `%TEMP%/mc-kimi-server-review-package/dist/mc`。实际冻结界面收到 `FROZEN_KIMI_REVIEW_OK_842` 并持久化为 `done`。见 [复审规格](../_bmad-output/implementation-artifacts/spec-kimi-server-review-fixes.md)。
- `e4f60b1` 接入 Codex OneDrive 代理。真实子进程回归覆盖两台机器的独立覆盖和配置缺失时的回退。见 [长期运行维护](runtime-maintenance.md#codex-代理)。
- 接续先用隔离历史样本验证 2.5.3 到 2.6.3 迁移和降级读取，再由用户安排日常切换，并在台式机及实体读屏环境验证。见 [迁移规格](../_bmad-output/implementation-artifacts/spec-local-kimi-cli.md)。

```powershell
.venv/Scripts/python.exe -m pytest -q tests/test_kimi_server_client_unit.py tests/test_codex_client_unit.py tests/test_packaging_specs.py
```

## 2026-11-23 双 Ctrl 与跨端回答无障碍

- `267429d` 起始批次修复 64 位双 Ctrl 钩子。RC 收到同源累计、六行聊天信息与可续页的最终回答。见 [语音与导航](voice-input.md) 和 [远程协议](remote-slim-protocol.md#usage-and-final-answers)。
- 当时的补丁独立复验 MC 10 项、RC 5 项通过。独立进程装卸了 x64 钩子，争渡安装目录的 x64 SDK 通过 WASAPI 回环验证首次起声、接替与停止。宽测失败在相应原基线复现。各项与对应实现见共享工作区 `D:/code/sj/_bmad-output/implementation-artifacts/plan-mc-rc-voice-answer-accessibility-20261123.md`。实体左右 Ctrl 与 Android TalkBack 仍需在目标构建中验收。

在 MC 根目录串行复现代表性用例：

```powershell
.venv/Scripts/python.exe -m pytest -q -p no:faulthandler tests/test_main_entry.py::test_global_ctrl_hook_preserves_hmodule_and_reports_native_error tests/test_chat_information_ui_automation.py::test_kimi_completion_usage_outlives_closed_information_observers tests/test_main_execution_ui.py::test_remote_execution_projection_page_uses_canonical_steps
```

## 2026-11-23 聊天交互、语音和退出

- Alt+A 先播放确认音，再按原聊天归属持久化清除和重发。已提交改名、后续回合与恢复身份在竞争中保留。语音输入保留设备尾段，最后发送一次终止帧。正常关闭先隐藏窗口并结算已接受的写入，持续存储故障恢复可访问窗口。实现入口见 [文档索引](README.md) 和 [关闭说明](runtime-maintenance.md#关闭与持久化)。
- 第二轮定向 43 项通过，独立复验 11 项通过。快速复查修复后键盘定向 2 项通过，独立复验 2 项通过。原生 wx 清理仍可输出基线 COM `0x8001010d` 诊断，定向运行退出码为 0。
- 早期隔离模拟器的 V2 NATS 手机清除证据对应当时源码。麦克风句尾及云识别、打包 MC 的实际 Alt+F4 退出待现场验收。各轮命令和模拟器版本见共享工作区 `_bmad-output/implementation-artifacts/` 下的 2026-11-23 交互主计划和复审修复计划。

在 MC 根目录复现最终键盘和代表性持久化、录音用例：

```powershell
.venv/Scripts/python.exe -m pytest -q -p no:faulthandler tests/test_main_history_storage.py::test_close_persists_other_rows_and_attention_after_retired_notification_conflict tests/test_kimi_ui_responsiveness_automation.py::test_close_persists_chat_while_notes_http_is_still_pending tests/test_notes_desktop_unit.py::test_notes_sync_close_detaches_network_and_waits_accepted_writes tests/test_voice_input_integration.py::test_stop_keeps_pcm_callback_still_buffered_in_device
```

## 2026-11-22 Kimi 累计、双 Ctrl 和 RC 分享

- Alt+Y 从可核验的 Kimi 2.5.3 终态历史恢复累计 token 和加权缓存命中率。未知字段及失效扫描保留各自状态。左右 Ctrl 同侧双击开始，短按停止，左侧追加到 MC，右侧写当前编辑位置。
- RC 附件按协商来源、目标聊天、发送 ID 和清空代次归属。隔离 Android 用真实 RC 确认按钮走 NATS/HTTP，第二份附件首次 PUT 返回 503，首次已受理提交回执丢失。重试后选中聊天新增一轮，其他聊天为零。Codex 构造器收到指令和两个 localImage，托管字节与源文件的 SHA-256 一致。模型服务器使用测试替身。
- 最终独立定向 30/30，通过真实隔离 Kimi 2.5.3、附件构造、HTTP、脱敏诊断及键盘回归。前一轮原生前台选区通过，最终轮记事本和 Edge 未取得焦点。命令范围与跨端结果见 [修复验证](../_bmad-output/implementation-artifacts/plan-fix-mc-rc-kimi-voice-share-review.md#auto-run-result)。
- 接续验收需要日常受影响 Kimi 聊天、物理 Ctrl/麦克风、实体微信和 TalkBack、两台实际在线电脑以及真实模型响应。管理员 PowerShell 无法执行这轮 package_mc.ps1 -BuildOnly，冻结包验收待在非管理员隔离目录完成。

## 2026-11-22 聊天用量、语音、附件与无障碍阅读

- Codex 与 KimiCode 显示原生用量和缓存命中率。累计行按当前会话归属更新，原文、同步和文件提取继续使用完整正文。语音按触发侧路由，OpenRouter Claude 在后台验证并发送实际附件。使用入口见 [README](../README.txt)。
- 独立定向矩阵 438 项通过，含 Alt+Y 与用量 106 项、原生长行 2 项。隔离 `RICHEDIT50W` 控件验证 9,800 与 28,000 字符均为可横向滚动的单行，Home、End、方向键、复制与提交保留尾部标记，真实换行仍形成两行。宽套件 14 项旧失败及排除的两项旧语音 UI 用例均有精确基线对照。wx 清理有 COM `0x8001010d` 诊断。
- 真实 OpenRouter Claude 请求在后续审查补丁前分别读回合成 PDF、PNG、TXT 标记。最终后台预检和历史附件重放已有本地覆盖。隔离 Kimi 2.5.3 通过空会话订阅 ACK 与上下文读取。命令、样本边界和 12 项审查修复见 [实施计划](../_bmad-output/implementation-artifacts/plan-mc-rc-chat-ux.md)。
- 该节保留 2026-11-22 的源码证据。同日附件和用量接续见「2026-11-22 Kimi 累计、双 Ctrl 和 RC 分享」。

## 2026-11-22 Kimi 键盘响应与执行历史

- Kimi 流式执行写入在后台按序完成。REST 整理消息并分批更新 wx，重新校验归属和撤回状态。可重试存储故障恢复前，正常关闭继续等待已接收的 REST 批次和写入。撤回保护涵盖重开的 SQLite 执行详情和远端交付。
- 独立审查落实 10 项修复并驳回 1 项。最终复验还修复了旧快照恢复后重新显示 31 个已撤回块的竞态。实际 wx 主循环中的 `CallLater` 续批和 SQLite 持有写锁期间均观测到原生焦点与选中事件，最后一条合法记录可从重开的临时 SQLite 读取。
- 独立串行宽套件 wx 82 项通过、2 项既有失败，Kimi 集成 154 项通过、3 项既有失败。wx 的原生回答查看器测试也复现基线 Windows COM `0x8001010d`。最后一次竞态修正后，Kimi wx 21 项、定向流式和 REST 37 项、SQLite 与 NATS 131 项通过。命令、基线项与审查证据见 [Kimi 键盘响应实施计划](../_bmad-output/implementation-artifacts/plan-kimi-keyboard-responsiveness.md)。
- 下一步在明确标识的目标构建，以相同控件和同一争渡环境对照空闲、Kimi 流式及 Codex 流式。记录物理按键到焦点和实际出声的时延，并验证真实云端。日常程序退出和重启由用户安排，切包仍须核对数据路径。

## 2026-11-20 至 2026-11-21 需求修复与代码审查

`969a145` 保存本阶段 MC 侧 20 个文件。内容包括中文文件名传输、OneDrive 机器私有配置恢复、独立笔记窗口、剪贴板导出删除、Alt+A 音效和附件失败门禁。联调背景与旧审查裁决分别保存在工作区上层 `docs/rc-mc-remediation-plan.md` 和 `_bmad-output/plan-fix-code-review-2026-11-21.md`。

- 四镜头审查落实 31 项修复。quick 复审 11 项中 8 项再修复、2 项驳回，`sharedFilesChanged` 链路留在 RC 交接。
- `test_notes_edit_window_unit.py`、`test_remote_machine_config_restore.py`、`test_file_transfer_unit.py` 共 55 项通过。中文文件名另实跑 8 例，机器恢复验证优先级与身份不匹配。`overlapping_starts` 和 `detail_view_keeps_history_tab_position` 仍是对应宽套件的基线失败。
- 笔记存储、远程加固和 wx 入口也已隔离复验。附件验收和 UI 自动化共 5 项通过，已读与通知共 26 项通过。`test_main_requests.py` 补齐测试替身后 80 项通过，剩余 16 项既有失败。`test_main_navigation.py` 的 8 项失败与当时基线一致。实体读屏、物理 Alt+A 按键、双机 OneDrive 恢复、真实提供方附件读取仍待验收。

## 职责拆分与验收

- `main.py` 从 24,850 行缩至 1,494 行。保留 `ChatFrame` 的 966 个原有方法，其中 937 个迁至 16 个职责类。`chat_store.py` 从 2,731 行缩至 919 行，`kimi_server_client.py` 从 2,348 行缩至 690 行。入口减量来自迁移，三个模块组最终净增 738 个物理行。查找入口和测试见 [文档索引](README.md#职责与测试入口)。
- 两份原测试的 880 和 141 个定义、3,036 个非实时参数实例全部保留。最终补丁加 5 个入口实例，共收集 3,041 项。拆分前后定向对照 2,078 个原实例，1,941 通过，136 在相同节点失败，1 项两版均触发 Windows COM 阻塞。随后 34 项修复复验通过，包含原阻塞的忙碌发送用例。最终补丁单独复验通知 17 项和入口 5 项，均通过。全量非实时套件未完成。命令和边界见 [整轮拆分计划](../_bmad-output/implementation-artifacts/plan-mc-code-split.md)。
- 已用实际 VS Code Python Debugger 运行源码 worker。正式 `-BuildOnly` 隔离构建的基线和最终版均验证了 `mc.exe` 和 `mc_worker.exe`。真实 Kimi 2.5.3 经回环服务完成连续两问，核对同一 chat/session、不同 prompt、原生界面与 SQLite/REST 正文一致，以及重启恢复。真实云端、物理键盘和实体读屏待现场验收。两项独立复审修复见 [修复计划](../_bmad-output/implementation-artifacts/plan-mc-code-split-review-fixes.md)。
- 早期直接构造 frame 的测试可能初始化源码笔记库。其修改时间落在首轮测试期间，只读 `quick_check` 通过，具体内容变化无法确认。补上自动临时笔记路径夹具后，定向复跑前后文件元数据一致。具体纠正见 [反思](reflection.md)。

## 首批废弃代码清理

- `beea5c1` 已完成。删除 `main.py` 中被覆盖的回答详情定义和 `notes_store.py` 末尾的 7 个旧远程操作方法，净减 267 行。回答详情键盘入口、模型过滤和笔记远程事务均通过源码核对。
- 串行基线与复测中，回答组 6 项和笔记组 31 项均通过。独立 quick 审查复跑通过，另有普通 Enter 字符钩子和旧端笔记位置兼容 2 项通过。实体读屏、打包和部署留待后续验收。命令与审查记录见 [首批清理计划](../_bmad-output/implementation-artifacts/plan-remove-obsolete-answer-and-notes-methods.md)。
- `notes_store_impl.py` 的去留留待独立核对。

## Kimi 源码与运行时

- `8d896e8` 增加固定运行时收集和暂存、最终包门禁。源码及日常文件 SHA256 已回读一致，2026-11-18 独立版本探针均为 2.5.3。当天以非管理员身份完成隔离默认 spec 构建，日常进程保持运行。当时的准备命令、包内路径和构建证据见 [打包修复计划](../_bmad-output/implementation-artifacts/plan-fix-kimi-runtime-packaging-20261118.md)。
- `904cda1` 落实 P1–P11 和七组审查补丁，涵盖原聊天归属、精确 prompt 中断、交互答复与只读重查、不同 owner 的独立恢复预算、未决 POST 和 WS/REST 来源区分。协议和验证命令见 [功能修复计划](../_bmad-output/implementation-artifacts/plan-fix-kimicode-functional-20261119.md)。
- `dec061a` 落实全新审查的八项产品修复及两项验证补强。普通 `/clear` 在聊天发送入口退休旧会话，保留历史并结算旧提问。旧回包、早到 WS 认领、延迟界面回调和归属重建均受原会话身份约束。交互使用原生单列控件，长选项可横向滚动。多个未决请求可轮流重查，启动失败仍可再次查询。归档重载只显示有效的重试提示，终态按完成顺序保留最近 512 项。审批可视正文和 `/stop` 被拒后的原请求状态均有回归。见 [独立审查](../_bmad-output/implementation-artifacts/review-kimicode-fresh-904cda1-20261119.md) 和 [最终修复计划](../_bmad-output/implementation-artifacts/plan-fix-kimicode-fresh-904cda1-20261119.md)。

## Kimi 验证范围

| 验证对象 | 结果 |
|---|---|
| 当时的隔离 frozen MC | 首问 5.97 秒完成，原生列表和 SQLite 可见。第二问完成且同聊天、同 provider session、不同 prompt ID，逐字复述断言失败。私有正文已清理，不能凭该断言定位原因。[原功能审查](../_bmad-output/implementation-artifacts/review-kimicode-functional-20261119.md) |
| `904cda1` 的源码与真实 2.5.3 | 首轮独立 223 项客户端及映射、15 项集成通过，最终补丁独立 16 项客户端、22 项 wx 集成通过。独立 API 认证下的真实 CLI 问答和取消 2 项通过（9.03 秒），源码 wx 问答及精确 `/stop` 1 项通过（10.83 秒）。CLI 登录后来恢复，最终云端复验使用独立 API 环境。脱敏日志 `live-cli.txt`、`live-wx.txt` 和 `source-sha256.txt` 位于 `%TEMP%/mc-kimi-functional-final-logs-06c7offn/`，已独立核对哈希。[验证记录](../_bmad-output/implementation-artifacts/plan-fix-kimicode-functional-20261119.md#审查补丁与最终独立验证) |
| `dec061a` 的源码 | 首轮 49 项通过，包含 wx 响应性套件。审查补丁后独立定向 40 项通过、181 项未选中（24.30 秒）。原生 wx、临时 SQLite、回环 HTTP 和确定性交错覆盖普通清理、审批/问答与取消，精确命令见 [最终修复计划](../_bmad-output/implementation-artifacts/plan-fix-kimicode-fresh-904cda1-20261119.md#最终审查补丁验证)。 |
| 旧失败基线 | 3 项旧 integration 断言失败和 2 项模拟 V1 提交超时均与基线一致，继续单列。[基线对照](../_bmad-output/implementation-artifacts/plan-fix-kimicode-functional-20261119.md#实施验证记录) |

2026-11-18 的 [steered REST 验证](../_bmad-output/implementation-artifacts/plan-kimi-steer-rest-recovery-20261118.md) 仍是活动长任务追问期间断连、新代 ACK、终答与 REST 核对、重放去重的现场证据，独立定向 159 项仅对应当时版本。65.39 秒场景允许 WS 补终结。脱敏证据在 `%TEMP%/mc-kimi-live-e2e-6f43394c04d746efb29e429d78efff4a/`。同目录根的旧失败探针和冻结 diff 保留用于复核。

## Kimi 接续

1. 拆分后的冻结包已通过回环服务连续问答。日常切换需先核对部署路径和聊天、笔记数据归属，应用退出和重启由用户安排。物理键盘、读屏、声学出声、日常环境的云端审批与长时运行仍待现场验收。
2. 继续保留纯 REST 自动调度、真实未决 POST 的整体恢复、完成身份淘汰后收到旧重放等验证边界。固定版本的 steered 末步、journal 覆盖和权威 reset 等待证形态见 [steered 后续审查](../_bmad-output/implementation-artifacts/review-kimi-steer-rest-followup-20261118.md) 和 [稳定性审查](../_bmad-output/implementation-artifacts/review-kimi-stability-order-sound-20261118.md)。
3. [功能修复计划](../_bmad-output/implementation-artifacts/plan-fix-kimicode-functional-20261119.md) 保留中途硬退出、有成功状态但缺失 prompt ID 或响应畸形，以及代次切换后旧队列项的三组延期项。[最终修复计划](../_bmad-output/implementation-artifacts/plan-fix-kimicode-fresh-904cda1-20261119.md) 另保留静置过期后重试菜单暂时可用和入站过期 pending 会触发远程提醒两项既有问题。安装复制中途失败时缺乏回滚独立留在 [原功能审查](../_bmad-output/implementation-artifacts/review-kimicode-functional-20261119.md)。

隔离测试环境的临时认证、服务和数据已按原验收清理。审查探针、冻结 diff、脱敏输出及已有构建交付物留在本机。

2026-11-10 的语音阶段成果及待现场验收仍有效，保留如下；与 Kimi 本轮软件验证分别核对。

## 语音输入：已完成与证据

- 2.0 升级 `8f16036`：默认资源为 `volc.seedasr.sauc.duration`，默认 WebSocket 路径为 `/api/v3/sauc/bigmodel_async`，`model_name=bigmodel` 不变；显式环境覆盖保留，资源与接口须配套。现有凭据配合 `rc/rtjava/whoareyou.wav` 经真实 `RealtimeAsrClient` 返回“你是谁？你叫什么名字？”，`terminal_sent/final_received=true`，`cleanup_error` 为空。旧 `/bigmodel` 路径配 2.0 资源实测 HTTP 400，不应只换资源而保留旧默认路径。独立 quick 审查无发现；固定样本成功不能替代麦克风、物理双 Ctrl 与焦点插入验收。RC 未修改或重新部署。
- 实现 `2a089f22f459b4ed465f4d83195c98645e57977c`：设备启动且首帧入队后提示就绪，ASR 后台并行连接；单一有界 FIFO 保留并顺序发送连接前后音频。GUI 不等待设备或网络；会话代次隔离旧音频、结果和排队提示。已修终包发送返回前 final 到达的竞争，以及重复失败取消导致清理尚未结束就收敛的竞争；诊断记录保留后续 GUI 投递时间。
- 新 dog 审查 `71e05f5d83ae27bf6166914f58421c352beafec5`：四名全新 reviewer 逐个执行，未确认新产品缺陷；1 个 medium 回归缺口 V1 已补完。审查仍有局限：edge 空数组按 workflow 记 failed layer，blind 数量未达 floor，不能称完整 clean review。原裁决保存在 [审查报告](../_bmad-output/implementation-artifacts/review-voice-local-first-new-dog-20261110.md)。
- V1 补强 `22284df21b428800384d32de74450a4980c93ad4`：真实 receiver→controller→converge 每代处理两个不同累计 interim 和不同 final，仅提交完整 final 一次；direct/optimize 及两代相同 final 均覆盖。拼接/仅保留首版两类纯内存变异各触发 2 项预期失败；原实现通过。president quick 审查 0 项问题，engineer 独立定向复验 2 passed（0.06s），并核对变异设计和默认 fixture 未改变。

2026-11-10 的历史软件验证记录见 [独立验证](../_bmad-output/implementation-artifacts/verify-voice-input-local-first.md) 和 [V1 局部计划](../_bmad-output/implementation-artifacts/plan-v1-voice-cumulative-transcript-regression.md)。

```powershell
.venv/Scripts/python.exe -m pytest tests/test_voice_controller_unit.py tests/test_realtime_asr_unit.py tests/test_voice_input_integration.py -q
# 42 passed；2.0 默认资源与接口回归新增1项。
.venv/Scripts/python.exe -m pytest tests/test_main_unit.py -k voice -q
# 历史入口，拆分前 17 passed, 982 deselected。
.venv/Scripts/python.exe -m pytest tests/test_voice_input_ui_automation.py tests/test_voice_input_e2e.py -k "local_ready or queued_ready or optimize_worker or software_ready or actual_capture" -q
# 串行：9 passed, 37 deselected。
```

当前桌面语音测试入口为 `.venv/Scripts/python.exe -m pytest -q tests/test_main_voice.py`。

两个完整 wx 文件另有 26 项旧失败，已逐条核对与原 HEAD 基线相同（模型列表、聊天箭头、笔记 Alt-X）；不计为通过，也未借收尾扩修。必要失败证据仍保留在系统 Temp 的 `mc-voice-baseline-6is0yu3m/`，不提交原始日志、录音、数据库或凭据。

## 语音：仍待验收与下一步

以下五项尚未证实，不能从软件回归通过推导为已解决：

1. 实际设备 stop/close 报错后的未释放可达性；现有 fake 模拟已释放后抛错，不能保证任意驱动都及时回收。
2. 真实 transport 的取消硬截止；只有取消抵抗 fake 曾超预算，实际 aiohttp 等效问题未复现，不新增推测性隔离机制。
3. 物理全局按键到声学出声 P95；先前隔离真实设备 ready 回调 P95=250ms、最小 wx 消息响应 P95=15ms 只是元数据，不能当作音效 API 或声学验收。
4. 真实云端慢连接下句首识别；2.0 固定音频已通过正常连接的真实云端识别，但未制造慢连接并验证真实麦克风句首，固定文本/编号 PCM 替身仍只证明字节顺序与 GUI 边界。
5. 4–8 小时后的同组复测及原小时级变慢机制；短硬件样本和100周期测试不代表长稳。

下一步若继续现场验收，按 [原实施计划](../_bmad-output/implementation-artifacts/plan-voice-input-local-first.md) 的隔离输入承接、对齐回环声学证据和长期复测执行。不要用提前播提示、重置启动缓存、丢帧或文本内容去重替代会话完整性。部署须另按既有流程授权，日常 MC 的退出/重启由用户操作。

## 其他仍有效的接续事项

- **文件下载与入口迁移：** 2026-11-02 实体97,677,556字节APK完整SHA256验证通过，安装未确认；约61.6 KB/s瓶颈未知。非空显式地址与 laptop 规则保留；`18221e2` 空白 DOMAIN 补丁已有源码验证，日常安装包是否包含仍待核实。继续调查时固定同一文件/来源分段测量，不扩查其他聊天或凭据。实际旧进程PID不可复用。
- **通知与维护：** 2026-10-26 日常包和 RC 的 feed/聊天库身份已核对，真实发布日志与独立后台/锁屏测试有证据；日常完整锁屏、点击及 TalkBack 验收未完成，MIUI 强停是独立条件。不得清 posted/terminal/已读账本。维护依据 [runtime-maintenance](runtime-maintenance.md)，保留权威事实与用户数据；24–72小时/月级稳定性仍无结论。
- **台式机 FRP：** 2026-10-30 两个 supervisor 安装、所有权/恢复/维护状态回归及当时 PONG/TLS 验证通过；按 [relay 入口](../deploy/mc-relay/README.md) 操作，不凭历史PID认领进程。ControlTower API 的本地18679拒绝连接/公网502、手机未连接ADB及未做重启可用性验收仍未解决；本轮不恢复服务或改网络。
- **其他既有问题：** token-only app_state 保存和 Windows 并发 replace WinError5 未修；通知/远程旧TLS/发送/详情延迟、两项历史 remote-slim 失败不计通过。源码笔记路径与打包版 OneDrive 数据衔接仍按项目指令与 [远程配置](remote-control.md)，不清日常数据。

下载/通知/FRP 的原始时间点、完整命令、私有证据位置和其他旧验证结果保存在 [交接前快照](archive/handoff-before-voice-local-first-2026-11-10.md)。该快照只证明对应历史版本；当前任务入口以上文为准。长期方法与真实纠错分别见 [experience](experience.md)、[reflection](reflection.md)。
