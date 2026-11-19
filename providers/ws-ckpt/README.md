# ws-ckpt Provider for AW

[中文版](README_zh.md)

This Provider calls the installed `ws-ckpt` CLI on AW's `input.submit` Hook.
Automatic snapshots default to off. Install AW and a compatible ws-ckpt CLI
and daemon separately. The AW Provider archive includes the ws-ckpt Skill for
managing bindings and switches in conversation.

## Build and install

Build on Linux from the repository root.

```bash
./scripts/build-all.sh --component aw-provider-ws-ckpt --no-install
make -C providers/ws-ckpt install PREFIX=/usr/local DESTDIR=/absolute/path/to/staging-root
```

Native installation places the Provider under
`<prefix>/libexec/aw/providers/ws-ckpt/` and the capability manifest and full
example under `<prefix>/share/aw/providers/ws-ckpt/`. If you set `AWPRJ`, use
the paths under that namespace. Native installation copies the Provider files only.

### Configure the native installation

Install AW and Qoder CLI, sign in to Qoder, and start the ws-ckpt daemon.
Use the actual installation prefix and the `AWPRJ` value used during installation.
Adjust these paths if you overrode `LIBEXECDIR` or `DATADIR`.

```bash
PREFIX=/usr/local
AWPRJ=
AW_HOME="$HOME/.config/aw/ws-ckpt-native"
PROVIDERS_DIR="${PREFIX%/}/libexec/${AWPRJ:+$AWPRJ/}aw/providers"
WS_CKPT_CLI="$(command -v ws-ckpt)"
AW_QODER="$(command -v qodercli)"
```

Copy `${PREFIX%/}/share/${AWPRJ:+$AWPRJ/}aw/providers/ws-ckpt/examples/aw.yaml`
to a new `$AW_HOME/aw.yaml` with file permissions `0600`. Keep `qoder` under
`spec.agents` and remove unused targets. Set `spec.daemon.state_dir` to
`$AW_HOME/state` and put `$AW_QODER` as the only item in `spec.agents.qoder.argv`.
Set the Provider's `transport.argv` to `$PROVIDERS_DIR/ws-ckpt/aw-provider-ws-ckpt`,
`--cli`, and `$WS_CKPT_CLI`. Write the actual absolute paths in the YAML. If you use
automatic Skill installation, point `config.skills.qoder.source` to a Skill
installed by ws-ckpt. Otherwise, set the Provider configuration to `config: {}`.

Run `aw config validate --config "$AW_HOME/aw.yaml"` and continue to
[Launch Qoder](#launch-qoder).

## Install the Provider archive

Install AW, sign in to Qoder, and start the ws-ckpt daemon before continuing.
Use a candidate or release that contains the ws-ckpt Provider archive. Run
these commands from the directory containing the archive and `SHA256SUMS`.
Set `AW_VERSION` to the version on the archive you downloaded.

```bash
AW_VERSION=0.3.0
AW_PROVIDER_BUNDLE="aw-provider-ws-ckpt-$AW_VERSION-linux-$(uname -m)"
AW_PROVIDER_BUNDLE_DIR="$PWD/$AW_PROVIDER_BUNDLE"
AW_EXTENSION_PREFIX="$HOME/.local/lib/aw/extensions"
(
  set -e
  awk -v archive="$AW_PROVIDER_BUNDLE.tar.gz" '$0 == $1 "  " archive' SHA256SUMS |
    sha256sum --strict --check -
  tar -xzf "$AW_PROVIDER_BUNDLE.tar.gz"
  install -d -m 700 "$HOME/.local/lib/aw"
  aw install --prefix "$AW_EXTENSION_PREFIX" --bundle "$AW_PROVIDER_BUNDLE_DIR"
)
```

## Configure and launch

The archive's `templates/ws-ckpt.json` selects `ws-ckpt.auto_snapshot` in
`best_effort` mode for Qoder's `input.submit` Hook. Set `PROVIDERS_DIR` to the absolute parent
of the installed `ws-ckpt` Provider directory and `WS_CKPT_CLI` to the absolute
backend executable using `--template-var`. On the first input to the `qoder`
target, the Provider copies the bundled Skill to `.qoder/skills/ws-ckpt` in
the Agent's working directory if it is missing. Existing Skills are preserved.
This works while automatic snapshots are off. For a custom target or Skill
location, use the `skills` mapping in `examples/aw.yaml`. Use the same
`ws-ckpt` executable in the Agent's `PATH` and the Provider's `--cli`.

Put the installed Qoder and ws-ckpt executables on `PATH` through absolute
directories. Generate the configuration using the prefix and archive directory
from the installation step. The `skills` mapping is optional in a custom
configuration. Use the exact key `skills` because Provider validation rejects
unknown fields.

```bash
AW_HOME="$HOME/.config/aw/ws-ckpt"
PROVIDERS_DIR="$AW_EXTENSION_PREFIX/libexec/aw/providers"
WS_CKPT_CLI="$(command -v ws-ckpt)"
AW_QODER="$(command -v qodercli)"

install -d -m 700 "$AW_HOME"
aw config init --short --prefix "$AW_EXTENSION_PREFIX" \
  --config "$AW_HOME/aw.yaml" --state-dir "$AW_HOME/state" \
  --qoder "$AW_QODER" --template "$AW_PROVIDER_BUNDLE_DIR/templates/ws-ckpt.json" \
  --template-var "PROVIDERS_DIR=$PROVIDERS_DIR" \
  --template-var "WS_CKPT_CLI=$WS_CKPT_CLI"
aw config validate --config "$AW_HOME/aw.yaml"
```

Keep `aw.yaml` and `aw.deployment.json` together. The short policy selects the
Hook and the deployment file holds its executable paths and capability manifest.
Regenerate both files when the installed capability manifest changes. The
generated deployment allows 5 seconds per Hook event. For an advanced one-file
configuration, use the full `examples/aw.yaml` example.

### Launch Qoder

When you run multiple independent AW configurations under the same system
account, give each one a distinct target name, such as `qoder-project-a` and
`qoder-project-b`. Configurations that reuse the same target name share a
workspace binding. Rename the target under `configuration.spec.agents` in
`aw.deployment.json`, or under `spec.agents` in a full `aw.yaml`. Rename the
corresponding key in the Provider's `skills` mapping if present. Use the same
name in `--agent` for launch and binding and in `WS_CKPT_AW_TARGET`.
Run `aw config validate --config "$AW_HOME/aw.yaml"` after editing.

If the workspace is unregistered, run `ws-ckpt init --workspace /absolute/path/to/workspace`
from outside it. Initialization can move the directory and leave a symlink at
the original path. For initial binding, set the actual workspace path and
run this as the Agent user before launch.

```bash
WS_CKPT_WORKSPACE=/absolute/path/to/workspace
"$PROVIDERS_DIR/ws-ckpt/aw-provider-ws-ckpt" bind \
  --agent qoder --workspace "$WS_CKPT_WORKSPACE"
```

To switch an existing binding in the Agent, review the current workspace and
the destination's saved switch, then confirm the change. For a CLI switch,
append `--preview` to the binding command. After reviewing the output, pass
that exact JSON as one argument with `--confirm-preview` in place of `--preview`.

Start Qoder from outside the workspace. The example uses `AW_HOME`.

```bash
cd "$AW_HOME"

WS_CKPT_AW_TARGET=qoder \
  WS_CKPT_AW_PROVIDER="$PROVIDERS_DIR/ws-ckpt/aw-provider-ws-ckpt" \
  PATH="$(dirname "$WS_CKPT_CLI"):$PATH" \
  aw run --config "$AW_HOME/aw.yaml" --agent qoder
```

Once the Agent discovers the ws-ckpt Skill, use it to bind the workspace if
needed and enable automatic snapshots. The Provider stores bindings and switches in
`.local/state/ws-ckpt/aw-policy.json` under the account's system home.
Enabling confirms the current registration through its managed workspace symlink.
If that link is replaced or the alias points to a different workspace, the Provider
skips the checkpoint. Verify the binding and enable automatic snapshots again.

Automatic snapshots require a CLI with `checkpoint --guarded --json` and a
daemon with Guarded Checkpoint V2. Each input checks the live generation
before creation. An unsupported backend or changed generation skips the
snapshot. The Provider never retries through ordinary `checkpoint`.

If creation returns no clear result, the Provider uses the remaining time
in that call to look up the original operation's receipt. A result of
`checkpoint_unconfirmed` means the snapshot may already exist. Check the
snapshot history before taking further action. Replaying a submission in a
later call, especially after another input or a rollback, may query a
different generation or issue a new creation request.

If the last result is `checkpoint_evidence_capacity_reached`, the workspace
has no free guarded receipts. Review the history with
`ws-ckpt list -w "$WS_CKPT_WORKSPACE" --reverse --limit 20`. Deleting an
unneeded guarded snapshot releases its slot. The Provider never deletes
snapshots or enables scheduled cleanup. See the
[retention options](https://github.com/agentic-os-org/ANOLISA/blob/main/docs/user-guide/en/ws-ckpt/configuration.md#cli-based-configuration).

## Uninstall the Provider archive

Exit Qoder and any other Agents using this configuration, then stop the AW
service and uninstall the Provider.

```bash
aw service stop --config "$AW_HOME/aw.yaml"
aw uninstall --prefix "$AW_EXTENSION_PREFIX" aw-provider-ws-ckpt
```
