#!/bin/sh
# Copy the console to the dog and (re)start its service.
#   ./deploy.sh user@raspberrypi.local
# The address can also stand in a file named deploy.host next to this script.
set -e
cd "$(dirname "$0")"
HOST=${1:-$(cat deploy.host 2>/dev/null || true)}
if [ -z "$HOST" ]; then
  echo "usage: ./deploy.sh user@raspberrypi.local" >&2
  exit 2
fi

echo "==> safety: never restart under a standing dog"
# A restart lies the dog down and cuts servo power mid-pose. Only deploy
# when it is in STANDBY (press STANDBY in the page first).
if ssh "$HOST" 'curl -s -m 3 http://localhost:8080/healthz' | grep -q '"engaged":true'; then
  echo "ABORT: dog is ENGAGED. Press STANDBY in the console, then deploy again." >&2
  exit 1
fi

echo "==> copy code"
ssh "$HOST" 'mkdir -p ~/pidog-console'
rsync -az --delete --exclude .git --exclude .venv --exclude __pycache__ --exclude .pytest_cache \
  --exclude .DS_Store --exclude deploy.host ./ "$HOST:pidog-console/"

echo "==> python packages (system python: it is the one with pidog and vilib)"
ssh "$HOST" 'python3 -c "import fastapi, uvicorn, websockets" 2>/dev/null \
  || pip install --user --break-system-packages -q -r ~/pidog-console/requirements.txt'

echo "==> install and restart the service"
ssh "$HOST" 'sed "s|@USER@|$(id -un)|; s|@HOME@|$HOME|" ~/pidog-console/pidog-console.service \
    | sudo tee /etc/systemd/system/pidog-console.service >/dev/null \
  && sudo systemctl daemon-reload \
  && sudo systemctl enable pidog-console >/dev/null 2>&1 \
  && sudo systemctl restart pidog-console'

echo "==> health check"
sleep 3
ssh "$HOST" 'curl -sf http://localhost:8080/healthz'
echo
echo "OK: open http://${HOST#*@}:8080"
echo "To see the password: ssh $HOST cat .config/pidog-console/password"
