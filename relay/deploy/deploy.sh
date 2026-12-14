#!/bin/bash
# Deploy the relay (and SearXNG settings) to scotus-vps. Run from the repo root.
# Touches only hyperion-relay and hyperion-searxng; keeps a copy of the previous code so a bad
# deploy rolls back with one command (tar xzf the newest /opt/hyperion-relay/backups/relay-*.tgz).
set -euo pipefail
HOST=${HOST:-scotus-vps}
cd "$(dirname "$0")/.."

ssh "$HOST" 'set -e; cd /opt/hyperion-relay; ts=$(date +%Y%m%d-%H%M%S); mkdir -p backups; tar czf backups/relay-$ts.tgz relay; cp searxng-settings.yml backups/searxng-settings-$ts.yml; ls -t backups | tail -n +12 | xargs -r -I{} rm backups/{}'
scp -q server.py answer.py native.py textproc.py "$HOST:/opt/hyperion-relay/relay/"
ssh "$HOST" rm -f /opt/hyperion-relay/relay/answer.html
scp -q requirements.txt "$HOST:/opt/hyperion-relay/relay/requirements.txt"
ssh "$HOST" /opt/hyperion-relay/relay-venv/bin/pip install -q -r /opt/hyperion-relay/relay/requirements.txt
scp -q deploy/hyperion-relay.service deploy/hyperion-relay.slice deploy/hyperion-searxng.service "$HOST:/etc/systemd/system/"

# SearXNG settings: the repo copy has a placeholder where the server's own secret key goes.
scp -q deploy/searxng-settings.yml "$HOST:/tmp/searxng-settings.new"
ssh "$HOST" 'set -e; cd /opt/hyperion-relay
key=$(awk -F"\"" "/secret_key:/{print \$2; exit}" searxng-settings.yml)
sed "s|<generated on the server>|$key|" /tmp/searxng-settings.new > /tmp/searxng-settings.merged; rm /tmp/searxng-settings.new
if ! cmp -s /tmp/searxng-settings.merged searxng-settings.yml; then mv /tmp/searxng-settings.merged searxng-settings.yml; echo "searxng settings changed"; touch /tmp/restart-searxng; else rm /tmp/searxng-settings.merged; fi'

ssh "$HOST" 'set -e
systemctl daemon-reload
if [ -e /tmp/restart-searxng ]; then rm /tmp/restart-searxng; systemctl restart hyperion-searxng; sleep 6; fi
systemctl restart hyperion-relay
for i in $(seq 1 30); do curl -fsS -m 2 http://100.104.232.110:8790/healthz >/dev/null 2>&1 && break; sleep 0.5; done
curl -fsS -m 3 http://100.104.232.110:8790/healthz; echo
systemctl is-active hyperion-relay hyperion-searxng'
