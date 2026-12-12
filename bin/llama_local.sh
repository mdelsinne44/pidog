#!/bin/bash
# llama-server à la demande pour PiDog.
#
#   llama_local.sh start    démarre le serveur s'il ne tourne pas et attend
#                           qu'il soit prêt (max 40 s)
#   llama_local.sh stop     l'arrête
#   llama_local.sh touch    marque une utilisation (repousse l'arrêt auto)
#   llama_local.sh status   {"ok":true|false}
#
# Un garde-fou détaché arrête le serveur après PIDOG_LLAMA_IDLE secondes sans
# appel : sur un Pi 4 2 Go, garder ~500 Mo de modèle en permanence provoque du
# swap. Coût au repos : zéro.

set -u

BIN=${PIDOG_LLAMA_BIN:-/home/utilisateur/src/llama.cpp/build/bin/llama-server}
MODEL=${PIDOG_LLAMA_MODEL:-/home/utilisateur/models/llm-local/qwen2.5-0.5b-instruct-q4_k_m.gguf}
PORT=${PIDOG_LLAMA_PORT:-8080}
CTX=${PIDOG_LLAMA_CTX:-1024}
THREADS=${PIDOG_LLAMA_THREADS:-3}
IDLE=${PIDOG_LLAMA_IDLE:-300}

STATE=/tmp/pidog_llama
PIDFILE=$STATE/pid.pid
USEFILE=$STATE/last_use
LOG=$STATE/server.log
mkdir -p "$STATE"

server_pid() {
  [ -f "$PIDFILE" ] || return 1
  local pid
  pid=$(cat "$PIDFILE" 2>/dev/null)
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  echo "$pid"
}

healthy() {
  curl -s -m 2 "http://127.0.0.1:${PORT}/health" 2>/dev/null | grep -q '"ok"'
}

watchdog() {
  nohup env PIDFILE="$PIDFILE" USEFILE="$USEFILE" IDLE="$IDLE" \
    bash -c '
      while :; do
        sleep 30
        pid=$(cat "$PIDFILE" 2>/dev/null)
        [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null || exit 0
        now=$(date +%s)
        last=$(stat -c %Y "$USEFILE" 2>/dev/null || echo 0)
        if [ $((now - last)) -gt "$IDLE" ]; then
          kill "$pid" 2>/dev/null
          rm -f "$PIDFILE"
          exit 0
        fi
      done' > /dev/null 2>&1 &
}

do_start() {
  if ! server_pid > /dev/null; then
    [ -x "$BIN" ] || { echo "llama-server introuvable : $BIN" >&2; return 1; }
    [ -f "$MODEL" ] || { echo "modele introuvable : $MODEL" >&2; return 1; }
    nohup "$BIN" -m "$MODEL" --host 127.0.0.1 --port "$PORT" \
      -c "$CTX" -t "$THREADS" --no-warmup > "$LOG" 2>&1 &
    echo $! > "$PIDFILE"
    watchdog
  fi
  touch "$USEFILE"
  for _ in $(seq 1 40); do
    if healthy; then touch "$USEFILE"; return 0; fi
    sleep 1
  done
  return 1
}

do_stop() {
  local pid
  if pid=$(server_pid); then
    kill "$pid" 2>/dev/null
    for _ in $(seq 1 10); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.5
    done
    kill -9 "$pid" 2>/dev/null
  fi
  rm -f "$PIDFILE"
}

case "${1:-status}" in
  start)  do_start ;;
  stop)   do_stop ;;
  touch)  touch "$USEFILE" ;;
  status) if healthy; then echo '{"ok":true}'; else echo '{"ok":false}'; fi ;;
  *)      echo "usage: $0 start|stop|touch|status" >&2; exit 2 ;;
esac
