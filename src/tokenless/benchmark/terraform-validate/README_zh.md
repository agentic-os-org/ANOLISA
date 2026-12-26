# Terraform validate 诊断回放

[English](README.md)

通过原生 CLI、内置 RTK 和 Tokenless PostTool 回放本地 Terraform 配置检查。
样例无需外部 Provider 或 Module，覆盖有效配置、单条错误以及分布在两个文件中的重复错误。

使用 Python 3.11+、`tiktoken` 和本地 Terraform、Tokenless 可执行文件。
从仓库根目录运行，并选择一个新建或空的报告目录。

```sh
python src/tokenless/benchmark/terraform-validate/bench.py \
  --terraform /path/to/terraform \
  --tokenless /path/to/tokenless \
  --report-dir src/tokenless/benchmark/terraform-validate/reports/local \
  --fail-on-incomparable
```

在 Windows 上，将路径指向 `terraform.exe` 和 `tokenless.exe`，并将命令参数写在同一行。
`tiktoken` 需要可用的分词词表。

原生命令与内置 RTK 使用同一可执行文件。RTK 收到以 `terraform` 结尾的绝对路径，确保能匹配
内置过滤器。Windows 上会核对对应的 `.exe` 文件。若同目录存在同名无后缀文件，或
`terraform.exe` 与 `terraform.EXE` 等仅大小写不同的名称指向不同文件，
回放会在启动 Terraform 前停止。
POSIX 系统上会为 `terraform.exe` 在本次配置目录中创建符号链接。如果 RTK 命令路径无法
通过 UTF-8 无损转换，回放会在执行样例前停止。

回放忽略继承的 `RTK_*` 环境变量，在报告目录下新建独立配置目录，保留内置过滤器。
如果操作系统仍让 RTK 读取已有的
`config.toml` 或 `filters.toml`，请在干净的账号或容器中运行。回放会在测量前停止，
避免使用未经核实的配置。通过检查后，报告中的 `rtk_profile` 为 `built-in`。

回放使用 `terraform validate -json` 核验原生 `-no-color` 文本。保留的诊断须匹配严重程度、标题、
源码片段之后的诊断解释、文件名和行号。重复诊断独立计数。样例聚焦错误，因为 Terraform 可能在纯文本中
合并重复警告，同时在 JSON 中逐条列出。

| 路径 | 除完整保留诊断之外的检查 |
| --- | --- |
| `native` | Terraform 退出码，以及原生文本与 JSON 诊断的一致性 |
| `rtk` | 内置 RTK 执行命令后的退出码与原生 Terraform 一致 |
| `post_tool_rtk` | 模拟将来由 RTK 处理输出的路径，设置 `output_optimization: rtk`。须保留 RTK 文本，失败命令可以标记为 `tool_error`，且前一阶段的 RTK 退出码须与原生 Terraform 一致。 |
| `post_tool_native` | 回放两种 `cloud_net` 模式下的现行路径。PostTool 接收 Terraform 原生文本和进程退出码，`output_optimization` 为 `none`。 |

RTK 支持识别 `terraform plan` 和 `tofu validate`。由于 RTK 没有
`terraform validate` 的过滤规则，PreTool 在 `pretool_rtk` 和
`posttool_native` 两种模式下都透传该命令。`report.json` 的
`post_tool_routes` 记录现行模式和模拟的 RTK 路径。

两条 PostTool 路径均记录输入退出码、处理结果、可恢复性、实际操作和 Tokenless 的 token 估算。
独立的基准计数使用 `o200k_base`，合并输出文本的行尾统一为 LF。默认能力为 `--recovery shell`，
可用 `--recovery none` 运行仅允许无损压缩的回放。将输入、输出和 `report.json` 随实测结果一起保存。
启用 `--fail-on-incomparable` 后，若有路径未通过比较，回放会先写入报告和失败路径汇总，再返回 1。

在 Windows x64 上使用 Terraform 1.14.4 和 Tokenless 0.9.9 实测。单元格依次展示
保留诊断数 / 诊断总数和文本 token 数。两种恢复设置均得到以下结果。

| 样例 | 原生 | 内置 RTK | RTK 输出经 PostTool | 原生输出经 PostTool |
| --- | ---: | ---: | ---: | ---: |
| 有效配置 | 0/0, 7 | 0/0, 7 | 0/0, 7 | 0/0, 7 |
| 单条错误 | 1/1, 66 | 1/1, 66 | 1/1, 66 | 1/1, 66 |
| 重复错误 | 18/18, 1,297 | 18/18, 1,297 | 18/18, 1,297 | 18/18, 1,297 |

运行 `make -C src/tokenless test-benchmark-terraform-validate` 执行仅依赖 pytest 的离线回归测试。
在 POSIX 系统上，若已将 `tokenless-cli` 构建到 `src/tokenless/target/debug`，还会用本地
`terraform.exe` 样例验证内置 `terraform plan` 过滤器。
