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

## Code Review

### 2026-12-03

**Code review complete.** 1 `decision-needed`, 17 `patch`, 0 `defer`, 0 rejected.（`quick` lens；范围 `5b92003`..`e2a1464`，6 files，+2811/-25；严重度分布：High 6 / Medium 9 / Low 3）

- [x] [Review][Decision] 中，两阶段 `admit -> send` 之间若 `send` 在 pre-dispatch 预检或填入前确定“未提交问题”失败，MC 草稿已被清空且数据库永久残留 `unknown` 轮次锁死该聊天续问 [mc_frame_requests.py:338-350, 390-430; chatgpt_web_reader.py:2275-2347] — `admit()` 先入库 `request_status="unknown"` 并 `ChangeValue("")`，随后 `send()` 在零 DOM 派发前的只读预检（标签页关闭、Cloudflare/登录、`page_busy`、`composer_missing` 或 `fill_failed`）返回“未提交问题”，导致草稿丢失且该聊天因 `last_turn["request_status"] != "done"` 永久无法续问，也无法通过右键只读补回。需确认修复策略（例如：对明确 `dispatched=False` 的未派发轮次，是引入受保护的未派发取消/回滚语义并仅在输入框仍为空时恢复草稿，还是将轮次标为 `failed` 并允许续聊跳过未派发失败轮，同时不破坏 `canonical_turns` 单调性）。
- [x] [Review][Patch] 高，真实 `chatgpt.com` ProseMirror 编辑器手工写入 `<p>` 并置尾选区后再派发 `beforeinput(insertText)` 会导致正文重复输入两遍并使 `match_question_turns` 永久失配 [chatgpt_web_reader.py:2056-2088]
- [x] [Review][Patch] 高，真实 `chatgpt.com` 空输入框默认不渲染 `send-button`（显示语音按钮）时 `hasSendButton` 为 `False`，导致 `send_and_read_chatgpt_web_turn` 跳过等待与 `Input.insertText` 回退而直接盲按 Enter [chatgpt_web_reader.py:2089-2095, 2349-2373]
- [x] [Review][Patch] 高，多聊天并发提交仅按单个 `owner` 防重入，独立新建聊天 B 在聊天 A 的空白标签页尚未渲染消息或分配 `/c/<id>` 前会选中同一空白标签页，造成并发改写/串会话或误报 `page_busy` [chatgpt_web_reader.py:1869-1880; mc_frame_requests.py:90-91]
- [x] [Review][Patch] 高，`send_and_read_chatgpt_web_turn` 的 pre-dispatch 预检对新聊（`exp_session is None`）漏查 `resolvedSessionId`/`turns` 且未用 `pre_info` 同步 `prior_turn_count`，`prepare` 到 `send` 间页面切换为旧对话时会直接污染旧会话或错配旧轮次 [chatgpt_web_reader.py:2258, 2311-2318]
- [x] [Review][Patch] 高，`_wait_for_target_inspection` 在 React/Next.js SPA 加载场景下过早返回：续聊重开 `/c/<id>` 若先渲染输入框后异步拉回历史会以 `prior_turn_count=0` 返回导致错回填历史旧答或误报歧义；冷开新页 hydrate 超 `0.8s`（已有页 `0.5s`）则提前误判 `composer_missing` [chatgpt_web_reader.py:1560-1568, 1809-1817, 1841]
- [x] [Review][Patch] 高，`tests/conftest.py` 及既有测试未隔离默认 `127.0.0.1:9222` CDP 探测、`MC_CHATGPT_*` 环境变量及探测缓存，且 `_probe_env_key()` 未包含 `DEFAULT_CDP_URL`；当本机专用 Chrome 已登录 `chatgpt.com` 时既有未就绪回归会失败并向用户真实线上账号误发测试文本 [tests/conftest.py:66-86; tests/test_local_web_chat_ui_automation.py:52-75; tests/test_chatgpt_web_answer_readback.py:508-524; web_chat_worker.py:45-50]
- [x] [Review][Patch] 中，`_cdp_insert_multiline_text` 的 `Shift+Enter` 回退路径仅发送 `rawKeyDown` 与 `keyUp` 缺少 `char` 事件（或 `keyDown` 文本参数），导致回退路径下多行文本无法正确换行 [chatgpt_web_reader.py:2177-2211]
- [x] [Review][Patch] 中，`findComposer` 与 `findSendButton` 在全局 `document` 范围匹配过宽（`form button[type='submit']` 未限定在输入框所属 `form`，`textarea[placeholder]` 未排除历史消息、侧边栏与弹窗区域），可能误填或误点无关控件 [chatgpt_web_reader.py:867-898, 1955-2024]
- [x] [Review][Patch] 中，`prepare_chatgpt_web_target` 将所有无会话 ID 与轮次的 `chatgpt.com` 页面归为 `blank_pages`，未校验 URL 路径是否为新对话首页，导致打开 `/gpts`、`/library` 等非对话子页时误报 `composer_missing` 阻断发送而非新开 `/` 标签页 [chatgpt_web_reader.py:1869-1880]
- [x] [Review][Patch] 中，wx 主线程在切工具、切历史聊天与点击发送时同步执行 `urllib.request` 本机 CDP 探测（`timeout=0.25`，`localhost` 双栈回退可达 `0.5s`），在端口异常或 Chrome 繁忙时阻塞 UI 与读屏 [web_chat_worker.py:53-65; mc_frame_tool_settings.py:153, 403, 439; mc_frame_requests.py:64, 1928]
- [x] [Review][Patch] 中，`web_chat_worker.status()`、`catalog()` 与 `_submit_desktop_web` 先调 `unavailable_reason()` 再单独调 `mode()` 存在 TOCTOU，缓存过期且 CDP 不可达时未开启 `MC_LOCAL_WEB_CHAT_TEST=1` 也会穿透返回本机测试夹具文案与 `MODELS` 目录 [web_chat_worker.py:98-118; mc_frame_requests.py:64-66]
- [x] [Review][Patch] 中，`project()` 在 `receipt is None`（`prepare` 失败）分支未校验当前聊天 `revision`，用户在 `prepare` 等待期间完成清空后旧代次迟到失败提示会污染新代次状态栏 [mc_frame_requests.py:306-309]
- [x] [Review][Patch] 中，`admit()` 的 `finally` 无条件执行 `preparations.pop(owner, None)`（未校验 `is ready`），早退时可能误删后续新请求的准备占位 [mc_frame_requests.py:317, 356]
- [x] [Review][Patch] 中，新增测试存在真实性与覆盖缺口：关闭回收测试未走 `ChatFrame` 真实关闭路径；正向用例全显式设 `MC_CHATGPT_CDP_URL` 未覆盖默认 `127.0.0.1:9222` 自动探测与 `mc_frame_requests.py:77-80` 动态刷新；`_cdp_insert_multiline_text` / `_cdp_press_enter` 回退路径、同会话重复提问、并发提交及 `prepare` 期清空代次隔离未覆盖 [tests/test_chatgpt_web_live_submit.py:228-337, 474-587, 845-890]
- [x] [Review][Patch] 低，`send_and_read_chatgpt_web_turn` 将 `saw_incomplete` 误初始化为 `True`，导致超时原因 `"answer_unstable"` 成为死代码永远不可达 [chatgpt_web_reader.py:2390, 2585-2593]
- [x] [Review][Patch] 低，`MC_CHATGPT_CDP_URL` 为纯空白字符串时 `probe_cdp_chatgpt_ready` 判 `explicit=False`，但 `validate_cdp_url(None)` 因空白串为真值未回退 `DEFAULT_CDP_URL` 反而报 `invalid_cdp_config` [chatgpt_web_reader.py:49, 154-162]
- [x] [Review][Patch] 低，`DesktopWebSubmitWorker(timeout=submit_timeout)` 看门狗 `grace_timeout` 未计入 `prepare_timeout`，当 `prepare` 耗时较长时会在 `send()` 到期前提前强杀 Worker 进程 [mc_frame_requests.py:441; web_chat_worker.py:215]

Rejected: 无。
