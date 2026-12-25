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

# Check if a port is free
check_port_free() {
  local port="$1"
  if command -v lsof &>/dev/null; then
    ! lsof -i :"$port" &>/dev/null
  elif command -v ss &>/dev/null; then
    ! ss -tuln | grep -q ":$port "
  elif command -v netstat &>/dev/null; then
    ! netstat -tuln | grep -q ":$port "
  else
    # Assume free if we can't check
    return 0
  fi
}

# Succeed if PID is alive and its command line matches one of the PATTERNS.
# A pidfile can outlive its service, and the system may reuse the PID.
pid_matches() {
  local pid="$1" command_line pattern
  shift
  command_line="$(ps -ww -p "$pid" -o args= 2>/dev/null)" || return 1
  for pattern in "$@"; do
    if [[ "$command_line" =~ $pattern ]]; then
      return 0
    fi
  done
  return 1
}

# Kill local service processes: first via the given PIDFILES (TERM, then KILL
# if still running), then via pattern-matched process kills for stale or missing
# pidfiles. Arguments before `--` are pidfiles; arguments after are `pkill -f`
# patterns. A PID that matches none of the patterns is never signalled. Never fails the caller under `set -e` when no process matches.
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
      if [[ "$pid" =~ ^[0-9]+$ ]] && pid_matches "$pid" "${patterns[@]}"; then
        kill "$pid" 2>/dev/null || true
        for _attempt in 1 2 3 4 5 6 7 8 9 10; do
          pid_matches "$pid" "${patterns[@]}" || break
          sleep 0.2
        done
        # Still our service after the TERM grace window: force kill.
        if pid_matches "$pid" "${patterns[@]}"; then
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
