#!/bin/sh
# Installer for bdvpn, an unofficial Linux client for Bitdefender Premium VPN.
#   curl -fsSL https://raw.githubusercontent.com/mr-reb00t/bdvpn-linux/main/install.sh | sh
set -eu

URL="${BDVPN_URL:-https://raw.githubusercontent.com/mr-reb00t/bdvpn-linux/main/bdvpn.py}"

die() { echo "error: $*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

root() {
    if [ "$(id -u)" = 0 ]; then "$@"
    elif have sudo; then sudo "$@"
    else die "run this as root or install sudo"
    fi
}

# Everything lives in main so that a truncated download runs nothing.
main() {
    [ "$(uname -s)" = Linux ] || die "Linux only"
    have curl || die "curl is required"

    # sbin is often missing from a normal user's PATH.
    PATH="$PATH:/usr/sbin:/sbin"
    if ! have python3 || ! have wg-quick || ! have ip || ! have sysctl ||
        { ! have nft && ! have iptables; }; then
        echo "Installing wireguard-tools and python3..."
        if have apt-get; then
            root apt-get update -qq
            # Without recommends: on Debian they can pull in a whole kernel.
            root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
                wireguard-tools python3 iproute2 procps nftables
        elif have dnf; then root dnf install -y -q wireguard-tools python3 iproute procps-ng nftables
        elif have pacman; then root pacman -S --needed --noconfirm wireguard-tools python iproute2 procps-ng nftables
        elif have zypper; then root zypper --non-interactive install wireguard-tools python3 iproute2 procps nftables
        else die "install wireguard-tools and python3 yourself and run this again"
        fi
    fi
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' || die "Python 3.8 or newer is required"

    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    curl -fsSL "$URL" -o "$tmp/bdvpn.py"
    python3 "$tmp/bdvpn.py" install

    echo
    echo "Next: bdvpn login"
}

main
