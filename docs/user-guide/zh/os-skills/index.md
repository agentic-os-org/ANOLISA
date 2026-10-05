# OS 技能库

OS Skills 是面向 AI Agent 的系统管理与 DevOps 技能库。它提供预构建的技能，使 Agent 能够执行常见的系统管理和自动化任务。

---

## 概述

OS Skills 覆盖三大领域：

- **系统管理** — 用户管理、服务控制、包管理、文件系统操作
- **云集成** — 云资源查询、实例管理、网络配置
- **DevOps 自动化** — CI/CD 流水线管理、容器操作、部署工作流

---

## 安装

```bash
anolisa install os-skills
```

源码安装需要 Python 3.6 或更新版本及 GNU Make。发布清单决定默认技能集合，
安装器只使用 Python 标准库。从源码检出目录安装供 cosh 使用的技能集合：

```bash
make -C src/os-skills install
```

如果 `python3` 不存在或版本过旧，为同一命令添加 `PYTHON3=/path/to/python3`。
安装器在修改文件前检查解释器版本。

普通用户继续使用原有的 `~/.copilot-shell/skills/` 目录；root 默认安装到
`/usr/local/share/anolisa/skills/`。系统资源的 `AWPRJ` 默认为 `anolisa`，可显式覆盖。
使用 `SKILLS_DIR=/absolute/path` 可选择其他技能集合目录；卸载时使用相同的值。
启动新的 cosh 会话后，运行 `/skills` 检查已安装的技能。

`INSTALL_PROFILE=user` 的默认路径由 `HOME` 推导；`HOME` 未设置、为空、为相对路径
或为 `/` 时安装直接失败，不会写到 `/` 下。没有家目录时，请显式传入 `PREFIX`、
`DATADIR` 和 `SKILLS_DIR`。

技能同名时，本地系统副本优先于 `/usr/share/anolisa/skills/` 中的 RPM 副本。
同一集合应选择一种交付方式；管理旧的源码安装时，将 `SKILLS_DIR` 指向原目录。

`make uninstall` 只删除 `make install` 记录在
`<datadir>/anolisa/components/os-skills/install-manifest` 中的技能目录。
缺少该记录时不会删除任何内容，并以非零状态退出，因此不会误删 os-skills
从未安装过的同名技能目录。`make install` 反向同理：遇到不是自己安装的同名目录
会直接拒绝，只有显式传入 `REPLACE_UNOWNED=1` 才会整体替换并记录，供后续卸载删除。
只有 `1` 会开启替换；`0` 或不设置时保持拒绝，其他取值会在改动任何内容前报错。
因此在此版本之前完成的安装，需要先执行一次 `REPLACE_UNOWNED=1 make install`，
之后才能正常卸载。被记录的目录整体归 os-skills 管理，每次安装都会整体替换，
请勿在这些目录中放置个人文件，自建技能请使用其他名称。安装失败或被中断时会放回原有技能，
记录保持不变；若记录已写入新技能后才被中断，则保留新安装的技能，并提示再次执行 `make install`
完成安装。若某一步无法撤销（例如集合目录变为只读），错误信息会指出遗留内容：
未能删除的新副本，或仍保存原有技能的 `.os-skills.*/.old` 目录。记录会保留历次安装的技能名，
新版本移除的技能在卸载时也会一并删除。
RPM 安装请通过包管理器卸载，raw `anolisa install` 部署请使用
`anolisa uninstall os-skills`，而不是 `make uninstall`。

一份记录只对应一个集合：`make install` 会拒绝记录中未登记的目录，
`make uninstall` 会连同技能一起删除记录，因此同时维护多个集合时请为每个
集合单独指定 `MANIFEST=`。卸载其中一个集合不会影响其他集合的记录与共享组件元数据。

---

## 快速开始

安装后，OS Skills 可供任何 ANOLISA 兼容的 Agent 运行时使用。Agent 可通过自然语言调用技能：

```
> "检查所有已挂载文件系统的磁盘使用情况"
> "重启 nginx 服务"
> "显示运行中的容器及其资源使用"
```

用户安装后，可用以下命令查找 ANOLISA 手册：

```bash
python3 ~/.copilot-shell/skills/anolisa-guide/scripts/check_docs.py
```

成功时，最后一行是可供读取的文档目录。刷新失败时，指南会在自身的安装目录下查找
`reference/`。如果设置了 `SKILLS_DIR`，请运行该集合中的脚本。

---

## 复用已有的 OpenClaw 安装

配置已有的 OpenClaw 安装前，先检查依赖：

```bash
python3 ~/.copilot-shell/skills/install-openclaw/scripts/install_openclaw.py \
  --skip-install-openclaw --precheck-only
```

跳过安装时，启动 Gateway 或安装 DingTalk 插件需要已有的 OpenClaw CLI。
CLI 缺失会在依赖预检阶段退出，模型预检和配置修改都不会开始。
如需只生成配置，将 `--skip-install-openclaw` 与 `--skip-gateway` 一起使用，
且不要传入 `--install-dingtalk-plugin`。此时依赖预检会跳过本机命令和安装权限检查。
除非指定 `--skip-preflight`，写入前仍会执行模型预检。没有 CLI 时也可使用
`--dry-run` 预演。

多个本地安装进程会依次读取、合并和写入 OpenClaw 配置。在 POSIX 系统上，
同一目录下的不同配置文件也会相互等待。如果等待约两秒后仍无法写入，
等待的安装进程会提示 `OpenClaw config busy` 并退出，不改动配置或备份。
等另一个安装进程结束后，再执行原命令。此机制不涵盖手动编辑或 Gateway 操作。

---

## 内核开发环境搭建

在 Debian 或 Ubuntu 上，从仓库根目录运行以下命令，准备内核模块开发环境。
安装脚本会更新 apt 软件包索引，并安装与运行内核匹配的头文件。

```bash
sudo bash src/os-skills/devops/kernel-dev/scripts/install-deps.sh
bash src/os-skills/devops/kernel-dev/scripts/check-env.sh
```

检查脚本使用 `dpkg-query` 查询软件包，成功时显示 `All dependencies are installed!`。
如果 dpkg 未报告错误，检查脚本会识别已安装且锁定版本的软件包。无需解除锁定。
如果 apt 找不到匹配的头文件，请从内核提供方获取。编译模块前，再次运行检查脚本。

编译上游内核时，`build-kernel.sh upstream` 会自行安装编译依赖。
软件包索引更新或安装失败时，脚本会在编译前退出。SRPM 流程需要 Alinux4。

在 Alinux4 上，从源码检出目录运行内核开发环境搭建脚本：

```bash
sudo bash src/os-skills/devops/kernel-dev/scripts/setup.sh
```

通用依赖安装失败时，脚本会向 stderr 输出错误并以状态码 1 退出，
不再安装内核开发包，也不会报告开发环境就绪，即使 GCC 和内核构建目录已经存在。
请先解决软件包安装失败的原因，再重新运行脚本；失败前已安装的软件包不会自动回滚。

---

## 技能分类

### 系统管理

| 技能 | 说明 |
|------|------|
| `disk-usage` | 检查文件系统磁盘使用 |
| `service-ctl` | 启动/停止/重启系统服务 |
| `process-mgmt` | 列出和管理进程 |
| `user-mgmt` | 用户和组管理 |
| `package-ops` | 包安装/移除/查询 |

### DevOps 自动化

| 技能 | 说明 |
|------|------|
| `container-ops` | Docker/Podman 容器管理 |
| `log-analysis` | 搜索和分析系统日志 |
| `network-diag` | 网络诊断（ping、traceroute、端口检查） |
| `cron-mgmt` | Cron 任务管理 |

---

## 与 Agent 运行时集成

OS Skills 与 cosh 及其他 ANOLISA 兼容运行时自动集成。技能在启动时被发现并加入 Agent 的工具清单。

```bash
# 验证技能已加载
anolisa status os-skills
```

---

## 配置

配置文件：`~/.config/os-skills/config.toml`

```toml
[skills]
# 启用的技能类别
enabled = ["system", "devops"]

[safety]
# 对破坏性操作要求确认
confirm_destructive = true
```

---

## OpenAI 兼容的 OpenClaw 预检

OpenClaw 安装器会在写入配置或启动 Gateway 之前，验证 `anthropic-messages`
（默认值）和 `openai-completions` 两种协议：

```bash
python3 SKILL_DIR/scripts/install_openclaw.py --billing payg \
  --api-key-env BAILIAN_API_KEY --provider-api openai-completions \
  --base-url https://dashscope.aliyuncs.com/compatible-mode/v1 --model-id "$OPENAI_MODEL"
```

将 `SKILL_DIR` 替换为已安装的 `ai/install-openclaw` 目录，并将 `OPENAI_MODEL`
设为配置端点支持的模型。通过 `--base-url` 提供完整的兼容 API Base URL。
选择该协议不会替换计费计划的默认 Base URL。预检在基础路径后追加
`/chat/completions`，保留查询参数。如果已提供完整端点，则不会重复追加路径。
请求使用 Bearer API Key、用户消息 `ping` 和 `max_tokens: 1`，超时由
`--preflight-timeout` 控制（默认 20 秒）。HTTP、认证或网络失败会在写入配置前停止，
并复用现有的提供商诊断。请使用最终的 HTTPS 地址。兼容协议预检会对明文 HTTP
发出警告，遇到重定向时停止。

`--skip-preflight` 可显式延后端点验证。未支持的提供商协议保留原有跳过提示。
`--dry-run` 仍会执行预检，除非显式跳过。`--precheck-only` 仅检查本地依赖，
不会发送模型请求。端点需要接受标准 Chat 请求。需要额外提供商参数的模型，
应通过其支持的配置进行验证。

---

## 参见

- [anolisa CLI](../getting-started/anolisa-cli.md)
