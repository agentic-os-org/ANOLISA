# 软件包管理

[English](../../../en/cosh-ng/cli/package-management.md)

`cosh-cli pkg` 提供结构化的软件包操作，会根据平台检测结果选择 dnf、apt、zypper 或 Homebrew，并返回统一的 JSON 响应。

## 命令

| 命令 | 用途 |
|---|---|
| `cosh-cli pkg install <package>` | 安装软件包 |
| `cosh-cli pkg remove <package>` | 删除软件包 |
| `cosh-cli pkg search <query>` | 搜索软件包 |
| `cosh-cli pkg list --installed` | 列出已安装的软件包 |

## 安装或删除

执行变更前先预览：

```bash
cosh-cli pkg install nginx --dry-run
cosh-cli pkg remove nginx --dry-run
```

去掉 `--dry-run` 才会真正执行。软件包操作通常需要 root 权限；安装时如果软件包已经存在，命令仍会成功，并在响应中将 `already_installed` 标记为 `true`。

使用 apt 时，如果缓存中有软件包但系统未安装该包，`cosh-cli pkg remove --dry-run` 会返回 `ok: false` 和 `PkgNotFound`。

`--dry-run` 会预览该操作，不会安装或删除任何内容、不会下载软件包、也不会写入软件包数据库。它校验的内容取决于后端：在 dnf、apt 与 zypper 上，它确认的是依赖求解在**当前元数据下**能够成功；它不覆盖只在真实事务中才会暂现的失败，例如下载或签名错误、文件冲突、scriptlet 执行失败，以及并发的软件包操作改变了系统状态。这些后端为了求解会读取仓库元数据，本地元数据缺失或已过期时会联网获取。Homebrew 没有模拟模式，其 `--dry-run` 仅确认 formula 是否存在（安装）或是否已安装（删除）—— 它完全不做依赖与冲突求解。

## 搜索

在 apt 和 dnf 上，`bash` 这类不带通配符的查询词必须与完整软件包名称一致，
glob 模式也按完整包名匹配。
`pkg search nginx` 只返回 `nginx`，不返回 `nginx-mod-http`、`pcp-pmda-nginx`，
也不返回仅在摘要中提到查询词的软件包。
要从 `bash-compl` 找到 `bash-completion`，请改用 `'bash-compl*'` 搜索。

用 `'bash*'` 搜索前缀，用 `'*bash*'` 搜索子串。
给 glob 模式加引号，让 Shell 将整个模式作为一个参数传递，避免提前展开。
查询支持软件包名称字符和 glob 通配符 `*`、`?`、`[`、`]`。

```bash
cosh-cli pkg search 'bash*'
cosh-cli pkg search '*bash*'
cosh-cli pkg search 'python3-?'
cosh-cli pkg search 'lib[0-9]*'
```

特定后端的正则表达式、Shell 元字符、空查询以及以 `-` 开头的查询都会被拒绝。

## 列表和错误

`pkg list` 只返回已安装软件包的名称和版本。`--installed` 是这一默认行为的显式写法，加与不加结果相同。软件源中可安装但尚未安装的软件包不会出现在列表中，请使用 `pkg search` 查找。搜索结果还会报告每个软件包是否已安装；后端无法提供时，搜索结果中的版本以及软件包列表中的架构或仓库字段可能省略。

使用 Zypper 时，列表和搜索结果均不包含仓库初始化提示和表头，本地化表头也会被排除。
返回的总数只统计软件包记录。

包管理器的列表命令以错误状态退出时，`cosh-cli` 返回 `ok: false` 和 `PkgBackendError`，退出码为 `1`。
错误包含后端退出状态及诊断信息，不会将部分输出作为成功的完整清单返回。
查询成功但结果为空时，包括 Zypper 用退出码 `104` 表示无匹配的情况，
仍返回 `ok: true` 和空列表，退出码为 `0`。

Zypper 的退出码 `106` 表示部分仓库元数据被跳过。已安装软件包查询仍读取本地
`@System` 数据，因此会成功返回软件包列表，包括空列表。`pkg search` 和 `pkg install`
对这两个退出码的处理相同：搜索无匹配时返回空列表；有仓库被跳过时，两者都返回其余仓库的结果。
安装时找不到软件包仍返回 `PkgNotFound`。

常见错误包括 `PkgNotFound`、`PkgBackendError`、`UnsupportedDistro` 和 `PermissionDenied`。请根据响应中的 `error.hint` 采取下一步操作。路由详情见[支持的平台](../supported-distros.md)，响应封装见[输出格式](../output-format.md)。
