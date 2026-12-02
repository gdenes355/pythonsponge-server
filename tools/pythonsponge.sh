#!/bin/bash

set -e

SERVICE_USER=pythonsponge
DEPLOYED_DIR="/home/$SERVICE_USER/deployed"
# The deployed repo is writable by the service user (the web server), so its scripts are only ever run AS that user.
SERVER_TOOLS="$DEPLOYED_DIR/server/tools"
# Anything run as root lives here instead: root-owned, and only updated by `update-tools` (fetched from GitHub).
TOOLS_DIR=/usr/local/lib/pythonsponge
REPO_URL="https://github.com/gdenes355/pythonsponge-server.git"
REPO_BRANCH=main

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
    echo "  update-tools        Reinstalls this management tool and the nginx config templates from GitHub,"
    echo "                      and makes sure $DEPLOYED_DIR is owned by $SERVICE_USER"
    echo "  rerun-install       Downloads and reruns the full install script"
    echo "  --help              Show this help message"
}

update_tools() {
    echo "🔧 Installing management tools into $TOOLS_DIR..."
    local tmp
    tmp=$(mktemp -d)
    # fetched from GitHub rather than copied from $SERVER_TOOLS, which the service user could have modified
    git clone --quiet --depth 1 --branch "$REPO_BRANCH" "$REPO_URL" "$tmp/repo"
    sudo install -d -o root -g root -m 755 "$TOOLS_DIR" "$TOOLS_DIR/nginx"
    sudo install -o root -g root -m 755 "$tmp/repo/tools/pythonsponge.sh" "$tmp/repo/tools/restart-nginx.sh" "$TOOLS_DIR/"
    sudo rm -f "$TOOLS_DIR/nginx/"*
    sudo install -o root -g root -m 644 "$tmp/repo/config/nginx/sites-available/"* "$TOOLS_DIR/nginx/"
    sudo ln -sfn "$TOOLS_DIR/pythonsponge.sh" /usr/local/bin/pythonsponge
    rm -rf "$tmp"

    echo "🔧 Making sure $DEPLOYED_DIR is owned by $SERVICE_USER..."
    sudo chown -R "$SERVICE_USER:$SERVICE_USER" "$DEPLOYED_DIR"
    echo "✅ Tools updated."
}

require_tools() {
    if [ ! -x "$TOOLS_DIR/restart-nginx.sh" ]; then
        echo "❌ Management tools are not installed. Run 'pythonsponge update-tools' first."
        exit 1
    fi
}

case "$1" in
    redeploy)
        if [ "$SCRIPT_DIR" != "$TOOLS_DIR" ]; then
            # still running the legacy copy from the repo (pre-v1.0 install): migrate once before redeploying,
            # as the redeploy below fails if earlier root redeploys left root-owned files in the repo
            echo "ℹ️  Management tools not installed yet, running update-tools first..."
            update_tools
        fi
        # run as the service user so repo files stay owned by it (the admin API redeploys as that user too)
        # the journal is followed here (as root) rather than inside the script, as the service user can't read it
        sudo -u "$SERVICE_USER" "$SERVER_TOOLS/redeploy.sh" --silent
        if [ "$2" != "--silent" ]; then
            sudo journalctl -u fast_api_server.service -f
        fi
        ;;
    pull-server-latest)
        sudo -u "$SERVICE_USER" "$SERVER_TOOLS/pull-server-latest.sh"
        ;;
    restart-nginx)
        require_tools
        sudo "$TOOLS_DIR/restart-nginx.sh"
        ;;
    redeploy-frontend)
        sudo -u "$SERVICE_USER" "$SERVER_TOOLS/redeploy-frontend.sh"
        ;;
    update-tools)
        update_tools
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
