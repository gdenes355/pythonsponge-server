#!/bin/bash

set -e

SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
  DIR="$(cd -P "$(dirname "$SOURCE")" >/dev/null 2>&1 && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  [[ "$SOURCE" != /* ]] && SOURCE="$DIR/$SOURCE"
done
SCRIPT_DIR="$(cd -P "$(dirname "$SOURCE")" >/dev/null 2>&1 && pwd)"

print_help() {
    echo "Usage: $0 [command]"
    echo
    echo "Available commands:"
    echo "  redeploy [--silent] Pulls latest server code and restarts the Python servers"
    echo "                      (--silent: don't follow the server log afterwards)"
    echo "  pull-server-latest  Pulls the latest Git version of the Python server"
    echo "  restart-nginx       Updates nginx config and restarts nginx"
    echo "  redeploy-frontend   Redeploys the frontend (React)"
    echo "  rerun-install       Downloads and reruns the full install script"
    echo "  --help              Show this help message"
}

case "$1" in
    redeploy)
        # run as the service user so repo files stay owned by it (the admin API redeploys as that user too)
        # the journal is followed here (as root) rather than inside the script, as the service user can't read it
        sudo -u pythonsponge "$SCRIPT_DIR/redeploy.sh" --silent
        if [ "$2" != "--silent" ]; then
            sudo journalctl -u fast_api_server.service -f
        fi
        ;;
    pull-server-latest)
        sudo "$SCRIPT_DIR/pull-server-latest.sh"
        ;;
    restart-nginx)
        sudo "$SCRIPT_DIR/restart-nginx.sh"
        ;;
    redeploy-frontend)
        sudo -u pythonsponge "$SCRIPT_DIR/redeploy-frontend.sh"
        ;;
    rerun-install)
        cd ~
        curl -fsSL https://raw.githubusercontent.com/gdenes355/pythonsponge-server/main/tools/install.sh -o install.sh
        chmod +x install.sh
        sudo ./install.sh
        ;;
    --help | -h)
        print_help
        ;;
    *)
        echo "❌ Unknown command: '$1'"
        echo
        print_help
        exit 1
        ;;
esac
