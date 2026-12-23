#!/bin/sh
# Bring up the WireGuard tunnel, then install a kill switch: default-drop all
# egress except via the tunnel interface. If the tunnel drops, traffic is
# blocked rather than leaking the home IP.
set -e

CONF="${WG_CONF:-/etc/wireguard/wg0.conf}"
if [ ! -f "$CONF" ]; then
  echo "no WireGuard config at $CONF; running without tunnel (kill switch off)" >&2
  exec "$@"
fi

wg-quick up "$CONF"

# Kill switch: allow loopback + established, drop everything else not via wg0.
iptables -P OUTPUT DROP
iptables -A OUTPUT -o lo -j ACCEPT
iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
iptables -A OUTPUT -o wg0 -j ACCEPT

exec "$@"
