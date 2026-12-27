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

`scripts/clawhub.sh` injects the required flags for skill operations and leaves auth/version commands untouched:

```bash
./scripts/clawhub.sh search <关键词>
./scripts/clawhub.sh uninstall <slug> --yes
./scripts/clawhub.sh list
./scripts/clawhub.sh login --token clh_xxx
./scripts/clawhub.sh logout
```
