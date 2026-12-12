# Shell approval with Ask

[中文版](README_zh.md)

Use this Provider when an application should ask for approval on **every mapped
shell call** while a policy is active. AW holds the call and sends its exact
input to the application's approval callback. Only `allow_once` approves that
call. Rejection, cancellation or timeout prevents it from proceeding.

## Try the switch

On Linux, run this from the repository root with the pinned Rust toolchain and Python 3.11 or later.

```bash
make -C providers/ask check-switch
```

The [example](examples/switch.py) starts an isolated AW Service, exercises a
simulated tool and removes its temporary configuration on exit. Expect
`initial not_configured`, `unrelated checked`, `reject denied`, `allow checked`,
then `off not_configured`. The unrelated tool passes through the Hook without
prompting. Only the two mapped calls request approval.
It scripts the answers for testing and runs no shell command.

## Bind once

```bash
make -C providers/ask build
make -C providers/ask install PREFIX="$HOME/.local"
```

In the deployment next to `aw.yaml`, bind `ask` to the absolute path of
`$HOME/.local/libexec/aw/providers/ask/aw-provider-ask` over stdio with empty
config. Set `capabilities.ask` to the contents of the installed
`share/aw/providers/ask/capabilities.json`. Map the application's shell tools
in `targets.app.shell_tools`. The example's `deployment()` shows all three
fields. Keep this binding even when the policy starts disabled.

Use the matching Service and SDK. Set the application's `AW_SOCKET` to the
semantic endpoint (`io.sock`). Register your approval callback at startup,
show the operator the actual tool and input, and honor cancellation. Python
applications can pass an existing callback named `present`.

```python
import os

from aw_sdk.sources import LanguageSource

source = LanguageSource.create(
    endpoint=os.environ["AW_SOCKET"], target="app",
    reloadable=True, on_approval_requested=present,
)
```

In TypeScript pass `reloadable: true, onApprovalRequested: present` to
`LanguageSource.create`. Use required availability. With reload enabled,
Python `async with source.session()` and TypeScript `source.withSession()` pin
the policy before application code runs. For manual sessions, call
`await session.prepare()` before work and `await session.close()` in a
`finally` block. Execute only the checked input after a successful decision.

## Switch at idle

Enable approval in the complete short policy.

```yaml
apiVersion: aw/v1alpha2
providers:
  ask:
    shell_approval: enforce
```

To disable it, remove just the `ask` entry. Keep other Providers. If none remain,
use `providers: {}`. On the controller, set `AW_MANAGEMENT_SOCKET` to the
Service management endpoint (`aw.sock`). Pause dispatch, close active sessions
and apply the complete policy.

```bash
aw update --socket "$AW_MANAGEMENT_SOCKET" --agent app --policy aw.yaml
```

Check the active revision before resuming dispatch. A pending approval keeps
the instance busy. A `busy` response or explicit rejection before activation
leaves the running policy unchanged. Updates never queue. After a timeout or
lost response, query the active revision. For `policy_activation_indeterminate`,
stop dispatch, fix the audit failure and restart the Service and worker with
the intended configuration. See [recovery steps](../../docs/developer-guide/en/aw/deployment/policy-updates.md#failures-and-recovery).

Ask implements `confirm` on `tool.before` through `aw-provider/v1alpha2`. It has
no risk classifier, UI, backend or persistent data. Disabling it leaves other
checks and native permissions in place. To uninstall, remove its deployment
binding on restart and delete its executable, capability file and
`share/doc/aw-provider-ask` under the installation prefix.

Maintained with AW in this directory under [Apache-2.0](../../LICENSE).
Report issues through the repository's AW issue tracker.
