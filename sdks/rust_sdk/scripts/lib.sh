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

# Whether something listens on TCP PORT of HOST, by default this machine.
port_is_open() {
  local port="$1" host="${2:-127.0.0.1}"
  case "$host" in
    0.0.0.0) host="127.0.0.1" ;;
    ::) host="::1" ;;
  esac
  (exec 3<>"/dev/tcp/$host/$port") 2>/dev/null
}

# Wait until process PID listens on TCP PORT of HOST. Fails when the process ends
# or when that takes longer than a minute.
wait_for_service() {
  local pid="$1" port="$2" host="${3:-127.0.0.1}" attempt
  for ((attempt = 0; attempt < 300; attempt++)); do
    kill -0 "$pid" 2>/dev/null || return 1
    port_is_open "$port" "$host" && return 0
    sleep 0.2
  done
  return 1
}

# Succeed if PID is alive and its command line matches PATTERN.
# A pidfile can outlive its service, and the system may reuse the PID.
pid_matches() {
  local pid="$1" pattern="$2" command_line
  command_line="$(ps -ww -p "$pid" -o args= 2>/dev/null)" || return 1
  [[ "$command_line" =~ $pattern ]]
}

# Stop the process that PIDFILE names (TERM, then KILL if it is still running) and
# remove the file. A process that does not match PATTERN is left alone. Without a
# pidfile nothing is stopped.
stop_from_pidfile() {
  local pidfile="$1" pattern="$2" pid attempt
  [[ -f "$pidfile" ]] || return 0
  pid="$(cat "$pidfile" 2>/dev/null)"
  if [[ "$pid" =~ ^[0-9]+$ ]] && pid_matches "$pid" "$pattern"; then
    kill "$pid" 2>/dev/null || true
    for ((attempt = 0; attempt < 15; attempt++)); do
      pid_matches "$pid" "$pattern" || break
      sleep 0.2
    done
    # Still our service after the TERM grace window: force kill.
    if pid_matches "$pid" "$pattern"; then
      kill -9 "$pid" 2>/dev/null || true
    fi
  fi
  rm -f "$pidfile"
}
