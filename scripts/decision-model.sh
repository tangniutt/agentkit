#!/usr/bin/env bash
# C-24 decision model: start/stop the local llama.cpp server used by the eval and by [decision_model].
#
#   scripts/decision-model.sh start|stop|status
#
# Not a resident service. The box auto-pauses after 30 min idle and a start costs seconds, so the
# server is started on demand and stopped when the eval ends. Localhost only: it binds 127.0.0.1 and
# is never published. No API key: a loopback listener is not exposed beyond the box.
#
# Model    Qwen2.5-1.5B-Instruct GGUF Q4_K_M (Apache-2.0), public repo Qwen/Qwen2.5-1.5B-Instruct-GGUF
#          file qwen2.5-1.5b-instruct-q4_k_m.gguf, 1117320736 bytes,
#          sha256 6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e
# Fallback Qwen2.5-0.5B-Instruct GGUF Q4_K_M (same repo family), only if 1.5B misses the seat
#          deadline; file qwen2.5-0.5b-instruct-q4_k_m.gguf, 491400032 bytes,
#          sha256 74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db
#          Select it with DECISION_MODEL=0.5b; the default stays 1.5b.
# Runtime  llama.cpp build b13093 (v1.1.1), prebuilt llama-b13093-bin-ubuntu-x64.tar.gz
# Port     8089 (fixed so the eval's `[decision_model] endpoint` is stable)
# Flags    -m <model> --host 127.0.0.1 --port 8089 -c 8192 -t 4 -b 256 -ub 128 --no-webui --jinja
#          -c 8192 serves the seats' own input bound (decision.MAX_INPUT_CHARS = 24000 chars; a
#          dispatch brief at that size is ~4-6k tokens). A prompt still over context returns HTTP 400,
#          which the client turns into an http_error fallback, so the original flow runs.
#          -t 4 matches the box's 4 vCPU; -b/-ub 256/128 keeps a one-shot JSON answer's prefill short.
#          --jinja uses the model's own Qwen chat template. --no-webui leaves the UI off.
#
# Environment overrides (eval only): DECISION_MODEL_DIR (default /data/workspace/models),
# DECISION_LLAMA_DIR (default /data/workspace/llama.cpp), DECISION_MODEL_PORT (default 8089),
# DECISION_MODEL=1.5b|0.5b (default 1.5b).
set -euo pipefail

MODEL_DIR="${DECISION_MODEL_DIR:-/data/workspace/models}"
LLAMA_DIR="${DECISION_LLAMA_DIR:-/data/workspace/llama.cpp}"
PORT="${DECISION_MODEL_PORT:-8089}"
case "${DECISION_MODEL:-1.5b}" in
  1.5b) MODEL="$MODEL_DIR/qwen2.5-1.5b-instruct-q4_k_m.gguf" ;;
  0.5b) MODEL="$MODEL_DIR/qwen2.5-0.5b-instruct-q4_k_m.gguf" ;;
  *) echo "DECISION_MODEL must be 1.5b or 0.5b" >&2; exit 64 ;;
esac
BIN="$LLAMA_DIR/llama-b13093/llama-server"
LOG="$LLAMA_DIR/llama-server-$PORT.log"
PIDFILE="$LLAMA_DIR/llama-server-$PORT.pid"
HOST=127.0.0.1

health() {  # health of a server on $PORT: prints the HTTP status, or nothing when refused
  curl -s -o /dev/null -w '%{http_code}' --max-time 2 "http://$HOST:$PORT/health" 2>/dev/null || true
}

running() {  # pid of a live server we started, or empty
  [ -f "$PIDFILE" ] || return 1
  local pid
  pid="$(cat "$PIDFILE" 2>/dev/null || true)"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && printf '%s' "$pid"
}

case "${1:-}" in
  start)
    if pid="$(running)"; then
      echo "already running: pid $pid, http://$HOST:$PORT"
      exit 0
    fi
    [ -f "$MODEL" ] || { echo "model missing: $MODEL" >&2; exit 2; }
    [ -x "$BIN" ] || { echo "llama-server missing: $BIN" >&2; exit 2; }
    mkdir -p "$LLAMA_DIR"
    # shellcheck disable=SC2086
    nohup "$BIN" \
      -m "$MODEL" \
      --host "$HOST" --port "$PORT" \
      -c 8192 -t 4 -b 256 -ub 128 \
      --no-webui --jinja \
      >"$LOG" 2>&1 &
    pid=$!
    echo "$pid" >"$PIDFILE"
    # Cold start = process spawn + mmap of the 1.1 GiB GGUF + weight load + first token. Report it.
    started=$(date +%s%N)
    for _ in $(seq 1 120); do
      if [ "$(health)" = "200" ]; then
        ms=$(( ($(date +%s%N) - started) / 1000000 ))
        echo "started: pid $pid, http://$HOST:$PORT, cold-start ${ms}ms"
        exit 0
      fi
      kill -0 "$pid" 2>/dev/null || { echo "server exited; see $LOG" >&2; tail -20 "$LOG" >&2; exit 1; }
      sleep 0.25
    done
    echo "server did not become healthy within 30s; see $LOG" >&2
    exit 1
    ;;
  stop)
    if pid="$(running)"; then
      kill "$pid" 2>/dev/null || true
      for _ in $(seq 1 40); do kill -0 "$pid" 2>/dev/null || break; sleep 0.25; done
      kill -9 "$pid" 2>/dev/null || true
      echo "stopped: pid $pid"
    else
      echo "not running"
    fi
    rm -f "$PIDFILE"
    ;;
  status)
    if pid="$(running)"; then
      echo "running: pid $pid, http://$HOST:$PORT, health $(health)"
    else
      echo "not running"
    fi
    ;;
  *)
    echo "usage: $0 start|stop|status" >&2
    exit 64
    ;;
esac
