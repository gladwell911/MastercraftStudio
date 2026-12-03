---
title: 'ChatGPT 网页读取回填代码审查修复（11 项）'
type: 'bugfix'
ticket: ''
created: '2026-12-03'
status: 'built'
baseline_revision: 'dffcbcc343b072de7dcfc9ea9258d912ecf18281'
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
  - '_bmad-output/plan-chatgpt-web-answer-readback.md'
  - 'docs/handoff.md'
---
<intent-contract>

## Intent
逐项修复 `bmad-code-review` 在 `D:/code/sj/mc/_bmad-output/plan-chatgpt-web-answer-readback.md#Code Review` 中核实的全部 11 项缺陷（High 2 / Medium 8 / Low 1），补齐真实无参自动发现、多标签页拦截与重复读取、DOM→Markdown 边界、Worker 回收、写锁重试、内存归档刷新与端口安全校验的自动化回归测试，并勾选原计划中的审查项。

## Boundaries & Constraints
- 仅修改 `D:/code/sj/mc` 源码、测试与计划文档；不修改 RC、不打包、不更新日常 `D:/code/cx/mc` 安装包、不推送远端。
- 严格保留本机受控测试模式（`MC_LOCAL_WEB_CHAT_TEST=1`）、默认未就绪草稿保护、loopback CDP 安全边界以及禁止绕过 Cloudflare/登录墙的原则。
- 保持读屏友好：主线程绝不因 SQLite 写锁阻塞，后台回填绝不抢焦点或污染新代次状态栏。

## I/O & Edge-Case Matrix
| 审查项 / 场景 | 预期行为 |
|---|---|
| 多标签页混合 Cloudflare 挑战与未登录页，或同时含不匹配旧会话页与挑战/登录页 | 立即返回对应 `needs_manual_action`（不空等至超时，也不被旧会话的 `question_mismatch` 掩盖） |
| 正常已登录且已渲染消息节点的对话页内存在隐藏 Turnstile `input`/`iframe` | 不误判为 `cloudflare_challenge`，正常读取完整正文 |
| 无 `page_url` 重复读取第 0 轮，且 Chrome 同时打开含相同问题的多个标签页 | 利用当前轮次已保存的 `web_session.id` 锁定原会话，核对一致返回 `already_saved` 不误报 `ambiguous_session` |
| 后台读取在途时清空聊天（`revision` 递增），用户留在同一聊天窗口 | 迟到回调被事务拒绝且 `project()` 校验当前可见轮次的 `revision` 与 `client_send_id`，不污染新代次状态栏 |
| wx 主线程读取回执遇后台 SQLite 写锁，或窗口正在关闭（`_closing=True`）/ 正在清空（`_clear_pending_for`） | 主线程 `busy_timeout(0)` 快速返回不卡顿；关闭或清空中入口直接拒绝，不启动孤儿 Worker |
| 第 2 轮及以后已 `done` 轮次重复读取到不同会话 ID，或 `index > 0` 传入缺失/`None` 的 `receipt["session"]` | 已 `done` 会话不一致返回 `conflict`（不误返 `rejected`）；`index > 0` 严格校验 `receipt.get("session") == prior` |
| 流式/稳定性等待仅够完成两次采样（如 `timeout=0.5, poll_interval=0.4, stability_checks=2`）及多挂起候选页 | 休眠后允许末次采样收敛；候选页遍历与 `cdp_connect` 严格受剩余 `deadline` 约束不超支 |
| 无 `<code>` 的 `<pre>` 含装饰按钮、包装嵌套列表 `<div><ul>`、列表内嵌代码块保留空行、含括号/相对 URL 链接、行内 `strong/em/del` 边界空格、`<table>` | Markdown 准确保真：无装饰噪音、嵌套缩进正确、代码块空行保留、链接语法有效、词间空格不粘连、表格正确渲染 |
| 反复打开回答右键菜单 & Ctrl+↑/↓ 延迟刷新期间检查菜单目标 | 事件绑定在 `menu` 并 `try/finally: menu.Destroy()` 无 `ChatFrame` 泄漏；`_chat_navigation_answer_rows_deferred` 为真时返回 `None` |
| 无 `page_url` 自动发现、Worker 关闭回收、SQLite 写锁重试、内存归档未重开直接切回刷新 | 全部有独立通过的自动化测试覆盖 |
| `allowed_origins` 含端口 `0` 或 `/json/list` / `page_url` 含非法端口 | 非法端口/端口 `0` 被安全拒绝且不抛未捕获 `ValueError`，不将端口 `0` 归一化为 `80`/`443` |

</intent-contract>

## Code Map
- `chatgpt_web_reader.py`：修复项 #1（混合拦截多标签页 `needs_manual_action` 优先级）、#2（Cloudflare 选择器可见性及 `messageNodes.length === 0` 防误判）、#7（末次采样逻辑与 `candidates`/`cdp_connect` 严格 `deadline` 约束）、#8（DOM→Markdown 转换边界：无 `<code>` 的 `<pre>`、包装嵌套列表、列表内代码块空行、链接 URL 转义/解析、行内格式空格保留）、#11（安全端口解析函数捕获 `ValueError` 并拒绝端口 `0`）。
- `mc_frame_requests.py`：修复项 #3（无 `prior_session` 时回退使用当前轮次已保存 `web_session.id` 作为 `expected_session_id`）、#4（`project()` 写状态栏前核对当前可见聊天 `revision` 与目标轮次 `client_send_id`）、#5（入口增加 `_closing` 与 `_clear_pending_for(owner)` 门禁，主线程 `load_desktop_web_receipt` 使用 `with store.busy_timeout(0):`）。
- `chat_store.py`：修复项 #6（`reconcile_desktop_web_answer` 严格校验 `receipt.get("session") == prior`，且在 `status == "done"` 分支先核对既有 `web_session.id` 与 `answer_md` 返回 `already_saved`/`conflict`，仅对 `unknown` 执行 `prior` 拒收）。
- `mc_frame_answers.py`：修复项 #9（`_show_answer_menu` 改为 `menu.Bind(...)` + `try/finally: menu.Destroy()`；`_selected_chatgpt_web_readback_target` 入口增加 `_chat_navigation_answer_rows_deferred` 保护）。
- `tests/test_chatgpt_web_answer_readback.py`：修复项 #10 及全部修复回归（无 `page_url` 自动发现、多标签页 `ambiguous_session`、混合 Cloudflare/登录门禁、隐藏 Turnstile 放行、无 `page_url` 重复读取第 0 轮、第 2 轮重复读取 `conflict`、清空后不污染状态栏、主线程 `busy_timeout(0)` 与 `_closing`/`_clear_pending_for` 门禁、末次采样收敛、DOM→Markdown 复杂边界含表格、右键菜单绑定不泄漏与延迟导航保护、Worker 进程关闭回收、SQLite 写锁重试、内存归档不经 `_load_state` 切回刷新、非法/0 端口校验）。
- `_bmad-output/plan-chatgpt-web-answer-readback.md`：在 `## Code Review` 中将 11 项全部勾选 `[x]` 并标注修复结果。

## Tasks & Acceptance
1. 修复 `chatgpt_web_reader.py` 的 #1、#2、#7、#8、#11。
2. 修复 `chat_store.py` 的 #6。
3. 修复 `mc_frame_requests.py` 的 #3、#4、#5 与 `mc_frame_answers.py` 的 #9。
4. 扩展 `tests/test_chatgpt_web_answer_readback.py` 覆盖 #10 与全部 11 项矩阵边界，并勾选 `plan-chatgpt-web-answer-readback.md` 中的 11 项审查发现。

### Acceptance Criteria (Given / When / Then)
- Given 审查核实的全部 11 项场景，When 运行更新后的 `tests/test_chatgpt_web_answer_readback.py` 与既有网页回归套件，Then 所有 11 项修复对应的断言均实际执行并通过，既有功能无任何回归。

## Verification
在 `D:/code/sj/mc` 根目录使用 `.venv/Scripts/python.exe` 串行运行：
```powershell
.venv/Scripts/python.exe -m pytest -q -rs -p no:faulthandler tests/test_chatgpt_web_answer_readback.py tests/test_local_web_chat_ui_automation.py tests/test_chatgpt_web_admission.py tests/test_worker_launcher.py tests/test_chat_tool_settings_ui_automation.py tests/test_main_remote_routes.py::test_remote_model_list_returns_visible_combo_order
```

## Auto Run Result
- **Summary**: 已逐项修复 `bmad-code-review` 核实的全部 11 项缺陷（High 2 / Medium 8 / Low 1），并在 `plan-chatgpt-web-answer-readback.md` 中勾选全部审查条目。
- **Files changed**:
  - `chatgpt_web_reader.py`: 修复多标签页混合拦截门禁优先级（#1）、Cloudflare 选择器可见性与消息节点防误判（#2）、末次采样收敛与严格 `deadline` 约束（#7）、DOM→Markdown 边界保真（#8）及安全端口解析拒绝 0/非法端口（#11）。
  - `chat_store.py`: 修复 `reconcile_desktop_web_answer` 对 `receipt["session"] == prior` 的严格校验及第 2 轮起已 `done` 轮次会话冲突返回 `conflict`（#6）。
  - `mc_frame_requests.py`: 修复第 0 轮重复读取回退使用 `web_session.id` 锁定会话（#3）、`project()` 校验当前可见轮次代次与 `client_send_id` 防状态栏污染（#4）、入口增加 `_closing`/`_clear_pending_for` 门禁及主线程 `busy_timeout(0)` 防写锁阻塞（#5）。
  - `mc_frame_answers.py`: 修复右键菜单改用 `menu.Bind` + `try/finally: menu.Destroy()` 防泄漏，以及 `_selected_chatgpt_web_readback_target` 增加 `_chat_navigation_answer_rows_deferred` 保护（#9）。
  - `tests/test_chatgpt_web_answer_readback.py`: 扩展至 8 项回归，完整覆盖无 `page_url` 自动发现、多标签页拦截与歧义、隐藏 Turnstile、Worker 回收、写锁重试、内存归档直切刷新与表格/复杂 Markdown 等全部 11 项矩阵边界（#10）。
  - `_bmad-output/plan-chatgpt-web-answer-readback.md`: 勾选全部 11 项审查条目 `[x]`。
- **Review**: none, no lenses launched（本轮为针对独立审查结论的修复轮）。
- **Verification**:
  - 串行复跑完整验证命令：115 passed, 2 skipped, 2 failed（57.70s）。新增 `tests/test_chatgpt_web_answer_readback.py` 8/8 全部通过；2 skipped 为独立 Codex 运行时用例；2 failed 为既有两条 `press_alt_a` 用例在当前无交互式前台桌面会话返回 `GetForegroundWindow() == None`（前置逻辑全通）。
- **Residual risks**:
  - 真实 `chatgpt.com` 单条带唯一标记的端到端实测仍需用户在可见专用 Chrome 窗口完成 Cloudflare 验证与登录后执行。
  - 两条依赖系统前台窗口的 `press_alt_a` 既有回归需在已解锁交互式桌面会话复跑确认。
