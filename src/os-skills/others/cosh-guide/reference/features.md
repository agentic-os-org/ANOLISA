# Features Reference

## Approval Mode

Four permission modes controlling how AI interacts with your code:

| Mode | File Editing | Shell Commands | Best For | Risk |
|---|---|---|---|---|
| **Plan** | Read-only | Not executed | Code exploration, planning | Lowest |
| **Default** | Manual approval | Manual approval | New codebases, critical systems | Low |
| **Auto-Edit** | Auto-approved | Manual approval | Daily development, refactoring | Medium |
| **YOLO** | Auto-approved | Auto-approved | Trusted projects, CI/CD | Highest |

### Switching Modes

- **During session**: `Shift+Tab` to cycle
- **Command**: `/approval-mode <plan|default|auto-edit|yolo>`
- **Config**: `"tools": { "approvalMode": "auto-edit" }` in `settings.json`

### Plan Mode for Complex Refactors

```bash
/approval-mode plan
```
```
I need to refactor our auth system to use OAuth2. Create a detailed migration plan.
```

---

## Headless Mode

Check which client runs the task. Copilot Shell 2.8.0 (`co --version`)
combines piped input with a prompt argument. In cosh-ng 0.31.0
(`cosh-cli --version`), `cosh --headless` takes either a prompt argument
or `-` to read stdin. A prompt argument leaves piped data unread.

### Basic Usage

```bash
# Copilot Shell
co "What is machine learning?"
printf 'Explain this code\n' | co

# cosh-ng
cosh --headless "What is machine learning?"
printf 'Explain this code\n' | cosh --headless -
```

For a small text file, finish reading it before starting the client.
In `cat README.md | co -p "Summarize this documentation"`, a failed
`cat` can still send the instruction alone. The Bash example below
sends the instruction and document together. For cosh-ng, use the second
`client` assignment instead and keep the combined prompt within 1 MiB.

```bash
# File input
(
    client=(co --output-format json)
    # client=(cosh --headless --output json -)
    if [[ ! -f README.md ]] || ! doc=$(cat -- README.md) || [[ ! $doc =~ [^[:space:]] ]]; then
        echo "Expected a readable README.md with text" >&2
        exit 1
    fi
    printf 'Summarize this documentation.\n\n%s\n' "$doc" | "${client[@]}"
)
```

### Output Formats

| Format | Copilot Shell (`co`) | [cosh-ng public headless mode](https://github.com/agentic-os-org/ANOLISA/blob/main/docs/user-guide/en/cosh-ng/core/headless-mode.md) |
|---|---|---|
| Text (default) | `--output-format text` | `--output text` |
| JSON | `--output-format json` returns an event array | `--output json` returns an object with `status` and `answer` |
| Streaming | `--output-format stream-json` | `--output jsonl` |

### Resume Sessions in Copilot Shell

Use `--continue` for the latest session in this project, or set
`SESSION_ID` to a saved session ID before using `--resume`.

```bash
co --continue "Run the tests again"
co --resume "$SESSION_ID" "Apply the refactor"
```

### Copilot Shell Options

| Option | Description |
|---|---|
| `--prompt`, `-p` | Deprecated in 2.8.0. Use a positional prompt. |
| `--output-format`, `-o` | Output format (text/json/stream-json) |
| `--yolo`, `-y` | Auto-approve all |
| `--approval-mode` | Set approval mode |
| `--all-files`, `-a` | Include all files in context |
| `--include-directories` | Include extra directories |
| `--continue` | Resume most recent session |
| `--resume [id]` | Resume specific session |

---

## MCP (Model Context Protocol)

Both CLIs can be installed as `cosh`. Check `cosh-cli --version` for cosh-ng
or `co --version` for Copilot Shell. If both are installed, use the section
for the client where you want the tools to appear.

### cosh-ng 0.31.0

Put the server definition in
`~/.copilot-shell/config.toml` or ask the administrator to configure it in
`/etc/copilot-shell/config.toml`. Project TOML cannot add servers, and
cosh-ng does not read MCP entries from `settings.json`.

```toml
[mcp.servers.pythonTools]
command = "python"
args = ["-m", "my_mcp_server"]
```

Replace the example command and arguments with those for your server.
Start a new session and run `/mcp list`. If the name is missing, check the
file location and table name. If a local server needs trust, the entry
was loaded. Inspect it with `/mcp show pythonTools` before deciding whether
to trust it. See the [cosh-ng MCP guide](https://github.com/agentic-os-org/ANOLISA/blob/main/docs/user-guide/en/cosh-ng/mcp.md).

### Copilot Shell 2.8.0

The following `co mcp` commands and JSON settings apply to Copilot Shell.
Listing servers can probe them. A disconnected server is still configured.

#### Quick Start

```bash
# Add HTTP server
co mcp add --transport http my-server http://localhost:3000/mcp

# Add stdio server
co mcp add pythonTools python -m my_mcp_server

# List servers
co mcp list

# Remove server
co mcp remove my-server
```

#### Transport Types

| Transport | When to Use | Config Field |
|---|---|---|
| `http` | Remote services (recommended) | `httpUrl` |
| `sse` | Legacy SSE servers | `url` |
| `stdio` | Local processes | `command`, `args` |

#### Configuration via settings.json

```json
{
  "mcpServers": {
    "myServer": {
      "command": "python",
      "args": ["-m", "my_mcp_server"],
      "env": { "API_KEY": "$MY_API_KEY" },
      "timeout": 15000
    }
  }
}
```

#### Scopes

- **Project** (default): `.copilot-shell/settings.json`
- **User**: `~/.copilot-shell/settings.json` (use `--scope user`)

#### Safety

- `trust: true` bypasses confirmations (use sparingly)
- `includeTools` / `excludeTools` to filter tools per server
- Global allow/deny: `mcp.allowed` / `mcp.excluded` in settings

---

## Agent Skills
Modular capabilities extending Cosh.

### Create a Skill

Skills are directories containing `SKILL.md`:

- **Personal**: `~/.copilot-shell/skills/<skill-name>/SKILL.md`
- **Project**: `.copilot-shell/skills/<skill-name>/SKILL.md`

```yaml
---
name: your-skill-name
description: Brief description of what this Skill does and when to use it
---

# Your Skill Name

## Instructions
Step-by-step guidance.

## Examples
Concrete examples.
```

### Invoke

Skills are auto-invoked by the model based on your request. Explicit invocation:

```bash
/skills <skill-name>
```

### Supporting Files

```
my-skill/
  SKILL.md (required)
  reference.md (optional)
  scripts/helper.py (optional)
  templates/template.txt (optional)
```

---

## Subagents

Specialized AI assistants for specific task types.

### Management

```
/agents create    # Create new subagent
/agents manage    # View/manage existing
```

### Storage

- **Project**: `.copilot-shell/agents/` (highest precedence)
- **User**: `~/.copilot-shell/agents/`
- **Extension**: Provided by installed extensions

### Configuration Format

```markdown
---
name: agent-name
description: Brief description
tools:
  - read_file
  - write_file
  - run_shell_command
---

System prompt content goes here.
Use ${variable} templating for dynamic content.
```

### Invocation

- **Automatic**: AI delegates based on task matching
- **Explicit**: "Let the testing-expert subagent create unit tests for the payment module"

### Best Practices

- Single responsibility per agent
- Specific expertise areas
- Clear, actionable descriptions
- Limit tool access to what's needed

---

## Checkpointing

Auto-saves project state before AI file modifications.

### Enable

```bash
co --checkpointing
```

Or in `settings.json`:
```json
{ "general": { "checkpointing": { "enabled": true } } }
```

### How It Works

Before file modifications, creates:
1. Git snapshot in shadow repository (`~/.copilot-shell/history/<project_hash>`)
2. Conversation history backup
3. Tool call record

### Restore

```
/restore           # List available checkpoints
/restore <file>    # Restore specific checkpoint
```

---

## LSP (Language Server Protocol) - Experimental

Code intelligence features via language servers.

### Enable

```bash
co --experimental-lsp
```

### Supported Languages

| Language | Server | Install |
|---|---|---|
| TypeScript/JS | typescript-language-server | `npm install -g typescript-language-server typescript` |
| Python | pylsp | `pip install python-lsp-server` |
| Go | gopls | `go install golang.org/x/tools/gopls@latest` |
| Rust | rust-analyzer | See official docs |

### Configuration (.lsp.json)

```json
{
  "typescript": {
    "command": "typescript-language-server",
    "args": ["--stdio"],
    "extensionToLanguage": {
      ".ts": "typescript", ".tsx": "typescriptreact",
      ".js": "javascript", ".jsx": "javascriptreact"
    }
  }
}
```

### Available Operations

- `goToDefinition`, `findReferences`, `goToImplementation`
- `hover`, `documentSymbol`, `workspaceSymbol`
- `prepareCallHierarchy`, `incomingCalls`, `outgoingCalls`
- `diagnostics`, `workspaceDiagnostics`
- `codeActions` (quickfix, refactor, source.organizeImports, etc.)

---

## Token Caching

Automatic API cost optimization for API key users.

- Caches system instructions and conversation history
- Reduces tokens processed in subsequent requests
- Available for API key users (not OAuth)
- Check savings with `/stats` command

---

## Language / i18n

### UI language in cosh-ng

In a cosh-ng 0.31.0 session, run `/config language` to open the picker.
To switch directly to Chinese, enter the following command at the Cosh prompt.

```text
/config language zh-CN
```

Select **Save** and press Enter. The interface changes immediately and the
setting persists across sessions. Use `/config language en-US` for English
or `/config language auto` to restore automatic selection.

This setting controls the interface. The agent follows the language of your
message when replying.

### Language settings in Copilot Shell 2.8.0

Use `/language` to inspect the current settings. To change the interface,
choose one of these commands (the aliases `zh` and `en` also work).

```text
/language ui zh-CN
/language ui en-US
```

To set the model's output language separately, choose one of these commands.

```text
/language output Chinese
/language output English
```

Copilot Shell writes the output language rule to
`~/.copilot-shell/output-language.md`. Restart Copilot Shell to apply it.

### Custom Language Packs

Copilot Shell 2.8.0 loads custom translations from `~/.copilot-shell/locales/`.
cosh-ng 0.31.0 uses its built-in interface languages and does not load these files.

For example, create the directory if needed and save this module as
`~/.copilot-shell/locales/es.js`. Use only trusted files because Copilot Shell
imports them as JavaScript.

```javascript
export default {
  'Get started': 'Empezar',
  'Continue to Bash': 'Continuar en Bash',
};
```

Start Copilot Shell from a terminal with the filename stem as the language
code. This selects the pack for one invocation.

```bash
QWEN_CODE_LANG=es co
```

On the initial setup screen, look for **Empezar** and **Continuar en Bash**.
The `/language ui` command only selects built-in languages.
