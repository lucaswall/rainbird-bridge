"""Diagnostics read passive kernel state and never expose connection details."""
import errno
import json
import subprocess
import unittest
from unittest.mock import patch

import aiohttp
from pyrainbird.exceptions import RainbirdConnectionError

from rainbird_bridge import transport


ADDRESS = '192.0.2.10'
MAC = '00:00:5e:00:53:01'


class CauseTests(unittest.TestCase):
    def test_explicit_upstream_transport_chain_keeps_only_type_and_allowlisted_errno(self):
        for underlying, expected in [
            (aiohttp.SocketTimeoutError('private'), {'cause': 'SocketTimeoutError'}),
            (OSError(errno.EHOSTUNREACH, 'private'), {'cause': 'OSError', 'errno': 'EHOSTUNREACH'}),
            (OSError(errno.EACCES, 'private'), {'cause': 'PermissionError'}),
        ]:
            with self.subTest(underlying=type(underlying)):
                exc = RainbirdConnectionError('private')
                exc.__cause__ = underlying
                if isinstance(underlying, PermissionError):
                    expected = {}  # neither a transport class nor an allowlisted errno
                self.assertEqual(transport.transport_cause(exc), {'type': 'RainbirdConnectionError', **expected})

    def test_unknown_exception_does_not_expose_its_name_or_message(self):
        class PrivateSiteDetails(Exception):
            pass

        self.assertEqual(transport.transport_cause(PrivateSiteDetails('private')), {'type': 'OtherError'})


class NeighborTests(unittest.IsolatedAsyncioTestCase):
    async def test_passive_exact_ip_lookup_reduces_output_to_a_classification(self):
        row = {'dst': ADDRESS, 'dev': 'private nic', 'lladdr': MAC.upper(), 'state': ['STALE']}
        response = subprocess.CompletedProcess([], 0, json.dumps([row]))
        with patch.object(transport.subprocess, 'run', return_value=response) as run:
            self.assertEqual(await transport.passive_neighbor(ADDRESS, MAC), 'expected_mac_match')
        run.assert_called_once_with(['ip', '-j', 'neigh', 'show', 'to', ADDRESS],
                                    capture_output=True, text=True, timeout=1, check=True)

    async def test_unknown_and_unresolved_do_not_guess(self):
        self.assertEqual(transport.neighbor_state([{'dst': ADDRESS, 'state': ['FAILED']}], ADDRESS, MAC), 'unresolved')
        self.assertEqual(transport.neighbor_state([], ADDRESS, MAC), 'unknown')
        self.assertEqual(transport.neighbor_state([{'dst': ADDRESS, 'state': ['REACHABLE'],
                                                   'lladdr': '00:00:5e:00:53:02'}], ADDRESS, MAC), 'unknown')
        with patch.object(transport.subprocess, 'run', side_effect=FileNotFoundError('ip')) as run:
            self.assertEqual(await transport.passive_neighbor('controller.invalid', MAC), 'unknown')
            run.assert_not_called()
            self.assertEqual(await transport.passive_neighbor(ADDRESS, MAC), 'unknown')
