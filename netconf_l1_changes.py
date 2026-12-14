"""PA5: apply three L1 ticket changes to the CSR1000v over NETCONF, then tell Webex.

Steps, in order:
  1. Connect to the router over NETCONF (port 830)
  2. Show the running-config BEFORE the changes
  3. Apply the 3 changes with one edit-config
  4. Verify each change in the running-config
  5. Show the running-config AFTER the changes
  6. Send the result to the L1/L2 SE Webex space

Settings and secrets come from .env (copy .env.example). Never type them into this file.
"""
import json
import os
import sys
import urllib.request
import xml.dom.minidom
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from ncclient import manager

IF_NS = "urn:ietf:params:xml:ns:yang:ietf-interfaces"
IP_NS = "urn:ietf:params:xml:ns:yang:ietf-ip"
NS = {"if": IF_NS, "ip": IP_NS}
WEBEX_URL = "https://webexapis.com/v1/messages"

# Only the ietf-interfaces part of the running-config
INTERFACES_FILTER = ("subtree", f'<interfaces xmlns="{IF_NS}"/>')

# The 3 changes, using the ietf-interfaces, ietf-ip and iana-if-type YANG models
CONFIG_PAYLOAD = """
<config>
  <interfaces xmlns="urn:ietf:params:xml:ns:yang:ietf-interfaces">
    <interface>
      <name>GigabitEthernet1</name>
      <description>L1 Ticket - Customer Update</description>
      <type xmlns:ianaift="urn:ietf:params:xml:ns:yang:iana-if-type">ianaift:ethernetCsmacd</type>
    </interface>
    <interface>
      <name>Loopback100</name>
      <description>L1 Test Loopback</description>
      <type xmlns:ianaift="urn:ietf:params:xml:ns:yang:iana-if-type">ianaift:softwareLoopback</type>
      <enabled>true</enabled>
      <ipv4 xmlns="urn:ietf:params:xml:ns:yang:ietf-ip">
        <address>
          <ip>10.100.100.1</ip>
          <netmask>255.255.255.255</netmask>
        </address>
      </ipv4>
    </interface>
    <interface>
      <name>Loopback101</name>
      <description>L1 Ticket - Customer Uplink</description>
      <type xmlns:ianaift="urn:ietf:params:xml:ns:yang:iana-if-type">ianaift:softwareLoopback</type>
      <enabled>true</enabled>
    </interface>
  </interfaces>
</config>
"""

# What step 4 checks. A test makes sure this matches CONFIG_PAYLOAD.
EXPECTED = [
    {"name": "GigabitEthernet1", "description": "L1 Ticket - Customer Update"},
    {"name": "Loopback100", "description": "L1 Test Loopback",
     "ip": "10.100.100.1", "netmask": "255.255.255.255"},
    {"name": "Loopback101", "description": "L1 Ticket - Customer Uplink"},
]
# Physical interfaces can't be created, so they must already be on the router.
# The loopbacks are created by the change, so they aren't listed here.
# (Change 3 was GigabitEthernet2, but the CSR1000v VM only has GigabitEthernet1.)
MUST_EXIST = ("GigabitEthernet1",)


def heading(text):
    print(f"\n{'=' * 70}\n{text}\n{'=' * 70}")


def load_env(path=Path(__file__).with_name(".env")):
    """Read KEY=VALUE lines from .env into os.environ (values already set win)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def settings():
    """Return the router settings, or exit with a clear message if one is missing."""
    missing = [key for key in ("ROUTER_HOST", "ROUTER_USER", "ROUTER_PASS")
               if not os.environ.get(key)]
    if missing:
        sys.exit(f"Missing in .env: {', '.join(missing)} (see .env.example)")
    return {
        "host": os.environ["ROUTER_HOST"],
        "port": int(os.environ.get("ROUTER_PORT", "830")),
        "username": os.environ["ROUTER_USER"],
        "password": os.environ["ROUTER_PASS"],
    }


def pretty(xml_text):
    """Return indented XML without the blank lines minidom adds."""
    text = xml.dom.minidom.parseString(xml_text).toprettyxml(indent="  ")
    return "\n".join(line for line in text.splitlines()[1:] if line.strip())


def interfaces(data_xml):
    """Return {name: {"description", "ip", "netmask"}} from a get-config reply's data."""
    result = {}
    for item in ET.fromstring(data_xml).iter(f"{{{IF_NS}}}interface"):
        address = item.find("ip:ipv4/ip:address", NS)
        result[item.findtext("if:name", "", NS)] = {
            "description": item.findtext("if:description", "", NS),
            "ip": address.findtext("ip:ip", "", NS) if address is not None else "",
            "netmask": address.findtext("ip:netmask", "", NS) if address is not None else "",
        }
    return result


def verify(data_xml, expected=EXPECTED):
    """Print a PASS/FAIL line per value. Return True only if all of them pass."""
    found = interfaces(data_xml)
    all_passed = True
    for change in expected:
        name = change["name"]
        for key, want in change.items():
            if key == "name":
                continue
            got = found.get(name, {}).get(key)
            passed = got == want
            all_passed = all_passed and passed
            shown = "(missing)" if got is None else repr(got)
            print(f"[{'PASS' if passed else 'FAIL'}] {name} {key} = {shown}")
    return all_passed


def build_message(passed, when):
    """Return the Webex markdown for the result."""
    status = "Completed" if passed else "FAILED"
    result = "PASSED" if passed else "FAILED, see the script output"
    return "\n".join([
        f"{'✅' if passed else '❌'} **Network Change {status} – CSR1000v**",
        "Ticket type: L1 configuration request (automated via NETCONF/YANG)",
        "Changes applied:",
        ' 1. GigabitEthernet1 description -> "L1 Ticket - Customer Update"',
        " 2. Loopback100 created -> 10.100.100.1/32",
        ' 3. Loopback101 created -> description "L1 Ticket - Customer Uplink"',
        f"Verification: {result} (running-config re-checked after change)",
        f"Time: {when}",
    ])


def post_to_webex(token, room_id, markdown, opener=urllib.request.urlopen):
    """Send one message to a Webex room (the Activity 4 announcer's post()). Return the status."""
    request = urllib.request.Request(
        WEBEX_URL,
        data=json.dumps({"roomId": room_id, "markdown": markdown}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with opener(request, timeout=10) as response:
        return response.status


def notify(passed):
    """Step 6. Without a token or room ID, print the message instead of sending it."""
    heading("STEP 6: WEBEX TEAMS NOTIFICATION")
    # %z gives "+0800"; Windows spells %Z out as a long time-zone name
    message = build_message(passed, datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %z"))
    print(message)
    token, room_id = os.environ.get("WEBEX_TOKEN"), os.environ.get("WEBEX_ROOM_ID")
    if not token or not room_id:
        print("\nWEBEX_TOKEN or WEBEX_ROOM_ID is not in .env, so nothing was sent.")
        return False
    status = post_to_webex(token, room_id, message)
    print(f"\nSent to Webex (HTTP {status}).")
    return True


def run(router):
    """Do steps 2 to 5 on an open NETCONF session. Return True if every check passed."""
    heading("STEP 2: RUNNING-CONFIG BEFORE THE CHANGES")
    before = router.get_config(source="running", filter=INTERFACES_FILTER).data_xml
    print(pretty(before))
    missing = [name for name in MUST_EXIST if name not in interfaces(before)]
    if missing:
        print(f"\nStopped before changing anything: {', '.join(missing)} isn't on this router.")
        print("Tell Asher and Matthew so the change list can be updated.")
        return False

    heading("STEP 3: APPLY THE 3 CHANGES (edit-config on running)")
    reply = router.edit_config(target="running", config=CONFIG_PAYLOAD)
    print(pretty(reply.xml))

    heading("STEP 4: VERIFY THE CHANGES")
    after = router.get_config(source="running", filter=INTERFACES_FILTER).data_xml
    passed = verify(after)

    heading("STEP 5: RUNNING-CONFIG AFTER THE CHANGES")
    print(pretty(after))
    return passed


def main():
    sys.stdout.reconfigure(errors="replace")  # so ✅ can't crash a plain Windows console
    load_env()
    router = settings()
    heading(f"STEP 1: CONNECT TO {router['host']}:{router['port']} OVER NETCONF")
    with manager.connect(
        **router,
        hostkey_verify=False,  # lab router: its SSH key isn't in known_hosts
        device_params={"name": "csr"},
        allow_agent=False,
        look_for_keys=False,
        timeout=30,
    ) as session:
        print(f"Connected. Session ID: {session.session_id}")
        passed = run(session)
    notify(passed)
    print(f"\nRESULT: {'ALL CHANGES VERIFIED' if passed else 'VERIFICATION FAILED'}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
