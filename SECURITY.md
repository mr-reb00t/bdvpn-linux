# Security

## Never post these

Not in an issue, a pull request or a screenshot:

- anything from `~/.config/bdvpn/`
- the code printed by `login --print-code`
- a WireGuard `.conf`

The first two give access to your Bitdefender account; the third, to your VPN. If you
have shared a session or a code, run `bdvpn logout` and change your Bitdefender password.

## Reporting a vulnerability in this client

Use **Report a vulnerability** in the
[Security tab](https://github.com/mr-reb00t/bdvpn-linux/security/advisories/new). It is
private. Please do not open an issue for it. Only the latest release is supported.

Problems in Bitdefender's own products or services go to Bitdefender, not here.
