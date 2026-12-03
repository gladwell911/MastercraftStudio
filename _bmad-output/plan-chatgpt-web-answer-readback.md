---
title: '从 ChatGPT 网页读取回答并回填 MC'
type: 'feature'
ticket: ''
created: '2026-12-03'
status: 'built'
baseline_revision: '147d9e3255bf4ae8e046674d96209576deb39dd6'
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
  - 'docs/handoff.md'
  - '_bmad-output/plan-web-desktop-vertical.md'
---
<intent-contract>

## Intent
在关闭本机测试模式（`MC_LOCAL_WEB_CHAT_TEST` 未启用）的前提下，为 MC 桌面提供从 `chatgpt.com` 网页读取已生成回答并回填原提问轮次的能力：通过独立受管 Worker 经本机 Chrome DevTools Protocol (CDP) 只读核对网页会话与目标提问，等待生成完成并提取保留段落、列表、链接与代码块的完整 Markdown 正文，复用 MC 既有受保护事务、回答列表与详情入口将正文精确写入原轮次一次，读取期间切聊保留草稿与键盘焦点，重复读取核对原记录不新增重复回答。

## Boundaries & Constraints
- 仅修改 `D:/code/sj/mc` 源码与测试；不修改 RC、不打包、不更新日常 `D:/code/cx/mc` 安装包、不推送远端。
- 严格保留本机受控测试模式（`MC_LOCAL_WEB_CHAT_TEST=1`）和默认未就绪草稿保护（关闭本机测试模式直接普通发送时，仍返回未就绪并保留草稿、不建轮，保持既有 `test_unconfigured_preserves_draft` 等全部回归通过）。
- 仅连接显式允许的本机 loopback CDP 端点（`127.0.0.1` / `localhost`）；绝不访问用户日常 Chrome 配置，不关闭非本任务创建的共享 Chrome 实例或已有标签页。
- 严禁尝试绕过、点击、自动解决或规避登录墙、Cloudflare 挑战或任何反机器人验证；检测到登录/验证页时立即暂停并返回明确的人工处理状态，原轮次保持 `unknown`（待核对）。
- 不依赖操作系统剪贴板提取回答正文；不向日志输出凭据或私密正文。
- 面向读屏用户的 wxPython 桌面交互：后台读取和回填绝不抢焦点、绝不自动切换当前聊天、绝不清空当前聊天草稿，无可见变化时不触发无谓重绘。

## I/O & Edge-Case Matrix
| 输入 / 场景 | 预期行为 |
|---|---|
| 目标 `chatgpt.com` 对话页已生成完整回答（含多段正文、列表、链接、代码块、唯一尾标），会话与问题匹配 | 只读提取完整 Markdown，通过受保护事务写入原轮次一次（`request_status="done"`），保存 `web_session` 与 `answer_at`，更新回答列表与详情 |
| 目标回答仍在流式生成（存在停止按钮或 streaming 状态或正文仍在变化） | 有界轮询等待直至生成结束且正文稳定；完成后回填；若超时仍未完成则返回待核对，原轮次保留 `unknown` |
| 页面处于 Cloudflare 挑战（如“请稍候…”/“Just a moment”）或未登录状态 | 立即停止读取并返回 `needs_manual_action`，不绕过挑战，原轮次保留 `unknown` |
| 网页会话 ID 与同聊前一轮已绑定会话不一致，或页面内问题不匹配 / 存在同问题歧义 | 拒绝回填，返回未确认原因，原轮次保留 `unknown` |
| 读取期间用户切到另一聊天 B 并编辑草稿、焦点停在输入框 | A 的回答落库并归属原轮次，不切回 A，B 的草稿与键盘焦点完全不变；切回 A 或重启重开历史均可读取完整正文与详情 |
| 对已回填（`done`）的同一轮次重复触发读取 | 核对原记录与会话/正文；一致时提示已回填且数据库仍仅一份回答，不一致时报告冲突且不覆盖原回答 |
| 读取完成前原聊天被清空（revision 递增）或删除 | 迟到读取结果被事务拒绝，不恢复旧历史或污染新代次 |
| 未开启 `MC_LOCAL_WEB_CHAT_TEST` 时直接普通发送 | 保持既有未就绪提示与草稿保护，不建轮，既有回归全部通过 |

</intent-contract>

## Code Map
- `chatgpt_web_reader.py`（新增）：本机 loopback CDP 校验与客户端封装、`chatgpt.com` 页面发现与会话/问题匹配、挑战/登录/流式生成状态判定、HTML/DOM 到 Markdown 结构化提取（保留段落、标题、有序/无序嵌套列表、链接、行内代码、带语言围栏代码块、引用与表格），以及独立 Worker CLI 入口。
- `worker_launcher.py`：新增 `--read-chatgpt-web` 子命令路由，转发到 `chatgpt_web_reader.main()`。
- `web_chat_worker.py`：复用 `start_windows_process`（Windows Job Object）提供受管 `DesktopWebReadWorker`（或委托 `chatgpt_web_reader`），确保正常关闭与宿主异常退出时子进程与句柄干净回收。
- `chat_store.py`：新增受保护事务 `reconcile_desktop_web_answer(receipt, result)`（复用 `chatgpt_web_requests` + `canonical_turns` + `turns` 校验），支持从真实网页回填 `unknown` 原轮次、保留原 `web_session` 连续性校验、显式记录未披露的网页设置，并在原轮次已为 `done` 时执行幂等核对/防重复写入与冲突保护。保持 `admit_chatgpt_web_request` 与 `complete_desktop_web` 既有签名和语义兼容。
- `mc_frame_requests.py`：新增后台读取回填调度 `_read_chatgpt_web_answer_for_turn(chat_id, turn_index, ...)`（含同轮次防并发重入、SQLite 写锁有界重试、切聊保草稿/焦点、复用 `_show_admitted_web_turn` 刷新、关闭时回收 worker）。
- `mc_frame_answers.py`：在 `_show_answer_menu` 为 `chatgpt_web/main` 轮次补充「从 ChatGPT 网页读取回答」入口，并确保详情查看器与回答列表正确指向回填后的同一轮次。
- `tests/test_chatgpt_web_answer_readback.py`（新增）：覆盖存储层事务/幂等/防篡改/清空隔离、DOM→Markdown 提取（段落/列表/链接/代码块）、真实 Chrome + 真实 CDP + 本地仿真 `chatgpt.com` 页面（生成中等待、超时待核对、挑战/未登录拦截、错会话/歧义拒绝、切聊保草稿与焦点、重开历史详情、重复读取仅存一份）。

## Tasks & Acceptance
1. **实现 `chatgpt_web_reader.py` 与 `--read-chatgpt-web` Worker 路由**
   - 仅接受 loopback CDP 地址（`127.0.0.1` / `localhost`），通过 `browser_open.CDP` / `websocket-client` 读取 `/json/list` 与目标页面 DOM，不关闭现有页面或共享浏览器。
   - 实现 `chatgpt.com` 目标页面定位：支持按页面 URL/会话 ID（`/c/<id>`）或问题文本定位；校验目标 URL 域名属于 `chatgpt.com`（测试可显式传允许的 loopback 仿真 URL），检测 Cloudflare/挑战/登录页并立即返回 `needs_manual_action`。
   - 实现轮次配对与生成中等待：按有序对话轮次匹配目标问题与紧随的助手回答；检测到停止按钮、`result-streaming`、`data-is-streaming="true"` 或正文尚未稳定时持续等待，超时返回 `pending_verification`；缺失完整结束证据时绝不判完成。
   - 实现 DOM→Markdown 提取脚本与校验：完整保留段落、列表（含嵌套）、链接、行内代码与围栏代码块（剔除“复制代码”按钮等 UI 装饰），保留首尾唯一标记。
   - 在 `worker_launcher.py` 注册 `--read-chatgpt-web`，通过 `start_windows_process`（Windows Job Object）管理生命周期。
2. **实现 `chat_store.py` 网页回答受保护回填与幂等核对**
   - 新增 `reconcile_desktop_web_answer(receipt, result)`：
     - 校验 `chat_id`、`revision`、`device_id`、`client_send_id`、`turn_index`、`turn_id`、`model == "chatgpt_web/main"`、`question_origin == "mc"`、`session` 归属与问题一致性，以及与前一轮 `web_session.id` 的一致性；
     - `unknown` → 事务写入 `answer_md`、`request_status="done"`、`web_session`、`answer_at`、`confirmed_web_settings`（未披露时显式标未确认），仅写一次，返回 `saved`；
     - 已为 `done` → 不新增轮次、不覆盖原正文；若会话与正文一致返回 `already_saved`，否则返回 `conflict`；
     - 已清空/删除/代次过期/归属不符 → 返回 `rejected`。
   - 保持 `admit_chatgpt_web_request`、`complete_desktop_web` 及 `_merge_web_snapshot` 既有行为与保护不变。
3. **接入 MC 桌面后台读取回填与无障碍 UI 入口**
   - 在 `mc_frame_requests.py` 实现 `_read_chatgpt_web_answer_for_turn(chat_id, turn_index, *, cdp_url=None, page_url=None, timeout=60)`：
     - 从权威 SQLite 读取目标轮次与回执信息，防止同一轮次并发重复启动读取；
     - 后台线程运行受管 Worker，收到完整结果后有界重试写库，复用 `_show_admitted_web_turn` 更新原轮次列表与历史；
     - 读取期间若用户已切换到其他聊天，不抢焦点、不切换活动聊天、不改变当前草稿；仅在目标轮次可见时更新状态栏提示；
     - 关闭窗口时由既有 `_desktop_web_workers` 清理机制统一回收 Worker。
   - 在 `mc_frame_answers.py::_show_answer_menu` 为 `chatgpt_web/main` 轮次增加「从 ChatGPT 网页读取回答」菜单项。
4. **端到端自动化验证与真实网页验收核对**
   - 新增 `tests/test_chatgpt_web_answer_readback.py`，在关闭 `MC_LOCAL_WEB_CHAT_TEST` 模式下，用真实 Chrome（独立临时 Profile + 动态调试端口）与真实 CDP、真实 wx 窗口、临时 SQLite 验证全部 I/O 矩阵与边界。
   - 串行复跑既有 5 组网页/工具设置回归，确保 0 回归。
   - 检查真实 `chatgpt.com` 在本机受管 Chrome 的可达性：若已登录且无 Cloudflare 拦截，执行真实单条带唯一标记的多段正文 + 尾标回填验收；若遇 Cloudflare/登录拦截，严禁绕过，如实记录阻塞条件与用户人工完成验证后的验收步骤。

### Acceptance Criteria (Given / When / Then)
- Given 关闭 `MC_LOCAL_WEB_CHAT_TEST` 且隔离 MC 存在一个待核对的 `chatgpt_web/main` 提问轮次，When 目标 `chatgpt.com`（或受控 loopback CDP 仿真页）会话与问题匹配且回答已生成完毕（含多段、列表、链接、代码块与唯一尾标），Then Worker 只读提取完整 Markdown 并通过受保护事务写入原轮次一次，MC 回答列表、详情窗口和重开历史均展示完整原文，且数据库仅保存一份回答。
- Given 目标网页回答仍在流式生成，When 触发读取，Then Worker 持续有界等待直至生成结束并写入完整正文；若超时或无法确认完整，Then 原轮次保留 `unknown` 待核对状态。
- Given 页面处于 Cloudflare 挑战、未登录或会话/问题不匹配/同问题歧义，When 触发读取，Then 立即停止且不绕过验证、不写入错误内容，原轮次保留 `unknown`。
- Given 后台正在读取聊天 A 的回答，When 用户切到聊天 B 输入草稿并保持键盘焦点，Then A 的回填归属 A 的原轮次，B 的草稿与键盘焦点保持不变。
- Given 原轮次已成功回填为 `done`，When 再次触发读取同一轮次，Then 核对原记录并保持数据库仅有一份回答，不新增或覆盖原回答；若聊天已被清空（revision 变化），迟到结果被拒绝。

## Verification
在 `D:/code/sj/mc` 根目录使用 `.venv/Scripts/python.exe` 串行运行新增测试与既有网页回归：
```powershell
.venv/Scripts/python.exe -m pytest -q -rs -p no:faulthandler tests/test_chatgpt_web_answer_readback.py tests/test_local_web_chat_ui_automation.py tests/test_chatgpt_web_admission.py tests/test_worker_launcher.py tests/test_chat_tool_settings_ui_automation.py tests/test_main_remote_routes.py::test_remote_model_list_returns_visible_combo_order
```

## Auto Run Result
- **Summary**: 已实现 MC 桌面在关闭 `MC_LOCAL_WEB_CHAT_TEST` 模式下的 ChatGPT 网页只读回答读取与原轮次回填能力，包含本机 loopback CDP 校验、会话与问题匹配、Cloudflare/登录人工接管门禁、流式生成有界等待与稳定采样、结构化 DOM→Markdown 提取、SQLite 受保护事务与重复读取幂等/冲突防护，以及桌面后台读取（切聊保草稿与焦点）和右键菜单入口。
- **Files changed**:
  - `chatgpt_web_reader.py`: 新增本机 loopback CDP 只读页面检测、挑战/登录门禁、轮次匹配、流式等待、DOM→Markdown 提取与 `--read-chatgpt-web` Worker 入口。
  - `worker_launcher.py`: 注册 `--read-chatgpt-web` 子命令路由。
  - `web_chat_worker.py`: 新增基于 Windows Job Object 的 `DesktopWebReadWorker` 管理进程。
  - `chat_store.py`: 新增 `load_desktop_web_receipt` 与受保护事务 `reconcile_desktop_web_answer`（单次写入、重复读取幂等核对、冲突与代次隔离）。
  - `mc_frame_requests.py`: 新增后台读取回填调度 `_read_chatgpt_web_answer_for_turn`（防重入、写锁重试、切聊保草稿与焦点、复用 `_show_admitted_web_turn`）。
  - `mc_frame_answers.py`: 在回答右键菜单为本机 `chatgpt_web/main` 轮次增加「从 ChatGPT 网页读取回答」入口。
  - `main.py`: 初始化 `self._desktop_web_reads` 状态集合。
  - `tests/test_chatgpt_web_answer_readback.py`: 新增全矩阵单元测试与真实 Chrome/CDP/wx 端到端测试（5 项）。
- **Review**: none, no lenses launched（按编排要求留待下一步独立子代理执行 `bmad-code-review`）。
- **Verification**:
  - 串行运行 `## Verification` 指定命令：112 passed, 2 skipped, 2 failed（53.87s）。
    - 新增 `tests/test_chatgpt_web_answer_readback.py` 5/5 全部通过；I/O & Edge-Case Matrix 全部 8 行均被运行并通过的测试覆盖。
    - 2 skipped 为 `tests/test_chat_tool_settings_ui_automation.py` 依赖独立 Codex 运行时（与基线一致）。
    - 2 failed 为既有 `tests/test_local_web_chat_ui_automation.py` 的两条 `press_alt_a` 用例在 `user32.GetForegroundWindow() == frame.GetHandle()` 返回 `None`，属当前 Windows 无交互前台桌面会话环境限制；两条用例前置逻辑均通过。
  - 真实 `chatgpt.com` 本机受管 Chrome（`127.0.0.1:9222`）只读探测确认页面处于 Cloudflare `"请稍候…"` 验证页，`read_chatgpt_web_answer` 立即返回 `needs_manual_action (cloudflare_challenge)`，未绕过验证，原标签页完整保留。
- **Residual risks**:
  - 真实 `chatgpt.com` 网页单条带唯一标记的端到端验收当前被 Cloudflare 验证与未登录阻塞，需用户在可见专用 Chrome 窗口完成验证与登录后实机复验。
  - 两条依赖系统前台窗口的 `press_alt_a` 既有回归需在已解锁交互式桌面会话中复跑确认。

## Code Review

### 2026-12-03

**Code review complete.** 0 `decision-needed`, 11 `patch`, 0 `defer`, 0 rejected.（`quick` lens；范围 `147d9e3`..`6aeed1e`，9 files，+2400/-0；严重度分布：High 2 / Medium 8 / Low 1）

- [x] [Review][Patch] 高，多标签页混合 Cloudflare 挑战与登录页（或同时存在不匹配旧会话页与拦截页）时未立即返回 `needs_manual_action`，而是空等至超时或早退误报 `question_mismatch`。[chatgpt_web_reader.py:873-934] — 已修复：无匹配页且无加载中可用页时立即优先返回 `cloudflare_challenge` / `login_required`，并补充自动化回归。
- [x] [Review][Patch] 高，Cloudflare DOM 选择器未检查元素可见性或页面是否已有消息节点，正常已登录对话页若存在隐藏的 Turnstile `input`/`iframe` 会被误拦截阻断读取。[chatgpt_web_reader.py:194-217] — 已修复：区分可见挑战元素与被动特征，被动选择器/标题/正文仅在 `messageNodes.length === 0` 生效，隐藏 `input`/`iframe` 不再误判。
- [x] [Review][Patch] 中，重复读取第 0 轮时忽略当前轮次已保存的 `web_session.id`，无 `page_url` 的真实菜单入口在多标签页场景下无法锁定原会话并误报 `ambiguous_session`。[mc_frame_requests.py:236-237] — 已修复：无 `prior_session` 时回退使用 `receipt["web_session"]["id"]` 作为 `expected_session_id`。
- [x] [Review][Patch] 中，后台读取回调 `project()` 写状态栏未校验当前可见轮次的 `revision` 与 `client_send_id`，清空聊天后旧代次迟到提示会污染新代次 UI 状态。[mc_frame_requests.py:240-250] — 已修复：`project()` 增加 `target_turn_is_current()` 校验当前可见聊天与目标轮次的 `revision`/`client_send_id` 及数据库最新代次，过期拒收不写状态栏。
- [x] [Review][Patch] 中，wx 主线程读取回执未用 `store.busy_timeout(0)` 防写锁阻塞（默认 5 秒），且入口缺少 `_closing` 与 `_clear_pending_for(owner)` 门禁。[mc_frame_requests.py:178-214] — 已修复：入口增加 `_closing` 与 `_clear_pending_for(owner)` 门禁，主线程 `load_desktop_web_receipt` 包裹 `with store.busy_timeout(0):`。
- [x] [Review][Patch] 中，第 2 轮及以后已 `done` 轮次重复读取会话不一致时因前置校验误返回 `rejected` 而非 `conflict`，且 `index > 0` 时未像 `complete_desktop_web` 一样严格校验 `receipt.get("session") == prior`。[chat_store.py:1674-1698] — 已修复：严格校验 `receipt.get("session") == prior`，且在 `status == "done"` 分支先核对既有 `web_session.id` 与 `answer_md` 返回 `already_saved`/`conflict`，仅对 `unknown` 执行 `prior` 拒收。
- [x] [Review][Patch] 中，流式/稳定性等待在末次休眠后直接判超时跳过最终采样，且多候选标签页循环未检查 `deadline` 导致连接可超支 `timeout`。[chatgpt_web_reader.py:648, 840, 984-1002, 1037-1056] — 已修复：引入 `did_final_sample` 允许休眠后末次采样收敛，并在候选页循环与 `_inspect_target`/`cdp_connect` 中严格受剩余 `deadline` 约束。
- [x] [Review][Patch] 中，DOM→Markdown 转换在无 `<code>` 的 `<pre>`、列表内嵌代码块/包装嵌套列表、含括号或相对链接以及行内格式边界存在正文失真。[chatgpt_web_reader.py:294-375, 419-437] — 已修复：补齐无 `<code>` 的 `<pre>` 装饰过滤、统一列表相对缩进（支持 `<div><ul>` 包装嵌套与列表内代码块保留空行）、相对 URL 解析与括号转义、行内格式边界空格保留。
- [x] [Review][Patch] 中，回答右键菜单事件持续绑定在 `ChatFrame` 上造成泄漏，且 `_selected_chatgpt_web_readback_target` 缺少 `_chat_navigation_answer_rows_deferred` 延迟导航保护。[mc_frame_answers.py:63-99] — 已修复：改用 `menu.Bind(...)` + `try/finally: menu.Destroy()`，并在 `_selected_chatgpt_web_readback_target` 入口增加 `_chat_navigation_answer_rows_deferred` 保护。
- [x] [Review][Patch] 中，端到端测试 12 次调用全部显式传 `page_url`，未覆盖真实 UI 无参自动发现路径，且缺少 Worker 关闭回收、SQLite 写锁重试、内存归档切回刷新与表格提取验证。[tests/test_chatgpt_web_answer_readback.py:2047-2419] — 已修复：补齐无 `page_url` 自动发现、多标签页 `ambiguous_session`、无 `page_url` 第 0 轮重复读取、Worker 关闭回收、SQLite 写锁重试、内存归档直切刷新与 `<table>` 等全部回归测试。
- [x] [Review][Patch] 低，`is_allowed_page_url` 未捕获非法端口 `ValueError` 且与 `validate_allowed_origins` 将端口 `0` 静默归一化为端口 `80`。[chatgpt_web_reader.py:84, 102, 716, 766] — 已修复：统一使用 `_extract_valid_port` 捕获 `ValueError` 并拒绝端口 `0` 及非法端口。

Rejected: 无。
