---
title: '保护已受理网页回合免受旧历史覆盖'
type: 'bugfix'
ticket: ''
created: '2026-12-03'
status: 'built'
baseline_revision: '73fc36bc3cc85ea532e287384bb3725bccc45cd9'
route: 'oneshot'
route_source: 'auto'
review: 'quick'
review_source: 'pinned'
lenses_ran: [quick]
review_loop_iteration: 0
followup_review_recommended: true
context: []
warnings: []
deferred: []
---
<intent-contract>

## Intent

旧历史快照通过全量或后缀写入会丢弃刚刚认领的网页轮次，导致发送者重试时得到指向空槽位或其他项目的回执。在同一数据库事务中保留当前已受理轮次、代次与 canonical 标识，允许相同身份的合法更新。继续支持显式清空和删除。

</intent-contract>

## Implementation Notes
两个快照写入路径共用一段窄范围检查，预计实现与测试改动在一百行以内。

## Plan Change Log

## Review Triage Log

### 2026-12-03 — Quick 独立审查
- 4 项发现，high 2、medium 2，均已 patch。
- high / patch：同轮 provider 消息身份冲突曾导致旧 canonical 被重建。复用同一 canonical 判定，回放继续返回原始回执。
- high / patch：日常保存用旧内存内容发布事实，现与关闭批次一致，使用存储实际接纳的后缀。
- medium / patch：允许同轮已完成且回答不变时补齐 provider 元信息。
- medium / patch：迁移前已存在的无回执网页轮次可保留，已清空/删除且缺少存储归属的旧轮次仍被拒绝。

## Verification
使用 MC Python 跑 tests/test_chatgpt_web_admission.py，检查全量和后缀截短、替换、重启后回执、合法同轮更新及清空后的迟到写入。运行 git diff --check。
## Auto Run Result
full/suffix 快照现在保留认领槽位，正常清空/删除之后仍拒绝过期网页快照，孤悬回执返回冲突。存储与日常和关闭时的事实发布使用同一版本。tests/test_chatgpt_web_admission.py 及三条相邻历史测试合计 25 passed，94 deselected；wx 夹具退出打印 Windows 0x8001010d 诊断、pytest 退出码 0。git diff --check 通过。文件涉及 chat_store.py、mc_frame_history.py 和 tests/test_chatgpt_web_admission.py。Quick 的四条发现全部修复，无推迟或驳回。推荐外部独立审查继续验证快照归属和跨端重放。