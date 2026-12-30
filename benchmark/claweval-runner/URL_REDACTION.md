# Base URL masking in configure_model.py

The setup banner, interactive Base URL defaults and model summaries mask
userinfo and recognized credential values in the query and fragment. For
example, a URL with a user, a token and a signed fragment appears as
`https://***@api.example.org/v1?region=west&token=***#sig=***`.

Matching ignores case and decodes parameter names. Names such as `api_key`,
`access_token`, `client_secret`, `password`, `auth`, `X-Amz-Signature` and
`credential` are sensitive. Other parameters keep their order and encoding.
A URL the parser cannot split appears as `<invalid-url>`.

Pressing Enter uses the original default. The YAML still contains the
credentials. Protect the file and avoid putting secrets in paths, arbitrary
parameter names or text typed at an echoing terminal.

## 中文说明

配置向导的启动信息、三个角色的网址默认值和配置摘要都会遮蔽网址中的用户信息，
以及查询参数和片段中能按名称识别的凭据。匹配时会解码参数名并忽略大小写。
例如，`api_key`、`access_token` 和 `signature` 的值会显示为 `***`。
其他参数保留原来的顺序和编码。解析失败时显示 `<invalid-url>`。

按回车仍会采用原始默认值。请妥善保管含凭据的 YAML 文件。
路径、任意命名的参数和终端回显的手动输入可能暴露敏感内容。
