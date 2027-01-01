---
name: install-qwenpaw
version: 1.0.0
description: 在 Alibaba Cloud Linux 4 (Alinux 4) 服务器上完成 QwenPaw AI 助理的安装部署，包括脚本安装、直接写入配置文件、百炼模型 API Key 配置、钉钉频道接入。当用户需要安装 QwenPaw、部署 AI 助理、配置钉钉机器人或百炼模型时使用此技能。
layer: application
lifecycle: usage
---

# QwenPaw Linux 服务器安装部署

## 前置信息收集

开始前**必须**向用户获取以下信息，缺一不可：

1. **百炼 API Key** — 格式以 `sk-` 开头，从 https://bailian.console.aliyun.com/ 获取
2. **钉钉 Client ID** — 即 AppKey，从钉钉开发者后台获取
3. **钉钉 Client Secret** — 即 AppSecret，从钉钉开发者后台获取
4. **模型名称**（可选）— 默认 `qwen3-max`，可选 `qwen3-235b-a22b-thinking-2507`、`deepseek-v3.2` 等

省略模型名称或传入空字符串 `""` 时，脚本使用默认值。仅含空白的名称会报错。合法的中文、符号和表情会原样保留。

---

## 一键部署（推荐）

本 skill 提供了一键部署脚本 `scripts/setup.sh`，收集到用户信息后直接执行：

```bash
bash scripts/setup.sh <百炼API_KEY> <钉钉CLIENT_ID> <钉钉CLIENT_SECRET> [模型名称]
bash scripts/setup.sh --help
```

示例：

```bash
bash scripts/setup.sh sk-76f003xxx dingxxxxx your_secret
bash scripts/setup.sh sk-76f003xxx dingxxxxx your_secret qwen3-235b-a22b-thinking-2507
```

运行一键脚本前需确保环境变量 `HOME` 已设置为有效的绝对目录路径（不含控制字符，不能解析为 `/`，且不能指向普通文件；未设置或无效时脚本会在检查 uv 前直接报错退出，仅 `-h` / `--help` 可在无 `HOME` 环境下运行）。一键脚本只配置 `~/.qwenpaw` 和 `~/.qwenpaw.secret`。QwenPaw 优先使用非空的 `QWENPAW_WORKING_DIR`，否则优先使用已存在的旧目录 `~/.copaw`。未设置 `QWENPAW_SECRET_DIR` 时，模型配置目录由工作目录加上 `.secret` 得到。

如果目录与脚本的写入位置不一致，脚本会在检查 uv 前退出，保留原有配置。若要继续使用旧实例或自定义实例，请按实际目录核对下方手动部署步骤中的配置路径。若要另行部署默认实例，请先备份默认目录中已有的配置，在运行脚本和后续管理命令的终端中设置 `export QWENPAW_WORKING_DIR="$HOME/.qwenpaw"`，并确认 `QWENPAW_SECRET_DIR` 未设置或指向 `~/.qwenpaw.secret`。将后者设为空字符串会选择当前目录。

脚本会自动完成：检查 uv → 安装 QwenPaw → 创建目录 → 写入配置（替换占位符）→ 验证文件 → 后台启动服务。追加 `~/.bashrc` 的 PATH 行前会解析现有配置：注释、`echo`/`alias` 等字符串、函数体、heredoc 和子 shell 中的 `.qwenpaw/bin` 文本不会被视为已有 PATH 条目，`.qwenpaw/bin-custom` 或 `/opt/home/.../.qwenpaw/bin` 等相似路径也不会阻止追加；只识别实际生效的 `PATH=...` 赋值（`$HOME`、`${HOME}`、`~` 或字面 `/home/<user>`、`/Users/<user>`、`/root` 下的 `.qwenpaw/bin`）。传入 `-h` / `--help` 会直接打印用法并正常退出（不执行任何安装或配置写入）；参数校验会在修改环境前去除首尾 ASCII 空白并拒绝裸 `sk-`、纯空白以及包含内部空白或控制字符的凭证或模型名称。

脚本对四个参数只去除首尾的 ASCII 空格、制表符（Tab）、回车（CR）和换行（LF）。这些字符出现在内部时会报错。请先检查复制的原始值，尤其是模型名称的首尾。以下字符出现在任何位置都会使脚本在检查 uv 前以状态码 `1` 退出。

- 非 ASCII 空白，如不换行空格（U+00A0）和全角空格（U+3000），以及零宽空格（U+200B）。
- 其余 C0 控制字符、DEL（U+007F）和 C1 控制字符（U+0080–U+009F）。

脚本先写好三份 JSON 临时文件，并在替换前为前两份已有配置准备私有恢复副本。模板、暂存或准备副本失败时，原配置保持不变。如果替换第二或第三份配置时报错，脚本会按相反顺序恢复刚写入的文件，首次安装时则移除本轮新建的配置。

配置被其他进程改动或恢复失败时，脚本会输出警告，若有旧副本也会列出其路径。请先核对三份配置，再决定是否恢复，妥善保管含凭据的副本。

替换期间收到 `SIGHUP`、`SIGINT` 或 `SIGTERM` 时，脚本会尝试撤回本轮尚未完成的更新。若第三份配置已替换成功，则保留整套新配置。中断退出后请先核对三份文件再重试。断电、强制终止或恢复再次被中断仍可能留下不一致的配置。

参数与模板字符串在暂存前会校验是否为合法 UTF-8（包含非法字节或孤立 UTF-16 代理字符时会直接报错退出），读取模板或替换目标文件遇到 `OSError` 时同样输出简洁诊断并清理未发布的临时文件。

模板里的数字必须是 JSON 能表示的有限数字。遇到 `NaN`、`Infinity` 或 `1e400` 这类超出范围的数字时，脚本报错 `<模板路径>: non-finite JSON number` 并退出，原有配置不变，服务也不会启动。把报错模板中的这个数字改成正常数值（`1.0`、`1e-3` 等写法都可以）后重跑脚本。

自定义模板时还要注意以下两种情况。脚本会以同样方式退出，三份原有配置都不变：

- `<模板路径>: JSON number would change when written back`：数字写回后数值会变，例如 `1e-400` 会变成 `0.0`，位数过多的小数会被舍入。减少小数位数，或改用双精度浮点数能保留的值。`1.10`、`1e-3` 这类只改变写法、不改变数值的数字可以正常使用。
- `<模板路径>: duplicate JSON key in one object`：同一个对象里有重复的键，写回后只会留下最后一个。合并这些内容或删除多余的键。不同对象可以使用同名键。

报错只给出模板路径，不显示键名和数值。

服务启动后会将进程号原子写入 `~/.qwenpaw/qwenpaw.pid`（权限 `0600`），重跑脚本时仅校验并停止该记录对应的当前用户 `qwenpaw app` 进程，避免全局匹配误停其他进程。

执行前需要先将本 skill 目录上传到服务器，或通过工具将 `scripts/setup.sh` 和 `reference/` 目录写入服务器。

---

## 手动分步部署

如果脚本不可用，按以下步骤手动操作。

### 步骤 1: 检查并安装 uv

QwenPaw 依赖 `uv` 作为 Python 包管理器。安装脚本先检查 `PATH` 中的 `uv`，再依次检查 `~/.local/bin/uv` 与 `~/.cargo/bin/uv`，复用第一个能成功输出版本的程序。均不可用时，按 `pip` → `pip3` → `python3 -m pip` 顺序通过阿里云 PyPI 镜像安装并在刷新命令缓存（`hash -r`）后复检上述路径，全部失败或未获得可用 `uv` 时再回退到官方安装脚本。手动操作时可按以下步骤选择命令：

```bash
uv_command=uv
if version="$(uv --version 2>/dev/null)" && [ -n "$version" ]; then
  echo "uv 已安装: $version"
elif version="$("$HOME/.local/bin/uv" --version 2>/dev/null)" && [ -n "$version" ]; then
  uv_command="$HOME/.local/bin/uv"
  echo "uv 已安装: $version ($uv_command)"
elif version="$("$HOME/.cargo/bin/uv" --version 2>/dev/null)" && [ -n "$version" ]; then
  uv_command="$HOME/.cargo/bin/uv"
  echo "uv 已安装: $version ($uv_command)"
else
  # 方式 1: pip / pip3 / python3 -m pip + 阿里云镜像（推荐）
  pip install uv -i https://mirrors.aliyun.com/pypi/simple/ \
    || pip3 install uv -i https://mirrors.aliyun.com/pypi/simple/ \
    || python3 -m pip install uv -i https://mirrors.aliyun.com/pypi/simple/
  # 方式 2: 官方安装脚本（pip 均不可用时）
  # curl -LsSf https://astral.sh/uv/install.sh | sh
  # 安装后执行 hash -r 并重新执行本步骤，确认版本再继续。
fi
```

### 步骤 2: 安装 QwenPaw

```bash
# 方式 1: 阿里云镜像（推荐）
if [ -z "${VIRTUAL_ENV:-}" ]; then
  "$uv_command" pip install qwenpaw --system --index-url https://mirrors.aliyun.com/pypi/simple/
else
  "$uv_command" pip install qwenpaw --index-url https://mirrors.aliyun.com/pypi/simple/
fi

# 方式 2: 官方安装脚本（镜像不可用时）
# curl -fsSL https://qwenpaw.agentscope.io/install.sh | bash
# source ~/.bashrc
```

> 未激活虚拟环境时需传入 `--system`（否则 `uv pip install` 会报 `No virtual environment found`）；已激活 `VIRTUAL_ENV` 时无需 `--system`。若系统 Python 受 PEP 668（externally-managed）限制，请改用虚拟环境或在确认风险后附加 `--break-system-packages`。

验证：

```bash
qwenpaw --version
```

找不到命令时手动加 PATH：

```bash
export PATH="$HOME/.qwenpaw/bin:$PATH"
echo 'export PATH="$HOME/.qwenpaw/bin:$PATH"' >> ~/.bashrc
source ~/.bashrc
```

### 步骤 3: 创建目录结构

```bash
mkdir -p ~/.qwenpaw/media
mkdir -p ~/.qwenpaw/active_skills
mkdir -p ~/.qwenpaw/customized_skills
mkdir -p ~/.qwenpaw.secret/providers/builtin
mkdir -p ~/.qwenpaw.secret/providers/custom
chmod 700 ~/.qwenpaw.secret ~/.qwenpaw.secret/providers ~/.qwenpaw.secret/providers/builtin ~/.qwenpaw.secret/providers/custom
```

### 步骤 4: 写入配置文件

读取 `reference/` 下的模板文件，替换占位符后写入目标路径。

#### 3a: config.json（含钉钉频道配置）

读取 `reference/config.json.example`，替换后写入 `~/.qwenpaw/config.json`：

```
替换:
  {DINGTALK_CLIENT_ID} → 用户的钉钉 Client ID
  {DINGTALK_CLIENT_SECRET} → 用户的钉钉 Client Secret
```

钉钉已预设 `"enabled": true`。`qwenpaw app` 启动时会自动迁移生成 `agent.json` 等文件。

#### 3b: dashscope.json

读取 `reference/dashscope.json`，替换后写入 `~/.qwenpaw.secret/providers/builtin/dashscope.json`：

```
替换: {DASHSCOPE_API_KEY} → 用户的百炼 API Key
```

```bash
chmod 600 ~/.qwenpaw.secret/providers/builtin/dashscope.json
```

#### 3c: active_model.json

读取 `reference/active_model.json`，替换后写入 `~/.qwenpaw.secret/providers/active_model.json`：

```
替换: {MODEL_NAME} → 用户指定的模型（默认 qwen3-max）
```

```bash
chmod 600 ~/.qwenpaw.secret/providers/active_model.json
```

#### 3d: Markdown 文件

在技能目录中执行以下命令。首次安装时会从 `reference/` 初始化六份笔记。
重装时保留已有的普通文件，包括空文件。若目标是符号链接（含悬空链接），
安装器会用模板原子替换链接本身，不会改写或创建链接指向的文件。
如果笔记路径被目录或其他特殊文件占用，请先移走该条目。

```bash
(
  set -eu
  for name in AGENTS.md SOUL.md PROFILE.md MEMORY.md BOOTSTRAP.md HEARTBEAT.md; do
    dest="$HOME/.qwenpaw/$name"
    if [ ! -L "$dest" ] && [ -e "$dest" ]; then
      if [ ! -f "$dest" ]; then
        echo "工作区路径不是普通文件: $dest" >&2
        exit 1
      fi
      continue
    fi
    tmp=$(mktemp "$HOME/.qwenpaw/.$name.XXXXXX")
    trap 'rm -f "$tmp"' EXIT
    cp "reference/$name" "$tmp"
    chmod 644 "$tmp"
    python3 -c 'import os,sys; os.replace(sys.argv[1],sys.argv[2])' "$tmp" "$dest"
    trap - EXIT
  done
)
```

如需恢复某一份默认模板，请先将对应笔记移到工作区外备份，再重新执行本步骤。
重新运行 `setup.sh` 也会补齐缺失的笔记，同时会按传入参数重新生成 JSON 配置。

#### 3e: 验证文件完整性

```bash
for f in \
  ~/.qwenpaw/config.json \
  ~/.qwenpaw.secret/providers/builtin/dashscope.json \
  ~/.qwenpaw.secret/providers/active_model.json \
  ~/.qwenpaw/AGENTS.md \
  ~/.qwenpaw/SOUL.md \
  ~/.qwenpaw/PROFILE.md \
  ~/.qwenpaw/MEMORY.md \
  ~/.qwenpaw/BOOTSTRAP.md \
  ~/.qwenpaw/HEARTBEAT.md; do
  [ -f "$f" ] && echo "OK: $f" || echo "MISSING: $f"
done
```

### 步骤 5: 启动服务

```bash
nohup qwenpaw app --host 0.0.0.0 --port 8088 > ~/.qwenpaw/qwenpaw.log 2>&1 &
echo "QwenPaw PID: $!"
sleep 5
```

> `--host 0.0.0.0` 使外部可访问。仅本机访问用 `127.0.0.1`。

### 步骤 6: 验证部署

```bash
curl -s -N -X POST "http://localhost:8088/api/agent/process" \
  -H "Content-Type: application/json" \
  -d '{"input":[{"role":"user","content":[{"type":"text","text":"你好"}]}],"session_id":"test123"}' \
  | head -c 500
```

返回 SSE 流式数据（`data:` 开头）表示服务正常。

```bash
qwenpaw channels list
```

确认 dingtalk 显示 `enabled: True`。

---

## 故障排查

### qwenpaw 命令找不到

```bash
export PATH="$HOME/.qwenpaw/bin:$PATH"
source ~/.bashrc
```

### 模型返回错误

```bash
cat ~/.qwenpaw.secret/providers/builtin/dashscope.json | python3 -m json.tool
cat ~/.qwenpaw.secret/providers/active_model.json | python3 -m json.tool
```

确认 `api_key` 以 `sk-` 开头，`model` 字段有值。

### 钉钉机器人不回复

```bash
python3 -c "
import json
with open('$HOME/.qwenpaw/config.json') as f:
    c = json.load(f)
print(json.dumps(c.get('channels',{}).get('dingtalk',{}), indent=2, ensure_ascii=False))
"
tail -100 ~/.qwenpaw/qwenpaw.log | grep -i dingtalk
```

钉钉侧检查：应用已发布、Stream 模式已启用、Client ID/Secret 正确。

### 端口占用

```bash
lsof -i :8088
nohup qwenpaw app --host 0.0.0.0 --port 9090 > ~/.qwenpaw/qwenpaw.log 2>&1 &
```

### 停止服务

```bash
kill "$(cat ~/.qwenpaw/qwenpaw.pid)"
```

---

## 钉钉应用创建指引（提供给用户）

如果用户还没有钉钉应用凭证，告知以下步骤：

1. 打开 https://open-dev.dingtalk.com/
2. 进入「应用开发 → 企业内部应用 → 钉钉应用 → 创建应用」
3. 在「应用能力 → 添加应用能力」中添加「机器人」
4. 配置机器人：消息接收模式选择 **Stream 模式**，点击「发布」
5. 在「应用发布 → 版本管理与发布」中创建新版本并保存
6. 在「基础信息 → 凭证与基础信息」中复制 **Client ID** 和 **Client Secret**
7. （可选）在「安全设置 → 服务器出口 IP」添加服务器公网 IP（`curl ifconfig.me` 获取），支持图片/文件下载

## 文件清单

下列 Markdown 文件是初始化模板。重复部署时请遵循步骤 3d 的保留规则。

```
install-qwenpaw/
├── SKILL.md
├── scripts/
│   └── setup.sh                 # 一键部署脚本
└── reference/
    ├── config.json.example      → ~/.qwenpaw/config.json
    ├── dashscope.json           → ~/.qwenpaw.secret/providers/builtin/dashscope.json
    ├── active_model.json        → ~/.qwenpaw.secret/providers/active_model.json
    ├── AGENTS.md                → ~/.qwenpaw/AGENTS.md
    ├── SOUL.md                  → ~/.qwenpaw/SOUL.md
    ├── PROFILE.md               → ~/.qwenpaw/PROFILE.md
    ├── MEMORY.md                → ~/.qwenpaw/MEMORY.md
    ├── BOOTSTRAP.md             → ~/.qwenpaw/BOOTSTRAP.md
    └── HEARTBEAT.md             → ~/.qwenpaw/HEARTBEAT.md
```
