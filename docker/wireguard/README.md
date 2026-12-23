# Hand-rolled WireGuard on a VPS

One Ubuntu VPS, one server keypair, one client keypair per harness account.
The tunnel gives the harness a stable exit IP; a kill switch blocks egress
if the tunnel drops.

## 1. Provision the VPS

Any Ubuntu 22.04+ instance (free tier or low-cost). Note its public IP and
SSH in as root.

```bash
apt-get update && apt-get install -y wireguard iptables
sysctl -w net.ipv4.ip_forward=1
echo 'net.ipv4.ip_forward=1' >> /etc/sysctl.conf
```

## 2. Generate keys

```bash
cd /etc/wireguard
wg genkey | tee server.key | wg pubkey > server.pub
# One client keypair per account:
for acct in gardener main; do
  wg genkey | tee $acct.key | wg pubkey > $acct.pub
done
```

## 3. Server config (`/etc/wireguard/wg0.conf`)

```ini
[Interface]
PrivateKey = <server private key>
Address = 10.8.0.1/24
ListenPort = 51820

# NAT for the tunnel subnet
PostUp = iptables -t nat -A POSTROUTING -s 10.8.0.0/24 -o eth0 -j MASQUERADE
PostDown = iptables -t nat -D POSTROUTING -s 10.8.0.0/24 -o eth0 -j MASQUERADE

[Peer]  # gardener
PublicKey = <gardener public key>
AllowedIPs = 10.8.0.2/32

[Peer]  # main
PublicKey = <main public key>
AllowedIPs = 10.8.0.3/32
```

```bash
wg-quick up wg0
systemctl enable --now wg-quick@wg0
# Open only the WireGuard UDP port in the cloud firewall.
```

## 4. Client config (one per account, mounted into the harness)

Copy `client.conf.example` to `docker/wireguard/<account>.conf`, fill in the
server public key, client private key, and server IP:

```ini
[Interface]
PrivateKey = <client private key>
Address = 10.8.0.2/32
DNS = 1.1.1.1

[Peer]
PublicKey = <server public key>
Endpoint = <vps-public-ip>:51820
AllowedIPs = 0.0.0.0/0
PersistentKeepalive = 25
```

## 5. Kill switch (client side)

The `wireguard` compose service brings the tunnel up and installs
iptables rules that default-drop all egress except via the tunnel interface.
If the tunnel drops, traffic is blocked rather than leaking the home IP.

Verify before any live run:

```bash
docker compose run --rm wireguard sh -c 'curl -s ifconfig.me'
# Should print the VPS public IP. Stop the tunnel and confirm curl fails.
```

## Notes

- One VPS = one shared public IP across all peers. Distinct exit IPs per
  account require additional VPS instances.
- Personas must match the exit IP's region (timezone/locale) — see
  `config/personas.yaml`.
- The AI endpoint stays on the LAN and is never routed through the tunnel.
