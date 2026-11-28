#!/usr/bin/env bash
# ws-ckpt end-to-end integration test
#
# Requires: root, Btrfs and OverlayFS support, btrfs-progs, jq, rsync, util-linux
# Usage:    sudo bash tests/integration/e2e.sh
#
# Creates a temporary loop-btrfs filesystem, starts the daemon, exercises every
# CLI subcommand, and tears everything down.  Exit code 0 = all passed.

set -euo pipefail

if [ "$#" -ne 0 ]; then
    echo "Usage: bash tests/integration/e2e.sh" >&2
    exit 2
fi

# Pass the fixture body on a separate file descriptor so it only runs
# after unshare succeeds and test commands retain their normal stdin.
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec unshare --mount --propagation private -- \
    bash /proc/self/fd/3 "$SCRIPT_DIR" 3<<'WS_CKPT_E2E_FIXTURE'
set -euo pipefail
exec 3<&-

# ── paths ─────────────────────────────────────────────────────────────────────

SCRIPT_DIR="$1"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
CARGO_ROOT="$PROJECT_ROOT/src"

TMPBASE="$(mktemp -d /tmp/ws-ckpt-e2e.XXXXXX)"
IMG="$TMPBASE/btrfs.img"
MNT="$TMPBASE/mnt"
SOCKET="$TMPBASE/ws-ckpt.sock"
WORKSPACE="$TMPBASE/workspace"
DAEMON_PID=""
RECOVER_PID=""
LEGACY_RECOVER_PID=""
LEGACY_BIN="${WS_CKPT_E2E_LEGACY_BIN:-}"
LOOP_DEV=""
STATE_DIR="/var/lib/ws-ckpt"
CONFIG_DIR="/etc/ws-ckpt"

PASS=0
FAIL=0

# ── helpers ───────────────────────────────────────────────────────────────────

cleanup() {
    local failed=0 pid
    echo ""
    echo "=== Cleanup ==="
    for pid in "$RECOVER_PID" "$LEGACY_RECOVER_PID" "$DAEMON_PID"; do
        if [ -n "$pid" ]; then
            kill "$pid" 2>/dev/null || true
            wait "$pid" 2>/dev/null || true
        fi
    done
    while mountpoint -q "$MNT"; do
        if ! umount "$MNT"; then
            echo "Could not unmount $MNT" >&2
            failed=1
            break
        fi
    done
    if [ "$failed" -eq 0 ] && [ -n "$LOOP_DEV" ] && ! losetup -d "$LOOP_DEV"; then
        echo "Could not detach $LOOP_DEV" >&2
        failed=1
    fi
    if [ "$failed" -ne 0 ]; then
        echo "Cleanup failed. Fixture files retained for inspection: $TMPBASE" >&2
        return 1
    fi
    rm -rf -- "$TMPBASE" || return 1
    echo "Cleaned up $TMPBASE"
}

isolate_directory() {
    local active="$1" layer="$2" parent
    parent="${active%/*}"
    mkdir -p "$layer/${active##*/}"
    # Supply a mountpoint in this namespace even if ws-ckpt is absent from
    # the host. Other entries remain visible through the read-only overlay.
    mount -t overlay -o "lowerdir=$layer:$parent" overlay "$parent"
    mount --bind "$layer/${active##*/}" "$active"
}

trap 'cleanup || exit 1' EXIT

assert_ok() {
    local desc="$1"; shift
    if "$@" >/dev/null 2>&1; then
        echo "  PASS  $desc"
        PASS=$((PASS + 1))
    else
        echo "  FAIL  $desc (exit $?)"
        FAIL=$((FAIL + 1))
    fi
}

assert_fail() {
    local desc="$1"; shift
    if "$@" >/dev/null 2>&1; then
        echo "  FAIL  $desc (expected failure, got success)"
        FAIL=$((FAIL + 1))
    else
        echo "  PASS  $desc"
        PASS=$((PASS + 1))
    fi
}

assert_output_contains() {
    local desc="$1"; shift
    local pattern="$1"; shift
    local output
    output=$("$@" 2>&1) || true
    if echo "$output" | grep -qi "$pattern"; then
        echo "  PASS  $desc"
        PASS=$((PASS + 1))
    else
        echo "  FAIL  $desc (output missing '$pattern')"
        FAIL=$((FAIL + 1))
    fi
}

# ── build ─────────────────────────────────────────────────────────────────────

# WS_CKPT_E2E_BIN lets local reruns skip the cargo build by pointing at an
# already-built binary (it must contain the changes under test).
if [ -n "${WS_CKPT_E2E_BIN:-}" ]; then
    BIN="${WS_CKPT_E2E_BIN%/}"
    echo "=== Using prebuilt binary: $BIN ==="
else
    echo "=== Building ws-ckpt ==="
    cd "$CARGO_ROOT"
    cargo build --release --workspace
    BIN="$CARGO_ROOT/target/release/ws-ckpt"
fi
[ -x "$BIN" ] || { echo "FATAL: binary not found at $BIN"; exit 1; }
if [ -n "$LEGACY_BIN" ] && [ ! -x "$LEGACY_BIN" ]; then
    echo "FATAL: legacy CLI not found at $LEGACY_BIN" >&2
    exit 1
fi

# Use only the fixture mount and a one-second scheduler tick, regardless of
# local daemon configuration. Enable retention on B only, once A is isolated.
isolate_directory "$STATE_DIR" "$TMPBASE/var-lib"
isolate_directory "$CONFIG_DIR" "$TMPBASE/etc"
cat >"$CONFIG_DIR/config.toml" <<EOF
auto_cleanup = false
auto_cleanup_interval_secs = 1

[backend]
type = "btrfs-base"

[backend.btrfs-base]
btrfs_mount = "$MNT"
EOF

# ── setup btrfs loop ──────────────────────────────────────────────────────────

echo "=== Setting up btrfs loop device ==="
dd if=/dev/zero of="$IMG" bs=1M count=256 status=none
LOOP_DEV=$(losetup --find --show "$IMG")
mkfs.btrfs -f "$LOOP_DEV" >/dev/null 2>&1
mkdir -p "$MNT" "$WORKSPACE"
mount "$LOOP_DEV" "$MNT"
echo "Loop device $LOOP_DEV mounted on $MNT"

# ── start daemon ──────────────────────────────────────────────────────────────

echo "=== Starting daemon ==="
start_daemon() {
    rm -f "$SOCKET"
    "$BIN" daemon --mount-path "$MNT" --socket "$SOCKET" >"$TMPBASE/daemon.log" 2>&1 &
    DAEMON_PID=$!
    for _ in $(seq 1 30); do
        if [ -S "$SOCKET" ]; then
            echo "Daemon started (PID $DAEMON_PID)"
            return
        fi
        kill -0 "$DAEMON_PID" 2>/dev/null || break
        sleep 0.2
    done
    echo "FATAL: daemon socket not ready"
    tail -50 "$TMPBASE/daemon.log"
    exit 1
}

stop_daemon() {
    kill "$DAEMON_PID"
    wait "$DAEMON_PID"
    DAEMON_PID=""
}

start_daemon

# ── set WS_CKPT env for CLI ──────────────────────────────────────────────────

export WS_CKPT_SOCKET="$SOCKET"

# ── populate workspace ────────────────────────────────────────────────────────

echo "hello world" > "$WORKSPACE/file1.txt"
mkdir -p "$WORKSPACE/subdir"
echo "nested" > "$WORKSPACE/subdir/file2.txt"

# ── tests ─────────────────────────────────────────────────────────────────────

echo ""
echo "=== CLI Tests ==="

# status
assert_ok "status" "$BIN" status

# init
assert_ok "init workspace" "$BIN" init -w "$WORKSPACE"

# checkpoint
assert_ok "create checkpoint snap1" "$BIN" checkpoint -w "$WORKSPACE" -i snap1 -m "first snapshot"

# list
assert_ok "list snapshots" "$BIN" list -w "$WORKSPACE"
assert_output_contains "list shows snap1" "snap1" "$BIN" list -w "$WORKSPACE"

# modify workspace and create second checkpoint
echo "modified" >> "$WORKSPACE/file1.txt"
assert_ok "create checkpoint snap2" "$BIN" checkpoint -w "$WORKSPACE" -i snap2 -m "after modification"

# diff
assert_ok "diff snap1 snap2" "$BIN" diff -w "$WORKSPACE" --from snap1 --to snap2

# rollback
assert_ok "rollback to snap1" "$BIN" rollback -w "$WORKSPACE" -s snap1
CONTENT=$(cat "$WORKSPACE/file1.txt")
if [ "$CONTENT" = "hello world" ]; then
    echo "  PASS  rollback restored file content"
    PASS=$((PASS + 1))
else
    echo "  FAIL  rollback content mismatch: got '$CONTENT'"
    FAIL=$((FAIL + 1))
fi

# delete
assert_ok "delete snap2" "$BIN" delete -s snap2 -w "$WORKSPACE" --force

# list after delete
assert_output_contains "list after delete shows snap1" "snap1" "$BIN" list -w "$WORKSPACE"

# config view
assert_ok "config view" "$BIN" config -w "$WORKSPACE"

# cleanup
assert_ok "cleanup" "$BIN" cleanup -w "$WORKSPACE"

# Error targets stay inside the fixture because checkpoint can auto-initialize.
INVALID_WORKSPACE="$TMPBASE/not-a-workspace"
touch "$INVALID_WORKSPACE"
assert_fail "init nonexistent" "$BIN" init -w "$TMPBASE/not-created"
assert_fail "checkpoint refuses a regular file" "$BIN" checkpoint -w "$INVALID_WORKSPACE" -i bad
assert_ok "invalid checkpoint target remains a regular file" test -f "$INVALID_WORKSPACE"

# The final space is part of the workspace identity.
SPACED_WORKSPACE="$WORKSPACE "
mkdir "$SPACED_WORKSPACE"
echo "distinct workspace" >"$SPACED_WORKSPACE/payload"
assert_ok "delete scope: init workspace with trailing space" "$BIN" init -w "$SPACED_WORKSPACE"
assert_ok "delete scope: checkpoint plain path" "$BIN" checkpoint -w "$WORKSPACE" -i shared-id
assert_ok "delete scope: checkpoint path with trailing space" "$BIN" checkpoint -w "$SPACED_WORKSPACE" -i shared-id
assert_ok "delete scope: delete from path with trailing space" "$BIN" delete -s shared-id -w "$SPACED_WORKSPACE" --force
assert_output_contains "delete scope: plain path retains its snapshot" "shared-id" "$BIN" list -w "$WORKSPACE"
assert_ok "delete scope: recreate snapshot at path with trailing space" "$BIN" checkpoint -w "$SPACED_WORKSPACE" -i shared-id
assert_ok "delete scope: delete from plain path" "$BIN" delete -s shared-id -w "$WORKSPACE" --force
assert_output_contains "delete scope: path with trailing space retains its snapshot" "shared-id" \
    "$BIN" list -w "$SPACED_WORKSPACE"
assert_ok "delete scope: recover workspace with trailing space" "$BIN" recover -w "$SPACED_WORKSPACE" --force

# ── detached registration (issue #3059 regression) ────────────────────────────
# The workspace symlink is externally deleted and the path recreated as a
# plain directory. Every path-addressed operation must fail loudly (pointing
# at recover) instead of snapshotting the stale subvolume, and the user's
# replacement directory must stay untouched.

DETACHED="$TMPBASE/detached-ws"
mkdir -p "$DETACHED"
echo "seed" > "$DETACHED/seed.txt"
assert_ok "detached: init workspace" "$BIN" init -w "$DETACHED"
assert_ok "detached: pre-detach checkpoint" "$BIN" checkpoint -w "$DETACHED" -i pre-detach

# External removal of the symlink + plain-directory replacement.
rm -rf "$DETACHED"
mkdir -p "$DETACHED"
echo "user-data" > "$DETACHED/f.txt"

assert_fail "detached: checkpoint refuses" "$BIN" checkpoint -w "$DETACHED" -i post-detach
assert_output_contains "detached: checkpoint error points at recover" "ws-ckpt recover" \
    "$BIN" checkpoint -w "$DETACHED" -i post-detach
assert_fail "detached: rollback refuses" "$BIN" rollback -w "$DETACHED" -s pre-detach
assert_fail "detached: list refuses" "$BIN" list -w "$DETACHED"

DETACHED_CONTENT=$(cat "$DETACHED/f.txt")
if [ "$DETACHED_CONTENT" = "user-data" ]; then
    echo "  PASS  detached: refused ops leave user directory untouched"
    PASS=$((PASS + 1))
else
    echo "  FAIL  detached: user directory changed: '$DETACHED_CONTENT'"
    FAIL=$((FAIL + 1))
fi

# ── recover -w on detached registration (issue #3059 review follow-up) ────────
# The CLI gathers confirm metadata from status before sending Recover; the
# single-workspace status form now refuses detached registrations, so using
# it here would abort the flow and make the suggested remediation
# ("ws-ckpt recover -w <path>") impossible to run. Recover must still repair
# a registration whose symlink was deleted without replacement.

MISSING_WS="$TMPBASE/missing-ws"
mkdir -p "$MISSING_WS"
echo "seed" > "$MISSING_WS/seed.txt"
assert_ok "recover -w: init workspace" "$BIN" init -w "$MISSING_WS"
rm "$MISSING_WS"  # symlink deleted externally, no replacement directory
assert_ok "recover -w repairs deleted-symlink registration" "$BIN" recover -w "$MISSING_WS" --force
MISSING_CONTENT=$(cat "$MISSING_WS/seed.txt" 2>/dev/null || true)
if [ "$MISSING_CONTENT" = "seed" ] && [ ! -L "$MISSING_WS" ]; then
    echo "  PASS  recover -w restored subvolume contents at the path"
    PASS=$((PASS + 1))
else
    echo "  FAIL  recover -w content mismatch: '$MISSING_CONTENT'"
    FAIL=$((FAIL + 1))
fi

# ── recover -w by workspace ID shows the real snapshot count ──────────────────
# The confirm prompt's snapshot count is filtered from the global status
# report; the filter must match the ws_id form too, not only the path form.
# A count of 0 would understate what the user is about to confirm deleting.

BYID_WS="$TMPBASE/byid-ws"
mkdir -p "$BYID_WS"
echo "seed" > "$BYID_WS/seed.txt"
assert_ok "recover by id: init workspace" "$BIN" init -w "$BYID_WS"
assert_ok "recover by id: checkpoint one" "$BIN" checkpoint -w "$BYID_WS" -i byid-snap1
assert_ok "recover by id: checkpoint two" "$BIN" checkpoint -w "$BYID_WS" -i byid-snap2
BYID_WS_ID=$("$BIN" status | grep "$BYID_WS" | awk '{print $1}')
BYID_OUTPUT=$(echo y | "$BIN" recover -w "$BYID_WS_ID" 2>&1)
if echo "$BYID_OUTPUT" | grep -q "2 snapshots"; then
    echo "  PASS  recover by id: confirm prompt shows real snapshot count"
    PASS=$((PASS + 1))
else
    echo "  FAIL  recover by id: prompt snapshot count wrong in: $BYID_OUTPUT"
    FAIL=$((FAIL + 1))
fi
BYID_CONTENT=$(cat "$BYID_WS/seed.txt" 2>/dev/null || true)
if [ "$BYID_CONTENT" = "seed" ] && [ ! -L "$BYID_WS" ]; then
    echo "  PASS  recover by id: workspace restored to plain directory"
    PASS=$((PASS + 1))
else
    echo "  FAIL  recover by id: workspace not recovered: '$BYID_CONTENT'"
    FAIL=$((FAIL + 1))
fi

# ── recover --all exit code (issue #3059 follow-up, links #3069) ──────────────
# One healthy workspace ($WORKSPACE) plus one detached registration
# ($DETACHED): the batch must exit non-zero and report the failure instead
# of printing "All workspaces recovered." while the detached workspace was
# never actually repaired.

# NOTE: order matters — the output assertion must run first: each invocation
# recovers the healthy workspace, so a second run would see 1/1 instead of 1/2.
assert_output_contains "recover --all reports failed count" "Recover failed for 1/2" \
    "$BIN" recover --all --force
assert_fail "recover --all nonzero when a workspace fails" "$BIN" recover --all --force
# The healthy workspace was still recovered by the batch: plain directory again.
if [ -d "$WORKSPACE" ] && [ ! -L "$WORKSPACE" ]; then
    echo "  PASS  recover --all still recovers healthy workspaces"
    PASS=$((PASS + 1))
else
    echo "  FAIL  recover --all left healthy workspace as symlink"
    FAIL=$((FAIL + 1))
fi


# A damaged active index must stay isolated across a checkpoint and restart.
echo ""
echo "=== Workspace index recovery isolation ==="
A="$TMPBASE/workspace-a"
B="$TMPBASE/workspace-b"
mkdir -p "$A" "$B"
echo "A snapshot" >"$A/payload"
echo "B snapshot" >"$B/payload"
assert_ok "isolation: init A" "$BIN" init -w "$A"
assert_ok "isolation: init B" "$BIN" init -w "$B"
assert_ok "isolation: checkpoint A" "$BIN" checkpoint -w "$A" -i a-original
assert_ok "isolation: checkpoint B" "$BIN" checkpoint -w "$B" -i b-original
echo "A live" >"$A/payload"
cp "$A/payload" "$TMPBASE/a-live"

start_recovery_at_prompt() {
    local binary="$1" log="$2"
    local -n pid="$3" input="$4"
    mkfifo "$log.input"
    exec {input}<>"$log.input"
    "$binary" recover --all <&"$input" >"$log" 2>&1 &
    pid=$!
    for _ in $(seq 1 50); do
        if grep -q 'Proceed?' "$log"; then
            return 0
        fi
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.2
    done
    echo "FATAL: batch recovery did not reach confirmation"
    cat "$log"
    exit 1
}

# Keep both client generations at the prompt across the daemon restart.
# Set WS_CKPT_E2E_LEGACY_BIN to a CLI that sends separate RecoverConfirmed requests.
start_recovery_at_prompt "$BIN" "$TMPBASE/recover.log" RECOVER_PID CONFIRM_FD
if [ -n "$LEGACY_BIN" ]; then
    start_recovery_at_prompt "$LEGACY_BIN" "$TMPBASE/legacy-recover.log" LEGACY_RECOVER_PID LEGACY_CONFIRM_FD
fi

stop_daemon
MANIFEST="$STATE_DIR/state.json"
A_ID=$(jq -er --arg path "$A" '.workspaces[] | select(.workspace_path == $path) | .ws_id' "$MANIFEST")
B_ID=$(jq -er --arg path "$B" '.workspaces[] | select(.workspace_path == $path) | .ws_id' "$MANIFEST")
A_INDEX="$STATE_DIR/indexes/$A_ID/index.json"
SNAPSHOTS_ROOT=$(jq -er '.paths.snapshots_root' "$MANIFEST")
A_SNAPSHOT="$SNAPSHOTS_ROOT/$A_ID/a-original"
B_SNAPSHOT="$SNAPSHOTS_ROOT/$B_ID/b-original"
cp "$A_SNAPSHOT/payload" "$TMPBASE/a-snapshot"
cp "$A_INDEX" "$TMPBASE/a-index.valid"
printf '%s' '{broken' >"$TMPBASE/a-index.broken"
cp "$TMPBASE/a-index.broken" "$A_INDEX"
jq -e --arg id "$A_ID" '.workspaces[] | select(.ws_id == $id)' "$MANIFEST" >"$TMPBASE/a-registration.json"

start_daemon
printf 'y\n' >&"$CONFIRM_FD"
exec {CONFIRM_FD}>&-
assert_fail "isolation: batch confirmed after daemon restart is refused" wait "$RECOVER_PID"
RECOVER_PID=""
assert_ok "isolation: batch is refused because an index is unavailable" \
    grep -q 'Batch recovery refused.*index is unavailable' "$TMPBASE/recover.log"
if [ -n "$LEGACY_BIN" ]; then
    printf 'y\n' >&"$LEGACY_CONFIRM_FD"
    exec {LEGACY_CONFIRM_FD}>&-
    assert_fail "isolation: legacy batch confirmation fails after restart" wait "$LEGACY_RECOVER_PID"
    LEGACY_RECOVER_PID=""
    assert_ok "isolation: legacy CLI is told to preview again for B" \
        grep -F "[ConfirmationRequired] recovering $B:" "$TMPBASE/legacy-recover.log"
    assert_fail "isolation: legacy batch recovered no workspace" \
        grep -F "Workspace recovered:" "$TMPBASE/legacy-recover.log"
fi
assert_ok "isolation: the rejected batch preserved B's original subvolume" \
    btrfs subvolume show "$B_SNAPSHOT"

"$BIN" status -w "$A" --format json >"$TMPBASE/a-status.json"
assert_ok "isolation: status explains A and leaves its snapshot count unknown" \
    jq -e --arg id "$A_ID" --arg path "$A" \
    '(.workspaces == []) and (.unavailable_workspaces | length == 1) and
     (.unavailable_workspaces[0] | .ws_id == $id and .path == $path and
         (.reason | contains("parse snapshot index")) and (has("snapshot_count") | not))' \
    "$TMPBASE/a-status.json"
assert_fail "isolation: checkpoint on A refused" "$BIN" checkpoint -w "$A" -i refused
assert_fail "isolation: cleanup on A refused" "$BIN" cleanup -w "$A"
assert_fail "isolation: recover on A refused" "$BIN" recover -w "$A" --force
assert_fail "isolation: recover --all refused before touching B" "$BIN" recover --all --force
assert_output_contains "isolation: scoped list shows B's original snapshot" "b-original" "$BIN" list -w "$B"
assert_ok "isolation: checkpoint B while A is unavailable" "$BIN" checkpoint -w "$B" -i b-second
jq -e --arg id "$A_ID" '.workspaces[] | select(.ws_id == $id)' "$MANIFEST" >"$TMPBASE/a-registration.saved.json"
assert_ok "isolation: B's checkpoint preserved A's registration" cmp "$TMPBASE/a-registration.json" "$TMPBASE/a-registration.saved.json"

assert_ok "isolation: enable age-based retention on B" \
    "$BIN" config -w "$B" --enable-auto-cleanup --auto-cleanup-keep 3s
for _ in $(seq 1 60); do
    if [ ! -e "$B_SNAPSHOT" ] && grep -q "auto-cleanup: removed .* snapshots from $B_ID" "$TMPBASE/daemon.log"; then
        break
    fi
    sleep 0.25
done
assert_ok "isolation: scheduled retention physically deleted B's expired snapshot" test ! -e "$B_SNAPSHOT"
assert_ok "isolation: daemon logged automatic retention for B" \
    grep -q "auto-cleanup: removed .* snapshots from $B_ID" "$TMPBASE/daemon.log"
assert_ok "isolation: expired snapshot is absent from B's index" \
    jq -e '.snapshots | has("b-original") | not' "$STATE_DIR/indexes/$B_ID/index.json"
assert_ok "isolation: disable B retention before the restart checks" \
    "$BIN" config -w "$B" --disable-auto-cleanup
assert_ok "isolation: B can checkpoint after automatic retention" \
    "$BIN" checkpoint -w "$B" -i b-after-retention

stop_daemon
start_daemon
assert_output_contains "isolation: A remains registered and unavailable after restart" "unavailable" \
    "$BIN" status -w "$A_ID"
assert_output_contains "isolation: B's new checkpoint survived restart" "b-after-retention" "$BIN" list -w "$B"
assert_ok "isolation: B can checkpoint after restart" "$BIN" checkpoint -w "$B" -i b-after-restart
jq -e --arg id "$A_ID" '.workspaces[] | select(.ws_id == $id)' "$MANIFEST" >"$TMPBASE/a-registration.restarted.json"
assert_ok "isolation: automatic retention and restart preserved A's registration" \
    cmp "$TMPBASE/a-registration.json" "$TMPBASE/a-registration.restarted.json"
assert_ok "isolation: damaged index bytes preserved" cmp "$TMPBASE/a-index.broken" "$A_INDEX"
assert_ok "isolation: A's live data preserved" cmp "$TMPBASE/a-live" "$A/payload"
assert_ok "isolation: A's original snapshot preserved" cmp "$TMPBASE/a-snapshot" "$A_SNAPSHOT/payload"
if [ -n "$LEGACY_BIN" ]; then
    assert_ok "isolation: legacy CLI can preview and recover healthy B" \
        "$LEGACY_BIN" recover -w "$B" --force
    assert_fail "isolation: legacy single-workspace recovery removed B's symlink" test -L "$B"
    assert_ok "isolation: legacy single-workspace recovery restored B's files" \
        grep -Fx "B snapshot" "$B/payload"
fi

stop_daemon
cp "$TMPBASE/a-index.valid" "$A_INDEX"
start_daemon
assert_output_contains "isolation: A lists its original snapshot after index repair" "a-original" "$BIN" list -w "$A"
assert_ok "isolation: A checkpoints after index repair" "$BIN" checkpoint -w "$A" -i a-restored

stop_daemon
printf '%s' '{broken manifest' >"$MANIFEST"
exit_code=0
timeout 15 "$BIN" daemon --mount-path "$MNT" --socket "$SOCKET" >"$TMPBASE/daemon.log" 2>&1 || exit_code=$?
if [ "$exit_code" -ne 0 ] && [ "$exit_code" -ne 124 ] && grep -q 'refusing fresh backend detection' "$TMPBASE/daemon.log"; then
    echo "  PASS  isolation: damaged global manifest fails startup"
    PASS=$((PASS + 1))
else
    echo "  FAIL  isolation: expected startup to reject damaged global manifest (exit $exit_code)"
    FAIL=$((FAIL + 1))
fi

# ── summary ───────────────────────────────────────────────────────────────────

echo ""
echo "=== Results ==="
echo "  Passed: $PASS"
echo "  Failed: $FAIL"
echo "  Total:  $((PASS + FAIL))"

if [ "$FAIL" -ne 0 ]; then
    echo ""
    echo "=== Daemon log (last 50 lines) ==="
    tail -50 "$TMPBASE/daemon.log" 2>/dev/null || true
    exit 1
fi
WS_CKPT_E2E_FIXTURE
