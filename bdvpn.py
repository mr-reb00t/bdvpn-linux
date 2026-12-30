#!/usr/bin/env python3
"""Unofficial Linux client for Bitdefender Premium VPN (WireGuard).

Not affiliated with, endorsed by or supported by Bitdefender.
You need your own account, a Premium VPN subscription and a free device slot.

    bdvpn login              once: sign in and register this machine
    bdvpn list --country ES  locations
    bdvpn connect madrid     new WireGuard config, tunnel up
    bdvpn connect fastest    the location with the lowest latency
    bdvpn connect madrid -k  with kill switch
    bdvpn status             tunnel and public IP
    bdvpn down               tunnel down
    bdvpn run madrid -- curl https://ipinfo.io/json
                             only that program through the VPN
    bdvpn autoconnect on madrid
                             connect at boot and reconnect if it drops
"""

import argparse
import concurrent.futures
import contextlib
import difflib
import getpass
import glob
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

VERSION = "1.2.0"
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

RELEASE = "https://github.com/mr-reb00t/bdvpn-linux/releases/latest/download/bdvpn.py"
INSTALLED = "/usr/local/bin/bdvpn"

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
LATENCY = os.path.join(CONFIG_DIR, "latency.json")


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


@contextlib.contextmanager
def locked():
    """One change to the network at a time, across processes."""
    import fcntl
    os.makedirs(CONFIG_DIR, exist_ok=True)
    fd = os.open(os.path.join(CONFIG_DIR, "lock"), os.O_RDONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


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
            "brave-browser", "microsoft-edge", "chrome", "msedge", "firefox", "firefox-esr")
# The trailing delimiter rejects a code that is still being written to the log.
CODE_RE = re.compile(r"[?&]user_token=([\w-]+\.[\w-]+\.[\w-]+)(?=[&\"#\\\s])")

FIREFOX_PREFS = """user_pref("browser.aboutwelcome.enabled", false);
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("termsofuse.bypassNotification", true);
"""


def find_browser():
    for name in BROWSERS:
        if shutil.which(name):
            return shutil.which(name)
    for base in ("ProgramFiles", "ProgramFiles(x86)"):
        for rel in (r"Google\Chrome\Application\chrome.exe",
                    r"Microsoft\Edge\Application\msedge.exe",
                    r"Mozilla Firefox\firefox.exe"):
            path = os.path.join(os.environ.get(base, ""), rel)
            if os.environ.get(base) and os.path.exists(path):
                return path
    return None


def browser_command(browser, profile):
    """Command, extra environment and log files that will contain the code."""
    log = os.path.join(profile, "net.log")
    if "firefox" in os.path.basename(browser).lower():
        with open(os.path.join(profile, "user.js"), "w", encoding="utf-8") as f:
            f.write(FIREFOX_PREFS)
        # Level 3 logs request lines and headers, not form contents.
        return ([browser, "--no-remote", "--profile", profile, LOGIN_URL],
                {"MOZ_LOG": "sync,nsHttp:3", "MOZ_LOG_FILE": log}, log + "*")
    return ([browser, f"--user-data-dir={profile}", f"--log-net-log={log}",
             "--no-first-run", "--no-default-browser-check", f"--app={LOGIN_URL}"],
            {}, log)


def code_from_browser():
    """Open the official sign-in page and return the one-time code.

    The final page removes the code from the address bar, so it is read from
    the browser's own network log. Profile and log are temporary. The password
    is typed into Bitdefender's page; this program never sees it.
    """
    browser = find_browser()
    display = os.name != "posix" or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    if not browser or not display:
        raise Error("no supported browser with a display here.\n"
                    "On a computer that has one:   python3 bdvpn.py login --print-code\n"
                    f"Then on this machine:         {PROG} login --code -")

    print("Sign in in the window that opens. It closes by itself.", file=sys.stderr)
    # Not in /tmp nor hidden: snap browsers have their own /tmp and cannot
    # read hidden files in the home directory.
    profile = tempfile.mkdtemp(prefix="bdvpn-login-", dir=os.path.expanduser("~"))
    command, env, logs = browser_command(browser, profile)
    proc = subprocess.Popen(command, env={**os.environ, **env},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        state = {}  # log file -> (position, last characters)
        while True:
            closed = proc.poll() is not None
            for log in glob.glob(logs):
                pos, tail = state.get(log, (0, ""))
                with open(log, encoding="utf-8", errors="replace") as f:
                    f.seek(pos)
                    tail += f.read()
                    pos = f.tell()
                found = CODE_RE.search(tail)
                if found:
                    return found.group(1)
                state[log] = pos, tail[-8192:]
            if closed:
                raise Error("window closed before finishing the sign-in")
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


def ping(address):
    out = subprocess.run(["ping", "-n", "-c1", "-W1", address], capture_output=True,
                         text=True, env={**os.environ, "LC_ALL": "C"}).stdout
    found = re.search(r"time=([\d.]+)", out)
    return float(found[1]) if found else None


def cities_by_latency(everything, measure):
    """Cities, nearest first. Without 'measure', the last known order."""
    if measure:
        if not shutil.which("ping"):
            raise Error("'ping' not found. Install iputils-ping")
        print("measuring latency...")
        best = {}
        for x in everything:  # sorted by load
            best.setdefault(f"{x['country']}/{x['city']}", x["ip_address"])
        with concurrent.futures.ThreadPoolExecutor(40) as pool:
            times = dict(zip(best, pool.map(ping, best.values())))
        times = {city: ms for city, ms in times.items() if ms is not None}
        if times:
            save_json(LATENCY, times)
    else:
        times = load_json(LATENCY)
    if not times:
        raise Error("no latency data. Run 'connect fastest' while disconnected")
    return sorted(times, key=times.get)


def pick(location, refresh=False, avoid=(), measure=True):
    """Least loaded server for a FQDN, airport code, city or country code."""
    q = norm(location)
    if not q:
        raise Error("empty location")
    everything = servers(refresh)
    if q == "fastest":
        rank = {city: i for i, city in enumerate(cities_by_latency(everything, measure))}
        near = [x for x in everything if f"{x['country']}/{x['city']}" in rank]
        searches = [sorted(near, key=lambda x: rank[f"{x['country']}/{x['city']}"])]
    else:
        # Partial city last, or 'ES' would match Buenos Air-es before Spain.
        searches = ([x for x in everything if match(x)] for match in (
            lambda x: norm(x["name"]) == q,
            lambda x: norm(x["pop"]) == q,
            lambda x: norm(x["city"]) == q,
            lambda x: norm(x["country"]) == q,
            lambda x: q in norm(x["city"])))
    for matches in searches:
        if matches:
            # If everything failed recently, start over.
            found = next((x for x in matches if x["name"] not in avoid), matches[0])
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
        {endpoint}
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


resolve = socket.getaddrinfo


def pin_api_hosts(active):
    """Fix the API addresses, so they work while the kill switch blocks DNS."""
    names = [urllib.parse.urlsplit(u).hostname for u in (NIMBUS, VPN_API)]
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


def kill_switch_rules(interface, addresses, dns, config=None):
    """Without a config, only the API is reachable: enough to get one."""
    allowed = ""
    if config:
        endpoint = re.search(r"^Endpoint = (\d+(?:\.\d+){3}):(\d+)$", config, re.M)
        if not endpoint:
            raise Error("unexpected endpoint, cannot set the kill switch")
        allowed = f"ip daddr {endpoint[1]} udp dport {endpoint[2]} accept"
    return KS_RULES.format(
        table=KS_TABLE, interface=interface, api=", ".join(addresses), endpoint=allowed,
        # With the VPN's DNS in use, a resolver in the LAN would be a leak.
        dns="meta l4proto { tcp, udp } th dport { 53, 853 } drop" if dns else "")


def has_resolvconf():
    return bool(shutil.which("resolvconf", path=f"{os.environ.get('PATH', '')}:/usr/sbin:/sbin"))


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


def exists(interface):
    return os.path.exists(f"/sys/class/net/{interface}")


def clean_leftovers(name):
    """If something else removed the interface, wg-quick cannot undo its rules."""
    tables = as_root("nft", "list", "tables", capture_output=True, text=True).stdout
    if f"wg-quick-{name}\n" not in tables:
        return
    for family, version in (("ip", "-4"), ("ip6", "-6")):
        as_root("nft", "delete", "table", family, f"wg-quick-{name}", capture_output=True)
        # Another wg-quick tunnel may be using the same routing table.
        if as_root("ip", version, "route", "show", "table", "51820",
                   capture_output=True, text=True).stdout.strip():
            continue
        if as_root("ip", version, "rule", "del", "not", "from", "all", "fwmark", "51820",
                   "table", "51820", capture_output=True).returncode == 0:
            as_root("ip", version, "rule", "del", "table", "main",
                    "suppress_prefixlength", "0", capture_output=True)
    if has_resolvconf():
        for prefix in ("", "tun."):  # Debian's resolvconf uses the prefix
            as_root("resolvconf", "-d", prefix + name, "-f", capture_output=True)


def handshake_age(interface):
    """Seconds since the last handshake, or None."""
    out = as_root("wg", "show", interface, "latest-handshakes",
                  capture_output=True, text=True).stdout.split()
    return time.time() - int(out[-1]) if out and out[-1] != "0" else None


def cmd_connect(args):
    session()
    stop_autoconnect()
    with locked():
        connect(args.location, args.interface, args.kill_switch, args.refresh)


def connect(location, name, kill_switch, refresh=False, avoid=()):
    if namespace_exists():
        if namespace_pids():
            raise Error("'bdvpn run' is in use. Close those programs first")
        remove_namespace()
    was_on = kill_switch_on()
    # Changing location must not turn it off silently.
    kill_switch = kill_switch or was_on
    addresses = pin_api_hosts(was_on) if kill_switch else []
    # Latency measured through a tunnel, or blocked, would mean nothing.
    server = pick(location, refresh, avoid, measure=not was_on and not exists(name))
    try:
        bring_up(server, name, kill_switch, addresses)
    except NoHandshake as e:
        e.server = server["name"]
        if was_on:
            e.args = (f"{e}\n{KS_HINT}",)
        elif kill_switch:
            kill_switch_off()
        raise
    except Error as e:
        if was_on:
            raise Error(f"{e}\n{KS_HINT}") from None
        if kill_switch and kill_switch_on():
            kill_switch_off()
        raise


class NoHandshake(Error):
    server = None


def bring_up(server, name, kill_switch, addresses):
    # Down first: the new config kills the current peer, so a request sent
    # through the tunnel would never get its answer.
    if exists(name):
        as_root("wg-quick", "down", name)
    else:
        clean_leftovers(name)

    # wg-quick aborts if DNS is set and resolvconf is missing.
    dns = has_resolvconf()
    if not dns:
        print("note: 'resolvconf' not found, keeping the system DNS. "
              "To use the VPN's DNS install openresolv", file=sys.stderr)
    config = wireguard_config(server, dns)
    if kill_switch:
        nft(kill_switch_rules(name, addresses, dns, config))
    path = f"{WG_DIR}/{name}.conf"
    # Through stdin: the private key never touches a command line or /tmp.
    if as_root("install", "-D", "-m600", "/dev/stdin", path, input=config.encode()).returncode:
        raise Error(f"cannot write {path}")
    if as_root("wg-quick", "up", name).returncode:
        raise Error("wg-quick failed")

    if wait_handshake(name):
        print("connected" + (", kill switch on" if kill_switch else ""))
        return
    as_root("wg-quick", "down", name)
    raise NoHandshake("no handshake after 10 s, tunnel removed. Try another location")


def wait_handshake(interface):
    for _ in range(20):
        if handshake_age(interface) is not None:
            return True
        time.sleep(0.5)
    return False


def cmd_down(args):
    stopped = stop_autoconnect()
    with locked():
        blocked = kill_switch_on()
        # The tunnel may be gone already with the kill switch still blocking.
        if exists(args.interface):
            if as_root("wg-quick", "down", args.interface).returncode:
                raise Error("wg-quick failed")
        else:
            clean_leftovers(args.interface)
            if not blocked and not stopped:
                raise Error("not connected")
        if blocked:
            kill_switch_off()
            print("kill switch off")


def cmd_status(args):
    as_root("wg", "show")
    print(f"\nkill switch: {'on' if kill_switch_on() else 'off'}")
    unit = load_text(f"{UNITS}/{AUTO}")
    if unit:
        location = re.search(r" watch (\w+)", unit)[1]
        state = "running" if autoconnect_running() else "stopped until next boot"
        print(f"autoconnect: {location}, {state}")
    try:
        ip = http("https://ipinfo.io/json")
        print(f"public IP: {ip.get('ip')}  {ip.get('city')}, {ip.get('country')} ({ip.get('org')})")
    except (OSError, ValueError) as e:
        print(f"cannot check the public IP: {e}")


# --- one program through the VPN -------------------------------------------

NS = "bdvpn"
NS_IF = "bdvpn-ns"


def namespace_exists():
    return os.path.exists(f"/run/netns/{NS}")


def namespace_pids():
    return as_root("ip", "netns", "pids", NS, capture_output=True, text=True).stdout.split()


def remove_namespace():
    as_root("ip", "netns", "del", NS, capture_output=True)
    as_root("ip", "link", "del", NS_IF, capture_output=True)
    as_root("rm", "-rf", f"/etc/netns/{NS}")


def create_namespace(server):
    config = wireguard_config(server)
    address = re.search(r"^Address = (.+)$", config, re.M)[1]
    dns = re.search(r"^DNS = (.+)$", config, re.M)
    peer = re.sub(r"^(Address|DNS) = .*\n", "", config, flags=re.M)
    # nss-resolve would ask the system resolver, outside the namespace.
    nss = re.sub(r"^hosts:.*$", "hosts: files dns", load_text("/etc/nsswitch.conf"), flags=re.M)
    try:
        # Created outside and moved in: the encrypted UDP leaves through the
        # normal network, and inside there is no route but the tunnel.
        run_all(("ip", "netns", "add", NS),
                ("ip", "link", "add", NS_IF, "type", "wireguard"))
        if as_root("wg", "setconf", NS_IF, "/dev/stdin", input=peer.encode()).returncode:
            raise Error("wg setconf failed")
        run_all(("ip", "link", "set", NS_IF, "netns", NS),
                ("ip", "-n", NS, "addr", "add", address, "dev", NS_IF),
                ("ip", "-n", NS, "link", "set", "lo", "up"),
                ("ip", "-n", NS, "link", "set", NS_IF, "mtu", "1420", "up"),
                ("ip", "-n", NS, "route", "add", "default", "dev", NS_IF),
                ("mkdir", "-p", f"/etc/netns/{NS}"))
        resolv = "".join(f"nameserver {x.strip()}\n" for x in dns[1].split(",")) if dns else ""
        for name, text in (("resolv.conf", resolv), ("nsswitch.conf", nss)):
            if text:
                as_root("install", "-m644", "/dev/stdin", f"/etc/netns/{NS}/{name}",
                        input=text.encode())
        for _ in range(20):
            out = as_root("ip", "netns", "exec", NS, "wg", "show", NS_IF, "latest-handshakes",
                          capture_output=True, text=True).stdout.split()
            if out and out[-1] != "0":
                return
            time.sleep(0.5)
        raise Error("no handshake after 10 s. Try another location")
    except Error:
        remove_namespace()
        raise


def cmd_run(args):
    command = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not command:
        raise Error(f"missing program. Example:  {PROG} run madrid -- firefox")
    session()
    # The environment goes in a private file: sudo drops it, and on the
    # command line everybody could read it.
    fd, request = tempfile.mkstemp(prefix="run-", dir=CONFIG_DIR)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"argv": command, "env": dict(os.environ), "location": args.location,
                   "uid": os.getuid(), "gid": os.getgid()}, f)
    signal.signal(signal.SIGINT, lambda *_: None)  # Ctrl+C is for the program
    try:
        sys.exit(as_root(sys.executable, os.path.abspath(__file__), "_run", request).returncode)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(request)


def cmd_run_root(args):
    """Root side of 'run': a single process, so sudo asks only once."""
    location = norm(load_json(args.request)["location"])
    marker = os.path.join(CONFIG_DIR, "run.json")
    signal.signal(signal.SIGINT, lambda *_: None)
    with locked():
        # One tunnel per machine: a second one would kill the first.
        if kill_switch_on() or exists("bdvpn"):
            raise Error(f"already connected: everything uses the VPN. First:  {PROG} down")
        if namespace_exists() and not namespace_pids():
            remove_namespace()
        if not namespace_exists():
            create_namespace(pick(location))
            save_json(marker, {"location": location})
        elif load_json(marker).get("location") != location:
            raise Error(f"'run' is already in use with '{load_json(marker).get('location')}'")
        child = subprocess.Popen(["ip", "netns", "exec", NS, sys.executable,
                                  os.path.abspath(__file__), "_exec", args.request])
        # Hold the lock until the program is inside, or another 'run' that
        # finishes now would find the namespace empty and remove it.
        while child.poll() is None and str(child.pid) not in namespace_pids():
            time.sleep(0.05)
    code = child.wait()
    with locked():
        if namespace_exists() and not namespace_pids():
            remove_namespace()
    sys.exit(code if code >= 0 else 128 - code)


def cmd_exec(args):
    """Inside the namespace: become the user again and run the program."""
    import pwd
    request = load_json(args.request)
    os.unlink(args.request)
    uid, gid = request["uid"], request["gid"]
    os.initgroups(pwd.getpwuid(uid).pw_name, gid)
    os.setgid(gid)
    os.setuid(uid)
    try:
        os.execvpe(request["argv"][0], request["argv"], request["env"])
    except OSError as e:
        print(f"error: {request['argv'][0]}: {e.strerror}", file=sys.stderr)
        sys.exit(127)


# --- start at boot and reconnect -------------------------------------------

AUTO = "bdvpn-autoconnect.service"
BLOCK = "bdvpn-killswitch.service"

# SUDO_* tell the client whose session to use, as when run with sudo.
AUTO_UNIT = """[Unit]
Description=bdvpn: connect and reconnect
Wants=network-online.target
After=network-online.target nftables.service

[Service]
Environment=SUDO_USER={user} SUDO_UID={uid} SUDO_GID={gid}
ExecStart={exe} watch {location}{flag}
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
"""

# Like a firewall: in place before the network comes up.
BLOCK_UNIT = """[Unit]
Description=bdvpn: kill switch at boot
DefaultDependencies=no
RequiresMountsFor={config}
Wants=network-pre.target
Before=network-pre.target shutdown.target
After=nftables.service
Conflicts=shutdown.target

[Service]
Type=oneshot
RemainAfterExit=yes
Environment=SUDO_USER={user} SUDO_UID={uid} SUDO_GID={gid}
ExecStart={exe} block

[Install]
WantedBy=sysinit.target
"""

CHECK_EVERY = 15
# WireGuard renews the handshake every 2 minutes; at 3 the tunnel is dead.
DEAD_AFTER = 180


def load_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def autoconnect_running():
    # 'activating' while systemd waits to restart it after a failure.
    return has_systemd() and subprocess.run(
        ["systemctl", "is-active", AUTO], capture_output=True,
        text=True).stdout.strip() in ("active", "activating")


def stop_autoconnect():
    if not autoconnect_running():
        return False
    run_all(("systemctl", "stop", AUTO))
    print("autoconnect stopped until next boot")
    return True


def cmd_autoconnect(args):
    if not has_systemd():
        raise Error("autoconnect needs systemd")
    if args.mode == "off":
        run_all(*autoconnect_removal())
        print(f"autoconnect off. The tunnel, if any, stays. To close it:  {PROG} down")
        return
    if not args.location:
        raise Error(f"missing location. Example:  {PROG} autoconnect on madrid")
    if not os.path.exists(INSTALLED):
        raise Error(f"install it first:  {PROG} install")
    session()
    # Checks the location and, for 'fastest', leaves the order measured.
    pick(args.location, measure=not kill_switch_on() and not exists("bdvpn"))
    if args.kill_switch:
        pin_api_hosts(False)
    values = {"user": os.environ.get("SUDO_USER") or getpass.getuser(),
              "uid": os.environ.get("SUDO_UID") or os.getuid(),
              "gid": os.environ.get("SUDO_GID") or os.getgid(),
              "exe": INSTALLED, "config": CONFIG_DIR, "location": norm(args.location),
              "flag": " --kill-switch" if args.kill_switch else ""}
    run_all(*autoconnect_removal())
    units = {AUTO: AUTO_UNIT}
    if args.kill_switch:
        units[BLOCK] = BLOCK_UNIT
    for name, text in units.items():
        if as_root("install", "-m644", "/dev/stdin", f"{UNITS}/{name}",
                   input=text.format(**values).encode()).returncode:
            raise Error(f"cannot write {name}")
    run_all(("systemctl", "daemon-reload"), ("systemctl", "enable", *units),
            ("systemctl", "start", AUTO))
    print(f"autoconnect on. Log:  sudo journalctl -u {AUTO}")


def autoconnect_removal():
    present = [u for u in (AUTO, BLOCK) if os.path.exists(f"{UNITS}/{u}")]
    if not present:
        return []
    return [("systemctl", "disable", "--now", *present),
            ("rm", "-f", *(f"{UNITS}/{u}" for u in present)),
            ("systemctl", "daemon-reload")]


def cmd_block(args):
    """Kill switch without a tunnel yet. Leaves an existing one alone."""
    if kill_switch_on():
        return
    addresses = sorted({ip for ips in load_json(API_HOSTS).values() for ip in ips})
    if not addresses:
        raise Error("no known API addresses")
    nft(kill_switch_rules("bdvpn", addresses, has_resolvconf()))


def cmd_watch(args):
    session()
    if args.kill_switch:
        pin_api_hosts(kill_switch_on())
        cmd_block(args)
    failed, wait, fresh, pinned = set(), 5, True, time.time()
    while True:
        age = None if fresh or not exists("bdvpn") else handshake_age("bdvpn")
        if age is None or age > DEAD_AFTER:
            if not fresh:
                print("tunnel down, reconnecting")
            try:
                with locked():
                    connect(args.location, "bdvpn", args.kill_switch, avoid=failed)
            except Error as e:
                # Another server next time. Forget them all now and then.
                failed = set() if len(failed) > 10 else failed
                if isinstance(e, NoHandshake):
                    failed.add(e.server)
                print(f"{e}\nretrying in {wait} s")
                time.sleep(wait)
                wait = min(wait * 2, 300)
                continue
            failed, wait, fresh = set(), 5, False
        elif args.kill_switch and time.time() - pinned > 3600:
            # Keep the addresses current for the next time DNS is blocked.
            with contextlib.suppress(Error):
                pin_api_hosts(True)
            pinned = time.time()
        time.sleep(CHECK_EVERY)


# --- install and update ----------------------------------------------------

SERVICE = """[Unit]
Description=bdvpn: daily session keepalive
Wants=network-online.target
After=network-online.target
ConditionPathExists={session}

[Service]
Type=oneshot
User={user}
ExecStart={exe} keepalive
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
    run_all(("install", "-D", "-m755", os.path.abspath(__file__), INSTALLED))
    if not has_systemd():
        print(f"installed: {INSTALLED}\n"
              "no systemd here: run 'bdvpn keepalive' daily from cron")
        return
    user = os.environ.get("SUDO_USER") or getpass.getuser()
    with tempfile.TemporaryDirectory() as d:
        for name, text in (("service", SERVICE.format(user=user, session=SESSION,
                                                      exe=INSTALLED)),
                           ("timer", TIMER)):
            with open(f"{d}/bdvpn-keepalive.{name}", "w", encoding="utf-8") as f:
                f.write(text)
        run_all(("install", "-m644", f"{d}/bdvpn-keepalive.service",
                 f"{d}/bdvpn-keepalive.timer", UNITS),
                ("systemctl", "daemon-reload"),
                ("systemctl", "enable", "--now", "bdvpn-keepalive.timer"))
    print(f"installed: {INSTALLED} and bdvpn-keepalive.timer")


def cmd_update(args):
    try:
        req = urllib.request.Request(RELEASE, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=40) as r:
            source = r.read().decode()
    except OSError as e:
        raise Error(f"cannot download the update: {e}") from None
    found = re.search(r'^VERSION = "(\d+)\.(\d+)\.(\d+)"$', source, re.M)
    if not found:
        raise Error("the download is not a valid release")
    if tuple(map(int, found.groups())) <= tuple(map(int, VERSION.split("."))):
        print(f"already up to date ({VERSION})")
        return
    compile(source, "bdvpn.py", "exec")
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "bdvpn.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(source)
        if subprocess.run([sys.executable, path, "install"]).returncode:
            raise Error("the update failed")
    if autoconnect_running():
        run_all(("systemctl", "restart", AUTO))
    print(f"updated: {VERSION} -> {'.'.join(found.groups())}")


def cmd_uninstall(args):
    run_all(*autoconnect_removal())
    if has_systemd() and os.path.exists(f"{UNITS}/bdvpn-keepalive.timer"):
        run_all(("systemctl", "disable", "--now", "bdvpn-keepalive.timer"),
                ("rm", "-f", f"{UNITS}/bdvpn-keepalive.service",
                 f"{UNITS}/bdvpn-keepalive.timer"),
                ("systemctl", "daemon-reload"))
    run_all(("rm", "-f", INSTALLED))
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

    c = sub.add_parser("run", help="run one program through the VPN, nothing else")
    c.add_argument("location")
    c.add_argument("cmd", nargs=argparse.REMAINDER, metavar="-- program [arguments]")
    c.set_defaults(run=cmd_run)

    c = sub.add_parser("autoconnect", help="connect at boot and reconnect if it drops")
    c.add_argument("mode", choices=("on", "off"))
    c.add_argument("location", nargs="?")
    c.add_argument("-k", "--kill-switch", action="store_true",
                   help="also block traffic from boot until connected")
    c.set_defaults(run=cmd_autoconnect)

    # Used by the services and by 'run'; without help text they stay unlisted.
    c = sub.add_parser("watch")
    c.add_argument("location")
    c.add_argument("--kill-switch", action="store_true")
    c.set_defaults(run=cmd_watch)
    sub.add_parser("block").set_defaults(run=cmd_block)
    for name, run in (("_run", cmd_run_root), ("_exec", cmd_exec)):
        c = sub.add_parser(name)
        c.add_argument("request")
        c.set_defaults(run=run)

    for name, run, text in (
            ("status", cmd_status, "tunnel and public IP"),
            ("account", cmd_account, "subscription and device slots"),
            ("logout", cmd_logout, "sign this machine out"),
            ("keepalive", cmd_keepalive, "mark the session as in use"),
            ("install", cmd_install, "install to /usr/local/bin with a daily keepalive"),
            ("update", cmd_update, "install the latest release"),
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
