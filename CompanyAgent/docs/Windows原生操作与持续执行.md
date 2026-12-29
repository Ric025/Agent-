# Windows 原生操作与持续执行

适用 CompanyAgent 0.35.0 源码。当前没有 Windows 测试机。已完成跨平台协议、进程退出、回执恢复、浏览器点击以及本地模型测试。**真正的 Windows UI Automation、桌面版 Office COM 与打包后的运行效果仍待 Windows 验收**。下方命令能用临时样本单独检查，测试不会要求使用业务文件。

## 先试哪三件事

| 用途 | 可以对 Agent 说 | 预期动作 |
| --- | --- | --- |
| 核对合同 | “直接调用 Word，把《交接.docx》正文中唯一的编号 00123 换成 00654，另存为《复核.docx》。重新打开确认编号，保留原件。” | `desktop_word` 在副本定位、替换、保存并重开，交付新文件。匹配多处时要求更长的定位文字。 |
| 复算表格 | “直接用 Excel 把订单.xlsx 里核算表的 B3 改成 27，另存到核对.xlsx，然后给出原表和新表的 B4 公式、计算结果。” | `desktop_excel` 读取源区域，在私有副本写入重算，保存重开，再读目标区域。若 B2 为 65、原 B3 为 23、B4 为 `=SUM(B2:B3)`，应报告 88 到 92。 |
| 操作窗口 | “打开 Windows 记事本，先查看窗口，在空白编辑框填入‘现场记录 00123’，核对文字，先不保存。” | `desktop_open` 绑定目标，`desktop_look` 列控件，`desktop_do` 请求确认并按最新编号操作，重新观察。输入会替换控件内容，先核实目标是空白框。 |

Word 和 Excel 的专用工具由员工电脑上安装的 Office 打开私有副本，不连接员工当前正在编辑的文档。**未保存的前台更改不会进入副本**。桌面控件通道可打开、观察和操作可识别控件，受 Windows 前台窗口和 UIA 提供程序能力限制。只想读取普通办公文件时仍可使用现有文件工具。

## 客户端、模型和数据

员工电脑运行界面、权限判断、工具、队列、动作记录、检查点、记忆和版本记录。GX10 或其他公司模型服务器只负责推理。同一任务可以有多个只读子代理，只有主任务可操作桌面。所有会话共享桌面独占锁，操作逐项执行。

```text
员工操作 ──→ 本地 Runtime ──→ LangGraph 或内置循环 ──→ 获准的模型端点
                 │                    │
          SQLite 与工作区      审批、范围与接管检查
                                      │
                          Windows 私有工作进程
                         ├─ UIA   当前窗口控件
                         └─ COM   Word / Excel 副本
                                      │
                        回读核验、写入回执、版本与成品
```

本地存储与推理出站分开处理。工具返回的正文、控件文字、相关图片可能发送到已选模型。外部 API 不具备本地数据隔离性质。涉及内部资料应配置经批准的内网端点并核对出站策略。测试报告不包含端点地址、密钥或员工文件内容。

## 运行边界

### 桌面控件

- 仅 Windows 交互用户会话。工具能力检查要求当前模型能调用工具、上下文至少 24,000。结构化控件及 Office 读写不要求模型看图，截图另需视觉能力。
- 程序名单仅限 Word、Excel、PowerPoint、记事本、计算器。拒绝模型传入路径、启动参数、脚本或任意 COM 类。多个同名窗口未明确时要求先选定。系统拒绝切换前台时返回失败。
- 用可执行文件路径、窗口句柄、进程号与创建时间、标题核对窗口。控件编号只属于本轮观察。动作前重查控件身份、位置和内容，动作后原编号失效。点击、替换文字、发送单个受限按键都要确认，全放行也一样。滚动按执行权限处理。
- 发现密码框、验证码等可识别的受保护输入或敏感标题时，隐藏该次观察的所有控件、标题和图片，废弃旧编号，避免标签和输入框分离时暴露相邻内容。跨进程控件不进入文本清单。发现跨进程控件或控件树遍历不完整时禁止附图。可用时调用 `PrintWindow` 单独取目标窗口，前后两次控件观察不一致则舍弃图片，失败不会改取全屏。控件分类无法覆盖所有敏感内容，仍需避免在敏感窗口中启用。
- 员工接管优先。锁定期间停止代理读网页、截图、原生桌面操作和 Office 操作。重启不能沿用旧的控件编号。员工在原任务卡交还后还需要重新检查网页。

### Word 与 Excel

[工具入口](../agent/tools/desktop_office.py)校验工作区相对路径、原件授权、来源与目标版本。[包检查](../agent/native/packages.py)限制大小和部件，拒绝检测到的宏、外部取数、嵌入对象和危险字段。只接受普通 `.docx` 和 `.xlsx`。不支持旧格式原生写入、宏工作簿、密码文档、远程路径或通过链接跳出授权目录。此处的保守检查无法替代 Office 自身的受保护视图、企业策略及补丁。

| 路径 | 支持范围 | 必须保留的证据 |
| --- | --- | --- |
| Word | 每段最多读取 6,000 字符，新建、追加、唯一正文替换。按 `next_offset` 继续。范围针对正文，页眉、文本框、批注、版式和嵌图需另行核对 | 关闭后重新打开，正文与期望值一致。全文核验按同版本连续字符范围计数。 |
| Excel | 按工作表和 A1 区域读写，每批最多 1,000 格。支持普通值、本表算术与 SUM、COUNT、MIN、MAX、AVERAGE、ROUND。超过 15 位的编号使用字符串 | 写入后重算并重开比较数值和公式。通读按各工作表的 UsedRange 核对，不能以一个选区代替全部工作表。 |
| 发布到工作区 | 优先用 `source` 指定原件、`path` 指定新副本。覆盖原件另行批准。目标被替换或来源发生变化时停止 | 保存到私有目录，校验回执和 SHA-256，再经现有版本机制发布。恢复时核对相同动作、输入和磁盘内容。 |

Excel 的 [Value2](https://learn.microsoft.com/en-us/office/vba/api/excel.range.value2) 会用数字表示日期、货币等数据。工具用 `values` 保留原值，用 `display` 补充实际显示的日期、百分比和金额格式。[Text](https://learn.microsoft.com/en-us/office/vba/api/excel.range.text) 可能受列宽影响，全是井号时不当作有效值。[pywin32](https://github.com/mhammond/pywin32/blob/main/com/win32com/src/oleargs.cpp) 可能把错误值转成整数。对可能的[错误代码](https://learn.microsoft.com/en-us/office/vba/api/excel.xlcverror)，使用 [IsError](https://learn.microsoft.com/en-us/office/vba/api/excel.worksheetfunction.iserror) 核实原单元格。读取时在 `errors` 标明地址和错误，写入区域有计算错误时不发布。

[Office 执行器](../agent/native/office.py)通过 `DispatchEx` 请求独立应用实例，拒绝已可见或含其他文档的实例。禁用自动化宏，Excel 关闭事件并禁止更新外部链接。UIA 与 Office 在不同模式下初始化 COM。超时或停止只结束本次工作进程，不按进程名清理员工的 Office。版本 37 起，工作进程把自己启动的那个专用 Office 进程放进一个作业对象（句柄关闭即结束其中进程），工作进程被停止、超时结束或崩溃时，该 Office 进程随之结束，不在后台留下隐藏的 Word 或 Excel。只绑定认得准的那一个：窗口属于手里的 COM 对象、进程在启动之后才出现、映像名相符。Excel 取 `Application.Hwnd`，Word 临时改标题找到主窗口后改回，找不到时借一个隐藏的空白文档的窗口句柄，用完不保存关闭。认不准或绑定失败时不绑定，行为与之前相同，此时被模态对话框阻塞的专用实例仍可能需要人工检查。正常完成时先让它自行退出再解除绑定。此机制尚未在 Windows 真机验证，验收脚本的 `stop-word`、`stop-excel` 两项用于核对。

[恢复回执](../agent/tools/office_checkpoint.py)用于处理“文件已经发布、动作结果还没登记”的崩溃窗口。可证明已写入时补登记，原件变化或副作用不明时先核实。普通网页提交和桌面点击无法从文件哈希判断结果，不应声称全局恰好执行一次。

模型自行换调用编号重发写入时，仍需核对实际动作。除相同参数外，还对照当前轮该成品的最新 Office 登记。Word 比对换行后的正文和要替换的内容，防止另存后又对副本原地追加同一段。Excel 对照工作表、实际区域和逐格值。单个地址 `b3` 与 `B3:B3` 等价，数字 34 和 34.0 等价，文字 “0034” 和数字 34 不等价。默认工作表与同名显式工作表只在回执可证明是首表时才视为等价。新一轮明确要求仍可重新执行，原件授权照常。

## 持续执行如何工作

1. 配置 v35 将旧版本默认的 `budgets.sub_agent_steps=10` 迁移为 `0`，即不按步数中断。旧设置没有记录该 10 是用户输入还是默认，升级统一处理。手工设为 40 等其他上限继续保留，升级后也可以重新选择 10。主任务显式设置的步数、工具次数和时长照常遵守。
2. 任务适合拆分时，客户端先做工作量估计，再分派独立只读组。默认上限是同时 3 组、总计 8 组。图内核达到框架的递归限制时，确认存在新的成功工具记录、有待办且没有显式硬上限，才从同步检查点继续。重复相同请求、反复没有有效输出、缺少权限或缺数据仍可停止。
3. 对已有进度的任务及正在执行的子计划，[连接恢复](../agent/persistent.py)只重试未完成的推理。额外重连默认允许在 30 分钟内发起（版本 39，以前是 120 秒），等待间隔为 1、2、4、8、16 秒，之后最长 30 秒；电脑睡着的时间不算在这 30 分钟里。`budgets.reconnect_seconds` 可设为 0 至 86,400 的整数，0 关闭额外重连。每个网络请求有自己的超时，这个窗口不等于总运行时限。凭据错误、拒绝访问或明确停止不触发持续重连。
4. 务必区分暂时断流、用户停止、进程退出和人工接管。进程重启后要 `/resume` 找回再输入“继续”。一条已登记的队列消息只在轮到时转成用户发言。停止和恢复细节见[逐章设计对照](Claude%20Code%20设计对照与停止机制.md)。
5. 长任务的完成标准来自原始任务、文件区间、每组实际结果和已验证的成品。最近一段对话可以压缩，完整动作仍留在本机。损坏文件要明确列出，不能填空猜数。详细见[分工与长任务压测](自动分工与长任务压测.md)。

### 为什么用本机保存进度

[GPT-6.3 Astra 的 persistent reasoning](https://developers.openai.com/api/docs/guides/persistent-reasoning) 使用特定托管模型与 Responses API 的运行能力，不能把相同参数直接加在任意 OpenAI 兼容端点上。本项目保留原 Chat Completions 接口，没有调用 Astra。借鉴 [Codex Goals](https://developers.openai.com/cookbook/examples/codex/using_goals_in_codex) 和[目标续跑条件](https://github.com/openai/codex/blob/main/codex-rs/ext/goal/templates/goals/continuation.md)中根据证据检查目标是否完成的方式，结合 [Anthropic 的长任务工程实践](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents)与 [LangGraph 持久化执行](https://docs.langchain.com/oss/python/langgraph/durable-execution)，将进度保留在模型以外，换端点时仍可继续。

## Windows 安装与验收

在普通 Windows 员工帐户、桌面已解锁、已装并激活 Microsoft Word 和 Excel 桌面版的环境运行。首次使用 Office 先完成许可和首次启动对话框。建议在专用测试会话运行，测试期间不要切换前台窗口。运行时不需要模型密钥。

1. 源码部署第一次运行 `start.bat --setup`，安装结束后可用 `start.bat --check` 检查。依赖包括 pywin32、uiautomation、comtypes、Pillow、python-docx、openpyxl。安装包部署可从 `app` 子目录启动验收。
2. 双击 `windows-acceptance.bat`。默认执行 3 轮，生成 `%USERPROFILE%\CompanyAgent-Windows-<时间值>.json`。自定义输出路径时文件必须尚不存在。带参数启动时结束后直接返回退出码。每个检查开始前会把已有结果和当前项写回报告。中断后报告若仍标记为 `running`，可看最后一项定位未完成的步骤，不能判为通过。
3. 只有 Windows 平台、`passed=true`、`status=passed` 且所有明细通过才算完成。明细最后两项 `stop-word`、`stop-excel`（版本 37）各启动一个专用 Office 实例，强行结束自己的工作进程，再确认那个 Office 进程已经不在。若报“没有认出这次启动的 Office 进程”，说明这台电脑上绑定没有生效，停止后可能留下隐藏的 Office。退出码 0 代表成功，1 代表检查失败，非 Windows 运行 Python 验收入口会写 `not_run` 并返回 2。没有 Python 运行时时批处理直接返回 2。
4. 公司可以在共享目录 `settings.json` 中设置 `{"locked":{"desktop":{"enabled":false}}}` 统一关闭桌面能力。此策略不能替员工开启。部署验收独立使用临时配置和合成文件，不验证公司的真实凭据、站点或业务审批流。

```bat
windows-acceptance.bat --rounds 3 --out "%USERPROFILE%\Office-check-01.json"
```

| 检查项 | 验收程序实际核对什么 |
| --- | --- |
| driver、window | 依赖和驱动可用，在独立测试窗口取图、替换并读回文字、发送 Home 验证光标位置、点击按钮并收到窗口消息。 |
| word-N | 新建、另存替换、追加及回读，独立解析三段正文，校验来源和成品哈希。 |
| excel-N | 创建并修改副本，关闭重开，检查公式、前导零与计算缓存 88 → 92。 |
| format-N | 用 Excel 只读打开单独的合成表，区别除零、缺失值与恰好同码的负数，检查日期和百分比显示以及原件哈希。 |
| restart-N | 在 Word 发布与动作登记之间强杀测试进程。重启后先查找、再显式继续，核对只追加一次、成品记录与两条排队消息的顺序。 |

上面的离线验收用脚本模型驱动真实 Windows 路径。[脚本入口](../agent/native/acceptance.py)通过运行时接口恢复。完整浏览器的 `/resume` 另由[界面测试](../tests/test_resume_ui.py)和[真实模型压力脚本](../tests/realmodel/resume_batch.py)覆盖。要单独做 Windows 与内网模型联调，需要在该机配置获准模型，安装测试用 Playwright Chromium 后运行下方命令。这里的路径和模型名为占位符。

```bat
.venv\Scripts\python.exe tests\realmodel\native_office.py --windows --restart --cut-stream --kernel langgraph --endpoint "内网端点名称" --model "模型ID" --out "%TEMP%\office-live-01"
.venv\Scripts\python.exe tests\realmodel\resume_batch.py --parallel-required --mid-plan --click-stop --long --tiff-pages 24 --broken --seed 26121473 --kernel langgraph --endpoint "内网端点名称" --model "模型ID" --out "%TEMP%\resume-live-01"
```

上述第二条会把 20 份合成材料发给指定端点，输出目录应使用新名称。加上 `--with-draft` 可复测输入框有未发送文字时的独立停止键。要测两种内核，改为 `--kernel builtin` 并更换输出目录。没有 Windows 时 `native_office.py --simulate-office` 可测试编排与文件核验，报告标明 `object-model-double`，不能据此通过真机验收。

要使用日常工具菜单执行恢复测试，在第二条命令中加上 `--normal-tools`。两次启动都不精简工具列表。审批模式为全放行，验收程序另在实际执行前限制为本批合成材料的只读操作，报告中 `guard_denials` 单列尝试越界的工具。要测大部分工作已完成时的停止，把 `--mid-plan` 改成 `--cut-after-reads 45`，把 `--tiff-pages 24` 改为 `--tiff-pages 56`。此项会模拟一次只能接收一张图的网关。

**Windows 依赖预检**　2026-12-14 在 macOS 上使用 uv 0.13.15，针对 Windows x64 解析 `requirements.txt`，要求全部包有预编译发行文件。Python 3.11、3.12、3.13 分别解析到 145、145、140 个包，均包含 pywin32 312、uiautomation 2.0.29、comtypes 1.5.0 和 Pillow 13.0.0。3.13 受可选 OCR 依赖的版本条件影响。这次检查不等同于实际在 Windows 安装或导入这些库。公司正式部署仍需在已批准的软件源和实际系统上复测。

```bash
uv pip compile --python-platform x86_64-pc-windows-msvc --python-version 3.12 --only-binary :all: requirements.txt
```

## 本次验证的读法

- **实际 GX10-A**。模型为 `nvidia/Qwen3.8-Flash-Next-FP4-Local`。提示没有要求使用子代理。固定样本的 10 步对照在 24 页 TIFF 任务中暂停，解除默认上限后同种子核对 89/89 个字段。80 页样本初测为 137/145，系统标出缺项。修复跨段读图记录后，同种子复测为 145/145，耗时 791.81 秒。网关压力脚本可注入单请求图片上限和断流，模型回答仍来自 GX10。
- **真实界面点方块**。23 轮，每轮 20 份合成材料，未提示使用子代理。全部自动分为 8 组。18 轮在三路推理并发时点停，5 轮等其余七组完成后再点停。23 轮均在本机停止，强退并重启后用 `/resume` 选回原任务，找回时自动模型调用均为 0。输入“继续”后，46 条排队消息按序各送达一次。SQ05 起还检查点停时保留未发送的草稿。原件哈希均一致，未调用或询问 OCR，未发现最终误报完成。
- **逐项验收**。计入答复内容和字段核对，研发各版合计 20/23 轮通过。14 份故意损坏的图片共 42 项不可读。可核对的 2,350 个字段中核实 2,334 个。SQ09 的第一条排队答复多写了旧任务说明。SQ11 的 CSV 与 TIFF 记录混在一起，16 项保留缺口。SQ14 的子报告重复引用两项出处，保留原判未通过。修正后分别用同一种子复测，见[长任务记录](自动分工与长任务压测.md)。SQ21 的编号和队列均正确，但末句有残缺，已另行修正。交付代码的 SQ22、SQ23 均通过，共核实 271/271 个可读字段，另有 3 项因样本损坏未核实。
- **直接操作 macOS 应用**。在本机 Word 和 Excel 各操作 3 轮合成副本，用 python-docx 与 openpyxl 独立核验。三次文档合计与 Excel 公式缓存分别为 88、92、106。此项仅验证 Mac 应用与样本。
- **真实 GX10 与 Office 对象替身**。带断流和重启的 10 轮中 9 轮全部通过。OW07 的原件和成品内容正确，但 Excel 有两笔成功写入。该轮参数记录不足，无法区分纠错与重发，保留失败。OW08 同种子重跑通过。新增写入参数核验、等价调用拦截后，OW09 同种子和 OW10 另一内核均通过。两次都是恢复已落盘的 Excel 写入并追加一次 Word，排队消息没有发起工具操作。
- **跨平台 Office 压力**。用脚本模型、Office 替身及真实 SQLite、文件和进程，在两套内核执行 6 轮 96 动作与 26 轮 400 动作，共 10,976 个动作。每轮 3 次进程中断、3 次模型流中断，累计各 96 次。最后四轮在交付代码上运行，覆盖两个 Python 版本与两种内核，逐一核对了 1,600 个动作。上述结果不能证明 Windows 组件已安装、COM 可用或原生窗口能切换焦点。
- **模型适配模拟**。五种接口条件两套内核共 210 组回环测试。另以项目定义的 DeepSeek 1017 配置模拟 1,048,576 上下文和 393,216 输出上限，执行 16 轮长文、窗口边界、并行材料测试。没有连接公司 GPU 服务器、没有运行 DeepSeek 权重，不能据此推断真实模型准确率、吞吐或全部多模态模型兼容性。

下表按试验顺序保留各版结果。计时从发起实际点击到本机确认暂停且没有在途请求，不代表生产环境时延或服务器释放显存的时间。SQ11 起使用日常工具菜单。旧轮次仍按最初的脚本判分。

| 轮次 | 内核 | 合成种子 | TIFF 页数 | 点停时在途 | 本地停止确认 | 可核对字段 | 整轮验收 |
| --- | --- | --- | ---: | ---: | ---: | ---: | --- |
| SQ01 | LangGraph | 26121471 | 15 | 3 路 | 58 毫秒 | 80/80 | 通过 |
| SQ02 | 内置 | 26121472 | 17 | 3 路 | 47 毫秒 | 79/79 | 通过 |
| SQ03 | LangGraph | 26121473 | 24 | 3 路 | 56 毫秒 | 86/86 | 通过 |
| SQ04 | 内置 | 26121474 | 20 | 3 路 | 58 毫秒 | 85/85 | 通过 |
| SQ05 | LangGraph | 26121475 | 19 | 3 路 | 50 毫秒 | 84/84 | 通过 |
| SQ06 | 内置 | 26121476 | 22 | 3 路 | 52 毫秒 | 84/84 | 通过 |
| SQ07 | LangGraph | 26121477 | 48 | 3 路 | 40 毫秒 | 110/110 | 通过 |
| SQ08 | 内置 | 26121478 | 52 | 3 路 | 49 毫秒 | 117/117 | 通过 |
| SQ09 | LangGraph | 26121479 | 24 | 3 路 | 55 毫秒 | 86/86 | 回复多写 |
| SQ10 | LangGraph | 26121479 | 24 | 3 路 | 54 毫秒 | 86/86 | 通过 |
| SQ11 | 内置 | 26121480 | 16 | 3 路 | 66 毫秒 | 65/81 | 读件缺项 |
| SQ12 | 内置 | 26121480 | 16 | 3 路 | 91 毫秒 | 81/81 | 通过 |
| SQ13 | LangGraph | 26121481 | 56 | 1 路 | 56 毫秒 | 118/118 | 通过 |
| SQ14 | LangGraph | 26121479 | 24 | 3 路 | 59 毫秒 | 86/86 | 子报告原判未过 |
| SQ15 | LangGraph | 26121479 | 24 | 3 路 | 97 毫秒 | 86/86 | 通过 |
| SQ16 | 内置 | 26121480 | 16 | 3 路 | 193 毫秒 | 81/81 | 通过 |
| SQ17 | 内置 | 26121482 | 40 | 1 路 | 52 毫秒 | 102/102 | 通过 |
| SQ18 | LangGraph | 26121483 | 24 | 3 路 | 46 毫秒 | 86/86 | 通过 |
| SQ19 | LangGraph | 26121556 | 128 | 1 路 | 49 毫秒 | 190/190 | 通过 |
| SQ20 | 内置 | 26121480 | 16 | 3 路 | 52 毫秒 | 81/81 | 通过 |
| SQ21 | LangGraph | 26121556 | 128 | 1 路 | 56 毫秒 | 190/190 | 通过，末句残缺 |
| SQ22 | 内置 | 26121480 | 16 | 3 路 | 45 毫秒 | 81/81 | 通过 |
| SQ23 | LangGraph | 26121556 | 128 | 1 路 | 53 毫秒 | 190/190 | 通过，摘要回退到本地清单 |

## 可复用的公开资料

- [OpenAI Computer use](https://developers.openai.com/api/docs/guides/tools-computer-use) 与 [Python 示例](https://github.com/openai/openai-cua-sample-app/blob/main/python-app/README.md)、[Claude Computer use](https://platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool) 与 [Anthropic 实践](https://github.com/anthropics/claude-quickstarts/blob/main/computer-use-best-practices/README.md)用于设计“观察、执行、复核”的循环。这里自己实现 Windows 工具，未启用托管桌面服务。
- [Microsoft UFO](https://github.com/microsoft/UFO/blob/main/documents/docs/ufo2/app_agent/commands.md)、[Word COM](https://github.com/microsoft/UFO/blob/main/documents/docs/mcp/servers/word_com_executor.md)、[Excel COM](https://github.com/microsoft/UFO/blob/main/documents/docs/mcp/servers/excel_com_executor.md) 和 [Windows-MCP](https://github.com/CursorTouch/Windows-MCP/blob/main/src/windows_mcp/desktop/service.py)用于比较控件操作与应用接口的边界。实际依赖 [UIAutomation for Windows](https://github.com/yinkaisheng/Python-UIAutomation-for-Windows) 和 [pywin32](https://github.com/mhammond/pywin32/blob/main/com/win32com/client/__init__.py)。
- 平台约束参见 Microsoft 的 [UIA 控件模式](https://learn.microsoft.com/en-us/dotnet/framework/ui-automation/ui-automation-control-patterns-overview)、[UIA 线程模型](https://learn.microsoft.com/en-us/windows/win32/winauto/uiauto-threading)、[Word Documents.Open](https://learn.microsoft.com/en-us/office/vba/api/word.documents.open)、[Excel Workbooks.Open](https://learn.microsoft.com/en-us/office/vba/api/excel.workbooks.open) 及 [AutomationSecurity](https://learn.microsoft.com/en-us/office/vba/api/excel.application.automationsecurity)。
