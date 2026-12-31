# Clawhub Command Reference

All skill operations must include:

```bash
--dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com
```

Auth and version commands (`login`, `logout`, `whoami`, `-V`, `--cli-version`) do not take these flags.

Use the same `--workdir` for install, list, update and uninstall, including
wrapper calls. `--dir` selects the skill files. The CLI tracks versions in
`.clawhub/lock.json` under the working directory. For existing installations,
substitute the original working directory for `~/.copilot-shell` in
`--workdir` and verify the version with `list` first. If the skill appears
as manual, locate the original lock before updating or uninstalling.

## Skill operations

```bash
clawhub search <关键词> --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com
clawhub inspect <slug> --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com
clawhub explore --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com
clawhub install <slug> --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com --workdir ~/.copilot-shell
clawhub uninstall <slug> --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com --yes --workdir ~/.copilot-shell
clawhub list --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com --workdir ~/.copilot-shell
clawhub update <slug> --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com --workdir ~/.copilot-shell
clawhub update --all --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com --workdir ~/.copilot-shell
```

If a non-interactive update reports `local changes (no match)`, it can
skip the skill even on exit code 0. Confirm that the user wants to
discard those edits before retrying with the affected skill's slug.

```bash
clawhub update <slug> --force --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com --workdir ~/.copilot-shell
```

## Auth and version

```bash
clawhub -V
clawhub --cli-version
clawhub login
clawhub login --token clh_xxx
clawhub logout
clawhub whoami
```

## Wrapper

`scripts/clawhub.sh` parses leading global options (`--dir`, `--registry`, `--workdir`, `--site`, `--no-input`) before identifying the subcommand, injects only missing `--dir` and `--registry` defaults for skill operations before any `--` operand separator, and leaves auth, version, `--help`/`-h`, and subcommand-less invocations untouched.

```bash
./scripts/clawhub.sh search <关键词>
./scripts/clawhub.sh --dir /custom/skills search <关键词>
./scripts/clawhub.sh uninstall <slug> --yes --workdir ~/.copilot-shell
./scripts/clawhub.sh list --workdir ~/.copilot-shell
./scripts/clawhub.sh --no-input login --token clh_xxx
./scripts/clawhub.sh logout
./scripts/clawhub.sh search -- --dir
```

A missing, empty, whitespace-only, `-`-prefixed, or control-character value for `--dir`, `--registry`, `--workdir`, or `--site` is rejected with exit 2 before invoking `clawhub`, in both `--opt value` and `--opt=value` forms. Control-character validation rejects C0 controls, DEL, Unicode C1 controls (U+0080-U+009F), raw 0x80-0x9F bytes, and invalid UTF-8 while allowing valid multibyte UTF-8 paths and paths containing spaces. `CLAWHUB_DIR` and `CLAWHUB_REGISTRY` are validated the same way when used as defaults; an explicit `--dir` or `--registry` overrides them and bypasses the environment check.
`CLAWHUB_BIN` defaults to `clawhub` when unset or empty. A blank value or one containing control characters is rejected with exit 2 before the wrapper invokes any binary, including for auth, version, and help commands.
When `HOME` is unset or blank, auth, version, and help commands still run; skill operations use `HOME` only when neither `CLAWHUB_DIR` nor an explicit `--dir` is provided, and otherwise exit 2 with a configuration error.
An empty or whitespace-only command token (`./scripts/clawhub.sh --dir DIR ""`, `./scripts/clawhub.sh "   "`, or `./scripts/clawhub.sh "" search`) prints the usage message and exits with 2; empty or whitespace arguments after a command are still forwarded to `clawhub`.
