"""Who may use the site: same design as casambi-bridge's `http_origin.py`.

The site has no login (like the other garden/house bridge pages on the LAN), so two checks stand
between a web page somewhere else and the sprinklers:

1. **Host must name this machine**: its hostname bare or in a local zone, one of its addresses,
   loopback, or a configured extra name (the tailnet name). A public page whose DNS answer is
   re-pointed at this host (DNS rebinding) carries its own name and is refused before anything
   runs. Origin alone proves nothing: browser-supplied Origin and Host can both be the attacker's.
2. **A write's Origin, when the browser sends one, must be that Host.**
"""
from __future__ import annotations

import ipaddress
from pathlib import Path
import socket
import time
from typing import Collection

LOCAL_ZONES = ('local', 'lan', 'home', 'home.arpa', 'internal', 'localdomain')
LOOPBACK = ('localhost', '127.0.0.1', '::1')
_ASCII_LOWER = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')


def _lower(s: str) -> str:
    return s.translate(_ASCII_LOWER)  # str.lower() would also fold the Kelvin sign into k


def _same_address(a: str, b: str) -> bool:
    try:
        return ipaddress.ip_address(a).compressed == ipaddress.ip_address(b).compressed
    except ValueError:
        return _lower(a) == _lower(b)


def host_is_ours(host: str | None, hostname: str, addresses: Collection[str], extra: Collection[str] = ()) -> bool:
    """The Host header names this machine. A port is not part of the name."""
    if not host:
        return False
    if host.startswith('['):
        end = host.find(']')
        return end > 0 and any(_same_address(host[1:end], a) for a in (*addresses, *LOOPBACK))
    name = _lower(host.split(':', 1)[0].rstrip('.'))
    own = _lower(hostname)
    if not name:
        return False
    if name == own or name in LOOPBACK or name in (_lower(e) for e in extra):
        return True
    if any(_same_address(name, a) for a in addresses):
        return True
    return name.startswith(own + '.') and name[len(own) + 1:] in LOCAL_ZONES


def origin_matches_host(origin: str | None, host: str | None) -> bool:
    if origin is None or host is None:
        return False
    slashes = origin.find('//')
    return (origin[slashes + 2:] if slashes >= 0 else origin) == host


def local_addresses() -> set[str]:
    """The machine's own addresses as the kernel holds them now."""
    found: set[str] = set()
    try:
        lines = Path('/proc/net/fib_trie').read_text().splitlines()
        for i in range(len(lines) - 1):
            if '/32 host LOCAL' in lines[i + 1] and '--' in lines[i]:
                found.add(lines[i].split('--', 1)[1].strip())
    except OSError:
        pass
    try:
        for line in Path('/proc/net/if_inet6').read_text().splitlines():
            fields = line.split()
            if fields and len(fields[0]) == 32:
                found.add(ipaddress.IPv6Address(int(fields[0], 16)).compressed)
    except OSError:
        pass
    return found


class HostGuard:
    """Addresses are re-read at most once a minute, and again when a Host would be refused."""

    def __init__(self, extra: Collection[str]):
        self.extra = tuple(extra)
        self.hostname = socket.gethostname()
        self.addresses: set[str] = set()
        self.read_at = 0.0

    def allows(self, host: str | None) -> bool:
        if time.monotonic() - self.read_at > 60:
            self.addresses, self.read_at = local_addresses(), time.monotonic()
        if host_is_ours(host, self.hostname, self.addresses, self.extra):
            return True
        self.addresses, self.read_at = local_addresses(), time.monotonic()
        return host_is_ours(host, self.hostname, self.addresses, self.extra)
