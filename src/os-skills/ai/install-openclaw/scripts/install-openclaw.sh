#!/usr/bin/env bash
set -euo pipefail

# Work in a subshell so resolving a link never changes the caller's directory.
wrapper_dir() {
  local path="$1" hops=0
  while :; do
    if [[ "$path" == */* ]]; then
      CDPATH= cd -P -- "${path%/*}/" || return 1
      path="${path##*/}"
    fi
    if [[ ! -L "$path" ]]; then
      [[ -f "$path" ]] || return 1
      printf '%s.' "$PWD"
      return
    fi
    (( ++hops <= 40 )) || return 1
    # A sentinel protects trailing newlines from command substitution.
    # Remove only readlink's record separator and the sentinel.
    path="$(readlink "./$path" && printf .)" || return 1
    path="${path%$'\n.'}"
  done
}

if ! SCRIPT_DIR="$(wrapper_dir "${BASH_SOURCE[0]}")"; then
  printf 'Cannot locate the OpenClaw wrapper: %s\n' "${BASH_SOURCE[0]}" >&2
  exit 1
fi
SCRIPT_DIR="${SCRIPT_DIR%.}"

# bash's [:space:] is locale-dependent: under LC_ALL=C it matches ASCII
# whitespace only, while the Python side trims with locale-independent
# str.strip(). An alias padded with U+00A0/U+3000 (common when pasting from a
# web page) would therefore fall through to --provider-id with the plan's
# name but the pay-as-you-go endpoint. Trim the Unicode spaces explicitly.
# Python str.isspace() also counts U+001C-U+001F and does not count
# U+180E, so this list matches it instead of the Unicode White_Space set.
UNICODE_SPACES=$'\x1c\n\x1d\n\x1e\n\x1f\n\xc2\x85\n\xc2\xa0\n\xe1\x9a\x80\n\xe2\x80\x80\n\xe2\x80\x81\n\xe2\x80\x82\n\xe2\x80\x83\n\xe2\x80\x84\n\xe2\x80\x85\n\xe2\x80\x86\n\xe2\x80\x87\n\xe2\x80\x88\n\xe2\x80\x89\n\xe2\x80\x8a\n\xe2\x80\xa8\n\xe2\x80\xa9\n\xe2\x80\xaf\n\xe2\x81\x9f\n\xe3\x80\x80'

trim_provider_value() {
  local value="$1" sequence head changed=1
  while [ "$changed" = 1 ]; do
    changed=0
    # An ASCII trim runs before and after every Unicode peel: mixed padding
    # such as U+00A0 + " " must not depend on the locale either.
    head="${value#"${value%%[![:space:]]*}"}"
    if [ "$head" != "$value" ]; then
      value="$head"
      changed=1
    fi
    head="${value%"${value##*[![:space:]]}"}"
    if [ "$head" != "$value" ]; then
      value="$head"
      changed=1
    fi
    while IFS= read -r sequence; do
      head="${value#"$sequence"}"
      if [ "$head" != "$value" ]; then
        value="$head"
        changed=1
        continue
      fi
      head="${value%"$sequence"}"
      if [ "$head" != "$value" ]; then
        value="$head"
        changed=1
      fi
    done <<< "$UNICODE_SPACES"
  done
  printf '%s' "$value"
}

append_option() {
  local flag="$1" value="$2"
  # argparse reads a separate value beginning with "-" as an option; attach it
  # so values such as "-custom" or "--" reach the installer unchanged.
  case "$value" in
    -*)
      args+=("$flag=$value")
      ;;
    *)
      args+=("$flag" "$value")
      ;;
  esac
}

has_control_chars() {
  local value="$1"
  local LC_ALL=C
  [[ "$value" == *[$'\x01'-$'\x1f'$'\x7f']* ]] && return 0
  [[ "$value" == *$'\xc2'[$'\x80'-$'\x9f']* ]] && return 0
  # Raw single-byte 0x80-0x9F and other invalid UTF-8 are control bytes,
  # while continuation bytes of valid multibyte characters are not.
  local i=0 len=${#value} byte need=0 first_need=0 lead=""
  while [ "$i" -lt "$len" ]; do
    byte="${value:i:1}"
    if [ "$need" -gt 0 ]; then
      case "$byte" in
        [$'\x80'-$'\xbf']) ;;
        *) return 0 ;;
      esac
      if [ "$first_need" -eq 1 ]; then
        case "$lead" in
          $'\xe0') [[ "$byte" == [$'\xa0'-$'\xbf'] ]] || return 0 ;;
          $'\xed') [[ "$byte" == [$'\x80'-$'\x9f'] ]] || return 0 ;;
          $'\xf0') [[ "$byte" == [$'\x90'-$'\xbf'] ]] || return 0 ;;
          $'\xf4') [[ "$byte" == [$'\x80'-$'\x8f'] ]] || return 0 ;;
        esac
        first_need=0
      fi
      need=$((need - 1))
    else
      case "$byte" in
        [$'\x20'-$'\x7e']) ;;
        [$'\x80'-$'\xbf']) return 0 ;;
        [$'\xc2'-$'\xdf']) need=1 ;;
        $'\xe0') need=2; lead=$byte; first_need=1 ;;
        [$'\xe1'-$'\xec'$'\xee'-$'\xef']) need=2 ;;
        $'\xed') need=2; lead=$byte; first_need=1 ;;
        $'\xf0') need=3; lead=$byte; first_need=1 ;;
        [$'\xf1'-$'\xf3']) need=3 ;;
        $'\xf4') need=3; lead=$byte; first_need=1 ;;
        *) return 0 ;;
      esac
    fi
    i=$((i + 1))
  done
  [ "$need" -eq 0 ] && return 1
  return 0
}

append_provider() {
  local provider="$1"
  local normalized
  normalized="$(trim_provider_value "$provider" | LC_ALL=C tr 'A-Z' 'a-z')"
  [ -n "$normalized" ] || {
    echo "missing value for --provider" >&2
    exit 1
  }
  if has_control_chars "$provider"; then
    echo "invalid value for --provider: must not contain control characters" >&2
    exit 1
  fi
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
      append_option --provider-id "$provider"
      ;;
  esac
}

require_nonblank_apikey() {
  local value="$1"
  local trimmed
  trimmed="$(trim_provider_value "$value")"
  if [ -z "$trimmed" ]; then
    echo "missing value for --apikey" >&2
    exit 1
  fi
  if has_control_chars "$trimmed"; then
    echo "invalid value for --apikey: must not contain control characters" >&2
    exit 1
  fi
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
      if [ "$#" -lt 2 ]; then
        echo "missing value for --apikey" >&2
        exit 1
      fi
      require_nonblank_apikey "$2"
      append_option --api-key "$2"
      shift 2
      ;;
    --apikey=*)
      apikey="${1#--apikey=}"
      require_nonblank_apikey "$apikey"
      append_option --api-key "$apikey"
      shift
      ;;
    --provider)
      if [ "$#" -lt 2 ] || [ -z "$2" ]; then
        echo "missing value for --provider" >&2
        exit 1
      fi
      provider="$2"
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
