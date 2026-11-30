---
title: 'MC 与 RC 无障碍、同步及 AGY 修复'
type: 'bugfix'
ticket: ''
created: '2026-11-30'
status: 'built'
route: 'full'
route_source: 'auto'
review: 'quick'
review_source: 'pinned'
lenses_ran: ['quick']
review_loop_iteration: 0
followup_review_recommended: true
context: ['{project-root}/AGENTS.md', '{project-root}/GLOSSARY.md']
warnings: ['multiple-goals', 'oversized']
deferred: []
baseline_revision: '030e90a1dc475fada485113e8736e8f2a6f73c33'
---

<intent-contract>

## Intent

修复日常 MC 和 RC 的回答阅读与更新、AGY 回合展示和用量，以及桌面文件、附件和双 Ctrl 语音入口。保留聊天来源、回合、消息和原始内容身份，按相同数据跑桌面、手机及跨端验证。

## Boundaries & Constraints

- RC 手势在同一运行会话内按聊天、笔记、文件顺序双指横滑切换，两个端点不循环，设置仍由底部入口打开。返回每个模块时恢复进入前的详情、滚动及可恢复的焦点。底部按钮与手势共用页面状态。
- AGY 执行过程只显示模型公开输出的中文正文增量，保留需要用户处理的权限、输入与影响回合的错误。最终回答原文在明确成功终态落库后才加入普通回答列表，分片和未知回合不产生终答、已读、完成音或手机通知。保留现有可查的中断部分原文。
- 已接受的 AGY 手动追加与 Alt+C「好的，继续」按发送顺序出现在问答列表，沿用当前原生回合。每次成功受理只播一次发送音。Alt+A 重发绑定清除后的新回合，成功终答更新列表并进入通知链。
- AGY 当前命中率与累计命中率用同一输入口径。累计对已覆盖范围按输入 token 加权并说明覆盖，缺分母时明确显示已知数与百分比缺失原因。Codex 聊天信息去掉账号展示行，额度归属继续按原账号维护。
- 验证使用隔离聊天、数据和候选构建。实体机优先实测日常装置的现象，未经明确授权不得替换日常 APK 或退出、重启日常 MC。测试结束回到日常 App，避免清除生产数据或重复真实发送。

</intent-contract>

## Code Map

- `mc_frame_agy.py`、`agy_acp.py`、`agy_execution.py`、`agy_history.py`、`execution_projection.py` 负责 ACP、可视步骤、历史和最终结算。`mc_frame_answers.py` 的完成回调与静默刷新会影响完成音到回答可见的顺序。`chat_store.py`、`chat_store_execution.py`、`mc_frame_remote_routes.py`、`shared_terminal_routes.py` 承接落库、投影、旧协议与终端 watch。
- `mc_frame_requests.py` 连接 AGY 追加和桌面附件草稿。`mc_frame_history.py` 的首问任务调用豆包并校验归属。`agy_information.py`、`context_usage.py`、`mc_frame_chat_information.py` 聚合用量及两端聊天信息。
- `mc_frame_files.py` 的 `_extract_files_from_selected_answer` 当前更改主窗内容；`chat_client.py` 的文本附件严格解码；`mc_frame_keyboard.py` 实现双侧 Ctrl 钩子和轮询，`speech_input.py` 管录音代次、三分钟上限与结束。
- `../rc/lib/main.dart` 集中详情路由、语义、顶部来源和底部模块。`answer_detail_content.dart` 与 `accessibility_focus_bridge.dart` 管正文节点和原生焦点。`notes_thread_page.dart`、`notes_models.dart`、`notes_sync_mapper.dart` 负责笔记条目的内容、身份和同步。`remote_connection_coordinator.dart`、`remote_nats_chat_service.dart`、`remote_session_store.dart`、`visible_execution_observer.dart` 负责连接、事件和详情页回补。

## Tasks & Acceptance

### 0. 固定基线和补齐复现

- [ ] `../rc/docs/current/testing.md` 与 `docs/handoff.md` — 固定 MC 本地基线 `030e90a1dc475fada485113e8736e8f2a6f73c33`、它之前的录音对照 `ed094f532be7243ce5bab31886aae3f583e3b66d`、RC 基线 `564b27db180a70553acbe987d71a484d77bc9f5f`。检查 RC `_bmad` 预存缺失及链接根因并记录状态，排除在功能差异之外。记录已运行桌面包、手机包和配对来源。建立自动化失败基线，标注原有失败。
- [ ] `../rc/integration_test/answer_detail_resume_notification_test.dart` 与 `answer_recovery_paragraphs_test.dart` — 开发前在连接实体机复测长回答读屏整段、停留回答页和执行页的回复刷新、后台通知点击跳转、空闲后恢复。按同一来源、聊天、revision、消息 ID 和时间核对 MC 落库、通知发布、RC 接收和画面，实际没有复现的分支逐个记录。双 Ctrl 已有现场卡住及离线缺松键证据，以此建立回归。

### 1. 独立实现与交接

- [ ] `mc_frame_agy.py`、`agy_execution.py`、`agy_history.py`、`agy_acp.py`、`execution_projection.py`、`mc_frame_answers.py`、`chat_store.py`、`chat_store_execution.py`、`mc_frame_remote_routes.py`、`mc_frame_requests.py`、`mc_frame_history.py`、`agy_information.py`、`mc_frame_chat_information.py` — MC 回合与消息批次独占这些文件，统一协调 AGY 流式、终态、追加、Alt+A、标题、用量与附件预检接入。按原生消息 ID 或回合内稳定身份聚合公开增量，按完整段落过滤纯英文和独立代码块；中文句子允许含型号、文件名或路径。有原生阶段边界时按边界区分过程与终答。同一公开流无法区分时，保存原始终答组装结果并只限制过程页显示。禁止回放伪造时序或基于正文猜权限。旧历史已存工具步骤仅在页面隐藏，处理 V2 兼容及 V3 投影，保留原序号与 CLI watch 所需信息。跨工具接续首问和原生回放沿用各自归属与落库门禁。完成音与可视更新、推送使用同一终态，保留用户主动导航的焦点。
- [ ] `chat_client.py` 与 `tests/test_chat_attachments_ui_automation.py` — 可并行完成可信编码解码和测试夹具，再由 MC 回合批次接入 `mc_frame_requests.py`，以 UTF-8/UTF-16 BOM 优先，覆盖常见中文 GB18030/GBK，按明确可读性拒绝未知二进制。转换在发送侧，原文件保持原样。失败附件从普通文字发送集合隔离，用户可明确重试或移除，文字发送不继承失效附件，也不静默丢弃有效附件。
- [ ] `mc_frame_files.py` 与 `tests/test_file_extraction_ui_unit.py` — 可并行实现提取文件独立顶层窗。应用菜单打开列表，初始焦点落到列表，Enter 使用系统默认关联打开选中路径，Esc 直接关窗并返还原问答焦点。保留添加文件管理器、发送手机与已有提取规则。共享按键或回答入口如需改动，由 MC 回合批次完成后再合入。
- [ ] `mc_frame_keyboard.py`、`speech_input.py`、必要的 `mc_frame_voice.py`、`tests/test_main_voice.py` — 用 Windows 物理按键状态修正漏掉的松键，去重钩子和轮询，监听失活后重建监听或转轮询。把语音启动和清理的停滞与监听故障区分开，对可回收的本轮语音状态进行代次隔离和超时清理，验证下次双击可重启。防重复触发、已退休回调与多实例钩子，不干扰活跃录音；保留现有 180 秒自动转写路径。
- [ ] `../rc/lib/remote_connection_coordinator.dart`、`remote_nats_chat_service.dart`、`remote_session_store.dart`、`visible_execution_observer.dart` — RC 同步批次掌管连接和存储。定向重连前台可见页，按 owner/revision/游标合并断线补收与历史快照，事件或状态提示触发回答尾部及执行投影刷新，覆盖通知跳到冷页及已打开页。保留通知去重、旧包协商和来源隔离。与 MC 联调确认终答身份及进度兼容，拒绝旧回包覆盖新页。
- [ ] `../rc/lib/answer_detail_content.dart`、`accessibility_focus_bridge.dart`、`notes_thread_page.dart`、`notes_models.dart`、`notes_sync_mapper.dart` — 可与 RC 同步并行实现完整列表无障碍名称、正文首行语义锚点、多行笔记的单条目显示。保留笔记原有换行和身份，兼容旧数据，显式覆盖已有稳定来源条目。
- [ ] `../rc/lib/main.dart` — RC 单一集成人负责所有路由及控件接线，等上面两条 RC 分支接口稳定再合入，避免同文件并改。更新列表回答已载入正文的完整读屏名，长文按现有续载得到完整内容，阻断截断标签覆盖完整语义。打开详情聚焦正文首个有效行，包括只有一行时；来源标签可访问描述添加各自连接状态，标签名称不变，删除原两行状态按钮。上层手势承载聊天和笔记的详情路由，保持各自状态与原生读屏/子控件手势可用。设置不加入滑动序列。

### 2. 合并验收

- 给定一条超出旧裁剪门槛且尾部有唯一标记的回答，当实际读屏移动到列表行，应读到完整正文且尾标记出现一次。打开多行、单行或有开头空白的正文时，应聚焦首个正文行，返回后恢复原行。用节点标识和实际 TalkBack 核对。
- 给定手机分别停留在回答和执行页、连接空闲后恢复、移动到后台并点击新通知，当隔离 MC 产生终答，应在正确来源和聊天更新，通知定位对应消息，旧或重复事件不覆盖、不重复播报，无须退出重进。断线期间推送缺失时验证重连回补，用同一事件对应桌面与 RC 证据。
- 给定同一条笔记含多行和空行，当从桌面同步到手机，应只出现一个条目且打开保留全文。停在聊天详情和笔记详情时，手机双指左滑依次进入笔记和文件，端点保持，右滑恢复各自详情、滚动和焦点。检查原底部设置仍能进入，来源标签报名称和对应的连接中、已连接或断开状态，旧状态按钮不出现。
- 给定回答含有效文件、失效路径和多个文件，当按应用菜单键选提取文件时，独立窗口接受 Enter 并交给系统默认应用，失效文件给可理解提示。Esc 关闭后回原回答，并继续支持原有复制/文件管理及手机发送入口。
- 给定 Claude Opus 文本附件含 UTF-8、带 BOM UTF-16 和 GB18030 中文，当送到模型替身时，正文逐字一致且原文件哈希不变。给定损坏附件失败，再单独提交文字时应成功且无附件或重复旧错误。仍选择有效文件应保持正常随文发送。
- 给定 AGY 交错输出中文、纯英文、命令、审批、追加和两段最终回答，当仍未结束时只见中文进度且同消息原地增长，无提前普通终答、完成音、已读序号或完成通知。明确结束落库后只出现一次完整终答、一次完成音和一个终答通知事件；手机处于允许发布的后台状态时系统只发布一次。断开或取消不冒充成功。追加和 Alt+C 各显示一条问答记录及一个发送音，失败或重投不重复。Alt+A 重发且有旧回合迟到时，只有当前回合完成，列表更新并生成一个正确通知。电脑读屏静默窗口不造成长期缺行。
- 给定未命名 AGY 首问，当豆包成功生成中文题名时，两端更新同一显示标题。服务失败、用户手动改名、切聊天和清除后旧任务返还均核对标题归属，失败路径可定位且不覆盖用户命名。给定完整和缺失的统计样例，当打开两端聊天信息时按实际完整字段显示当前和累计加权百分比，部分覆盖明确其范围，零或未知分母不显示虚假百分比。Codex 账号行消失、周额度仍可用。
- 给定 Windows Ctrl 松键漏报、钩子不可用、双侧组合键和录音进行中，当恢复物理松开后再次同侧双击，应只启动一次，左右路由正确且不重复音频/停止。在挂起或外部前景切换后现场复验恢复，同时验证 180 秒自动停止和提前停止都经同一结算路径。

## Implementation Notes

- 现场前置检查时 `adb devices -l` 为空。保留前轮在实体上记录的短暂空白与测试回复，以及 Windows 钩子的漏松键复现。实体连接恢复时按计划验收，自动化结果分别报告。
- AGY 中文流式行采用已确认的显示规则：有换行按完整行，连续长段按完整句子，结束补齐未闭合尾行。片段到达不产生独立读屏焦点；完整行或句子一条一焦点。
- 实施与独立验证证据见 [MC 交接](../../docs/handoff.md) 与 [RC 测试](../../../rc/docs/current/testing.md)。独立复跑 MC 282 通过、4 项基线失败、1 跳过，RC 17 项通过。独立探针复现了正常设备关闭后语音短 watchdog 过早丢弃合法终答，已修正设备与 ASR 结算预算并独立复验，语音 77 项通过。

## Plan Change Log

## Review Triage Log

### 2026-11-30 — 构建快速审查

- verdicts: 9 findings — high 3, medium 5, low 1, false 0, maybe-false 0
- findings:
  - `high` `patch` 追加在 ACP 受理前显示成功 — ACP 管道写入未等待受理，随后 steer_error 未撤回问答和成功状态。
  - `medium` `patch` 手机的 AGY 终答排在追加前 — MC 已提供消息顺序字段，RC 解析和渲染未采用。
  - `high` `patch` 原生回放误拆同一回合 — 可重现重复 turnId 及终答归属错位，实时和历史合并的合同不一致。
  - `high` `patch` 混合阶段标记丢终答 — 实测 commentary 后接未标记正文得到空终答，正常结束落库为占位。
  - `medium` `patch` 失效通知回退留下旧聊天 — 旧回退仍操作根导航器，聊天详情已迁入独立栈。
  - `medium` `patch` 系统返回绕过录音取消保护 — 直接 pop 跳过嵌套页面 PopScope 的 maybePop 契约。
  - `medium` `patch` 单条笔记详情缺少读屏焦点恢复 — 该详情没有独立语义身份或模块可见重入恢复路径。
  - `medium` `patch` 提取窗 Esc 可能回到不可见列表 — 添加文件会在提取窗背后切换主窗到文件管理。
  - `low` `patch` 现有笔记详情用例使用过时入口 — 已实测单行 Text 定位失败，用新条目语义入口验证实际详情阅读。

## Verification

- MC 串行运行 `.venv/Scripts/python.exe -m pytest -q -p no:faulthandler tests/test_agy_clear_context.py tests/test_agy_terminal_durability.py tests/test_agy_native_history.py tests/test_agy_information.py tests/test_agy_handoff_ui_automation.py tests/test_execution_projection.py tests/test_terminal_reply_notifications.py tests/test_chat_information_ui_automation.py`。再按变更覆盖 `tests/test_file_extraction_ui_unit.py`、`tests/test_chat_attachments_ui_automation.py`、`tests/test_main_voice.py`、`tests/test_voice_input_integration.py`、`tests/test_voice_input_ui_automation.py`，核对新增场景与既有基线。
- RC 在自身根运行 `flutter test --no-pub test/answer_detail_content_test.dart test/bottom_navigation_bar_test.dart test/notes_end_to_end_test.dart test/visible_execution_observer_test.dart test/notification_contract_test.dart`，增加必要的精准重连、通知点开、语义与手势回归，静态检查改动文件。两仓真实回环使用 `tests/test_agy_parity_nats_e2e.py` 和 RC `scripts/run_cross_client_regression.ps1 -Mode Local`。
- 连接实体设备运行适用的定向 Android 场景，核对 TalkBack 实际朗读/焦点、双指与层级保持、同一已知回复的前台更新和后台通知。对桌面保留实际物理 Ctrl、争渡和音效证据；打包前后明确标识构建和日期。工具、真机集成或部署缺授权时记录对应未验收场景，区分自动化、合成供应商、已装包和实体证据。结果按两仓实际 diff 交叉审核，报告本轮新增失败及可复现的旧失败。

## Auto Run Result

- MC 改动覆盖 ACP 和本地原生回放、执行及终答投影、用量与自动标题、附件预检和独立文件窗口、键盘监听和语音收敛。RC 改动覆盖可见页补拉、通知路由、模块导航、消息顺序、全文语义和笔记呈现。
- 构建内审九项均修补。修补涉及 ACP 受理、关闭后的答复排序和回放归属、混合阶段终答、无效通知的嵌套路由、录音返回保护、笔记焦点和相应测试、提取窗回焦。未拒绝或延期本批审查项。按已修补的 3 项 high、5 项 medium、1 项 low，建议交给独立 dog 审查，重点核对 ACP 受理/终答、模块保活下的通知与存储身份。
- 工程师独立复跑快速审查修补，MC 93 通过、1 跳过、3 个已知基线失败未选中，RC 精确 8 项通过。额外 RC recency 用例在候选和原 RC 基线以同一断言失败。两仓 diff 检查通过。
- 实施轮已通过隔离 Android 本地跨端回环与长文恢复专项。实体设备当前未连接，TalkBack 朗读/双指、生产通知与物理 Ctrl 仍待复验。日常包未部署，RC 原有 `_bmad` 访问异常排除在变更之外。
