# Connect AgentSight

[中文版](../../zh/aw/observability.md)

AW links Agent runs to AgentSight query records so you can inspect runtime activity and observation gaps.
Automatic observation supports Qoder, OpenClaw, and Hermes. QwenPaw requires restricted `--reloadable` mode (ordinary resident QwenPaw must set `evidence.mode: off`).
AgentSight runs independently; configuring AW does not install or start an AgentSight collector.

## Configure a source

Prerequisites:
- Running AgentSight query service (see the [AgentSight deployment guide](../agentsight/deployment.md)).
- All Agents using `$HOME/aw/aw.yaml` exited and the old AW service stopped.

> [!IMPORTANT]
> Local loopback HTTP (`http://127.0.0.1:<port>`) requires no token. Remote endpoints must use HTTPS and set `token_file` to a regular file owned by your user with mode `0600`. Never pass tokens on the command line, and omit `/api` from `endpoint`.

1. Add the `evidence` block under `spec.agents.<target>` in `$HOME/aw/aw.yaml`, replacing the port with your actual AgentSight port:

   ```yaml
   evidence:
     mode: auto
     source_id: local-sight
     endpoint: http://127.0.0.1:7396
     query_timeout_ms: 1000
     query_bytes: 1048576
     max_items: 32
     max_bytes: 262144
   ```

   In `auto` mode, if AgentSight is unreachable, AW reports the reason while Agent execution and local AW audit continue. `required` mode is not supported yet.

## Run and inspect

1. Validate the updated configuration and launch your Agent:

   ```bash
   aw config validate --config "$HOME/aw/aw.yaml"
   aw run --config "$HOME/aw/aw.yaml" --agent qoder
   ```

   Confirm that startup output prints the source query state and an audit key.

2. Run a tool call in the Agent, then query service status from a second terminal:

   ```bash
   aw service status --config "$HOME/aw/aw.yaml"
   ```

3. Inspect native association, source results, and observation gaps in the JSON status output.
   - `ready` confirms that the query endpoint is reachable; verify on AgentSight directly whether eBPF is active and target events have been ingested (just-completed calls can lag briefly).

## Disable

1. Exit the Agent and stop the AW service (`aw service stop --config "$HOME/aw/aw.yaml"`).
2. Set `evidence.mode` to `off` or remove the `evidence` block, then validate and relaunch.

Disabling observation in AW leaves the independent AgentSight service running.
For identity correlation, query limits, and embedding interfaces, see the [AgentSight developer reference](../../../developer-guide/en/aw/agentsight.md).
