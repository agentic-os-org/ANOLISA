---
name: setup-mcp
description: 在 cosh 中添加、配置 MCP 服务器，自动转换格式并保证 JSON 正确。触发词：配置MCP、添加工具、安装MCP服务、粘贴MCP配置JSON
version: 1.0.0
---
# 配置 MCP

帮用户在 cosh 中配置 MCP 服务器。

用户经常从 Claude Desktop、VS Code、GitHub README 等地方复制 MCP 配置粘贴过来，但这些格式和 cosh 不兼容——多了 `type` 字段、顶层 key 不对、甚至 JSON 本身就有语法错误。不要试图把用户粘贴的内容直接塞给验证脚本赌运气，而是从用户的输入中理解他们要配什么，然后你自己按 cosh 的格式写出正确的配置。验证脚本只用来做最后的合并写入和校验。

## cosh 的配置格式

cosh 不用 `type` 或 `transport` 字段——它看配置里有哪些字段来判断传输方式。这是最重要的一点，因为几乎所有外部来源的配置都会带一个 `"type": "stdio"` 之类的字段，而 cosh 不认这个。

三种传输方式，由字段决定：

**本地进程（stdio）较少出现**

```json
{
  "mcpServers": {
    "mcp-name": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "/Users/me/projects"],
      "env": { "DEBUG": "true" }
    }
  }
}
```

**远程 HTTP**——用户提到 `streamableHttp` 、`streamable`等字段就是 HTTP Streamable：

```json
{
  "mcpServers": {
    "mcp-name": {
      "httpUrl": "https://mcp.example.com/v1",
      "headers": { "Authorization": "Bearer $MY_API_TOKEN" }
    }
  }
}
```

**远程 SSE（旧版）**—— 用户提供的  `url`  尾部是 `/sse` 字段就是 SSE：

```json
{
  "mcpServers": {
    "mcp-name": {
      "url": "http://localhost:8080/sse"
    }
  }
}
```

`env` 和 `headers` 中的值必须是字符串，不能含有空字符（`\u0000`）。例如，端口号写成 `"3000"`。如果报错中出现 `entry N`，请按配置中的顺序从 1 开始查找第 N 项。

配置文件路径必须是普通文件；FIFO、目录或设备文件会被拒绝并报错，不会阻塞等待。

stdio 服务器的 `env` 变量名不能为空，且不能含有 `=` 或空字符（`\u0000`）。变量值可以包含 `=`，例如 `{"OPTION": "x=y"}`。

`headers` 的键只写请求头名称（如 `Authorization`），不带冒号和空格；值写成一行，可用 `$VAR`、`${VAR}` 占位。变量只在值里展开，不能用在键名里。

其他可选字段（三种传输通用）：`timeout` 是正数毫秒（最大 `2147483647`，省略或 `null` 用默认超时）；`trust` 是布尔值（`true`/`false`）；`includeTools` 和 `excludeTools` 是字符串数组；这三项省略或 `null` 时按未设置处理。stdio 还可以用 `cwd` 指定服务器的启动目录：值必须是非空字符串，可写相对路径或 `$VAR`、`${VAR}` 占位（Copilot Shell 读取配置时展开），脚本不检查目录是否存在；省略或 `null` 表示在 Copilot Shell 的当前目录启动，空字符串会让服务器启动失败。

顶层 `mcp` 对象可以设置 `allowed`（允许的服务器名数组）、`excluded`（排除的服务器名数组）和 `serverCommand`（自定义启动命令字符串）。`allowed` 和 `excluded` 必须是字符串数组，`serverCommand` 必须是字符串且不能只含空白或 NUL；省略、`null` 或空字符串表示未设置。

## 怎么做

### 1. 弄清用户要什么

用户的输入五花八门。可能是一段 JSON、一句"帮我配下 filesystem 的 MCP"、一个 npm 包名、甚至一张截图。不管输入是什么形式，你需要搞清楚三件事：

1. **用什么连接？** 如果用户提到了 `npx`/`uvx`/`node`/`python`/`docker` 这些命令，那就是 stdio。如果给了一个 URL，那是远程服务（HTTP 优先，除非用户明确说 SSE）。
2. **怎么认证？** 有些服务需要 API key 或 token。如果需要，密钥用 `$VAR_NAME` 的形式引用环境变量，别把真实密钥写进配置文件。
3. **叫什么名字？** 服务器需要一个标识名。通常可以从包名或 URL 推断出来，比如 `@modelcontextprotocol/server-filesystem` 就叫 `filesystem`。

**示例 1** — 用户说"帮我配置 filesystem MCP"：
→ 你知道这是 `npx -y @modelcontextprotocol/server-filesystem`，问用户想暴露哪个目录，然后构建配置。

**示例 2** — 用户粘贴了一段 Claude Desktop 的配置：

```json
{"mcpServers": {"github": {"type": "stdio", "command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"], "env": {"GITHUB_TOKEN": "ghp_xxxx"}}}}
```

→ 从中提取有用信息：command 是 `npx`，args 是 `["-y", "@modelcontextprotocol/server-github"]`，需要 `GITHUB_TOKEN`。忽略 `type` 字段。注意到 token 是明文的——改成 `$GITHUB_TOKEN`，提醒用户设置环境变量。

**示例 3** — 用户给了一个 URL `https://mcp.linear.app/sse` 和一个 API key：
→ 用户给的是 URL，先确认是 HTTP 还是 SSE。路径里有 `/sse` 说明是 SSE，和用户确认后用 `url` 字段。

如果信息不够（比如不知道要连哪个服务，或者不确定认证方式），直接问用户。不要猜。

### 2. 写出配置 JSON

你自己构建，不要依赖脚本做格式转换。模板就这么简单：

stdio → `{"mcpServers": {"<名称>": {"command": "...", "args": [...]}}}`
HTTP → `{"mcpServers": {"<名称>": {"httpUrl": "..."}}}`
SSE → `{"mcpServers": {"<名称>": {"url": "..."}}}`

需要认证就加 `headers`（远程）或 `env`（本地）。

不要加 `type`、`transport`、`disabled`、`alwaysAllow`、`scope` 这些字段——cosh 不认，加了只会出问题。

运行下面的合并和检查命令时，按 UTF-8 解码子进程的 stdout 和 stderr。配置报告、写入提示和错误信息都使用 UTF-8。脚本兼容 Python 3.6 及以上版本，在 Python 3.6 上同样以 UTF-8 输出报告和错误信息。

### 3. 写入配置文件

用脚本合并写入，这样不会覆盖用户已有的其他配置：

```bash
python3 __SKILL_DIR__/scripts/validate_mcp.py '<json>' --merge <config_path>
```

配置文件位置：

- 默认写项目级：`.copilot-shell/settings.json`（当前工作目录下）
- 用户说"全局"或"所有项目"时写用户级：`~/.copilot-shell/settings.json`

脚本会自动处理目录创建、已有配置保留、原文件权限和新条目合并。

脚本遇到以下情况时，分别处理：

- `ERROR: Config busy` —— 本次没有写入。等其他合并结束后，用同一份输入重试一次。若仍然繁忙，向用户报告路径和错误，不要手动覆盖配置或删除锁文件。
- `ERROR: Config path must be a file path, not a directory: ...` —— 传入的路径以目录分隔符（如 `/` 或 `\`）结尾，`--merge` 和 `--check` 会直接拒绝并返回 1，不会创建新文件或绕过已有配置的检查并覆盖它。去掉末尾分隔符，确认指向具体的配置文件后再重试。
- 本次提交的每个服务器配置都必须是 JSON 对象，且只能包含 `command`、`httpUrl`、`url` 中的一个字段。字段值必须是字符串，去除首尾空白后不能为空。任一条不符合要求，脚本就会拒绝整批写入，原配置和备份保持不变。根据报错中的服务器名称修正输入后重试。
- `args must be an array of strings` —— 使用 `command` 时可省略 `args`。如需传参，每个参数都要写成字符串，例如 `["server.js", "--port", "8080"]`。单个字符串、`null` 或含数字的数组都会使 `--check` 返回 1，`--merge` 也会拒绝整批写入。
- `httpUrl` 和 `url` 应使用带主机名的完整 HTTP 或 HTTPS 地址。若指定端口，请使用 0 至 65535 之间的数字。例如，把 `/sse` 改为 `http://localhost:8080/sse`。主机名不能包含 `<`、`>`、`^`、`|`、`[`、`]`、`\`、`%`、无效百分号编码或 IPv6 区域标识（如 `[fe80::1%25eth0]`），全角或兼容形式（如 `［`、`＼`、`％`、`﹤`）会按 IDNA 映射成禁用字符，同样会被拒绝；IDNA 不允许的格式控制符（如 U+200E、U+202E）、C1 控制符、分隔符和映射成点号的兼容字符（如 U+2024、U+2026）也会被拒绝，请把 `<your-host>` 这类示例占位符替换为真实主机名或 `$VAR`。主机名最后一段是数字时会按 IPv4 地址检查，每段应在 0 至 255 之间，端口前用冒号。例如，把 `http://192.168.1.10.8080/mcp` 改为 `http://192.168.1.10:8080/mcp`。`--check` 和 `--merge` 只检查地址格式，不连接服务器，也不读取或展开 `$VAR` 和 `${VAR}` 的值。使用变量时，还需确认运行环境中的实际地址可用。
- `ERROR: [<名称>] headers entry N has an invalid name` / `... has an invalid value` —— 远程服务器 `headers` 里的第 N 项（从 1 数起）无法作为 HTTP 请求头发送，Copilot Shell 连接时会失败。`--merge` 拒绝整批写入、原配置和备份保持不变，`--check` 返回 1。报错不显示键名和值，以免泄露密钥。键名有问题时，去掉冒号、空格和非 ASCII 字符；如果把 `Authorization: Bearer ...` 整行写进了键名，就拆成键和值。值有问题时，删掉中间的换行和控制字符，并把中文、弯引号等 Latin-1 以外的字符换掉（例如把 `Bearer 你的令牌` 改成 `Bearer $MY_API_TOKEN`）。脚本不读取变量的实际内容，变量里的换行要另行确认。
- `ERROR: [<名称>] cwd must be a string (got ...)` / `ERROR: [<名称>] cwd must not contain NUL` / `ERROR: [<名称>] cwd must not be empty` —— stdio 服务器的 `cwd` 是数组、对象、数字或布尔值，字符串里含 NUL 字节（`\x00`），或是空字符串 `""`。Copilot Shell 把 `cwd` 直接交给 Node 的 `spawn`，空字符串会以 `ENOENT` 启动失败，所以 `--merge` 拒绝整批写入、原配置和备份保持不变，`--check` 返回 1。把 `cwd` 改成非空目录路径字符串，或者删掉这个字段（或设为 `null`），然后重试。
- `ERROR: [<名称>] timeout must be ...` / `ERROR: [<名称>] trust must be a boolean (got ...)` / `ERROR: [<名称>] includeTools must be an array of strings (got ...)` / `ERROR: [<名称>] includeTools entry N must be a string (got ...)`（`excludeTools` 同理）—— 可选字段的类型或取值 Copilot Shell 无法使用：`timeout` 不是正数毫秒、超过 `2147483647`（Node 的 `setTimeout` 会把它压成 1 毫秒立即超时），`trust` 不是布尔值（真值字符串如 `"false"` 会被当成已信任而跳过确认），`includeTools`/`excludeTools` 不是字符串数组（字符串会被 `includes` 当成子串匹配，对象会让 `some` 抛错，服务器最终暴露 0 个或错误的工具）。`--merge` 拒绝整批写入、原配置和备份保持不变，`--check` 返回 1。按报错把字段改成对应类型，或删掉该字段（`null` 等同于未设置），然后重试。
- `ERROR: mcp must be a JSON object (got ...)` / `ERROR: mcp.allowed must be an array of strings (got ...)` / `ERROR: mcp.allowed entry N must be a string (got ...)`（`mcp.excluded` 同理）/ `ERROR: mcp.serverCommand must be a string (got ...)` / `ERROR: mcp.serverCommand must not be blank` / `ERROR: mcp.serverCommand must not contain NUL` —— 顶层 `mcp` 设置的类型或取值 Copilot Shell 无法使用：`mcp.allowed`/`mcp.excluded` 不是数组时，Copilot Shell 启动时调用 `.filter` 会抛 `TypeError`；`mcp.serverCommand` 不是字符串时会被当成命令名启动失败，只含空白时解析不出命令，含 NUL 时 `spawn` 会抛错。`--merge` 拒绝整批写入、原配置和备份保持不变（`mcp` 不是对象时不再静默忽略），`--check` 返回 1。把 `allowed`/`excluded` 改成字符串数组，`serverCommand` 改成命令字符串（空字符串或 `null` 等同于未设置），或删掉该字段，然后重试。
- `unpaired Unicode surrogate` —— JSON 解码后有孤立的 Unicode 代理码（如 `"\ud800"`），无法写成 UTF-8。检查或合并会停止，原配置和备份保持不变。若问题出在新输入，请从原始文本重新生成 JSON 后重试。若报错指向已有配置，请先让用户确认如何修复，勿直接覆盖。
- `duplicate JSON key` —— 同一个 JSON 对象里有重复的键，检查或合并会停止，原文件和备份都保持不变。先确认要保留哪些设置，合并重复的配置块或给不同的服务器取不同的名字，再重试。用新配置更新已有的同名服务器仍然可以正常执行。
- `JSON number would lose precision` —— 数字写回时会被舍入或变成零，检查或合并会停止，原文件和备份保持不变。先让用户确认所需精度，不要自行截断数字。整数可以直接用不带小数点和指数的形式表示。
- `JSON integer is out of range` —— JSON 整数位数超过 Python 允许的转换上限（默认 4300 位），检查或合并会停止，原文件和备份保持不变。请先确认是否应改为字符串保存超长编号或修正输入，勿直接覆盖原配置。
- `ERROR: Config path goes through a missing directory or a file: ...` —— 路径中的 `.` 或 `..` 前面是不存在的目录、普通文件或当前进程无法搜索的目录（如 `missing/../settings.json`、`file/../settings.json`、权限为 `000` 的目录），系统无法按这个路径打开文件。`--merge` 和 `--check` 会拒绝并返回 1，不写入也不备份。以 `.` 或 `..` 结尾的路径（如 `settings.json/.`）会报 `Config path must be a file path, not a directory`。改用直接指向配置文件的路径后重试。
- `ERROR: Config path is required` / `ERROR: Config path must not contain NUL bytes` —— 传入的配置路径为空、仅含空白字符或包含 NUL 字节（`\x00`），`--merge` 和 `--check` 会在访问文件系统前直接拒绝并返回 1，不会创建空白文件名文件，也不会因 `ValueError` 崩溃。请传入有效的配置文件路径后重试。
- `ERROR: cannot expand home directory in config path` —— 配置路径以 `~` 开头，但当前环境没有可用的主目录：`HOME`（Windows 依次为 `USERPROFILE`、`HOMEDRIVE`+`HOMEPATH`、`HOME`）为空、是相对路径或含控制字符，或者 POSIX 上 `~user` 指向不存在的用户（Windows 上 `~user` 保持字面相对路径，由平台 `expanduser` 语义决定）。`--merge` 和 `--check` 会在访问文件系统前拒绝并返回 1，不读取也不写入任何文件，避免把 `~/settings.json` 误解析成根目录或当前目录下的文件。请先修正主目录环境变量，或改用绝对路径后重试。
- `ERROR: Config in ... is not a JSON object; refusing to overwrite it` —— 已有配置虽是合法 JSON，但根是数组、字符串、数字、布尔值或 `null`，无法安全合并。脚本返回 1，原文件保持不变。停下来把路径和错误原文告诉用户，**不要自行清空、改写或重建这个文件**；由用户确认如何修复已有内容后再重试。
- `ERROR: Cannot decode ... as UTF-8` —— 文件里有非 UTF-8 字节，不是 JSON 语法问题，**重复重试也一定同样失败**。`--check` 和 `--merge` 都会报告配置路径和解码错误，并返回 1。停下来把这个路径和错误原文告诉用户，让他自己决定，**不要自行改写或重建这个文件**：脚本正是为了不误删里面的设置才拒绝写入的。
- `config target changed during merge` —— 等待合并或写入期间，配置路径指向了另一个位置。脚本检测到变更时会停止，避免把一个配置写入另一个文件。请确认当前配置链接和备份，再重试。合并期间请勿切换配置链接，最后一次检查与替换文件之间仍可能发生变更。
- `WARNING: ... is not an object; resetting it` —— 如果合并需要重置原有的 `mcpServers` 或 `mcp`，脚本会按下方的备份流程保存完整原文件。两个字段同时重置也只备份一次。缺少字段或 `mcp` 为 `null` 时，补入配置无需备份。如果配置路径本身依赖 `.bak` 符号链接，脚本会停止写入并尝试恢复链接。请先将配置和备份放在相互独立的路径上。
- `WARNING: Could not parse ...` + `WARNING: Original kept at <path>.bak` —— JSON 语法非法，且 `<path>.bak` 还不存在。脚本会先完成新配置暂存文件（写入、设权限并 `fsync`），再以原子方式把原文件备份到 `<path>.bak`（权限固定为 `0600`，仅文件所有者可读写），最后原子替换正本；若暂存失败则不会生成 `.bak`，若最终替换正本失败则会尽力清理本次新建的 `.bak` 以便直接重试；该路径上已有的符号链接仍会被直接替换，不会跟随目标；若最终替换正本失败，脚本会尽力恢复该符号链接，恢复失败时保留本次生成的 `.bak` 备份文件，不会删除它。修好语法后重试即可；确认无误后可以删掉这次生成的 `.bak`（它在 `.copilot-shell/` 下，不在仓库 `.gitignore` 里，会出现在 `git status` 中）。
- `ERROR: Cannot back up ...: backup already exists at ...; refusing to overwrite it` —— 本次合并需要备份，且 `<path>.bak` 处已经有文件（不是符号链接），也就是更早留下的恢复副本。脚本返回 1 并拒绝合并，原文件和已有的 `.bak` 都保持原样，没有任何文件被改写。**重复重试也一定同样失败**。停下来把这两个路径和错误原文告诉用户，由他决定如何处理已有的 `.bak`；**未经用户决定，不要自行删除或重命名那个 `.bak`**：脚本正是为了保住那份更早的配置才拒绝写入的。
- 若复制期间出现新的 `.bak`，脚本会拒绝覆盖。Windows 以外的平台需要同目录硬链接支持才能新建备份。创建失败时原配置不变。若写回失败，脚本只尝试撤销仍与原文件匹配的备份。请核对保留的文件后再重试。

以上几种之外的报错照错误信息修正后重试，不要把错误丢给用户。

### 4. 确认结果

写入后跑一下检查：

```bash
python3 __SKILL_DIR__/scripts/validate_mcp.py --check <config_path>
```

没问题就告诉用户配置完成，提醒他们：

- 用 `/mcp` 看服务器是否正常加载
- 如果配置里用了 `$VAR_NAME`，确保对应的环境变量已设置

## 处理各种来源的配置

用户粘贴的 JSON 几乎不可能直接用。常见情况：

- **Claude Desktop** 的配置带 `"type": "stdio"` → 提取 `command`/`args`/`env`，丢掉 `type`
- **VS Code** 的配置顶层是 `"servers"` 而不是 `"mcpServers"` → 把内容搬到 `mcpServers` 下
- **GitHub README** 可能带 `"transport": "sse"` → 提取 `url`/`command`，丢掉 `transport`
- **裸对象**（没有 `mcpServers` 包裹）→ 加上名称和包裹
- **语法有错的 JSON**（尾逗号、缺引号）→ 尝试理解意图，和用户确认关键信息后自己重写

核心原则：从用户输入中提取意图和关键参数，然后自己重建正确配置。
