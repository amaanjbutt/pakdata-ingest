#!/usr/bin/env bash
# open_db_tunnel.sh — on a GitHub Actions runner, open the restricted SSH tunnel to the VPS Postgres
# (runner 127.0.0.1:5432 → VPS 127.0.0.1:5432) that every ingestion workflow writes through.
#
#   SSH_TUNNEL_KEY=<private key> VPS_HOST=<host> bash scripts/open_db_tunnel.sh
#
# Tries for about 8 minutes, waiting longer after each failure, then exits 1. Since 2026-12-10 a runner
# sometimes can't reach the VPS for minutes on end ("ssh: connect to host … port 22: Connection timed
# out", and nothing in the VPS's auth.log): six runs failed in four days on the old 5 tries in 3 minutes,
# while another runner connected at the first try a minute later. A run that still fails here is re-run
# once on a fresh runner by the VPS scheduler (backend/ingestion/gha_dispatch.py, rerun_failed).
# Keepalives keep the forward up through multi-minute jobs (without them it was torn down mid-run).
set -uo pipefail
: "${SSH_TUNNEL_KEY:?SSH_TUNNEL_KEY is not set}"
: "${VPS_HOST:?VPS_HOST is not set}"
mkdir -p ~/.ssh
printf '%s\n' "$SSH_TUNNEL_KEY" > ~/.ssh/tunnel_key
chmod 600 ~/.ssh/tunnel_key
waits=(15 30 45 60 90 120 0)   # seconds after each failed try: 6 min of waiting, plus up to 20 s per try
i=0
for w in "${waits[@]}"; do
  i=$((i + 1))
  if ssh -i ~/.ssh/tunnel_key -o StrictHostKeyChecking=no -o ExitOnForwardFailure=yes \
       -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=8 \
       -o TCPKeepAlive=yes -f -N -L 5432:127.0.0.1:5432 "root@${VPS_HOST}"; then
    echo "tunnel up (attempt $i)"
    exit 0
  fi
  [ "$w" -gt 0 ] || break
  echo "tunnel attempt $i failed; retrying in ${w}s"
  sleep "$w"
done
echo "tunnel failed after $i attempts"
exit 1
