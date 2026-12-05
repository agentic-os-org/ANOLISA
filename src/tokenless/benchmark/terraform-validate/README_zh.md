# Terraform validate 诊断回放

[English](README.md)

通过原生 CLI、内置 RTK 和 Tokenless PostTool 回放本地 Terraform 配置检查。
样例覆盖有效配置、单条错误以及分布在两个文件中的重复错误。
样例无需外部 Provider 或 Module。

使用 Python 3.11+、`tiktoken` 和本地 Terraform、Tokenless 可执行文件。
从仓库根目录运行，并选择一个新的报告目录。

```sh
python src/tokenless/benchmark/terraform-validate/bench.py \
  --terraform /path/to/terraform \
  --tokenless /path/to/tokenless \
  --report-dir src/tokenless/benchmark/terraform-validate/reports/local
```

在 Windows 上，将路径指向 `terraform.exe` 和 `tokenless.exe`，并将命令参数写在同一行。
`tiktoken` 需要可用的分词词表。

回放使用 `terraform validate -json` 核验原生文本。保留的诊断须匹配严重程度、标题、
详情、文件名和行号。详情匹配使用源码及变量值片段之后的诊断解释，重复诊断独立计数。
报告记录进程退出码、PostTool 处理结果及
合并后的 stdout 和 stderr 文本在 `o200k_base` 下的 token 数，行尾统一为 LF。
结果须保留全部诊断，且报告中的退出码须与原生运行一致，才具备可比性。
回放将原生命令和退出码传给 PostTool，报告分别记录输入退出码与响应提供的退出码。
报告还记录不同错误解释的数量，帮助判断有多少内容来自同一诊断的多次出现。
将生成的输入、输出和 `report.json` 随实测结果一起保存。

从仓库根目录运行匹配逻辑的回归测试
`python -m pytest src/tokenless/benchmark/terraform-validate/tests`。
