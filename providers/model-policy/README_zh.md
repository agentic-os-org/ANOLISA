# 模型白名单示例

[English](README.md)

`model-policy` 是独立的 Python 3 stdio Provider 示例，在应用[每次发送前检查模型](../../docs/developer-guide/zh/aw/deployment/native-sdk.md#在模型发送前检查每次尝试)时执行精确的 API 与模型白名单校验。
默认示例仅允许 `responses` 使用 `primary`，其余组合及备用模型一律拒绝；空列表表示禁用对应 API。
脚本仅依赖 Python 标准库，不写入本地文件。

## 测试与部署

1. 在 `providers/model-policy/` 目录运行单元测试。

   ```bash
   python3 -B -m unittest discover -s tests
   ```

   确认 `unittest` 输出 `OK`。

2. 将 [provider.py](provider.py) 复制到 Agent 所在主机（例如 `/opt/model-policy/provider.py`）。

3. 在 SDK 目标的 `aw.deployment.json` 中，将 [capabilities.json](capabilities.json) 的内容填入 `capabilities.model-policy`。

4. 在 `configuration.spec.providers.model-policy` 下添加绑定对象，并按实际主机修改两个绝对路径及 `allow` 映射。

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

5. 将 [aw.yaml](aw.yaml) 放到 `aw.deployment.json` 同目录，并使用该策略启动 AW Service。

## 移除

1. 从 `aw.yaml` 移除 `model-policy` 条目，并从 `aw.deployment.json` 移除对应绑定。
2. 重启 Service 后删除 `/opt/model-policy/provider.py`。

本示例由 [AW 维护者](../../.github/maintainers.json)按[仓库许可证](../../LICENSE)维护。
