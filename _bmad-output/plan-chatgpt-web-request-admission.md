---
title: '持久受理 ChatGPT 网页文字请求'
type: 'feature'
ticket: ''
created: '2026-12-03'
status: 'blocked'
baseline_revision: 'db868f699eadee5889665f4ca29af4860ca865ea'
route: 'full'
route_source: 'auto'
review: ''
review_source: ''
lenses_ran: []
review_loop_iteration: 0
followup_review_recommended: false
context: []
warnings: []
deferred: []
---
<intent-contract>

## Intent
MC 接收针对持久网页聊天的文字请求，原子地保存一次接收回执和一轮可派发记录。失败重试或重启可用同一发送 ID 取回原回执，不会重复追加问答。

## Boundaries & Constraints
复用 MC 的 SQLite 与远程文字入口，不修改 RC，不发布模型能力，不执行网页操作或引入浏览器依赖。对旧数据只增补 schema，不改写现有 turns 发送 ID。归属至少包含聊天、代次、客户端发送者；目标电脑以独立 store 区分。仅支持普通文字，不把附件路由改造成网页接口。

## I/O & Edge-Case Matrix
|场景|输入|结果|
|---|---|---|
|首次受理|有效网页聊天、当前 revision、发送 ID、正文与设置|一条回执、一轮 queued|
|重放|同键同内容/模型/档位|返回相同回执|
|冲突|同键但载荷改变|明确冲突，原状态完整|
|清空/删除/非网页聊天|过期或不匹配 owner|拒绝，无新回合|
|数据库异常|写入中断|所有受理写入回滚|

</intent-contract>

## Code Map
- chat_store_schema.py 首次建库和迁移共用幂等初始化。
- chat_store.py 的 _turn_owner_conn、_write_turn_conn 和 BEGIN IMMEDIATE 提供代次及事务基础；find_turn_by_client_send_id 是旧查询，缺少唯一性。
- mc_frame_remote_routes.py 的 _remote_api_message_ui 是明确文字入口，避免现有通用路由重写模型或操作前台。
- shared_terminal_routes 保持当前语义，不上线 RC 工具项。

## Tasks & Acceptance
- [x] chat_store_schema.py 加独立请求键记录。
- [x] chat_store.py 在单事务内返回旧回执或认领新轮次；防止过期请求认领新代次。
- [x] mc_frame_remote_routes.py 对专属模型和明确目标聊天执行此入口，校验并返回可读错误。
- [x] tests/test_chatgpt_web_admission.py 验证独立连接争用、故障回滚、重开、旧重复历史、跨聊与清空、删除后的迟到请求。
- Given 当前网页聊天，When 并发/重启重放同一请求，Then 回执引用一致、历史仅一轮，数据库可识别待派发。
- Given 同键异正文/设置，When 经远程入口提交，Then 返回冲突且原内容完整。
- Given 已清空/删除或模型错误，When 收到旧请求，Then 不重建历史、覆盖草稿或派发任务。
- Given 老记录重复发送 ID，When 更新 schema，Then 可重开且原数据不变。

## Implementation Notes

## Plan Change Log

## Review Triage Log

## Verification
使用项目测试环境执行新增用例和相邻远程消息/存储测试，并检查 git diff --check。

## Auto Run Result

Status: blocked
Blocking condition: implementation verification failed

新增 18 个入口与存储用例通过，独立运行确认；相邻三套合计 145 通过、5 个基线可复现失败。清空前后的 canonical ID 复用已修正。额外的历史一致性验收在真实临时库中失败：接受请求后执行 replace_turns_from(chat_id, [], start_index=0)，重放返回同一回执但持久回合数为 0。保留源码和测试供用户指定的独立审查以及之后的修复轮使用。本轮未执行内置快速审查或提交。
## Code Review

### 2026-12-03

正式 thorough，基线 db868f6 至 a4e9b84；4 个镜头完成。0 decision-needed，9 patch，3 defer，2 rejected。受理为按钮/Worker 尚未上线的基础能力，本轮不以远端推理结果作为验收。

- [x] [Review][Patch] 高：跨代快照通过当前槽位后，清空前的普通尾轮复活；同代批次中的失效槽位会吞掉有效终答。SQLite 复现先清空再受理 new，旧快照恢复为 new、old legacy；有效终答加 stale 槽位保存返回 [] 后仍 queued。明确来源代次、区分过期和部分有效写入，日常入口不能把未保存数据清除脏标志。 [chat_store.py:1609]
- [x] [Review][Patch] 高：终答身份被缺字段旧快照擦去，后续可接受冲突供应商消息 ID。SQLite 三次写入 A、缺失、B，历史记录 B，canonical 保留 A。 [chat_store.py:1619]
- [x] [Review][Patch] 中：拒绝写入后缀时，同事务较早进行的附件 starting→accepted 不能单独提交；覆盖混合快照拒绝路径。 [chat_store.py:1665]
- [x] [Review][Patch] 中：受理当前已打开聊天后，history/read 等前台读取可从旧内存漏读新轮。保证已提交记录在正规读取入口可见。 [mc_frame_remote_routes.py:1637]
- [x] [Review][Patch] 高：新受理事务使用 wx 主线程及默认 5 秒写锁等待；在受锁期间键盘和读屏阻塞。明确目标的网页写入应在前台线程外执行并保持 clear 守卫正确。 [mc_frame_remote_routes.py:788]
- [x] [Review][Patch] 中：校验同 ID 重放的持久正文与工具设置，避免有槽位和身份但正文被其他写路径改动时仍确认成功；单独验证同键异载荷与坏槽位。 [chat_store.py:1441]
- [x] [Review][Patch] 中：增加日常保存、关闭批次两个实际发布入口的回归，确认被拒快照的 failed 不进入真正 outbox，含非零 start_index 的截断与错位保护。 [mc_frame_history.py:374]
- [x] [Review][Patch] 中：增加网页模型在清空已待处理、revision 尚未变化窗口内拒绝测试。 [mc_frame_remote_routes.py:931]
- [x] [Review][Patch] 低：首发、重放及不同设备应按原始请求逐项断言 accepted、chat_id、revision、device_id、client_send_id，不能只以多个响应彼此相等判断。 [tests/test_chatgpt_web_admission.py:42]
- [x] [Review][Defer] 网页 Worker 运行中状态与部分回复的跨版本合并：此次没有生成 Worker 或可产生 running 状态的网页执行入口，应在其引入时验证单调状态与正文更新。 [chat_store.py:1619]
- [x] [Review][Defer] 正式网页客户端端到端、重启及从队列实际执行：此票仅为现有 MC 持久聊天受理，客户端和 Worker 留后续联调。 [tests/test_chatgpt_web_admission.py:22]
- [x] [Review][Defer] 清空与发布之间 race 的消息身份绑定：索引定位早已存在，持久化和独立发布并非此次新增；需并发 clear 与发布实测以定影响。 [mc_frame_history.py:483]

Rejected
- 直接恢复无任何来源的“旧网页专属模型”没有历史运行版兼容前提；允许无代次导入反而重开已清空数据路径。普通历史保存仍保留。
- 产品必须立即提供 RC 客户端/网页执行不属当前受理票，也没有宣称已完成。端到端验证记录在 defer 中。
