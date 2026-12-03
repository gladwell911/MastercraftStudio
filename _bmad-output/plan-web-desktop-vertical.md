---
title: '桌面网页聊天工具与会话归属'
type: 'feature'
ticket: ''
created: '2026-12-03'
status: 'built'
baseline_revision: 'c1ab5eb386506f0507fc853be52ef5011702fc9b'
route: 'full'
route_source: 'auto'
review: 'quick'
review_source: 'pinned'
lenses_ran: [quick]
review_loop_iteration: 0
followup_review_recommended: true
warnings: []
deferred: []
context: []
---
<intent-contract>

## Intent
为 MC 桌面提供网页版工具入口、新聊天、原回答列表、详情和历史续接。通过独立后台 Worker 和本机真实 Chrome 从受控网页接收实际生成的轮次，通过 wx 真实界面提问验证。测试页面和自动模式必须明确标记本机测试，不冒充 ChatGPT。未配置适配器时显示真实未就绪状态，保留草稿，避免发给其他模型。

## Boundaries & Constraints
仅改当前干净克隆里的 MC 源码与必要测试。不要实现或发布手动搬运、个人账号隐藏采集、私有请求复刻、真实账号登录、凭据提取、反验证规避、API 或其他模型代答。不改 RC、部署或推送。UI 应区分受控测试与真实 ChatGPT 自动服务。

## I/O & Edge-Case Matrix
|输入|预期|
|---|---|
|工具选择网页版→新建|持久模型 ID 为 chatgpt_web/main；可辨认模型及强度的真正能力|
|无端点时提问|明确错误，保留草稿及原聊天，不创建假答和误派|
|受控合法适配器返回有归属正文|按原 chat_id、revision、请求归属完成，仅一次写 answer_md；即使切聊天也不抢焦点|
|历史追问|恢复既有网页会话标识。未具备恢复能力时明确显示|
</intent-contract>

## Code Map
mc_frame_tool_settings.py 工具目录与 Tab 顺序；mc_frame_settings.py / main.py 模型注册与显示名；mc_frame_requests.py 统一提交和新建；chat_store.py 现有 SQLite 网页回执与归属；mc_frame_history.py / mc_frame_answers.py 保留历史与详情。

## Tasks & Acceptance
- 接入工具选择和模型规范化，复用既有 chat/turn 标识。
- 提供获准页面适配端正常调用及完成/不可用处理，测试用受控结果。未配置时不得误发。仅接受有归属的结果。
- Given 桌面用户选择网页版，When 新建、发问并收到受控正文，Then 通过回答列表、详情、历史均能读取。
- Given 未配置合法运行能力，When 尝试发送，Then 提示具体能力状态并保留问题。
- Given 多聊天或被清空，When 结果迟到，Then 不串聊、不重建已废轮次。

- 新增独立文字 Worker 路由（worker_launcher.py 或同仓既有 worker 入口）及其受控页面适配器，在隔离 Profile 里用真实 Chrome 登录无关的本地测试页跑通发送、回答、续聊。禁止任意外部端点、链接跳转或凭据访问；手动模式不交付。
- 测试夹具（tests/ 下）提供语义输入、模型/强度选择、提问完成和带归属的回答。通过桌面选择真实支持项并确认应用、向页面提交，确认答案内容带实际选中值和证明续聊的上下文。不可仅凭 monkeypatch 的模型回调冒称端到端，须跨进程启用 Chrome。
- 未配置真实个人站点自动能力时，工具项说明未就绪，不允许产生假成功或误发其他模型；已确认的设置才显示为生效。首次提交后不可确定远端是否处理则标记未知，重开不自动重发。迟到和清空后结果不得恢复旧历史。
- 结果按本地 chat、revision、client_send_id/canonical turn 校验；落库和保存远端会话引用后一致回填活动或历史界面、详情、读屏焦点。跨聊天与重开使用真实持久存储测试。
- 本任务工作根为本计划所在项目的根目录（临时干净 MC 克隆），不修改主仓；上级负责合回主仓和独立验证，禁止打包推送。开始前检查当前工作目录以免误写。

## Implementation Notes
每轮单独启动真实 Chrome。测试页返回会话引用与上轮问题快照。档位来自夹具固定菜单，不能验证个人站点服务器的续聊或模型切换。

## Plan Change Log

## Review Triage Log

### 2026-12-03 — Review pass
- verdicts: 3 findings — high 1, medium 2, low 0, false 0, maybe-false 0
- findings:
  - [medium] [patch] 缺少 Chrome 时曾在清空草稿后才发现环境不可用。目录与提交检查在受理前运行，状态栏提示缺失原因。
  - [high] [patch] 同一续问的重复回执遗漏上轮会话，曾能接收不同会话标识。受理和结算均核对 SQLite 中的原始前一轮会话。
  - [medium] [patch] RC 共用目录暴露无法执行的桌面夹具档位。远程模型目录和设置接口已排除本机工具，同时保留原远程受理行为。

## Verification
使用 D:/code/SJ/mc/.venv/Scripts/python.exe 执行真实 wx UI 与数据库测试，以及相邻网页受理回归。验证差异安全落回主仓。测试不得依赖真实账号。

## Auto Run Result
- 构建完成。本机夹具通过独立 Worker 和真实 Chrome 返回数据，桌面用户可以打开对应历史的回答详情。真实个人网页仍未接入。
- chat_store.py 管理回执与会话结算。main.py 和 mc_frame_settings.py 注册桌面模型。mc_frame_tool_settings.py 展示可用选项。mc_frame_requests.py 负责交付、回写和保护草稿。mc_frame_answers.py 显示待确认结果。mc_frame_remote_routes.py 保留原远程能力范围。
- worker_launcher.py 与 web_chat_worker.py 提供独立夹具进程。tests/fixtures/local_web_chat.html 提供本机测试页。tests/test_local_web_chat_ui_automation.py 验证 UI、历史及存储。tests/test_chat_tool_settings_ui_automation.py 核对组合框顺序。
- 3 项已修复，无延期或驳回。建议独立复核持久会话标识的重放和结算，特别是混合远程受理与本地重载时的状态。
- 最终运行 pytest 的 test_local_web_chat_ui_automation、test_chatgpt_web_admission、test_worker_launcher、test_chat_tool_settings_ui_automation 四文件，95 项通过，2 项缺少独立 Codex 运行时跳过。四行矩阵覆盖见新增桌面测试。
- 夹具使用固定支持档位；每轮启动新的 Chrome 临时 Profile，从本地持久快照恢复前文。目标站点的实际档位、续聊、登录及输出提取均未验证。
## Code Review

### 2026-12-03

正式 thorough 四镜头均完成。审查快照为 c1ab5eb 至新增桌面垂直切片（12 文件，+480/-12），后续修改单独验证。0 decision-needed，10 patch，2 defer，1 rejected。

- [x] [Review][Patch] 高，提交前明确缺 Chrome、Worker 无法启动或线程启动失败时，保留草稿并允许重试，勿制造永久未知回合；未就绪入口用非阻塞可读状态，避免 MessageBox 抢焦点。[mc_frame_requests.py:60] 已修复。test_unconfigured_preserves_draft 和 test_start_failure_preserves_retry 验证缺 Chrome、未配置适配器、启动进程或调度线程失败后没有入库回合，草稿可再次提交。
- [x] [Review][Patch] 高，重复申请第二轮回执仍应带原会话引用；校验以持久归属为准，并覆盖仅篡改续聊 session.id 的拒绝用例。[chat_store.py:1431] 62258f6 已按持久的上一轮会话处理重放与结算。test_store_fences_duplicate_misattributed_and_retired_results 检查单改 session.id 及伪造回执。
- [x] [Review][Patch] 中，收到有效结果后暂时写锁不应立刻丢掉正文；对本地保存作有界重试，不能重新执行外部提问。[mc_frame_requests.py:96] 已修复。test_current_list_refresh_after_locked_completion_and_alt_a 在真实 Chrome 返回后持有 SQLite 写锁超过首次等待，释放后同一回答落库，外部提交计数仍为一。
- [x] [Review][Patch] 高，纳入正常关闭和异常终止的进程生命周期管理；增加真实进程重启和在途 Worker 回收验收，确保不遗留进程或重新发送。[web_chat_worker.py:47] 已修复。真实 Worker 在 Windows Job 中创建，后代 Chrome 随宿主关闭或终止回收。test_real_host_reclaims_worker_and_chrome_on_restart 两个参数分别检查进程句柄和重新启动同一目录后的 unknown。
- [x] [Review][Patch] 中，桌面夹具能力不要发布为 RC 真实可用模型。明确归属，防止手机排队污染同一个桌面测试对话，导致后续提问阻塞。[mc_frame_settings.py:83] 62258f6 已从 RC 目录和设置接口排除夹具；现已持久化聊天来源。test_rc_catalog_and_settings_exclude_local_fixture 验证 RC 首次写桌面对话被拒、RC 自建对话仍可排队。
- [x] [Review][Patch] 中，网页聊天 Alt+A 的自动重发拦截与下次手动提问应能一致结算，覆盖真实快捷键路径，避免未结算操作或幽灵排队回合。[mc_frame_requests.py:826] 已修复。test_current_list_refresh_after_locked_completion_and_alt_a 注入系统 Alt+A，验证 completed_clear_only，无自动重发，下一次手动提交在新代次完成。
- [x] [Review][Patch] 中，历史中不可用的模型/档位不应被静默更换后发送；状态提示并重新确认选择。[mc_frame_requests.py:1380] 已修复。test_invalid_archived_settings_require_selection 验证恢复历史时保留失效模型或档位提示，重新选择后使用确认值提交。
- [x] [Review][Patch] 中，完成事务保存答复完成时间并在快照合并时保留，避免长回答以提问时间呈现。[chat_store.py:1527] 已修复。complete_desktop_web 在同一事务写入 answer_at。test_store_fences_duplicate_misattributed_and_retired_results 验证完成时间晚于提问，旧快照不会改写。
- [x] [Review][Patch] 中，将正文已落盘与当前界面确实自动刷新分别验收；维持原会话可见，等到答案出现在真实列表，检查焦点、选中项。需要处理快照投影因并发轮次变化而跳过刷新。[mc_frame_requests.py:86] 已修复。修正未初始化关闭标志及页数竞争时的回投。test_current_list_refresh_after_locked_completion_and_alt_a 保持原视图并核对 wx 控件里的正文、焦点与选中项。
- [x] [Review][Patch] 中，用相同身份的伪 done 快照回写持久 unknown，验证全量/后缀保存都不能替代受保护完成事务写入正文、状态、会话和设置。[chat_store.py:1692] 62258f6 已保护正文、状态、会话与设置；已补完成时间保护。test_store_fences_duplicate_misattributed_and_retired_results 以同一发送身份伪造完成并调用两种快照写入，逐字段核对原 unknown。
- [x] [Review][Defer] 真实个人站点的自动问答、真实模型档位和远端续聊仍未实现。受控页面仅消费本地传入的上一问，不能证明远端留存或推理行为。[tests/fixtures/local_web_chat.html:17] — deferred: 本票明确限定受控桌面测试；真实站点另验。
- [x] [Review][Defer] 冻结包不包含 tests/fixtures 下的 HTML，受控页验证仅适用于源码构建，不宣称已安装程序可用。[web_chat_worker.py:13] — deferred: 本票未打包。
- Rejected: 单凭工具标签认定实现直接伪造了 ChatGPT 回答为 false；未启用时明确未就绪，测试模型及回答带本机测试标签。
