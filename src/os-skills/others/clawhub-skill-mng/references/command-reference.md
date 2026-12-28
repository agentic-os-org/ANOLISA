# Clawhub Command Reference

All skill operations must include:

```bash
--dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com
```

Auth and version commands (`login`, `logout`, `whoami`, `-V`, `--cli-version`) do not take these flags.

## Skill operations

```bash
clawhub search <关键词> --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com
clawhub inspect <slug> --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com
clawhub explore --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com
clawhub install <slug> --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com
clawhub uninstall <slug> --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com --yes
clawhub list --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com
clawhub update <slug> --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com
clawhub update --all --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com
clawhub update --force --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com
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
./scripts/clawhub.sh uninstall <slug> --yes
./scripts/clawhub.sh list
./scripts/clawhub.sh --no-input login --token clh_xxx
./scripts/clawhub.sh logout
./scripts/clawhub.sh search -- --dir
```

A missing or empty value for `--dir`, `--registry`, `--workdir`, or `--site` is rejected with exit 2 before invoking `clawhub`.
