#!/usr/bin/env bash
# install.sh — Merge the Tokenless hook groups into WorkBuddy's user-level
# settings.json (~/.codebuddy/settings.json).
#
# WorkBuddy desktop, CodeBuddy Code CLI and WorkBuddy Enterprise share the
# .codebuddy settings protocol: a "hooks" key with Claude Code-shaped matcher
# groups, merged across scopes. There is no plugin-root substitution, so the
# hook commands are stamped with the absolute adapter directory at install
# time. Entries owned by Tokenless are identified by the
# TOKENLESS_AGENT_ID=workbuddy marker, which keeps the merge idempotent and
# lets uninstall.sh remove exactly what this script adds.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-workbuddy}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
ADAPTER_DIR="${ANOLISA_ADAPTER_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}"
PLUGIN_DIR="$ADAPTER_DIR/workbuddy"
HOOKS_TEMPLATE="$PLUGIN_DIR/hooks/hooks.json"
CODEBUDDY_HOME="${CODEBUDDY_HOME:-$HOME/.codebuddy}"

if [ ! -d "$CODEBUDDY_HOME" ]; then
    echo "[${COMPONENT}] WorkBuddy/CodeBuddy not detected (no ${CODEBUDDY_HOME}) — skipping ${AGENT} hook installation."
    exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "[${COMPONENT}] ERROR: python3 is required by the Tokenless hooks" >&2
    exit 1
fi
if [ ! -f "$HOOKS_TEMPLATE" ]; then
    echo "[${COMPONENT}] ERROR: WorkBuddy hooks template not found: ${HOOKS_TEMPLATE}" >&2
    exit 1
fi
if [ ! -f "$PLUGIN_DIR/hooks/run-hook.sh" ]; then
    echo "[${COMPONENT}] ERROR: hook dispatcher not found: ${PLUGIN_DIR}/hooks/run-hook.sh" >&2
    exit 1
fi

if [ "${ANOLISA_DRY_RUN:-0}" = "1" ]; then
    echo "DRY-RUN: merge tokenless hook groups into ${CODEBUDDY_HOME}/settings.json"
    exit 0
fi

CODEBUDDY_HOME="$CODEBUDDY_HOME" TOKENLESS_HOOKS_TEMPLATE="$HOOKS_TEMPLATE" \
TOKENLESS_ADAPTER_DIR="$PLUGIN_DIR" python3 - <<'PYEOF'
import json
import os
import stat
import sys
import tempfile

MARKER = "TOKENLESS_AGENT_ID=workbuddy"
PLACEHOLDER = "@TOKENLESS_ADAPTER_DIR@"

codebuddy_home = os.environ["CODEBUDDY_HOME"]
adapter_dir = os.environ["TOKENLESS_ADAPTER_DIR"]

with open(os.environ["TOKENLESS_HOOKS_TEMPLATE"], encoding="utf-8") as handle:
    template = json.load(handle)


def stamp(value):
    if isinstance(value, str):
        return value.replace(PLACEHOLDER, adapter_dir)
    if isinstance(value, list):
        return [stamp(item) for item in value]
    if isinstance(value, dict):
        return {key: stamp(item) for key, item in value.items()}
    return value


new_groups = stamp(template.get("hooks", {}))
config_path = os.path.join(codebuddy_home, "settings.json")


# A dotfiles-managed setup commonly symlinks ~/.codebuddy/settings.json at a
# copy kept in a synced repository. os.replace rewrites the directory entry,
# so replacing the link would silently drop the user's linkage and leave the
# file it pointed at untouched: the merge would be reported as installed while
# the config the user actually manages gains nothing. Resolve the link once,
# up front, and rewrite the target instead, so the link survives and the
# merged config lands where the user keeps it. A link that cannot be followed
# safely is refused with a diagnostic rather than guessed at: a dangling link
# or one that is not a regular file, and -- because a privileged install would
# otherwise write wherever the account being configured points it -- a target
# owned by a different uid than the link. Resolution happens before anything is
# read or staged.
def resolve_target(path):
    if not os.path.islink(path):
        return path
    target = os.path.realpath(path)
    if not os.path.isfile(target):
        print(
            f"{path} is a symlink to {target}, which is not an existing "
            "regular file. Refusing to rewrite it: point the link at a "
            "settings.json first, or replace the link with the file itself.",
            file=sys.stderr,
        )
        sys.exit(1)
    # The ownership restore below only proves the target's uid/gid survive the
    # rewrite; it says nothing about *whose* file the target is. Following the
    # link therefore lets the account being configured aim a privileged
    # install at any existing regular file on the system, and os.replace would
    # rewrite it. Require the target to belong to the same account as the link
    # itself: a same-user run always satisfies this, so dotfiles setups are
    # unaffected, while a cross-account run can no longer be pointed outside
    # the account it configures.
    link_uid = os.lstat(path).st_uid
    target_uid = os.stat(target).st_uid
    if target_uid != link_uid:
        print(
            f"{path} is a symlink to {target}, which is owned by uid "
            f"{target_uid} while the link is owned by uid {link_uid}. "
            "Refusing to rewrite a file outside the account being configured. "
            "Give the link and its target the same owner, or replace the link "
            "with the file itself.",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"[tokenless] {path} is a symlink; rewriting its target {target}.")
    return target


target_path = resolve_target(config_path)

config = {}
if os.path.exists(config_path):
    with open(config_path, encoding="utf-8") as handle:
        raw = handle.read().strip()
    if raw:
        try:
            config = json.loads(raw)
        except json.JSONDecodeError as error:
            print(f"existing {config_path} is not valid JSON: {error}", file=sys.stderr)
            sys.exit(1)
if not isinstance(config, dict):
    print(f"unexpected root type in {config_path}", file=sys.stderr)
    sys.exit(1)

hooks = config.get("hooks")
if hooks is None:
    hooks = {}
if not isinstance(hooks, dict):
    print(f"unexpected hooks type in {config_path}", file=sys.stderr)
    sys.exit(1)


def is_tokenless_hook(entry):
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("command"), str)
        and MARKER in entry["command"]
    )


def strip_tokenless(groups):
    kept = []
    for group in groups:
        if not isinstance(group, dict):
            kept.append(group)
            continue
        inner = group.get("hooks")
        if not isinstance(inner, list):
            kept.append(group)
            continue
        remaining = [entry for entry in inner if not is_tokenless_hook(entry)]
        if remaining:
            pruned = dict(group)
            pruned["hooks"] = remaining
            kept.append(pruned)
        elif not any(is_tokenless_hook(entry) for entry in inner):
            # A user group without hooks stays untouched; a group that held only
            # Tokenless hooks is dropped.
            kept.append(group)
    return kept


for event, additions in new_groups.items():
    existing = hooks.get(event, [])
    if not isinstance(existing, list):
        print(f"unexpected {event} type in {config_path}", file=sys.stderr)
        sys.exit(1)
    hooks[event] = strip_tokenless(existing) + additions

config["hooks"] = hooks

# The .codebuddy home can carry credentials: CodeBuddy officially allows
# CODEBUDDY_API_KEY and auth tokens in settings.json.env, and
# settings.json itself may hold sensitive keys. Rewriting must never
# loosen the existing file mode (a default-mode temp file under umask
# 022 would turn 0600 into 0644 on replace): stage a unique 0600 temp
# file beside the file being rewritten -- which is the settings.json
# symlink's target when there is one, so the rename also stays on a single
# filesystem -- restore the original mode and ownership, then replace.
# mkstemp creates the inode with the installer's UID/GID;
# without the chown a root- or cross-account run would hand an existing
# user's settings.json to the installer account, so the staged inode is
# verified against the original owner and the replace is refused when the
# restore did not take.
existing = os.stat(config_path) if os.path.exists(config_path) else None
fd, tmp_path = tempfile.mkstemp(
    dir=os.path.dirname(target_path), prefix=".settings.json.", suffix=".tmp"
)
try:
    # Every privileged operation below goes through the descriptor mkstemp
    # handed back (closefd=False keeps it open past the write) instead of
    # re-resolving tmp_path: chmod/chown/stat by path would follow a symlink
    # that the owner of codebuddy_home swapped in, and a privileged
    # installer would then re-mode and re-own an arbitrary file for them.
    with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as handle:
        json.dump(config, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    wanted = None
    if existing is None:
        os.fchmod(fd, 0o600)
    else:
        os.fchmod(fd, stat.S_IMODE(existing.st_mode))
        try:
            os.fchown(fd, existing.st_uid, existing.st_gid)
        except OSError:
            # Restoring ownership needs the file's owner or privilege. The
            # verification below decides whether the replace may proceed;
            # swallowing the error here only keeps the diagnostic readable.
            pass
        wanted = (existing.st_uid, existing.st_gid)
    staged = os.fstat(fd)
    if wanted is not None and (staged.st_uid, staged.st_gid) != wanted:
        # Replacing now would move a credential-bearing config to the
        # installer account: with the original mode restored (typically
        # 0600) the real owner could lose access to their own
        # settings.json. Refuse instead; the BaseException handler below
        # removes the staged temp file.
        print(
            f"cannot preserve the ownership of {config_path}: staged "
            f"{staged.st_uid}:{staged.st_gid}, existing "
            f"{wanted[0]}:{wanted[1]}. Re-run as the file's owner, or with "
            "privilege to chown.",
            file=sys.stderr,
        )
        sys.exit(1)
    # os.replace re-resolves tmp_path, and the directory it is staged in
    # belongs to the account being configured, so that account's owner can
    # swap the staged name for a
    # symlink or for a file of their own between any two calls. rename(2)
    # never follows a symlink source, which is what keeps a late swap from
    # moving an unrelated file, but quietly replacing settings.json with an
    # impostor would still be corruption: match the directory entry against
    # the inode this run staged and refuse the rewrite on a mismatch.
    entry = os.lstat(tmp_path)
    swapped = (
        not stat.S_ISREG(entry.st_mode)
        or (entry.st_dev, entry.st_ino) != (staged.st_dev, staged.st_ino)
    )
    if swapped:
        print(
            f"the staged temp file for {config_path} is no longer the inode "
            f"this run created: {tmp_path} was replaced underneath the "
            "rewrite. Refusing to touch the config.",
            file=sys.stderr,
        )
        sys.exit(1)
    os.replace(tmp_path, target_path)
except BaseException:
    try:
        os.unlink(tmp_path)
    except OSError:
        pass
    raise
finally:
    os.close(fd)

with open(config_path, encoding="utf-8") as handle:
    verify = json.load(handle)
if MARKER not in json.dumps(verify.get("hooks", {})):
    print(f"tokenless hooks missing after merge: {config_path}", file=sys.stderr)
    sys.exit(1)
PYEOF

echo "[${COMPONENT}] ${AGENT} hooks installed into ${CODEBUDDY_HOME}/settings.json."
echo "[${COMPONENT}] Restart WorkBuddy/CodeBuddy to load the hooks."
echo "[${COMPONENT}] Note: the CodeBuddy CLI /hooks panel may ask you to review externally added hooks before they take effect."
