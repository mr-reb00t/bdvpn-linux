# bdvpn-linux

**English** · [Español](README.es.md)

Unofficial Linux client for Bitdefender Premium VPN. Bitdefender has no Linux
client. This one signs in with **your own account**, registers your machine as one
of your devices, and connects through WireGuard.

> **Not affiliated with, endorsed by or supported by Bitdefender.** "Bitdefender" is a
> trademark of its owner and is used here only to say what this works with.
> [Read this before using it](#before-you-use-it).

## What you need

- A Bitdefender account with a **Premium VPN** subscription, on its own or in a bundle.
  Only this has been tested. The free plan has not.
- **A free device slot.** Your Linux machine counts as one more device. If they are all
  in use, remove one at [central.bitdefender.com/devices](https://central.bitdefender.com/devices).
- Linux with Python 3.8+ and `wireguard-tools`. The installer adds them.
- Chromium, Chrome, Brave, Edge or Firefox to sign in. It can be
  [on another computer](#server-without-a-screen).

## Install

```bash
curl -fsSL https://github.com/mr-reb00t/bdvpn-linux/releases/latest/download/install.sh | sh
```

It installs the missing packages, `/usr/local/bin/bdvpn` and a daily systemd timer. It
uses `sudo` for that. To read it first:

```bash
curl -fsSLO https://github.com/mr-reb00t/bdvpn-linux/releases/latest/download/install.sh
less install.sh
sh install.sh
```

The client is one Python file with no pip dependencies, so you can also download
`bdvpn.py` from the [releases](https://github.com/mr-reb00t/bdvpn-linux/releases) and run
it as it is. To update: `bdvpn update`.

## Use

```bash
bdvpn login               # once
bdvpn list --country ES   # locations
bdvpn connect madrid      # also: ES, mad, an exact server name, or fastest
bdvpn status
bdvpn down
```

`connect` picks the least loaded server and always asks for a new configuration. To
change location, run it again. `fastest` picks the city with the lowest latency from
where you are; while connected it uses the last measurement.

| Command | What it does |
|---|---|
| `login [--name NAME]` | sign in and register this machine |
| `list [--country ES] [--search text]` | locations and load |
| `connect <location> [--kill-switch]` | new configuration, tunnel up |
| `down` | tunnel and kill switch down |
| `status` | tunnel, kill switch and public IP |
| `run <location> -- <program>` | only that program through the VPN |
| `autoconnect on <location> [--kill-switch]`, `off` | connect at boot and reconnect |
| `get <location> [-o file]` | write the WireGuard `.conf` without connecting |
| `account` | subscription and device slots |
| `logout` | sign this machine out |
| `keepalive` | mark the session as in use; the timer runs it daily |
| `install`, `update`, `uninstall` | command and services |

### One program through the VPN

```bash
bdvpn run madrid -- curl https://ipinfo.io/json
bdvpn run madrid -- firefox
```

The rest of the machine keeps its normal connection, so it is the safe choice on a remote
server. The program has no other way out: if the VPN drops, it is left without network. It
uses the VPN's DNS and does not see your local network.

- **Close the browser first.** If it is already open, the new window belongs to the old
  process, which is **outside** the VPN.
- Several programs can run at once in the same location, but not together with `connect`.
- Snap and Flatpak programs have not been tested.

### Connect at boot

```bash
bdvpn autoconnect on madrid --kill-switch
bdvpn autoconnect off
```

It needs systemd. It connects at boot and, if the tunnel fails, reconnects and tries other
servers in the same location. A server that goes silent takes about 4 minutes to detect.
With `--kill-switch`, traffic is blocked from boot until it connects.

`connect` and `down` stop it until the next boot. `off` leaves the current tunnel and kill
switch as they are; `bdvpn down` removes them.

### Kill switch

```bash
bdvpn connect madrid --kill-switch    # or -k
```

If the tunnel drops, nothing goes out with your real IP. It stays on when you change
location and turns off only with `bdvpn down`. It needs `nftables`, which the installer
adds. It also covers forwarded traffic, such as Docker containers.

What is still allowed outside the tunnel:

- **Your local network.** If the VPN's DNS is not in use (see [DNS](#good-to-know)) and
  your resolver is in the local network, names are still resolved there even if the
  tunnel drops.
- **The addresses of Bitdefender's API**, port 443 only, so that it can reconnect.

On its own it does not survive a reboot; [`autoconnect`](#connect-at-boot) solves that.
Reloading the `nftables` service can remove it: run `connect` again.

## How signing in works

1. `bdvpn login` opens **Bitdefender's own sign-in page** in a temporary browser window.
   You type your password and 2FA code there. This program never sees them.
2. The page returns a one-time code. The client exchanges it for a session.
3. The client registers your machine with its name, model, architecture and MAC address,
   as the official apps do. The server assigns it a **device ID**, and it takes one slot.
4. From then on it creates WireGuard configurations without asking you again.

You sign in once. If the session expires, the client tells you: run `bdvpn login` again.
It keeps the device ID, so it does not take another slot. How long a session lasts is not
known.

### Device ID and slots

- Each machine has its own device ID. Run `login` on each one; do not copy the session
  between machines.
- One tunnel per registered machine: a new configuration, from `connect` or `get`,
  replaces the previous one.
- `logout` ends the session but **does not free the slot**. To free it, remove the device
  in Central.
- `no free device slots` means you have to remove a device there first.

### Server without a screen

On a computer with a browser (Linux or Windows):

```bash
python3 bdvpn.py login --print-code
```

On the server, paste the code when asked:

```bash
bdvpn login --code -
```

The code works once and gives access to your account. Treat it as a password.

## Good to know

- **`connect` sends all the machine's traffic through the VPN.** On a remote server that
  can cut your access: use `run` there. The local network stays reachable.
- **The kill switch is optional.** Without it, traffic goes out normally if the tunnel is
  removed.
- **IPv6** is blocked while connected, because the VPN only carries IPv4.
- **DNS:** the VPN's DNS is used if `resolvconf` exists (package `openresolv` on Debian).
  Otherwise your system DNS stays, and the client says so.
- **Docker:** `connect` needs a privileged container.
- **Your session** is in `~/.config/bdvpn/`, readable only by you. It gives access to your
  Bitdefender account, not just the VPN.
- `status` asks `ipinfo.io` for your public IP.

Tested on Debian 12, Ubuntu 24.04 and Kali. On Fedora and Arch only the installation and
the queries were tested, not the tunnel.

Before opening an issue, read [SECURITY.md](SECURITY.md): some of this program's files and
output give access to your account.

## Before you use it

- It relies on services Bitdefender does not document. They can change or block it at any
  time.
- [Bitdefender's terms](https://www.bitdefender.com/en-us/site/view/subscription-agreement-and-terms-of-services-for-home-user-solutions)
  limit the service to personal, non-commercial use, and restrict reverse engineering and
  integration into other software except where the law allows it. **Using an unofficial
  client may breach them and could get your account suspended.** You decide.
- It does not bypass payment, device limits or access controls, and changes to do so will
  not be accepted.
- Do not ask Bitdefender for support with this client.

If you represent Bitdefender and have a concern, please open an issue.

## Uninstall

```bash
bdvpn down
bdvpn logout
bdvpn uninstall
rm -r ~/.config/bdvpn
sudo rm -f /etc/wireguard/bdvpn.conf
```

Then remove the device in Central to free the slot.

## License

[MIT](LICENSE). It covers this code only, not Bitdefender's services or trademarks.
