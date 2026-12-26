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

# When a process started. A PID may later be given to another process, but not
# with the same start time.
process_start_time() {
  LC_ALL=C ps -o lstart= -p "$1" 2>/dev/null
}

# Record a process in a pidfile, for stop_from_pidfile
write_pidfile() {
  printf '%s\n%s\n' "$1" "$(process_start_time "$1")" > "$2"
}

# Stop the process that a pidfile names, by force if it is still there after
# 10 s, and remove the file. Fails if there was nothing to stop. Processes that
# no pidfile names are never touched.
stop_from_pidfile() {
  local pidfile="$1" pid started
  [[ -f "$pidfile" ]] || return 1
  { read -r pid; read -r started; } < "$pidfile" || true
  rm -f "$pidfile"
  is_recorded() { [[ -n "$started" && "$(process_start_time "$pid")" == "$started" ]]; }
  [[ "$pid" =~ ^[0-9]+$ ]] && is_recorded || return 1
  kill "$pid" 2>/dev/null || true
  local _attempt
  for _attempt in {1..50}; do
    is_recorded || return 0
    sleep 0.2
  done
  # It may have ended during the last wait, and its PID may be in use again.
  is_recorded && kill -9 "$pid" 2>/dev/null || true
}
