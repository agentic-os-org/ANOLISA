#!/usr/bin/env bash
# =============================================================================
# install-claude-code.sh
# Automated Claude Code installer for RPM-based Linux, Debian and Ubuntu
#
# Usage:
#   bash install-claude-code.sh [--config] [--skip-tokenless] [-h|--help]
#
# Options:
#   --config          Also write DashScope/Qwen settings to the selected Claude profile
#                     (will prompt for API key interactively, or use CLAUDE_API_KEY env var)
#   --skip-tokenless  Skip tokenless plugin auto-installation
#   -h, --help        Show this help message and exit
#
# Installation priority:
#   1. Native installer (curl from claude.ai)
#   2. npm global install (if Node.js 18+ exists)
#   3. nvm + npm (install Node.js via nvm first, then npm install)
#
# =============================================================================

set -euo pipefail

# --- Colors ---
RED=$'\033[0;31m'
GREEN=$'\033[0;32m'
YELLOW=$'\033[1;33m'
BLUE=$'\033[0;34m'
NC=$'\033[0m'

info()  { printf '%s\n' "${BLUE}[INFO]${NC}  $*"; }
ok()    { printf '%s\n' "${GREEN}[OK]${NC}    $*"; }
warn()  { printf '%s\n' "${YELLOW}[WARN]${NC}  $*"; }
err()   { printf '%s\n' "${RED}[ERROR]${NC} $*"; }

# --- Flags ---
WRITE_CONFIG=false
SKIP_TOKENLESS=false
# Set when --config was asked for but the document could not be written. The
# tokenless step still runs, then the script exits non-zero: callers only see
# the exit code, and "configured" must not be reported for a failed write.
CONFIG_WRITE_FAILED=false

# Staged temp files are registered here so HUP/INT/TERM remove them on exit.
TMP_PATHS=()
cleanup_temp_paths() {
  local status=$? path
  trap - EXIT
  trap '' HUP INT TERM
  for path in ${TMP_PATHS[@]+"${TMP_PATHS[@]}"}; do
    rm -f -- "$path" 2>/dev/null || true
  done
  exit "$status"
}
trap cleanup_temp_paths EXIT
trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM

usage() {
  printf '%s\n' \
    'Usage: bash install-claude-code.sh [--config] [--skip-tokenless] [-h|--help]' \
    '' \
    'Automated Claude Code installer for RPM-based Linux, Debian and Ubuntu.' \
    '' \
    'Options:' \
    '  --config          Write DashScope/Qwen settings to settings.json in' \
    '                    CLAUDE_CONFIG_DIR (absolute path, default: ~/.claude)' \
    '                    (prompts for API key interactively, or uses CLAUDE_API_KEY)' \
    '  --skip-tokenless  Skip tokenless plugin auto-installation' \
    '  -h, --help        Show this help message and exit'
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h|--help)
        usage
        exit 0
        ;;
      --config)
        WRITE_CONFIG=true
        shift
        ;;
      --skip-tokenless)
        SKIP_TOKENLESS=true
        shift
        ;;
      --)
        shift
        if [[ $# -gt 0 ]]; then
          err "Unexpected argument: $1" >&2
          usage >&2
          exit 2
        fi
        break
        ;;
      -*)
        err "Unknown option: $1" >&2
        usage >&2
        exit 2
        ;;
      *)
        err "Unexpected argument: $1" >&2
        usage >&2
        exit 2
        ;;
    esac
  done
}

# --- Helpers ---
command_exists() { command -v "$1" &>/dev/null; }

# A searchable directory passes -x, but cannot launch the CLI.
is_cli_file() { [[ -f "$1" && -x "$1" ]]; }

has_control_chars() {
  local value="$1" LC_ALL=C
  [[ "$value" == *[$'\x01'-$'\x1f'$'\x7f']* ]] && return 0
  [[ "$value" == *$'\xc2'[$'\x80'-$'\x9f']* ]] && return 0
  local i=0 len=${#value} byte need=0 lo=0 hi=0 code
  while [ "$i" -lt "$len" ]; do
    byte="${value:i:1}"
    if [ "$need" -gt 0 ]; then
      case "$byte" in [$'\x80'-$'\xbf']) ;; *) return 0 ;; esac
      if [ "$lo" -gt 0 ] || [ "$hi" -gt 0 ]; then
        code=$(printf '%d' "'$byte")
        { [ "$code" -lt "$lo" ] || [ "$code" -gt "$hi" ]; } && return 0
        lo=0; hi=0
      fi
      need=$((need - 1))
    else
      case "$byte" in
        [$'\x20'-$'\x7e']) ;;
        [$'\x80'-$'\xbf']) return 0 ;;
        [$'\xc2'-$'\xdf']) need=1 ;;
        $'\xe0') need=2; lo=160; hi=191 ;;
        [$'\xe1'-$'\xec'$'\xee'-$'\xef']) need=2 ;;
        $'\xed') need=2; lo=128; hi=159 ;;
        $'\xf0') need=3; lo=144; hi=191 ;;
        [$'\xf1'-$'\xf3']) need=3 ;;
        $'\xf4') need=3; lo=128; hi=143 ;;
        *) return 0 ;;
      esac
    fi
    i=$((i + 1))
  done
  [ "$need" -eq 0 ] && return 1
  return 0
}

validate_home_dir() {
  if [ -z "${HOME:-}" ]; then
    printf 'Error: HOME must be set and non-empty.\n' >&2; exit 1
  fi
  case "$HOME" in
    /*) ;;
    *) printf 'Error: HOME must be an absolute path: %s\n' "$HOME" >&2; exit 1 ;;
  esac
  if [ ! -d "$HOME" ]; then
    printf 'Error: HOME is not a directory: %s\n' "$HOME" >&2; exit 1
  fi
  if has_control_chars "$HOME"; then
    printf 'Error: HOME must not contain control characters.\n' >&2; exit 1
  fi
  local resolved_home
  resolved_home="$(cd -P -- "$HOME" 2>/dev/null && pwd -P)" || resolved_home=""
  while [ "${resolved_home#//}" != "$resolved_home" ]; do
    resolved_home="${resolved_home#/}"
  done
  if [ "$resolved_home" = "/" ]; then
    printf 'Error: HOME must not resolve to /.\n' >&2; exit 1
  fi
}

node_version_ok() {
  if ! command_exists node; then return 1; fi
  local ver
  ver=$(node --version 2>/dev/null) || return 1
  ver="${ver%%$'\n'*}"
  ver="${ver%$'\r'}"
  [[ "$ver" =~ ^v?[0-9]+([.][0-9]+)+([.-][0-9A-Za-z]+)*$ ]] || return 1
  ver="${ver#v}"
  local major="${ver%%.*}"
  [[ "$major" =~ ^[0-9]+$ ]] && (( 10#$major >= 18 ))
}

ensure_path() {
  local dir="$1"
  case "$dir" in
    /*) ;;
    *) warn "Refusing to add a non-absolute PATH entry to $HOME/.bashrc"; return 0 ;;
  esac
  if printf '%s' "$dir" | grep -q '["$`\\]' || [[ "$dir" == *$'\n'* ]]; then
    warn "Refusing to add an unsafe PATH entry to $HOME/.bashrc"
    return 0
  fi
  if [[ ":$PATH:" != *":$dir:"* ]]; then
    export PATH="$dir:$PATH"
    local rc="$HOME/.bashrc"
    local line="export PATH=\"$dir:\$PATH\""
    # Keep the matcher private and treat startup commands strictly as text.
    if ! (
      _path_entry_matches() {
        local entry="$1" quote="$2"
        if [[ "$quote" != "'" ]]; then
          case "$entry" in
            '$HOME'|'$HOME/'*) entry="${HOME%/}${entry#'$HOME'}" ;;
            '${HOME}'|'${HOME}/'*) entry="${HOME%/}${entry#'${HOME}'}" ;;
            '~'|'~/'*) [[ -z "$quote" ]] && entry="${HOME%/}${entry#'~'}" ;;
          esac
        fi
        [[ -n "$entry" && "${entry%/}" == "${dir%/}" ]]
      }

      _reset_command() {
        _at_command_start=1
        _declaration=0
        _cmd_has_word=0
        _pending_match=0
      }

      _end_command() {
        [[ "$_paren_depth" == 0 && "$_func_brace_depth" == 0 && "$_pending_match" == 1 && "$_cmd_has_word" == 0 ]]
      }

      _in_case_state() {
        (( _case_depth > 0 )) || return 1
        local top=$((_case_depth - 1))
        [[ "${_case_parens[top]}" == "$_paren_depth" && "${_case_states[top]}" == "$1" ]]
      }

      _push_case() {
        _case_states[_case_depth]="word"
        _case_parens[_case_depth]="$_paren_depth"
        _case_pat_started[_case_depth]=0
        _case_depth=$((_case_depth + 1))
      }

      _reset_scope() {
        if (( _paren_depth == 0 )); then
          _func_state=0
          _reset_command
        else
          _sub_at_cmd_start=1
        fi
      }

      # Consume one PATH assignment word so quoted text cannot be mistaken
      # for a second command or another variable's value.
      _consume_path_assignment() {
        local word="$1" value entry="" quote="" entry_quote="" ch suffix i
        case "$word" in
          PATH+=*) value="${word#PATH+=}"; entry='$PATH' ;;
          PATH=*) value="${word#PATH=}" ;;
          *) return 1 ;;
        esac
        for ((i = 0; i < ${#value}; i++)); do
          ch="${value:i:1}"
          # Quotes delimit shell text, but only a colon splits a quoted PATH.
          if [[ -z "$quote" ]]; then
            case "$ch" in
              '"'|"'") quote="$ch"; continue ;;
            esac
          elif [[ "$ch" == "$quote" ]]; then
            quote=""
            continue
          fi
          if [[ "$ch" == : ]]; then
            _path_entry_matches "$entry" "$entry_quote" && return 0
            entry=""
            entry_quote=""
            continue
          fi
          if [[ "$quote" != "'" && "$ch" == '$' ]]; then
            for suffix in '${PATH:+:$PATH}' '${PATH:+$PATH:}'; do
              if [[ "${value:i}" == "$suffix"* ]]; then
                if [[ "$suffix" == '${PATH:+:$PATH}' ]]; then
                  # This expansion contributes a colon followed by the inherited PATH.
                  _path_entry_matches "$entry" "$entry_quote" && return 0
                  entry='$PATH'
                else
                  # This expansion appends the inherited PATH and a trailing colon.
                  entry=""
                fi
                entry_quote=""
                i=$((i + ${#suffix} - 1))
                continue 2
              fi
            done
          fi
          [[ -n "$entry" ]] || entry_quote="$quote"
          if [[ "$quote" != "'" && "$ch" == '\' ]]; then
            # A leading escape makes $HOME and ~ literal, just like single quotes.
            [[ -n "$entry" ]] || entry_quote="'"
            i=$((i + 1))
            ch="${value:i:1}"
            [[ "$quote" != '"' ]] || entry+='\'
          fi
          entry+="$ch"
        done
        _path_entry_matches "$entry" "$entry_quote"
      }

      # The last PATH assignment in a command decides whether the entry
      # survives; a later assignment to another directory overwrites it.
      _record_path_word() {
        if [[ "$1" == PATH=* || "$1" == PATH+=* ]]; then
          if _consume_path_assignment "$1"; then
            _pending_match=1
          else
            _pending_match=0
          fi
        fi
      }

      # A command starts at the beginning of a line, after a separator, or
      # after a shell keyword such as then, do, or '{'. A PATH assignment only
      # persists at top level (outside subshells, command substitutions, and
      # function bodies) when no command word follows it in the same command.
      _handle_path_word() {
        local word="$1" top
        [[ -n "$word" ]] || return 0
        if (( _case_depth > 0 )); then
          top=$((_case_depth - 1))
          if [[ "${_case_parens[top]}" == "$_paren_depth" ]]; then
            case "${_case_states[top]}" in
              word) _case_states[top]="in"; return 0 ;;
              in)
                if [[ "$word" == "in" ]]; then
                  _case_states[top]="pattern"
                  _case_pat_started[top]=0
                fi
                return 0
                ;;
              pattern)
                if [[ "$word" == "esac" && "${_case_pat_started[top]}" == 0 ]]; then
                  _case_depth=$((_case_depth - 1))
                  _reset_scope
                else
                  _case_pat_started[top]=1
                fi
                return 0
                ;;
            esac
          fi
        fi
        if (( _paren_depth > 0 )); then
          if [[ "$_sub_at_cmd_start" == 1 ]]; then
            case "$word" in
              then|do|else|elif|if|while|until|'!'|fi|done|'{'|'}'|'esac')
                if [[ "$word" == "esac" ]] && _in_case_state "body"; then
                  _case_depth=$((_case_depth - 1))
                fi
                _sub_at_cmd_start=1
                ;;
              case)
                _push_case; _sub_at_cmd_start=0 ;;
              *)
                if [[ ! "$word" =~ ^[A-Za-z_][A-Za-z0-9_]*[+]?= ]]; then
                  _sub_at_cmd_start=0
                fi
                ;;
            esac
          fi
          return 0
        fi
        if [[ "$_func_state" == 1 ]]; then
          _func_state=3
          return 0
        fi
        if [[ "$_func_state" == 3 || "$_func_state" == 5 ]]; then
          if [[ "$word" == '{' ]]; then
            _func_brace_depth=$((_func_brace_depth + 1))
            _func_state=0
            _reset_command
            return 0
          fi
          _func_state=0
          _reset_command
        fi
        if [[ "$_at_command_start" == 1 ]]; then
          if [[ "$_declaration" == 1 ]]; then
            if [[ "$word" != -* && "$_func_brace_depth" == 0 ]]; then
              _record_path_word "$word"
            fi
            return 0
          fi
          case "$word" in
            then|do|else|elif|if|while|until|'!'|fi|done|'esac')
              if [[ "$word" == "esac" ]] && _in_case_state "body"; then
                _case_depth=$((_case_depth - 1))
              fi
              _func_state=0; _reset_command; return 0
              ;;
            case)
              _push_case
              _func_state=0; _at_command_start=0; _cmd_has_word=1; _pending_match=0
              return 0
              ;;
            '{')
              if (( _func_brace_depth > 0 )); then
                _func_brace_depth=$((_func_brace_depth + 1))
              fi
              _func_state=0; _reset_command; return 0
              ;;
            '}')
              if (( _func_brace_depth > 0 )); then
                _func_brace_depth=$((_func_brace_depth - 1))
              fi
              _func_state=0; _reset_command; return 0
              ;;
            function)
              _func_state=1; _at_command_start=0; _declaration=0
              _cmd_has_word=1; _pending_match=0
              return 0
              ;;
            export|declare|readonly)
              _declaration=1; return 0 ;;
          esac
          if [[ "$word" == PATH=* || "$word" == PATH+=* ]]; then
            if (( _func_brace_depth == 0 )); then _record_path_word "$word"; fi
            return 0
          fi
          if [[ "$word" =~ ^[A-Za-z_][A-Za-z0-9_]*[+]?= ]]; then
            return 0
          fi
          _at_command_start=0
          _declaration=0
          _cmd_has_word=1
          _pending_match=0
          if [[ "$word" =~ ^[A-Za-z0-9_.:/@-]+$ ]]; then
            _func_state=2
          else
            _func_state=0
          fi
          return 0
        fi
        _func_state=0
        if [[ "$_declaration" == 1 && "$word" != -* && "$_func_brace_depth" == 0 ]]; then
          _record_path_word "$word"
        fi
        return 0
      }

      _end_segment() {
        _handle_path_word "$word"
        word=""
        if (( _paren_depth == 0 )); then
          _end_command && return 0
        fi
        _reset_scope
        return 1
      }

      _has_path_entry() {
        local row more ch next i n quote="" word=""
        local _paren_depth=0 _func_brace_depth=0 _func_state=0 _sub_at_cmd_start=1
        local _case_depth=0 _arith_depth=0 _heredoc_idx=0 _heredoc_count=0
        local _hd_line _hd_strip _hd_delim _hd_quote _hd_has_delim _hd_j _hd_ch _hd_next
        local -a _case_states=() _case_parens=() _case_pat_started=()
        local -a _arith_bases=() _heredoc_delims=() _heredoc_strips=()
        _reset_command
        while IFS= read -r row || [[ -n "$row" ]]; do
          if [[ -z "$quote" ]] && (( _heredoc_idx < _heredoc_count )); then
            _hd_line="$row"
            if [[ "${_heredoc_strips[_heredoc_idx]}" == 1 ]]; then
              while [[ "$_hd_line" == $'\t'* ]]; do
                _hd_line="${_hd_line#$'\t'}"
              done
            fi
            if [[ "$_hd_line" == "${_heredoc_delims[_heredoc_idx]}" ]]; then
              _heredoc_idx=$((_heredoc_idx + 1))
              if (( _heredoc_idx == _heredoc_count )); then
                _heredoc_delims=()
                _heredoc_strips=()
                _heredoc_idx=0
                _heredoc_count=0
              fi
            fi
            continue
          fi
          while [[ "$row" == *\\ ]] && IFS= read -r more; do
            row="${row%\\}$more"
          done
          n=${#row}
          for ((i = 0; i < n; i++)); do
            ch="${row:i:1}"
            if [[ "$quote" == "'" ]]; then
              word+="$ch"
              if [[ "$ch" == "'" ]]; then quote=""; fi
              continue
            fi
            if [[ "$quote" == '"' ]]; then
              word+="$ch"
              if [[ "$ch" == '\' ]] && (( i + 1 < n )); then
                i=$((i + 1))
                word+="${row:i:1}"
              elif [[ "$ch" == '"' ]]; then
                quote=""
              fi
              continue
            fi
            if [[ "$_func_state" == 4 ]]; then
              case "$ch" in
                ' '|$'\t') continue ;;
                ')')
                  _func_state=5
                  _reset_command
                  continue
                  ;;
                *)
                  _func_state=0
                  _paren_depth=$((_paren_depth + 1))
                  _sub_at_cmd_start=1
                  ;;
              esac
            fi
            case "$ch" in
              ';')
                _end_segment && return 0
                next=""
                if (( i + 1 < n )); then next="${row:i+1:1}"; fi
                if [[ "$next" == ';' || "$next" == '&' ]]; then
                  i=$((i + 1))
                  if [[ "$next" == ';' ]] && (( i + 1 < n )) && [[ "${row:i+1:1}" == '&' ]]; then
                    i=$((i + 1))
                  fi
                  if _in_case_state "body"; then
                    _case_states[_case_depth - 1]="pattern"
                    _case_pat_started[_case_depth - 1]=0
                  fi
                fi
                ;;
              '&'|'|')
                if [[ "$ch" == '|' ]] && _in_case_state "pattern"; then
                  if [[ -n "$word" ]]; then _case_pat_started[_case_depth - 1]=1; fi
                  word=""
                else
                  _end_segment && return 0
                fi
                ;;
              '<')
                if (( _arith_depth == 0 && i + 1 < n )) && [[ "${row:i+1:1}" == '<' ]] && ! _in_case_state "pattern"; then
                  if [[ -n "$word" && ! "$word" =~ ^[0-9]+$ ]]; then
                    _handle_path_word "$word"
                  fi
                  word=""
                  if (( _paren_depth == 0 )) && [[ "$_func_state" == 2 ]]; then
                    _func_state=0
                  fi
                  if (( i + 2 < n )) && [[ "${row:i+2:1}" == '<' ]]; then
                    i=$((i + 2))
                  else
                    _hd_strip=0
                    i=$((i + 1))
                    if (( i + 1 < n )) && [[ "${row:i+1:1}" == '-' ]]; then
                      _hd_strip=1
                      i=$((i + 1))
                    fi
                    while (( i + 1 < n )) && [[ "${row:i+1:1}" == ' ' || "${row:i+1:1}" == $'\t' ]]; do
                      i=$((i + 1))
                    done
                    _hd_delim=""
                    _hd_quote=""
                    _hd_has_delim=0
                    _hd_j=$((i + 1))
                    while (( _hd_j < n )); do
                      _hd_ch="${row:_hd_j:1}"
                      if [[ "$_hd_quote" == "'" ]]; then
                        if [[ "$_hd_ch" == "'" ]]; then
                          _hd_quote=""
                        else
                          _hd_delim+="$_hd_ch"
                        fi
                        _hd_j=$((_hd_j + 1))
                        continue
                      fi
                      if [[ "$_hd_quote" == '"' ]]; then
                        if [[ "$_hd_ch" == '"' ]]; then
                          _hd_quote=""
                        elif [[ "$_hd_ch" == '\' ]] && (( _hd_j + 1 < n )); then
                          _hd_next="${row:_hd_j+1:1}"
                          case "$_hd_next" in
                            '"'|'\'|'$'|'`')
                              _hd_delim+="$_hd_next"
                              _hd_j=$((_hd_j + 1))
                              ;;
                            *)
                              _hd_delim+='\'
                              ;;
                          esac
                        else
                          _hd_delim+="$_hd_ch"
                        fi
                        _hd_j=$((_hd_j + 1))
                        continue
                      fi
                      case "$_hd_ch" in
                        ' '|$'\t'|';'|'&'|'|'|'('|')'|'<'|'>')
                          break
                          ;;
                        '#')
                          if (( _hd_has_delim == 0 )); then
                            break
                          fi
                          _hd_delim+="$_hd_ch"
                          ;;
                        "'"|'"')
                          _hd_quote="$_hd_ch"
                          _hd_has_delim=1
                          ;;
                        '\')
                          _hd_has_delim=1
                          if (( _hd_j + 1 < n )); then
                            _hd_j=$((_hd_j + 1))
                            _hd_delim+="${row:_hd_j:1}"
                          fi
                          ;;
                        *)
                          _hd_has_delim=1
                          _hd_delim+="$_hd_ch"
                          ;;
                      esac
                      _hd_j=$((_hd_j + 1))
                    done
                    i=$((_hd_j - 1))
                    if (( _hd_has_delim == 1 )) && [[ -z "$_hd_quote" ]]; then
                      _heredoc_delims[_heredoc_count]="$_hd_delim"
                      _heredoc_strips[_heredoc_count]="$_hd_strip"
                      _heredoc_count=$((_heredoc_count + 1))
                    fi
                  fi
                else
                  word+="$ch"
                fi
                ;;
              '(')
                if _in_case_state "pattern"; then
                  if [[ -n "$word" || "${_case_pat_started[_case_depth - 1]}" != 0 ]]; then
                    word=""
                    _paren_depth=$((_paren_depth + 1))
                    _sub_at_cmd_start=1
                  fi
                  _case_pat_started[_case_depth - 1]=1
                else
                  _handle_path_word "$word"
                  word=""
                  if (( i + 1 < n )) && [[ "${row:i+1:1}" == '(' ]]; then
                    if (( _paren_depth == 0 )); then _func_state=0; fi
                    _arith_bases[_arith_depth]="$_paren_depth"
                    _arith_depth=$((_arith_depth + 1))
                    _paren_depth=$((_paren_depth + 2))
                    _sub_at_cmd_start=1
                    i=$((i + 1))
                  elif (( _paren_depth == 0 )) && [[ "$_func_state" == 2 || "$_func_state" == 3 ]]; then
                    _func_state=4
                  else
                    if (( _paren_depth == 0 )); then _func_state=0; fi
                    _paren_depth=$((_paren_depth + 1))
                    _sub_at_cmd_start=1
                  fi
                fi
                ;;
              ')')
                if _in_case_state "pattern" && [[ "$word" != "esac" || "${_case_pat_started[_case_depth - 1]}" != 0 ]]; then
                  _case_states[_case_depth - 1]="body"
                  word=""
                  _reset_scope
                else
                  _handle_path_word "$word"
                  word=""
                  if (( _paren_depth > 0 )); then
                    _paren_depth=$((_paren_depth - 1))
                    if (( _arith_depth > 0 )) && [[ "${_arith_bases[_arith_depth - 1]}" == "$_paren_depth" ]]; then
                      _arith_depth=$((_arith_depth - 1))
                    fi
                  fi
                fi
                ;;
              '\')
                word+="$ch"
                if (( i + 1 < n )); then
                  i=$((i + 1))
                  word+="${row:i:1}"
                fi
                ;;
              "'"|'"')
                quote="$ch"
                word+="$ch"
                ;;
              ' '|$'\t')
                _handle_path_word "$word"
                word=""
                ;;
              '#')
                if [[ -z "$word" ]]; then
                  break
                fi
                word+="$ch"
                ;;
              *)
                word+="$ch"
                ;;
            esac
          done
          if [[ -n "$quote" ]]; then
            word+=$'\n'
            continue
          fi
          if [[ "$_func_state" == 4 ]]; then
            _func_state=0
            _paren_depth=$((_paren_depth + 1))
            _sub_at_cmd_start=1
          fi
          _handle_path_word "$word"
          word=""
          if (( _paren_depth == 0 )); then
            _end_command && return 0
            if [[ "$_func_state" != 3 && "$_func_state" != 5 ]]; then
              _func_state=0
            fi
            _reset_command
          else
            _sub_at_cmd_start=1
          fi
        done
        _end_command
      }

      [[ -f "$rc" && -r "$rc" ]] && _has_path_entry < "$rc"
    ); then
      # Appending with `echo >>` glues the export onto a last line that has no
      # trailing newline (for example an alias), breaking that command and the
      # PATH update. Read the file as-is to detect the missing newline.
      local existing=""
      IFS= read -r -d '' existing 2>/dev/null < "$rc" || true
      if [[ -n "$existing" && "${existing: -1}" != $'\n' ]]; then
        if ! printf '\n' 2>/dev/null >> "$rc"; then
          warn "Could not update $rc — add: $line"
          return 0
        fi
      fi
      if ! printf '%s\n' "$line" 2>/dev/null >> "$rc"; then
        warn "Could not update $rc — add: $line"
        return 0
      fi
      info "Added $dir to PATH in $rc"
    fi
  fi
}

# =============================================================================
# System Check & Prerequisites
# =============================================================================
_unquote_os_release_value() {
  local raw="$1"
  raw="${raw#"${raw%%[![:space:]]*}"}"
  raw="${raw%"${raw##*[![:space:]]}"}"
  if [[ "$raw" == \"*\" && ${#raw} -ge 2 ]]; then
    raw="${raw:1:${#raw}-2}"
    local out="" i=0 len=${#raw} ch next
    while (( i < len )); do
      ch="${raw:i:1}"
      if [[ "$ch" == "\\" && $((i + 1)) -lt len ]]; then
        next="${raw:i+1:1}"
        case "$next" in
          \"|\\|\$|\`) out+="$next"; i=$((i + 2)); continue ;;
        esac
      fi
      out+="$ch"
      i=$((i + 1))
    done
    printf '%s' "$out"
  elif [[ "$raw" == \'*\' && ${#raw} -ge 2 ]]; then
    printf '%s' "${raw:1:${#raw}-2}"
  else
    printf '%s' "$raw"
  fi
}

check_alinux() {
  info "Checking system environment..."

  local os_release_file="/etc/os-release"
  if [[ ! -f "$os_release_file" || ! -r "$os_release_file" ]]; then
    warn "$os_release_file not found or unreadable — cannot verify OS."
    return 0
  fi

  local os_id="unknown" os_version="0"
  local line key val
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    [[ -z "$line" || "$line" == \#* ]] && continue
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"
    val="${line#*=}"
    case "$key" in
      ID)
        val="$(_unquote_os_release_value "$val")"
        os_id="${val:-unknown}"
        ;;
      VERSION_ID)
        val="$(_unquote_os_release_value "$val")"
        os_version="${val:-0}"
        ;;
    esac
  done < "$os_release_file"

  os_version="${os_version%%.*}"

  # Alinux 4 reports ID as "alinux" with VERSION_ID starting with "4"
  # Also accept "anolis" (AnolisOS) and generic "rhel"/"centos" 9 as compatible
  case "$os_id" in
    alinux)
      if [[ ! "$os_version" =~ ^[0-9]+$ ]]; then
        warn "Detected Alinux with non-numeric VERSION_ID '$os_version' — this script targets Alinux 4+."
      elif (( 10#$os_version < 4 )); then
        warn "Detected Alinux $os_version — this script targets Alinux 4+."
      else
        ok "Alinux $os_version detected."
      fi
      ;;
    anolis|centos|rhel|rocky|almalinux)
      info "Detected compatible RHEL-family OS: $os_id $os_version"
      ;;
    debian|ubuntu)
      info "Detected Debian-family OS: $os_id $os_version"
      ;;
    *)
      warn "Unrecognized OS: $os_id $os_version."
      warn "Continuing anyway, but some steps may not work."
      ;;
  esac
}

install_sys_deps() {
  info "Checking system prerequisites..."
  local manager="" pkg status query native_arch=""
  local pkgs_to_install=() elevate=()

  if command_exists apt-get && command_exists dpkg-query; then
    manager=apt-get
    if command_exists dpkg; then
      native_arch=$(dpkg --print-architecture 2>/dev/null) || native_arch=""
    fi
    for pkg in curl git tar gzip libc6 libstdc++6; do
      # Unqualified Multi-Arch: same queries return one row per architecture.
      query=$pkg
      if [[ -n "$native_arch" && ( "$pkg" == libc6 || "$pkg" == libstdc++6 ) ]]; then
        query="$pkg:$native_arch"
      fi
      # A hold changes the requested action, not the installed state.
      if ! status=$(dpkg-query -W -f='${db:Status-Eflag} ${db:Status-Status}\n' "$query" 2>/dev/null) ||
         [[ "$status" != "ok installed" ]]; then
        pkgs_to_install+=("$pkg")
      fi
    done
  elif command_exists rpm; then
    for pkg in curl git tar gzip; do
      command_exists "$pkg" || pkgs_to_install+=("$pkg")
    done
    for pkg in glibc libstdc++; do
      rpm -q "$pkg" &>/dev/null || pkgs_to_install+=("$pkg")
    done
    if command_exists dnf; then
      manager=dnf
    elif command_exists yum; then
      manager=yum
    fi
  else
    err "Checking prerequisites requires apt-get and dpkg-query, or rpm."
    return 1
  fi

  if [[ ${#pkgs_to_install[@]} -eq 0 ]]; then
    ok "All system prerequisites already installed."
    return 0
  fi

  if [[ -z "$manager" ]]; then
    err "Install dnf or yum to install: ${pkgs_to_install[*]}"
    return 1
  fi
  info "Installing with $manager: ${pkgs_to_install[*]}"
  if (( EUID != 0 )) && command_exists sudo; then
    elevate=(sudo)
  fi
  if [[ "$manager" == apt-get ]]; then
    elevate+=(env DEBIAN_FRONTEND=noninteractive)
    "${elevate[@]}" apt-get update
  fi
  "${elevate[@]}" "$manager" install -y "${pkgs_to_install[@]}"
  ok "System prerequisites installed."
}

# =============================================================================
# Method A: Native Installer
# =============================================================================
try_native_install() {
  info "Attempting native installer (recommended)..."

  if ! command_exists curl; then
    warn "curl not found — skipping native installer."
    return 1
  fi

  if curl -fsSL https://claude.ai/install.sh | bash; then
    if is_cli_file "$HOME/.local/bin/claude"; then
      ensure_path "$HOME/.local/bin"
      ok "Claude Code installed via native installer (at ~/.local/bin/claude)."
      return 0
    fi
    if command_exists claude; then
      ok "Claude Code installed via native installer."
      return 0
    fi
  fi

  warn "Native installer failed."
  return 1
}

# =============================================================================
# Method B: npm Global Install
# =============================================================================
try_npm_install() {
  info "Attempting npm global install..."

  if ! node_version_ok; then
    warn "Node.js 18+ not found — skipping npm install."
    return 1
  fi

  if ! command_exists npm; then
    warn "npm not found — skipping npm install."
    return 1
  fi

  # Avoid EACCES under system prefixes without mutating ~/.npmrc or ~/.bashrc before
  # install succeeds; persisting a custom prefix too early breaks nvm fallback (exit 11).
  local npm_prefix custom_prefix="$HOME/.npm-global"
  local use_custom_prefix=false custom_prefix_existed=false npm_install_ok=false
  # Match install -g. A project .npmrc can override a local prefix query.
  if ! npm_prefix=$(npm prefix -g 2>/dev/null); then
    # A failed wrapper can still print a stale prefix before exiting.
    npm_prefix=""
    warn "npm prefix -g failed. Ignoring its output and trying npm install."
  fi
  if [[ "$npm_prefix" == "/usr" || "$npm_prefix" == "/usr/local" ]]; then
    info "Using user-local npm prefix ($custom_prefix) to avoid permission issues..."
    [[ -d "$custom_prefix" ]] && custom_prefix_existed=true
    mkdir -p "$custom_prefix"
    use_custom_prefix=true
  fi

  if [[ "$use_custom_prefix" == true ]]; then
    env -u npm_config_prefix NPM_CONFIG_PREFIX="$custom_prefix" npm install -g @anthropic-ai/claude-code && npm_install_ok=true
  elif npm install -g @anthropic-ai/claude-code; then
    npm_install_ok=true
  fi

  if [[ "$npm_install_ok" == true ]]; then
    if [[ "$use_custom_prefix" == true ]]; then
      # Write to the user config even inside an npm workspace.
      env -u npm_config_prefix -u NPM_CONFIG_PREFIX \
        npm config set prefix "$custom_prefix" --location=user --workspaces=false \
        || warn "Failed to persist npm prefix $custom_prefix."
      ensure_path "$custom_prefix/bin"
    elif [[ "$npm_prefix" == "$custom_prefix" ]] && is_cli_file "$npm_prefix/bin/claude" && ! command_exists claude; then
      # A rerun in a non-interactive shell may not have sourced .bashrc.
      export PATH="$npm_prefix/bin:$PATH"
    elif [[ -n "$npm_prefix" && "$npm_prefix" != "/" ]] && is_cli_file "$npm_prefix/bin/claude" && ! command_exists claude; then
      # A user-configured prefix such as ~/.local is not on PATH yet: persist
      # it so new shells can run the claude binary just installed there.
      ensure_path "$npm_prefix/bin"
    fi
    ok "Claude Code installed via npm."
    return 0
  fi

  [[ "$use_custom_prefix" == true && "$custom_prefix_existed" == false ]] && rmdir "$custom_prefix" 2>/dev/null || true
  warn "npm install failed."
  return 1
}

_resolve_npmrc_target() {
  local path="$1"
  local max_hops=40 hops=0 target_dir raw_dir dir base safe_cur raw_link link

  [[ "$path" == *$'\n'* ]] && return 1

  while [[ -L "$path" ]]; do
    (( hops >= max_hops )) && return 1
    command_exists readlink || return 2
    safe_cur="$path"
    [[ "$safe_cur" == -* ]] && safe_cur="./$safe_cur"
    raw_link="$(readlink "$safe_cur" 2>/dev/null && printf 'x')" || return 1
    [[ "$raw_link" == *$'\n'x ]] || return 1
    link="${raw_link%$'\n'x}"
    [[ -n "$link" && "$link" != *$'\n'* ]] || return 1
    if [[ "$link" == /* ]]; then
      path="$link"
    else
      case "$path" in
        */*) target_dir="${path%/*}"; [[ -z "$target_dir" ]] && target_dir="/" ;;
        *)   target_dir="." ;;
      esac
      raw_dir="$(CDPATH="" cd -P -- "$target_dir" 2>/dev/null && pwd -P && printf 'x')" || return 1
      [[ "$raw_dir" == *$'\n'x ]] || return 1
      dir="${raw_dir%$'\n'x}"
      [[ "$dir" != *$'\n'* ]] || return 1
      path="${dir%/}/${link}"
    fi
    hops=$((hops + 1))
  done

  [[ "$path" == */ ]] && return 1
  case "$path" in
    */*) target_dir="${path%/*}"; [[ -z "$target_dir" ]] && target_dir="/" ;;
    *)   target_dir="." ;;
  esac
  raw_dir="$(CDPATH="" cd -P -- "$target_dir" 2>/dev/null && pwd -P && printf 'x')" || return 1
  [[ "$raw_dir" == *$'\n'x ]] || return 1
  dir="${raw_dir%$'\n'x}"
  [[ "$dir" != *$'\n'* ]] || return 1
  base="${path##*/}"
  [[ -n "$base" && "$base" != "." && "$base" != ".." && "$base" != *$'\n'* ]] || return 1
  printf '%s/%s\n' "${dir%/}" "$base"
}

clear_nvm_conflicting_npm_prefix() {
  unset NPM_CONFIG_PREFIX npm_config_prefix
  local npmrc="${NPM_CONFIG_USERCONFIG:-${npm_config_userconfig:-$HOME/.npmrc}}"
  [[ -e "$npmrc" || -L "$npmrc" ]] || return 0

  local is_symlink=false
  [[ -L "$npmrc" ]] && is_symlink=true

  local resolved_target="" resolve_rc=0
  resolved_target="$(_resolve_npmrc_target "$npmrc")" || resolve_rc=$?
  if [[ "$resolve_rc" -ne 0 ]] || [[ ! "$npmrc" -ef "$resolved_target" ]]; then
    warn "Cannot safely resolve $npmrc — leaving it untouched."
    return 0
  fi
  if [[ ! -f "$resolved_target" || -L "$resolved_target" ]]; then
    warn "$npmrc does not resolve to a regular file — leaving it untouched."
    return 0
  fi
  if [[ ! -r "$resolved_target" ]]; then
    warn "$resolved_target is not readable — leaving it untouched."
    return 0
  fi

  local line val conflicting=false
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" =~ ^[[:space:]]*[Pp][Rr][Ee][Ff][Ii][Xx][[:space:]]*=(.*)$ ]]; then
      val="${BASH_REMATCH[1]}"
      val="${val#"${val%%[![:space:]]*}"}"; val="${val%"${val##*[![:space:]]}"}"
      val="${val#\"}"; val="${val%\"}"; val="${val#\'}"; val="${val%\'}"
      if [[ -z "${NVM_DIR:-}" || ( "$val" != "$NVM_DIR"/* && "$val" != "$NVM_DIR" ) ]]; then
        conflicting=true
      fi
    fi
  done < "$resolved_target"
  [[ "$conflicting" == true ]] || return 0

  warn "Clearing conflicting npm prefix from $npmrc before running nvm."
  if [[ "$is_symlink" == false ]] && command_exists npm; then
    npm config delete prefix --location=user --workspaces=false 2>/dev/null || true
    # Re-resolve in case npm removed or replaced the file.
    if [[ ! -e "$npmrc" && ! -L "$npmrc" ]]; then
      return 0
    fi
    resolve_rc=0
    resolved_target="$(_resolve_npmrc_target "$npmrc")" || resolve_rc=$?
    if [[ "$resolve_rc" -ne 0 ]] || [[ ! "$npmrc" -ef "$resolved_target" ]] || [[ ! -f "$resolved_target" || -L "$resolved_target" || ! -r "$resolved_target" ]]; then
      warn "Cannot safely re-check $npmrc after npm config delete prefix — leaving it untouched."
      return 0
    fi
  fi

  local match_rc=0
  grep -iEq '^[[:space:]]*prefix[[:space:]]*=' -- "$resolved_target" 2>/dev/null || match_rc=$?
  if [[ "$match_rc" -ne 0 ]]; then
    [[ "$match_rc" -eq 1 ]] || warn "Failed to inspect $resolved_target — leaving it untouched."
    return 0
  fi

  local target_dir="${resolved_target%/*}"
  [[ -z "$target_dir" ]] && target_dir="/"

  local tmp_npmrc=""
  if command_exists mktemp; then
    tmp_npmrc="$(umask 077 && mktemp "${target_dir%/}/.npmrc.tmp.XXXXXXXXXX" 2>/dev/null)" || {
      warn "Failed to create temporary file in $target_dir — leaving $resolved_target untouched."
      return 0
    }
  else
    local attempt candidate
    for attempt in 1 2 3 4 5 6 7 8 9 10; do
      candidate="${target_dir%/}/.npmrc.tmp.$$.${RANDOM}.${attempt}"
      if ( umask 077; set -C; : > "$candidate" ) 2>/dev/null; then
        tmp_npmrc="$candidate"
        break
      fi
    done
    if [[ -z "$tmp_npmrc" ]]; then
      warn "Failed to create temporary file in $target_dir — leaving $resolved_target untouched."
      return 0
    fi
  fi
  TMP_PATHS+=("$tmp_npmrc")

  local grep_rc=0
  (
    umask 077
    [[ ! -L "$tmp_npmrc" && -f "$tmp_npmrc" ]] || exit 2
    grep_status=0
    {
      grep -iEv '^[[:space:]]*prefix[[:space:]]*=' -- "$resolved_target" || grep_status=$?
    } >| "$tmp_npmrc" 2>/dev/null || exit 2
    exit "$grep_status"
  ) || grep_rc=$?
  if [[ "$grep_rc" -ne 0 && "$grep_rc" -ne 1 ]]; then
    rm -f -- "$tmp_npmrc"
    warn "Failed to filter $resolved_target (grep exited $grep_rc) — leaving it untouched."
    return 0
  fi

  if command_exists mv; then
    if ! mv -f -- "$tmp_npmrc" "$resolved_target" 2>/dev/null; then
      rm -f -- "$tmp_npmrc"
      warn "Failed to replace $resolved_target — leaving it untouched."
      return 0
    fi
  elif ! command_exists cat; then
    rm -f -- "$tmp_npmrc"
    warn "Failed to update $resolved_target (neither mv nor cat found) — leaving it untouched."
    return 0
  else
    if [[ -L "$resolved_target" || ! -f "$resolved_target" ]]; then
      rm -f -- "$tmp_npmrc"
      warn "Failed to update $resolved_target — leaving it untouched."
      return 0
    fi
    local cat_rc=0
    cat -- "$tmp_npmrc" >| "$resolved_target" 2>/dev/null || cat_rc=$?
    rm -f -- "$tmp_npmrc"
    if [[ "$cat_rc" -ne 0 ]]; then
      warn "Failed to update $resolved_target — check its contents before retrying."
      return 0
    fi
    if command_exists chmod; then
      chmod 600 "$resolved_target" 2>/dev/null || true
    fi
  fi
}

# =============================================================================
# Method C: nvm + npm
# =============================================================================
try_nvm_install() {
  info "Attempting nvm + npm install..."

  if ! command_exists curl && ! command_exists wget; then
    err "Neither curl nor wget found — cannot install nvm."
    return 1
  fi

  # Install nvm
  export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
  local nvm_install_url="https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh"
  if [[ ! -s "$NVM_DIR/nvm.sh" ]]; then
    info "Installing nvm..."
    if command_exists curl; then
      if ! curl -fsSL "$nvm_install_url" | bash; then
        warn "nvm installer download or execution failed."
        return 1
      fi
    else
      if ! wget -qO- "$nvm_install_url" | bash; then
        warn "nvm installer download or execution failed."
        return 1
      fi
    fi
  fi

  # Clear conflicting npm prefix env vars and user config before sourcing nvm
  # or switching Node versions so nvm_die_on_prefix (exit 11) does not abort.
  [[ -s "$NVM_DIR/nvm.sh" ]] && clear_nvm_conflicting_npm_prefix

  # Load nvm and select Node.js LTS with nounset temporarily disabled: nvm.sh
  # references unset variables internally and aborts under `set -u`.
  local nounset_was_on=false
  if [[ "$-" == *u* ]]; then
    nounset_was_on=true
    set +u
  fi

  local nvm_rc=0
  if [[ -s "$NVM_DIR/nvm.sh" ]]; then
    # shellcheck disable=SC1091
    . "$NVM_DIR/nvm.sh" || nvm_rc=$?
  else
    nvm_rc=1
  fi

  if [[ "$nvm_rc" -ne 0 ]] || ! command_exists nvm; then
    [[ "$nounset_was_on" == true ]] && set -u
    warn "nvm installation did not load correctly."
    return 1
  fi

  info "Installing Node.js LTS via nvm..."
  if ! nvm install --lts || ! nvm use --lts; then
    [[ "$nounset_was_on" == true ]] && set -u
    warn "nvm failed to install or activate Node.js LTS."
    return 1
  fi
  [[ "$nounset_was_on" == true ]] && set -u

  if npm install -g @anthropic-ai/claude-code; then
    ok "Claude Code installed via nvm + npm."
    return 0
  fi

  warn "nvm + npm install failed."
  return 1
}

# =============================================================================
# Configuration
# =============================================================================
api_key_has_control_chars() {
  has_control_chars "$1"
}

api_key_is_blank() {
  local key="$1"
  (
    export LC_ALL=C
    # Strip ASCII whitespace and UTF-8 encodings of Unicode whitespace plus
    # BOM (U+00A0, U+1680, U+2000..U+200A, U+2028, U+2029, U+202F, U+205F,
    # U+3000, U+FEFF) from the front; if nothing remains, the key is blank.
    trimmed="$key"
    while [[ -n "$trimmed" ]]; do
      case "$trimmed" in
        [[:space:]]*)
          trimmed="${trimmed:1}"
          ;;
        $'\xc2'$'\xa0'*)
          trimmed="${trimmed:2}"
          ;;
        $'\xe1'$'\x9a'$'\x80'*|\
        $'\xe2'$'\x80'$'\x80'*|$'\xe2'$'\x80'$'\x81'*|$'\xe2'$'\x80'$'\x82'*|\
        $'\xe2'$'\x80'$'\x83'*|$'\xe2'$'\x80'$'\x84'*|$'\xe2'$'\x80'$'\x85'*|\
        $'\xe2'$'\x80'$'\x86'*|$'\xe2'$'\x80'$'\x87'*|$'\xe2'$'\x80'$'\x88'*|\
        $'\xe2'$'\x80'$'\x89'*|$'\xe2'$'\x80'$'\x8a'*|\
        $'\xe2'$'\x80'$'\xa8'*|$'\xe2'$'\x80'$'\xa9'*|$'\xe2'$'\x80'$'\xaf'*|\
        $'\xe2'$'\x81'$'\x9f'*|$'\xe3'$'\x80'$'\x80'*|$'\xef'$'\xbb'$'\xbf'*)
          trimmed="${trimmed:3}"
          ;;
        *)
          exit 1
          ;;
      esac
    done
    exit 0
  )
}

claude_profile_dir() {
  local LC_ALL=C
  if [[ -z "${CLAUDE_CONFIG_DIR+x}" ]]; then
    printf '%s\n' "$HOME/.claude"
    return 0
  fi
  # Relative overrides can point to a different profile after changing cwd.
  [[ "$CLAUDE_CONFIG_DIR" == /* ]] || return 1
  if [[ "$CLAUDE_CONFIG_DIR" != *[![:print:]]* ]]; then
    printf '%s\n' "$CLAUDE_CONFIG_DIR"
    return 0
  fi
  # Claude Code normalizes a profile name to NFC. On Linux the two
  # spellings can refer to different directories. Reject controls and
  # undecodable bytes before returning a path via command substitution.
  command_exists python3 || return 1
  python3 -I -X utf8 -c '
import sys, unicodedata
path = sys.argv[1]
if any(unicodedata.category(c) in ("Cc", "Cs") for c in path):
    sys.exit(1)
sys.stdout.buffer.write(unicodedata.normalize("NFC", path).encode("utf-8"))' "$CLAUDE_CONFIG_DIR"
}

write_config() {
  local api_key="${CLAUDE_API_KEY:-}"

  if [[ -z "$api_key" ]]; then
    echo ""
    # A closed stdin (non-interactive run) makes read return non-zero on EOF;
    # under `set -e` that used to abort the whole install. Keep whatever was
    # read and fall through to the skip path below.
    read -rp "Enter your DashScope API Key: " api_key || true
  fi

  if [[ -z "$api_key" ]]; then
    # Skipping the configuration is a supported outcome, not a failure: the
    # caller runs under `set -e`, so returning non-zero here would abort the
    # remaining install steps (tokenless plugin, final banner).
    warn "No API key provided — skipping configuration."
    return 0
  fi

  # API keys copied from a web page often carry a leading or trailing ASCII
  # space.  Trim only U+0020 here so spaces inside a key stay unchanged and
  # other whitespace still reaches the existing validation below.
  api_key="${api_key#"${api_key%%[! ]*}"}"
  api_key="${api_key%"${api_key##*[! ]}"}"

  local config_dir
  if ! config_dir="$(claude_profile_dir)" || [[ "$config_dir" != /* ]]; then
    CONFIG_WRITE_FAILED=true
    err "CLAUDE_CONFIG_DIR needs an absolute path without controls and Python 3 for non-ASCII names. Unset it to use ~/.claude."
    return 0
  fi
  local settings_file="${config_dir%/}/settings.json"

  # Reject control characters and whitespace-only keys before creating the directory
  # or branching on python3: writing either produces a broken ANTHROPIC_AUTH_TOKEN
  # (invalid HTTP header value or blank token) and would rotate a working config.
  if api_key_has_control_chars "$api_key"; then
    CONFIG_WRITE_FAILED=true
    warn "CLAUDE_API_KEY contains control characters — leaving $settings_file untouched."
    warn "Remove newlines, tabs, or other control characters from the key, then re-run --config."
    return 0
  fi
  if api_key_is_blank "$api_key"; then
    CONFIG_WRITE_FAILED=true
    warn "CLAUDE_API_KEY is blank (whitespace-only) — leaving $settings_file untouched."
    warn "Provide a non-empty API key, then re-run --config."
    return 0
  fi

  # A regular file or an unwritable parent makes mkdir fail;
  # under `set -e` that used to abort the whole install before the tokenless
  # step and the final banner. Report it like the other configuration
  # failures and let the caller finish.
  if ! (umask 077 && mkdir -p "$config_dir") 2>/dev/null; then
    CONFIG_WRITE_FAILED=true
    err "$config_dir could not be created (not a usable directory) — leaving the API configuration unwritten."
    return 0
  fi

  # The four keys go into the document the user already has, not over it: this
  # file carries their permissions, hooks and status line, and "Also write ..."
  # in --help means a merge. Without a JSON parser there is nothing that can
  # merge, so a host with any existing entry (regular file, valid symlink,
  # directory, or special file) keeps it untouched; only an absent path or
  # dangling symlink is replaced with a fresh settings document.
  if ! command_exists python3; then
    if [[ -e "$settings_file" ]]; then
      CONFIG_WRITE_FAILED=true
      if [[ -f "$settings_file" ]]; then
        warn "python3 not found — leaving $settings_file untouched."
        warn "Install python3, or merge the four env keys by hand, then re-run --config."
      else
        warn "$settings_file exists and is not a regular file — leaving it untouched."
        warn "Remove or replace $settings_file with a regular JSON file, then re-run --config."
      fi
      return 0
    fi
    # Nothing to merge into: escape `"` and `\` so the document stays parseable.
    local escaped_key
    escaped_key="$(printf '%s' "$api_key" | sed 's/[\"]/\\&/g')"
    # Stage privately (umask 077 + mktemp) and rename into place so the
    # cleartext token is never created world-readable, never written through a
    # dangling symlink at settings.json, and never left half-written.
    local tmp_settings=""
    if ! tmp_settings="$(umask 077 && mktemp "${config_dir%/}/.settings.json.XXXXXX")"; then
      CONFIG_WRITE_FAILED=true
      err "Failed to update $settings_file"
      return 0
    fi
    TMP_PATHS+=("$tmp_settings")
    if ! (
      umask 077
      cat > "$tmp_settings" <<JSONEOF
{
  "env": {
    "ANTHROPIC_BASE_URL": "https://dashscope.aliyuncs.com/apps/anthropic",
    "ANTHROPIC_AUTH_TOKEN": "${escaped_key}",
    "ANTHROPIC_MODEL": "qwen3-coder-plus",
    "ANTHROPIC_SMALL_FAST_MODEL": "qwen3-coder-plus"
  }
}
JSONEOF
    ); then
      rm -f "$tmp_settings"
      CONFIG_WRITE_FAILED=true
      err "Failed to update $settings_file"
      return 0
    fi
    # Re-check right before rename so mv -f cannot move the staged secret file
    # inside a directory or clobber an entry created concurrently.
    if [[ ! -d "$settings_file" && ! -e "$settings_file" ]] && mv -f "$tmp_settings" "$settings_file"; then
      ok "Configuration written to $settings_file"
      return 0
    fi
    rm -f "$tmp_settings"
    CONFIG_WRITE_FAILED=true
    err "Failed to update $settings_file"
    return 0
  fi

  # The helper copies the original just before it replaces the file, so a
  # document it refuses to merge never leaves a pointless .bak behind.
  local backup=""
  if [[ -f "$settings_file" ]]; then
    backup="$settings_file.bak.$(date +%s)"
  fi

  local merge_rc=0
  CLAUDE_SETTINGS_API_KEY="$api_key" python3 - "$settings_file" "$backup" <<'PYEOF' || merge_rc=$?
import json
import math
import os
import signal
import stat
import sys
import tempfile
from decimal import Decimal, InvalidOperation


def _terminate(signum, _frame):
    signal.signal(signum, signal.SIG_IGN)
    raise SystemExit(128 + signum)


for _name in ("SIGHUP", "SIGTERM"):
    _sig = getattr(signal, _name, None)
    if _sig is not None:
        try:
            signal.signal(_sig, _terminate)
        except (OSError, ValueError):
            pass


path = sys.argv[1]
backup = sys.argv[2] if len(sys.argv) > 2 else ""
# The key travels in the environment, not in argv: /proc/<pid>/cmdline is
# world-readable, while /proc/<pid>/environ is restricted to the same user.
# Read raw UTF-8 bytes when available so LC_ALL=C without locale coercion still
# decodes Unicode whitespace/C1 controls instead of surrogate-escaping them.
raw_api_key = os.environb.get(b"CLAUDE_SETTINGS_API_KEY") if hasattr(os, "environb") else None
if raw_api_key is not None:
    try:
        api_key = raw_api_key.decode("utf-8")
    except UnicodeDecodeError:
        print("CLAUDE_API_KEY is not valid UTF-8", file=sys.stderr)
        sys.exit(4)
else:
    api_key = os.environ["CLAUDE_SETTINGS_API_KEY"]


def publish_backup(staging, target):
    # A second run can share the timestamp. Publish complete bytes without
    # replacing another run's backup, even when both writers start together.
    candidate = target
    suffix = 0
    while True:
        try:
            os.link(staging, candidate)
            return candidate
        except FileExistsError:
            suffix += 1
            candidate = f"{target}.{suffix}"


def write_staged(
    target, mode, writer, final_mode=0o600, *, is_backup=False, before_replace=None
):
    target_dir = os.path.dirname(target) or "."
    fd = None
    staging = None
    try:
        fd, staging = tempfile.mkstemp(
            dir=target_dir,
            prefix=f".{os.path.basename(target)}.",
            suffix=".tmp",
        )
        open_kwargs = {"encoding": "utf-8"} if "b" not in mode else {}
        with os.fdopen(fd, mode, **open_kwargs) as handle:
            fd = None
            writer(handle)
            handle.flush()
            if final_mode != 0o600 and hasattr(os, "fchmod"):
                try:
                    os.fchmod(handle.fileno(), final_mode)
                except OSError:
                    pass
            os.fsync(handle.fileno())
        if final_mode != 0o600 and not hasattr(os, "fchmod"):
            try:
                os.chmod(staging, final_mode)
            except OSError:
                pass
        if before_replace is not None:
            before_replace()
        if is_backup and not os.path.islink(target):
            return publish_backup(staging, target)
        os.replace(staging, target)
        staging = None
        return target
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if staging is not None:
            try:
                os.unlink(staging)
            except OSError:
                pass


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def _reject_nonfinite(_token):
    raise ValueError("non-finite JSON number")


def _finite_float(token):
    # 1e400 is valid JSON, but Python reads it as inf and would save Infinity.
    value = float(token)
    if not math.isfinite(value):
        _reject_nonfinite(token)
    # The rewrite must not change a number the user wrote, as in setup-mcp and
    # the OpenClaw installer. Binary 0.1 is inexact, but json.dump writes 0.1
    # again, so compare the decimal values as written.
    try:
        original = Decimal(token)
    except InvalidOperation:
        raise ValueError("JSON number would lose precision") from None
    if original != Decimal(json.dumps(value)):
        raise ValueError("JSON number would lose precision")
    return value


def _validate_unicode(document):
    # JSON \uXXXX escapes can decode to lone surrogates even in ASCII input;
    # walk iteratively so valid deep structures do not hit recursion limits.
    pending = [document]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError("unpaired Unicode surrogate") from None


def settings_state():
    # Keep working dotfile links. A dangling link is itself the destination.
    target = (
        os.path.realpath(path)
        if os.path.islink(path) and os.path.exists(path)
        else path
    )
    try:
        entry = os.lstat(target)
    except FileNotFoundError:
        return target, None
    return target, (entry.st_dev, entry.st_ino, entry.st_mode, entry.st_ctime_ns)


def merge():
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in api_key):
        print("CLAUDE_API_KEY contains control characters", file=sys.stderr)
        sys.exit(4)
    if not api_key or all(ch.isspace() or ch == "\ufeff" for ch in api_key):
        print("CLAUDE_API_KEY is blank (whitespace-only)", file=sys.stderr)
        sys.exit(4)
    raw_existing = None
    try:
        original_state = settings_state()
        info = os.stat(path)
    except FileNotFoundError:
        # An absent path (or a dangling symlink) has nothing to merge into.
        info = None
    except OSError as error:
        print(f"cannot read {path}: {error}", file=sys.stderr)
        sys.exit(3)
    if info is not None and not stat.S_ISREG(info.st_mode):
        # open() blocks forever on a FIFO and raises on a directory; refuse
        # before touching the path, like the no-python3 branch does.
        print(f"{path} is not a regular file", file=sys.stderr)
        sys.exit(3)
    try:
        with open(path, "rb") as handle:
            raw_existing = handle.read()
        document = json.loads(
            raw_existing.decode("utf-8-sig"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_nonfinite,
            parse_float=_finite_float,
        )
        _validate_unicode(document)
    except FileNotFoundError:
        document = {}
    except (OSError, ValueError) as error:
        # A document we cannot read is not ours to drop, and overwriting it is what
        # this fix exists to stop: report and let the caller keep it.
        print(f"cannot read {path}: {error}", file=sys.stderr)
        sys.exit(3)
    if not isinstance(document, dict):
        print(f"{path} is not a JSON object", file=sys.stderr)
        sys.exit(3)
    env = document.get("env")
    if env is None:
        # Missing or null: there is nothing of the user's to lose.
        env = {}
        document["env"] = env
    elif not isinstance(env, dict):
        # Replacing it would drop what the user wrote. Name only the type:
        # the value may be a token.
        print(
            f"env in {path} is not a JSON object (got {type(env).__name__})",
            file=sys.stderr,
        )
        sys.exit(3)
    env["ANTHROPIC_BASE_URL"] = "https://dashscope.aliyuncs.com/apps/anthropic"
    env["ANTHROPIC_AUTH_TOKEN"] = api_key
    env["ANTHROPIC_MODEL"] = "qwen3-coder-plus"
    env["ANTHROPIC_SMALL_FAST_MODEL"] = "qwen3-coder-plus"

    target = original_state[0]
    keep_mode = stat.S_IMODE(info.st_mode) if info is not None else 0o600

    def check_settings():
        if settings_state() == original_state:
            if raw_existing is None:
                return
            # A same-size edit can share the old timestamp.
            with open(target, "rb") as current:
                if current.read(len(raw_existing) + 1) == raw_existing:
                    return
        raise RuntimeError("settings changed during the merge. Retry --config.")

    def publish_existing_backup():
        check_settings()
        if backup and raw_existing is not None:
            # This backup is our artifact holding the rotated key in cleartext:
            # stage privately (0600 from creation) and publish only after the
            # replacement settings file is fully written and fsynced, so a
            # failed staging step never leaves a spurious backup behind.
            backup_path = write_staged(
                backup, "wb", lambda handle: handle.write(raw_existing), is_backup=True
            )
            print(f"Existing settings backed up to {backup_path}")
            # A second writer can finish while the backup is being synced.
            check_settings()

    def dump_settings(handle):
        json.dump(
            document, handle, indent=2, ensure_ascii=False, allow_nan=False
        )
        handle.write("\n")

    write_staged(
        target,
        "w",
        dump_settings,
        final_mode=keep_mode,
        before_replace=publish_existing_backup,
    )
    print(f"merged the DashScope env block into {path}")


try:
    merge()
except SystemExit:
    raise
except Exception as error:  # one actionable line beats a traceback in the terminal
    print(f"failed to update {path}: {error}", file=sys.stderr)
    sys.exit(1)
PYEOF

  case "$merge_rc" in
    0) ok "Configuration written to $settings_file" ;;
    3) CONFIG_WRITE_FAILED=true; warn "left $settings_file untouched — it is not a JSON document this script can merge into." ;;
    4) CONFIG_WRITE_FAILED=true; warn "left $settings_file untouched — CLAUDE_API_KEY is invalid." ;;
    *) CONFIG_WRITE_FAILED=true; err "Failed to update $settings_file (python3 exited $merge_rc)"; return 0 ;;
  esac
}

# =============================================================================
# Tokenless Plugin Installation
# =============================================================================
find_tokenless_adapter_dir() {
  local candidates=(
    "${ANOLISA_TOKENLESS_ADAPTER_DIR:-}"
    "/usr/share/anolisa/adapters/tokenless"
    "$HOME/.local/share/anolisa/adapters/tokenless"
  )
  # Source tree layout relative to this script
  local script_dir
  script_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
  candidates+=("$script_dir/../../../../tokenless/adapters/tokenless")

  local first_incomplete=""
  for candidate in "${candidates[@]}"; do
    [ -n "$candidate" ] || continue
    [ -d "$candidate" ] && [ -f "$candidate/manifest.json" ] || continue
    if [ -f "$candidate/claude-code/scripts/install.sh" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
    [ -n "$first_incomplete" ] || first_incomplete="$candidate"
  done
  if [ -n "$first_incomplete" ]; then
    printf '%s\n' "$first_incomplete"
    return 0
  fi
  return 1
}

install_tokenless_plugin() {
  if [[ "$SKIP_TOKENLESS" == true ]]; then
    info "Skipping tokenless plugin (--skip-tokenless)"
    return 0
  fi

  info "Installing tokenless Claude Code plugin..."

  local adapter_dir
  adapter_dir="$(find_tokenless_adapter_dir)" || {
    warn "tokenless adapter not found — skipping tokenless plugin installation."
    info "Install tokenless first, then run: make -C src/tokenless claude-code-install"
    return 0
  }

  local install_script="$adapter_dir/claude-code/scripts/install.sh"
  if [[ ! -f "$install_script" ]]; then
    warn "tokenless install script not found: $install_script"
    return 0
  fi

  info "tokenless adapter: $adapter_dir"
  if ANOLISA_ADAPTER_DIR="$adapter_dir" \
     ANOLISA_COMPONENT="tokenless" \
     ANOLISA_TARGET="claude-code" \
     bash "$install_script"; then
    ok "tokenless Claude Code plugin installed"
  else
    warn "tokenless plugin installation failed (non-fatal)"
    info "You can install it later with:"
    info "  ANOLISA_ADAPTER_DIR=$adapter_dir bash $install_script"
  fi
}

# =============================================================================
# Main
# =============================================================================
main() {
  parse_args "$@"
  validate_home_dir

  echo ""
  echo "============================================"
  echo "  Claude Code Installer for Linux"
  echo "============================================"
  echo ""

  # Step 0: Check OS
  check_alinux

  # Step 1: Install system deps
  install_sys_deps

  # Step 2: Try each install method in order
  if try_native_install; then
    :
  elif try_npm_install; then
    :
  elif try_nvm_install; then
    :
  else
    err "All installation methods failed."
    err "Please check your network connection and try again."
    err "For manual installation, visit: https://code.claude.com/docs/en/setup"
    exit 1
  fi

  # Step 3: Verify
  echo ""
  info "Verifying installation..."
  local claude_path
  claude_path=$(command -v claude || true)
  if [[ -z "$claude_path" ]] && is_cli_file "$HOME/.local/bin/claude"; then
    ensure_path "$HOME/.local/bin"
    claude_path="$HOME/.local/bin/claude"
  fi
  if [[ -n "$claude_path" ]]; then
    ok "claude found at: $claude_path"
    local claude_version=""
    if claude_version="$("$claude_path" --version 2>/dev/null)"; then
      claude_version="${claude_version%%$'\n'*}"
      claude_version="${claude_version%$'\r'}"
      if [[ "$claude_version" =~ ^v?[0-9]+([.][0-9]+)+([.-][0-9A-Za-z]+)*([[:space:]]+\(.*\))?$ ]]; then
        printf '%s\n' "$claude_version"
        ok "Version check passed."
      else
        warn "Version check failed (unexpected output: $claude_version); recheck after restarting your shell."
      fi
    else
      warn "Version check failed (exit $?); recheck after restarting your shell."
    fi
  else
    warn "claude binary not found in PATH. You may need to restart your shell."
    warn "Try: source ~/.bashrc && claude --version"
  fi

  # Step 4: Config
  if [[ "$WRITE_CONFIG" == true ]]; then
    echo ""
    info "Writing API configuration..."
    write_config
  fi

  # Step 6: Install tokenless plugin
  install_tokenless_plugin

  echo ""
  if [[ "$CONFIG_WRITE_FAILED" == true ]]; then
    err "Finished, but the API configuration was not written; see the error above."
    exit 1
  fi
  ok "Done! Run 'claude' to get started."
  echo ""
}

main "$@"
