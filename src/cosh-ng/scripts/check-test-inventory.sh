#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"

bash tests/test-test-gates.sh
python3 tests/test_check_test_necessity.py

failures=0

fail() {
  echo "violation: $*" >&2
  failures=$((failures + 1))
}

source_count() {
  rg -n '^[[:space:]]*#\[(tokio::)?test[\](]' "$1" -g '*.rs' | wc -l | tr -d ' '
}

test_list() {
  cargo test --locked -p "$1" "${@:2}" -- --list 2>/dev/null |
    sed -n 's/: test$//p' |
    sort
}

check_source_floor() {
  local crate="$1"
  local floor="$2"
  local actual
  actual="$(source_count "crates/$crate")"
  echo "$crate source tests: $actual (floor $floor)"
  if [[ "$actual" -lt "$floor" ]]; then
    fail "$crate source inventory fell below $floor to $actual; audit removals before lowering the floor"
  fi
}

check_overlap_ceiling() {
  local package="$1"
  local binary="$2"
  local ceiling="$3"
  local actual
  actual="$(
    comm -12 \
      <(test_list "$package" --lib) \
      <(test_list "$package" --bin "$binary") |
      wc -l |
      tr -d ' '
  )"
  echo "$package exact lib/bin overlap: $actual (ceiling $ceiling)"
  if [[ "$actual" -gt "$ceiling" ]]; then
    fail "$package exact lib/bin overlap increased"
  fi
}

# These are regression floors, not exact snapshots. Feature branches must not
# update them when adding tests; raise them periodically in a dedicated change.
check_source_floor cosh-types 24
check_source_floor cosh-platform 279
check_source_floor cosh-cli 75
check_source_floor cosh-core 699
check_source_floor cosh-shell 2683

ignored_count="$(rg -n '^[[:space:]]*#\[ignore' crates -g '*.rs' | wc -l | tr -d ' ')"
# These four regressions require a real writable file owned by another UID.
# Their separately provisioned execution does not consume the ordinary skip budget.
uid_ignored_count="$(
  rg -U --count-matches '^[ \t]*#\[ignore = "requires an explicitly provisioned writable foreign-UID fixture"\]\n[ \t]*fn foreign_uid_(expired_log_preserves_content|current_log_refuses_append)\(' \
    crates/cosh-core/src/logging.rs crates/cosh-shell/src/runtime/logging_tests.rs |
    awk -F: '{ total += $NF } END { print total + 0 }'
)"
if [[ "$uid_ignored_count" -ne 4 ]]; then
  fail "expected exactly four provisioned foreign-UID regressions, found $uid_ignored_count"
fi
helper_ignored_count="$(
  rg -U --count-matches '^[ \t]*#\[ignore = "(same-package worker entry used by the unit launcher|isolated deadline helper subprocess|helper subprocess requiring a controlling terminal)"\]\n([ \t]*#\[[^\n]*\][^\n]*\n)?[ \t]*fn (private_worker_child|deadline_job_child|controlling_terminal_child)\(' \
    crates/cosh-shell/src/diagnostics/health/runtime/worker/tests.rs \
    crates/cosh-shell/src/diagnostics/health/runtime/job/tests.rs \
    crates/cosh-shell/src/diagnostics/health/collectors/command/tests.rs |
    awk -F: '{ total += $NF } END { print total + 0 }'
)"
oauth_child_count="$(
  rg -U --count-matches '^#\[ignore = "private child invoked by the bounded subprocess fixture"\]\nfn private_subprocess_child\(' \
    crates/cosh-core/src/oauth_login/task/subprocess_tests.rs |
    awk -F: '{ total += $NF } END { print total + 0 }'
)"
if [[ "$oauth_child_count" -ne 1 ]]; then
  fail "expected exactly one supervised OAuth subprocess entry, found $oauth_child_count"
fi
memory_child_count="$(
  rg -U --count-matches '^#\[ignore = "executed and verified by the parent memory subprocess tests"\]\nfn memory_subprocess_fixture\(' \
    crates/cosh-core/src/tool/save_memory/tests/subprocess.rs |
    awk -F: '{ total += $NF } END { print total + 0 }'
)"
if [[ "$memory_child_count" -ne 1 ]]; then
  fail "expected exactly one supervised memory subprocess entry, found $memory_child_count"
fi
helper_ignored_count=$((helper_ignored_count + oauth_child_count + memory_child_count))
if [[ "$helper_ignored_count" -ne 5 ]]; then
  fail "expected exactly five supervised private subprocess entries, found $helper_ignored_count"
fi
health_matrix_ignored_count="$(
  rg -U --count-matches '^[ \t]*#\[ignore = "isolated ALinux4 acceptance; requires independently frozen source probes"\]\n[ \t]*fn live_report_matrix\(' \
    crates/cosh-shell/src/diagnostics/health/runtime/acceptance_tests.rs |
    awk -F: '{ total += $NF } END { print total + 0 }'
)"
if [[ "$health_matrix_ignored_count" -ne 1 ]]; then
  fail "expected exactly one provisioned health report matrix, found $health_matrix_ignored_count"
fi
# Real pre-release OAuth acceptance (login/refresh/expiry/revoke/route readback)
# and the macOS keychain/browser handoff canaries need an independently
# provisioned login, route, or desktop; they do not consume the ordinary skip budget.
oauth_ignored_count="$(
  rg --count-matches '#\[ignore = "provisioned pre-release OAuth acceptance; requires independent login/route/macOS desktop"\]' \
    crates/cosh-core/src/provider/sysom/oauth/ \
    | awk -F: '{ total += $NF } END { print total + 0 }'
)"
if [[ "$oauth_ignored_count" -ne 8 ]]; then
  fail "expected exactly eight provisioned pre-release OAuth acceptance tests, found $oauth_ignored_count"
fi
ordinary_ignored_count=$((ignored_count - uid_ignored_count - helper_ignored_count - health_matrix_ignored_count - oauth_ignored_count))
echo "ignored tests: $ordinary_ignored_count ordinary (ceiling 3), $uid_ignored_count provisioned UID cases, $helper_ignored_count subprocess entries, $health_matrix_ignored_count provisioned health matrix, $oauth_ignored_count provisioned OAuth acceptance"
if [[ "$ordinary_ignored_count" -gt 3 ]]; then
  fail "ordinary ignored test inventory increased above 3 to $ordinary_ignored_count"
fi

check_overlap_ceiling cosh-core cosh-core 4
check_overlap_ceiling cosh-shell cosh-shell 980

if [[ "$failures" -ne 0 ]]; then
  echo "test inventory audit failed with $failures violation(s)" >&2
  exit 1
fi

echo "test inventory audit passed"
"$repo_root/scripts/check-test-necessity.sh"
