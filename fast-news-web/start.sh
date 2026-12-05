#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
export FAST_NEWS_ENGINE_DIR="${FAST_NEWS_ENGINE_DIR:-$(dirname "$PWD")}"
export FAST_NEWS_WEB_PORT="${FAST_NEWS_WEB_PORT:-8790}"
pidfile="$PWD/.web.pid"
running(){ [[ -f "$pidfile" ]] && read -r pid < "$pidfile" && [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null && [[ "$(readlink -f "/proc/$pid/cwd" 2>/dev/null)" == "$PWD" ]] && grep -azFxq "$PWD/app.py" "/proc/$pid/cmdline" 2>/dev/null; }
start(){ if running; then echo "Already running: http://127.0.0.1:$FAST_NEWS_WEB_PORT"; return; fi
command -v uv >/dev/null || { echo 'Install uv first'; return 1; }
[[ -f "$FAST_NEWS_ENGINE_DIR/pyproject.toml" ]] || { echo "Engine missing: $FAST_NEWS_ENGINE_DIR"; return 1; }
if [[ ! -x "$FAST_NEWS_ENGINE_DIR/.venv/bin/fast-news" ]]; then (cd "$FAST_NEWS_ENGINE_DIR" && uv sync --locked); fi
nohup "$FAST_NEWS_ENGINE_DIR/.venv/bin/python" "$PWD/app.py" >>web.log 2>&1 </dev/null &
local p=$!; echo "$p" > "$pidfile"
for i in {1..30}; do if ! running; then break; fi; if curl -fsS "http://127.0.0.1:$FAST_NEWS_WEB_PORT/health" >/dev/null 2>&1; then echo "Started: http://127.0.0.1:$FAST_NEWS_WEB_PORT"; return; fi; sleep 0.2; done
echo 'Startup failed; inspect web.log'; stop; return 1; }
stop(){ if running; then kill "$pid"; for i in {1..30}; do if ! running; then break; fi; sleep 0.2; done; if running; then echo 'Process still running'; return 1; fi; fi; rm -f "$pidfile"; echo 'Stopped'; }
status(){ if running; then echo "Running PID $pid: http://127.0.0.1:$FAST_NEWS_WEB_PORT"; else echo 'Stopped'; fi; }
action="${1:-}"; if [[ -z "$action" ]]; then echo '1) Start  2) Stop  3) Restart  4) Status  5) Logs  0) Exit'; read -rp 'Select: ' action; fi
case "$action" in 1|start) start;; 2|stop) stop;; 3|restart) stop; start;; 4|status) status;; 5|logs) tail -n 50 web.log;; 0|exit) exit 0;; *) echo 'Usage: ./start.sh [start|stop|restart|status|logs]'; exit 1;; esac
