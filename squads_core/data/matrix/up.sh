#!/usr/bin/env bash
# Squads' Matrix stack: render its configs, start Tuwunel + Element + Caddy. Run by `squads up`,
# which passes this machine's settings (~/.config/squads/env) in the environment, and:
#   SQUADS_STACK  the shipped files (this folder: the compose file, templates, the Element patch)
#   SQUADS_STATE  this machine's: secrets, the appservice registration, rendered configs
# Everything is published on one HTTPS port (SQUADS_PORT, 65000) to this machine, the home network
# and, if Tailscale runs here, the tailnet.
# Safe to run again: secrets and the CA are kept, configs are re-rendered, containers updated.
set -euo pipefail
STACK="${SQUADS_STACK:?run this with squads up}"
STATE="${SQUADS_STATE:?run this with squads up}"
mkdir -p "$STATE"
cd "$STATE"
dc() { docker compose -f "$STACK/docker-compose.yml" --project-directory "$STATE" "$@"; }

PORT="${SQUADS_PORT:-65000}"
# Each lookup may fail (no default route, no Tailscale): `|| true`, or `set -e` would end the script.
LAN_IP="${SQUADS_LAN_IP:-$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' || true)}"
LAN_CIDR="${SQUADS_LAN_CIDR:-${LAN_IP%.*}.0/24}"
[ -n "$LAN_IP" ] || { echo "Couldn't find the LAN address; set SQUADS_LAN_IP in ~/.config/squads/env" >&2; exit 1; }
TS_HOST="" TS_IP=""
if [ "${SQUADS_TAILSCALE:-auto}" != off ]; then
  TS_JSON="$(tailscale status --self --json 2>/dev/null || echo '{}')"
  TS_HOST="${SQUADS_TS_HOST:-$(python3 -I -c 'import json,sys; print(json.loads(sys.argv[1]).get("Self",{}).get("DNSName","").rstrip("."))' "$TS_JSON")}"
  TS_IP="${SQUADS_TS_IP:-$(tailscale ip -4 2>/dev/null | head -1 || true)}"
  if [ -z "$TS_HOST" ] || [ -z "$TS_IP" ]; then
    echo "Tailscale isn't running here: Squads is published on this machine and the home network only."
    TS_HOST="" TS_IP=""
  fi
fi

# The addresses Squads answers at, the ones that may show its page in a frame, and who may connect.
SITES="" ORIGINS=""
for h in $LAN_IP $TS_HOST $TS_IP localhost 127.0.0.1; do
  SITES="${SITES:+$SITES, }https://$h:$PORT"; ORIGINS="${ORIGINS:+$ORIGINS }https://$h:$PORT"
done
ALLOWED="127.0.0.1/8 ::1 $LAN_CIDR"
[ -z "$TS_IP" ] || ALLOWED="$ALLOWED 100.64.0.0/10 fd7a:115c:a1e0::/48"

mkdir -p secrets .generated/element appservices
touch .generated/element.caddy
chmod 700 secrets

# Registration token: generated once, kept across runs.
if [ ! -s secrets/registration_token ]; then
  python3 -I -c 'import secrets; print(secrets.token_urlsafe(24))' > secrets/registration_token
  chmod 644 secrets/registration_token   # the container reads it through a read-only mount
  echo "Created secrets/registration_token"
fi

old_tuwunel="$(cat .generated/tuwunel.toml 2>/dev/null || true)"
REGISTRATION="${SQUADS_REGISTRATION:-false}"   # squads up --registration: to sign someone up
render() {
  sed -e "s|@SITES@|${SITES}|g" -e "s|@ORIGINS@|${ORIGINS}|g" -e "s|@ALLOWED@|${ALLOWED}|g" \
      -e "s|@PORT@|${PORT}|g" -e "s|@REGISTRATION@|${REGISTRATION}|g" \
      -e '/@ELEMENT@/{r .generated/element.caddy' -e 'd}' "$STACK/templates/$1" > ".generated/$1"
}
render tuwunel.toml
render Caddyfile

dc up -d --remove-orphans
# Element's sign-in and encryption setting: patched from the running container, then Caddy serves it.
if [ "${SQUADS_PATCH_ELEMENT:-on}" = off ]; then : > .generated/element.caddy; else python3 -I "$STACK/patch-element.py" "$STATE"; fi
render Caddyfile
# Caddy and Tuwunel read their config only at start.
dc restart caddy >/dev/null
if [ "$old_tuwunel" != "$(cat .generated/tuwunel.toml)" ]; then dc restart tuwunel >/dev/null; fi

printf 'Waiting for Squads on :%s' "$PORT"
for _ in $(seq 1 60); do
  if curl -fsSk https://127.0.0.1:$PORT/_matrix/client/versions >/dev/null 2>&1; then echo ' ready'; break; fi
  printf '.'; sleep 1
done
curl -fsSk https://127.0.0.1:$PORT/_matrix/client/versions >/dev/null \
  || { echo; echo "No answer on :$PORT; see: squads logs matrix" >&2; exit 1; }

# Keep a copy of the CA root next to the configs, for installing on devices.
dc cp caddy:/data/caddy/pki/authorities/local/root.crt .generated/squads-ca.crt >/dev/null 2>&1 || true
# The address the page is shown at in Element (a widget), unless the config's page_url says another:
# one every device can reach, the tailnet name if Tailscale runs here.
echo "https://${TS_HOST:-$LAN_IP}:${PORT}/squads/" > .generated/page_url

if [ "$REGISTRATION" = true ]; then
  REG_NOTE="Registration is on: sign up with the token in $STATE/secrets/registration_token.
Turn it off again afterwards: squads up"
else
  REG_NOTE="Registration is off. To sign someone up: squads up --registration"
fi
TAILNET="${TS_HOST:+  tailnet:    https://${TS_HOST}:${PORT}/   or   https://${TS_IP}:${PORT}/
}"
cat <<EOF

Squads is up on port ${PORT} (HTTPS):
  home wifi:  https://${LAN_IP}:${PORT}/
${TAILNET}  here:       https://localhost:${PORT}/
  server name: squads.local

Each device must trust Squads' certificate authority once:
  download https://${LAN_IP}:${PORT}/squads-ca.crt (accept the warning that one time)
  or copy $STATE/.generated/squads-ca.crt, then install it as a trusted root CA.
${REG_NOTE}
EOF
