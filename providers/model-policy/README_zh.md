# 模型白名单示例

[English](README.md)

应用在[每次发送前检查模型](../../docs/developer-guide/zh/aw/deployment/native-sdk.md#在模型发送前检查每次尝试)时，
可以调用这个独立的 Python 3 Provider。它按 AW 元数据中的 API 与模型名精确匹配。
示例仅允许 `responses` 使用 `primary`，其余组合以及未列出的备用模型均被拒绝。
空列表表示禁用对应 API。

在本目录运行 `python3 -B -m unittest discover -s tests`。将 [provider.py](provider.py)
复制到 Agent 所在主机。在 SDK 目标的 `aw.deployment.json` 中，把
[capabilities.json](capabilities.json) 的内容填入 `capabilities.model-policy`。
将 `configuration.spec.providers.model-policy` 设为以下对象，按部署环境修改两个绝对路径和允许的模型。

```json
{
  "protocol": "aw-provider/v1alpha2",
  "transport": {
    "type": "stdio",
    "location": "agent",
    "argv": ["/usr/bin/python3", "/opt/model-policy/provider.py"]
  },
  "timeout_ms": 2500,
  "max_output_bytes": 4096,
  "config": {"allow": {"responses": ["primary"]}}
}
```

将 [aw.yaml](aw.yaml) 放到部署文件旁，使用这份策略启动 Service。Provider 仅依赖
Python 标准库，不写入文件。停用时先移除策略条目及部署绑定，再删除脚本。
[AW 维护者](../../.github/maintainers.json) 按[仓库许可证](../../LICENSE)维护此源码示例。
