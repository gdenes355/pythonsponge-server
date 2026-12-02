#!/usr/bin/env bash

# Usage: redeploy.sh [--silent]
#   --silent  deploy and exit (for the admin API, CI and scripted ssh deploys)
#   default   deploy, then follow the fast_api_server journal
#
# Normally runs as the pythonsponge service user (via `pythonsponge redeploy` or the admin API).
# The restart commands must match /etc/sudoers.d/pythonsponge-restarts exactly.
# fast_api_server is restarted LAST: when triggered from the API, restarting it kills this script.

SOURCES_DIR=/home/pythonsponge/deployed

cd "$SOURCES_DIR/server" \
  && source ".venv/bin/activate" \
  && git clean -f \
  && git pull \
  && pip install -r requirements.txt \
  && sudo /bin/systemctl restart ws_server.service \
  && echo "Restarting fast_api_server" \
  && sudo /bin/systemctl restart fast_api_server.service
RESULT=$?
echo "Finished"

if [ "$1" != "--silent" ] && [ $RESULT -eq 0 ]; then
	journalctl -u "fast_api_server.service" -f
fi
exit $RESULT
