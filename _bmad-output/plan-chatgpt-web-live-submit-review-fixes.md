---
title: 'MC 直连 ChatGPT 网页提问代码审查修复（18 项）'
type: 'bugfix'
ticket: ''
created: '2026-12-03'
status: 'built'
baseline_revision: 'd06bd2bfa77153c36c11d9735ad7affe7db35dd3'
route: 'full'
route_source: 'auto'
review: 'none'
review_source: 'pinned'
lenses_ran: []
review_loop_iteration: 0
followup_review_recommended: false
warnings: []
deferred: []
context:
  - '_bmad-output/plan-chatgpt-web-live-submit.md'
  - 'docs/handoff.md'
---
<intent-contract>

## Intent
逐项修复 `bmad-code-review` 在 `D:/code/sj/mc/_bmad-output/plan-chatgpt-web-live-submit.md#Code Review` 中核实的全部 18 项问题（含已明确裁决的 1 项 `decision-needed` 与 17 项 `patch`：High 6 / Medium 9 / Low 3），补齐真实性测试与测试隔离防误发保护，并勾选原计划中的全部审查项。

## Design Decision for Item #1 (`decision-needed`)
对于两阶段 `admit -> send` 之间在零 DOM 派发前（`dispatched=False`）发生的 pre-dispatch 失败：
- **不物理删除已入库轮次**，保持 `canonical_turns` 与 `chatgpt_web_requests` 单调与完整；
- 在 `chat_store.py` 新增受保护事务 `mark_desktop_web_undispatched_failed(receipt, error)`：仅当目标轮次为 `request_status == "unknown"` 且身份与代次匹配时，在同一 `BEGIN IMMEDIATE` 事务中将其更新为 `request_status="failed"`、`web_undispatched=True`、`request_error=error`；
- 更新 `chat_store.py::_desktop_web_previous_session`（及 `mc_frame_requests.py` 预检）：反向跳过明确标记为 `request_status == "failed" and web_undispatched is True` 的未派发失败轮，回溯上一条已确认 `done` 轮次（若无则视为首轮 `prior=None`），从而绝不永久锁死该聊天；
- 在 `mc_frame_requests.py` 回调 `project()` 中：当明确 `dispatched is False` 且原聊天仍为当前可见、同代次且 `input_edit` 当前为空时，自动恢复原始草稿 `draft` 并提示错误原因。

## Boundaries & Constraints
- 仅修改 `D:/code/sj/mc` 源码、测试与计划文档；不修改 RC、不打包、不更新日常 `D:/code/cx/mc` 安装包、不推送远端。
- 严格保证测试套件绝不意外连接到用户本机 `127.0.0.1:9222` 线上已登录 Chrome 并发送测试文字。
- wx 主线程绝不执行同步 CDP 网络探测；保持读屏友好与既有 `test_unconfigured_preserves_draft` 等全部回归通过。
- 严禁绕过 Cloudflare/登录墙；不依赖系统剪贴板。

## I/O & Edge-Case Matrix
| 审查项 / 场景 | 预期行为 |
|---|---|
| #1 `admit -> send` 间零 DOM 派发失败（`dispatched=False`） | 事务标记 `request_status="failed"` + `web_undispatched=True`，不破坏 `canonical_turns`；若仍在原聊天且输入框为空则恢复草稿；后续提问可正常继续不锁死聊天 |
| #2 真实 ProseMirror `contenteditable` 填入多行/中文文本 | 单一规范输入路径，绝不先手写 DOM 再派发 `beforeinput(insertText)`；验证编辑器最终文本精确等于提问内容且不重复两遍 |
| #3 空输入框初始无 `send-button`（异步渲染或仅显示语音按钮） | 无论 `hasSendButton` 为 `False` 还是 `sendEnabled` 为 `False`，均短暂轮询等待按钮出现/启用，仍不可用时走 `Input.insertText` 回退再点击发送，最后才尝试 Enter |
| #4 聊天 A 与聊天 B 并发提交 | MC 追踪在途占用 `target_id` 并通过 `excluded_target_ids` 传入 `prepare`（且在新建空白页认领时避免并发冲突），B 自动新开独立标签页，绝不串会话或误报 `page_busy` |
| #5 `send` pre-dispatch 预检（新聊 & 续聊） | `exp_session is None` 时检查并拒绝已有 `resolvedSessionId` 或 `turns` 的页面；按 `pre_info` 同步校验 `prior_turn_count` |
| #6 SPA 页面加载（续聊 `/c/<id>` 异步拉历史、冷开新页慢 hydrate） | 续聊重开 `/c/<id>` 等待历史 `turns` 加载完成或明确超时（避免 `prior_turn_count=0` 提前返回）；新开页 `composer_grace` 按剩余 `deadline` 给予充分等待窗口 |
| #7 测试环境隔离本机 `127.0.0.1:9222` | `tests/conftest.py` 默认隔离 `MC_CHATGPT_CDP_URL` / `MC_CHATGPT_ALLOWED_ORIGINS`、默认 CDP 探测与 `_PROBE_CACHE`；`_probe_env_key()` 纳入 `DEFAULT_CDP_URL`，杜绝测试连上用户线上 Chrome |
| #8 `_cdp_insert_multiline_text` 的 `Shift+Enter` 换行回退 | 补齐 `char`（或正确 `keyDown` 换行参数）事件并在真实 Chrome 测试中验证多行文本换行完整保留 |
| #9 `findComposer` / `findSendButton` 选择器收窄 | 通用 `button[type='submit']` 限定在 `composerEl.closest('form')`；兜底 `textarea[placeholder]` 排除 `[data-message-author-role]`、`<nav>`、`<aside>`、`[role='dialog']` |
| #10 非对话子路径（`/gpts`、`/library` 等） | 仅将新对话首页路径（如 `/`）视为可复用 `blank_pages`，跳过非首页子路径并 `Target.createTarget` 新开首页 |
| #11 wx 主线程零同步网络探测 | `web_chat_worker` 提供后台异步探测刷新 + 主线程纯读缓存；`mc_frame_tool_settings.py`（切工具/聚焦模型框/窗口激活）触发后台刷新并用 `wx.CallAfter` 更新组合框与状态栏；主线程永不发同步 `urllib` 请求 |
| #12 模式判定无 TOCTOU | 单次原子快照返回 `(active_mode, reason)`；未开启 `MC_LOCAL_WEB_CHAT_TEST=1` 时绝不穿透返回 `local_fixture` 目录或文案 |
| #13 `project()` 在 `receipt is None` 分支校验 `revision` | 校验当前内存与 SQLite（`busy_timeout(0)`）的 `revision` 仍等于发起时 `revision`，清空后旧代次 `prepare` 失败不污染新代次状态栏 |
| #14 `admit()` 的 `finally` 仅移除自身占位 | 改为 `if preparations.get(owner) is ready: preparations.pop(owner, None)` |
| #15 测试补全 | 真实 `_on_close` / `_start_close_producers` 关闭回收、无环境变量默认 `DEFAULT_CDP_URL` 自动发现、延迟渲染发送按钮 / `Input.insertText` 多行与 Enter 回退、同会话重复相同问题、多聊天并发提交、`prepare` 期间清空代次隔离 |
| #16-#18 低危细节 | `saw_incomplete = False`；纯空白 `MC_CHATGPT_CDP_URL` 回退 `DEFAULT_CDP_URL`；`DesktopWebSubmitWorker` 超时改为 `prepare_timeout + submit_timeout` |

</intent-contract>

## Code Map
- `chat_store.py`：新增 `mark_desktop_web_undispatched_failed(receipt, error)`；更新 `_desktop_web_previous_session` 跳过明确 `web_undispatched` 失败轮；更新 `_merge_web_snapshot` 保护 `web_undispatched` 字段。
- `chatgpt_web_reader.py`：修复 #2、#3、#4（`excluded_target_ids`）、#5、#6、#8、#9、#10、#16、#17，并在 `send_and_read_chatgpt_web_turn` 返回中明确携带 `dispatched: bool`。
- `web_chat_worker.py`：修复 #7（`_probe_env_key` 含 `DEFAULT_CDP_URL` 及可禁用的测试默认探测保护）、#11（后台异步探测刷新 + 主线程非阻塞纯读缓存）、#12（原子 `(mode, reason)` 快照，绝不穿透暴露 `local_fixture`）。
- `mc_frame_tool_settings.py`：切到 `chatgpt_web` / 聚焦模型框时异步触发 `_request_chatgpt_web_catalog()` 并在完成后刷新组合框与状态栏（保持主线程零同步 I/O）。
- `mc_frame_requests.py`：修复 #1（`dispatched=False` 调 `mark_desktop_web_undispatched_failed` 并安全恢复草稿）、#4（追踪在途 `target_id` 与空白页并发互斥，向 `prepare` 传 `excluded_target_ids`）、#11（主线程不阻塞）、#12（单次原子模式快照）、#13（`receipt is None` 校验 `revision`）、#14（`finally` 仅移除自身 `ready`）、#18（Worker 看门狗 `timeout=prepare_timeout + submit_timeout`）。
- `main.py`：初始化 `self._desktop_web_active_targets = set()`（及窗口激活或关闭联动如需），保持 `self._desktop_web_workers` 在 `_start_close_producers` 中正常回收。
- `tests/conftest.py`：在 `disable_system_hooks` 默认隔离 `MC_CHATGPT_CDP_URL`、`MC_CHATGPT_ALLOWED_ORIGINS`、`DEFAULT_CDP_URL`（或测试探测门禁）与 `web_chat_worker.invalidate_probe_cache()`。
- `tests/test_chatgpt_web_live_submit.py`：补齐全部 #1–#18 的真实 Chrome/CDP/wx/SQLite 回归验证。
- `_bmad-output/plan-chatgpt-web-live-submit.md`：在 `## Code Review` 中勾选全部 18 项 `[x]` 并写明修复结果。

## Tasks & Acceptance
1. 修复 `chat_store.py`（#1）。
2. 修复 `chatgpt_web_reader.py`（#2、#3、#4、#5、#6、#8、#9、#10、#16、#17）。
3. 修复 `web_chat_worker.py`、`mc_frame_tool_settings.py`、`mc_frame_requests.py`、`main.py`（#1、#4、#7、#11、#12、#13、#14、#18）。
4. 更新 `tests/conftest.py`（#7）并扩展 `tests/test_chatgpt_web_live_submit.py`（#15 及全部 18 项矩阵），勾选 `plan-chatgpt-web-live-submit.md` 全部审查项。

### Acceptance Criteria (Given / When / Then)
- Given 审查核实的全部 18 项问题，When 运行完整网页验证套件，Then 全部新增与既有测试（除无前台窗口限制的 2 条 `press_alt_a` 与 2 条 Codex 跳过项外）全部通过，且即使本机 `127.0.0.1:9222` 运行已登录 Chrome，普通测试也绝不会连接或误发到该浏览器。

## Verification
在 `D:/code/sj/mc` 根目录使用 `.venv/Scripts/python.exe` 串行运行：
```powershell
.venv/Scripts/python.exe -m pytest -q -rs -p no:faulthandler tests/test_chatgpt_web_live_submit.py tests/test_chatgpt_web_answer_readback.py tests/test_local_web_chat_ui_automation.py tests/test_chatgpt_web_admission.py tests/test_worker_launcher.py tests/test_chat_tool_settings_ui_automation.py tests/test_main_remote_routes.py::test_remote_model_list_returns_visible_combo_order
```

## Auto Run Result
- **Summary**: 已逐项修复 `bmad-code-review` 核实的全部 18 项问题（含 1 项已裁决的未派发失败处理与 17 项 patch：High 6 / Medium 9 / Low 3），补齐真实性回归与测试环境 CDP 隔离保护，并勾选原计划全部审查条目。
- **Files changed**:
  - `chat_store.py`: 新增 `mark_desktop_web_undispatched_failed` 与 `load_desktop_web_continuation_state`，`_desktop_web_previous_session` 跳过明确未派发失败轮、`_merge_web_snapshot` 保护 `web_undispatched` 字段（#1）。
  - `chatgpt_web_reader.py`: 修复 ProseMirror 重复输入（#2）、空框延迟 `send-button` 等待与 `Input.insertText` 回退（#3）、`excluded_target_ids` 并发标签页隔离（#4）、`send` pre-dispatch 新聊旧会话检查与 `prior_turn_count` 同步（#5）、SPA 续聊历史与冷开新页等待窗口（#6）、`_cdp_insert_multiline_text` 换行事件（#8）、选择器收窄（#9）、仅首页路径复用 `blank_pages`（#10）、`saw_incomplete = False`（#16）、纯空白 `MC_CHATGPT_CDP_URL` 回退默认端口（#17）。
  - `web_chat_worker.py` / `mc_frame_tool_settings.py` / `main.py`: 实现原子 `(mode, reason)` 快照防 TOCTOU（#12）、后台异步探测与主线程 `allow_network=False` 零阻塞（#11）、`_probe_env_key` 纳入 `DEFAULT_CDP_URL`（#7）及窗口激活刷新、在途标签页互斥锁与集合（#4）。
  - `mc_frame_requests.py`: 接入 `dispatched=False` 未派发失败标记与安全恢复草稿（#1）、在途 `target_id` 追踪与空白页互斥（#4）、`receipt is None` 校验 `revision`（#13）、`admit()` `finally` 仅移自身占位（#14）、Worker 看门狗计入 `prepare_timeout`（#18）。
  - `tests/conftest.py`: 默认隔离 `MC_CHATGPT_*`、`DEFAULT_CDP_URL` 与 `_PROBE_CACHE`，防止测试连上用户线上 Chrome 误发文本（#7）。
  - `tests/test_chatgpt_web_live_submit.py`: 扩展至 29 项端到端回归，覆盖全部 18 项审查发现与真实关闭回收、无环境变量自动发现、回退输入/回车、同问续聊、并发提交及 `prepare` 期清空隔离（#15）。
- **Verification**:
  - 串行运行完整验证套件：`144 passed, 2 skipped, 2 failed`（124.91s）。新增 `tests/test_chatgpt_web_live_submit.py` 29/29 与 `tests/test_chatgpt_web_answer_readback.py` 8/8 全部通过；2 skipped 为独立 Codex 运行时，2 failed 为既有两条 `press_alt_a` 在无前台桌面会话返回 `GetForegroundWindow() == None`。
