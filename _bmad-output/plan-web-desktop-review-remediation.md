---
title: '修复桌面网页问答正式审查发现的问题'
type: 'bugfix'
ticket: ''
created: '2026-12-03'
status: 'built'
baseline_revision: '0a7d4b667a4bb03d46c047fea9a142d20a8a336e'
route: 'full'
route_source: 'auto'
review: 'quick'
review_source: 'pinned'
lenses_ran: [quick]
review_loop_iteration: 0
followup_review_recommended: true
context: ['_bmad-output/plan-web-desktop-vertical.md']
warnings: []
deferred: []
---
<intent-contract>
## Intent
执行原桌面计划末尾的十项正式审查修复。逐项利用 62258f6 已有修复与证据，保留两项延期及一项排除。桌面问答以受控本机 Chrome 夹具验证。

## Boundaries & Constraints
仅在本计划的临时克隆中修改源代码、相关必要测试与原审查清单。主仓合入由上级负责。不打包推送。不得声称真实个人站点自动服务已就绪，不改 RC 仓库或发布夹具模型。
## I/O & Edge-Case Matrix
|输入|结果|
|---|---|
|确定启动失败或历史设置不可用|草稿可重试、非阻塞提示，无幽灵轮次|
|已取得正文但暂时写锁|本地有界重试，外部仅执行一次|
|MC 关闭或崩溃重开|真实子进程树回收，无自动重发|
|真实页面夹具答复回抵当前聊天|原生列表自动显示并保持焦点，不受旧快照覆盖|
</intent-contract>

## Code Map
- mc_frame_requests.py 提交、清空和成功回投；main.py 的 _start_close_producers 钩子；web_chat_worker.py 与 worker_launcher.py 启动本机 Chrome。
- chat_store.py 管理回执与结果持久化、快照保护和完成时间；mc_frame_remote_routes.py 管理远程能力与按归属投影。
- tests/test_local_web_chat_ui_automation.py、tests/test_chatgpt_web_admission.py 已有夹具和新建聊天辅助；复用项目的 Windows 子进程树管理。
## Tasks & Acceptance
- Given 原审查清单十项，when 逐项核对 62258f6 并修复尚未覆盖的路径，then 每项有实现或指向现有具体证明，更新清单完成情况，保留两个延期及一个排除。
- Given 提交前失败及旧设置，when 重试，then 草稿仍可用、不阻塞、不可悄悄换档发送。
- Given 续聊回执重放或 RC 尝试写本机夹具聊天，when 提交或结算，then 受理归属、会话和桌面历史始终一致。
- Given 受控页面生成完成，when 暂时写锁或不同快照竞争，then 正文、完成时间、会话设置一致且当前可见列表自动刷新。验证同身份伪成功全量及后缀快照不会完成 unknown。
- Given Alt+A 及未完成 Worker，when 实际按快捷键、关闭或终止宿主并重开，then 无自动重发，清空操作可结算；子进程确实退出。
## Implementation Notes
## Plan Change Log
## Review Triage Log
### 2026-12-03 — Review pass
- verdicts: 4 findings — high 1, medium 2, low 0, false 1, maybe-false 0
- [false] [reject] 已发布基线 c1ab5eb 没有桌面网页版入口，无法通过该入口创建所谓升级前的无来源空桌面会话。无标记旧空会话继续兼容已有 RC；本次代码在新建时持久写来源。
- [high] [patch] 子进程可在完成导入前退出。引入真实就绪回执，异步准备期间按聊天、草稿及设置验证；子进程提前退出的测试确认可重试。
- [medium] [patch] 历史失效模型重选会重置原有效高强度。重选模型保留仍支持的强度，失效强度要求重新选择。
- [medium] [patch] 桌面 Alt+A 清空 RC 发起的网页历史曾停在待重发。显式传递桌面清空语义，原生快捷键验证完成清空且 RC 后续可手动提交。
## Verification
从本计划父项目运行 D:/code/SJ/mc/.venv/Scripts/python.exe -m pytest -q -rs -p no:faulthandler tests/test_local_web_chat_ui_automation.py tests/test_chatgpt_web_admission.py tests/test_worker_launcher.py tests/test_chat_tool_settings_ui_automation.py，再运行新增的任何其他专项测试。验证 wx、实际 Chrome 与真实进程存活情况。完成后保留全部变更待审。

## Auto Run Result
- 原桌面计划正式审查的十项已逐条更新并关联验证；两个延期和一个排除保留。真实个人站点仍未接入。
- chat_store.py 保护来源、快照、会话、清空及完成时间；main.py 管理在途 Worker；mc_frame_history.py 保留来源；mc_frame_remote_routes.py 处理来源和视图竞争；mc_frame_requests.py 实现异步准备、草稿保护、回填、保存重试；mc_frame_tool_settings.py 保留历史选择；web_chat_worker.py 通过已受管的 Windows 进程树执行并检查握手。
- tests/fixtures/local_web_chat_host.py 用真实宿主进程验证关闭和重启；tests/test_local_web_chat_ui_automation.py 新增 wx、并发和存储测试；tests/test_main_remote_routes.py 核对有序的远程目录及独立桌面能力，容纳历史 AGY 元数据。
- Quick 修复高1、中2，排除1，延期0。建议后续审查异步准备时多次操作与关闭的竞争。
- 最终四个目标文件加远程目录用例共 109 passed，2 skipped（缺独立 Codex runtime），51.02s，退出码0。真实个人服务与冻结包均无验证。
- 修复过程内扩大至七文件时有22个失败节点；同样22个节点在本票起点 0a7d4b6 全部复现。远程模型目录断言已修复并进入最终通过列表，其余21个非本票失败未宣称修复或重新全量通过。