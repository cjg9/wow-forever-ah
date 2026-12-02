#!/usr/bin/env bash
# One-time setup of the WoW Forever AH service on an Oracle Cloud Always Free
# Ubuntu VM (Ampere A1 or E2.1.Micro). Run it on the VM from the repo folder:
#
#   git clone https://github.com/<you>/<repo>.git fah && cd fah && sudo bash deploy/oracle-setup.sh
#
# Safe to run again: it rebuilds the image from the current code and restarts
# the service, keeping the database and the saved credentials.
set -euo pipefail

APP_DIR=/opt/fah
DATA_DIR=$APP_DIR/data
ENV_FILE=$APP_DIR/fah.env
PORT_PUBLIC=${PORT_PUBLIC:-80}
REPO_DIR=$(cd "$(dirname "$0")/.." && pwd)

if [ "$(id -u)" -ne 0 ]; then echo "Run with sudo." >&2; exit 1; fi

echo "== Installing Docker"
if ! command -v docker >/dev/null; then
  apt-get update -q
  apt-get install -y -q docker.io
  systemctl enable --now docker
fi

echo "== Opening port $PORT_PUBLIC in the VM firewall"
# Oracle's Ubuntu images ship iptables rules that reject everything but SSH.
if ! iptables -C INPUT -p tcp --dport "$PORT_PUBLIC" -j ACCEPT 2>/dev/null; then
  # Insert before the image's catch-all REJECT rule (or append if there is none).
  n=$(iptables -L INPUT --line-numbers -n | awk '$2=="REJECT"{print $1; exit}')
  if [ -n "$n" ]; then
    iptables -I INPUT "$n" -p tcp -m state --state NEW --dport "$PORT_PUBLIC" -j ACCEPT
  else
    iptables -A INPUT -p tcp -m state --state NEW --dport "$PORT_PUBLIC" -j ACCEPT
  fi
  if command -v netfilter-persistent >/dev/null; then netfilter-persistent save; fi
fi

echo "== Credentials"
mkdir -p "$DATA_DIR"
if [ ! -s "$ENV_FILE" ]; then
  read -rp  "BLIZZARD_CLIENT_ID: " cid
  read -rsp "BLIZZARD_CLIENT_SECRET (hidden): " secret; echo
  umask 077
  printf 'BLIZZARD_CLIENT_ID=%s\nBLIZZARD_CLIENT_SECRET=%s\nFAH_HOUSES=110\nFAH_RETENTION_HOURS=24\nFAH_COLLECT_MINUTES=60\n' \
    "$cid" "$secret" > "$ENV_FILE"
  echo "Saved to $ENV_FILE (readable by root only)."
else
  echo "Using the saved $ENV_FILE."
fi

echo "== Building the image"
docker build -t fah "$REPO_DIR"

echo "== Starting the service"
docker rm -f fah >/dev/null 2>&1 || true
docker run -d --name fah --restart unless-stopped \
  -p "$PORT_PUBLIC":8765 -v "$DATA_DIR":/data --env-file "$ENV_FILE" fah

sleep 5
if curl -fs "http://127.0.0.1:$PORT_PUBLIC/healthz" >/dev/null; then
  ip=$(curl -fs https://api.ipify.org || echo "<this VM's public IP>")
  echo "== Running: http://$ip/  (logs: sudo docker logs -f fah)"
else
  echo "Service did not answer yet; check: sudo docker logs fah" >&2
fi
