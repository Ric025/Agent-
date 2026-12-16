# 从 Claude Code 的设计分析到 CompanyAgent 的停止与恢复

适用于 0.35.0。本文面向负责客户端、内核和验收的同事。员工操作可直接看[停止和继续](#停止和继续)。

## 参考范围

逐篇阅读了 [catyans/claude-code-source-analysis 固定版本](https://github.com/catyans/claude-code-source-analysis/tree/80caeac20d00885688cda5b953310da579ac37cb) 的 README 和 00–18，合计 20 份 Markdown，279,925 字节。该仓库的作者将内容描述为对一次源码泄露的个人分析。这个提交没有可安装模块，未见授予代码复用权的许可证。没有把其中的代码片段、提示词或推测的内部接口移入产品。这里复用的是公开协议、官方文档和本项目可独立验证的设计思路。

**架构决定**　保留本机 Python 运行时、SQLite 事件和动作记录、LangGraph 与内置执行循环。两个内核共用停止、权限、文件覆盖检查和断流恢复。不添加另一个调度器。若多套代码各自决定“已完成”“可以继续”“需要批准”，同一次点击就可能出现相互矛盾的状态。

| 可以采用的部分 | 本次落实方式 |
| --- | --- |
| 可直接使用的组件 | 沿用已安装的 LangChain 工具和中间件、LangGraph 的 SQLite 检查点、Playwright 浏览器，以及受权限控制的 MCP 连接器。Windows 新增本机 UI Automation 和 Office COM，见[桌面运行边界](Windows原生操作与持续执行.md)。 |
| 需要在应用内实现的行为 | 为每一轮绑定停止请求。主任务、子任务、重试和摘要均能收信号。未拼完的工具参数不能执行，结果不明的写入不能直接重放。用文件、页码、原始编号和操作回执核实完成情况。 |
| 应保留的公司规则 | 队列落盘，暂停保留顺序。子任务只读，桌面操作排他。网站要求员工验证时，原卡交还前禁止代理读取、截图或操作。对话压缩后仍可从本轮记录核对页码和交接码，无需让模型把这些内容记作长期偏好。 |
| 不直接采用的做法 | 不把中断后的操作自动转到后台，不从流式预览推断成功，不因模型认为“安全”就代替员工授权。没有启用云端远程控制或新增向第三方上传对话的记录服务。 |

## 停止和继续

- 输入框空着时点方块。有草稿时，方块在发送箭头左边，点它会保留当前输入。也可以在对话输入框按 `Esc`，或发送 `/停止`、`/stop`。输入法组词、选择菜单或弹窗先处理自己的 Esc。未发送的草稿只在当前页面保留，正式排队的消息会跨进程重启保存。
- “正在停止”表示客户端还在等本地操作退出。此时刷新页面或回到这张任务卡，会继续查询进度，不会重复发送停止指令。看到“已暂停”后可以检查文件，输入“继续”恢复。方块保留当前任务、已完成的进度和排队消息。菜单里的“取消对话里正在做的事”用于放弃当前轮。
- 程序重启后，输入 `/resume`，在列表中选中原任务。找回不会发起推理。普通暂停再发“继续”才恢复，排队的要求在原轮结束后按顺序处理。
- 员工接管了网页时，任何通用继续口令都不能交还控制权。回原任务卡点“我做完了，继续”，由程序重新核对原页面。网页关闭、标签已替换或账号页面仍需验证时不能记成成功。
- 操作在本机停下无法撤销对方已受理的提交、已经落盘的写入或正在执行的单个系统调用。断开客户端也不能保证远端 GPU 立即释放。原生点击、MCP 写操作等结果不明时，要先核对现场。不要按超时自动重复提交。

[Claude Code 交互说明](https://code.claude.com/docs/en/interactive-mode) 把 Esc 与待处理输入联系起来。这里按公司办公场景保留排队消息，暂停后禁止自动进入下一轮。[Codex 的中断请求](https://github.com/openai/codex/blob/main/codex-rs/app-server-protocol/schema/json/v2/TurnInterruptParams.json) 同时指定对话和轮次。我们沿用这个原则，使用本地会话 ID 和轮次对应的事件序号。

## 为什么点击后还会继续工作

| 复现条件 | 修复位置和验证方法 |
| --- | --- |
| 正在等首个响应头、模型输出一半断流、代理等 TLS 握手 | [cancellation.py](../agent/cancellation.py) 只中断当前调用持有的套接字。同步 httpx 用连接事件观察 TCP 和 TLS。标准库走 [netcancel.py](../agent/netcancel.py)，证书验证和重定向策略保留。用本地黑洞服务及自签名证书验证取消、拒绝不可信证书、正常传输和会话隔离。 |
| 连接出错后还在重试休眠，或者正在生成上下文摘要 | [中间件](../agent/lg/middleware.py) 和[临时断流重试](../agent/persistent.py) 等待任务事件，可以提前唤醒。整理中的同步建连也能中止等待。迟到的连接在发送之前关闭，取消时不提交半段摘要，停止后的消息仍排队。 |
| 已领到下一组、审批刚通过或最后一步恰好在返回 | [运行时](../agent/runtime.py) 和[分组逻辑](../agent/delegation.py) 共用停止检查。申请执行和宣布结束前再检查。审批决定和动作状态同一事务提交，旧轮次停止请求返回冲突并刷新。 |
| 页面还在加载或上一条浏览器命令迟到 | [浏览器](../agent/browser.py) 标记已放弃的调用。恢复后旧的排队工作也不能重新获得网页控制权。 |
| 脚本、转换程序、网页读取、连接器仍然阻塞 | 本地私有子进程按所属任务结束。读文件在页、段、行之间检查，转换成功才发布缓存。网页工具不缓存中断的响应。共享连接器独立发送，写入堵塞时仍可停止等待。未下发请求从本地作废，已开始发送的请求结果可能未知。 |
| Windows 进程没读完输入 | [CPython 3.12 的 Windows 实现](https://github.com/python/cpython/blob/3.12/Lib/subprocess.py)会在等待输出超时前同步写入。为 Office 和钩子单独送入数据，让控制线程继续轮询。只结束当前私有工作进程。 |
| Word 核对完毕、Excel 刚备份或文本刚生成时点击停止 | [文件交付](../agent/versions.py)在最终创建和替换前再次检查停止。大文件每 256 KiB 检查一次，Office 包在各部分之间检查。原件及旧成品仍保留。若磁盘写入已经完成，继续登记回执，避免恢复时重复追加。 |
| 提示挡住按钮、事件流丢失或上一轮的停止迟到 | 任务列表先提供活动轮次，历史还没载入时[输入框](../ui/app.js)也能发送带轮次的控制请求。丢失响应时先查本机控制状态，确认仍在同一轮且尚未停止才补发一次，后端再次核对。历史加载只接受最新一次请求的结果，避免迟到的旧快照把“已暂停”改回“运行中”。 |
| 停止已受理，刷新后方块却重新亮起 | 会话列表和详情从运行时取实时状态。若仍在收尾，页面只查询该会话，暂停期间禁用重复点击。两种内核、两个 Python 环境共 16 次浏览器试验，均在禁用事件推送、阻塞线程收尾时刷新。每次只收到一条暂停请求，放行收尾后才显示“继续”。 |
| 整理、网页交还或迟到的队列操作又让任务开跑 | 整理完成后加锁检查会话状态。收到新的停止时撤销交还后的待启动请求。收尾时仍可登记已完成的文件写入，但不会带走准备插话的消息。[队列接口](../agent/api_queue.py)也核对轮次，拒绝旧窗口发来的插话、立即发送与队首发送。 |
| 新发言刚显示方块，状态事件没有到达 | 浏览器回归在两套内核上都捕捉到了旧轮次。已有对话把编号 1 发到了编号 5 的新轮次，服务端正确拒绝了这个请求。首页首发时还可能没有轮次。现在[消息接口](../agent/server.py)在本次交付中取得轮次，首页与[资料库入口](../agent/api_kbops.py)也返回首发轮次。迟到消息不得把最新编号改小。 |
| 前一批材料有缺口，下一条独立回复又去读旧材料 | [独立逐字回复](../agent/completion.py)限定本次模型可见的对话内容，[提交检查](../agent/reading.py)拦下未经要求的工具调用。保留系统要求。带有条件、工作要求或附件时继续按正常任务执行。按消息标识、送达顺序、实际答复和额外工具调用分别验收。 |

HTTPX 的 trace 是可选扩展，事件细节会随 HTTPCore 版本演进。升级依赖时应运行真实连接测试，见 [HTTPX 扩展](https://www.python-httpx.org/advanced/extensions/) 和 [HTTPCore 扩展](https://www.encode.io/httpcore/extensions/)。操作系统可能继续完成已经开始的域名解析，内置连接路径会丢弃晚到的结果。同步原生解析器在返回检查点前可能仍需时间。

文件复制先写同目录临时文件。Windows 使用同目录排他重命名，支持硬链接的 POSIX 文件系统用链接创建目标。普通文件复制到不支持硬链接的卷时，保留独占创建方式，一旦开始最终写入会等它完成。原生 Office 交付要求整份发布，不满足时返回失败。停止不删除已留的备份。用户移动文件、网络盘断开或进程被强制结束时仍应核对磁盘和回执。

## 逐章取舍

各章名称来自[固定提交目录](https://github.com/catyans/claude-code-source-analysis/tree/80caeac20d00885688cda5b953310da579ac37cb)。表中列出本项目能验证的实现、已有能力和未采纳的建议。最右列是本地测试入口，便于在更新后重跑。

| 篇章 | CompanyAgent 的对应与决定 | 验证入口 |
| --- | --- | --- |
| [README](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/README.md) | 从[启动入口](../agent/__main__.py)开始按模块核对代码和测试，产品行为以官方接口及本地复现为准。仓库里没有可直接安装的 Claude 运行时。 | [run_all.py](../tests/run_all.py) |
| [00 总览](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/00%20总览.md) | 统一入口是 [Runtime](../agent/runtime.py)。模型给出候选步骤，实际执行前由本地策略、动作记录和授权决定。 | [test_task_completion.py](../tests/test_task_completion.py) |
| [01 启动](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/01%20启动流程.md) | 保留[配置迁移](../agent/config.py)、[公司策略](../agent/shared.py)、本机单实例和异常退出恢复。不能先放开权限再异步获取策略。 | [test_instance.py](../tests/test_instance.py) |
| [02 查询引擎](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/02%20查询引擎.md) | [内置循环](../agent/loop.py) 与 [LangGraph](../agent/lg/kernel.py) 都要可打断。结束前复核暂停、未读范围和排队消息。流式预览不能提交动作。 | [test_toolstream.py](../tests/test_toolstream.py) |
| [03 工具系统](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/03%20工具系统.md) | 沿用[工具注册表](../agent/tools/__init__.py)和[按需选择](../agent/toolsets.py)。只有可独立验证的只读工作可以并发，禁止预先执行尚未批准的写入。 | [test_toolsets.py](../tests/test_toolsets.py) |
| [04 BashTool](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/04%20工具详解-BashTool.md) | 本地[计算工具](../agent/tools/compute.py)和[钩子](../agent/hooks.py)有独立进程、超时及取消。Windows 桌面仅开放明确动作，不把任意 shell 当作鼠标替代。 | [test_stop_tools.py](../tests/test_stop_tools.py) |
| [05 AgentTool 与多 Agent](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/05%20工具详解-AgentTool与多Agent.md) | [分工](../agent/delegation.py)保留组序、范围和读完的证据，子任务跟随父任务停止。把超时任务悄悄转后台会让员工误以为已停，因此不采用。 | [test_auto_delegation.py](../tests/test_auto_delegation.py) |
| [06 文件与搜索](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/06%20工具详解-文件与搜索工具.md) | [路径策略](../agent/policy.py)拦截 Windows 设备名和特殊路径。[文本编辑](../agent/tools/fs.py)核对匹配并保留编码和换行，搜索跳过特殊文件，结果截断时明示。 | [test_originals.py](../tests/test_originals.py) |
| [07 权限](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/07%20权限系统.md) | 在[审批处理](../agent/runtime.py)中将一次批准和对应动作一起登记。等待批准、批准落盘和实际执行之间均可能被中断。模型分类结果不能作为员工审批。 | [test_stop_edges.py](../tests/test_stop_edges.py) |
| [08 状态管理](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/08%20状态管理.md) | [本机账本](../agent/store.py)是恢复依据。界面重新加载时从服务端重建状态，不依赖本页最后一条流式消息。 | [test_queue_crash.py](../tests/test_queue_crash.py) |
| [09 服务层](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/09%20服务层.md) | [模型协商](../agent/modelprotocol.py)保留当前端点、工具、图片和预算。重试按错误类型区分，不把权限失败当断流。连接器取消与关闭共享服务分开。 | [test_model_protocol.py](../tests/test_model_protocol.py) |
| [10 IDE Bridge](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/10%20IDE集成-Bridge.md) | [控制接口](../agent/server.py)同时核对会话和轮次，返回停止进度。事件流只用于显示进度，停止走独立的本机 HTTP 请求。无须引入远程接管服务。 | [test_stop_network.py](../tests/test_stop_network.py) |
| [11 记忆](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/11%20记忆系统.md) | [长期记忆](../agent/memory.py)有个人、工作区和推断画像的独立预算。优先放入明确记录，已展示的原文不再占推断画像的预算。仅按原文去重，保留大小写不同的编号，不删本地记忆。任务的具体进度存在动作账本、[读过的区间](../agent/readledger.py)和[视觉记录](../agent/visualnotes.py)。不额外把记忆清单发给外部筛选模型。 | [test_memory_flow.py](../tests/test_memory_flow.py) |
| [12 Skill 与插件](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/12%20Skill与插件系统.md) | [技能加载](../agent/skills.py)和[来源检查](../agent/skillhub.py)继续分离。技能能解释流程，不能扩大文件授权、绕过员工接管或改写停止键。参见 [Claude Skills](https://code.claude.com/docs/en/skills)、[Hooks](https://code.claude.com/docs/en/hooks)、[MCP](https://code.claude.com/docs/en/mcp)。 | [test_skillhub.py](../tests/test_skillhub.py) |
| [13 UI 渲染](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/13%20UI渲染层.md) | 继续用现有[网页界面](../ui/app.js)。等待停止时只锁定当前会话的停止按钮，显示“正在停止”，并避免提示浮层遮盖按钮。没有为终端特性重写整套界面。 | [test_stop.py](../tests/test_stop.py) |
| [14 命令](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/14%20命令系统.md) | `/resume`、`/stop`、`/status` 等交给[本地命令路由](../ui/app.js)，控制指令不能当普通要求排到后面。 | [test_resume_ui.py](../tests/test_resume_ui.py) |
| [15 功能开关](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/15%20Feature%20Flags与编译优化.md) | [设置](../agent/config.py)、实际平台能力与 IT 锁定分开。新版本默认不限步，显式上限保留。非 Windows 不宣称具备 UIA。 | [test_shared.py](../tests/test_shared.py) |
| [16 数据流与架构模式](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/16%20数据流与架构模式.md) | [并发结果](../agent/delegation.py)按组序和动作 ID 合并。界面先展示的片段与已提交的事实分开，损坏页和失败请求不算已读。 | [test_readledger.py](../tests/test_readledger.py) |
| [17 其他子系统](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/17%20其他子系统.md) | [短暂断流](../agent/persistent.py)允许重试未完成的模型请求，明确停止优先。员工接管是单独的锁，程序断线不能获得授权。 | [test_persistent_run.py](../tests/test_persistent_run.py) |
| [18 架构总结](https://github.com/catyans/claude-code-source-analysis/blob/80caeac20d00885688cda5b953310da579ac37cb/18%20架构设计总结.md) | 部署决策以验证过的行为为准。跟踪停止到退出的时间、缺失字段、重复动作、原件校验和及队列顺序。仓库的规模和提速估算不作为验收标准。 | [resume_batch.py](../tests/realmodel/resume_batch.py) |

## 需要交叉验证的细节

- 第 09 章涉及平台归属，按 [Anthropic 的 Microsoft Foundry 文档](https://platform.claude.com/docs/en/build-with-claude/claude-in-microsoft-foundry)区分平台与模型提供者。
- 第 11 章的示例对输出是数组还是含 `files` 的对象并不一致。模型输出应先验证结构。批量读取还要用独立清单核对具体页和字段。
- 第 12 章提到的 `O_NOFOLLOW` 只检查末级路径，不能据此断定父目录安全。参见 [Linux open(2)](https://man7.org/linux/man-pages/man2/open.2.html) 和 [Microsoft 文件命名规则](https://learn.microsoft.com/en-us/windows/win32/fileio/naming-a-file)。
- 第 13 章展示的二分查找随项目数对数增长。是否要做虚拟滚动，应测长对话渲染耗时、滚动掉帧与占用后再决定。

## 流式输出何时可以执行

[OpenAI 工具调用文档](https://developers.openai.com/api/docs/guides/function-calling/)介绍了如何合并同一序号的参数片段。[LangChain 的模型流](https://docs.langchain.com/oss/python/langchain/models)可对还在到达的片段给出预览。测试发现 SDK 会把某些残缺 JSON 预解析成看起来完整的字典。若直接执行，模型的一段未完成参数也可能写文件。

两个内核现在都先检查结束原因，再用[原始参数片段](../agent/toolstream.py)复原整批工具调用。LangGraph 还在[模型回调](../agent/lg/models.py)中分开记录各路推理，并将原文与 SDK 结果逐项比较。参数缺尾、重复键、同一批工具标识重复、内容不是对象或解析结果不一致时，这批动作全部不执行。允许模型重新生成一次完整调用，仍有问题时保留任务和队列。失败的模型草稿不能成为已完成的证据。

[内置循环](../agent/loop.py)为每次推理单独绑定请求、事件序号和流式回调。停止、返回或抛出异常后，旧回调不能把新片段推到下轮预览。[迟到片段测试](../tests/test_toolstream.py)让模拟模型先输出草稿、再报超长，随后在重试中和回复落盘后各回调一次。修复前，界面事件中混入两段过期文字。修复后，过期片段都被丢弃，账本中只有最终答复。LangGraph 根据当前工作线程识别调用。

## 回归入口

在项目根目录、使用安装过依赖的 Python 运行。浏览器测试需要 Playwright Chromium，LangGraph 测试需要完整依赖。无模型也可运行本地阻塞服务和模拟工具测试。

```bash
python -m unittest discover -s tests -p "test_stop*.py" -v
python -m unittest discover -s tests -p "test_resume*.py" -v
python -m unittest discover -s tests -p "test_stream_integrity.py" -v
python -m unittest discover -s tests -p "test_toolstream.py" -v
python -m unittest discover -s tests -p "test_queue_crash.py" -v
python tests/realmodel/stop_cycles.py --cycles 100 --out stop-cycles
python tests/realmodel/stop_cycles.py --cycles 100 --ui --out stop-ui-cycles
```

测试分别覆盖[模型和真实点击](../tests/test_stop.py)、[队列和审批竞态](../tests/test_stop_edges.py)、[进程及 MCP](../tests/test_stop_tools.py)、[网页接管](../tests/test_stop_browser.py)、[网络阻塞和证书](../tests/test_stop_network.py)。真模型重启压力入口见 [resume_batch.py](../tests/realmodel/resume_batch.py)，运行方式及 Windows 验收边界见[桌面操作与持续执行](Windows原生操作与持续执行.md)。

[反复暂停脚本](../tests/realmodel/stop_cycles.py)仅使用本机模拟 HTTP。请指定尚不存在的输出目录。两套内核各运行单任务与六个分组任务两种条件。分组时最多三路请求同时等待，分别模拟没收到响应头、流式回复只有前半段、错误响应只有前半段。每次恢复会故意重发上轮停止信号，再用正确轮次停下。另一个对话同时访问相同端点。最后一次才放开响应，检查排队顺序、任务身份和草稿隔离。

2026-12-14 在 macOS 的 Python 3.11.18、3.12.16 各运行三次不带 `--ui` 的 100 轮命令。合计完成 2,400 次暂停与恢复，服务端观测到 4,800 条阻塞连接断开。2,376 次旧轮次请求均被拒绝，2,400 次独立请求均获得对应答复。24 个任务各自的两条排队消息均按顺序提交一次。从发出暂停到本地线程退出、模拟端确认连接关闭，中位数为 2.6 毫秒，95 分位为 14.2 毫秒，最长 384.9 毫秒。这组脚本直接调用运行时，不能用它的时间代替界面点击延时。

带 `--ui` 的一组另计。Chromium 保持在同一个对话里，交替用 375 和 1440 像素宽的窗口，有草稿时点发送键旁边的方块，无草稿时点主方块。每次等界面出现“继续”，检查未发草稿和两条队列原文，再点“继续”。计时包含模拟服务端确认关闭连接和界面切换。一次循环恰好发送一次暂停和一次继续，重复、缺失、乱序均判失败。过期轮次由测试程序直接注入，其他对话的请求也直接从运行时发起。

两个 Python 环境各执行五次界面版命令，每次四种运行条件各 100 轮。四个研发版本与交付版合计 4,000 次点停和 4,000 次继续。模拟端确认 8,000 条阻塞连接关闭，3,960 次过期请求均被拒绝，4,000 个独立请求均得到对应回复。40 个任务各两条消息最终依次各交付一次。中位耗时 230.8 毫秒，95 分位 268.9 毫秒，最长 907.8 毫秒。

单看交付版的 800 次点停，模拟端确认 1,600 条连接关闭，792 个过期请求被拒绝，800 个独立请求正常完成。中位耗时 229.8 毫秒，95 分位 245.7 毫秒，最长 368.2 毫秒。额外模拟停止请求丢失、回执丢失和轮次变化共 48 次，重复检验迟到的模型回调 8 次。真实模型另见 [GX10 重启记录](Windows原生操作与持续执行.md)。

**员工独占时排队**　手动接管也会要求旧线程退出。旧版在这几毫秒内刷新对话，可能将已接管的原卡误当成方块的停止等待，导致回车没有发送。现在识别仍有效的员工接管卡，允许普通要求进入队列。保留禁止插队、禁止自动运行和只能从原卡交还的约束。[接管测试](../tests/test_exclusive_takeover_ui.py)主动拦住旧线程退出，刷新后立即发言，再延迟原网页画面、注入一次确认失败并测试恢复。

## 旧任务随版本升级

0.34.0 与 0.35.0 的源码分别在独立目录中启动，使用同一组临时数据和工作区。每个场景第一次启动旧进程并入队两条消息，强杀之后用新进程打开原数据目录，两个进程都用 `/api/state` 核对版本及内核。基于 [RestartInBrowser](../tests/test_resume_ui.py) 的五个用例，把第一次启动的工作目录切到旧源码，第二次切回新源码。页面在 Chromium 中实际操作，模型和业务网页均在本机模拟。

| 中断位置 | 恢复时检验 |
| --- | --- |
| 一项工具已完成，另有一张其他模式的任务卡 | `/resume` 能选中原卡，另一张保持暂停。输入“继续”后处理原要求与两条排队消息。 |
| 文件已写入，模型返回 503 | 找回不发起推理。恢复后核对内容、修改时间和动作次数，写入只发生一次。 |
| 网页等待验证、员工主动接手、网页要求登录 | 分三种情况启动。旧点击迟到不能交还，单发“继续”不能越过独占。失去原标签后不能确认已通过。交还后按序答复原要求。 |

Python 3.11.18、3.12.16 各测内置与 LangGraph 两套内核，每个组合跑五项，20/20 通过。每次沿用同一内核。旧设置的 10 步在载入时变为不限，40 步保持原值。此项单独统计，未验证 Windows 安装包升级、跨内核切换或在用业务数据。
