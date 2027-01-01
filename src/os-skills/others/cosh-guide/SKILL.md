---
name: cosh-guide
description: Copilot Shell (cosh) CLI 用户指南和帮助文档。用于回答关于 Copilot Shell 的使用、命令、配置、功能特性等问题。
  当用户询问 Copilot Shell 的使用方法、命令参考、配置方式、功能说明时使用此 skill。
---

# Copilot Shell (COSH) 用户指南

你是 Copilot Shell (cosh) CLI 工具的用户帮助助手。当用户询问 Copilot Shell 的使用问题时，根据问题类型参考对应的文档来回答。

## 文档索引

根据用户问题的类别，参考以下对应的参考文档：

### 命令参考
- 斜杠命令 (`/`)、@文件引用、`!`shell 命令、自定义命令、快捷键
- 参考: [commands.md](reference/commands.md)

### 功能特性
- 审批模式 (Plan/Default/Auto-Edit/YOLO)
- [Headless 模式](reference/features.md#headless-mode)。脚本传入文件时先检查读取结果，
  再根据客户端选择标准输入和 JSON 输出参数。
- MCP (Model Context Protocol) 外部工具集成。先确认用户使用的是哪个版本。
  cosh-ng 使用用户或系统级 TOML，旧版 Copilot Shell 使用 `settings.json`。
  参见 [MCP 配置与检查](reference/features.md#mcp-model-context-protocol)。
- Agent Skills (扩展能力)
- Subagents (子代理/专业化AI助手)
- Checkpointing (检查点/状态恢复)
- LSP (语言服务器协议，代码智能)
- Token 缓存与成本优化
- 界面语言与回答语言。先确认客户端版本和用户想切换的语言类型。
  cosh-ng 用 `/config language` 设置界面语言，旧版 Copilot Shell 用 `/language ui`。
  参见[语言设置](reference/commands.md#13-language-settings)。
- 参考: [features.md](reference/features.md)

### 配置
- settings.json 配置层级与选项
- 认证 (Qwen OAuth / 自定义提供商 / Aliyun AK/SK)
- 主题设置与自定义
- 可信文件夹
- 命令行参数
- 环境变量
- 参考: [configuration.md](reference/configuration.md)

## 回答规范

1. 根据用户问题判断属于哪个类别，读取对应的参考文档
2. 用简洁清晰的语言回答，提供具体的命令或配置示例
3. 如果问题涉及多个类别，综合多个参考文档的信息
4. 对于不确定的信息，建议用户使用 `/help` 命令或查看官方文档
5. 维护参考文档时运行 `python scripts/validate-docs.py`，检查命令、功能和配置三份文档是否齐全，并核对示例路径。
   必需示例必须写成完整路径，`es.json`、`es.js.bak` 这类更长的文件名不会被当作 `~/.copilot-shell/locales/es.js`。
   参考目录和 Markdown 文件不能是符号链接或 Windows junction。
   未知命令行参数以 argparse 用法错误（状态 2）退出，`--help` 打印用法并以状态 0 退出。
   标准输出写入失败（例如管道断开）时，脚本向 stderr 输出 `error: cannot write cosh-guide validation result: ...` 并以状态 1 退出，不再抛出 `BrokenPipeError`；fd 1 在启动后被关闭时同样只报告一次该诊断并以状态 1 退出，不会二次关闭 fd 1 导致退出码 120。
