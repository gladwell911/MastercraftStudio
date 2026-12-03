---
title: 'MC 桌面单轮真实 ChatGPT 网页问答'
type: 'feature'
created: '2026-12-03'
status: 'blocked'
baseline_revision: 'c471e62b5b1a1ad1e7762995552952ea34fe93f0'
---

## 本轮交付条件

在隔离的 MC 源码实例中新建文字聊天 A，由 MC 发送带唯一标记的问题。chatgpt.com 上的同一轮生成完整回答，MC 自动将回答写入 A 的原提问轮次一次。等待时用户切换到 B 后，其草稿和键盘焦点应保持。使用网页默认设置。模型与推理强度选择、跨重启续聊、RC、附件和部署留待后续。[当前交接](../docs/handoff.md) · [共享 V2.1 方案](../../docs/MC-RC-ChatGPT-Web-V2.1.md)

## 接入资格核对结果

2026-12-03 查阅公开条款。个人服务条款及欧洲个人条款的 “Using our Services” 均明确禁止自动或程序化提取数据或输出。用户主动在 MC 点击一次发送，后续由 Worker 读取网页回答的动作仍属程序化提取。这些条款没有把所有单次自动提交一概列为禁止，也没有为本方案的提交方式提供具体授权。两步须分别核对。[个人使用条款](https://openai.com/policies/row-terms-of-use/) · [欧洲使用条款](https://openai.com/policies/eu-terms-of-use/)

商业服务协议 §3.3(f) 将数据提取限制在服务允许的方式内。项目材料没有提供覆盖目标网页、账号和提取方式的订单、服务文档或平台许可，也没有确认账号类别与适用地域。单凭订阅名称或输出所有权无法确定该路径获准。恢复实施所需的是可核对的适用条款、服务支持的网页方式或 OpenAI 许可，其范围须覆盖目标账号通过 MC 提交以及自动读取最终输出并回填。可提供去标识的条款段落、适用范围与有效版本，无需凭据。[商业服务协议](https://openai.com/policies/services-agreement/)

## bmad-build-auto 本次可执行

1. 在 MC 仓核对源码版本与工作树，保留交接文档已有增改。核对用户补充的条款材料与以上两项操作。如果仍无对应依据，保持真实站点任务阻塞，不派发真实请求。
2. 在 MC 根目录运行以下现有两个节点。第一节点只选关闭夹具的情形，验证常规发送返回未就绪、保留草稿、数据库未建轮；第二节点以临时数据库验证归属错误、重复回调和过时代次无法覆盖原回答。保留实际命令、版本及通过数。二者只证明本机当前边界。若基线通过，本轮无需产品修改；若失败，先区分环境错误和实际回归，记录与该节点直接相关的原因。

   ```powershell
   .venv/Scripts/python.exe -m pytest -q -p no:faulthandler 'tests/test_local_web_chat_ui_automation.py::test_unconfigured_preserves_draft[False]' tests/test_local_web_chat_ui_automation.py::test_store_fences_duplicate_misattributed_and_retired_results
   ```

3. 将本机结果、真实问答未执行及恢复条件记入现有交接处；交由独立 dog 对照证据审查，最后 director 收尾。无需再次建立受控页或新增手工导入、API 转发等功能。

## 取得覆盖许可后的实施顺序

1. 确定许可描述的网页机制可提供会话身份、问题与回答间的关联及答复终态。沿用 `mc_frame_requests.py::_submit_desktop_web` 的草稿保护、先建回执后派发，以及 `ChatStore.admit_chatgpt_web_request` 的原轮归属。在 `web_chat_worker.py` 与 Worker 启动入口接入获准的真实方式。当前 `--local-web-chat`、本机测试选项、注入脚本、`output#completed` 与 55 秒定时器均源于夹具，须按真实方式分别评估。
2. 在独立 Chrome Profile 与隔离 MC 数据目录下使用网页默认设置；以批准的界面或平台方式发送一轮。把实际网页会话、轮次和确认终态关联到原回执。在当前 `complete_desktop_web` 的事务与身份检查基础上适配网页证据，区分未知设置和网页确认选中值。若无法确认已送达或正文已结束，保留待核对且不自动重发。登录或挑战按既有交接约定暂停，由用户在专用环境处理。
3. 通过 MC 正常 UI 发送唯一问题，要求输出两段中文和指定尾标。提交后切至 B，保留草稿并记录焦点；观察 A 的网页问题、回答终态及全文。检查 B 的草稿和焦点后返回 A，对照网页全文、MC 列表对应条目、详情及临时数据库的唯一回合与 `answer_md`。逐段比较并保留首尾标记，长文本不依赖列表摘要判等；手机号、账号标识或私有会话地址无需进入交付记录。记录版本、夹具关闭、两端观测和事务结果。缺一项即标明具体未验收项。

## Auto Run Result

`bmad-build-auto` 识别计划状态为 `blocked`，在路由阶段以 `blocked plan supplied` 结案。目标账号的自动提交及程序化读取最终输出仍缺少适用依据，未进入产品实现。

独立验证在 MC 仓基线 `c471e62b5b1a1ad1e7762995552952ea34fe93f0` 使用 Python 3.11.5、pytest 8.4.2 串行运行上面的两节点命令，结果为 `2 passed in 0.68s`。关闭本机夹具后，发送未就绪且保留草稿，数据库未建轮。存储层拒收错绑、重复和过时代次回调，原回答保持。未修改产品代码，也未向 chatgpt.com 提交问题，实际网页的单轮问答和自动回填未验收。

独立 dog 启动 bmad-code-review renderer 时收到 `HALT: corrupt existing generation`，读取 `_bmad/render/bmad-code-review/mc-fb7c9ac34cf9/e2456531f96d8224a0c5/manifest.json` 报 `[Errno 13] Permission denied`，退出码为 1。按技能的 HALT 要求停止，正式审查未执行。
