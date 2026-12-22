#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

append_provider() {
  local provider="$1"
  local normalized
  normalized="${provider#"${provider%%[![:space:]]*}"}"
  normalized="${normalized%"${normalized##*[![:space:]]}"}"
  normalized="$(printf '%s' "$normalized" | tr '[:upper:]' '[:lower:]')"
  case "$normalized" in
    aliyun-mode|aliyun|bailian|dashscope|payg|pay-as-you-go|standard|postpaid)
      args+=(--billing payg)
      ;;
    coding|coding-plan|bailian-coding-plan)
      args+=(--billing coding)
      ;;
    token|token-plan|bailian-token-plan)
      args+=(--billing token)
      ;;
    *)
      args+=(--provider-id "$provider")
      ;;
  esac
}

args=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    --)
      shift
      args+=("$@")
      break
      ;;
    --apikey)
      args+=(--api-key "${2:?missing value for --apikey}")
      shift 2
      ;;
    --apikey=*)
      apikey="${1#--apikey=}"
      if [ -z "$apikey" ]; then
        echo "missing value for --apikey" >&2
        exit 1
      fi
      args+=(--api-key "$apikey")
      shift
      ;;
    --provider)
      provider="${2:?missing value for --provider}"
      append_provider "$provider"
      shift 2
      ;;
    --provider=*)
      provider="${1#--provider=}"
      if [ -z "$provider" ]; then
        echo "missing value for --provider" >&2
        exit 1
      fi
      append_provider "$provider"
      shift
      ;;
    *)
      args+=("$1")
      shift
      ;;
  esac
done

exec python3 "$SCRIPT_DIR/install_openclaw.py" ${args[@]+"${args[@]}"}
