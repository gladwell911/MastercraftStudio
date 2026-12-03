
## Deferred from: code review of plan-chatgpt-web-request-admission.md (2026-12-03)

- 网页 Worker 接入后验证 pending/running/生成中状态单调更新，正文预览不回退。
- 网页客户端与 Worker 可用时进行 MC、RC 真机端到端交付及重启测试。
- 已完成后续核验与修复：网页轮次在并发清空/重新占位后发布会错配。现在将保存时捕获的代次和 canonical 身份带入实际事实写事务校验，日常与关闭批次均有回归。

## Deferred from: code review of plan-web-desktop-vertical.md (2026-12-03)

- 真实 ChatGPT 自动问答、实际网页模型设置与历史续聊需另行解决站点接入条件和实机端到端验收。
- 冻结程序当前不含本机受控网页夹具，源码测试不能代替安装包验收。
