#!/bin/bash
# Offline argument-shape regression tests for the root test runner
# (tests/run-all-tests.sh), tracked as issue #10472.
#
# Before the fix, malformed invocations fell through to the no-argument
# aggregate run: `--filter` without a value, an empty filter value, an unknown
# option, or a trailing word after a valid filter all started every component
# suite, and `--help` was undocumented and also started the aggregate run.
#
# Each case drives the real launcher inside a sandbox repo skeleton with
# recorder stubs (npm/make/cargo/uv/python3) on PATH, so a failure means the
# case started a component it must not start, and no real component test or
# service is ever executed.
#
# Usage: bash tests/test-run-all-tests.sh
set -u

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LAUNCHER="$ROOT_DIR/tests/run-all-tests.sh"

if [ ! -f "$LAUNCHER" ]; then
    echo "ERROR: root test runner not found: $LAUNCHER" >&2
    exit 1
fi

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT

SANDBOX="$WORK_DIR/repo"
SANDBOX_BIN="$WORK_DIR/bin"
RECORD="$WORK_DIR/record.log"
STDERR_FILE="$WORK_DIR/stderr.txt"

# The launcher derives its repo root from its own location, so copying it into
# the sandbox keeps every component path inside the temporary directory.
mkdir -p "$SANDBOX/tests" \
         "$SANDBOX/deprecated/copilot-shell" \
         "$SANDBOX/src/agent-sec-core" \
         "$SANDBOX/src/agentsight" \
         "$SANDBOX/src/tokenless" \
         "$SANDBOX/src/agent-memory" \
         "$SANDBOX_BIN"
cp "$LAUNCHER" "$SANDBOX/tests/run-all-tests.sh"

# Recorder stubs: each one appends its cwd and argv to $ANOLISA_RUNNER_RECORD
# and exits 0, so both the number and the identity of component invocations
# are observable without running any real toolchain.
for cmd in npm make cargo uv python3; do
    cat > "$SANDBOX_BIN/$cmd" <<'STUB'
#!/bin/bash
printf '%s\n' "cwd=$PWD argv=$0 $*" >> "$ANOLISA_RUNNER_RECORD"
exit 0
STUB
    chmod +x "$SANDBOX_BIN/$cmd"
done

# agent-memory is Linux-only inside the launcher; mirror that here so the
# aggregate expectations stay correct on developer laptops too.
case "$(uname -s)" in
    Linux) MEMORY_LINES=1 ;;
    *) MEMORY_LINES=0 ;;
esac
# Aggregate = npm (shell) + make (sec) + cargo (sight) + make (tokenless)
#             + make (agent-memory, Linux only).
AGGREGATE_LINES=$((4 + MEMORY_LINES))

PASS_COUNT=0
FAIL_COUNT=0
CASE_NAME=""
CASE_OK=1

begin_case() {
    CASE_NAME="$1"
    CASE_OK=1
}

end_case() {
    if [ "$CASE_OK" -eq 1 ]; then
        PASS_COUNT=$((PASS_COUNT + 1))
        echo "ok   - $CASE_NAME"
    else
        FAIL_COUNT=$((FAIL_COUNT + 1))
        echo "FAIL - $CASE_NAME"
    fi
}

assert_eq() {
    if [ "$1" != "$2" ]; then
        CASE_OK=0
        echo "     assert_eq [$3]: expected '$2', got '$1'"
    fi
}

assert_ne() {
    if [ "$1" = "$2" ]; then
        CASE_OK=0
        echo "     assert_ne [$3]: did not expect '$2'"
    fi
}

assert_contains() {
    case "$1" in
        *"$2"*) : ;;
        *)
            CASE_OK=0
            echo "     assert_contains [$3]: missing '$2'"
            ;;
    esac
}

assert_not_contains() {
    case "$1" in
        *"$2"*)
            CASE_OK=0
            echo "     assert_not_contains [$3]: unexpected '$2'"
            ;;
        *) : ;;
    esac
}

record_lines() {
    if [ -f "$RECORD" ]; then
        wc -l < "$RECORD" | tr -d " "
    else
        printf "0"
    fi
}

record_matches() {
    if [ -f "$RECORD" ]; then
        grep -c -- "$1" "$RECORD" || true
    else
        printf "0"
    fi
}

run_launcher() {
    rm -f "$RECORD" "$STDERR_FILE"
    RUN_OUT="$(PATH="$SANDBOX_BIN:$PATH" ANOLISA_RUNNER_RECORD="$RECORD" \
        bash "$SANDBOX/tests/run-all-tests.sh" "$@" 2>"$STDERR_FILE")"
    RUN_CODE=$?
    RUN_ERR=""
    if [ -f "$STDERR_FILE" ]; then
        RUN_ERR="$(cat "$STDERR_FILE")"
    fi
}

# --- malformed invocations must never start a component -------------------

begin_case "--filter without a value errors without starting components"
run_launcher --filter
assert_ne "$RUN_CODE" "0" "exit code"
assert_eq "$(record_lines)" "0" "component invocations"
assert_contains "$RUN_ERR" "--filter" "stderr"
end_case

begin_case "empty filter value errors without starting components"
run_launcher --filter ""
assert_ne "$RUN_CODE" "0" "exit code"
assert_eq "$(record_lines)" "0" "component invocations"
assert_contains "$RUN_ERR" "--filter" "stderr"
end_case

begin_case "trailing word after a valid filter errors without starting components"
run_launcher --filter shell extra
assert_ne "$RUN_CODE" "0" "exit code"
assert_eq "$(record_lines)" "0" "component invocations"
assert_contains "$RUN_ERR" "extra" "stderr"
end_case

begin_case "repeated --filter errors without starting components"
run_launcher --filter shell --filter sec
assert_ne "$RUN_CODE" "0" "exit code"
assert_eq "$(record_lines)" "0" "component invocations"
assert_contains "$RUN_ERR" "--filter" "stderr"
end_case

begin_case "unknown option errors without starting components"
run_launcher --dry-run
assert_ne "$RUN_CODE" "0" "exit code"
assert_eq "$(record_lines)" "0" "component invocations"
assert_contains "$RUN_ERR" "--dry-run" "stderr"
end_case

begin_case "--filter=NAME form errors without starting components"
run_launcher --filter=shell
assert_ne "$RUN_CODE" "0" "exit code"
assert_eq "$(record_lines)" "0" "component invocations"
assert_contains "$RUN_ERR" "--filter=shell" "stderr"
end_case

# --- help must print usage and exit without starting a component ----------

begin_case "--help prints usage without starting components"
run_launcher --help
assert_eq "$RUN_CODE" "0" "exit code"
assert_eq "$(record_lines)" "0" "component invocations"
assert_contains "$RUN_OUT" "Usage:" "stdout"
assert_contains "$RUN_OUT" "--filter" "stdout"
end_case

begin_case "-h prints usage without starting components"
run_launcher -h
assert_eq "$RUN_CODE" "0" "exit code"
assert_eq "$(record_lines)" "0" "component invocations"
assert_contains "$RUN_OUT" "Usage:" "stdout"
end_case

# --- preserved controls ----------------------------------------------------

begin_case "no arguments still runs the aggregate suite"
run_launcher
assert_eq "$RUN_CODE" "0" "exit code"
assert_eq "$(record_lines)" "$AGGREGATE_LINES" "component invocations"
assert_eq "$(record_matches "npm test")" "1" "shell invocations"
assert_eq "$(record_matches "cargo test")" "1" "sight invocations"
assert_eq "$(record_matches "test-python")" "1" "sec invocations"
assert_eq "$(record_matches "make test")" "$((1 + MEMORY_LINES))" "make invocations"
assert_contains "$RUN_OUT" "All tests completed successfully!" "stdout"
end_case

begin_case "--filter shell runs only the shell suite"
run_launcher --filter shell
assert_eq "$RUN_CODE" "0" "exit code"
assert_eq "$(record_lines)" "1" "component invocations"
assert_eq "$(record_matches "npm test")" "1" "shell invocations"
assert_eq "$(record_matches "cargo")" "0" "other components"
end_case

begin_case "--filter mem still runs only the agent-memory suite"
run_launcher --filter mem
assert_eq "$RUN_CODE" "0" "exit code"
if [ "$MEMORY_LINES" -eq 1 ]; then
    assert_eq "$(record_lines)" "1" "component invocations"
    assert_eq "$(record_matches "make test")" "1" "memory invocations"
    assert_eq "$(record_matches "/src/agent-memory")" "1" "memory cwd"
else
    assert_eq "$(record_lines)" "0" "component invocations (skipped off-Linux)"
fi
end_case

begin_case "unknown filter value keeps the existing error"
run_launcher --filter bogus
assert_eq "$RUN_CODE" "1" "exit code"
assert_eq "$(record_lines)" "0" "component invocations"
assert_contains "$RUN_OUT" "Unknown filter: bogus" "stdout"
end_case

echo
echo "passed: $PASS_COUNT  failed: $FAIL_COUNT"
if [ "$FAIL_COUNT" -ne 0 ]; then
    exit 1
fi
exit 0
