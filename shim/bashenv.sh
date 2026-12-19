# Loaded by every shell the twin starts. Without a container the twin shares
# the host's process table, so signals are limited to processes the twin owns.
kill() {
  local a
  for a in "$@"; do
    case "$a" in
      -*|*[!0-9]*) ;;
      *) grep -qx "$a" "$TWIN_RUN/pids" 2>/dev/null || { echo "bash: kill: ($a) - Operation not permitted" >&2; return 1; } ;;
    esac
  done
  builtin kill "$@"
}
