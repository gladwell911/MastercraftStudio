---
title: '修复 MC 与 RC 无障碍及 AGY 独立审查问题'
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
context: ['{project-root}/AGENTS.md', '{project-root}/GLOSSARY.md', '{project-root}/_bmad-output/implementation-artifacts/plan-mc-rc-accessibility-agy-20261130.md', '{project-root}/../rc/AGENTS.md']
warnings: ['multiple-goals']
deferred: []
baseline_revision: 'aeb3bddf1f8f08e4ecc06ffb22c119c2a42cd776'
---

<intent-contract>

## Intent

修复第三步 dog 使用 bmad-code-review 独立审查确认的 MC 与 RC 功能问题，保留上一份计划的所有行为和部署边界。实现只覆盖已核实的回归与与其直接对应的验收。RC 对照提交为 `ae5e6bb03edd072da96ec9a8eac0c213981502f0`，既有 RC `_bmad` 权限异常排除。

## Boundaries & Constraints

- 中文执行过程和最终原文继续分流。正式回合终答、已读和完成通知只由原有持久事实发布。
- AGY 追加只有在原生可靠确认后才记为已受理并播放发送音。最终失败状态能被正确的手机草稿接收；不同聊天、来源、清除代次或已经编辑的新草稿互不覆盖。
- 手机模块保活期间后台数据可以更新。播报、震动、焦点和自动滚动依当前可见页面执行。
- 保留既有设备录音、终包、有效迟到终答、提取文件行为和原生历史。测试使用隔离数据，不替换日常安装或重启日常 MC。

</intent-contract>

## Tasks & Acceptance

1. `agy_execution.py`、`agy_history.py`、`mc_frame_agy.py`、相关终答与历史用例。给定一个明确 final 的首片加同消息无标记尾片，及 commentary 后接无标记的正文，在提供方正常结束并持久化时，合成源正文完整。阶段明确时区分过程与终答；身份、阶段均不足时保守保留原文，使用同一规则处理实时与回放，原生终答 ID 指向实际正文。给定不含时间戳的首问、同回合追加、终答，重放给两端可用的稳定顺序，终答归属保持首问。
2. `agy_acp.py`、`mc_frame_agy.py`、`mc_frame_remote_routes.py`、RC `lib/main.dart` 与适用协议模型、加入定向共享终端和 RC 用例。对无可靠请求关联的文字回显，字符前缀与消息 ID 不能提前确认其他提交。用可信请求关联或成功请求响应完成一次受理；不同请求不得共享一个原生回显造成两次音效。针对等待中的 RC 追加，协议或当前状态保留一个按提交标识与当前 owner 关联的可确认结果，使接受时清掉等待状态，明确拒绝时在原草稿仍安全可恢复的情况下复原文字并反馈。覆盖重复、拒绝、切换来源、清除和新草稿。
3. `chat_client.py`、`mc_frame_requests.py`。保留合法中文全角空格、普通 Unicode 空白和正常文字，继续拒绝不属于文本的 NUL、控制字节和无效编码。多个分别有效的附件合计超出发送预算时，报告总预算错误且保留选择；只隔离实际不可读取的文件。用 UTF-8、UTF-16 BOM、GB18030 同一内容和组合超限用例验证原文件不改。
4. `shared_terminal_routes.py` 与 `chat_store_execution.py`。AGY CLI watch 先限制原有可视事件及它依赖的工具事件，再对合并结果取最后 50 个。给定 50 条以上隐藏项，较早且仍在可见窗口的公开步骤、错误、工具记录仍可查。页面过滤、隐私标记和其他工具的默认行为保留。
5. RC `lib/main.dart` 与 `lib/visible_execution_observer.dart`。切换到笔记或文件后，前台聊天的在途回调继续维护数据，但不弹出无障碍播报、震动或改变滚动位置；切回正确页面再按现有语义刷新焦点。初次聚焦正文尚未成功就切出时，返回后可以重试同一首行，用户主动聚焦的节点优先。持续慢于每秒轮询的执行请求，不让单次 `settled` 等待被后续轮询无限延长；owner 换代的待重试仍能恢复。分别加可失败的定向测试。
6. RC `lib/notes_thread_page.dart`、`lib/notes_repository.dart`、`lib/notes_models.dart`。新标题或条目使用本次交互内稳定身份，SQLite 的正常读取入口复用同一条目投影。给定同一笔记快速两次保存，原条目 ID 不重建、不生无故墓碑，较早结果不覆盖较新草稿；一条已同步的多行条目仍以一个焦点读出整条内容。加入窄的 SQLite 和页面竞态回归。
7. 只更新因本轮改变而过时的直接验收。定向核对 RC `test/chat_list_page_test.dart`、`integration_test/notes_acceptance_test.dart`、`integration_test/remote_ui_regression_test.dart` 与 MC `tests/test_file_manager_ui_unit.py`。覆盖独立钩子重建后的松键及 MC 发送的 AGY 问答排序字段进入 RC 模型。留存证据，基线无关测试夹具和平台受限项照实报告。

## Implementation Notes

- 独立审查四视角完成。确认 2 项 high 和 9 项 medium，上述第 7 项是直接验收缺口。供给方已明确 end_turn 而 SQLite 写失败、设备原生 API 永不返回的处理，以及旧审批撤销行为没有证实属于本次新增回归，遵循既有合同。
- 重新检测时实体 Android 已连接。可用独立包名和隔离数据做真机验收；不要调用会覆盖日常包的测试安装。若因工具或设备状态未能验收，按现有真机/模拟器边界记录。
- 在实体机的隔离调试候选中，长回复原地补齐后语义标签为 11,232 字符并包含尾标；调用实际 Android 无障碍桥观察到打开回答详情自动聚焦正文首节点，原生返回 true。使用了该轮 RC 源码快照、不同的 APK applicationId 和临时 Flutter 依赖解析。未验收读屏实际发音、实体双指导航或正式通知全链。
- 实体测试期间，Flutter 测试工具从 shell 卸载了日常 RC，而隔离候选另用包名。Android PackageManager 日志可复核 14:09:17 的正式包卸载。已使用 11 月 28 日正式配置 APK 恢复，设备回读与本机 APK 哈希相同。启动后台式机已连接，聊天列表和笔记页分别重新出现 9 条和 6 条可见内容，通知权限已授予。笔记本当时正在重连。系统无可用恢复集，手机独有数据无法验证恢复。临时测试包和工作树已清；日常 MC 未重启。
- 独立工程师复跑 MC 定向 179 项通过，RC 模型、列表、笔记和精确 widget 共 55 项通过。独立探针复现同 ID 晚标记回归及 commentary 后无标记死角，修补后同 ID 的三个纯 Python 探针对照和最后 11 项 pytest 通过。设备日志和 NATS 最终回环 2 项证据已复核。
- 用户确认笔记本没开机，本次无须验收笔记本连接。

## Plan Change Log

## Review Triage Log

### 2026-11-30 — 修补快速复核

- verdicts: 5 findings — high 3, medium 2, low 0, false 0, maybe-false 0
- findings:
  - `high` `patch` 同 ID 正文首片后又出现无 ID 尾片时终答被截断 — 独立三个片段的探针确认组装丢首片和原生 ID。
  - `medium` `patch` 活动 AGY 回合内的独立排队提问会停在追加等待状态 — RC 通过运行状态推测发送类型，正常权威问题行没有追加回执。
  - `medium` `patch` 合法 GB18030 空白附件仍被拒 — U+3000、U+2003 和换行通过字符检查后仍被中文汉字检查隔离。
  - `high` `patch` 笔记同步阻塞后续本地持久化 — 线程页将本地写入串行在等待网络同步的整个回调之后，复核了真实 NotesPage 调用。
  - `high` `defer` 实体设备测试工具违反日常与候选隔离 — 已恢复正式 APK 和服务端可见内容；系统无备份，手机独有数据暂无恢复路径。这是验收操作产生的损失，不由源码补丁修复。

## Verification

- MC 串行运行相关 `test_agy_shared_terminal.py`、`test_agy_native_history.py`、`test_execution_projection.py`、`test_agy_terminal_durability.py`、附件与文件窗口、钩子及语音受影响的定向用例。窄运行 AGY/Codex 本地 NATS 相容性，使用仓库 NATS 绝对可执行路径。
- RC 定向运行模型/缓存、笔记仓库、聊天列表语义、底部模块、执行观察者、追加状态和受影响的 `widget_test.dart` 精确用例。分析改动 Dart 文件。视设备条件运行隔离 Android 定向，当前日常包不更换。
- 两仓用各自基线审查实际差异和 `git diff --check`，已知基线失败只在现有证据覆盖的相同路径记作旧问题。临时产物和独立核对证据按任务范围归档。

## Auto Run Result

- 独立审查确认的 2 项 high 和 9 项 medium 已修补。MC 调整 ACP 消息归属、终答分片、回放顺序、追加结果、附件预检与 watch 分页。RC 调整提交结算、可见性与焦点、观察者刷新、笔记条目和同步竞态。
- 这一轮快速复核的 2 项 high 和 2 项 medium 源码问题已修，涵盖含匿名尾片的终答、独立排队问题状态、空白文本、笔记 SQLite 与 CouchDB 解耦。实体测试事故作为已记录的操作问题处理，正式 APK 和已同步可见数据已恢复，手机独有数据无可用系统恢复集。
- 独立针对验证 MC 179 项通过，RC 55 项通过，另有最终同改动的 MC 10 项和 RC 8 项通过。真实本地 NATS 回环 2 项通过，Dart 定向分析退出 0，报告中的 info 来自既有代码。两仓 diff 检查通过。广组 236 通过，5 项失败均有基线复现证据。
- 残余验收限于实际 AGY 服务的其他分片形态、实际读屏出声、双指手势、正式通知和物理 Ctrl。实体首正文原生焦点和长正文语义已有隔离构建证据。用户确认笔记本未开机，本轮不测该连接。本轮新源码未安装到日常应用。
