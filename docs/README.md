# 文档索引

2026-12-04 的 MC 源码已支持“ChatGPT 网页版”经本机专用 Chrome CDP（默认 `127.0.0.1:9222`）直连两阶段提问、同会话续聊、自动回填与只读补回，并保留本机 Chrome 测试页模式；真实 `chatgpt.com` 实机验收已于 2026-12-04 通过，期间适配了前端新版 DOM 的消息与流式选择器。见[桌面网页版工具与直连问答](handoff.md#桌面网页版工具与直连问答)。

2026-12-01 配套源码完成 AGY 首发与终答恢复、方舟首问标题及跨端纯附件。最新验证见 [当前交接](handoff.md#2026-12-01-agy-首发终答方舟标题与跨端附件)。

2026-11-30 配套源码支持 [AGY 过程与终答、两端回答同步和无障碍修复](handoff.md#2026-11-30-mc-与-rc-无障碍同步及-agy-修复)。桌面和手机入口见 [远程控制](remote-control.md#agy-聊天信息与待发送设置)。

2026-11-26 的专项集成分支已构建 MC 与 RC 三家 CLI 共享会话的本机候选。共享入口、身份和边界见 [远程控制](remote-control.md#三家-cli-共享会话)，同批验收状态见 [当前交接](handoff.md#2026-11-26-三家-cli-共享会话)。

截至 2026-11-23，源码已完成聊天切换、Alt+A 后台清空、语音尾段和分阶段退出的交互改进。Kimi 2.6.3 已通过源码和隔离冻结包验证，重新登录后在日常桌面 MC 实测收到一次回复。争渡导航修复的日常部署和实体复听待验收。各版本验证边界见 [当前交接](handoff.md)。

## 当前入口

2026-11-27，三家 CLI 共享会话通过本机 T13 验收，Kimi 2.6.3 同回合追加延期。候选和部署状态见 [T13 本机验收](handoff.md#t13-本机验收)。

- [`../README.txt`](../README.txt)：项目主入口，包含运行、打包、代码入口和维护约定
- [`F5_QUICK_RUN.md`](./F5_QUICK_RUN.md)：F5 快速运行功能的当前简版说明
- [`handoff.md`](./handoff.md)：当前阶段状态、验证结果和后续事项
- [`kimi-runtime.md`](./kimi-runtime.md)：Kimi 本机路径、受支持的构建、V2 订阅与恢复
- [Kimi 键盘响应实施计划](../_bmad-output/implementation-artifacts/plan-kimi-keyboard-responsiveness.md) 记录后台写入、REST 续批、隐私撤回、独立审查与验证命令。
- [MC 和 RC 聊天体验实施计划](../_bmad-output/implementation-artifacts/plan-mc-rc-chat-ux.md) 记录用量、语音、附件、阅读改进的契约、审查和验收。
- [Kimi 功能修复计划](../_bmad-output/implementation-artifacts/plan-fix-kimicode-functional-20261119.md) 与 [清理和交互复审修复计划](../_bmad-output/implementation-artifacts/plan-fix-kimicode-fresh-904cda1-20261119.md) 保存源码变更、审查裁决及验证命令。
- [`../_bmad-output/implementation-artifacts/plan-kimi-steer-rest-recovery-20261118.md`](../_bmad-output/implementation-artifacts/plan-kimi-steer-rest-recovery-20261118.md)：steered REST恢复的实施、精确验证命令和真实隔离证据；[独立审查](../_bmad-output/implementation-artifacts/review-kimi-steer-rest-recovery-20261118.md)的父裁决以计划为准
- [steered REST 后续审查](../_bmad-output/implementation-artifacts/review-kimi-steer-rest-followup-20261118.md) 保存活动长任务断连的证据和未验证协议边界。
- [语音输入与争渡导航](voice-input.md) 说明双 Ctrl、设备与 ASR 会话、停止和取消，以及标题播报的打断与移焦。
- [聊天切换独立审查修复](../_bmad-output/implementation-artifacts/spec-mc-chat-navigation-review-fixes.md) 记录原生鼠标和焦点、远程新建故障、共用播报通道的验收矩阵。
- [`runtime-maintenance.md`](./runtime-maintenance.md)：有界维护、日志、构建边界、诊断开关及安全基准
- [`remote-control.md`](./remote-control.md)：台式机 default、笔记本 laptop 固定配置和跨端部署边界
- Epic1 的工作区实施记录与 QA 报告当前未找到，移除失效链接；聊天信息规格和五项任务见下列仓库记录，旧验证结论只证明当时版本。
- [`../_bmad-output/specs/spec-codex-kimi-chat-information/SPEC.md`](../_bmad-output/specs/spec-codex-kimi-chat-information/SPEC.md)：Codex/Kimi 聊天信息规格；同目录 `data-contract.md` 是必读数据契约
- [`../_bmad-output/initiative-chat-information/epic-codex-kimi-chat-information/tickets.toml`](../_bmad-output/initiative-chat-information/epic-codex-kimi-chat-information/tickets.toml)：聊天信息五项任务；Story 1.1–1.5 已完成，后续进入发布验证
- [`reflection.md`](./reflection.md)：本轮真实纠错记录
- [`experience.md`](./experience.md)：已经验证、可复用的排障与运行经验
- [`../_bmad-output/implementation-artifacts/spec-fix-concurrent-kimi-session-event-routing.md`](../_bmad-output/implementation-artifacts/spec-fix-concurrent-kimi-session-event-routing.md)：Kimi 并发 session 事件路由修复的验收规格
- [`../_bmad-output/implementation-artifacts/spec-fix-kimi-authoritative-completion-and-concurrent-chat-recovery.md`](../_bmad-output/implementation-artifacts/spec-fix-kimi-authoritative-completion-and-concurrent-chat-recovery.md)：Kimi 权威完成、回答延迟展示与多聊天恢复的验收规格
- [`../_bmad-output/implementation-artifacts/spec-localize-and-coalesce-kimi-f1-execution-steps.md`](../_bmad-output/implementation-artifacts/spec-localize-and-coalesce-kimi-f1-execution-steps.md)：Kimi F1 执行过程中文化与流式步骤归并的验收规格
- [`../_bmad-output/implementation-artifacts/spec-fix-execution-ui-blockers.md`](../_bmad-output/implementation-artifacts/spec-fix-execution-ui-blockers.md)：2026-09-08 执行列表增量同步、异步历史分页、等待期归属与真实 GUI 验收；末尾为最终结果，frontmatter 为剩余限制
- Story 2.4 跨端执行时间线：旧工作区规格当前未找到，不保留失效链接；以现有协议实现、测试及归档审查记录核对。
- 2026-09-21 Epics 1–4 最终规格位于工作区 `_bmad-output/implementation-artifacts/`：`spec-1-1-restart-the-current-text-context-once-with-truthful-audio.md`、`spec-2-1-preserve-each-chats-selected-model.md`、`spec-2-2-create-and-name-a-new-chat-immediately.md`、`spec-3-1-show-meaningful-kimi-execution-stages.md`、`spec-3-2-coalesce-one-logical-provider-event-into-one-item.md`、`spec-3-3-group-every-execution-timeline-by-accessible-time.md`、`spec-4-1-edit-answer-detail-temporarily-without-saving.md`。
- [`non-live-regression-baseline-2026-09-06.md`](./non-live-regression-baseline-2026-09-06.md)：2026-09-06 全量非实时测试的历史失败基线与复现范围

## 职责与测试入口

| 职责 | 源码 | 测试 |
|---|---|---|
| 桌面装配、生命周期与启动 | `main.py`、`mc_frame_bindings.py` | `tests/test_main_entry.py` |
| 桌面回答、执行、历史、模型与语音等功能 | `mc_frame_*.py` 中同领域模块 | `tests/test_main_*.py`，如 `tests/test_main_answers.py`、`tests/test_main_voice.py` |
| 聊天存储、表结构、通知与执行分页 | `chat_store.py`、`chat_store_schema.py`、`chat_store_notifications.py`、`chat_store_execution.py` | `tests/test_chat_store_unit.py`、`tests/test_notification_sync.py` |
| Windows Codex stdio 进程树与历史刷新 | `codex_windows_process.py`、`codex_client.py`、`codex_history.py` | `tests/test_codex_app_server_process_windows.py`、`tests/test_codex_native_history.py` |
| 独立笔记编辑窗口 | `notes_edit_window.py`（由 `mc_frame_notes.py` 打开） | `tests/test_notes_edit_window_unit.py` |
| Kimi 客户端、事件、队列、V2 与 WebSocket | `kimi_server_api.py`、`kimi_server_client.py`、`kimi_server_events.py`、`kimi_server_queue.py`、`kimi_server_v2.py`、`kimi_server_websocket.py` | `tests/test_kimi_server_client_unit.py`、`tests/test_kimi_integration_*.py` |
| ChatGPT 网页版受管 Worker、直连提问与回填 | `chatgpt_web_reader.py`、`web_chat_worker.py`、`worker_launcher.py`、`mc_frame_requests.py`、`mc_frame_tool_settings.py`、`mc_frame_answers.py`、`chat_store.py` | `tests/test_chatgpt_web_live_submit.py`、`tests/test_chatgpt_web_answer_readback.py`、`tests/test_local_web_chat_ui_automation.py`、`tests/test_chatgpt_web_admission.py` |

历史记录中的 `tests/test_main_unit.py` 和 `tests/test_kimi_integration.py` 对应拆分前的版本。迁移与验证记录见 [职责拆分计划](../_bmad-output/implementation-artifacts/plan-mc-code-split.md)。

## 关键当前事实

- 源码运行的笔记数据库使用 `D:\code\note\notes.db`；打包版将使用个人版 OneDrive 根目录下的 `OneDrive\code\data\sj\notes.db`。切换前核对实际运行包的数据路径；数据衔接步骤见 [`handoff.md`](./handoff.md)。
- MC 当前主分支为 `main`，跟踪 `origin/main`；RC 为 `master`，跟踪 `origin/master`。旧开发分支已合并并删除；日常安装版版本另按交接核对。
- 修改笔记存储、同步或测试夹具时，优先通过 `resolve_notes_data_dir()` 注入测试路径，不要让测试写入真实笔记库。
- Kimi 的 `turn_id` 只在 session 内唯一；携带 `session_id` 的事件必须按会话隔离，不能仅凭 turn 在聊天之间路由。
- Kimi REST 的 user 消息仅在结构化 `origin.kind == "injection"` 时跳过 prompt 边界；优先采用存在的 `metadata.origin`，仅其缺失时兼容顶层 `origin`。未知或畸形 origin 保守视为真实问题，不能按正文猜测系统注入。
- Kimi 的 F1 执行页保留 provider 实际公开的思考与已由工具调用确认的中间说明；列表取首个非空行、最多 80 字，全文详情保留完整公开正文。无消息 ID 的流按 session/epoch/turn/agent/step/kind 隔离，保留 offset 去重与缺口处理。REST 在明确的 prompt 边界内按 assistant 步骤顺序补齐原行；隐藏/private/non-disclosable 内容不进入可视投影，工具流水仍不生成执行行。
- Kimi 的回答列表仅在主代理最终正文获得权威完成确认后更新；子代理过程、不完整流片段和失败终态只保留在执行过程或错误状态，不能提前显示为回答或播放完成音。
- 执行列表的旧 15 项失败已在上述执行规格逐项归类并修复/更新契约；最终定向验收去重 467 项通过，不代表冻结基线的其他领域或全笔记领域已验证。
- 旧 V2 远程执行事实流仍以 `durable_facts` 为来源；手机可视执行页优先使用 `execution_page_v3`，与桌面共用 canonical `execution_steps` 投影。v3 的 SQLite 快照行与分页游标按 chat/revision 隔离，V2 仍供旧客户端使用。
- 桌面执行项按 owner/revision/turn/provider/native event 身份归并；时间节点以“上一次实际显示时间的过程”为累计 300 秒基准，而不是比较相邻行。
- ChatStore 的 `execution_steps.visible` 在写入时按共享规则维护，旧库初始化一次原子回填；`idx_execution_visible_tail` 支持真实可视尾页有界读取。F1 复用同 owner/revision 的已知尾页，完整补齐在 worker，不能用原始行 LIMIT 或运行时 UDF 扫描假称前台工作量有界。
- 聊天活动事实直接更新历史单行排序并保留身份/焦点；读取、标题、失败和重放不刷新活动时间。手机遵循相同规则。
- 已读游标按 pair/chat/generation 单调合并；首次成功非空回答的 answer_seq 独立于活动时间、列表位置和执行序列。清空才更换 read generation；自动定位不确认已读。`mark_chat_read`、`chat_read_state` 和 `chat_read_changed` 合同见 RC 的 `docs/current/remote-control.md`，复跑见其 `testing.md`。
- 每台 MC 的 `remote_machine.json` 保存本机 pair/domain/token；显式 pair 环境变量优先，其后已知计算机名 `emperorComputer`→`default`、`emperorLaptop`→`laptop`，未知名回退持久值/default。地址与 token 的显式环境值优先，笔记本没有台式机凭据回退。2026-11-21 起增加 OneDrive `mc-private/` 机器配置恢复资料（显式环境变量 > 本机配置 > 身份匹配恢复资料 > 身份默认值，实现见 `remote_machine_config.py`）。手机未读标签按成功收到的通知消息计数，而不是未读聊天数。OneDrive 同步本次不改，用户保证共享数据不并发写入。
- 问题/答案按独立question_order/answer_order排序并在格式化前选择消息尾页；created_at/answer_at只用于时间标签，时间行累计300秒。终结重放保留顺序和时间；旧记录仅合并可信时间，不填当前时间。Kimi steer alias共用answer_identity，alias正文为空并引用answer_alias_of；旧手机忽略新增排序字段的显示边界保留。
- 回答列表的会话累计以纯数字显示。Alt+Y 的 Codex、Kimi Code 六行信息与 AGY 八行信息由桌面聚合，并供 RC 使用。额度按当前电脑和供应商账号归属，AGY 面板打开期间会复查。字段与兼容边界见 [远程协议](remote-slim-protocol.md#usage-and-final-answers)，Kimi V2 用量来源见 [Kimi 运行时](kimi-runtime.md)。
- 回答列表与 Enter 详情缩短网址和文件路径。Shift+Enter 的网页、文件提取、跨端正文和继续提问使用完整回答。详情编辑仅保存在临时缓冲区，关闭窗口即丢弃。
- 普通 OpenRouter Claude 附件经过有界后台读取，提交时重验草稿归属。当前选中文件按模态编码，后续请求重放同一会话内可读取的附件，无法读取的历史附件用具名提示表示。
- 手机端日常跨端回归使用 RC 的 `scripts/run_cross_client_regression.ps1 -Mode Local`；本仓库的 `scripts/nats_e2e_desktop_harness.py` 只提供隔离 strict-V2 fixture。真实 Cloudflare/NATS 与 Codex/Kimi provider 只能由 `-Mode Live` 验证。

配套升级 MC 与 RC 后，纯终端通知停止新建和积压重放。MC 自建聊天关联原生会话后仍可通知。见 [恢复与迁移](remote-slim-protocol.md#recovery-and-migration)。

## 历史归档

- [语音收尾前交接快照](archive/handoff-before-voice-local-first-2026-11-10.md)：保留原下载/通知/FRP细节与私有证据路径，归档链接已按新位置调整。

- [2026-10-24收尾前交接快照](archive/handoff-before-runtime-maintenance-wrapup-2026-10-24.md)：原部署背景和逐轮性能/验证记录，当前结论以handoff为准。
- `superpowers/specs/`、`superpowers/plans/`：仍保留原路径的带日期设计与计划；其中全量重建、直接重放 quiet 队列等旧执行方案已由当前执行规格取代，不据未勾选任务判定现状。
- `archive/superpowers/specs/`：历史设计文档
- `archive/superpowers/plans/`：历史实施计划
- `archive/multi_agent/`：多代理脚手架与实验材料

这些文档保留用于追溯历史决策，但默认不建议在新会话中优先加载。

[`cross-client-codex-kimicode-audit-2026-09-06.md`](./cross-client-codex-kimicode-audit-2026-09-06.md) 是指定旧提交的跨端审查底稿，不是当前发布结论；开始后续跨端工作前须复核证据。旧 Story 2.4 规格当前未找到，跨端 durable 合同以当前协议代码、定向测试和 RC 当前协议文档核对，不能引用缺失规格证明现状。2026-09-21 的桌面事件归并、时间投影和临时详情编辑以对应新规格和当前代码为准。

## 不再保留的内容

以下类型文档已经移除或不应再进入主上下文：

- 一次性的测试报告
- 构建生成的警告输出
- 已过时且与当前代码不一致的操作说明
- 编码损坏、无法可靠维护的旧文档
