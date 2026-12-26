---
name: install-claude-code-linux
version: 1.0.0
description: Install and configure the Claude Code CLI on Debian, Ubuntu, or RPM-based Linux systems such as Alibaba Cloud Linux. Use this skill for native installation, npm or nvm fallback, or a custom API endpoint such as DashScope/Qwen.
layer: application
lifecycle: usage
---

# Install Claude Code on Linux

## System Requirements

- **OS**: Debian, Ubuntu, or RPM-based Linux
- **RAM**: 4 GB+
- **Network**: 需要联网
- **Shell**: Bash
- **Package tools**: `apt-get` and `dpkg-query` on Debian and Ubuntu, or `rpm` and either `dnf` or `yum` on RPM-based systems
- **Permissions**: Root or `sudo` access to install missing system packages
- **HOME**: Must be set to an existing absolute directory (exits before making changes if `HOME` is unset, empty, not absolute, or not a directory; `-h`/`--help` still works)

## Installation Workflow

Copy this checklist and track progress:

```
Task Progress:
- [ ] Step 1: Check system & install prerequisites
- [ ] Step 2: Install Claude Code (try methods in order)
- [ ] Step 3: Verify installation
- [ ] Step 4: Configure API provider
- [ ] Step 5: Test run
- [ ] Step 6: Tokenless plugin auto-installed
```

### Step 1: Check System & Install Prerequisites

The automated script checks the prerequisites and installs only missing packages.
For manual installation, check `/etc/os-release` and use the commands for your system.

**Debian and Ubuntu**

On multiarch systems the installer checks `libc6` and `libstdc++6` for the
native architecture reported by `dpkg --print-architecture`. A foreign
copy alone does not satisfy the runtime requirement.

```bash
sudo apt-get update
sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y curl git tar gzip libc6 libstdc++6
```

**RPM-based Linux**

If your system uses `yum`, replace `dnf` with `yum`.

```bash
sudo dnf install -y curl git tar gzip glibc libstdc++
```

### Step 2: Install Claude Code

Try these methods **in order**. Move to the next only if the previous one fails.

**Method A: Native Installer (Recommended)**

```bash
curl -fsSL https://claude.ai/install.sh | bash
```

官方推荐方式，自动后台更新，无需 Node.js 依赖。

To install a specific version:

```bash
curl -fsSL https://claude.ai/install.sh | bash -s 1.0.58
```

To install the stable channel:

```bash
curl -fsSL https://claude.ai/install.sh | bash -s stable
```

安装后确保 `~/.local/bin` 在 PATH 中：

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
source ~/.bashrc
```

安装脚本会规范化目标路径和 `HOME` 中的多余斜杠，追加 `export PATH=...` 前会补齐 `~/.bashrc` 末尾缺失的换行（避免把导出语句粘到上一条命令上），只把非注释且精确包含该目录的 `PATH=` 赋值视为已存在（同时识别 `$HOME/...`、`${HOME}/...` 和未加引号的 `~/...` 写法；忽略同名后缀变量、近似路径、行尾注释、单引号内的字面量或同行其他命令）；若 `~/.bashrc` 已存在但不是可读的常规文件（如 FIFO、悬空符号链接、目录或只写文件），会保留进程内 `PATH` 并给出警告后跳过修改（指向常规文件的有效符号链接会被保留并原地更新），若不可写也只警告而不中断安装。验证阶段回退到 `~/.local/bin/claude` 时也会确保 `~/.local/bin` 在 PATH 中。

**Method B: npm Global Install (Fallback)**

Requires Node.js 18+. Alinux 4 默认源的 Node.js 版本可能较低，建议先确认版本：

```bash
node --version
```

如果 >= 18，直接安装：

```bash
npm install -g @anthropic-ai/claude-code
```

Do NOT use `sudo npm install -g` — it causes permission issues. If you get `EACCES` errors, fix npm prefix:

```bash
mkdir -p ~/.npm-global
npm config set prefix '~/.npm-global'
echo 'export PATH="$HOME/.npm-global/bin:$PATH"' >> ~/.bashrc
source ~/.bashrc
npm install -g @anthropic-ai/claude-code
```

如果 npm 的 `prefix` 已配置为其他用户可写目录（例如 `~/.local`），安装脚本在 `claude` 尚未出现在 PATH 中时会把该前缀的 `bin` 目录写入 `~/.bashrc`，新开的 shell 可直接运行 `claude`。

**Method C: nvm + npm (When No Node.js 18+ Available)**

Alinux 4 默认源可能只有 Node.js 16，此方法通过 nvm 安装 LTS 版本（若此前设置过自定义 npm `prefix` 或 `NPM_CONFIG_PREFIX`，需先清理避免 nvm 报 exit 11 冲突）：

```bash
curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh | bash
source ~/.bashrc
nvm install --lts
npm install -g @anthropic-ai/claude-code
```

Or use the automated script (auto-fallback all 3 methods):

```bash
bash scripts/install-claude-code.sh
```

Pass `--skip-tokenless` to skip the tokenless Claude Code plugin auto-installation, `--config` to configure DashScope/Qwen in `~/.claude/settings.json`, or `-h` / `--help` to print usage and exit without installing. Unknown options or unexpected arguments exit with status 2 before modifying the system.

### Step 3: Verify Installation

```bash
claude --version
claude doctor
```

### Step 4: Configure Third-Party API Provider

If the user is NOT using an Anthropic account directly, configure `~/.claude/settings.json` with their API provider:

```bash
mkdir -p ~/.claude
```

**DashScope (Qwen) Configuration Template:**

Write the following to `~/.claude/settings.json`:

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "https://dashscope.aliyuncs.com/apps/anthropic",
    "ANTHROPIC_AUTH_TOKEN": "YOUR_API_KEY",
    "ANTHROPIC_MODEL": "qwen3-coder-plus",
    "ANTHROPIC_SMALL_FAST_MODEL": "qwen3-coder-plus"
  }
}
```

Replace `YOUR_API_KEY` with the user's actual API key.

**Alternative: Shell Environment Variables**

If the user prefers shell env vars over `settings.json`, append to `~/.bashrc`:

```bash
export ANTHROPIC_BASE_URL="https://dashscope.aliyuncs.com/apps/anthropic"
export ANTHROPIC_AUTH_TOKEN="YOUR_API_KEY"
export ANTHROPIC_MODEL="qwen3-coder-plus"
export ANTHROPIC_SMALL_FAST_MODEL="qwen3-coder-plus"
```

Then `source ~/.bashrc`.

**One-liner with script (interactive key input):**

```bash
bash scripts/install-claude-code.sh --config
```

### Step 5: Test Run

```bash
claude "hello, tell me who you are"
```

If using a third-party API, verify the model responds correctly. If you see authentication errors, double-check the API key and base URL.

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| `command not found: claude` | Check `~/.local/bin` is in PATH: `export PATH="$HOME/.local/bin:$PATH"` |
| Native installer hangs | Try npm method (Method B or C) |
| `EACCES` permission error (npm) | Use the npm prefix fix shown in Method B |
| `nvm is not compatible with the npm config "prefix" option` (exit 11) | Run `unset NPM_CONFIG_PREFIX npm_config_prefix && npm config delete prefix` before `nvm install --lts`; `scripts/install-claude-code.sh` isolates Method B's prefix override and clears conflicting prefixes automatically before nvm fallback |
| `model not found` | Verify `ANTHROPIC_MODEL` value matches the provider's model name exactly |
| Timeout errors | Add `"API_TIMEOUT_MS": "600000"` to the env block in `settings.json` |
| `--config` reports `cannot read ~/.claude/settings.json` and leaves it untouched | Fix what the message names (a syntax error, a duplicate key, a non-finite number such as `NaN` or `1e400`, a number that would be rounded or become zero such as `1e-400`, or an unpaired Unicode surrogate such as `\ud800`), then rerun with `--config` |
| `--config` reports `~/.claude could not be created (not a usable directory)` | `~/.claude` exists as a regular file or `$HOME` is not writable; the configuration is skipped, the rest of the installation still runs, and the script exits 1. Move the conflicting path aside and rerun `--config` |
| `--config` reports `env in ~/.claude/settings.json is not a JSON object` and leaves the file untouched | `env` holds an array, string, number, or boolean. Ask the user which settings to keep, rewrite `env` as an object of variable names and string values such as `{"API_TIMEOUT_MS": "600000"}` (or remove it if nothing in it is needed), then rerun with `--config`. A missing or `null` `env` is filled in automatically |
| `--config` reports `~/.claude/settings.json exists and is not a regular file` | Remove or replace the directory, symlink to directory, or special file at `~/.claude/settings.json` with a regular JSON file, then rerun with `--config` |
| `--config` reports `CLAUDE_API_KEY contains control characters` or `CLAUDE_API_KEY is blank (whitespace-only)` | Re-copy the API key without newlines, tabs, other control characters, or whitespace-only input, then rerun with `--config`; existing `~/.claude/settings.json` is left untouched and the script exits 1 |
| `GLIBC_xxx not found` | Check the runtime versions available for your distribution. Update `libc6` and `libstdc++6` on Debian or Ubuntu, or `glibc` and `libstdc++` on RPM-based systems. |
| Package manager lock conflict | Wait for the other package operation to finish. Run the installer again. |

## Uninstall

**Native installation:**
```bash
rm -f ~/.local/bin/claude
rm -rf ~/.local/share/claude
```

**npm installation:**
```bash
npm uninstall -g @anthropic-ai/claude-code
```

**Remove config (optional):**
```bash
rm -rf ~/.claude
rm -f ~/.claude.json
```
