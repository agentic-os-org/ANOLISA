# Model allowlist example

[中文版](README_zh.md)

An application that [checks each model send](../../docs/developer-guide/en/aw/deployment/native-sdk.md#check-each-model-send)
can use this standalone Python 3 Provider. It compares the exact API and model
names in AW metadata. The example permits `primary` on `responses` and blocks
other pairs, including fallback models. An empty list denies that API.

Run `python3 -B -m unittest discover -s tests` in this directory. Copy
[provider.py](provider.py) to the agent host. In the SDK target's
`aw.deployment.json`, put the contents of [capabilities.json](capabilities.json)
at `capabilities.model-policy`. Set `configuration.spec.providers.model-policy`
to the following object, adjusting both absolute paths and the allowed models.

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

Place [aw.yaml](aw.yaml) beside the deployment and start the Service with that
policy. The Provider uses only the standard library and writes no files. To
remove it, drop the policy entry and its deployment bindings, then remove the
script. The [AW maintainers](../../.github/maintainers.json) maintain this
source example under the [repository license](../../LICENSE).
