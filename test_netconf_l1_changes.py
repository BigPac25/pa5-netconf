"""Offline tests for netconf_l1_changes.py: a fake router, no network."""
import contextlib
import io
import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import netconf_l1_changes as script

IF_NS, IP_NS = script.IF_NS, script.IP_NS


def data(*interfaces):
    """A get-config <data> reply holding these (name, description, ip, netmask) entries."""
    parts = []
    for name, description, ip, netmask in interfaces:
        address = (f'<ipv4 xmlns="{IP_NS}"><address><ip>{ip}</ip>'
                   f"<netmask>{netmask}</netmask></address></ipv4>") if ip else ""
        parts.append(f"<interface><name>{name}</name><description>{description}</description>"
                     f"<enabled>true</enabled>{address}</interface>")
    return (f'<data xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">'
            f'<interfaces xmlns="{IF_NS}">{"".join(parts)}</interfaces></data>')


# Like Shane's CSR1000v VM, which only has GigabitEthernet1
BEFORE = data(("GigabitEthernet1", "MGMT", "", ""))
AFTER = data(
    ("GigabitEthernet1", "L1 Ticket - Customer Update", "", ""),
    ("Loopback100", "L1 Test Loopback", "10.100.100.1", "255.255.255.255"),
    ("Loopback101", "L1 Ticket - Customer Uplink", "", ""),
)
OK_REPLY = ('<rpc-reply xmlns="urn:ietf:params:xml:ns:netconf:base:1.0" message-id="1">'
            "<ok/></rpc-reply>")


class FakeRouter:
    def __init__(self, *configs):
        self.configs = list(configs)
        self.edits = []

    def get_config(self, source, filter):
        assert (source, filter) == ("running", script.INTERFACES_FILTER)
        return mock.Mock(data_xml=self.configs.pop(0))

    def edit_config(self, target, config):
        self.edits.append((target, config))
        return mock.Mock(xml=OK_REPLY)


def quietly(function, *args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = function(*args)
    return result, out.getvalue()


class PayloadTests(unittest.TestCase):
    def test_payload_and_checks_match(self):
        root = ET.fromstring(script.CONFIG_PAYLOAD)
        found = script.interfaces(ET.tostring(root, encoding="unicode"))
        self.assertEqual(list(found), [change["name"] for change in script.EXPECTED])
        for change in script.EXPECTED:
            for key, value in change.items():
                if key != "name":
                    self.assertEqual(found[change["name"]][key], value)

    def test_every_interface_has_a_type(self):
        root = ET.fromstring(script.CONFIG_PAYLOAD)
        for item in root.iter(f"{{{IF_NS}}}interface"):
            self.assertIsNotNone(item.find(f"{{{IF_NS}}}type"))


class RunTests(unittest.TestCase):
    def test_full_run_applies_once_and_passes(self):
        router = FakeRouter(BEFORE, AFTER)
        passed, out = quietly(script.run, router)
        self.assertTrue(passed)
        self.assertEqual(router.edits, [("running", script.CONFIG_PAYLOAD)])
        for step in ("STEP 2", "STEP 3", "STEP 4", "STEP 5"):
            self.assertIn(step, out)
        self.assertLess(out.index("STEP 4"), out.index("STEP 5"))
        self.assertIn("<ok/>", out)
        self.assertIn("[PASS] Loopback100 ip = '10.100.100.1'", out)
        self.assertNotIn("FAIL", out)

    def test_a_value_that_did_not_change_fails(self):
        after = AFTER.replace("L1 Ticket - Customer Uplink", "old text")
        passed, out = quietly(script.run, FakeRouter(BEFORE, after))
        self.assertFalse(passed)
        self.assertIn("[FAIL] Loopback101 description = 'old text'", out)

    def test_a_missing_interface_fails(self):
        after = data(("GigabitEthernet1", "L1 Ticket - Customer Update", "", ""),
                     ("Loopback101", "L1 Ticket - Customer Uplink", "", ""))
        passed, out = quietly(script.run, FakeRouter(BEFORE, after))
        self.assertFalse(passed)
        self.assertIn("[FAIL] Loopback100 ip = (missing)", out)

    def test_only_gigabitethernet1_has_to_exist(self):
        self.assertEqual(script.MUST_EXIST, ("GigabitEthernet1",))

    def test_no_change_is_made_if_gigabitethernet1_is_missing(self):
        router = FakeRouter(data(("GigabitEthernet3", "", "", "")))
        passed, out = quietly(script.run, router)
        self.assertFalse(passed)
        self.assertEqual(router.edits, [])
        self.assertIn("GigabitEthernet1 isn't on this router", out)


class WebexTests(unittest.TestCase):
    def test_message_matches_the_spec(self):
        message = script.build_message(True, "2026-12-14 15:00 PST")
        self.assertIn("Network Change Completed – CSR1000v", message)
        self.assertIn("Loopback100 created -> 10.100.100.1/32", message)
        self.assertIn("Verification: PASSED", message)
        self.assertIn("Time: 2026-12-14 15:00 PST", message)

    def test_failed_run_is_not_reported_as_passed(self):
        message = script.build_message(False, "now")
        self.assertIn("FAILED", message)
        self.assertNotIn("PASSED", message)

    def test_token_goes_in_the_header_only(self):
        response = mock.MagicMock(status=200)
        response.__enter__.return_value = response
        opener = mock.Mock(return_value=response)
        self.assertEqual(script.post_to_webex("secret", "room-1", "hi", opener=opener), 200)
        request = opener.call_args[0][0]
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")
        self.assertEqual(json.loads(request.data), {"roomId": "room-1", "markdown": "hi"})

    @mock.patch.dict(os.environ, {}, clear=True)
    def test_without_a_token_nothing_is_sent(self):
        with mock.patch.object(script, "post_to_webex") as post:
            sent, out = quietly(script.notify, True)
        self.assertFalse(sent)
        post.assert_not_called()
        self.assertIn("nothing was sent", out)


class SettingsTests(unittest.TestCase):
    def test_env_file_is_read_without_overwriting(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            path.write_text('# comment\nROUTER_HOST="10.0.0.5"\nROUTER_USER=keep-me\n',
                            encoding="utf-8")
            with mock.patch.dict(os.environ, {"ROUTER_USER": "already-set"}, clear=True):
                script.load_env(path)
                self.assertEqual(os.environ["ROUTER_HOST"], "10.0.0.5")
                self.assertEqual(os.environ["ROUTER_USER"], "already-set")

    @mock.patch.dict(os.environ, {"ROUTER_HOST": "10.0.0.5"}, clear=True)
    def test_missing_settings_are_named_without_values(self):
        with self.assertRaises(SystemExit) as stop:
            script.settings()
        self.assertIn("ROUTER_USER, ROUTER_PASS", str(stop.exception))
        self.assertNotIn("10.0.0.5", str(stop.exception))

    @mock.patch.dict(os.environ, {"ROUTER_HOST": "h", "ROUTER_USER": "u", "ROUTER_PASS": "p"},
                     clear=True)
    def test_port_defaults_to_830(self):
        self.assertEqual(script.settings()["port"], 830)


if __name__ == "__main__":
    unittest.main()
