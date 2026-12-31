# Agent lifecycle contract for result metadata

Use this guide when writing a SWE-bench result collector or investigating
a missing session binding in `run/run_metadata.json`.

## From an agent result to a report

1. The runner reads the common `session_id` from the agent result.
2. It invokes descriptor collectors in registry order, followed by legacy
   collectors. A collector registered through both paths runs once per
   collection. Summary creation and batch reporting collect separately.
3. Each callback receives its own [read-only copy](../AGENT_METADATA.md).
   Return a `CollectedMetadata` with two mappings. Either can be empty.
   A different return type or a field that is not a mapping raises
   `TypeError` before the next collector runs.
4. The runner merges each contribution before calling the next collector.
   Within each mapping, the last valid value for a key wins. Both the key
   and value must be strings with at least one non-whitespace character.
   The runner skips invalid pairs and preserves spaces in accepted strings.
   Return a status as `"0"` if it belongs in the report. A numeric `0`
   is skipped, and a byte string is never decoded into a session ID.

## Check the two outputs

For instance `case-1`, suppose the agent returns `session_id="s1"` and
a collector supplies the following result.

```python
from swe_runner.agents.metadata import CollectedMetadata

contribution = CollectedMetadata(
    instance_result_fields={"session_id": " ", "tag": "trial"},
    run_metadata_mappings={"session_ids": "", "tags": "trial"},
)
```

| Output | Expected fields |
| --- | --- |
| `run/results/case-1.json` | `"session_id": "s1"` and `"tag": "trial"` |
| `run/run_metadata.json` | `"session_ids": {"case-1": "s1"}` and `"tags": {"case-1": "trial"}` |

The summary keeps the agent's original `metadata` object. Core summary
fields take precedence. The run writer still warns about reserved run
keys as described in [the collector guide](../SKILL.md#swe-bench-runner-metadata-collectors).

## Retrying a case

Precedence applies within a single attempt. If a retry has no valid
session ID, the run writer drops the previous attempt's binding for that
case. It retains bindings for cases the batch did not retry.
