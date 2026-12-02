#!/usr/bin/env bash

# Runs as root, from the root-owned copy installed by `pythonsponge update-tools`.
# It must not trust anything the service user can write beyond a validated SERVER_NAME:
# nginx templates come from the root-owned copy next to this script, not from the deployed repo.

set -e

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
ENV_FILE=/home/pythonsponge/deployed/env/.env
NGINX_SRC_DIR="$SCRIPT_DIR/nginx"
NGINX_DEST_DIR=/etc/nginx/sites-available
NGINX_ENABLED_DIR=/etc/nginx/sites-enabled

if [ ! -f "$ENV_FILE" ]; then
    echo "❌ Environment file not found: $ENV_FILE"
    exit 1
fi

# read only SERVER_NAME (don't export the whole file into a root shell) and validate it as a hostname
SERVER_NAME=$(grep -E '^SERVER_NAME=' "$ENV_FILE" | tail -n 1 | cut -d '=' -f 2-)
if [ -z "$SERVER_NAME" ]; then
    echo "❌ SERVER_NAME is not set in $ENV_FILE"
    exit 1
fi
if [[ ! "$SERVER_NAME" =~ ^[A-Za-z0-9.-]+$ ]]; then
    echo "❌ SERVER_NAME in $ENV_FILE is not a valid hostname: '$SERVER_NAME'"
    exit 1
fi
export SERVER_NAME

if [ -z "$(ls -A "$NGINX_SRC_DIR" 2>/dev/null)" ]; then
    echo "❌ No nginx templates in $NGINX_SRC_DIR. Run 'pythonsponge update-tools' first."
    exit 1
fi

echo "🧹 Cleaning existing Nginx site configs..."
rm -f "$NGINX_DEST_DIR"/* "$NGINX_ENABLED_DIR"/*

echo "📄 Preparing new Nginx site configs..."
for file in "$NGINX_SRC_DIR"/*; do
    filename=$(basename "$file")
    envsubst '${SERVER_NAME}' < "$file" > "$NGINX_DEST_DIR/$filename"
    cp "$NGINX_DEST_DIR/$filename" "$NGINX_ENABLED_DIR/$filename"
done

echo "🔁 Restarting nginx..."
systemctl stop nginx
systemctl start nginx
