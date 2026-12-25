#!/bin/bash
# Shared utility functions for service scripts

# Detect docker compose command
detect_compose() {
  if command -v docker-compose &>/dev/null; then
    COMPOSE_CMD="docker-compose"
  elif docker compose version &>/dev/null; then
    COMPOSE_CMD="docker compose"
  else
    echo "Error: Neither 'docker-compose' nor 'docker compose' found"
    return 1
  fi
  export COMPOSE_CMD
}

# Check that nothing listens on a TCP port
check_port_free() {
  local port="$1"
  if command -v lsof &>/dev/null; then
    ! lsof -nP -iTCP:"$port" -sTCP:LISTEN &>/dev/null
  elif command -v ss &>/dev/null; then
    ! ss -tln | grep -q ":$port "
  elif command -v netstat &>/dev/null; then
    ! netstat -tln | grep -q ":$port "
  else
    # Assume free if we can't check
    return 0
  fi
}

# Whether a process is running and its command line matches one of the patterns.
# A PID read from a file may since have been given to an unrelated process.
is_service_process() {
  local pid="$1" command_line pattern
  shift
  command_line="$(ps -ww -o args= -p "$pid" 2>/dev/null)" || return 1
  for pattern in "$@"; do
    [[ "$command_line" =~ $pattern ]] && return 0
  done
  return 1
}

# Kill local service processes: first via the given PIDFILES (TERM, then KILL
# if still alive) when the PID still belongs to a matching process, then via pattern-matched process kills for stale or missing
# pidfiles. Arguments before `--` are pidfiles; arguments after are `pkill -f`
# patterns. Never fails the caller under `set -e` when no process matches.
kill_from_pidfiles_then_patterns() {
  local -a pidfiles=() patterns=()
  local arg seen_separator=0
  for arg in "$@"; do
    if [[ "$arg" == "--" ]]; then
      seen_separator=1
    elif [[ "$seen_separator" == 0 ]]; then
      pidfiles+=("$arg")
    else
      patterns+=("$arg")
    fi
  done

  local pidfile pid
  for pidfile in "${pidfiles[@]}"; do
    if [[ -f "$pidfile" ]]; then
      pid="$(cat "$pidfile" 2>/dev/null)"
      if [[ "$pid" =~ ^[0-9]+$ ]] && is_service_process "$pid" "${patterns[@]}"; then
        kill "$pid" 2>/dev/null || true
        for _attempt in 1 2 3 4 5 6 7 8 9 10; do
          is_service_process "$pid" "${patterns[@]}" || break
          sleep 0.2
        done
        if is_service_process "$pid" "${patterns[@]}"; then
          kill -9 "$pid" 2>/dev/null || true
        fi
      fi
      rm -f "$pidfile"
    fi
  done

  local pattern
  for pattern in "${patterns[@]}"; do
    pkill -f "$pattern" 2>/dev/null || true
  done
  sleep 0.2
  for pattern in "${patterns[@]}"; do
    pkill -9 -f "$pattern" 2>/dev/null || true
  done
  return 0
}
