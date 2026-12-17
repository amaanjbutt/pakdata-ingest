#!/usr/bin/env bash
# open_db_tunnel.sh — on a GitHub Actions runner, open the restricted SSH tunnel to the VPS Postgres
# (runner 127.0.0.1:5432 → VPS 127.0.0.1:5432) that every ingestion workflow writes through.
#
#   SSH_TUNNEL_KEY=<private key> VPS_HOST=<host> [TUNNEL_HOP=1] bash scripts/open_db_tunnel.sh
#
# Since 2026-12-10 some runners get no answer on the VPS's port 22 ("ssh: connect to host … port 22:
# Connection timed out", nothing in the VPS's auth.log), about one tunnel step in seven. A runner either
# connects at the first try or never: of 94 tunnel steps 2026-12-11 → 12-17, every success came at
# attempt 1 and every failure lasted the whole 8 minutes of retries. So this tries three times (about a
# minute) and then hands over to a fresh runner instead of waiting:
#   - TUNNEL_HOP=1 (a workflow's first job): writes up=false and hop=true to the step's outputs and
#     exits 0, so the run doesn't fail (GitHub mails the owner for every failed run); the workflow's
#     <job>-retry job runs the same steps on another runner.
#   - otherwise (the retry job, or by hand): exits 1. The VPS scheduler then re-runs the failed job once
#     more (backend/ingestion/gha_dispatch.py, rerun_failed).
# On success it writes up=true. Steps that need the database run only `if: steps.tunnel.outputs.up == 'true'`.
# A failure also prints the runner's address and whether the VPS answers on 443, to tell a blocked route
# from a blocked port.
# Keepalives keep the forward up through multi-minute jobs (without them it was torn down mid-run).
set -uo pipefail
: "${SSH_TUNNEL_KEY:?SSH_TUNNEL_KEY is not set}"
: "${VPS_HOST:?VPS_HOST is not set}"
out="${GITHUB_OUTPUT:-/dev/null}"
mkdir -p ~/.ssh
printf '%s\n' "$SSH_TUNNEL_KEY" > ~/.ssh/tunnel_key
chmod 600 ~/.ssh/tunnel_key
waits=(10 20 0)   # seconds after each failed try, plus up to 20 s per try: about a minute in all
i=0
for w in "${waits[@]}"; do
  i=$((i + 1))
  if ssh -i ~/.ssh/tunnel_key -o StrictHostKeyChecking=no -o ExitOnForwardFailure=yes \
       -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=8 \
       -o TCPKeepAlive=yes -f -N -L 5432:127.0.0.1:5432 "root@${VPS_HOST}"; then
    echo "tunnel up (attempt $i)"
    echo "up=true" >> "$out"
    exit 0
  fi
  [ "$w" -gt 0 ] || break
  echo "tunnel attempt $i failed; retrying in ${w}s"
  sleep "$w"
done
echo "tunnel failed after $i attempts"
addr=$(curl -s -m 5 https://api.ipify.org || true)
if timeout 8 bash -c "exec 3<>/dev/tcp/${VPS_HOST}/443" 2>/dev/null; then https="answers"; else https="no answer"; fi
echo "runner address ${addr:-unknown}; VPS port 443: ${https}"
echo "up=false" >> "$out"
if [ "${TUNNEL_HOP:-}" = "1" ]; then
  echo "hop=true" >> "$out"
  echo "::warning::this runner can't reach the VPS; the retry job runs the same steps on a fresh runner"
  exit 0
fi
exit 1
