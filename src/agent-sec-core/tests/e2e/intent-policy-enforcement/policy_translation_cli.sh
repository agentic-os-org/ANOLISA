#!/usr/bin/env bash
# Run with sudo. Gateway admission probes systemd and nftables.
set -euo pipefail
if [[ ${1:-} != --isolated ]]; then
  exec unshare --net --pid --fork --mount-proc --kill-child -- bash "$0" --isolated "$@"
fi
shift
[[ $$ == 1 ]]
bin=${1:?supply the directory containing agent-sec-cli and agent-sec-daemon}
policy_file=${2:?supply the Cedar policy fixture}
mount -t tmpfs -o mode=0755,nodev,nosuid tmpfs /run
work=$(mktemp -d /run/asc-policy-ci.XXXXXX)
cleanup() {
  local status=$? pid
  for pid in "${daemon_pid:-}" "${agent_pid:-}"; do
    if [[ -n "$pid" ]]; then
      kill "$pid" 2>/dev/null || true
      wait "$pid" || true
    fi
  done
  if (( status != 0 )); then
    tail -n 60 "$work/daemon.log" >&2 || true
  fi
  rm -rf -- "$work"
  exit "$status"
}
trap cleanup EXIT
chmod 0755 "$work"
mkdir -m 0700 "$work/data" "$work/root"
mount --bind "$work/root" /root
(
  umask 077
  # Use a synthetic pair with equal lengths and no matching positions.
  printf '%s\n' 'AAAAAAAAAAAAAAAAAAAAAAAA' > /root/gh-test.token
  printf '%s\n' 'bbbbbbbbbbbbbbbbbbbbbbbb' > /root/gh-demo-fake.token
)
# Give the Gateway selector its own UID 1000 without the runner's groups.
printf 'root:x:0:0::/root:/bin/bash\npolicy-ci:x:1000:1000::/nonexistent:/usr/sbin/nologin\n' > "$work/passwd"
printf 'root:x:0:\npolicy-ci:x:1000:\n' > "$work/group"
mount --bind "$work/passwd" /etc/passwd
mount --bind "$work/group" /etc/group
printf '{"stateDir":"%s/skillsec","enableDefaultSkillDirs":false}\n' "$work" > "$work/skillsec.json"
export AGENT_SEC_DATA_DIR="$work/data" AGENT_SEC_FILE_BACKEND=agentsight
export LLVM_PROFILE_FILE="$work/%p-%m.profraw"
"$bin/agent-sec-daemon" --enable-gateway --socket "$work/daemon.sock" \
  --skillsec-config "$work/skillsec.json" > "$work/daemon.log" 2>&1 &
daemon_pid=$!
cli() { "$bin/agent-sec-cli" --socket "$work/daemon.sock" --timeout-ms 2000 "$@"; }
for ((i=0; i<80; i++)); do
  if cli policy list --limit 1 >/dev/null 2>&1; then break; fi
  kill -0 "$daemon_pid"
  sleep 0.25
done
cli gateway status | jq -e '.enabled == false and .ready == false' >/dev/null

# Exercise automatic discovery with an unprivileged process named cosh.
ln -s "$(command -v sleep)" "$work/cosh"
setpriv --reuid=1000 --regid=1000 --clear-groups "$work/cosh" 90 &
agent_pid=$!
policy=$(cli policy create --name "CI unified task policy" --file "$policy_file")
policy_id=$(jq -er .policyId <<< "$policy")
policy_revision=$(jq -er .revision <<< "$policy")
for ((i=0; i<80; i++)); do
  if cli binding list | jq -e --arg id "$policy_id" --argjson revision "$policy_revision" --argjson pid "$agent_pid" '
    [
      .items[]
      | select(.spec.policy.policyId == $id
          and .spec.policy.revision == $revision and .spec.scope.process.pid == $pid)
      | .spec.policy.deployment.statementIds as $ids
      | .status.deployments[]?
      | {route, translate, statementIds: ($ids // [] | sort)}
    ]
    | select(any(.[]; .route == "agentsight"
        and .statementIds == ([range(3; 11) | "policy\(.)"] | sort)
        and .translate.state == "PARTIAL"
        and (.translate.skipped | sort_by(.statementId)) == (
          ["policy1", "policy11", "policy12", "policy2"]
          | map({statementId: ., code: "UNSUPPORTED_EFFECT"})))
      and any(.[]; .route == "gateway"
        and .statementIds == ["policy14"] and .translate.state == "SUCCEEDED"))
  '; then
    exit 0
  fi
  kill -0 "$daemon_pid" "$agent_pid"
  sleep 0.25
done
echo "Unified Cedar policy did not produce the expected AgentSight and Gateway translations" >&2
cli policy get --policy-id "$policy_id" --revision "$policy_revision" | jq .automaticDiagnostics >&2
cli binding list | jq '[.items[] | {bindingId: .spec.bindingId, status}]' >&2
exit 1
