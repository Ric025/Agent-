# Agent-

Make local things and works simple

装在员工自己电脑上的办公 Agent：说一个目标，它分步完成——读文件、对账、写 Word 和 PPT、查公司资料、操作网页。对话、资料和任务记录只存在这台电脑上；模型用公司内网的服务（OpenAI 兼容接口）。编排用 LangChain / LangGraph。

还在开发中。哪些验证过、哪些还没有，见《Agent架构与选型.md》第 10 节。

## 从哪看起

| 位置 | 内容 |
|---|---|
| [`CompanyAgent/`](CompanyAgent/) | 程序。安装、启动、配置看 [`CompanyAgent/README.md`](CompanyAgent/README.md) |
| [`Agent架构与选型.md`](Agent架构与选型.md) | 架构和选型的唯一依据：分层、选型理由、权限与安全、功能清单、没验证的事、计划 |
| [`CompanyAgent/docs/`](CompanyAgent/docs/) | 各部分的规格和实现记录 |
| `Windows本机Agent技术架构.md`、`Windows本机办公Agent设计方案.md` | 最早的两份设计文档，只作背景；和上面冲突的地方以《Agent架构与选型.md》为准 |

## 装到公司电脑（Windows）

在 [Releases](https://github.com/Ric025/Agent-/releases) 页下载 `CompanyAgent-Setup-版本号.exe`：自带运行环境，双击安装，不用管理员权限。
安装包里不带任何模型：第一次打开时界面会提醒"添加模型"，选一家、填地址就能用。
想让同事装完就能用，可以把公司正式用的模型地址写在 `site.json` 里，和安装包放在同一个文件夹，安装时自动带进去（可选）。
说明见 [`CompanyAgent/docs/安装到公司电脑.md`](CompanyAgent/docs/安装到公司电脑.md)。

## 启动（开发、自己用）

```bash
cd CompanyAgent
bash start.sh          # macOS / Linux；macOS 也可以双击 启动.command。Windows 双击 start.bat
```

第一次启动会自动检查电脑、安装依赖。模型地址不在代码里：在界面"设置 → 模型"里点"添加模型"，或者把 `CompanyAgent/site.example.json` 复制成 `site.json` 填好（这个文件不进 git）。
