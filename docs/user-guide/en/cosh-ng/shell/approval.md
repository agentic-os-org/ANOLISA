# Tool Approval

[中文版](../../../zh/cosh-ng/shell/approval.md)

cosh may show an approval card before an Agent uses a guarded tool. Review the tool, its input, the risk, and any Hook warning before allowing the action.

## Choose an approval mode

Switch with `/mode approval <mode>` or set `shell.approval_mode`.

| Mode | Behavior |
|------|----------|
| `recommend` | Explains and suggests; no side-effecting tool runs automatically except explicit `allowed_tools` entries; read-only inspection may still run. |
| `auto` | Default. Eligible read-only or low-risk tools can run automatically; risky, guarded, or external work asks first. |
| `trust` | Provider tool requests run automatically for this session after explicit confirmation. |

Explicit `agent.allowed_tools` entries take precedence over the mode restrictions.

In `auto` mode, eligible simple read-only commands can suppress stderr with
`2>/dev/null` or `2>>/dev/null` without an approval card. Spaces after the
operator and quotes around `/dev/null` are supported, for example:

```sh
find /tmp -maxdepth 3 -name '*cosh*' 2>/dev/null
```

Stdout suppression (`>/dev/null`, `1>/dev/null`), mixed output routing,
and redirection to regular files still require approval. The command must
still pass the read-only and risk checks; stderr suppression does not make
a modifying command eligible. Stdout and the exit status remain available
in the execution result, including when the command fails.

When tokenless RTK rewriting is enabled, wrapped commands
(`env TOKENLESS_* … /usr/bin/tokenless rtk <command>` when Tokenless links
RTK; with a standalone RTK, `env TOKENLESS_* … /usr/bin/rtk <command>`, or
`/usr/bin/rtk <command>` when RTK emits the absolute path itself) keep the
same eligibility:
cosh assesses the wrapped read-only command and executes the wrapped
form, so RTK output compression stays active on the approval-free path.
A `TOKENLESS_DATA_DIR` that differs from the session's tokenless state
directory still requires approval.

These automatic commands run in the requesting directory with a controlled
environment. `HOME`, `LANG`, `LC_ALL`, `LC_CTYPE`, and `TZ` come from the cosh
process; subsequent `export` changes in the interactive shell are not copied,
and `GIT_*` variables are not passed through. Time-zone, locale, and Git
results can therefore differ from the same command in that shell. Run commands
that need the shell's current environment directly in the foreground shell.

`printenv` is not on the built-in read-only allowlist. In the default `auto`
mode it requires an approval card: the classifier cannot know which variable
names hold secrets, and bare `printenv` prints the whole environment. This
gate only removes the built-in read-only auto-approval for `printenv`.
Explicit trust settings and runtime read-only configuration still apply: a
request matching an explicit command trust key (`trusted_commands`) can still
run without a card in `auto` mode, `trust` runs provider tool requests
automatically after confirmation, and `shell.readonly` overrides and
`shell.readonly_disabled` continue to control read-only eligibility (see
[Configuration](../configuration.md)).

A read-only command that searches for a secret keyword (`grep`, `rg`,
`find`, `head`, `tail`, or `cat` with an argument such as `password`,
`token`, `secret`, `credential`, `apikey`, or `api_key`) requires an approval
card in the default `auto` mode. This applies to the bare form, the
`2>/dev/null` form, the RTK-wrapped form, and compounds such as
`pwd && grep -rn password .`.

### Git commands in auto mode

In the default `auto` mode, every git command requires an approval card;
there is no built-in git auto-approval exception. Git reads `.git/config`
and `.gitattributes` from the repository it runs in, and those files can
name programs that git executes on its own: `core.fsmonitor` on index
refresh, `diff.<driver>.textconv` when generating patches, `gpg.program`
when verifying signatures, the remote transport (`core.sshCommand`,
credential helpers) when a partial clone lazily fetches a missing object,
and pagers. The foreground shell can also expand a seemingly literal
argument (bash globbing, zsh `EXTENDED_GLOB`) into options that reach
those paths. The read-only classifier cannot see repository configuration
or shell expansion, so git commands ask first instead of running
automatically.

Non-git read-only commands keep their existing auto-approval behavior.
To run specific git commands without a card, use trust mode or explicit
`shell.readonly` overrides; both are deliberate operator choices.

### Cargo `metadata` and `tree` in auto mode

In the default `auto` mode, `cargo metadata` and `cargo tree` also require an
approval card rather than running automatically under the built-in read-only
allowlist. Cargo reads `.cargo/config.toml` from the repository and ancestor
directories, and those files can execute arbitrary programs via `[build]`
`rustc`, `rustc-wrapper`, or `rustc-workspace-wrapper`, credential providers,
or git fetchers when resolving dependencies. The read-only classifier cannot
inspect repository-local Cargo configuration, so `cargo metadata` and
`cargo tree` ask first instead of running automatically (while bare version
queries such as `cargo --version` stay read-only). To run them without a card,
use trust mode or explicit `shell.readonly` overrides; both are deliberate
operator choices.

### Kubernetes commands in auto mode

No `kubectl` command is auto-approved by the built-in read-only allowlist.
Cluster-facing commands such as `get`, `describe`, and `top` can load a
kubeconfig whose `exec` credential plugin launches a local program. The
allowlist also leaves `version --client` on the approval path so the rule does
not depend on distinguishing client-only and cluster-connected forms. An
operator can add a deliberate `shell.readonly` override for a trusted
kubeconfig; that override also trusts its credential plugin.

Enable trust mode with a second confirmation:

```text
/mode approval trust confirm
```

Trust mode is not a blanket bypass. Irrecoverable system-control commands such as `reboot`, `shutdown`, and `halt` still require an approval card, and high-risk requests cannot create a persistent trust key. A command also requires a card when such a program cannot be ruled out: for example, control flow inside `$(...)`, or an unpaired quote, even in a comment (`ls # don't`).

## Read and answer a card

Check the tool name, input preview, risk, and Hook warnings. Choose **Approve** or **Deny**; use **Details** when the preview is shortened. Details switches to a paged view inside the same card: Up/Down pages through the full command and output/authorization boundaries, and Left/Right returns to the action view. Enter on Details does not approve the request. If requests are queued, the card shows the queue position.

Long or multiple Hook notices use a short summary on the main card, with the strongest decision first. **Details** preserves every notice in full.

When you approve a `shell` tool, cosh runs the command in the foreground bash or zsh. Its output and interactive prompts stay visible, and `Ctrl+C` can interrupt it. Approved foreground commands run one at a time.

**Terminal output is not redacted** and may stay in your terminal's scrollback. Ordinary static resource checks omit the repeated warning; **Details** explains this boundary. Recognized environment values, sensitive sources and full process arguments get specific pre-consent warnings. Unpredictable output keeps a neutral notice. This is a presentation hint, not proof that an unmentioned command is safe.

When **Allow all this turn** is selected, the card explains that you approve the current request and skip individual confirmation for eligible queued and later shell tools in the same turn. The scope description is not repeated while other actions are selected. Existing exclusions still apply: high-risk requests, forced Hooks, local shell requests, missing execution bindings and blocked retries. Live output stays as-is even without a card. Deny requests that could print values you do not want visible.

Model previews and audit copies have separate limits and redaction. `preview_redacted` can mean truncation or home-directory replacement, not necessarily detected credentials; `preview_included` does not prove credentials are absent. Neither status describes the live terminal or its scrollback.

If an approved command waits for password input, a pager, or plain terminal input, cosh can show a hint and interrupt it after 120 seconds by default. Set `shell.input_wait_timeout_secs = 0` to disable this timeout. Fullscreen TUIs and pipeline reads are exempt.

Approval decisions are kept in the runtime journal. When audit logging is enabled, a redacted copy is also available in the audit timeline; see the [audit guide](../cli/audit.md).

## Configuration

```toml
[shell]
approval_mode = "auto"
trusted_commands = ["ls", "cat", "echo"]
input_wait_timeout_secs = 120
```

Set `input_wait_timeout_secs` to a nonnegative integer. The timer counts
only the time an approved command spends waiting for terminal input.
For example, if you set the timeout to `30` in the file and start Cosh with
`COSH_SHELL_INPUT_WAIT_TIMEOUT_SECS=60`, the session uses 60 seconds.
An invalid override such as `60s` leaves the file setting in effect. If
neither source supplies a valid value, the default is 120 seconds.

`trusted_commands` matches exact trust keys, not arbitrary command substrings, and does not override the irrecoverable-command gate. See [Configuration](../configuration.md) for environment overrides.

Configuration and environment overrides also accept the legacy values
`balanced`, `suggest`, and `strict` as `recommend`. Invalid values fail closed
to `recommend`; `/mode` accepts only the three canonical names.
