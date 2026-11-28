#!/usr/bin/env bash
set -euo pipefail

PROJECT=""
PROVIDER=""
PROMPT_FILE=""
SERVE_URL="http://127.0.0.1:8000"
LOG_FILE=""

usage() {
  cat >&2 <<'EOF'
Usage: run_benchmark_agent.sh --project DIR --provider NAME --prompt-file FILE [--serve-url URL] [--log FILE] -- CMD...
EOF
  exit 2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECT="$2"; shift 2 ;;
    --provider) PROVIDER="$2"; shift 2 ;;
    --prompt-file) PROMPT_FILE="$2"; shift 2 ;;
    --serve-url) SERVE_URL="$2"; shift 2 ;;
    --log) LOG_FILE="$2"; shift 2 ;;
    --) shift; break ;;
    -h|--help) usage ;;
    *) echo "Unknown flag: $1" >&2; usage ;;
  esac
done

[[ -n "$PROJECT" && -n "$PROVIDER" && -n "$PROMPT_FILE" && $# -gt 0 ]] || usage
[[ -f "$PROMPT_FILE" ]] || { echo "Missing prompt file: $PROMPT_FILE" >&2; exit 2; }

TOOL_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BG_BIN="${BOARD_GRAPH_BIN:-board-graph}"
if ! command -v "$BG_BIN" >/dev/null 2>&1; then
  BG_BIN="${TOOL_ROOT}/scripts/board_graph_cli.py"
fi

export DISPLAY="${DISPLAY:-:99}"
export LIBGL_ALWAYS_SOFTWARE="${LIBGL_ALWAYS_SOFTWARE:-1}"
export KICAD_IPC_PYTHON="${KICAD_IPC_PYTHON:-/opt/board-graph/.venv-kicad-ipc/bin/python}"
if [[ "$PROVIDER" == "claude" ]]; then
  # Prevent Claude Code non-interactive print mode from killing long subagents at 10m.
  export CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS="${CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS:-0}"
fi

report_status() {
  local state="$1"
  local rc="${2:-}"
  local note="${3:-}"
  local args=(runner-status --project "$PROJECT" --state "$state" --provider "$PROVIDER" --pid "$$" --notify-url "$SERVE_URL")
  if [[ -n "$rc" ]]; then
    args+=(--exit-code "$rc")
  fi
  if [[ -n "$note" ]]; then
    args+=(--note "$note")
  fi
  if [[ "$BG_BIN" == *.py ]]; then
    python3 "$BG_BIN" "${args[@]}" >/dev/null 2>&1 || true
  else
    "$BG_BIN" "${args[@]}" >/dev/null 2>&1 || true
  fi
}

cleanup() {
  local rc=$?
  report_status exited "$rc" "runner exited with code $rc"
  exit "$rc"
}
trap cleanup EXIT

cd "$PROJECT"
report_status running "" "runner started"

if [[ -n "$LOG_FILE" ]]; then
  mkdir -p "$(dirname "$LOG_FILE")"
  "$@" <"$PROMPT_FILE" 2>&1 | tee "$LOG_FILE"
else
  "$@" <"$PROMPT_FILE"
fi
