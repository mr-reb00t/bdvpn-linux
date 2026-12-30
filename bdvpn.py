#!/usr/bin/env python3
"""Unofficial Linux client for Bitdefender Premium VPN (WireGuard).

Not affiliated with, endorsed by or supported by Bitdefender.
You need your own account, a Premium VPN subscription and a free device slot.

    bdvpn login              once: sign in and register this machine
    bdvpn list --country ES  locations
    bdvpn connect madrid     new WireGuard config, tunnel up
    bdvpn connect madrid --kill-switch
    bdvpn status             tunnel and public IP
    bdvpn down               tunnel down
    bdvpn get madrid         only write the .conf
"""

import argparse
import difflib
import getpass
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

VERSION = "1.1.0"
PROG = os.path.basename(sys.argv[0])
USER_AGENT = f"bdvpn-linux/{VERSION}"

APP_ID = "com.bitdefender.vpn"
PARTNER_ID = "com.bitdefender"
NIMBUS = "https://nimbus.bitdefender.net"
CALLBACK = "https://login.bitdefender.com/android/callback/com.bitdefender.vpn"
LOGIN_URL = (f"https://login.bitdefender.com/?redirect_url={CALLBACK}"
             "&redirect_id=e42f5383-c0ef-4a01-92a7-23f30429e9b8")
DEVICES_URL = "https://central.bitdefender.com/devices"

VPN_API = "https://api.wlvpn.com/v3"
# Identifies the Bitdefender brand, not a user. Same value in every install.
VPN_API_KEY = "8195bb60a0904a75260657aeb1a6f568"
VPN_API_VERSION = "3.5"

WG_DIR = "/etc/wireguard"
SERVERS_TTL = 24 * 3600


class Error(Exception):
    pass


# --- local state -----------------------------------------------------------

def is_root():
    return hasattr(os, "geteuid") and os.geteuid() == 0


def config_dir():
    # Under sudo the session belongs to the invoking user, not to root.
    if is_root() and os.environ.get("SUDO_USER"):
        import pwd
        home = pwd.getpwnam(os.environ["SUDO_USER"]).pw_dir
        return os.path.join(home, ".config", "bdvpn")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "bdvpn")


CONFIG_DIR = config_dir()
SESSION = os.path.join(CONFIG_DIR, "session.json")
TOKEN = os.path.join(CONFIG_DIR, "token.json")
SERVERS = os.path.join(CONFIG_DIR, "servers.json")
API_HOSTS = os.path.join(CONFIG_DIR, "api-hosts.json")


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_private(path, text):
    """Write a file that is 0600 from its first byte."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def save_json(path, data):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = path + ".tmp"
    write_private(tmp, json.dumps(data, indent=1))
    if is_root() and os.environ.get("SUDO_UID"):
        owner = int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"])
        os.chown(CONFIG_DIR, *owner)
        os.chown(tmp, *owner)
    os.replace(tmp, path)


def session():
    s = load_json(SESSION)
    if not s.get("user_token") or not s.get("device_id"):
        raise Error(f"this machine is not registered. Run once:  {PROG} login")
    return s


# --- Bitdefender account ---------------------------------------------------

def http(url, body=None, headers=None):
    req = urllib.request.Request(
        url, json.dumps(body).encode() if body is not None else None,
        {"Content-Type": "application/json", "User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read())


def rpc(service, method, params, source=None):
    params = dict(params)
    if source:
        params["connect_source"] = {"user_token": source["user_token"],
                                    "device_id": source["device_id"], "app_id": APP_ID}
    try:
        reply = http(f"{NIMBUS}/{service}",
                     {"id": 1, "jsonrpc": "2.0", "method": method, "params": params})
    except urllib.error.HTTPError as e:
        raise Error(f"Bitdefender answered HTTP {e.code} to {method}") from None
    except OSError as e:
        raise Error(f"cannot reach Bitdefender: {e}") from None

    err = reply.get("error")
    if err:
        # Some services wrap the real error inside 'data'.
        inner = err["data"] if isinstance(err.get("data"), dict) else {}
        codes = {str(err.get("code")), str(inner.get("code"))}
        if "32004" in codes:
            raise Error(f"your Bitdefender session has expired. Run:  {PROG} login")
        if "39001" in codes:
            raise Error("no active VPN subscription for this machine. "
                        f"Check:  {PROG} account")
        if codes & {"1007", "1017"}:
            raise Error("sign-in code not valid or already used. "
                        f"Get a new one with:  {PROG} login")
        raise Error(f"{method}: {json.dumps(err)[:300]}")
    return reply.get("result") or {}


BROWSERS = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
            "brave-browser", "microsoft-edge", "chrome", "msedge")
# The trailing delimiter rejects a code that is still being written to the log.
CODE_RE = re.compile(r"[?&]user_token=([\w-]+\.[\w-]+\.[\w-]+)(?=[&\"#\\])")


def find_browser():
    for name in BROWSERS:
        if shutil.which(name):
            return shutil.which(name)
    for base in ("ProgramFiles", "ProgramFiles(x86)"):
        for rel in (r"Google\Chrome\Application\chrome.exe",
                    r"Microsoft\Edge\Application\msedge.exe"):
            path = os.path.join(os.environ.get(base, ""), rel)
            if os.environ.get(base) and os.path.exists(path):
                return path
    return None


def code_from_browser():
    """Open the official sign-in page and return the one-time code.

    The final page removes the code from the address bar, so it is read from
    the browser's own network log. Profile and log are temporary. The password
    is typed into Bitdefender's page; this program never sees it.
    """
    browser = find_browser()
    display = os.name != "posix" or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    if not browser or not display:
        raise Error("no Chromium-based browser with a display here.\n"
                    "On a computer that has one:   python3 bdvpn.py login --print-code\n"
                    f"Then on this machine:         {PROG} login --code -")

    print("Sign in in the window that opens. It closes by itself.", file=sys.stderr)
    profile = tempfile.mkdtemp(prefix="bdvpn-login-")
    log = os.path.join(profile, "net.json")
    proc = subprocess.Popen(
        [browser, f"--user-data-dir={profile}", f"--log-net-log={log}",
         "--no-first-run", "--no-default-browser-check", f"--app={LOGIN_URL}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        tail, pos = "", 0
        while True:
            closed = proc.poll() is not None
            try:
                with open(log, encoding="utf-8", errors="replace") as f:
                    f.seek(pos)
                    tail += f.read()
                    pos = f.tell()
            except FileNotFoundError:
                pass
            found = CODE_RE.search(tail)
            if found:
                return found.group(1)
            if closed:
                raise Error("window closed before finishing the sign-in")
            tail = tail[-8192:]
            time.sleep(0.5)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        shutil.rmtree(profile, ignore_errors=True)


def read_line(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.readline().strip()
    except OSError:
        return ""


def physical_macs():
    base = "/sys/class/net"
    if not os.path.isdir(base):
        return []
    return [mac.upper() for i in sorted(os.listdir(base))
            if os.path.exists(f"{base}/{i}/device")
            and (mac := read_line(f"{base}/{i}/address")).count(":") == 5]


def register_device(user_token, name):
    """Register this machine. The server assigns the device_id."""
    s = {"user_token": user_token, "name": name,
         "device_id": load_json(SESSION).get("device_id") or str(uuid.uuid4())}
    device = {"device_name": name,
              "device_model": read_line("/sys/class/dmi/id/product_name") or "Linux",
              "device_os": "linux",
              "device_os_arch": platform.machine(),
              "device_type": "computer"}
    macs = physical_macs()
    if macs:
        device["macs"] = macs
    reply = rpc("connect/app_mgmt", "connect_app", {"app_id": APP_ID, "device": device}, s)
    if not reply.get("device_id"):
        raise Error("the server did not return a device_id")
    s["device_id"] = reply["device_id"]
    return s


def check_subscription(s):
    reply = rpc("connect/subscription", "check", {"format": "v4"}, s)
    if reply.get("status") == 0:
        return reply
    reason = reply.get("reason") or "unknown reason"
    if reason in ("NO_AVAILABLE_SLOTS", "DEVICE_QUOTA_EXCEEDED"):
        raise Error(f"no free device slots. Remove a device at {DEVICES_URL} "
                    f"and run:  {PROG} account")
    raise Error(f"subscription not valid: {reason}")


# --- VPN backend -----------------------------------------------------------

def new_vpn_token(s):
    z = time.strftime("%z")
    reply = rpc("connect/vpn", "enable_vpn",
                {"utc_offset": f"{z[:3]}:{z[3:5]}", "tokens_expired": True}, s)
    if not reply.get("access_token"):
        raise Error("Bitdefender did not return a VPN token")
    save_json(TOKEN, {"access_token": reply["access_token"]})
    return reply["access_token"]


def vpn_api(path, body=None):
    s = session()
    token = load_json(TOKEN).get("access_token")
    fresh = not token
    if fresh:
        token = new_vpn_token(s)
    while True:
        try:
            return http(f"{VPN_API}/{path}", body, {
                "Authorization": f"Bearer {token}",
                "X-API-Key": VPN_API_KEY, "X-API-Version": VPN_API_VERSION})
        except urllib.error.HTTPError as e:
            if e.code == 401 and not fresh:
                token, fresh = new_vpn_token(s), True
                continue
            raise Error(f"VPN API, HTTP {e.code}: "
                        f"{e.read().decode(errors='replace')[:300]}") from None
        except OSError as e:
            raise Error(f"cannot reach the VPN API: {e}") from None


def servers(refresh=False):
    cache = load_json(SERVERS)
    if not refresh and time.time() - cache.get("time", 0) < SERVERS_TTL:
        return cache["servers"]
    reply = vpn_api("servers?simple_type=true")
    found = reply if isinstance(reply, list) else reply.get("servers", [])
    found = sorted((x for x in found if not x.get("maintenance")),
                   key=lambda x: x.get("capacity", 100))
    if not found:
        raise Error("the server list came back empty")
    save_json(SERVERS, {"time": time.time(), "servers": found})
    return found


def norm(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def pick(location, refresh=False):
    """Least loaded server for a FQDN, airport code, city or country code."""
    q = norm(location)
    if not q:
        raise Error("empty location")
    everything = servers(refresh)
    # Partial city last, or 'ES' would match Buenos Air-es before Spain.
    for match in (lambda x: norm(x["name"]) == q,
                  lambda x: norm(x["pop"]) == q,
                  lambda x: norm(x["city"]) == q,
                  lambda x: norm(x["country"]) == q,
                  lambda x: q in norm(x["city"])):
        found = next((x for x in everything if match(x)), None)
        if found:
            print(f"{found['city']}, {found['country']}: {found['name']} "
                  f"(load {found.get('capacity', '?')}%)")
            return found
    close = difflib.get_close_matches(location, {x["city"] for x in everything}, 5)
    raise Error(f"unknown location '{location}'. "
                + (f"Did you mean {', '.join(close)}?" if close else f"Try:  {PROG} list"))


def keypair():
    """The private key never leaves this machine."""
    try:
        private = subprocess.run(["wg", "genkey"], capture_output=True, check=True).stdout
        public = subprocess.run(["wg", "pubkey"], input=private,
                                capture_output=True, check=True).stdout
    except FileNotFoundError:
        raise Error("'wg' not found. Install wireguard-tools") from None
    return private.decode().strip(), public.decode().strip()


def wireguard_config(server, dns=True):
    s = session()
    private, public = keypair()
    # The backend keeps one peer per uuid. Using the device_id means one tunnel
    # per registered machine: each new config replaces the previous one.
    reply = vpn_api("wireguard", {"server": server["name"], "publickey": public,
                                  "uuid": s["device_id"], "allowlan": False})
    try:
        iface, peer = reply["config"]["Interface"], reply["config"]["Peer"]
        lines = [f"# {server['city']}, {server['country']} ({server['name']})",
                 "[Interface]", f"PrivateKey = {private}", f"Address = {iface['Address']}"]
        if dns and iface.get("DNS"):
            lines.append(f"DNS = {', '.join(iface['DNS'])}")
        # The tunnel only carries IPv4. ::/0 drops IPv6 instead of leaking it.
        routes = "0.0.0.0/0" + (", ::/0" if read_line("/proc/net/if_inet6") else "")
        lines += ["", "[Peer]", f"PublicKey = {peer['PublicKey']}",
                  f"Endpoint = {peer['Endpoint']}", f"AllowedIPs = {routes}",
                  "PersistentKeepalive = 25", ""]
    except (KeyError, TypeError):
        raise Error("unexpected answer from the VPN API") from None
    return "\n".join(lines)


# --- commands --------------------------------------------------------------

def as_root(*cmd, **kw):
    cmd = list(cmd) if is_root() else ["sudo", *cmd]
    try:
        return subprocess.run(cmd, **kw)
    except FileNotFoundError:
        raise Error(f"'{cmd[0]}' not found") from None


# --- kill switch -----------------------------------------------------------

KS_TABLE = "bdvpn_killswitch"
KS_HINT = (f"The kill switch is still on, so nothing leaves this machine. "
           f"Retry, or turn it off with:  {PROG} down")

# The leading add+delete makes the replacement atomic: there is never a moment
# without rules when changing location.
KS_RULES = """
table inet {table}
delete table inet {table}
table inet {table} {{
    set api {{ type ipv4_addr; elements = {{ {api} }} }}
    chain allowed {{
        oifname {{ "lo", "{interface}" }} accept
        ip daddr {endpoint} udp dport {port} accept
        ip daddr @api tcp dport 443 accept
        {dns}
        ip daddr {{ 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, 224.0.0.0/4, 255.255.255.255 }} accept
        ip6 daddr {{ fe80::/10, fc00::/7, ff00::/8 }} accept
    }}
    chain output {{
        type filter hook output priority 0; policy drop;
        jump allowed
    }}
    chain forward {{
        type filter hook forward priority 0; policy drop;
        jump allowed
    }}
}}
"""


def nft(rules):
    if as_root("nft", "-f", "-", input=rules.encode()).returncode:
        raise Error("cannot set the kill switch. Is nftables installed?")


def kill_switch_on():
    return as_root("nft", "list", "table", "inet", KS_TABLE,
                   capture_output=True).returncode == 0


def kill_switch_off():
    nft(f"delete table inet {KS_TABLE}\n")


def pin_api_hosts(active):
    """Fix the API addresses, so they work while the kill switch blocks DNS."""
    names = [urllib.parse.urlsplit(u).hostname for u in (NIMBUS, VPN_API)]
    resolve = socket.getaddrinfo
    known = load_json(API_HOSTS)
    for name in names:
        try:
            found = {r[4][0] for r in resolve(name, 443, socket.AF_INET, socket.SOCK_STREAM)}
        except OSError as e:
            if not known.get(name):
                raise Error(f"cannot resolve {name}: {e}") from None
        else:
            known[name] = sorted(found)
    save_json(API_HOSTS, known)
    addresses = sorted({ip for name in names for ip in known[name]})
    if active:
        nft(f"add element inet {KS_TABLE} api {{ {', '.join(addresses)} }}\n")

    def pinned(host, port, *args, **kwargs):
        if host in names:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                    for ip in known[host]]
        return resolve(host, port, *args, **kwargs)
    socket.getaddrinfo = pinned
    return addresses


def set_kill_switch(interface, config, addresses, dns):
    endpoint = re.search(r"^Endpoint = (\d+(?:\.\d+){3}):(\d+)$", config, re.M)
    if not endpoint:
        raise Error("unexpected endpoint, cannot set the kill switch")
    nft(KS_RULES.format(
        table=KS_TABLE, interface=interface, api=", ".join(addresses),
        endpoint=endpoint[1], port=endpoint[2],
        # With the VPN's DNS in use, a resolver in the LAN would be a leak.
        dns="meta l4proto { tcp, udp } th dport { 53, 853 } drop" if dns else ""))


def interface_name(name):
    if not re.fullmatch(r"[A-Za-z0-9_=+.-]{1,15}", name) or name in (".", ".."):
        raise argparse.ArgumentTypeError("up to 15 letters, digits or _=+.-")
    return name


def cmd_login(args):
    if args.code:
        text = args.code
        if text == "-":
            text = getpass.getpass("code (hidden): ") if sys.stdin.isatty() else sys.stdin.readline()
        text = text.strip()
        found = CODE_RE.search(text + "&")
        code = found.group(1) if found else text
    else:
        code = code_from_browser()
    if args.print_code:
        print(code)
        return

    reply = rpc("connect/login", "connect",
                {"partner_user_token": code, "partner_id": PARTNER_ID,
                 "app_id": APP_ID, "redirect_url": CALLBACK})
    if not reply.get("user_token"):
        raise Error("the sign-in did not return a session")
    s = register_device(reply["user_token"], args.name or socket.gethostname())
    # Save now: the code is spent and the machine is registered even if the
    # subscription check fails.
    save_json(SESSION, s)
    sub = check_subscription(s)
    new_vpn_token(s)
    print(f"'{s['name']}' registered. Device slots in use: "
          f"{sub.get('active_slots')}/{sub.get('slots')}")
    print(f"Now:  {PROG} connect <city|country>")


def cmd_logout(args):
    s = session()
    try:
        rpc("connect/login", "logout", {}, s)
    except Error as e:
        print(e, file=sys.stderr)
    # Keep the device_id so signing in again reuses the same slot.
    save_json(SESSION, {"device_id": s["device_id"]})
    if os.path.exists(TOKEN):
        os.unlink(TOKEN)
    print(f"Signed out. To free the device slot: {DEVICES_URL}")


def cmd_account(args):
    s = session()
    sub = check_subscription(s)
    new_vpn_token(s)
    print(f"machine       {s['name']}")
    print(f"device_id     {s['device_id']}")
    print(f"subscription  {sub.get('bundle_friendly_name')}, until "
          f"{time.strftime('%Y-%m-%d', time.localtime(sub.get('end_date', 0)))}")
    print(f"device slots  {sub.get('active_slots')}/{sub.get('slots')}")


def cmd_keepalive(args):
    s = session()
    rpc("connect/user_info", "getInfo", {}, s)
    rpc("connect/ping", "ping", {}, s)
    print("session alive")


def cmd_list(args):
    cities = {}
    for x in servers(args.refresh):
        if args.country and x["country"].lower() != args.country.lower():
            continue
        if args.search and norm(args.search) not in norm(x["city"]):
            continue
        cities.setdefault((x["country"], x["city"], x["pop"]), []).append(x)
    print(f"{'':<4}{'CITY':<30}{'CODE':<6}{'SERVERS':>7}{'LOAD':>7}")
    for (country, city, pop), found in sorted(cities.items()):
        print(f"{country:<4}{city:<30}{pop:<6}{len(found):>7}{found[0].get('capacity', '?'):>6}%")


def cmd_get(args):
    server = pick(args.location, args.refresh)
    path = args.output or f"{norm(server['city'])}.conf"
    write_private(path, wireguard_config(server))
    print(f"written: {path}")


def cmd_connect(args):
    session()
    was_on = kill_switch_on()
    # Changing location must not turn it off silently.
    kill_switch = args.kill_switch or was_on
    addresses = pin_api_hosts(was_on) if kill_switch else []
    try:
        bring_up(args, kill_switch, addresses)
    except Error as e:
        if was_on:
            raise Error(f"{e}\n{KS_HINT}") from None
        if kill_switch and kill_switch_on():
            kill_switch_off()
        raise


def bring_up(args, kill_switch, addresses):
    server = pick(args.location, args.refresh)
    name = args.interface

    # Down first: the new config kills the current peer, so a request sent
    # through the tunnel would never get its answer.
    if os.path.exists(f"/sys/class/net/{name}"):
        as_root("wg-quick", "down", name)

    # wg-quick aborts if DNS is set and resolvconf is missing.
    dns = bool(shutil.which("resolvconf", path=f"{os.environ.get('PATH', '')}:/usr/sbin:/sbin"))
    if not dns:
        print("note: 'resolvconf' not found, keeping the system DNS. "
              "To use the VPN's DNS install openresolv", file=sys.stderr)
    config = wireguard_config(server, dns)
    if kill_switch:
        set_kill_switch(name, config, addresses, dns)
    path = f"{WG_DIR}/{name}.conf"
    # Through stdin: the private key never touches a command line or /tmp.
    if as_root("install", "-D", "-m600", "/dev/stdin", path, input=config.encode()).returncode:
        raise Error(f"cannot write {path}")
    if as_root("wg-quick", "up", name).returncode:
        raise Error("wg-quick failed")

    for _ in range(20):
        out = as_root("wg", "show", name, "latest-handshakes",
                      capture_output=True, text=True).stdout.split()
        if out and out[-1] != "0":
            print("connected" + (", kill switch on" if kill_switch else ""))
            return
        time.sleep(0.5)
    as_root("wg-quick", "down", name)
    raise Error("no handshake after 10 s, tunnel removed. Try another location")


def cmd_down(args):
    blocked = kill_switch_on()
    # The tunnel may be gone already with the kill switch still blocking.
    if os.path.exists(f"/sys/class/net/{args.interface}"):
        if as_root("wg-quick", "down", args.interface).returncode:
            raise Error("wg-quick failed")
    elif not blocked:
        raise Error("not connected")
    if blocked:
        kill_switch_off()
        print("kill switch off")


def cmd_status(args):
    as_root("wg", "show")
    print(f"\nkill switch: {'on' if kill_switch_on() else 'off'}")
    try:
        ip = http("https://ipinfo.io/json")
        print(f"public IP: {ip.get('ip')}  {ip.get('city')}, {ip.get('country')} ({ip.get('org')})")
    except (OSError, ValueError) as e:
        print(f"cannot check the public IP: {e}")


SERVICE = """[Unit]
Description=bdvpn: daily session keepalive
Wants=network-online.target
After=network-online.target
ConditionPathExists={session}

[Service]
Type=oneshot
User={user}
ExecStart=/usr/local/bin/bdvpn keepalive
"""

TIMER = """[Unit]
Description=bdvpn: daily session keepalive

[Timer]
OnBootSec=2min
OnCalendar=daily
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
"""

UNITS = "/etc/systemd/system"


def run_all(*commands):
    for cmd in commands:
        if as_root(*cmd).returncode:
            raise Error(f"failed: {' '.join(cmd)}")


def has_systemd():
    return os.path.isdir("/run/systemd/system")


def cmd_install(args):
    run_all(("install", "-D", "-m755", os.path.abspath(__file__), "/usr/local/bin/bdvpn"))
    if not has_systemd():
        print("installed: /usr/local/bin/bdvpn\n"
              "no systemd here: run 'bdvpn keepalive' daily from cron")
        return
    user = os.environ.get("SUDO_USER") or getpass.getuser()
    with tempfile.TemporaryDirectory() as d:
        for name, text in (("service", SERVICE.format(user=user, session=SESSION)),
                           ("timer", TIMER)):
            with open(f"{d}/bdvpn-keepalive.{name}", "w", encoding="utf-8") as f:
                f.write(text)
        run_all(("install", "-m644", f"{d}/bdvpn-keepalive.service",
                 f"{d}/bdvpn-keepalive.timer", UNITS),
                ("systemctl", "daemon-reload"),
                ("systemctl", "enable", "--now", "bdvpn-keepalive.timer"))
    print("installed: /usr/local/bin/bdvpn and bdvpn-keepalive.timer")


def cmd_uninstall(args):
    if has_systemd() and os.path.exists(f"{UNITS}/bdvpn-keepalive.timer"):
        run_all(("systemctl", "disable", "--now", "bdvpn-keepalive.timer"),
                ("rm", "-f", f"{UNITS}/bdvpn-keepalive.service",
                 f"{UNITS}/bdvpn-keepalive.timer"),
                ("systemctl", "daemon-reload"))
    run_all(("rm", "-f", "/usr/local/bin/bdvpn"))
    print(f"removed. Your session is still in {CONFIG_DIR}")


def main():
    # Keep our messages in order with the output of wg-quick when piped.
    sys.stdout.reconfigure(line_buffering=True)
    p = argparse.ArgumentParser(prog="bdvpn", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=VERSION)
    p.add_argument("--refresh", action="store_true", help="ignore the cached server list")
    sub = p.add_subparsers(dest="command", required=True, metavar="command")

    c = sub.add_parser("login", help="sign in and register this machine (once)")
    c.add_argument("--name", help="name shown in Bitdefender Central (default: hostname)")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--code", help="code obtained on another computer; '-' asks for it")
    g.add_argument("--print-code", action="store_true",
                   help="only sign in and print the code, register nothing")
    c.set_defaults(run=cmd_login)

    c = sub.add_parser("list", help="list locations")
    c.add_argument("--country", help="two-letter code: ES, NL, US...")
    c.add_argument("--search", help="part of a city name")
    c.set_defaults(run=cmd_list)

    c = sub.add_parser("connect", help="new config and tunnel up")
    c.add_argument("location", help="country, city, airport code or server name")
    c.add_argument("-i", "--interface", default="bdvpn", type=interface_name)
    c.add_argument("-k", "--kill-switch", action="store_true",
                   help="block all traffic outside the tunnel until 'down'")
    c.set_defaults(run=cmd_connect)

    c = sub.add_parser("down", help="tunnel and kill switch down")
    c.add_argument("-i", "--interface", default="bdvpn", type=interface_name)
    c.set_defaults(run=cmd_down)

    c = sub.add_parser("get", help="write a .conf without connecting")
    c.add_argument("location", help="country, city, airport code or server name")
    c.add_argument("-o", "--output")
    c.set_defaults(run=cmd_get)

    for name, run, text in (
            ("status", cmd_status, "tunnel and public IP"),
            ("account", cmd_account, "subscription and device slots"),
            ("logout", cmd_logout, "sign this machine out"),
            ("keepalive", cmd_keepalive, "mark the session as in use"),
            ("install", cmd_install, "install to /usr/local/bin with a daily keepalive"),
            ("uninstall", cmd_uninstall, "undo install")):
        sub.add_parser(name, help=text).set_defaults(run=run)

    args = p.parse_args()
    try:
        args.run(args)
    except Error as e:
        sys.exit(f"error: {e}")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
