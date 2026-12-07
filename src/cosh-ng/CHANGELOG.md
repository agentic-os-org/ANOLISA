# Changelog

All notable changes to the cosh-ng project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.30.5] - 2026-12-07

### Added

- `cosh --headless` runs one bounded task from the command line and prints a final text answer or a JSON result. File access stays off until `--file-tools=read|write` is selected, and the built-in file tools stay inside `--workspace`. Host commands run only with `--exec=host`, and they use the caller's operating-system permissions without a Cosh sandbox, so they can reach paths and the network outside the workspace. An approval or input request ends the task instead of waiting, and every terminal status has a matching exit code (#10664)
- `cosh --headless --output jsonl` reports progress while a task runs: assistant text deltas, tool start and finish records, and one terminal status. The stream carries visible text and registered tool names only, and it has an output cap and a deadline, so a caller that blocks or disconnects should fall back to the process exit status (#11329)
- `cosh --headless --skill NAME` loads an installed Skill for a single task and `--mcp SERVER` exposes the tools of the named MCP services. Both options can be repeated, and startup trust, approval policy, cancellation and session cleanup apply to the task as they do interactively (#11310)
- `cosh --headless --max-turns N` and `--max-tool-calls N` let a caller raise the execution budget. Both accept positive integers and apply independently; omitting them keeps the defaults of 12 turns and 30 tool calls (#11344)
- `cosh --headless --timeout` accepts any positive duration the platform can represent, such as `60m` or `7200s`, instead of rejecting values above 30 minutes. The deadline covers startup, model requests, tools and output, and individual tool deadlines still draw from the remaining budget (#11725)
- A Headless task can page results it already captured: older tool results are replaced by task-local references under context pressure, and `read_tool_result` returns bounded pages of the original content within the same task (#11347)
- `cosh --headless --retain-command-output` keeps one redacted copy of a truncated host command's output for the duration of the task, so the model can read the part past the preview with `read_tool_result`. Existing invocations keep their current output behavior, and a preview explains when retention did not succeed (#11348)
- A large MCP result is kept in full after its preview is truncated, so `read_tool_result` can return the original tail, including after the task compacts its history, without asking the MCP server to run the tool again (#11357)
- On eligible ECS instances, Cosh supplies temporary SysOM credentials to the standard Alibaba Cloud CLI through a credential process for the CLI's `External` profile. An administrator-owned UID allowlist decides who may enroll, and recognized credential records are removed from command output the Agent captures. The allowlist is a local enrollment policy, so a deployment that gives an Agent unrestricted host command execution must also restrict the enrolled account and access to instance metadata (#11330)
- Cosh on a non-ECS host gains an explicit Alibaba Cloud credential source that signs in through the default browser. The AI access picker, auth management and `cosh guide` start the same login, `/auth` begins it without a confirmation page, and an ordinary renewal does not open a browser (#10637)
- Cosh runs on legacy RPM-based systems with Bash 4.2 or 4.3 and older glibc. A legacy session uses a Readline submission path, keeps Cosh controls and Assisted question routing, and sends ordinary commands to Bash when legacy editing is unavailable; command observation and proactive analysis are reduced in this mode (#10630)
- `make rpm-portable` builds one portable RPM per architecture from a glibc 2.17 baseline, containing the shell, Core and the standalone CLI. The portable package is a shell and Headless test distribution, so the managed login and service capabilities stay in the standard distribution (#11309)

### Changed

- On an eligible ECS instance, `cosh --headless` reaches a model through the instance identity without manually configured credentials, and returns a structured authentication error when access cannot proceed. Provider preferences and eligibility still decide authentication (#11308)
- An ECS Auto session uses a 1M-token context window by default, and an explicit model window override still applies. A resumable Auto session can compact its completed history in the background when the session and revision still match (#11328)
- Provider requests reuse one connection pool per provider across turns instead of building a new client for every request. The existing connect and read-inactivity deadlines and error messages are unchanged (#8267)
- A provider's `extra_params` survives a configuration save and a 401/403 re-authentication instead of being dropped silently. A value that TOML cannot represent is skipped with a warning instead of discarding the rest of the provider section (#10537)
- An oversized tool invocation error is truncated to the same 25,000-byte and 1,000-line budget as other tool output, followed by the existing truncation notice. Both failure forms keep their error flag (#10746)
- Repeated identical tool calls are detected by comparing the tool name and the complete parsed arguments, so a long input no longer produces a false warning and one streak appends at most one warning after the tool batch. Tool result ordering and the terminal result format are unchanged (#11346)
- The standalone region probe accepts instance metadata session tokens up to 4096 bytes, matching the authentication path, so a hardened instance with a long token no longer falls back to a tokenless request and silently pins telemetry to the default public endpoint (#6564)
- A failed audit health-state persist now logs a warning naming the retention or export state, instead of leaving the diagnostics cache stale with no signal. Successful operations are unchanged (#3613)
- When the log directory cannot be written, cosh-core prints one notice to standard error and keeps logging there, instead of degrading silently (#3946)

### Fixed

- A Gateway session whose turn ends with a failed prompt request now releases that turn's tool state, so a long-lived session no longer fails once 256 tool calls have accumulated across failed turns (#5466)
- An agent question can no longer take the keyboard while the runtime is asking for a secret. The secret field keeps the input, the queued question is painted once the field releases it, and no secret bytes are echoed or sent to the asking agent (#11477)
- Memory-pressure throttling re-reads cgroup membership on every probe, so a session moved into a throttled cgroup after startup takes the lighter command-boundary path instead of stalling for tens of seconds. An explicitly preset probe directory still overrides the lookup (#11392)
- The sensitive-path guard covers the standard per-user credential stores, including `~/.aws/credentials`, `~/.netrc`, `~/.git-credentials`, `~/.docker/config.json`, `~/.kube/config` and GnuPG private keys, so reading them asks for approval instead of being auto-approved as read-only (#4972)
- Read-only auto-approval is no longer granted to commands that write. `uniq INPUT OUTPUT` and `git branch --sort=... NAME` now require approval instead of overwriting a file or creating a branch (#6769)
- A read-only pipeline auto-approves a `ps` stage only when its arguments pass the same allowlist the command broker uses, so `ps auxe` can no longer dump the shell's own environment into agent-visible output. Arguments outside the allowlist fall back to asking (#5367)
- A read-only pipeline resolves its program only from trusted directories, so a user-writable directory earlier in `PATH` can no longer supply a substitute that runs without approval. A program reachable only through `PATH` falls back to asking (#5786)
- A read-only pipeline rejects options that carry an inline path or program, such as `--output=`, `--compress-program=`, `--files0-from=` and `-f FILE`, so an auto-approved pipeline can no longer write a file, run a program or read an operand file through one (#5364)
- A compound command that touches a sensitive path no longer auto-executes as read-only. The sensitive-path verdict now decides, so `cat .env && pwd` asks for approval instead of running silently (#6768)
- A legacy credential field that contains multi-byte characters no longer aborts startup. An undecodable value falls back to the existing warning and default instead of crashing every mode (#6884)
- An approval card preview drops control bytes before it reaches the terminal, and the plain-text card renders the same wrapped, row-bounded preview as the styled card, so a model-authored command string can no longer inject terminal control sequences (#6996)
- Ctrl+C during a pending question or Shell evidence request ends the current Agent request. The interrupted call is recorded, the remaining calls in that batch are skipped, and a later request runs normally (#10759)
- A command whose output begins with a backspace no longer ends the interactive session. The backspace can still erase text the running command emitted (#10850)
- The zsh login path probe runs under the same supervisor as the Bash probe, so a login profile that starts a background daemon no longer leaves an unmanaged orphan on every fresh login (#6775)
- `cosh pkg search` no longer reports an apt package as installed when it was removed but still has configuration files on disk, so search and `cosh pkg list --installed` agree (#4967)
- An audit segment left sealed by an interrupted close no longer blocks new audit recording, and macOS Bash and Zsh prompts no longer print a missing cgroup file warning (#10637)

## [0.30.4] - 2026-11-26

### Fixed

- Ordinary shell commands and terminal output do less work under memory pressure, while secret redaction and live input activity tracking are preserved. Repeated editing notifications are compacted in diagnostic journals. Sustained pressure can still delay startup and commands (#10786)

## [0.30.3] - 2026-11-26

### Changed

- `cosh guide` restores the originating page and focus when going back, adds F2 to return to the guide home (`h` also works outside text fields), and asks before discarding unsaved AI settings. Confirmation details can be scrolled in narrow terminals, and completed setup results remain available in the guide and are printed on exit; browsing alone prints no receipt (#10719)
- Shell approval cards replace repeated warnings on routine requests with command-specific notices for environment values, sensitive files and full process arguments, or a neutral notice when output is unpredictable. Details show the full command and output boundaries with paging; `d` opens Details, Enter keeps the request pending, and Left or Right returns to actions. Whole-turn consent explains its scope, while approval, Auto and trust eligibility remain unchanged (#10718)

### Fixed

- English questions with an internal question mark, including a question wrapped in one balanced pair of double quotes, reach AI routing instead of failing with `command not found`. Actual shell commands and matching unquoted globs remain shell-owned, and commands that do execute keep their command records (#10517)
- Concurrent AI authentication saves retain services saved by other sessions, and deleted user services no longer survive as stale credentials in the live process. Invalid configuration fails without changing the file or echoing secrets; existing configuration syntax and explicit session choices are preserved (#10624)
- A saved failure record that is unsafe or no longer usable no longer blocks clean sibling records or prevents new failure invitations. `cosh --ask ... --context ID` can use a clean, fresh record; structurally damaged files and unsafe new records are still rejected (#10658)
- Gateway task snapshot operations distinguish stale previews from snapshot-service failures and provide clearer retry guidance. A known failed switch requires a fresh preview and request key; an uncertain switch asks the caller to stop and inspect the recovery point. Replaying the same request does not dispatch a second switch (#10671)
- Enhanced Bash sessions do less work at command boundaries under memory pressure and restore command observation on the next ordinary submission after pressure is released. Sudden or sustained pressure can still delay commands, and observation is reduced while the lightweight path is active; user prompt settings, traps and secret-history protection are preserved (#10696)

## [0.30.2] - 2026-11-24

### Added

- Shell approval cards now disclose that live terminal output is not redacted and may remain in scrollback. The disclosure appears for shell commands and provider shell aliases regardless of the command's risk or exposure classification — including `printenv` — and whole-turn consent (`Allow all this turn`) warns about the entire turn's terminal output, including when a non-shell first card grants it. Approval policy, read-only eligibility, trust keys, model-side redaction and PTY output are unchanged (#10518)

### Fixed

- On ECS, `cosh --ask 'question'` shows the existing OS Console activation QR code or link when the account has not completed authorization, instead of failing with an identity error before any guidance appears. Completing authorization continues the same question through the existing bounded wait, and cancellation still works. Other identity failures — generic internal errors, invalid proofs and permission denials — are not treated as activation, and model-service activation and credits stay separate checks. CLI syntax, saved provider priority and the default login shell are unchanged (#10532)
- `git diff`, `git show` and related forms no longer appear as low or medium risk while they can execute repository-embedded programs (`diff.external`, `diff.<driver>.textconv`, `core.fsmonitor`, `gpg.program`, and partial-clone lazy fetch through `core.sshCommand` or credential helpers). The approval card now rates them high and adds a "may run repo-embedded scripts" warning, including in pipelines and wrapped forms; when a stronger reason is primary, such as `sudo git diff` showing privilege escalation, the warning still appears in the approval details (#10368)

## [0.30.1] - 2026-11-22

### Added

- Login health gains optional checks for memory pressure, disk space and inode usage, resource quotas, unexpected read-only filesystems, service state, and out-of-memory (OOM) events, with filesystem and host event notices. Every new notice is off by default or diagnostics-only, so default login output is unchanged and the 300 ms login budget still applies (#10362)

### Fixed

- Chinese questions whose `?` is followed by more Chinese text or doubled (such as `你还好吗?我想问问` or `什么是mutex??`) reach AI routing again instead of failing with `command not found`; ASCII questions and expansion-sensitive command positions still run as ordinary shell commands (#10298)
- `cosh audit status` reports gaps in the audit event sequence — deleted, duplicated, or reordered records — and states the integrity boundary, so a discontinuous local audit trail is visible instead of silently accepted (#10309)
- `web_fetch` blocks loopback, private, link-local, and cloud instance metadata addresses (including the metadata endpoint outside the usual private ranges) and re-checks every redirect hop, so an approved fetch cannot reach internal services. It also refuses targets that route through a system proxy — including public sites — on the first hop and redirects, so proxy-only egress deployments lose this fetch path; exclude a directly reachable target with `NO_PROXY` to keep it (#10313)
- `cosh guide` keeps setup on a single screen: choosing Default login shell or Manage AI services no longer flashes the terminal or leaves setup output in shell scrollback, the login entry line stays consistent across logins, and pages repaint correctly on terminal resize (#10322)
- A model connection that goes silent for more than 120 seconds now ends the turn with a readable timeout error instead of waiting indefinitely; steadily streaming responses keep no total-duration deadline, and the question is preserved so the shell stays usable (#10331)
- A large paste into an interactive session is buffered and shown once when it completes, instead of redrawing the whole draft on every chunk, so input stays responsive (#10340)
- A Bash tool request that cannot be handed to the shell (such as a bare-newline heredoc) is blocked with a rewrite hint on the automatic approval path too, instead of showing a sent receipt and then waiting forever (#10343)
- Leaving the terminal during an agent turn cancels the turn and the in-flight model request, instead of continuing in the background and consuming tokens (#10344)
- Long agent replies are no longer silently clipped: the reply card renders text within its width, and a reply that exceeds the display capacity shows a localized truncation notice instead of dropping the tail without warning (#10345)
- An authentication failure from a configured provider (such as HTTP 401 or 403) ends the active turn with the provider error and returns shell input, instead of opening an authentication picker that captures input; run `/auth` to update credentials and ask again (#10346)
- Saving configuration is serialized and published atomically, so concurrent sessions — for example changing the language while another session saves — no longer truncate the config file or lose existing AI service settings; file ownership and permissions are preserved (#10347)
- Very long single command lines (above 16K characters) no longer freeze input: they run as ordinary shell commands without the costly routing and history scans on every submission path, and oversized history entries are no longer deleted under memory pressure (#10348, #10384)
- Agent backend processes show a stable name in process listings again, so `ps` and `pgrep` lookups and out-of-memory accounting identify them correctly instead of a changing descriptor number (#10349)
- Administrators can review login records left by renamed or deleted managed accounts with `/usr/libexec/cosh/login-preflight reconcile`; `--yes` rebinds records to the current UID owner or removes records whose UID has no account. This changes records only; use `cosh login restore --user CURRENT_NAME` to restore Bash after rebinding. Package upgrade and uninstall checks still reject unresolved record drift (#10354)
- Foreground commands stay responsive under memory pressure: command-boundary handling avoids spawning helper processes and uses a lightweight path while the session is over its memory limit, so commands no longer stall for tens of seconds (#10356)
- Stdio MCP servers no longer start automatically at session startup until trusted, whether declared in system or user configuration; HTTP servers keep their existing connection behavior. Trust is pinned to the exact command, arguments, environment, and tool set, and any change re-asks for trust. After upgrading, each preset stdio server needs a one-time `/mcp trust <server>` per user to restore auto-start (#10359)
- Recommend-mode wording matches actual behavior: the footer and guide state that read-only inspection may still run and explicitly allowed tools run, while side-effecting shell calls are denied before execution (#10361)
- In the default `auto` approval mode, `printenv` no longer runs automatically: every form goes through an approval prompt instead of printing environment values straight to the terminal. Requests matching `trusted_commands`, explicit read-only overrides, and confirmed `trust` mode still run automatically (#10365)
- Skill content from project, custom, and extension directories is presented to the model as untrusted data wrapped in a boundary, so instructions embedded in a skill file cannot pose as system or user directives; user and system skills keep their trusted guidance (#10369)
- Login health filesystem checks are accurate on real hosts: filesystem event notices bind to the correct scanned volumes, and disk capacity alerts evaluate only writable volumes — a read-only or quota-enforced view holds its current state instead of alerting or recovering on headroom alone (#10376, #10381)

## [0.30.0] - 2026-11-19

### Added

- Bash can remain the default login shell while Cosh provides opt-in guidance: a bounded login health banner with resource facts and an AI invitation, persistent `cosh guide` controls, and reversible login-shell switching gated by an explicit capability. Bash owns input and execution until Cosh is started explicitly — no automatic natural-language routing, output capture, or default-shell change; user hooks win, and the RPM does not edit system profile files (#9914)
- `cosh --help` shows read-only Cosh help instead of forwarding to Bash help, and a bilingual `cosh guide` wizard covers language, AI-service handoff, guidance and recommendation controls, login health, login-shell actions and getting started, with `cosh guide --plain` for non-interactive output; legacy `guide on/off/status` and inline `/help` are retained (#10103)
- `cosh guide` focuses on setup and learning: the home page leads with the quick guide, then default login shell, AI service, login health, language and more settings; it no longer opens a working shell, explains `cosh --ask`, continued interaction and contextual `exit`, confirms login changes and history import once with Cancel selected, and pages long results (#10266)
- Startup renders one suggestion area shared by health and personal candidates — up to three, numbered, with a single active marker — instead of a separate health invitation and recommendation card; one snapshot feeds the display, input ghost text and key bindings, and health facts render only once (#10205)
- Bash login health banners run within a unified 300 ms budget covering preparation, per-source collection, process cleanup and output; `cosh health banner` now defaults to 300 ms (previously 500 ms), `--budget-ms` values above 300 clamp to 300 while smaller budgets still apply, and repeated OOM advice stays suppressed for the same event across log-source changes until a new event or higher severity appears (#10271)

### Changed

- **BREAKING**: The `cosh-switch` package-switch command is removed. Use `cosh login set/restore/status` to change login shells; controlled package replacement, downgrade and erase with account protections remain available (#9968)
- **BREAKING**: sec-core adds an opt-in mode, enabled with `AGENT_SEC_COSH_SANDBOX_ALL_SHELL=1`, that sends every hooked shell invocation — including `sudo` — through the existing approval and sandbox chain using an installed default permission request; explicit block rules still apply and the mode stays off by default. `AGENT_SEC_COSH_SANDBOX_PERMISSIONS` is removed in favor of an administrator-owned `sandbox/permissions.json.template`; the sandbox permits reads and writes under the working directory, `/tmp` and an absolute `$TMPDIR`, disables IP networking, and protects existing `.git` directories (#9954)

### Fixed

- In native Bash mode, command lines edited with Tab completion or arrow keys before submission are recorded in Bash history again — successful and failing commands alike; secret lines and lines with a user-leading space stay hidden (#10189)
- `cosh login set` works on standard ALinux4 RPM installs: the login lifecycle capability is enabled by default (opt out with `--without login_lifecycle`), supports the current user or an explicitly named local user under existing authorization checks, and accepts the distribution's execute-only sudo; package erase guards all Cosh entry paths, and installing leaves every account's current login shell unchanged (#10001)
- Chinese sentences containing glob characters, such as `列出所有 *.log 文件`, reach AI routing instead of failing with `command not found`; expansion-sensitive command positions such as `~/run.sh` still run as ordinary shell commands (#9588)
- `git grep` no longer executes automatically: with `--no-index`, or outside a repository when Git's fallback is enabled, it can read arbitrary filesystem paths, so it now follows the normal approval policy; `git status` and `git ls-files` remain automatic (#10264)
- Keyboard echo stays responsive under large command output: output without control sequences takes a fast path through the terminal-output parser, cutting loaded echo latency roughly tenfold with output bytes unchanged (#10275)
- Sanitized UI text no longer carries terminal metadata such as hyperlink targets or window titles; visible hyperlink labels are preserved and display widths stay correct (#9579)
- When a multi-line Bash command is blocked at shell handoff, the agent receives the specific reason and a rewrite hint — join lines with `;` or `&&`, or pass multi-line code as a single-quoted argument — instead of a fixed denial, so it corrects the command on the first retry (#10177)
- Welcome and health cards share one width capped at the terminal size; ECS startup says "Ask directly to start an AI conversation" instead of implying model setup is required; disabled automatic access is distinguished from missing configuration with actionable permission-error guidance; approval, trust and privacy wording is corrected, and host-owned command feedback follows the shell language (#9977)
- Managing the AI service from `cosh guide` runs as a finite task that returns to the guide automatically, instead of opening a full Cosh shell that requires `exit`; Back always returns to the page that opened a setting, simple settings stay on their page after saving, and destructive actions ask for confirmation (#10219)
- On zero-config ECS hosts, `cosh guide` shows "Zero-config automatic access; ask directly" and defaults to Start asking questions with Manage AI service secondary, instead of directing users to manual configuration; opening the guide performs no identity probe or model request (#10173)
- Health reports with incomplete collection show a neutral "some checks incomplete" status instead of a green all-clear, while available load, memory and disk values stay visible; the status appears once even on narrow terminals (#9998)
- Health evidence is more accurate: a single OOM event is counted once across systemd versions, large kernel logs no longer fail the whole check because reads are bounded and confirmed records survive, and small noncritical filesystems turn critical only at 85% usage with less than 2 GiB free (#9999)
- Failure-context collection yields to user prompt configuration: it stops recording when the guidance-owned prompt entry is replaced, preserves the original exit status, and leaves no active trap behind when it cannot clean up safely (#10000)
- The guide's default-login-shell page offers only state-valid actions — a restored Bash account no longer sees Restore, conflicts offer Reread, and Other user shows the administrator commands `cosh login status|set|restore --user USER`; a failed re-read reports the failure instead of claiming success, and messages follow the host language (#10178, #10188)
- Startup and login health banners render exactly one blank line above and below on both interactive and login paths, and the Cosh AI invitation uses the same cyan `┃ Cosh AI` brand line as the Bash invitation; plain and NO_COLOR output is unchanged (#10182, #10194)

## [0.29.1] - 2026-11-12

### Changed

- **BREAKING**: `cosh-cli checkpoint create` no longer accepts `--pin`. The flag used to pin the snapshot, and pinned snapshots are kept by the daemon's automatic count and age cleanup; every snapshot created now is unpinned, so that cleanup can remove it. A script that passes `--pin` must stop doing so, and now fails argument parsing (#9897)

### Fixed

- Automatic ECS model access always requests the `auto` model instead of the model resolved from project, user, environment, CLI, or restored-session settings, refuses a non-`auto` runtime model switch while access is active, and no longer keeps a project's model selection in the saved user configuration after that project is left (#9885)
- A turn that ends without assistant text now shows completion only instead of replaying a literal `completed` as a fake answer, in both one-shot and interactive headless output (#9118)
- Suppressing automatic access for the session and cancelling it now have distinct confirmations in English, and model setup errors follow the selected shell language instead of always appearing in English (#9871)

## [0.29.0] - 2026-11-08

### Added

- Alibaba Cloud ECS instances can now answer questions without `/auth`: eligible requests use the OS Console model access automatically, defaulting to `qwen3.7-plus`, while an already configured provider stays selected; `/auth` gains an identity entry to switch back to the saved identity or to another provider, `n` disables automatic access for the current or future sessions, and `Esc` cancels the activation wait without replaying the question (#9449)
- `skills.system_paths` registers additional skill directories at System priority, so a skill collection installed outside the cosh package is discovered without a custom install prefix (#9460)

### Changed

- **BREAKING**: `make install` installs into the shared `anolisa` namespace by default, placing skills and extensions under `/usr/local/share/anolisa` as RPM and the ANOLISA installer already do; pass `AWPRJ=` to keep the previous independent layout, and `make layout` prints the resolved directories (#9462)
- Cosh now finds skills and extensions installed under a custom prefix or a custom XDG data directory, and both RPM and the ANOLISA installer record the directories they used so the runtime follows them (#9460)
- A directory whose root holds `SKILL.md` is loaded as one skill, so its reference documents are no longer mistaken for separate skills (#9460)
- `COSH_HOME` relocates the user extension and state directories; `COSH_STATES_DIR` still takes precedence for state (#9352)
- Installation through the ANOLISA installer now requires ANOLISA 0.3.21 or later, which supplies the component discovery data (#9351)

### Fixed

- `cosh-cli checkpoint status` names the workspaces whose change detection is not running and reports how many change events the shared watcher had to drop, so a workspace that silently stopped recording changes is visible (#7592)

## [0.28.1] - 2026-11-03

### Changed

- Install prebuilt binaries and the bundled workflow skill with the component Makefile.

## [0.28.0] — 2026-10-25

### Added
- Persisted session data is now bounded by a per-user budget (100 MiB / 7 days across configured roots): the oldest eligible sessions are cleaned up automatically, active sessions hold leases that keep them safe, and corrupted or incompatible data is never deleted (#7157)
- New `/bug <description>` command builds a pre-filled ANOLISA GitHub issue from an allowlisted runtime snapshot (version, provider/model, session ID, OS, shell identity, install package), prints the URL for review, and best-effort opens it in a browser on graphical Linux or macOS; opening or clicking the link sends the pre-filled fields to GitHub when the form loads, and the issue is only created when the user submits the form (#7258)
- Standalone SLS telemetry now reports the OS distribution (e.g. `alinux 23`, `ubuntu 24.04`) through a new `os.distro` field, so environment breakdowns match the anolisa unified uploader (#8565)

### Fixed
- A checked-out project can no longer weaken agent security: the agent core ignores project-level config hooks, `approval_mode`, and `allowed_tools`, while system/user settings and shell-side project hooks (with their own content consent) keep working (#7244)
- Shell command trust is now bound to the exact approved command bytes: commands differing in whitespace, quoting, or newlines require their own approval instead of silently sharing one, and commands that failed, were interrupted, or timed out lose their trusted status, so a rerun asks again; a structured `{"cmd": ...}` request can no longer borrow the approval of a configured plain-command key (#6787, #6788)
- Project shell-hook consent now binds to the exact reviewed file content: consent records carry a digest, so changed hook files require re-consent before their hooks run again, and records in the earlier unversioned format need a one-time re-consent; hook loading is bounded (64 entries / 4 MiB per project, oversized trees rejected as a whole), and provider-owned request fields can no longer be overridden (#7158)
- `COSH_SHELL_AI=off` now stops every remaining path that could start an agent request: prompt insights are no longer rendered, auto-started, or accepted, and hook-consultation approvals and `/hint <id> analyze` no longer dispatch requests; local shell suggestions keep working (#6892, #7256)
- Quoted secret fragments — including bare access keys and PEM private keys — are now redacted from persisted and resumed conversations and from shell provider evidence, extending the existing cookie/token rules (#7396)
- Checkpoint commands no longer pre-reserve memory from an untrusted response-length prefix (a hostile daemon could previously force a 64 MiB reservation); memory now grows only as real data arrives (#7102)
- Manually configured AK/SK + security-token credentials are never silently replaced by the ECS instance role when a token expires; only providers configured as ECS RAM Role refresh from instance metadata (#6591)
- Re-authenticating an existing aliyun provider no longer loops on `invalid base_url` when the stored `base_url` is blank: the blank value is treated as absent and the template's builtin endpoint applies (#8505)
- `[logging] level` now configures the log level for both the agent core and the shell (the shell previously read only `[ui] log_level`); the old key remains as a fallback and the user guide documents the full resolution order (#8529)
- Diagnostic log files now respect the per-user budget (3 days / 20 MiB) even when the core and the shell write concurrently, and hard-linked or externally archived copies are never truncated (#7159)
- Natural-language prompts typed in a login session are routed to the agent again on distributions whose system profile ships a `command_not_found_handle` (Ubuntu/Debian with command-not-found installed); they were previously executed as missing commands with a `command not found` error. Handlers defined in the user's own login files keep running and stay delegated (#6999)
- After routing is turned off in an enhanced-native session, `/mode routing assisted` restores assisted routing locally whether it is typed directly, recalled from history, or edited at the prompt — it no longer falls through to Bash as a command (#7350)
- Deferred timeout notices finish by restoring the editable shell line instead of leaving the cursor on a blank line, and restoring an idle native prompt no longer swallows the failed-command insight (#7489)
- Approval cards no longer leak state between replacements: composer selections reset on each new card and captured command output stays synchronized, while approval prompts keep rendering inline in the shell (#7333, #8042)
- The audit log keeps its exactly-once guarantee when the shell event buffer shrinks or is rebuilt upstream: already-recorded events are not duplicated, and a typed `audit.truncated` marker records the gap (#2408)
- Checkpoint diff previews keep escaped and spaced filenames distinct and no longer reject valid diffs over non-UTF-8 bytes in ignored metadata; unsupported filename encodings now fail closed with a clear, non-retryable error instead of corrupting the diff digest (#3558)
- Checkpoint creation and rollback are refused while the btrfs filesystem is above its safe usage threshold, with a clear retryable message; deletion stays available so space can still be reclaimed (#7888)
- Legacy headless sessions now start on Linux kernels without `openat2` (e.g. 4.19-era servers): the workspace file tools are disabled with a warning, and the model is told to use shell commands such as `cat` under the existing approval policy instead of the backend exiting before the first reply (#8769)
- The agent core no longer exits at startup in restricted environments where Ctrl-C (SIGINT) handler registration fails: it warns once and keeps running, and Ctrl-C still terminates the process through the kernel default (#2648)
- Removing or replacing the RPM no longer leaves stray `/etc/shells` temporary files behind when the transaction is interrupted, and the rewrite refuses unsafe symlinked `/etc/shells` targets instead of following them (#6581)

## [0.27.0] — 2026-10-11

### Added
- Managed installations now show an available-update notice at a safe idle prompt with the matching update command; unmanaged binaries remain silent (#3465)
- SLS telemetry now detects IMDSv2-only instances and uses their regional endpoint, while retaining compatibility with older metadata services (#3406)

### Fixed
- Fresh login sessions now fall back to the native shell only when the enhanced runtime fails before producing side effects, preventing lockout without creating duplicate login sessions (#3395)

## [0.26.0] — 2026-09-23

### Added
- Login sessions started by the Enhanced Bash host now carry a real login identity on Bash 4+: `shopt -q login_shell` reports yes, `$0` is `-bash`, and `/etc/profile` plus `~/.bash_profile` are read, matching a native `bash -l` session; set `shell.login_identity = false` to opt out, and the previous behavior is restored automatically on Bash 3.2 or when the capability probe fails (#3358)
- cosh-ng can now be installed on Intel Macs: the raw backend ships an x86_64 macOS archive with a minimum of macOS 11.0, and the public installer recognizes Intel Macs instead of failing or falling back to the ARM package (#3448, #3449)
- `cosh-cli checkpoint recover` can recover an interrupted initialization even when the original workspace path no longer exists, reporting the notices through `meta.warning` (#3356)

### Changed
- Diagnostic logging now defaults to the `info` level, so `~/.copilot-shell/logs/cosh-{shell,core}.log.<date>` records shell/core startup, core spawn, and error choke-points that previously surfaced only in the UI; explicit `COSH_LOG`, `RUST_LOG`, or `[logging] level` settings still win, and `debug: true` raises the effective level to `debug` (#3331)

### Fixed
- rtk-wrapped readonly commands whose only redirection suppresses stderr to `/dev/null` (e.g. `find /tmp -name '*x*' 2>/dev/null` wrapped as `env TOKENLESS_* /usr/bin/rtk …`) are auto-approved again in auto mode: the wrapper is peeled for classification while the wrapped form still executes, keeping RTK output compression active, and any deviation falls back to the approval card (#3436)
- When a Task created with `checkpoint = on` in an empty workspace fails against an older daemon, the Task now states why no snapshot was taken and offers clear next steps (upgrade ws-ckpt, add a file and resubmit, or select `checkpoint = off`) instead of failing without explanation (#3437)
- After a successful Task snapshot switch, new Core and Codex Tasks use the rebuilt workspace without a Gateway restart; if the workspace refresh cannot be established, new Runtime launches fail closed instead of using a stale view (#3438)

## [0.25.0] — 2026-09-20

### Added
- Managed Tasks are now end-to-end: submit persistent Core or Codex Tasks from the guided `/task` form, choose a checkpoint policy, reconnect to inspect progress, and safely preview, diff, and switch Task-owned snapshots through a Gateway-backed recovery flow (#2911)
- Slash command discovery inside `/agent`: typing `/` in the Composer offers prefix-filtered candidates with browsing and Tab completion, and submitted commands run through the normal handlers with confirmation cards (#3224)
- First-time provider setup is now automated: a conflict-free default name is derived from the template type and existing configs, and ECS RAM Role credentials are detected and submitted without manual confirmation through a bounded, cancellable probe (#3298)
- Readonly commands whose only redirection suppresses stderr to `/dev/null` (e.g. `find /tmp -name '*x*' 2>/dev/null`) no longer require approval in auto mode (#3208)

### Changed
- Declared `[[hooks.PreToolUse]]` config hooks now run by default without requiring `hooks.enabled`; explicitly disabled hooks warn and are removed before extension registration, and empty hook output still blocks the tool call by default (#3330)
- Enhanced sessions no longer print the ownership status line (`◇`/`◌`) above the prompt by default, keeping the shell's native prompt appearance; set `shell.status_symbols = true` or `COSH_SHELL_STATUS_SYMBOLS=1` to opt back in — when enabled, the symbol is published on its own line so narrow-terminal editing no longer loses CJK characters or misplaces the cursor (#3345, #3254)

### Fixed
- Lexical path-traversal spellings that resolve into `/proc`, `/dev`, or `/sys` are now blocked by the readonly safety check, closing a bypass where variants like `/../proc/version` slipped through (#2708)
- Quoted `/dev/null` redirection targets such as `2>"/dev/null"` are now classified as null redirections instead of redirection-write, so the approval card shows the correct reason (#2710)
- SysOM endpoint resolution now prefers a reachable in-VPC proxy, so ECS instances without public egress can reach SysOM; explicit overrides via `COSH_SYSOM_ENDPOINT` or the `sysom_endpoint` config keep the system proxy (#3188)
- Medium-risk tool requests whose names merely contain `HOOK:` as a substring are no longer misclassified as Hook requests, so the approval card offers the standard actions instead of the Hook action set (#3248)
- Valid token-plan credentials can again be saved through `/auth` when the gateway answers HTTP 400 on the model-retrieve route, while list-only providers still reject unverifiable credentials (#3276)
- zh-CN `/help` panel: the Registry group title is localized and the `/agent` summary wording corrected; en-US output is unchanged (#3363)
- RPM install/erase scriptlets now manage the `/etc/shells` entry safely: swapping between `cosh-ng` and `copilot-shell` no longer drops the login-shell registration the replacement still needs, updates are atomic and preserve file metadata, and install-time failures are reported instead of silent (#3367)

## [0.24.1] — 2026-09-09

### Fixed
- LLM token recording via agentsight broke silently when the Rust compiler version changed after the TLS library switch: cosh-core now exports a named probe symbol that agentsight attaches to by name, so capture stays stable across compiler upgrades (#3156)

## [0.24.0] — 2026-09-08

### Added
- In Enhanced Assisted Zsh sessions, slash-bearing, space-prefixed, and Han-leading path prompts are now routed to the Agent instead of falling through to the Zsh line editor, while ordinary shell input returns to Zsh unchanged once routing has been decided (#3004)
- The Tab key is handed back to the Zsh line editor before later typed input is processed, so custom Tab widgets keep working; retained input is replayed automatically without requiring another keypress, and user traps, key bindings, history, and prompt status are preserved (#3004)
- Default Bash Cosh sessions now include PATH additions from login profiles, so commands installed there are available in a new terminal; set `COSH_SHELL_BOOTSTRAP_PATH=0` to disable this startup check (#3050)

### Fixed
- Cookie headers assembled through braced shell parameter expansions (such as `${parameter#pattern}`) are now recognized as sensitive data and kept out of native shell history; ambiguous nested syntax is redacted as a whole command (#3004)
- Zsh aliases and functions whose names contain slashes no longer get mistaken for missing filesystem paths and routed to the Agent; they continue to run in the shell (#3058)

## [0.23.0] — 2026-09-02

### Added
- The `/hooks` slash panel now lists individual shell hooks with their source and trust state, matching how agent hooks are displayed (#2999)

### Changed
- cosh-ng no longer depends on the system OpenSSL runtime: HTTPS now runs on a pure-Rust TLS stack that still trusts the host OS certificate store, so Linux installs no longer require the openssl-libs / openssl1.1 system packages and source builds succeed on macOS without OpenSSL headers (#3030)

### Fixed
- Secret redaction now respects word boundaries: ordinary text such as `sk-hynix` or `npm_package_version` stays visible in local evidence, while short credentials next to CJK text and structured Cookie/Bearer/JWT forms are consistently kept out of native shell history and redacted from journals, no matter which shell or entry path produced the output (#2996)

## [0.22.3] — 2026-08-31

### Fixed
- A damaged or unterminated terminal control sequence no longer hides subsequent terminal output or blocks command-boundary detection: oversized fragments are discarded and parsing resumes at the next valid marker (#2967)
- Installing the prebuilt cosh-ng package now works on newer distributions such as Ubuntu 24.04: the portable artifact bundles its own OpenSSL instead of requiring the OpenSSL 1.1 runtime that newer systems no longer ship (#2982)
- Natural-language prompts that are deliberately kept out of Bash history are now recalled and re-submitted with their exact original text instead of falling through to the shell or disappearing from history recall; leftover fragments from wrapped hint lines no longer linger on the next prompt (#2983)
- An unknown command entered right after a successful one still shows its failure insight: the command-not-found event is now attributed to the current input instead of being dropped (#2983)
- Prompt lines keep exactly one assisted marker after redraws caused by agent interactions, cancellations, or terminal width changes, instead of duplicating or dropping it (#2983)

## [0.22.2] — 2026-08-28

### Fixed
- Approved Bash tool commands handed off to the native shell now display the approved command itself instead of the internal wrapper line, including on Bash 4.4 terminals where fragmented redraws previously leaked that wrapper; execution, approval, history, and exit status are unchanged (#2949)
- Slash commands entered directly, recalled with Up-arrow, or typed on narrow terminals now appear exactly once in the terminal before their result panel again, while the internal guard line stays absent from terminal output, history, and logs; sensitive slash input is no longer expanded into Bash xtrace output (#2955)
- Natural-language prompts containing file paths that are routed to the Agent remain visible as a request notice even when the model's first response event is a tool call, so the original request no longer disappears from the screen; sensitive input is redacted as a whole field (#2953)
- An external interrupt signal sent to the shell process no longer leaves the parent terminal in raw mode: terminal settings are restored while the signal exit status is still reported to callers (#2968)

## [0.22.1] — 2026-08-28

### Fixed
- The internal `builtin true __cosh_slash_guard__` sentinel line no longer appears in the terminal after an exact slash command in native Bash, including with verbose echo (`set -v`) enabled; slash routing, command execution, and history recall behave as before (#2943)
- Input that arrives pasted or piped in one batch together with a running command is no longer misrouted: slash-looking lines inside such a batch are delivered to the shell byte-for-byte instead of being intercepted as slash commands, keeping scripted pipelines intact (#2938)
- Command tracking and working-directory reporting keep working in directories whose names contain control characters, instead of dropping shell events (#2938)
- Headless one-shot runs with a prompt argument no longer hang for hours when an approval request goes unanswered: the request times out after 30 seconds and the run exits with a clear timeout error and a non-zero exit code (#2941)

## [0.22.0] — 2026-08-27

### Added
- Enhanced Assisted mode no longer relies on a global Bash DEBUG trap or forced tracing options; user-defined traps, shell options, and prompt hooks are preserved, and slash-command handoffs keep normal interactive shell semantics (#2832)
- System extensions installed outside the package-managed root (e.g. under `/usr/local/share/anolisa/extensions`) are now discovered automatically, so raw-installed sec-core and tokenless extensions load without a separate enable step; conflicting duplicate system installs stay disabled unless an exact source selection is persisted (#2909)

### Fixed
- With xtrace enabled, cosh's internal hook activity no longer appears in the trace, so dynamic marker, working-directory, and environment data are not exposed; user commands and user-defined hooks keep producing trace output as before (#2914)
- Slash-bearing Han prompts such as `打开./missing/SKILL.md` are routed to the Agent again instead of failing as a shell path, and the Agent now receives the correct prompt-time working directory, including after `cd` (#2918)
- Slash commands entered in the interactive shell are now persisted in Bash history so Up-arrow recall retrieves them correctly instead of an older command (#2917)

## [0.21.1] — 2026-08-26

### Fixed
- Registry slash commands such as `/skills list`, `/hooks`, and `/extensions` now discover project-level resources when no Agent turn has run yet and the process working directory differs from the shell cwd, e.g. after `cd` or daemon-style startup (#2686)
- Shell commands that produce very large output no longer exhaust memory: output is capped at 32 MB, oversized commands are stopped automatically, and the Agent sees a truncation notice with the start of the output instead of a bare error; when a hook's output exceeds the cap, the affected command stays blocked (safe side) instead of the hook's decision being silently ignored (#2880)
- Gateway tasks now start correctly on hosts running systemd 255, where the packaged service previously failed at startup because one of its security hardening settings is incompatible with that systemd version; workspace isolation is unchanged: task files stay confined to the workspace, host files remain read-only, and daemon state stays private to the service (#2843)

## [0.21.0] — 2026-08-25

### Added
- Add Native shell integration (`shell.integration = "native"`) for a hook-free shell and Enhanced Shell-only mode toggled with `Shift+Tab`, while keeping Enhanced Assisted as the default with visible prompt markers; slash commands, tool calls, permissions, and system notices now use distinct `/`, `*`, `!`, and `·` card prefixes so output ownership is visible at a glance (#2759)

## [0.20.0] — 2026-08-24

### Added
- Report anonymous operational telemetry directly to SLS when cosh-ng runs without the anolisa unified uploader; no user prompts, code, or conversation content is collected; opt out at any time by creating `~/.copilot-shell/telemetry_disabled` (per-user) or `/etc/anolisa/.telemetry_disabled` (system-wide) (#2715)
- Bind the local Gateway task profile to a closed `task-only-v1` manifest so mismatched Core/Gateway pairs are rejected before task input or side effects (#2728)

### Fixed
- Restore `/usr/bin/cosh raw <adapter>` to launch the TUI instead of failing with exit 127 after the transparency classifier misrouted the `raw` subcommand to bash (#2743)
- Route Han-leading natural-language prompts containing simple parameter references such as `$HOME` to the Agent, while keeping executable shell structures native so an intercept cannot alter adjacent command execution (#2746)
- Preserve the DEBUG trap across prompts on bash 4.2.x so command audit markers keep emitting after the first command (#2757)

## [0.19.0] — 2026-08-21

### Added
- Add a local gateway control plane with durable Task scheduling, runtime leases, and crash recovery, exposed through `cosh agent task ...` commands (#2603)
- Add direct ACP entrypoints `cosh agent doctor` and `cosh agent run` to verify and drive locally installed ACP adapters from outside the interactive Shell, with a once-only permission flow that prompts only on the local controlling terminal and records redacted evidence (#2603)

### Fixed
- Detect `system()` calls in awk programs even when whitespace or line continuations appear before the opening parenthesis (#2655)
- Map missing precmd status markers to -1 instead of fabricating exit 0, preserving ledger integrity for interrupted or forged markers (#2709)

## [0.18.0] — 2026-08-20

### Added
- Cap in-memory transcript growth in long-running interactive sessions by keeping bounded working windows while spooling full terminal output to session files (#2682)
- Enable MCP tools that require long-running task augmentation, returning actionable errors when tasks fail or time out (#2645)

### Changed
- **BREAKING**: `/usr/bin/cosh` now forwards non-TUI invocations directly to the configured shell; `cosh --version`, `cosh --help`, and `cosh <script>` outside an interactive terminal behave like the shell rather than opening the cosh TUI (#2625)

### Fixed
- In trust approval mode under the cosh-core driver, hook-blocked shell commands can no longer execute through the staging grace window (#2125)
- Approval decisions are now resolved correctly when an external component has already logged the initial request (#2402)
- Approving a hook-rewritten shell command no longer fails with "could not route this approval" when another request in the same batch was refused (#2667)
- Audit logs now include a paired cancellation resolution when a pending turn extension is superseded, instead of leaving an orphaned request entry (#2695)

## [0.17.2] — 2026-08-19

### Fixed
- Cap `run_command` output at 32 MB to prevent out-of-memory kills from runaway commands such as `dd if=/dev/zero` or `yes`; when stdout or stderr exceeds the limit, the process group is killed and an `OutputTooLarge` error is returned instead of growing unbounded (#2405)
- Make RPM `%post` /etc/shells registration idempotent by normalizing content and probing before appending, and add a `%preun` scriptlet that fails closed when users still reference `/usr/bin/cosh` as their login shell, preventing dangling shells after `rpm -e cosh-ng` (#2599)

## [0.17.1] — 2026-08-18

### Fixed
- Reduce interactive echo latency from p50 20 ms to sub-millisecond and eliminate high-frequency idle CPU polling in long-running sessions by making the raw relay and SIGINT paths event-driven (#2622)
- Keep allowed commands executing when best-effort audit storage writes fail (#2631)
- Allow approved pipelines whose single-quoted arguments contain quoted newlines, such as multi-line jq or awk scripts (#2638)

## [0.17.0] — 2026-08-17

### Added
- Interactive disambiguation panel for `/hooks enable|disable <id>` when the hook id exists in both shell and agent layers, letting users choose to toggle the shell hook, the agent hook, or both (#2400)

### Changed
- Skip redundant history processing during idle polling so long-running interactive sessions no longer repeat history-sized work while idle (#2546)

### Fixed
- Reject hook output with an explicit `"decision": null` as invalid hook output: the tool call is blocked by default, or passes through with a recorded `hook_failure` notice when the hook sets `fail_open = true`; emitting `{}` remains valid pass-through (#2529)
- Report `cosh pkg install/remove --dry-run` success on dnf-based systems instead of returning a backend error for installable or removable packages (#2605)

## [0.16.1] — 2026-08-14

### Fixed
- Improve CJK text wrapping so East Asian characters fill the full terminal line width and punctuation stays attached to adjacent text (#2446)
- Validate credentials, endpoints, and models before persisting `/auth` changes, keeping the auth panel open on failure (#2458)
- Treat empty successful output from extension hooks as valid instead of fail-closed (#2506)

## [0.16.0] — 2026-08-13

### Added
- Raw packaging interface for deterministic cosh-ng archives with cross-target build validation and portable macOS launchers (#2411)

### Changed
- Converge cosh-core and cosh-shell runtime paths, unify Claude and Qwen provider drivers, and add explicit shell/core protocol v1 negotiation with legacy fallback (#2403)
- Remove deprecated `/draft` slash command alias in favor of `/agent` (#2441)

### Fixed
- Use monotonic clock for input-wait timing to avoid clock-skew stalls (#2176)
- Fix panel-family hint card rendering (#2196)
- Decode SSE events per spec and fail loud on malformed input (#2209)
- Confine and guard sensitive file writes across core (#2211, #2378)
- Pass raw prompt text through core and shell without normalization (#2256)
- Fix review marker activation on Enter key (#2274)
- Narrow interactive-cancel detection and pair ledger finish after correlated intercept (#2352, #2353)
- Send raw-mode disable to stdout on drop to prevent terminal state leaks (#2357)
- Harden hooks across core and shell (#2359)
- Avoid predictable temporary file paths (#2361)
- Enforce byte cap in line truncation branch (#2370)
- List all slash hint matches instead of first-only (#2410)
- Map missing failed exit code to -1 sentinel for consistent error reporting (#2412)
- Expose runtime context in core for consistent state access (#2428)

## [0.15.0] — 2026-08-09

### Fixed
- Restore hint cursor after inline hints in shell (#2172)
- Support ID_LIKE fallback for OS distribution detection (#2200)
- List hook commands in `/help` output (#2208)
- Skip audit logs for service lifecycle actions (#2213)
- Support macOS-specific file reads in core (#2220)
- Serialize handoff state to prevent race conditions (#2226)
- Normalize apt search glob patterns (#2227)
- Recover context budget after compaction in core (#2244)
- Deduplicate hook notices in shell (#2259)

## [0.14.0] — 2026-08-04

### Added
- `/status`, `/about`, and `/stats` slash commands for runtime introspection (#1778)
- `/mcp` slash command for MCP server management (#1949)
- `/session list --all` to enumerate sessions across workspaces (#2139)
- DashScope prompt cache support to reduce token cost (#2046)
- `cached_tokens` observability for cache-hit diagnostics (#2075)
- Dynamic `max_tokens` by model in the OpenAI provider (#2165)
- Advertise `roots` capability in MCP client initialization (#2007)
- Hook tools and environment support in core (#1894)
- Surface tool-argument status and cap retries across core and shell (#1925)
- Auto-execute fully readonly compound commands in shell (#1959)
- Extend capped runs across core and shell (#2035)
- Improved auth menu across core and shell (#2062)
- Bound agent handoff input-waits in shell (#2168)

### Changed
- Terminal-agnostic multi-line prompt entry in shell (#1947)

### Fixed
- Shell handoff and hooks: preserve LLM input, drop stale handoff text, resume handoff fallback within a provider session, redact handoff evidence, close secret-redacted handoffs via one-time claim token, converge Han NL input ownership, route sensitive NL to agent, and run project hooks for send-to-shell (#1955, #2010, #2055, #2074, #2130, #2137, #2151, #2154)
- Approval lifecycle: guarantee terminal state with lifecycle ledger and last-resort timeout, rearm auth input, surface sandbox-bypass approval in trust mode, and reject zero idle timeout (#1934, #1939, #1968, #2116)
- Auth flows: step `/auth` back on ESC, list `/auth` in `/help`, and hint `/auth` on noauth startup (#1891, #1906, #2166)
- Slash command and prompt input: prevent slash echo duplication on intercept, let Up recall slash commands, intercept slash-bearing NL prompts, support soft newline in NL prompts, keep card submit type-ahead, normalize CSI-u backspace, and key ghost ownership by route (#1868, #1899, #1911, #1922, #1942, #1993, #2167)
- Shell rendering: stop extdebug leak into prompt hooks, highlight code-block syntax, reply in user language, compact skills list, and disable implicit pagers (#1849, #1904, #1910, #1921, #1998)
- Command risk and safety: assess all compound-command segments for risk, gate irrecoverable system-control commands, and classify interpreter risk (#1905, #2081, #2119)
- File IO hardening: reject placeholder writes, make file writes atomic, bound and confine read tools, restore blocking before drop-write, and treat fd-dup redirect as non-write (#1918, #2069, #2120, #2121, #2124, #2127)
- Shell recovery and drift: prevent recovery storms and use zsh preexec `$3` for drift (#2072, #2073)
- Audit logging: show hook context (#2082)
- Core runtime: preserve tool arguments, align compaction, show real session prompt, fail closed on emit error, and make truncation UTF-8-safe (#1844, #1847, #2003, #2005, #2118)
- Types, wire, and packaging: fix wire errors, drop cross-workspace dev-dep, align RPM identity, align bundle health checks, and add base-dir hint in skill tool (#1514, #1933, #1937, #1984, #2140)

## [0.13.0] — 2026-07-26

### Added
- Interactive session recovery via `/session`, `/resume`, and the `--resume` launch option (#1546, #1592)
- Workspace-scoped session persistence with schema versioning and legacy-session migration (#1546, #1592)
- MCP tool support for extensible agent capabilities (#1530)
- Contextual shell insight interactions (#1537)
- Secret redaction across core and shell layers (#1555)
- Diagnostic bundle export via `cosh doctor` (#1576, #1597)
- Extension platform in core and shell (#1583)
- Personalized prompt recommendations (#1606)
- Session compaction to manage persistence growth (#1668)
- PostToolUse response replacement and hook adaptation (#1669)
- Gated startup suggestions (#1671)
- Audit logging across core and shell (#1679)
- Improved session UX with slash command refinements and sysom `/auth` shortcut (#1726, #1813)
- Route unresolved natural-language input to Agent (#1742)
- Cancel active agent runs with ESC (#1761)
- Turn-scope batch approval consent (#1825)

### Changed
- Revert persisted credential encryption (#1748)
- Align task scope documentation (#1445)
- Stabilize core and shell test gates (#1699)
- Speed up raw CLI tests and fake stream pacing (#1797)
- Track cosh-shell test inventory at 2469 (#1827)

### Fixed
- Session command parsing, signal exits, slash argument handling, and prompt ghost ESC (#1632, #1634, #1636, #1663, #1724, #1843)
- Agent question interaction, suggestion controls, recommendation scopes, and tab redraw (#1725, #1741, #1749, #1758, #1821)
- Approval card layout, blocked-title alignment, and empty enter handling (#1786, #1788, #1838)
- Auth and trust hardening: validate providers, harden auth, preserve trust blocks, encrypt credentials, and expand paths (#1627, #1673, #1701, #1722, #1777, #1784, #1791, #1809, #1816, #1841)
- Audit logging fixes: kill trees, split compound commands, redact secrets, scope claims, and preserve export path (#1611, #1613, #1635, #1765, #1772, #1840, #1842)
- Core runtime stability: JSONL validation, tool selection errors, streamed state, ai-like tables, revision clock, free-text clearing, layout gates, and SysOM terminator (#1599, #1661, #1689, #1730, #1731, #1799, #1800, #1803, #1839)
- Platform and CLI correctness: honor dry-run, handle skipped checkpoints, allow search patterns, fix package dry-run/search results, respect cargo config, sync Bash HISTFILE, validate workspace paths, route --help to stdout, add skill arg checks, warn on redacted writes, skip DEBUG trap, restore utility tools, stop BASHOPTS extdebug leak, handle null redirection, keep provider handoffs alive, update DashScope URL, raw action relay watchdog, restore startup health row, hide receipt audit ref, and update test inventory baseline (#1426, #1440, #1633, #1637, #1642, #1646, #1672, #1675, #1676, #1710, #1719, #1733, #1783, #1787, #1790, #1795, #1808, #1812, #1818, #1820, #1845)

## [0.12.0] — 2026-07-12

### Added
- Move authentication ownership into cosh-core with isolated config layers (f028ad90)

### Changed
- Consolidate logging under a unified runtime module (db86b3dd)
- Migrate component docs into user-guide/developer-guide and add cosh-ng docs (317d3f26, adf63ac2)
- Rename `*_CN.md` docs to `*_zh.md` and fix cross-references (82f8dab4)

### Fixed
- Honor svc dry-run across platform and cli (4c593050)
- Preserve manual aliyun fallback and legacy STS auth (924dd76b, ee1dd179)
- Protect auth provider edits; prioritize aliyun auth option (f0c97efa, 904655fb)
- Bound host-executed shell preview (a6da7301)
- Route noninteractive cosh launcher calls; support raw command passthrough (ecb56739, 1490eb3c)
- Bind startup prompt and agent request context (14d6336f, 25d9d28f)
- Own prompt boundary in shell (#1310)
- Avoid UTF-8 split in loop detection (ef7f5147)
- Remove provider-visible skill hints; guide diagnostic skill use (a6024873, 7f695178)
- Drop redundant format borrow; satisfy clippy diagnostics (5e14a686, 063217f1)
- Stabilize CI, raw-cli, PTY, and service tests (d573796d, 3563a5ab, 0fb34ea6, fc28da5f, ad138d45, 65421d25, 5b17b892, 3e43ba6e, 707bc3c0)

## [0.11.0] — 2026-06-28

### Added
- Aliyun authentication provider with ECS auto-detection, STS credentials, and QR code flow
- SysOM Aliyun provider with ACS3 signing for LLM API access
- Per-turn SLS JSONL logging for observability
- SysOM request source identification headers
- Structured tracing logging system across all crates
- Sandbox bypass approval flow on PostToolUseFailure hook events
- Startup health scan for environment diagnostics
- Extension/hook/skill enable/disable commands (`/extensions`, `/hooks`, `/skills`)
- Unified component state management module
- Dedicated HOOK approval panel with simplified UI
- UserPromptSubmit hook with Ask approval enforcement
- Shell evidence read admission control in cosh-core
- Tool activity rendering in cosh-shell
- `cosh-switch` hint in startup banner for toggling between cosh-ng and copilot-shell

### Changed
- **BREAKING**: Rename CLI binary from `cosh` to `cosh-cli`; remove dispatch_core
- RPM spec: install cosh-cli binary, `/usr/bin/cosh` launcher, cosh-switch script, `Conflicts: copilot-shell`
- Replace eprintln with structured tracing macros
- Unify hook decision aggregation with fold_decision
- Update workspace repository URL to github.com/alibaba/anolisa

### Fixed
- Auth ECS flow and panel overlap on phase transitions
- Auth QR code rendered without ANSI escape codes
- Use SysomProvider for aliyun after auth success
- Align hook input fields and AfterModel/wrap_tool_response with copilot-shell protocol
- tool_result dedup guard and visibility
- Restore prompt before shell handoff
- Suppress duplicate evidence reads
- Reduce failed-command auto analysis noise
- Skill existence check and harden approval matching
- Resolve clippy warnings across cosh-core and cosh-shell

## [0.10.0] — 2026-06-23

### Added
- Shell evidence protocol for capturing and replaying command execution context
- Shell evidence control tool in cosh-core for evidence lifecycle management
- Hook protocol aligned with copilot-shell for zero-change extension support
- Per-hook decision propagation through notification protocol
- Hook warnings rendered with per-hook decision color-coding in cosh-shell

### Changed
- Share agent error display text across cosh-shell modules

### Tests
- Cover shell evidence raw CLI flows

## [0.9.0] — 2026-06-22

### Added
- Hook notifications integrated into approval panel with ⚠ warning display
- Hook ask decisions enforce user approval even in Trust/Auto modes
- Extended hook system with tool_use_id association and new event types
- Registry protocol for /extensions /skills /hooks slash commands

### Fixed
- Show Registry group in /help output

### Changed
- Remove dead skill management code

## [0.8.0] — 2026-06-18

### Changed
- Rename `cosh-tui` crate and binary to `cosh-core` across the entire workspace
- Update adapter system: `CoshTuiAdapter` → `CoshCoreAdapter`, `AdapterKind::CoshTui` → `CoshCore`
- Update environment variable `COSH_TUI_PATH` → `COSH_CORE_PATH`
- Update RPM spec, documentation, and all test fixtures

### Fixed
- Neutralize agent status text in streaming cards
- Align streaming card widths in cosh-shell

## [0.7.0] — 2026-06-17

### Added
- Extension discovery and loading module with `cosh-extension.json` manifest support
- Extension hooks integrated into startup lifecycle
- Skill module with multi-level loading (built-in, user, project) and hot-reload
- SkillManager integrated into tool registry and startup
- Available skills injected into system prompt for LLM discovery

### Fixed
- Infinite loop in `expand_env_vars` when environment variable is undefined
- Warn on unsupported extension hook events (`PostToolUseFailure`, `BeforeModel`, `AfterModel`) instead of silently discarding
- Align extension hooks format with copilot-shell nested group structure
- Remove unused `args` parameter from skill tool schema to avoid misleading LLM
- Show question free text answers in cosh-shell
- Harden foreground shell handoffs
- Share copilot shell config path and keep legacy config fallback

### Changed
- Normalize cosh-shell config keys
- Standardize cosh-shell code and test organization
- Move user state under copilot shell scope

## [0.6.0] — 2026-06-16

### Added
- P0 hook system with 5 lifecycle events (`on_session_start`, `on_turn_start`, `on_turn_end`, `on_tool_call`, `on_session_end`) in cosh-tui
- Shell approval classification and hook origin tracking in cosh-shell
- Migrate current cosh shell into monorepo workspace

### Fixed
- Address approval review findings in cosh-shell
- Harden shell evidence continuation to prevent dropped context
- Normalize tool call streaming protocol in cosh-tui
- Fix passthrough for subcommands in cosh-shell

## [0.5.0] — 2026-06-15

### Added
- CoshTuiAdapter persistent process mode (spawn once, reuse across agent runs, auto-restart on death)
- `ask_user` round-trip through control protocol (agent can ask inline questions routed to TUI)

### Changed
- Split cosh-tui main into cli/headless/interactive modules
- Rename binary from cosh-tui-core back to cosh-tui

## [0.4.1] — 2026-06-15

### Added
- settings.json → config.toml auto-migration with AES-256-GCM encrypted API key decryption
- JSONL protocol and tool approval integration tests

### Fixed
- Prepend precmd in PROMPT_COMMAND to capture real exit code (Alibaba Cloud Linux /etc/bashrc issue)

## [0.4.0] — 2026-06-15

### Added
- JSONL wire protocol (InputMessage / OutputMessage) for cosh-shell ↔ cosh-tui communication
- Provider abstraction with OpenAI-compatible streaming (DashScope, OpenAI, DeepSeek, Generic profiles)
- Tool execution framework with 7 built-in tools (shell, read_file, write_file, edit, grep, todo, skill) and approval control
- Context window management, message truncation, loop detection, conversation compression
- Lifecycle hooks framework
- CoshCore agent loop engine
- TOML-based multi-provider config with environment variable expansion

### Changed
- **BREAKING**: Binary interface from ratatui interactive TUI to JSONL stdin/stdout backend
- **BREAKING**: Config format from settings.json to config.toml
- Rewrite session store with single-file JSON persistence

### Removed
- Legacy ratatui-based TUI code (app, commands, llm, logger, theme, tools, ui modules)

## [0.3.0] — 2026-06-15

### Added
- **cosh-shell crate** — PTY-based AI-augmented shell host with OSC marker protocol
- Claude, Qwen, Fake AI adapters with streaming support
- Inline rendering engine (approval, question, recommendation, activity panels)
- Governance layer with approval modes
- Terminal recovery via signal handlers (SIGTERM/SIGHUP/SIGQUIT) and panic hook
- Exit code classification with 8 categories (Smart/Auto/Manual analysis modes)
- Tool display engine with per-tool-type parsing and ANSI color categories
- Hook engine with built-in hooks (FailedCommandHook, TestFailureHook) and skill routing
- External hook loading from ~/.config/cosh/hooks/ with subprocess execution
- Native shell compatibility (rcfile loading, PS1, history, login shell detection)
- Context window with sliding window (max commands, max age, token budget)
- Prompt intent optimization (do → Bash tool, know → prose)
- Natural language intercept with visual feedback
- InputClassifier conservative mode for native mode
- Analysis throttle (30s cooldown, max 3 consecutive)
- Consultation card rendering with keyboard capture
- Control protocol for tool approval round-trips
- Startup banner with gradient ASCII art logo
- `/mode` and `/hooks` slash commands
- Architecture documentation

### Fixed
- Native mode input rendering with powerlevel10k dual-line prompts
- Slash/NL intercept via buffered-then-judge strategy in native mode
- Zsh preexec intercept for command_not_found
- CandidateRedraw line clearing for CJK input and backspace
- Suppress cosh-osc$ prompt leak in native mode
- Tool display label matching in bash tool executor
- Wide character placeholder cell handling in buffer extraction

### Changed
- Unified workspace version (0.3.0) for all crates (cosh-types, cosh-platform, cosh-cli, cosh-shell, cosh-tui)

## [0.2.0] - 2026-05-16

Hardening + audit-subsystem release. Workspace versions bumped to `0.2.0` together with the release profile and lockfile commit.

### Added

- **`audit` subsystem** with PEP/PDP/log split: `cosh audit check` / `cosh audit log` for command-safety gating and per-session retrieval.
- **Workspace release profile** (`opt-level = 3`, `lto = true`, `strip = true`, `codegen-units = 1`), committed `Cargo.lock`, workspace-level dependency pinning, and native CA cert support.
- **Command timeouts, input validation, and panic-safe JSON output** across `cosh-cli` and `cosh-platform` so a panic still emits a `CoshResponse` envelope on stderr instead of an empty exit.
- **`forbid(unsafe_code)`** on `cosh-cli` / `cosh-platform`, plus `svc list --state` filter validation against an allow-list.
- **`pkg search` cross-references installed status** so results show which matches are already installed.
- **`ResponseMeta.warning`** field for non-fatal warnings; `audit` responses are explicitly marked as stub via this field.
- **LLM tool surface expansion** in cosh-tui: pkg / svc / checkpoint wrapper tools, plus `svc enable` / `svc disable --dry-run`.
- **Timeouts + exponential-backoff retries** on LLM and external command tools in cosh-tui; 60 s shell-tool timeout.

### Changed

- TUI `/help` aligned with the full command set; title bar version and markdown prefix stripping corrected.
- Clippy warnings resolved across the workspace; dead-code allowances dropped; test code aligned with production lint level.
- Build warnings eliminated and version detection improved across cosh-tui / cosh-platform.

### Fixed

- **Shell safety check tokenized** to close tab / newline / redirect / chain bypasses; substring matching on raw command strings replaced with whitespace (incl. `\t` / `\n` / `\r`) tokenization and metacharacter rejection (`;` `|` `&` `>` `<` `$` `` ` `` `(` `)` `{` `}`) — `is_safe_command` in `crates/cosh-tui/src/tools/shell.rs`.
- Forbidden tool calls are now blocked even under Yolo approval mode.
- `cosh-cli` wrapper tool output is bounded so a chatty subcommand cannot blow the LLM context window.
- Tool-call IDs synthesized via a process-wide counter to guarantee uniqueness across the agentic loop.
- `settings.json` and session files written atomically with `0600` permissions.
- Runtime bounds enforced for the agentic loop, history, config, and tool messages; scrollback bounded with UTF-8-safe truncation.
- Panic hook installed in the TUI; history navigation recovered after panic.
- ws-ckpt IPC response size bounded to 64 MiB.
- Nonexistent systemd services detected via `LoadState=not-found` instead of misclassifying them as "inactive".

### Security

- Audit-stub `recoverable` / `hint` semantics surface clearly to agents via the standard `CoshError` envelope.
- Atomic-rename + `0600` perms on credential-bearing files.

## [0.1.0] - 2026-05-10

Initial public-shaped release after renaming the workspace from `agos-core` to `cosh-ng` and adding the interactive TUI crate.

### Added

- **4-crate workspace**: `cosh-types`, `cosh-platform`, `cosh-cli`, `cosh-tui` with strict dependency direction `cosh-cli` / `cosh-tui` → `cosh-platform` → `cosh-types`.
- **`cosh` CLI binary** with dual-mode dispatch: `cosh` (no args) execs into `cosh-tui`, `cosh <subsystem> <action>` returns structured JSON.
- **Cross-distro `pkg` subsystem**: `install` / `remove` / `search` / `list` routed across `dnf` / `apt-get` (`apt-cache` for search) / `zypper` based on `Distro::detect()` reading `/etc/os-release`.
- **`svc` subsystem** over `systemctl`: `status` / `start` / `stop` / `restart` / `enable` / `disable` / `list`, with uptime and corrected column mapping in `list`.
- **`checkpoint` subsystem** talking to the `ws-ckpt` daemon over Unix-socket IPC; bincode wire format with 4-byte LE length prefix and explicit protocol versioning + error handling. Commands: `init` / `create` / `list` / `restore` / `recover` / `delete` / `diff` / `cleanup` / `status`.
- **`cosh-tui`** interactive TUI on `ratatui` + `crossterm`: slash-command system with auto-complete, session management, theming, custom border set, echo-on-submit.
- **Agentic loop with cosh-cli wrapper tools** in cosh-tui, bringing pkg / svc / checkpoint tooling to the LLM (initially shipped as `cosh-tui v0.4.0`).
- **LLM chat integration** with config-driven providers and UI surfacing.
- **Unified `settings.json` V2 config** consolidating prior scattered config files.
- **AES-256-GCM decryption** for encrypted credentials.
- **macOS detection + Homebrew backend** in `cosh-platform`, with unit tests.
- **Unified JSON envelope** `CoshResponse<T>` with `ok` / `data` / `error` / `meta`, classified `CoshError` carrying `recoverable` and `hint` for agent retry decisions.
- **Integration tests** for `pkg` and `checkpoint` CLI commands.

### Changed

- Workspace renamed from `agos-core` (with `agos-types` / `agos-platform` / `agos-cli`) to `cosh-ng` (with `cosh-*` crates); `agos-cli` and `agos-platform` removed in the same commit.
- `cosh-tui` checkpoint tooling adapted to the new daemon protocol.

### Fixed

- `cosh-cli` stdout validated as JSON before forwarding to the LLM, preventing parser confusion on malformed bytes.

## [pre-0.1.0] - 2026-05-03 → 2026-05-08

Pre-rename `agos-core` foundation.

### Added

- Initial 2-crate workspace `agos-types` + `agos-platform`.
- `agos-cli` cross-distro CLI prototype with `pkg`, `svc`, `checkpoint`, `audit` command shapes.
- MVP v2 CLI Gateway architecture document and bilingual (English / Chinese) usage guide.
