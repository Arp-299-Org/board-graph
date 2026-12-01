#!/usr/bin/env bash
set -euo pipefail

PROJECT=""
PROVIDER=""
MODEL="${BOARD_GRAPH_MODEL:-}"
THINKING="${BOARD_GRAPH_THINKING:-${BOARD_GRAPH_EFFORT:-}}"
PROMPT_FILE=""
SERVE_URL="http://127.0.0.1:8000"
LOG_FILE=""

usage() {
  cat >&2 <<'EOF'
Usage: run_benchmark_agent.sh --project DIR --provider NAME --prompt-file FILE [--model NAME] [--thinking LEVEL] [--serve-url URL] [--log FILE] -- CMD...
EOF
  exit 2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECT="$2"; shift 2 ;;
    --provider) PROVIDER="$2"; shift 2 ;;
    --model) MODEL="$2"; shift 2 ;;
    --thinking) THINKING="$2"; shift 2 ;;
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

# Best-effort auto-detection of --model / --effort / model_reasoning_effort from wrapped command
cmd_args=("$@")
for ((i = 0; i < ${#cmd_args[@]}; i++)); do
  arg="${cmd_args[$i]}"
  next="${cmd_args[$((i + 1))]:-}"
  if [[ -z "$MODEL" ]]; then
    case "$arg" in
      --model) [[ -n "$next" ]] && MODEL="$next" ;;
      --model=*) MODEL="${arg#--model=}" ;;
    esac
  fi
  if [[ -z "$THINKING" ]]; then
    case "$arg" in
      --effort|--thinking) [[ -n "$next" ]] && THINKING="$next" ;;
      --effort=*) THINKING="${arg#--effort=}" ;;
      --thinking=*) THINKING="${arg#--thinking=}" ;;
      model_reasoning_effort=*) THINKING="${arg#model_reasoning_effort=}" ;;
    esac
  fi
done

TOOL_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BG_BIN="${BOARD_GRAPH_BIN:-board-graph}"
if ! command -v "$BG_BIN" >/dev/null 2>&1; then
  BG_BIN="${TOOL_ROOT}/scripts/board_graph_cli.py"
fi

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
  if [[ -n "$MODEL" ]]; then
    args+=(--model "$MODEL")
  fi
  if [[ -n "$THINKING" ]]; then
    args+=(--thinking "$THINKING")
  fi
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
