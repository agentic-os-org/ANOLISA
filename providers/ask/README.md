# Shell approval with Ask

[中文版](README_zh.md)

The `Ask` Provider pauses every mapped shell tool call and sends its exact input to your application's approval callback.
Only an `allow_once` decision lets the call run; rejection, cancellation, or timeout blocks execution.
`Ask` implements `confirm` on `tool.before` over `aw-provider/v1alpha2` with no external backend, UI, or persistent state.

## Try the live policy switch

Prerequisites: Linux host, repository-pinned Rust toolchain, and Python 3.11 or newer.

1. Run the switch check from the repository root.

   ```bash
   make -C providers/ask check-switch
   ```

2. Confirm that the [demo script](examples/switch.py) prints these lines in order and removes its temporary files on exit:
   - `initial not_configured`
   - `unrelated checked`
   - `reject denied`
   - `allow checked`
   - `off not_configured`

Unmapped tools pass through without prompting, and the script executes no real shell commands.

## Bind Ask once

1. Build and install the `Ask` binary from the repository root.

   ```bash
   make -C providers/ask build
   make -C providers/ask install PREFIX="$HOME/.local"
   ```

2. Add these three entries to your deployment file next to `aw.yaml` (see `deployment()` in [examples/switch.py](examples/switch.py)):
   - Bind `ask` over stdio to the absolute path of `$HOME/.local/libexec/aw/providers/ask/aw-provider-ask` with empty `config`.
   - Copy the installed `share/aw/providers/ask/capabilities.json` into `capabilities.ask`.
   - Map your shell tools under `targets.app.shell_tools`.

   Keep these deployment bindings even when approval starts disabled.

3. Set `AW_SOCKET` in the application environment to the Service semantic socket (`io.sock`), and register your approval callback at startup.

   Python (`present` is your callback that shows the tool and input and respects cancellation):

   ```python
   import os

   from aw_sdk.sources import LanguageSource

   source = LanguageSource.create(
       endpoint=os.environ["AW_SOCKET"], target="app",
       reloadable=True, on_approval_requested=present,
   )
   ```

   TypeScript: pass `reloadable: true, onApprovalRequested: present` to `LanguageSource.create`.

4. Keep default `required` availability and pin policy per session.
   - Use `async with source.session()` (Python) or `source.withSession()` (TypeScript) to pin the active revision before application work starts.
   - If you manage sessions manually, call `await session.prepare()` before work and `await session.close()` in a `finally` block.
   - Execute only the checked input after AW returns an allow decision.

## Switch approval at idle

1. Enable approval in your complete `aw/v1alpha2` short policy (`aw.yaml`).

   ```yaml
   apiVersion: aw/v1alpha2
   providers:
     ask:
       shell_approval: enforce
   ```

   To disable approval later, remove only the `ask` entry and keep other Providers (or write `providers: {}` if none remain).

2. On the controller, set `AW_MANAGEMENT_SOCKET` to the Service management socket (`aw.sock`), pause new task dispatch, and wait for active sessions to close.

3. Apply the updated policy from the Service configuration directory.

   ```bash
   aw update --socket "$AW_MANAGEMENT_SOCKET" --agent app --policy aw.yaml
   ```

4. Verify the active revision matches your updated policy before resuming dispatch.

### Troubleshooting policy switches

| Condition | Cause | Action |
| --- | --- | --- |
| `aw update` returns `busy` | An active session or pending approval is still open | Finish or cancel the pending approval, close active sessions, and run `aw update` again (updates do not queue). |
| Rejection before activation | Policy validation or admission failed | Running policy stays unchanged. Fix `aw.yaml` and retry. |
| Timeout or lost response | Controller lost the reply during activation | Query the active revision before retrying or resuming dispatch. |
| `policy_activation_indeterminate` | Audit logging failed during activation | Stop dispatch, fix the audit failure, and restart the Service and worker with the intended policy. See [recovery steps](../../docs/developer-guide/en/aw/deployment/policy-updates.md#failures-and-recovery). |

## Uninstall

1. Remove the `ask` entry from `aw.yaml` and its bindings from the deployment file before restarting the Service.
2. Delete `$HOME/.local/libexec/aw/providers/ask/aw-provider-ask`, `$HOME/.local/share/aw/providers/ask/capabilities.json`, and `$HOME/.local/share/doc/aw-provider-ask`.

Disabling or removing `Ask` leaves other Providers and native Agent permissions unchanged.
Maintained with AW under [Apache-2.0](../../LICENSE). Report issues in the repository AW issue tracker.
