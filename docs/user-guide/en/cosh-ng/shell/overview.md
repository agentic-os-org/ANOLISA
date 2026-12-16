# Interactive Terminal

[中文版](../../../zh/cosh-ng/shell/overview.md)

Use `cosh --help` for launch options and public command entry points; it also works without a terminal.
It reads the interface language preference without starting a shell or authentication flow.
Use `cosh --shell bash --help` for Bash help. In an enhanced Cosh session, `/help` shows the existing session command reference.
`cosh guide on|off|status` controls usage guidance only, not all AI features.

## Configuration wizard and getting started

`cosh guide` opens a configuration and onboarding wizard. Its home menu is:

1. **Quick start guide** — selected by default, with examples for Bash, zsh, and Cosh.
2. **Default login shell** — enter Cosh at every login, without starting it manually.
3. **AI service** — inspect access and manage saved services without starting a working shell.
4. **Login health summary**.
5. **Language**.
6. **More settings** — command analysis and personalized recommendations/data.

Esc goes back one level, F2 or `h` goes to the guide home, and `q` exits to the
calling terminal. From the quick guide, Enter exits and prints an example without
running it. To try AI from Bash or zsh, run:

```bash
cosh --ask 'Why is my disk full?'
```

Follow the existing AI setup prompts when needed. After the answer you remain in
Cosh; `exit` returns to the session that launched it. Run `cosh` for a daily session,
where commands and natural-language questions share the prompt; `/help` lists
session commands. If you are already in Cosh, type the question directly.

To use Cosh at every login, choose **Default login shell** on the guide home
page. Review the account, UID, and full target path, scrolling if needed. Cancel
is selected by default. Sudo uses the current terminal for any password prompt, and the wizard
returns after the operation finishes. The change affects later logins, not the
current session. A trusted managed record permits restoring the original Bash.
When Cosh is the login shell, `exit` ends that login session.

Opening the guide does not activate a trial or call a model. First questions
validate automatic access; an ECS identity check does not prove trial eligibility
or remaining quota. Saved AI service configurations show an unverified connection.
The existing CLI controls `cosh guide on`, `cosh guide off` and
`cosh guide status` remain independent of the wizard's settings.

Configuration failures preserve fields that can be retried. In a field, `h` and
`q` are text. Esc moves back a field; when you leave a form with unsaved changes,
the guide asks whether to discard them and defaults to continuing the edit. F2
returns home and Ctrl-D returns to the AI service overview, subject to this draft
check. A submitted change must finish before navigation resumes. Results stay
available in the guide and are printed on exit; browsing alone prints no receipt.
A missing mutation receipt holds that kind of write for this guide
session; reading current state does not establish the earlier operation's result.
Partial success keeps the saved configuration and unsaved session-record facts
separate. Analysis and recommendation preferences affect new Cosh sessions;
environment overrides remain visible. Bash history import needs separate consent.

At startup Cosh shows health facts once, followed by a single open suggestion
area shared by health and personal recommendations (at most three questions).
One question is shown without a number; several questions are numbered `1.` to
`3.` with a `›` marker on the active one. `Shift+Tab` cycles the active
question, `Tab` inserts it for editing, and `Enter` at an empty recommendation
prompt asks it directly. If the list cannot fit the terminal or the prompt is
owned by another program, Cosh keeps the printed list as history and shows the
current number and question at the prompt instead of repainting old rows.

The three entries have distinct roles: `cosh --help` is the static launch-option and public-command
index; `cosh guide` is interactive configuration and onboarding; in-session `/help` is the existing
session command reference. On restricted terminals (non-TTY, undersized, or limited TERM) `cosh guide`
degrades to printing static text instead of entering the interactive UI.

Changing the default login shell requires sudo and only affects new logins; real-account, VNC and
RPM/release acceptance are verified separately and are not inferred from wizard unit tests.

`cosh` starts in Enhanced Assisted mode and keeps the shell's native prompt
appearance. Cosh may route natural-language input before bash or zsh executes
it. Press `Shift+Tab`
at an empty prompt for Enhanced Shell-only, or select Native at startup
when the session must have no Cosh hooks, observation, or insights.

Status symbols are off by default. Set `shell.status_symbols = true` in
`config.toml` (or `COSH_SHELL_STATUS_SYMBOLS=1` for one session) to publish a
`◇` (Assisted) or `◌` (Shell-only) status line when a prompt opens, control
returns from a card, or routing changes. It scrolls with terminal output.
Shell prompts start on the next line, keeping normal wrapping and cursor
movement; editing redraws do not add status lines. Native sessions have no
Cosh status line.

## A typical workflow

1. Change to the target directory and run `cosh`.
2. Run familiar commands normally.
3. Press `Shift+Tab` when ordinary input should remain Shell-only.
4. Describe a task in Assisted mode and review cards before side effects.
5. Use `/session status` before leaving a long-running investigation.

Useful starts:

```bash
cosh
cosh --shell zsh
cosh --resume
COSH_SHELL_INTEGRATION=native cosh
```

## How input is routed

| Input | Native | Enhanced Shell-only (`◌` if enabled) | Enhanced Assisted (`◇` if enabled) |
|---|---|---|---|
| `git status` | Runs in the Shell. | Runs in the Shell; an execution insight may follow. | Runs in the Shell; an execution insight may follow. |
| `hello` | The Shell normally reports a missing command. | The Shell normally reports a missing command. | The classifier evaluates it and currently leaves this ambiguous single word to the Shell. |
| `why did the last command fail?` | The Shell handles the text. | The Shell handles the text. | Starts an Agent request with recent terminal evidence. |
| `/session list` | The Shell handles the text. | The Shell handles the text. | Runs a Cosh control command. |
| Agent tool request | Unavailable. | Available after explicitly accepting an insight or Agent entry. | Runs or shows an approval card according to the approval mode. |

Native integration does not install Cosh `DEBUG`, `RETURN`, or `ERR` traps and
does not enable `extdebug`, `functrace`, or `errtrace`. Enhanced is the default;
select Native with `shell.integration = "native"` or
`COSH_SHELL_INTEGRATION=native`. Restart `cosh` to switch integrations.
`Shift+Tab` changes only the Enhanced routing substate, without restarting.

Approved Shell commands in enhanced integration stay in the foreground Shell,
so prompts, output, job control, and `Ctrl+C` remain usable. See
[Tool approval](approval.md) for the safety rules.

## Bash prompt compatibility

Enhanced combines user `PROMPT_COMMAND` hooks with Cosh's prompt hooks. User
hooks configured before integration keep their execution order under the
selected Bash version. Both Assisted and Shell-only use this integration.

The variable's representation and child environment have these limits:

- Bash 5.1 and newer use an array. An existing export attribute is retained,
  but Bash does not export array values. A previously exported scalar
  `PROMPT_COMMAND` therefore no longer reaches child processes, including
  when its original value was an empty string.
- Bash 4.2–5.0 use a combined scalar without the export attribute. This keeps
  Cosh's internal hook text out of child processes; the original user scalar
  is not exported either.

Configure prompt hooks in each interactive shell's startup files when child
shells should initialize them independently. Choose Native at startup when
the session must preserve Bash's own prompt-variable representation and
environment behavior. Native provides no Cosh hooks, observation, or insights;
switching Enhanced to Shell-only does not remove the limits above.

`--resume` always selects Enhanced, even with `COSH_SHELL_INTEGRATION=native`
or `shell.integration = "native"`. Omit `--resume` when Native behavior is required.

These limits apply to Bash `PROMPT_COMMAND`, not ordinary environment variables
or the interactive continuation prompt `PS2`.

Bash 4.2 and 4.3 support `/help`. The Cosh command ledger and automatic failure
analysis are unavailable with these versions. In Assisted mode, natural-language
routing requires active Readline editing and no `DEBUG` trap. When Readline
editing is disabled or a `DEBUG` trap is set, Bash handles ordinary input directly.
Wait for the next Bash prompt before asking a question. Bash handles lines
submitted while a foreground command is still running.

## Sessions and proactive help

- Enhanced sessions are persisted by cosh-core and scoped to the workspace
  where cosh started. Recovery restores model-visible conversation context,
  not terminal processes or old terminal output. See
  [Session recovery](session-recovery.md).
- `smart` is the default analysis mode inside enhanced integration. Use
  [AI analysis](ai-analysis.md) to choose how much proactive failure help appears.
- `/help` is the source of truth for enhanced-mode commands; use
  [Interactive commands](interactive-mode.md) for a concise reference.

## Next steps

- [Tool approval](approval.md)
- [AI analysis](ai-analysis.md)
- [Session recovery](session-recovery.md)
- [Session compaction](session-compaction.md)
- [Skills](../core/skills.md)
- [MCP](../mcp.md)
- [Extensions](../core/extensions.md)
