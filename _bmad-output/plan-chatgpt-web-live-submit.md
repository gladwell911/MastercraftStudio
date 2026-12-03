---
title: 'MC 桌面直连 ChatGPT 网页提问并自动回填回复'
type: 'feature'
ticket: ''
created: '2026-12-03'
status: 'built'
baseline_revision: '5b920036a4aed790ede1d8dd27d32b6e9ac7cc18'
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
  - '_bmad-output/plan-chatgpt-web-answer-readback.md'
---
<intent-contract>

## Intent
打通“用户在 MC 中直接选择「ChatGPT 网页版」→ 新建或打开聊天 → 输入问题发送 → 经已配置的本机受管 Chrome CDP 自动提交到 `chatgpt.com` 并等待生成完成 → 自动回填完整 Markdown 回复到 MC 原轮次（含续聊）”的端到端能力。用户只需提前在专用 Chrome（默认 `127.0.0.1:9222`，或通过 `MC_CHATGPT_CDP_URL` 指定）打开并登录 `https://chatgpt.com/`，无需额外环境变量即可直接在 MC 提问并收到回复。

## Boundaries & Constraints
- 仅修改 `D:/code/sj/mc` 源码与测试；不修改 RC、不打包、不更新日常 `D:/code/cx/mc` 安装包、不推送远端。
- 严格保留本机受控测试模式（`MC_LOCAL_WEB_CHAT_TEST=1`）的全部既有行为与回归；当未开启本机测试模式、未配置 `MC_CHATGPT_CDP_URL` 且 `127.0.0.1:9222` 未检测到 `chatgpt.com` 页面时，保持既有未就绪提示（包含“尚未配置获准的页面适配器”）与草稿保护，确保既有回归 100% 通过。
- 仅连接本机 loopback CDP（`127.0.0.1` / `localhost`）；绝不访问用户日常 Chrome 配置，不关闭共享 Chrome 实例或用户原有标签页。
- 严禁绕过、自动点击或规避 Cloudflare 挑战、CAPTCHA 或登录墙；提交前检测到挑战或未登录时立即返回 `needs_manual_action`，保留 MC 输入框草稿且不写入 `unknown` 轮次。
- 不依赖操作系统剪贴板向网页输入问题或读取回答；不向日志输出私密正文或凭据。
- 一旦向网页发出提交，若后续超时或断连，绝不自动重发；原轮次保持 `unknown`（待核对），允许用户后续使用右键「从 ChatGPT 网页读取回答」只读补回。
- 保持读屏友好：wx 主线程查询短超时/无锁阻塞（`busy_timeout(0)`），后台提交与回填绝不抢焦点、切聊时完整保留当前聊天草稿与键盘焦点，旧代次迟到提示不污染当前状态栏。

## I/O & Edge-Case Matrix
| 输入 / 场景 | 预期行为 |
|---|---|
| `MC_LOCAL_WEB_CHAT_TEST` 未设、`MC_CHATGPT_CDP_URL` 未设且 `127.0.0.1:9222` 无 `chatgpt.com` 页 | 工具显示未就绪（保留“尚未配置获准的页面适配器”语义），普通发送拒绝并保留草稿、不建轮 |
| 专用 Chrome（`127.0.0.1:9222` 或 `MC_CHATGPT_CDP_URL`）已打开就绪的 `chatgpt.com` 页，用户在 MC 选「ChatGPT 网页版」新建聊天发问（支持中文/多行） | 工具自动就绪（模型/强度显示「ChatGPT 网页默认 / 网页默认」）；Worker 两阶段确认就绪后 MC 入库并清草稿，Worker 通过 CDP 填入编辑器并点击发送，等待流式生成结束并提取完整 Markdown（段落/列表/链接/代码块/尾标）回填原轮次，详情与重开历史均完整可读 |
| 同一聊天发起第 2 轮续问 | 自动带出第 1 轮保存的 `web_session`，复用原 `/c/<session_id>` 标签页（若标签页已关闭则自动新开原会话 URL 加载并核对 ID），在同会话续问并读回上下文，两轮 `web_session.id` 一致 |
| 浏览器已有带历史对话的旧 `chatgpt.com` 标签页，此时用户在 MC 新建独立聊天发问 | 不污染原有旧对话标签页，通过 CDP 新开独立标签页发起新对话，原有标签页内容保持不变 |
| 提交前目标页面处于 Cloudflare 挑战、未登录、正在生成（busy）或缺少输入框 | `prepare` 阶段直接返回明确原因，MC 绝不调用 `admit_chatgpt_web_request`，输入框草稿原样保留、数据库不建 `unknown` 轮次 |
| 用户在 `prepare` 等待期间修改了草稿或切换了聊天/工具 | `admit` 阶段拦截并通知 Worker `cancel`，绝不向网页提交问题 |
| 提交后等待回答期间用户切到聊天 B 编辑草稿并保持焦点 | A 的回复自动回填至 A 原轮次，不切回 A，B 的草稿与键盘焦点完全不变 |
| 提交后流式生成超过超时预算 | 不自动重发，原轮次保留 `unknown`（待核对），网页后续生成完成后可通过右键「从 ChatGPT 网页读取回答」只读补回且数据库仅一份记录 |
| 关闭窗口时存在在途提交 Worker | 由 `_desktop_web_workers` 经 Windows Job Object 回收 Worker 子进程，绝不关闭共享 Chrome 或原有标签页 |

</intent-contract>

## Code Map
- `chatgpt_web_reader.py`：
  - 新增轻量 CDP 就绪探测辅助 `probe_cdp_chatgpt_ready(cdp_url=None, allowed_origins=None, timeout=0.25)`（严格 loopback 校验，检查端口可达且存在匹配页或显式配置）。
  - 新增真实网页两阶段提交流程（`prepare_chatgpt_web_target`、`send_and_read_chatgpt_web_turn` 与独立 Worker 协议 `main_submit()`）：
    - `prepare`：检查/复用空白首页或原 `/c/<id>` 会话页，必要时 `Target.createTarget` 开新标签页（绝不污染已有旧对话页），核对无 Cloudflare/未登录、非流式、输入框（ProseMirror `contenteditable` 或 `textarea`）可用；返回 `prepared` 与 `prior_turn_count`。
    - `send`：不碰剪贴板填入多行/中文问题、点击发送按钮（兼容多个 `data-testid`/`aria-label` 与 Enter 回退）、确认用户消息进入 DOM 后，复用既有流式等待、连续稳定采样与 DOM→Markdown 提取，仅匹配 `turn_index >= prior_turn_count` 的新轮次，并等待新会话分配 `/c/<session_id>`；完成后返回标准 `status="ok"` 结果。
    - `cancel`：取消发送（若 `prepare` 新建了尚未发送的空白标签页可安全关闭该自建页，不碰用户原有标签页）。
- `worker_launcher.py`：新增 `--submit-chatgpt-web` 子命令路由转发到 `chatgpt_web_reader.main_submit()`。
- `web_chat_worker.py`：
  - 新增 `mode(force_refresh=False)` 与 `invalidate_probe_cache()`，支持 `"local_fixture"`（`MC_LOCAL_WEB_CHAT_TEST=1`）和 `"cdp"`（显式 `MC_CHATGPT_CDP_URL` 或默认 `127.0.0.1:9222` 检测到 `chatgpt.com` 页）；
  - `unavailable_reason()`、`status()`、`catalog()`、`supported(settings)` 按当前模式返回真实状态和 `("web_default", "ChatGPT 网页默认") / ("default", "网页默认")`（`local_fixture` 保持原行为）；
  - 新增受管 `DesktopWebSubmitWorker`（Windows Job Object 管理，支持 `wait_ready()`、`prepare(request)`、`send(request)`、`cancel()`、`close()`）。
- `mc_frame_requests.py`：
  - 扩展 `_submit_desktop_web`：在 `"local_fixture"` 模式下保持原有逻辑；在 `"cdp"` 模式下走两阶段提交流程：先在主线程校验 `_closing` / `_clear_pending_for` / 上轮会话就绪（`busy_timeout(0)`），后台启动 `DesktopWebSubmitWorker` 执行 `prepare` → 成功后主线程 `admit()`（清草稿、落盘 `unknown`）→ 后台 `send()` → 完成后 `store.reconcile_desktop_web_answer`（写锁有界重试 4 次）→ `_show_admitted_web_turn(receipt)` 刷新原轮次（切聊保草稿/焦点、校验当前可见轮次代次后更新状态栏）。
  - RC 远程目录和远程接口继续排除桌面网页模式。
- `tests/test_chatgpt_web_live_submit.py`（新增）：
  - 用真实 headless Chrome（独立临时 Profile + 动态端口）+ 本地可交互仿真 `chatgpt.com` 服务（含 `div#prompt-textarea[contenteditable="true"]`、`<textarea>` 变体、`/c/<id>` 自动路由、流式生成、历史上下文续聊、Cloudflare/未登录/busy 拦截）+ 真实 wx `ChatFrame` + 临时 SQLite 端到端覆盖 I/O 矩阵全部 9 行。

## Tasks & Acceptance
1. 在 `chatgpt_web_reader.py` 实现轻量 CDP 探测与两阶段网页提交 + 等答 + Markdown 回填引擎及 `main_submit()`，并在 `worker_launcher.py` 注册 `--submit-chatgpt-web`。
2. 在 `web_chat_worker.py` 实现双模式探测（`local_fixture` / `cdp`）、目录与受管 `DesktopWebSubmitWorker`。
3. 在 `mc_frame_requests.py` 接入 `"cdp"` 两阶段提交与回填调度（保持 `"local_fixture"` 与既有回归 100% 兼容）。
4. 新增 `tests/test_chatgpt_web_live_submit.py` 覆盖全部 9 行 I/O 矩阵并串行运行全套网页回归。

### Acceptance Criteria (Given / When / Then)
- Given 专用 Chrome（`127.0.0.1:9222` 或 `MC_CHATGPT_CDP_URL`）打开已登录的 `chatgpt.com`（或受控 loopback 仿真页）且未开启 `MC_LOCAL_WEB_CHAT_TEST`，When 用户在 MC 选「ChatGPT 网页版」新建聊天并提交中文多行问题，Then MC 自动发问到网页、等待流式生成完成并将完整 Markdown 写入原轮次，列表、详情和重开历史均完整可读，且可继续第 2 轮同会话续问。
- Given 浏览器未打开 `chatgpt.com` 或页面被 Cloudflare/未登录/busy 拦截，When 用户在 MC 提交问题，Then 提示明确原因、保留草稿且数据库不创建 `unknown` 轮次。
- Given 提交期间切到其他聊天或提交后超时，Then 切聊保留草稿与焦点；超时不自动重发并允许后续右键只读补回。

## Verification
在 `D:/code/sj/mc` 根目录使用 `.venv/Scripts/python.exe` 串行运行：
```powershell
.venv/Scripts/python.exe -m pytest -q -rs -p no:faulthandler tests/test_chatgpt_web_live_submit.py tests/test_chatgpt_web_answer_readback.py tests/test_local_web_chat_ui_automation.py tests/test_chatgpt_web_admission.py tests/test_worker_launcher.py tests/test_chat_tool_settings_ui_automation.py tests/test_main_remote_routes.py::test_remote_model_list_returns_visible_combo_order
```

## Auto Run Result
- **Summary**: 已完成 MC 桌面直连本机受管 Chrome CDP 的 ChatGPT 网页两阶段提问、流式等待、自动回填与同会话续聊功能。
- **Files changed**:
  - `chatgpt_web_reader.py`: 新增轻量 loopback CDP 探测、非侵入式输入框检测、两阶段提交/取消/等答回填引擎与 `main_submit()` Worker 协议。
  - `worker_launcher.py`: 注册 `--submit-chatgpt-web` 子命令路由。
  - `web_chat_worker.py`: 新增双模式探测（`local_fixture` / `cdp`）、缓存失效、`web_default/default` 目录与受管 `DesktopWebSubmitWorker`。
  - `mc_frame_requests.py`: 扩展 `_submit_desktop_web` 并新增 `_submit_desktop_web_cdp`（两阶段 `prepare → admit → send → reconcile`，切聊保草稿/焦点与代次保护）。
  - `tests/test_chatgpt_web_live_submit.py`: 新增 14 项真实 Chrome + CDP + wx 全链路自动化测试，覆盖全部 9 行 I/O 矩阵。
- **Verification**:
  - 串行运行完整验证套件：`129 passed, 2 skipped, 2 failed`（90.02s）；新增 `tests/test_chatgpt_web_live_submit.py` 14/14 全部通过；2 skipped 为独立 Codex 运行时，2 failed 为既有两条 `press_alt_a` 在无前台桌面会话返回 `GetForegroundWindow() == None`。
- **Residual risks**:
  - 真实线上 `https://chatgpt.com/` 仍需用户在可见专用 Chrome 完成 Cloudflare 验证并登录后实机复验编辑器输入与发送按钮选择器兼容性。
