#!/bin/bash
set -e

echo "[anolisa] Starting ANOLISA Agentic OS container..."

if (( EUID == 0 )) && [[ -d /run/agent-sec ]]; then
  echo "[anolisa] WARNING: UID 0 can see /run/agent-sec. Running an untrusted agent here is unsupported." >&2
  echo "[anolisa] Keep the control socket and signing keys private. Mount only the SkillFS view in the agent." >&2
fi

# ---------------------------------------------------------------------------
# AgentSight: start if binary is available and eBPF capabilities are present
# ---------------------------------------------------------------------------
if command -v agentsight &>/dev/null; then
  if capsh --print 2>/dev/null | grep '^Current:' | grep -qE 'cap_sys_admin|cap_bpf.*cap_perfmon|cap_perfmon.*cap_bpf'; then
    echo "[anolisa] eBPF capabilities detected, starting agentsight..."
    if command -v agentsight-start &>/dev/null; then
      agentsight-start &
    else
      agentsight serve &
    fi
  else
    echo "[anolisa] WARNING: Missing cap_bpf/cap_perfmon capabilities."
    echo "[anolisa] agentsight will NOT start. To enable, run with:"
    echo "[anolisa]   docker run --cap-add CAP_BPF --cap-add CAP_PERFMON ..."
    echo "[anolisa]   or: docker run --privileged ..."
  fi
fi

# ---------------------------------------------------------------------------
# Agent-sec-core: verify namespace support
# ---------------------------------------------------------------------------
if command -v bwrap &>/dev/null; then
  if bwrap --ro-bind / / true 2>/dev/null; then
    echo "[anolisa] Sandbox (bubblewrap) is functional."
  else
    echo "[anolisa] WARNING: bubblewrap sandbox may not work."
    echo "[anolisa] Ensure the container has appropriate namespace permissions."
  fi
fi

# ---------------------------------------------------------------------------
# Execute the main command
# ---------------------------------------------------------------------------
exec "$@"
