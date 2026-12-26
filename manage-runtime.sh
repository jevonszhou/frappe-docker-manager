#!/bin/sh
# Compatibility entry point. Never infer a target from an old .env.
set -eu
case "${FDM_ROOT:-}" in
    /*) test -f "$FDM_ROOT/state.json" || { echo 'Missing FDM_ROOT/state.json' >&2; exit 2; } ;;
    *) echo 'Set FDM_ROOT to an absolute, initialized FDM deployment directory' >&2; exit 2 ;;
esac
base=$(CDPATH='' cd "$(dirname "$0")" && pwd)
command=${1:-help}
if [ "$#" -gt 0 ]; then shift; fi
case "$command" in
    backup|restore|status|list|start|stop|restart|doctor) set -- "$command" "$@" ;;
    install) set -- app-install "$@" ;;
    uninstall) set -- app-uninstall "$@" ;;
    upgrade) if [ "$#" -eq 0 ]; then set -- --all; fi
             set -- app update "$@" ;;
    help|--help) set -- --help ;;
    *) echo 'Unsupported legacy command. See README.md' >&2; exit 2 ;;
esac
exec python3 "$base/fdm.py" --root "$FDM_ROOT" "$@"
