import ipaddress
import json


def overlay_ip(interfaces, prefix, pin="", mtu=None):
    """Return None while cloud-init is configuring the interface."""
    net = ipaddress.IPv4Network(prefix)
    matches = [(nic.get("mtu"), addr["local"], addr["prefixlen"])
               for nic in interfaces for addr in nic.get("addr_info", [])
               if addr["family"] == "inet" and ipaddress.ip_address(addr["local"]) in net]
    if not matches:
        return None
    if mtu is not None and matches != [(mtu, pin, net.prefixlen)]:
        raise ValueError("overlay IP, prefix or MTU mismatch; check member order and index")
    addresses = {addr for _, addr, _ in matches}
    if pin:
        return pin if pin in addresses else None
    if len(addresses) > 1:
        raise ValueError("multiple overlay IPv4 addresses; configure NODE_IP")
    return addresses.pop()


def interfaces(run):
    return json.loads(run("ip", "-j", "addr", "show"))
