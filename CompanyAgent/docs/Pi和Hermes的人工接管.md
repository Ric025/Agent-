# Pi、Hermes 的人工接管与任务恢复

2026-11-26 核对上游源码。场景是员工在自己的 Windows 电脑上替 Agent 完成登录或网站核验，之后回到原任务。建议沿用本机 LangGraph、SQLite 和已有的网页面板。两台 GX10 提供模型推理，浏览器控制权和员工答复保存在员工电脑上。

## Hermes 已经有人工接管

Hermes 官方 Bot Desktop 有一套可以实际参考的操作。员工点 **Take over**，接过 Agent 正在使用的同一个 Chromium 窗口，亲自操作后点 **Hand back**，再回原聊天说“继续”。按钮释放键鼠控制权。需要人工时，Agent 告知原因并结束这一轮，等待期间不占用一个正在执行的浏览器工具调用。该功能用 Linux 网关上的 Xvnc/Xfce 提供桌面，普通本机可见浏览器是另外一种运行方式。[官方操作流程](https://github.com/NousResearch/hermes-agent/blob/707380331780d4b5bcd06be040cc0f230c9c1381/website/docs/user-guide/features/bot-screen.md#L148-L193) · [桌面按钮实现](https://github.com/NousResearch/hermes-agent/blob/707380331780d4b5bcd06be040cc0f230c9c1381/apps/desktop/src/plugins/hermes-bots/screen-pane.tsx#L387-L429) · [本机可见浏览器](https://github.com/NousResearch/hermes-agent/blob/707380331780d4b5bcd06be040cc0f230c9c1381/website/docs/user-guide/features/browser.md#L150-L179)

Hermes 区分员工主动关面板和网络突然断开。主动关面板会交还控制权，短暂掉线时仍由员工持有，避免 Agent 在登录做到一半时接手。对 Bot Desktop 共享的本地浏览器，员工控制期间工具层会拒绝读取、截图和操作。如果调用中途发生接管，返回前会检查控制权是否变化，丢弃已经过时的结果。这些保护覆盖该共享屏幕，另接的云浏览器或其他 CDP 浏览器有各自的边界。[掉线与交还](https://github.com/NousResearch/hermes-agent/blob/707380331780d4b5bcd06be040cc0f230c9c1381/website/docs/user-guide/features/bot-screen.md#L156-L178) · [控制权检查源码](https://github.com/NousResearch/hermes-agent/blob/707380331780d4b5bcd06be040cc0f230c9c1381/tools/browser_session.py#L84-L121)

Hermes 的网关另外管理消息。进程崩溃时，执行到一半的一轮记为结果未知。员工核实网站上的实际结果并确认处理后，后面已经接收的排队输入才继续。普通即时提问有自己的等待期限。跨班次待办可另存为 Kanban 的“需要人工”卡片，由员工解除阻塞。上游把桌面回交、恢复聊天和解除卡片阻塞定义为独立操作。[网关中断处置](https://github.com/NousResearch/hermes-agent/blob/707380331780d4b5bcd06be040cc0f230c9c1381/website/docs/user-guide/sessions.md#L536-L554) · [即时提问](https://github.com/NousResearch/hermes-agent/blob/707380331780d4b5bcd06be040cc0f230c9c1381/tools/clarify_gateway.py#L264-L299) · [阻塞与解除阻塞](https://github.com/NousResearch/hermes-agent/blob/707380331780d4b5bcd06be040cc0f230c9c1381/website/docs/user-guide/features/kanban.md#L464-L476)

还有一个社区项目 Hermes Human Handoff，可作为交回后复核的参考。它指导 Agent 在员工输入敏感信息期间停止检查页面，等员工主动报告完成，再看网站是否显示已登录账户、业务记录或回执。它的 Linux 远程桌面和 Tailnet 链接适合远程主机。这里的员工已经坐在 Windows 电脑前，可以直接使用本机窗口。[社区项目的交接与复核约定](https://github.com/humanitylabs-org/hermes-human-handoff/blob/7ae46d31e1d50533d9d7c8c01b774340b62f7e09/skills/human-browser-handoff/SKILL.md#L90-L109)

## Pi 分两种

**Pi Coding Agent** 的默认工具是读文件、写文件、编辑和执行命令。作者另有 `pi-skills/browser-tools`，供员工和 Agent 在可见的 Chrome 中操作。扩展可以向界面提问，RPC 根据唯一请求 ID 找到对应的等待者。普通 CLI 的等待请求和待处理消息在进程内，保存的会话可以用 `pi --continue` 重新打开。引导当前一轮和排在任务结束后执行是两种输入。上一轮提到的 Browser Use Pi 是另一项目。[默认工具](https://github.com/earendil-works/pi/blob/9a4dcacb77e6103b4b096380ab5f2e35cb99368b/packages/coding-agent/src/core/settings-manager.ts#L87) · [作者的浏览器技能](https://github.com/badlogic/pi-skills/blob/90bb51cae36515a648515b633a81c0c6efc8c74d/browser-tools/SKILL.md#L2-L8) · [按请求 ID 接受答复](https://github.com/earendil-works/pi/blob/9a4dcacb77e6103b4b096380ab5f2e35cb99368b/packages/coding-agent/src/modes/rpc/rpc-mode.ts#L775-L788) · [进程内队列](https://github.com/earendil-works/pi/blob/9a4dcacb77e6103b4b096380ab5f2e35cb99368b/packages/agent/src/agent.ts#L149-L180) · [会话恢复](https://github.com/earendil-works/pi/blob/9a4dcacb77e6103b4b096380ab5f2e35cb99368b/packages/coding-agent/docs/sessions.md#L3-L16)

**Pi Durable** 是同仓库的独立实验包。官方的“问一个人”示例把等待键、截止时间和下一步登记到任务，然后释放执行资源。员工答复时，应用向原任务发送带键的 `signal`。重复或过期答复都有明确结果，普通后续消息可以继续排队。示例用内存，实际跨进程恢复要配置持久存储，例如 SQLite。谁有权回复、员工看到哪张卡、卡对应哪个浏览器标签页，都由业务应用负责。[项目定位](https://earendil.com/posts/pi-durable/) · [人工等待示例](https://github.com/earendil-works/pi/blob/9a4dcacb77e6103b4b096380ab5f2e35cb99368b/packages/durable/test/examples/39-ask-a-person.ts#L24-L55) · [回执语义](https://github.com/earendil-works/pi/blob/9a4dcacb77e6103b4b096380ab5f2e35cb99368b/packages/durable/README.md#L252-L259) · [SQLite 和恢复](https://github.com/earendil-works/pi/blob/9a4dcacb77e6103b4b096380ab5f2e35cb99368b/packages/durable/README.md#L117-L142)

## 如何接进 CompanyAgent

| 环节 | CompanyAgent 实现进度 | 验收办法 |
|---|---|---|
| 独占与交还 | 员工主动点击“我来操作”或工具发出人工卡时，任务进入独占。员工面板继续显示可操作网页，Agent 网页工具和共享桌面工具受控制权检查。点原卡的“我做完了，继续”后才能核实原网页。 | 分别检查新调用、接管前已在执行的读取、截图、桌面工具和员工自己的面板输入。 |
| 原卡身份 | 持久化任务 ID、提问序号、工具调用编号和所有权。浏览器窗口仍在时另行核对原生标签页。 | 另一任务、新开的网页、重复点击、已经结束的旧卡都不能证明该次验证成功。 |
| 重启及排队 | 服务重启后仍保留原卡。输入 `/resume` 找回任务，输入“继续”显示待办，员工显式交还后才恢复处理。原网页丢失会记录无法核实。 | 人工步骤前排两条消息，关闭网页并终止应用。重启后核对原卡、未启动的模型和原队列；交还后逐条核对消息处理顺序与次数。 |
| 聊天窗口单独掉线 | 本机服务继续保持原卡和网页。重新连接后员工可以继续操作。 | 收起面板或关掉聊天窗口，重新连接即使网页已变化也仍等待原卡交还。 |

如果公司 OA 必须用员工已登录的办公 Chrome，可以单独评估微软的 Playwright 扩展。它让员工在连接时勾选允许接管的标签或标签组，每个标签同时归一个客户端。连接断开后标签组仍在，下次由员工选回原组。这个入口适合解决本机登录状态与标签归属，公司 Agent 目前仍使用自己的浏览器资料目录。[微软的标签选择与重连实现说明](https://github.com/microsoft/playwright/blob/99d4c415db3794d1c989be16ac4987f4529e3220/packages/extension/README.md#L37-L55)

回归使用本机测试网站、真实 Chrome 和模拟模型服务，覆盖员工主动接手、网站触发接手、关闭聊天窗口以及强制终止本机服务。工作站上的 Windows 和公司网站需单独验收。[主动接管和客户端重连](../tests/test_exclusive_takeover_ui.py) · [网页接管](../tests/test_web_panel.py) · [原卡答复](../tests/test_handoff_answer.py) · [进程重启及排队](../tests/test_resume_ui.py)

## Captcha Helper 是否适合

核对的是 GitHub 上自称 **Captcha Helper** 的 `hongshuo-wang/local-captcha-solver`。作者说明识别在浏览器本机完成。其隐私说明列出了扩展会读取网页上的图像、在部分情况下截取整个可见标签页再裁剪，以及潜在的网站访问权限。Chrome 和 Edge 版本的配置还声明了浏览器调试权限。[项目隐私说明](https://github.com/hongshuo-wang/local-captcha-solver/blob/856f339f95885f002c674a315e752be77f5eedb4/PRIVACY.md) · [扩展权限清单](https://github.com/hongshuo-wang/local-captcha-solver/blob/856f339f95885f002c674a315e752be77f5eedb4/wxt.config.ts#L82-L91)

这个扩展有自己的网页访问与操作入口，无法由 CompanyAgent 原任务卡的控制权自动约束。员工独占期间应使用现有的本机人工输入路径。对该扩展的判断来自公开源码与文档，此次项目没有加载它。
