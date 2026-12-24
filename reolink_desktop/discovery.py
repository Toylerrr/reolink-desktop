"""Finds Reolink devices on the local network.

Every camera, NVR and hub that can be added listens on port 9000 (Baichuan), so each address is tried there and
asked for the first step of a login. No user name or password is sent.
The approach follows reolink-native-linux (MIT, https://github.com/TodesengelX/reolink-native-linux).
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Iterable

from PySide6.QtNetwork import QAbstractSocket, QNetworkInterface

PORT = 9000
CONNECT_TIMEOUT = 1.5
REPLY_TIMEOUT = 3.0
NAME_TIMEOUT = 1.5
PARALLEL = 128
MAX_PREFIX_HOSTS = 1024  # scan networks up to a /22 completely, and only the nearest /24 of larger ones

MAGIC = bytes.fromhex("f0debc0a")
# Header of a login request (command 1) without a body: the device answers with the number to encrypt the password with.
HELLO = MAGIC + (1).to_bytes(4, "little") + bytes(4) + bytes([250, 1, 0, 0]) + bytes.fromhex("12dc1465")

# Networks that exist only inside this computer (containers and virtual machines).
VIRTUAL = ("docker", "br-", "virbr", "veth", "waydroid", "lxcbr", "lxdbr", "vboxnet", "virtualbox", "vmnet", "vmware",
           "podman", "cni", "flannel", "cali", "kube")


def networks_to_scan(addresses: Iterable[tuple[str, int]]) -> list[ipaddress.IPv4Network]:
    """The private networks for this computer's (address, prefix length) pairs, each listed once."""
    found: set[ipaddress.IPv4Network] = set()
    for ip, prefix in addresses:
        addr = ipaddress.IPv4Address(ip)
        if not addr.is_private or addr.is_loopback or addr.is_link_local or not 0 < prefix <= 30:
            continue
        net = ipaddress.IPv4Network((ip, prefix), strict=False)
        if net.num_addresses > MAX_PREFIX_HOSTS:
            net = ipaddress.IPv4Network((ip, 24), strict=False)
        found.add(net)
    return list(ipaddress.collapse_addresses(found))


def local_networks() -> list[ipaddress.IPv4Network]:
    pairs = []
    for iface in QNetworkInterface.allInterfaces():
        flags = iface.flags()
        if not flags & QNetworkInterface.InterfaceFlag.IsUp or flags & QNetworkInterface.InterfaceFlag.IsLoopBack:
            continue
        if any(n.lower().startswith(VIRTUAL) for n in (iface.name(), iface.humanReadableName())):
            continue
        for entry in iface.addressEntries():
            if entry.ip().protocol() == QAbstractSocket.NetworkLayerProtocol.IPv4Protocol:
                pairs.append((entry.ip().toString(), entry.prefixLength()))
    return networks_to_scan(pairs)


async def is_reolink(ip: str, port: int = PORT) -> bool:
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            reader, writer = await asyncio.open_connection(ip, port)
    except OSError:  # includes the timeout
        return False
    try:
        writer.write(HELLO)
        async with asyncio.timeout(REPLY_TIMEOUT):
            return await reader.readexactly(len(MAGIC)) == MAGIC
    except (OSError, EOFError):
        return False
    finally:
        writer.close()


async def _host_name(ip: str) -> str:
    """The name the router knows the device by, if any."""
    try:
        async with asyncio.timeout(NAME_TIMEOUT):
            name, _ = await asyncio.get_running_loop().getnameinfo((ip, 0), socket.NI_NAMEREQD)
            return name
    except OSError:
        return ""


async def scan(networks: Iterable[ipaddress.IPv4Network], port: int = PORT) -> list[dict]:
    """Reolink devices as {"host", "name"}, in address order. Takes a few seconds for a home network."""
    limit = asyncio.Semaphore(PARALLEL)

    async def check(ip: str) -> dict | None:
        async with limit:
            if not await is_reolink(ip, port):
                return None
        return {"host": ip, "name": await _host_name(ip)}

    found = await asyncio.gather(*(check(str(ip)) for net in networks for ip in net.hosts()))
    return [d for d in found if d]
