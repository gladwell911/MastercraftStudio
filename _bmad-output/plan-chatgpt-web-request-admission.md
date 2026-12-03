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