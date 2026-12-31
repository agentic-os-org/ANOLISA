# Base URL masking in ClawEval logs and configuration

The setup banner, interactive Base URL defaults, model summaries, model probe
scripts (`check_api_key.py`, `check_judge_multimodal.py`), `batch.log` and
grader stderr mask userinfo and recognized credential values in the query and
fragment. For example, a URL with a user, a token and a signed fragment appears
as `https://***@api.example.org/v1?region=west&token=***#sig=***`.

Matching ignores case and decodes parameter names. Names such as `api_key`,
`api-key`, `key`, `access_token`, `client_secret`, `password`, `auth`,
`X-Amz-Signature` and `credential` are sensitive. Other parameters such as
`api-version` keep their order, values and encoding. A URL the parser cannot
split appears as `<invalid-url>`. Probe error text masks URLs it echoes, and
batch or grader logs never print the unmasked URL.

Pressing Enter uses the original default. The YAML still contains the
credentials. Protect the file and avoid putting secrets in paths, arbitrary
parameter names or text typed at an echoing terminal.

## 中文说明

配置向导的启动信息、三个角色的网址默认值和配置摘要、模型探测脚本
（`check_api_key.py`、`check_judge_multimodal.py`）、`batch.log` 和评分日志
都会遮蔽网址中的用户信息，以及查询参数和片段中能按名称识别的凭据。
匹配时会解码参数名并忽略大小写。例如，`api_key`、`api-key`、`key`、
`access_token` 和 `signature` 的值会显示为 `***`。其他参数（如 `api-version`）
保留原来的顺序、值和编码。解析失败时显示 `<invalid-url>`。探测错误文本中
回显的网址同样会被遮蔽，批次和评分日志不会输出未遮蔽的网址。

按回车仍会采用原始默认值。请妥善保管含凭据的 YAML 文件。
路径、任意命名的参数和终端回显的手动输入可能暴露敏感内容。
