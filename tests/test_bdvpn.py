"""Offline tests: no account, no network. Run:  python3 -m unittest discover tests"""

import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bdvpn  # noqa: E402


def server(name, country, city, pop, load):
    return {"name": f"{name}.example", "country": country, "city": city, "pop": pop,
            "capacity": load, "ip_address": "192.0.2.1"}


SERVERS = sorted([
    server("eze-1", "AR", "Buenos Aires", "eze", 3),
    server("mad-1", "ES", "Madrid", "mad", 40),
    server("mad-2", "ES", "Madrid", "mad", 10),
    server("bcn-1", "ES", "Barcelona", "bcn", 20),
    server("nyc-1", "US", "New York", "nyc", 5),
], key=lambda x: x["capacity"])

ANSWER = {"config": {
    "Interface": {"Address": "100.64.0.2/32", "DNS": ["198.18.0.1", "198.18.0.2"]},
    "Peer": {"PublicKey": "PUB", "Endpoint": "192.0.2.10:56820", "AllowedIPs": ["0.0.0.0/0"]}}}


class PickTest(unittest.TestCase):
    def pick(self, location, **kw):
        with mock.patch.object(bdvpn, "servers", return_value=SERVERS), \
                contextlib.redirect_stdout(io.StringIO()):
            return bdvpn.pick(location, **kw)["name"].split(".")[0]

    def test_country_wins_over_part_of_a_city(self):
        self.assertEqual(self.pick("es"), "mad-2")

    def test_least_loaded_in_city(self):
        self.assertEqual(self.pick("Madrid"), "mad-2")

    def test_code_partial_city_and_exact_name(self):
        self.assertEqual(self.pick("bcn"), "bcn-1")
        self.assertEqual(self.pick("york"), "nyc-1")
        self.assertEqual(self.pick("mad-1.example"), "mad-1")

    def test_avoids_failed_servers_until_none_is_left(self):
        self.assertEqual(self.pick("madrid", avoid={"mad-2.example"}), "mad-1")
        self.assertEqual(self.pick("madrid", avoid={"mad-1.example", "mad-2.example"}), "mad-2")

    def test_unknown_suggests(self):
        with self.assertRaisesRegex(bdvpn.Error, "Did you mean Madrid"):
            self.pick("Madird")

    def test_empty(self):
        with self.assertRaises(bdvpn.Error):
            self.pick("")

    def test_fastest_uses_known_order_when_it_cannot_measure(self):
        with mock.patch.object(bdvpn, "load_json",
                               return_value={"US/New York": 90, "ES/Barcelona": 9}):
            self.assertEqual(self.pick("fastest", measure=False), "bcn-1")


class SignInCodeTest(unittest.TestCase):
    def test_reads_chromium_and_firefox_logs(self):
        for text in ('"url":"https://x/cb?lang=en&user_token=aa.b-b.c_c"',
                     "GET /cb?status=ok&user_token=aa.b-b.c_c HTTP/3\n",
                     "https://x/cb?user_token=aa.b-b.c_c&lang=en"):
            self.assertEqual(bdvpn.CODE_RE.search(text)[1], "aa.b-b.c_c")

    def test_rejects_a_code_still_being_written(self):
        self.assertIsNone(bdvpn.CODE_RE.search("https://x/cb?user_token=aa.bb.c"))


class ConfigTest(unittest.TestCase):
    def config(self, ipv6="", answer=ANSWER, **kw):
        with mock.patch.multiple(
                bdvpn, session=lambda: {"device_id": "D"}, keypair=lambda: ("PRIV", "PUB"),
                vpn_api=mock.Mock(return_value=answer), read_line=lambda path: ipv6):
            return bdvpn.wireguard_config(SERVERS[0], **kw)

    def test_ipv6_does_not_leak(self):
        self.assertIn("AllowedIPs = 0.0.0.0/0, ::/0\n", self.config(ipv6="something"))
        self.assertIn("AllowedIPs = 0.0.0.0/0\n", self.config())

    def test_dns_can_be_left_out(self):
        self.assertIn("DNS = 198.18.0.1, 198.18.0.2\n", self.config())
        self.assertNotIn("DNS", self.config(dns=False))

    def test_unexpected_answer(self):
        with self.assertRaises(bdvpn.Error):
            self.config(answer={"config": {}})


class KillSwitchTest(unittest.TestCase):
    CONFIG = "[Peer]\nEndpoint = 192.0.2.10:56820\n"

    def test_only_the_vpn_server_is_open(self):
        rules = bdvpn.kill_switch_rules("bdvpn", ["192.0.2.1"], True, self.CONFIG)
        self.assertEqual(rules.count("policy drop"), 2)
        self.assertIn("ip daddr 192.0.2.10 udp dport 56820 accept", rules)
        # DNS has to be dropped before the local network is allowed.
        self.assertLess(rules.index("dport { 53, 853 } drop"), rules.index("192.168.0.0/16"))

    def test_boot_block_opens_no_server(self):
        self.assertNotIn("udp dport", bdvpn.kill_switch_rules("bdvpn", ["192.0.2.1"], False))

    def test_hostname_endpoint_is_refused(self):
        with self.assertRaises(bdvpn.Error):
            bdvpn.kill_switch_rules("bdvpn", ["192.0.2.1"], True, "Endpoint = vpn.example:1\n")

    @unittest.skipUnless(shutil.which("nft") and bdvpn.is_root(), "needs root and nft")
    def test_nft_accepts_the_rules(self):
        for dns in (True, False):
            for config in (self.CONFIG, None):
                rules = bdvpn.kill_switch_rules("bdvpn", ["192.0.2.1", "192.0.2.2"], dns, config)
                done = subprocess.run(["nft", "-c", "-f", "-"], input=rules.encode(),
                                      capture_output=True)
                self.assertEqual(done.returncode, 0, done.stderr.decode())


class ErrorsTest(unittest.TestCase):
    def rpc(self, error):
        with mock.patch.object(bdvpn, "http", return_value={"error": error}):
            bdvpn.rpc("s", "m", {})

    def test_expired_session_direct_or_wrapped(self):
        for error in ({"code": 32004}, {"code": 32005, "data": {"code": "32004"}}):
            with self.assertRaisesRegex(bdvpn.Error, "expired"):
                self.rpc(error)

    def test_no_slots(self):
        with mock.patch.object(bdvpn, "rpc", return_value={
                "status": 1, "reason": "NO_AVAILABLE_SLOTS"}):
            with self.assertRaisesRegex(bdvpn.Error, "no free device slots"):
                bdvpn.check_subscription({})


class FilesTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_secrets_are_private_even_over_an_open_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.conf")
            with open(path, "w"):
                pass
            os.chmod(path, 0o644)
            bdvpn.write_private(path, "secret")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_interface_names(self):
        self.assertEqual(bdvpn.interface_name("wg-home"), "wg-home")
        for bad in ("../x", "a b", "", "x" * 16, ".."):
            with self.assertRaises(Exception):
                bdvpn.interface_name(bad)

    def test_version_is_what_update_expects(self):
        with open(bdvpn.__file__, encoding="utf-8") as f:
            self.assertTrue(re.search(r'^VERSION = "\d+\.\d+\.\d+"$', f.read(), re.M))


if __name__ == "__main__":
    unittest.main()
