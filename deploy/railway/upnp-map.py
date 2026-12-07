"""Map the proxy gateway's TCP ports on the local router with UPnP IGD.

Railway's TCP proxy assigns random public ports, so ``proxy.commandor.my.id:10000``
can only be served from a host that can listen on 10000 itself. This script asks
the router (UPnP InternetGatewayDevice) to forward the gateway ports to this PC,
then prints the WAN address so DNS can point at it.

    .venv\\Scripts\\python.exe deploy\\railway\\upnp-map.py            # map 10000 + 1080
    .venv\\Scripts\\python.exe deploy\\railway\\upnp-map.py --delete   # remove mappings
    .venv\\Scripts\\python.exe deploy\\railway\\upnp-map.py --check    # show WAN IP only

Pure stdlib: SSDP discovery + SOAP AddPortMapping.
"""

from __future__ import annotations

import argparse
import re
import socket
import sys
import urllib.request
import xml.etree.ElementTree as ET

SSDP_ADDR = ("239.255.255.250", 1900)
SEARCH_TARGETS = (
    "urn:schemas-upnp-org:device:InternetGatewayDevice:1",
    "urn:schemas-upnp-org:service:WANIPConnection:1",
    "urn:schemas-upnp-org:service:WANPPPConnection:1",
)
NS = "{urn:schemas-upnp-org:control-1-0}"


def ssdp_locations(timeout: float = 3.0) -> list[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    sock.settimeout(1.0)
    locations: list[str] = []
    for target in SEARCH_TARGETS:
        msg = (
            "M-SEARCH * HTTP/1.1\r\n"
            f"HOST: {SSDP_ADDR[0]}:{SSDP_ADDR[1]}\r\n"
            'MAN: "ssdp:discover"\r\n'
            "MX: 2\r\n"
            f"ST: {target}\r\n\r\n"
        ).encode()
        try:
            sock.sendto(msg, SSDP_ADDR)
        except OSError as exc:
            print(f"  ssdp send failed: {exc}")
            continue
        while True:
            try:
                data, _ = sock.recvfrom(65535)
            except socket.timeout:
                break
            text = data.decode("utf-8", "replace")
            m = re.search(r"(?im)^LOCATION:\s*(\S+)", text)
            if m and m.group(1) not in locations:
                locations.append(m.group(1))
    sock.close()
    return locations


def service_entry(desc_url: str):
    """Return (control_url, service_type) for a WAN IP/PPP connection service."""
    with urllib.request.urlopen(desc_url, timeout=5) as resp:
        root = ET.fromstring(resp.read())
    base = desc_url
    for svc in root.iter():
        if not svc.tag.endswith("service"):
            continue
        st = svc.findtext("serviceType") or ""
        if "WANIPConnection" not in st and "WANPPPConnection" not in st:
            continue
        ctrl = svc.findtext("controlURL") or ""
        if not ctrl:
            continue
        if ctrl.startswith("http"):
            return ctrl, st
        host = re.match(r"https?://[^/]+", base).group(0)
        if ctrl.startswith("/"):
            return host + ctrl, st
        return base.rsplit("/", 1)[0] + "/" + ctrl, st
    return None, None


def soap(control_url: str, service_type: str, action: str, body: str) -> str:
    envelope = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f"<s:Body><u:{action} xmlns:u=\"{service_type}\">{body}</u:{action}></s:Body>"
        "</s:Envelope>"
    ).encode()
    req = urllib.request.Request(
        control_url,
        data=envelope,
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{service_type}#{action}"',
        },
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return resp.read().decode("utf-8", "replace")


def wan_ip(control_url: str, service_type: str) -> str:
    out = soap(control_url, service_type, "GetExternalIPAddress", "")
    m = re.search(r"<NewExternalIPAddress>([^<]+)", out)
    return m.group(1) if m else "?"


def add_mapping(control_url, service_type, port, local_ip, delete=False):
    body = (
        f"<NewRemoteHost></NewRemoteHost>"
        f"<NewExternalPort>{port}</NewExternalPort>"
        f"<NewProtocol>TCP</NewProtocol>"
        f"<NewInternalPort>{port}</NewInternalPort>"
        f"<NewInternalClient>{local_ip}</NewInternalClient>"
        f"<NewEnabled>1</NewEnabled>"
        f"<NewPortMappingDescription>commandor-gateway-{port}</NewPortMappingDescription>"
        f"<NewLeaseDuration>0</NewLeaseDuration>"
    )
    action = "DeletePortMapping" if delete else "AddPortMapping"
    if delete:
        body = (
            "<NewRemoteHost></NewRemoteHost>"
            f"<NewExternalPort>{port}</NewExternalPort>"
            "<NewProtocol>TCP</NewProtocol>"
        )
    soap(control_url, service_type, action, body)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ports", default="10000,1080")
    ap.add_argument("--local-ip", default="")
    ap.add_argument("--delete", action="store_true")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    local_ip = args.local_ip
    if not local_ip:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("1.1.1.1", 80))
            local_ip = probe.getsockname()[0]
        finally:
            probe.close()
    print(f"local ip: {local_ip}")

    locations = ssdp_locations()
    if not locations:
        print("no UPnP gateway answered SSDP")
        return 1
    print(f"gateways: {locations}")

    control, service = None, None
    for loc in locations:
        try:
            control, service = service_entry(loc)
        except Exception as exc:  # noqa: BLE001
            print(f"  {loc}: {exc}")
            continue
        if control:
            break
    if not control:
        print("no WANIPConnection service found")
        return 1
    print(f"control: {control}")
    print(f"wan ip : {wan_ip(control, service)}")

    if args.check:
        return 0

    failed = 0
    for raw in args.ports.split(","):
        port = int(raw.strip())
        try:
            add_mapping(control, service, port, local_ip, delete=args.delete)
            print(f"  {'removed' if args.delete else 'mapped'} tcp {port} -> {local_ip}:{port}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  FAILED tcp {port}: {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
