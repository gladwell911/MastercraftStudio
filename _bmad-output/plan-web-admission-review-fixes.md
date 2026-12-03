---
title: '修复网页文字受理正式审查发现'
type: 'bugfix'
ticket: ''
created: '2026-12-03'
status: 'built'
baseline_revision: 'a4e9b84277d1d020d36ab430eaef2c637b9774d4'
route: 'full'
route_source: 'auto'
review: 'quick'
review_source: 'pinned'
lenses_ran: [quick]
review_loop_iteration: 0
followup_review_recommended: true
context: ['{project-root}/_bmad-output/plan-chatgpt-web-request-admission.md']
warnings: []
deferred: []
---
<intent-contract>

## Intent
修复已受理网页文字回合在真实 MC 消息与历史入口的一致性、代次隔离和可见性。保持已有用户功能，范围限本轮正式审查发现。

## Boundaries & Constraints
保留同键同载荷的稳定回执及合法历史更新。远程接受请求不得占用 wx 线程等待 SQLite 写锁，不抢夺当前聊天、输入或读屏焦点。不启用浏览器、不改 RC。快照代次来自捕获快照时的聊天身份；禁止以提交时所查当前代次冒充快照代次。

## I/O & Edge-Case Matrix
|场景|输入|结果|
|---|---|---|
|跨代保存|clear 之前的混合网页与普通快照|整批旧代不写，不复活普通内容|
|同代混写|后缀有错误网页槽和其他合法完成轮次|只剔除无归属槽，合法完成可见|
|身份补齐及冲突|A 已保存，随后无 ID 旧快照，然后送 B|turn 与 canonical 均保留 A|
|附件交错|要受理的附件所属变化，快照被拒|附件 claim 不会误转 accepted|
|锁争用|远程发问时另一 SQLite 写者持锁|UI 不在等待锁的路径上或及时返回可重试状态|
|返回与读回|目标聊天持久受理后、重复回执或新消息|正常远程读取及 MC 可见内容一致，队列回执字段可核对|
|虚假旧数据|发送身份相同的存储正文/设置被改，或旧失败快照|重放明确冲突；正常保存与关闭批次不发布错误事实|
</intent-contract>

## Code Map
- chat_store.py / chat_store_schema.py：admit_chatgpt_web_request、_merge_web_snapshot、replace_turns/from、begin_clear_operation、回执记录及读取。已有 revision 来源和事务优先复用。
- mc_frame_history.py：_persist_chat_history_to_store、_persist_dirty_chat_turns 及 _write_close_batch 为正常/关闭捕获及发布入口；从所属聊天传快照代次，保护其他提供方。
- mc_frame_remote_routes.py：_remote_api_message、_remote_api_message_ui 及 state/history/read 路由。wx 持锁问题优先通过已有调度机制或窄范围即时失败处理；任何改动需解释提交后对本地和远端读者可见性的证据。

## Tasks & Acceptance
- [x] 修复上述 chat_store.py 快照合并、回执校验和事务回滚。
- [x] 修复 mc_frame_history.py 和 mc_frame_remote_routes.py 的快照归属、远端与前台可见性及锁等待。
- [x] tests/test_chatgpt_web_admission.py 以及合适的历史/远程测试通过公开路径重现并断言各个矩阵行。
- Given 两个不同代次的混合快照，When 旧写入在清空后到达，Then 无数据复活；同代一个坏槽不抹杀其他合法更新，非零偏移一致。
- Given 稳定 provider 标识和本地回执，When 缺省/冲突标识或篡改的持久载荷到达，Then 保持 canonical 一致且无法错误 ACK。
- Given clear、锁争用或附件写入失败，When 经真实远程/持久入口或 close batch 触发，Then UI 可响应、历史无错误成功通知、附件记录不误确认。
- Given 网页聊天的已受理回合，When 在 MC 及远程读取现有聊天，Then 能及时看到正确回合且阅读焦点不变。

## Implementation Notes

- 日常、迁移、关闭批次均传所属聊天捕获的 revision。保存拒绝跨代快照；同代保留已经持久化的供应商身份，只丢弃无归属网页槽。网页回执按持久正文与工具设置复核，附件 claim 仅能与同一事务内实际保存的发送者与发送 ID 一同确认。
- 保存后发布时，由保存事务捕获 canonical turn 及两种角色的 message ID。failed、execution_entry 和消息通知分别在自己的 outbox 写事务内校验所属聊天、代次、槽位、turn 和消息身份。保留其他提供方原有保存与发布入口。
- 网页消息入口沿用 wx 的清空守卫，受理连接在主线程使用 0 秒 SQLite busy timeout。提交后同步打开的目标聊天，刷新答案列表时保留选择；未打开的归档只更新目标摘要。history/read 和 state 经常规入口读回提交内容。

## Plan Change Log

## Review Triage Log

### 2026-12-03 — Quick 复核
- 4 项发现；high 2、medium 2、low 0、false 0、maybe-false 0。
- high / patch：手机与笔记本使用同一发送 ID 时失败通知折叠。两入口均将代次与设备加入失败操作身份。
- high / patch：关闭时 pending_finals 的后备发布原先只按槽位。现保存原始回执键并在提交时核对 canonical 消息。
- medium / patch：同键重试时，内存中仍在 queued 的回合可以掩盖已落盘的终答；改为读回持久回合。
- medium / patch：活跃及归档聊天摘要沿用旧 updated_at；同步真实持久时间，保留焦点及草稿。

## Verification
运行 MC 环境下的网页受理测试及受影响的历史/远程测试。记录确切命令、检查工作树 git diff --check，区分已知基线失败与新增回归。
### 实施验证记录

- `.venv/Scripts/python.exe -m pytest -q -p no:faulthandler --tb=short tests/test_chatgpt_web_admission.py tests/test_story4_review_regressions_unit.py` 最终 48 项通过，含 41 项网页受理及 7 项相邻发布回归。3 项专门在 failed、execution_entry、assistant_final 提交前清空并复用槽位；另有日常保存和关闭批次两个跨事务窗口。
- `.venv/Scripts/python.exe -m pytest -q -p no:faulthandler --tb=short tests/test_chatgpt_web_admission.py tests/test_agy_attachments_ui_automation.py::test_agy_rc_attachment_confirmation_and_message_retry_submit_once` 中四个 AGY 附件组合通过。该轮另外两个新加入的竞争探针出现失败，已在上述最终命令通过。
- 初次全套命令为 `.venv/Scripts/python.exe -m pytest -q --tb=short tests/test_chat_store_unit.py tests/test_main_history_storage.py tests/test_main_remote_routes.py tests/test_history_ui_automation.py`，248 项通过，26 项失败。把该次报告的 26 个 FAILED node ID 保存在 PowerShell 数组 `$failedCases`，隔离基线 a4e9b84 用 `D:/code/SJ/mc/.venv/Scripts/python.exe -m pytest -q --tb=short -p no:faulthandler @failedCases` 复现其中 14 项。修复归档聊天的代次来源后，现行树执行 `.venv/Scripts/python.exe -m pytest -q -p no:faulthandler --tb=short tests/test_chatgpt_web_admission.py @failedCases`，53 项通过，剩余 14 项失败的 node ID 与隔离基线完全一致。
- `git diff --check` 通过。

## Auto Run Result
正式审查的 9 条 patch 均已修复和更新。另已验证并修复原 deferred 发布竞态，其余两项留给 Worker 和真实客户端接入。内置 Quick 复核另外四条均已修复，无驳回和延期，针对并发清空与关闭后备发布仍建议后续阶段复核。

最终运行 .venv/Scripts/python.exe -m pytest -q -p no:faulthandler --tb=short tests/test_chatgpt_web_admission.py tests/test_story4_review_regressions_unit.py：54 passed。涉及 chat_store.py 的受理、合并和绑定，chat_store_execution.py 与 chat_store_notifications.py 的事实事务，mc_frame_history.py 的日常及退出保存，mc_frame_remote_routes.py 的读取投影，tests/test_chatgpt_web_admission.py 的入口和故障回归。