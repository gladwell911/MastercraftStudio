
## Deferred from: code review of plan-chatgpt-web-request-admission.md (2026-12-03)

- 网页 Worker 接入后验证 pending/running/生成中状态单调更新，正文预览不回退。
- 网页客户端与 Worker 可用时进行 MC、RC 真机端到端交付及重启测试。
- 已完成后续核验与修复：网页轮次在并发清空/重新占位后发布会错配。现在将保存时捕获的代次和 canonical 身份带入实际事实写事务校验，日常与关闭批次均有回归。
