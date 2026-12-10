#!/usr/bin/env bash
# Install, inspect or remove the Hermes restart helper LaunchAgent.
#
#   helper/restart-helper/install.sh [install|status|uninstall] [--dry-run] [options]
#
# It renders files and prints the launchd command for you to run from a real terminal; it
# never loads or unloads the job itself. Run with --help for every option.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"

# Prefer the system interpreter: it survives rebuilds of the Hermes environment.
py=""
for candidate in /usr/bin/python3 "$(command -v python3 || true)"; do
  if [ -n "$candidate" ] && [ -x "$candidate" ] \
      && "$candidate" -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
    py="$candidate"
    break
  fi
done
if [ -z "$py" ]; then
  echo "error: no python3 >= 3.9 found (pass one with --python after installing it)" >&2
  exit 1
fi

# The daemon runs under the same interpreter path unless --python names another one.
for arg in "$@"; do
  case "$arg" in
    --python|--python=*) exec "$py" -I "$here/restart_helper_install.py" "$@" ;;
  esac
done
exec "$py" -I "$here/restart_helper_install.py" --python "$py" "$@"
