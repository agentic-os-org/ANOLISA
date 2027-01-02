#!/usr/bin/env bash
# Regression tests for the WorkBuddy (Tencent CodeBuddy) adapter install
# lifecycle.
#
# WorkBuddy desktop, WorkBuddy Enterprise and the CodeBuddy CLI share the
# ~/.codebuddy/settings.json hook protocol, so install.sh merges the
# tokenless hook groups into the user-level settings.json, whose "hooks"
# key follows the Claude Code matcher-group shape. The merge must be
# idempotent, must preserve user-configured hooks AND every other settings
# key, must never loosen the settings.json file mode, must follow a
# symlinked settings.json (a dotfiles-managed setup) to its target instead
# of replacing the link, and uninstall.sh must remove exactly the
# tokenless-owned entries.
set -uo pipefail

PASS=0
FAIL=0
SKIP=0
SKIP_REASON=""

pass() { echo "[PASS] $1"; PASS=$((PASS + 1)); }
fail() { echo "[FAIL] $1" >&2; FAIL=$((FAIL + 1)); }
skip() { echo "[SKIP] $1"; SKIP=$((SKIP + 1)); SKIP_REASON="$1"; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_ADAPTER_DIR="$SCRIPT_DIR/../adapters/tokenless"
SANDBOX="$(mktemp -d -t tokenless-workbuddy-install-test.XXXXXX)"
trap 'rm -rf "$SANDBOX"' EXIT

ADAPTER_DIR="$SANDBOX/adapter root"
mkdir -p "$ADAPTER_DIR"
cp -R "$SOURCE_ADAPTER_DIR"/. "$ADAPTER_DIR"/

MARKER="TOKENLESS_AGENT_ID=workbuddy"

count_tokenless_entries() {
    python3 - "$1" <<'PYEOF'
import json
import sys

marker = "TOKENLESS_AGENT_ID=workbuddy"
with open(sys.argv[1], encoding="utf-8") as handle:
    config = json.load(handle)
count = 0
for groups in config.get("hooks", {}).values():
    if not isinstance(groups, list):
        continue
    for group in groups:
        for hook in group.get("hooks", []) if isinstance(group, dict) else []:
            command = hook.get("command") if isinstance(hook, dict) else None
            if isinstance(command, str) and marker in command:
                count += 1
print(count)
PYEOF
}

json_valid() { python3 -m json.tool "$1" >/dev/null 2>&1; }

# --- Test 1: source template is valid JSON and carries the marker ---------
if json_valid "$ADAPTER_DIR/workbuddy/hooks/hooks.json" \
    && grep -qF "$MARKER" "$ADAPTER_DIR/workbuddy/hooks/hooks.json" \
    && grep -qF "@TOKENLESS_ADAPTER_DIR@" "$ADAPTER_DIR/workbuddy/hooks/hooks.json"; then
    pass "hooks template is valid JSON with marker and adapter-dir placeholder"
else
    fail "hooks template malformed"
fi

# --- Test 2: graceful no-op when the .codebuddy home does not exist --------
export HOME="$SANDBOX/home-empty"
mkdir -p "$HOME"
if ANOLISA_TARGET=workbuddy bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" >"$SANDBOX/out2" 2>&1; then
    if [ ! -e "$HOME/.codebuddy/settings.json" ] && grep -qi "skipping" "$SANDBOX/out2"; then
        pass "install no-ops without WorkBuddy"
    else
        fail "install without WorkBuddy created config or missed skip message"
    fi
else
    fail "install without WorkBuddy exited non-zero"
fi

# --- Test 3: merge into existing settings.json, preserving user hooks and
#             unrelated settings keys
export HOME="$SANDBOX/home-wb"
mkdir -p "$HOME/.codebuddy"
cat > "$HOME/.codebuddy/settings.json" <<'USERJSON'
{
  "model": "default-model",
  "permissions": { "allow": ["Bash(git *)"] },
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Write",
        "hooks": [
          { "type": "command", "command": "python3 /opt/user/lint.py", "timeout": 5 }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          { "type": "command", "command": "echo user-stop-hook" }
        ]
      }
    ]
  }
}
USERJSON

if ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
    bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" >"$SANDBOX/out3" 2>&1; then
    pass "install exits 0"
else
    fail "install failed: $(cat "$SANDBOX/out3")"
fi

SETTINGS_JSON="$HOME/.codebuddy/settings.json"
python3 - "$SETTINGS_JSON" "$ADAPTER_DIR" <<'PYEOF' && pass "merge preserves user settings/hooks and stamps adapter dir" || fail "merge content wrong"
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    config = json.load(handle)
adapter_dir = sys.argv[2]

# Unrelated settings keys survive untouched.
assert config["model"] == "default-model", "model key lost"
assert config["permissions"] == {"allow": ["Bash(git *)"]}, "permissions key lost"

hooks = config["hooks"]
user_pre = [g for g in hooks["PreToolUse"]
            if any("lint.py" in (h.get("command") or "") for h in g.get("hooks", []))]
assert user_pre, "user PreToolUse hook lost"
assert hooks["Stop"], "user Stop hook lost"

commands = []
for groups in hooks.values():
    for group in groups:
        for hook in group.get("hooks", []):
            commands.append(hook.get("command", ""))
tokenless_cmds = [c for c in commands if "TOKENLESS_AGENT_ID=workbuddy" in c]
assert len(tokenless_cmds) == 3, f"expected 3 tokenless hooks, got {len(tokenless_cmds)}"
assert all("@TOKENLESS_ADAPTER_DIR@" not in c for c in tokenless_cmds), "placeholder left unstamped"
assert all(f"{adapter_dir}/workbuddy/hooks/run-hook.sh" in c for c in tokenless_cmds), "adapter dir not stamped"
assert any(c.endswith("rewrite_hook.py") for c in tokenless_cmds)
assert any(c.endswith("tool_ready_hook.sh") for c in tokenless_cmds)
assert any(c.endswith("compress_response_hook.py") for c in tokenless_cmds)

matchers = {g.get("matcher"): g for g in hooks["PreToolUse"]}
assert "Bash" in matchers, "rewrite hook must match Bash"
PYEOF

# --- Test 4: install is idempotent -----------------------------------------
if ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
    bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" >/dev/null 2>&1; then
    entries="$(count_tokenless_entries "$SETTINGS_JSON")"
    if [ "$entries" = "3" ]; then
        pass "install is idempotent (3 tokenless entries after reinstall)"
    else
        fail "reinstall changed tokenless entry count: $entries"
    fi
else
    fail "reinstall exited non-zero"
fi

# --- Test 5: settings.json is created when only the home dir exists --------
export HOME="$SANDBOX/home-fresh"
mkdir -p "$HOME/.codebuddy"
if ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
    bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" >/dev/null 2>&1 \
    && [ "$(count_tokenless_entries "$HOME/.codebuddy/settings.json")" = "3" ]; then
    pass "install creates settings.json in an existing .codebuddy home"
else
    fail "install did not create settings.json"
fi

# --- Test 5a: install/uninstall never widen settings.json permissions -------
# CodeBuddy allows credentials in the settings env field, so a 0600 file must
# stay 0600 across both scripts, even under a permissive umask. The
# replacement inode must also keep the existing owner/group: mkstemp creates
# it with the installer's UID/GID, so the scripts restore ownership before
# os.replace (a root- or cross-account run must not reassign the file).
export HOME="$SANDBOX/home-perms"
mkdir -p "$HOME/.codebuddy"
echo '{"model": "default-model"}' > "$HOME/.codebuddy/settings.json"
chmod 0600 "$HOME/.codebuddy/settings.json"
owner_before="$(stat -c '%u:%g' "$HOME/.codebuddy/settings.json" 2>/dev/null || stat -f '%u:%g' "$HOME/.codebuddy/settings.json")"
(
    umask 022
    ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" >/dev/null 2>&1
)
mode="$(stat -c '%a' "$HOME/.codebuddy/settings.json" 2>/dev/null || stat -f '%Lp' "$HOME/.codebuddy/settings.json")"
owner_after="$(stat -c '%u:%g' "$HOME/.codebuddy/settings.json" 2>/dev/null || stat -f '%u:%g' "$HOME/.codebuddy/settings.json")"
if [ "$mode" = "600" ]; then
    pass "install preserves existing 0600 settings.json mode under umask 022"
else
    fail "install widened settings.json mode to $mode"
fi
if [ "$owner_after" = "$owner_before" ]; then
    pass "install preserves settings.json owner/group"
else
    fail "install changed settings.json owner/group from $owner_before to $owner_after"
fi
(
    umask 022
    ANOLISA_TARGET=workbuddy bash "$ADAPTER_DIR/workbuddy/scripts/uninstall.sh" >/dev/null 2>&1
)
mode="$(stat -c '%a' "$HOME/.codebuddy/settings.json" 2>/dev/null || stat -f '%Lp' "$HOME/.codebuddy/settings.json")"
owner_after="$(stat -c '%u:%g' "$HOME/.codebuddy/settings.json" 2>/dev/null || stat -f '%u:%g' "$HOME/.codebuddy/settings.json")"
if [ "$mode" = "600" ]; then
    pass "uninstall preserves existing 0600 settings.json mode under umask 022"
else
    fail "uninstall widened settings.json mode to $mode"
fi
if [ "$owner_after" = "$owner_before" ]; then
    pass "uninstall preserves settings.json owner/group"
else
    fail "uninstall changed settings.json owner/group from $owner_before to $owner_after"
fi

# --- Test 5b: a permissive existing mode is left untouched -------------------
chmod 0644 "$HOME/.codebuddy/settings.json"
(
    umask 022
    ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" >/dev/null 2>&1
)
mode="$(stat -c '%a' "$HOME/.codebuddy/settings.json" 2>/dev/null || stat -f '%Lp' "$HOME/.codebuddy/settings.json")"
if [ "$mode" = "644" ]; then
    pass "install keeps an existing 0644 settings.json mode unchanged"
else
    fail "install changed existing 0644 mode to $mode"
fi

# --- Test 5c: freshly created settings.json starts restrictive ---------------
export HOME="$SANDBOX/home-perms-fresh"
mkdir -p "$HOME/.codebuddy"
(
    umask 022
    ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" >/dev/null 2>&1
)
mode="$(stat -c '%a' "$HOME/.codebuddy/settings.json" 2>/dev/null || stat -f '%Lp' "$HOME/.codebuddy/settings.json")"
if [ "$mode" = "600" ]; then
    pass "install creates settings.json with 0600"
else
    fail "install created settings.json with mode $mode"
fi

# --- Test 5d: a rewrite that cannot keep the owner is refused, not adopted ---
# mkstemp stages the replacement inode with the installer's UID/GID, so both
# scripts chown it back to the existing owner before os.replace. When that
# restore is not permitted, replacing anyway would move a credential-bearing
# settings.json — with the original, typically 0600, mode restored — to the
# installer account and can lock the real owner out of their own config. Both
# scripts must refuse and leave the original inode untouched.
#
# Forcing the failure needs two distinct owners, which an unprivileged caller
# cannot create directly. A user namespace with a single-ID mapping provides
# one without root: a file whose group is not the caller's effective gid is
# unmapped inside the namespace, so it is seen as nogroup while the staged
# temp file carries the mapped gid, and restoring it fails with EINVAL exactly
# as a cross-account run fails with EPERM.
foreign_gid=""
for gid in $(id -G); do
    if [ "$gid" != "$(id -g)" ]; then foreign_gid="$gid"; break; fi
done
stat_identity() { stat -c '%i %u:%g %a' "$1" 2>/dev/null || stat -f '%i %u:%g %Lp' "$1"; }
if [ -n "$foreign_gid" ] && command -v unshare >/dev/null 2>&1 \
    && unshare --user --map-root-user true >/dev/null 2>&1; then
    export HOME="$SANDBOX/home-ownership"
    mkdir -p "$HOME/.codebuddy"
    settings="$HOME/.codebuddy/settings.json"
    echo '{"model": "default-model"}' > "$settings"
    chmod 0600 "$settings"

    # install: the config is owned by a group the rewrite cannot restore.
    chgrp "$foreign_gid" "$settings"
    identity_before="$(stat_identity "$settings")"
    content_before="$(cat "$settings")"
    install_out="$(unshare --user --map-root-user env \
        HOME="$HOME" ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" 2>&1)"
    install_rc=$?
    if [ "$install_rc" -ne 0 ] \
        && printf '%s' "$install_out" | grep -qi "ownership" \
        && [ "$(stat_identity "$settings")" = "$identity_before" ] \
        && [ "$(cat "$settings")" = "$content_before" ] \
        && [ "$(count_tokenless_entries "$settings")" = "0" ]; then
        pass "install refuses a rewrite that cannot preserve owner/group"
    else
        fail "install did not refuse the un-preserveable owner/group (rc=$install_rc): $install_out"
    fi

    # uninstall: install first (same-account, so it succeeds), then hand the
    # file to the unmapped group and require the same refusal.
    ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" >/dev/null 2>&1
    chgrp "$foreign_gid" "$settings"
    identity_before="$(stat_identity "$settings")"
    content_before="$(cat "$settings")"
    uninstall_out="$(unshare --user --map-root-user env \
        HOME="$HOME" ANOLISA_TARGET=workbuddy \
        bash "$ADAPTER_DIR/workbuddy/scripts/uninstall.sh" 2>&1)"
    uninstall_rc=$?
    if [ "$uninstall_rc" -ne 0 ] \
        && printf '%s' "$uninstall_out" | grep -qi "ownership" \
        && [ "$(stat_identity "$settings")" = "$identity_before" ] \
        && [ "$(cat "$settings")" = "$content_before" ] \
        && [ "$(count_tokenless_entries "$settings")" = "3" ]; then
        pass "uninstall refuses a rewrite that cannot preserve owner/group"
    else
        fail "uninstall did not refuse the un-preserveable owner/group (rc=$uninstall_rc): $uninstall_out"
    fi

    leftovers="$(find "$HOME/.codebuddy" -maxdepth 1 -name '*.tmp' -print -quit 2>/dev/null)"
    if [ -z "$leftovers" ]; then
        pass "a refused rewrite leaves no staged temp file behind"
    else
        fail "refused rewrite left a temp file: $leftovers"
    fi
else
    skip "cross-owner rewrite refusal needs a secondary gid plus an unprivileged user namespace (unshare --user)"
fi

# --- Test 5e: a staged temp file swapped under the rewrite is refused --------
# Both scripts stage the replacement with tempfile.mkstemp inside
# ~/.codebuddy, a directory owned by the account being configured. When the
# installer runs privileged for another account, that directory's owner can
# unlink the staged temp file and drop a symlink in its place; a chmod, chown
# or stat that re-resolves the path then follows the link, so a root install
# would re-mode and re-own an arbitrary file on the attacker's behalf. The
# scripts must keep using the descriptor mkstemp handed back and refuse the
# replace when the directory entry is no longer the inode they staged.
#
# The swap is injected deterministically through sitecustomize.py, which
# CPython imports during startup: the wrapper returns the real (fd, path)
# pair from mkstemp -- the descriptor still points at the staged inode, as it
# would mid-race -- after replacing the directory entry with a symlink to a
# canary file whose mode differs from settings.json's.
export HOME="$SANDBOX/home-swap"
mkdir -p "$HOME/.codebuddy" "$SANDBOX/swap-inject"
swap_settings="$HOME/.codebuddy/settings.json"
swap_canary="$SANDBOX/swap-canary.json"
echo '{"canary": "unrelated file"}' > "$swap_canary"
chmod 0755 "$swap_canary"
echo '{"model": "default-model"}' > "$swap_settings"
chmod 0600 "$swap_settings"

cat > "$SANDBOX/swap-inject/sitecustomize.py" <<'PYEOF'
import os
import tempfile

_real_mkstemp = tempfile.mkstemp
_CANARY = os.environ["TOKENLESS_TEST_SWAP_TARGET"]


def _mkstemp(*args, **kwargs):
    fd, path = _real_mkstemp(*args, **kwargs)
    # Stand in for the home owner winning the race: the staged entry is gone
    # and a symlink to an unrelated file sits at the same name. The caller
    # keeps the original descriptor, exactly as it would in a live race.
    os.unlink(path)
    os.symlink(_CANARY, path)
    return fd, path


tempfile.mkstemp = _mkstemp
PYEOF

run_swapped() {
    env PYTHONPATH="$SANDBOX/swap-inject" TOKENLESS_TEST_SWAP_TARGET="$swap_canary" \
        HOME="$HOME" ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        bash "$ADAPTER_DIR/workbuddy/scripts/$1" 2>&1
}

canary_before="$(stat_identity "$swap_canary")"
settings_before="$(stat_identity "$swap_settings")"
settings_content_before="$(cat "$swap_settings")"

swap_out="$(run_swapped install.sh)"
swap_rc=$?
if [ "$swap_rc" -ne 0 ] \
    && printf '%s' "$swap_out" | grep -qi "replaced" \
    && [ "$(stat_identity "$swap_canary")" = "$canary_before" ] \
    && [ "$(stat_identity "$swap_settings")" = "$settings_before" ] \
    && [ "$(cat "$swap_settings")" = "$settings_content_before" ] \
    && [ ! -L "$swap_settings" ] \
    && [ "$(count_tokenless_entries "$swap_settings")" = "0" ]; then
    pass "install refuses a staged temp file swapped for a symlink"
else
    fail "install followed the swapped temp path (rc=$swap_rc): $swap_out"
fi

# uninstall: a real install first (no injection), then the same swap.
ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
    HOME="$HOME" bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" >/dev/null 2>&1
canary_before="$(stat_identity "$swap_canary")"
settings_before="$(stat_identity "$swap_settings")"
settings_content_before="$(cat "$swap_settings")"
swap_out="$(run_swapped uninstall.sh)"
swap_rc=$?
if [ "$swap_rc" -ne 0 ] \
    && printf '%s' "$swap_out" | grep -qi "replaced" \
    && [ "$(stat_identity "$swap_canary")" = "$canary_before" ] \
    && [ "$(stat_identity "$swap_settings")" = "$settings_before" ] \
    && [ "$(cat "$swap_settings")" = "$settings_content_before" ] \
    && [ ! -L "$swap_settings" ] \
    && [ "$(count_tokenless_entries "$swap_settings")" = "3" ]; then
    pass "uninstall refuses a staged temp file swapped for a symlink"
else
    fail "uninstall followed the swapped temp path (rc=$swap_rc): $swap_out"
fi

# --- Test 5f: a symlinked settings.json keeps its link and its target --------
# A dotfiles-managed setup symlinks ~/.codebuddy/settings.json at a copy kept in
# a synced repository. os.replace rewrites the directory entry, so replacing the
# link would leave the user with a regular file, a success message, and a
# dotfiles target that never gained the hooks -- silently dropping the linkage
# the user manages the file through. Both scripts must resolve the link and
# rewrite the target instead, keeping the link, the target's mode and the
# target's owner. A link that cannot be followed (dangling, or not a regular
# file) must be refused with a diagnostic rather than replaced or created.
export HOME="$SANDBOX/home-symlink"
DOTFILES="$SANDBOX/dotfiles"
mkdir -p "$HOME/.codebuddy" "$DOTFILES"
link_settings="$HOME/.codebuddy/settings.json"
link_target="$DOTFILES/settings.json"
echo '{"model": "default-model"}' > "$link_target"
chmod 0600 "$link_target"
ln -s "$link_target" "$link_settings"
link_owner_before="$(stat -c '%u:%g' "$link_target" 2>/dev/null || stat -f '%u:%g' "$link_target")"

(
    umask 022
    ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" >"$SANDBOX/out5f" 2>&1
)
install_rc=$?
if [ "$install_rc" -eq 0 ] && [ -L "$link_settings" ] \
    && [ "$(readlink "$link_settings")" = "$link_target" ] \
    && [ "$(count_tokenless_entries "$link_target")" = "3" ]; then
    pass "install rewrites the symlink target and keeps the link"
else
    fail "install did not write through the symlink (rc=$install_rc): $(cat "$SANDBOX/out5f")"
fi

mode="$(stat -c '%a' "$link_target" 2>/dev/null || stat -f '%Lp' "$link_target")"
owner_after="$(stat -c '%u:%g' "$link_target" 2>/dev/null || stat -f '%u:%g' "$link_target")"
if [ "$mode" = "600" ] && [ "$owner_after" = "$link_owner_before" ]; then
    pass "install through a symlink preserves the target's mode and owner"
else
    fail "install through a symlink left the target mode $mode owner $owner_after"
fi

(
    umask 022
    ANOLISA_TARGET=workbuddy \
        bash "$ADAPTER_DIR/workbuddy/scripts/uninstall.sh" >"$SANDBOX/out5f-u" 2>&1
)
uninstall_rc=$?
mode="$(stat -c '%a' "$link_target" 2>/dev/null || stat -f '%Lp' "$link_target")"
if [ "$uninstall_rc" -eq 0 ] && [ -L "$link_settings" ] \
    && [ "$(readlink "$link_settings")" = "$link_target" ] \
    && [ "$(count_tokenless_entries "$link_target")" = "0" ] \
    && grep -qF '"model"' "$link_target" && [ "$mode" = "600" ]; then
    pass "uninstall rewrites the symlink target and keeps the link"
else
    fail "uninstall did not write through the symlink (rc=$uninstall_rc): $(cat "$SANDBOX/out5f-u")"
fi

# A dangling link has nothing to merge into, and silently creating the target
# would drop a config wherever the stale link happens to point.
export HOME="$SANDBOX/home-symlink-dangling"
mkdir -p "$HOME/.codebuddy"
dangling_settings="$HOME/.codebuddy/settings.json"
dangling_target="$SANDBOX/dotfiles/missing-settings.json"
ln -s "$dangling_target" "$dangling_settings"
dangling_out="$(ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
    bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" 2>&1)"
dangling_rc=$?
if [ "$dangling_rc" -ne 0 ] && printf '%s' "$dangling_out" | grep -qi "symlink" \
    && [ -L "$dangling_settings" ] && [ ! -e "$dangling_target" ]; then
    pass "install refuses a dangling settings.json symlink without creating the target"
else
    fail "install did not refuse the dangling symlink (rc=$dangling_rc): $dangling_out"
fi
if ANOLISA_TARGET=workbuddy bash "$ADAPTER_DIR/workbuddy/scripts/uninstall.sh" >/dev/null 2>&1 \
    && [ -L "$dangling_settings" ] && [ ! -e "$dangling_target" ]; then
    pass "uninstall no-ops on a dangling settings.json symlink"
else
    fail "uninstall did not no-op on the dangling symlink"
fi

# --- Test 5g: a symlink may not aim the rewrite at another account's file ----
# resolve_target() follows the link, so without a location rule the account
# being configured decides where a *privileged* install writes: the ownership
# guard only proves the target's uid/gid are preserved, not that the target
# belongs to that account. Both scripts therefore require the resolved target
# to be owned by the same uid as the link, and refuse otherwise. A same-user
# run always satisfies this, so dotfiles setups are unaffected.
#
# The foreign-owned target is a root-owned system file. The guard runs before
# anything is read or staged, so the file only has to exist, be regular and be
# owned by another uid -- it never needs to be valid JSON, and it is never
# opened for writing. Skipped when the runner is that uid, because a real-root
# run would have nothing to prove and could really clobber the file.
foreign_target=""
for candidate in /etc/passwd /etc/hosts /etc/profile; do
    if [ -f "$candidate" ] && [ -r "$candidate" ]; then
        candidate_uid="$(stat -c '%u' "$candidate" 2>/dev/null || stat -f '%u' "$candidate")"
        if [ "$candidate_uid" != "$(id -u)" ]; then foreign_target="$candidate"; break; fi
    fi
done
if [ -n "$foreign_target" ]; then
    export HOME="$SANDBOX/home-symlink-foreign"
    mkdir -p "$HOME/.codebuddy"
    foreign_settings="$HOME/.codebuddy/settings.json"
    ln -s "$foreign_target" "$foreign_settings"
    foreign_before="$(cksum "$foreign_target")"

    foreign_out="$(ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" 2>&1)"
    foreign_rc=$?
    if [ "$foreign_rc" -ne 0 ] && printf '%s' "$foreign_out" | grep -qi "owned by uid" \
        && [ -L "$foreign_settings" ] && [ "$(cksum "$foreign_target")" = "$foreign_before" ]; then
        pass "install refuses a symlink whose target belongs to another account"
    else
        fail "install followed a symlink to a foreign-owned file (rc=$foreign_rc): $foreign_out"
    fi

    foreign_out="$(ANOLISA_TARGET=workbuddy \
        bash "$ADAPTER_DIR/workbuddy/scripts/uninstall.sh" 2>&1)"
    foreign_rc=$?
    if [ "$foreign_rc" -ne 0 ] && printf '%s' "$foreign_out" | grep -qi "owned by uid" \
        && [ -L "$foreign_settings" ] && [ "$(cksum "$foreign_target")" = "$foreign_before" ]; then
        pass "uninstall refuses a symlink whose target belongs to another account"
    else
        fail "uninstall followed a symlink to a foreign-owned file (rc=$foreign_rc): $foreign_out"
    fi
else
    skip "cross-account symlink refusal needs a readable regular file owned by another uid"
fi

# --- Test 6: uninstall removes only tokenless entries -----------------------
export HOME="$SANDBOX/home-wb"
if ANOLISA_TARGET=workbuddy bash "$ADAPTER_DIR/workbuddy/scripts/uninstall.sh" >"$SANDBOX/out6" 2>&1; then
    entries="$(count_tokenless_entries "$SETTINGS_JSON")"
    if [ "$entries" = "0" ] && json_valid "$SETTINGS_JSON" \
        && grep -qF "lint.py" "$SETTINGS_JSON" && grep -qF "user-stop-hook" "$SETTINGS_JSON" \
        && grep -qF '"model"' "$SETTINGS_JSON"; then
        pass "uninstall removes tokenless entries, keeps user settings/hooks"
    else
        fail "uninstall left wrong state (entries=$entries)"
    fi
else
    fail "uninstall exited non-zero: $(cat "$SANDBOX/out6")"
fi

# --- Test 7: uninstall is idempotent ----------------------------------------
if ANOLISA_TARGET=workbuddy bash "$ADAPTER_DIR/workbuddy/scripts/uninstall.sh" >/dev/null 2>&1; then
    pass "uninstall idempotent"
else
    fail "second uninstall exited non-zero"
fi

# --- Test 8: invalid existing settings.json is never clobbered ---------------
export HOME="$SANDBOX/home-bad"
mkdir -p "$HOME/.codebuddy"
echo '{ not json' > "$HOME/.codebuddy/settings.json"
if ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
    bash "$ADAPTER_DIR/workbuddy/scripts/install.sh" >/dev/null 2>&1; then
    fail "install accepted an invalid settings.json"
else
    if grep -qF '{ not json' "$HOME/.codebuddy/settings.json"; then
        pass "install refuses invalid settings.json without clobbering it"
    else
        fail "invalid settings.json was modified"
    fi
fi

# --- Test 9: detect.sh tri-state --------------------------------------------
export HOME="$SANDBOX/home-detect"
mkdir -p "$HOME"
ANOLISA_TARGET=workbuddy ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
    bash "$ADAPTER_DIR/workbuddy/scripts/detect.sh" >/dev/null 2>&1
detect_rc=$?
if [ "$detect_rc" -eq 2 ]; then
    pass "detect.sh exits 2 (missing prereqs) without WorkBuddy"
else
    fail "detect.sh unexpected exit code: $detect_rc"
fi

# --- Test 10: no stray temp files are left behind -----------------------------
leftovers="$(find "$SANDBOX/home-perms/.codebuddy" "$SANDBOX/home-perms-fresh/.codebuddy" \
    "$SANDBOX/home-ownership/.codebuddy" "$SANDBOX/home-swap/.codebuddy" \
    "$SANDBOX/home-symlink/.codebuddy" "$SANDBOX/dotfiles" \
    "$SANDBOX/home-symlink-foreign/.codebuddy" \
    -maxdepth 1 -name '*.tmp' -print -quit 2>/dev/null)"
if [ -z "$leftovers" ]; then
    pass "no temp files left behind in .codebuddy"
else
    fail "temp file left behind: $leftovers"
fi

echo ""
if [ "$SKIP" -gt 0 ]; then
    echo "Results: $PASS passed, $FAIL failed, $SKIP skipped ($SKIP_REASON)"
else
    echo "Results: $PASS passed, $FAIL failed"
fi
[ "$FAIL" -eq 0 ]
