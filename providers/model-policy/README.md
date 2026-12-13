# Model allowlist example

[中文版](README_zh.md)

`model-policy` is a standalone Python 3 stdio Provider example that enforces an exact API and model allowlist when an application [checks each model send](../../docs/developer-guide/en/aw/deployment/native-sdk.md#check-each-model-send).
The sample policy permits `primary` on `responses` and blocks all other pairs, including fallback models. An empty list denies every model on that API.
The script uses only the Python standard library and writes no files.

## Test and deploy

1. Run the Provider unit tests from `providers/model-policy/`.

   ```bash
   python3 -B -m unittest discover -s tests
   ```

   Confirm that `unittest` reports `OK`.

2. Copy [provider.py](provider.py) to the Agent host (for example, `/opt/model-policy/provider.py`).

3. In the SDK target's `aw.deployment.json`, copy [capabilities.json](capabilities.json) into `capabilities.model-policy`.

4. Add the Provider binding under `configuration.spec.providers.model-policy`, updating both absolute paths and the `allow` map for your host.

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

5. Place [aw.yaml](aw.yaml) beside `aw.deployment.json` and start the AW Service with that policy.

## Remove

1. Remove the `model-policy` entry from `aw.yaml` and its bindings from `aw.deployment.json`.
2. Restart the Service and delete `/opt/model-policy/provider.py`.

Maintained by the [AW maintainers](../../.github/maintainers.json) under the [repository license](../../LICENSE).
