# Judge settings for ClawEval reports

`analyze.py` and `generate_trial_reports.py` check the judge settings in
the YAML file before applying command-line overrides. A malformed file
must be corrected even when an override supplies a valid replacement.

| YAML field | Command-line override |
| --- | --- |
| `judge.api_key` | `--judge-api-key` |
| `judge.base_url` | `--judge-base-url` |
| `judge.model_id` | `--judge-model` |

The same rules apply as in `configure_model.py`. Outer spaces are trimmed.
A blank override leaves the file value in effect. Nonblank values containing
control characters (including a trailing newline), Unicode format characters,
surrogates or internal whitespace cause an error before a client is created.
Use the field or option in the diagnostic to find the setting. The message
omits its value. Directory paths keep their separate validation rules.

## 中文说明

两个报告工具先检查 YAML 中的评审模型配置，再应用上表中的命令行选项。
文件中的值无效时，即使指定了覆盖值，也需要先修正文件。

校验规则与 `configure_model.py` 相同。首尾空格会移除，空白的命令行选项不会覆盖文件中的值。
非空值中出现控制字符（包括末尾换行）、Unicode 格式字符、代理码点或内部空白时，
程序会在创建客户端之前报错。错误信息会标明文件和字段或相应选项，并省略具体值。
目录路径仍按原有规则校验。
