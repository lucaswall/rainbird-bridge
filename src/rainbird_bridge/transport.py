"""Redacted outage diagnostics, without opening a second controller connection."""
from __future__ import annotations

import asyncio
import errno
from ipaddress import ip_address
import json
import subprocess

import aiohttp
from pyrainbird import exceptions

from .engine import ControllerDeadlineExceeded


CAUSE_TYPES = {cls: cls.__name__ for cls in (
    ControllerDeadlineExceeded, TimeoutError, ConnectionError, ConnectionRefusedError,
    ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError,
    aiohttp.ClientConnectorError, aiohttp.ClientConnectorDNSError, aiohttp.ClientConnectorSSLError,
    aiohttp.ClientConnectorCertificateError, aiohttp.ClientConnectionResetError, aiohttp.ClientOSError,
    aiohttp.ServerDisconnectedError, aiohttp.ServerTimeoutError, aiohttp.ConnectionTimeoutError,
    aiohttp.SocketTimeoutError, aiohttp.ClientPayloadError, exceptions.RainbirdConnectionError,
    exceptions.RainbirdDeviceBusyException, exceptions.RainbirdDeviceNackError,
    exceptions.RainbirdAuthException, exceptions.RainbirdCertificateError,
)}
NETWORK_ERRNOS = {getattr(errno, name): name for name in (
    'ECONNREFUSED', 'ECONNRESET', 'ECONNABORTED', 'EHOSTUNREACH', 'EHOSTDOWN',
    'ENETDOWN', 'ENETUNREACH', 'ENETRESET', 'ETIMEDOUT', 'EPIPE', 'EADDRNOTAVAIL',
)}


def transport_cause(exc: Exception) -> dict[str, str]:
    result = {'type': CAUSE_TYPES.get(type(exc), 'OtherError')}
    current = exc
    for _ in range(4):
        if type(current) in CAUSE_TYPES and isinstance(current, OSError):
            code = current.errno
            if type(code) is int and code in NETWORK_ERRNOS:
                result.setdefault('errno', NETWORK_ERRNOS[code])
        current = current.__cause__
        if current is None:
            break
        if type(current) in CAUSE_TYPES:
            result.setdefault('cause', CAUSE_TYPES[type(current)])
    return result


def neighbor_state(rows, address: str, expected_mac: str) -> str:
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return 'unknown'
    row = rows[0]
    states = row.get('state')
    if row.get('dst') != address or not isinstance(states, list) or any(not isinstance(s, str) for s in states):
        return 'unknown'
    if {'FAILED', 'INCOMPLETE'}.intersection(states):
        return 'unresolved'
    mac = row.get('lladdr')
    if isinstance(mac, str) and mac.lower() == expected_mac.lower() and {
        'REACHABLE', 'STALE', 'DELAY', 'PROBE', 'PERMANENT', 'NOARP',
    }.intersection(states):
        return 'expected_mac_match'
    return 'unknown'


async def passive_neighbor(host: str, expected_mac: str) -> str:
    """Read the kernel cache for a literal address only; no DNS, ARP or controller request."""
    try:
        address = str(ip_address(host))
        result = await asyncio.to_thread(
            subprocess.run, ['ip', '-j', 'neigh', 'show', 'to', address],
            capture_output=True, text=True, timeout=1, check=True,
        )
        return neighbor_state(json.loads(result.stdout), address, expected_mac)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'unknown'
