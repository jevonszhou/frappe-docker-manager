import argparse
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import fdm


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manager = fdm.Manager(self.root)
        self.manager.c = dict(site='frappe.local', port=8000)
        self.marker = self.root / 'pending.json'

    def test_ps_array_stream_and_replicas(self):
        rows = [dict(Service='backend', State='running', Health='healthy'),
                dict(Service='backend', State='running', Health='unhealthy'),
                dict(Service='frontend', State='exited'),
                dict(Service='configurator', State='exited')]
        for output in (json.dumps(rows), '\n'.join(map(json.dumps, rows))):
            self.assertEqual(fdm.service_issues(output, fdm.SERVICES[:3]),
                             ['backend=running/unhealthy', 'frontend=exited/-', 'scheduler=missing'])

    def test_health_wait(self):
        m = self.manager
        m.dc = Mock(side_effect=['{"Service":"backend","State":"running","Health":"starting"}',
                                 '[{"Service":"backend","State":"running"}]', '[]'])
        with patch('fdm.time.sleep') as sleep:
            m.wait_services([])
            sleep.assert_called_once()
        with self.assertRaisesRegex(RuntimeError, 'backend=missing'):
            m.wait_services([], 0)

    def test_command_timeout(self):
        for value in ('0', '-1', 'inf', '1.1', '86401'):
            with self.assertRaises(argparse.ArgumentTypeError):
                fdm.command_timeout(value)
        with patch('fdm.base.COMMAND_TIMEOUT', 0.2), self.assertRaises(subprocess.TimeoutExpired):
            fdm.run(sys.executable, '-c', 'import time;time.sleep(20)')

    def test_interruption_and_confirmation(self):
        with self.assertRaises(subprocess.TimeoutExpired), fdm.tracked(self.root, 'backup', False):
            raise subprocess.TimeoutExpired(['never-log-this'], 2)
        key = json.loads(self.marker.read_text())['id']
        with self.assertRaises(RuntimeError), fdm.tracked(self.root, 'start', False):
            self.fail()
        with fdm.tracked(self.root, 'status', True):
            pass
        with self.assertRaises(ValueError):
            fdm.acknowledge(self.root, '0')
        self.assertTrue(self.marker.exists())
        fdm.acknowledge(self.root, key)
        self.assertFalse(self.marker.exists())
        raw = (self.root / 'events.jsonl').read_text()
        self.assertNotIn('never-log-this', raw)
        self.assertIn('interrupted', raw)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            fdm.history(self.root, 1)
        self.assertEqual(json.loads(output.getvalue())['status'], 'acknowledged')

    def test_backup_timeout_never_reopens_site(self):
        m = self.manager
        m.dc = Mock(return_value='backend frontend')
        m.exec = Mock(return_value='{}')
        m.site = Mock()
        m.backup = Mock(side_effect=subprocess.TimeoutExpired(['bench'], 30))
        with self.assertRaises(subprocess.TimeoutExpired), m.maintenance():
            self.fail()
        m.site.assert_called_once_with('set-maintenance-mode', 'on')
        self.assertFalse(any(c.args[0]=='start' for c in m.dc.call_args_list))
        self.assertTrue(json.loads((self.root / 'operation.json').read_text())['manual_check'])

    def test_ping(self):
        with patch('http.client.HTTPConnection') as http:
            connection = http.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"message":"pong"}'
            self.manager.ping()
            connection.request.assert_called_once_with('GET', '/api/method/ping', headers={'Host':'frappe.local'})
            response.status = 503
            with self.assertRaises(RuntimeError):
                self.manager.ping()
            self.assertEqual(connection.close.call_count, 2)

    def test_doctor(self):
        m = self.manager
        m.health = Mock(return_value=[])
        m.exec = Mock(return_value='{}')
        m.ping = Mock()
        with patch('fdm.operation_lock', return_value=contextlib.nullcontext()), patch('fdm.Manager', return_value=m):
            self.assertEqual(fdm.doctor(self.root), 0)
            m.exec.return_value = '{"maintenance_mode":"1"}'
            self.assertEqual(fdm.doctor(self.root), 1)
            m.health.return_value = ['frontend=missing']
            self.assertEqual(fdm.doctor(self.root), 1)
            m.ping.assert_called_once()

    def test_failure_log_does_not_include_message(self):
        with self.assertRaises(ValueError), fdm.tracked(self.root, 'install', False):
            raise ValueError('never-log-this')
        self.assertFalse(self.marker.exists())
        raw = (self.root / 'events.jsonl').read_text()
        self.assertNotIn('never-log-this', raw)
        self.assertIn('ValueError', raw)

    def test_cli_blocks_writes_after_timeout(self):
        argv = ['fdm', '--root', str(self.root)]
        previous = fdm.base.COMMAND_TIMEOUT
        self.addCleanup(setattr, fdm.base, 'COMMAND_TIMEOUT', previous)
        import os
        self.addCleanup(os.umask, os.umask(0o077))
        with patch('fdm.operation_lock', return_value=contextlib.nullcontext()), patch('fdm.dispatch') as dispatch:
            dispatch.side_effect = subprocess.TimeoutExpired(['docker'], 9)
            with patch.object(sys, 'argv', argv+['--command-timeout','9','app','update','crm']):
                with self.assertRaises(subprocess.TimeoutExpired):
                    fdm.main()
                self.assertEqual(fdm.base.COMMAND_TIMEOUT, 9)
            dispatch.side_effect = None
            with patch.object(sys, 'argv', argv+['start']), self.assertRaises(RuntimeError):
                fdm.main()
            dispatch.assert_called_once()
            with patch.object(sys, 'argv', argv+['status']):
                fdm.main()
            self.assertTrue(self.marker.exists())
            key = json.loads(self.marker.read_text())['id']
            with patch.object(sys, 'argv', argv+['acknowledge', key]):
                fdm.main()
            self.assertFalse(self.marker.exists())

    def test_recovery_timeout_preserves_guard(self):
        m = self.manager
        m.dc = Mock(return_value='backend frontend')
        m.exec = Mock(return_value='{}')
        m.site = Mock()
        m.backup = Mock(side_effect=RuntimeError('copy failure'))
        m.wait_services = Mock(side_effect=subprocess.TimeoutExpired(['docker'], 5))
        with self.assertRaises(subprocess.TimeoutExpired), fdm.tracked(self.root, 'migrate', False), m.maintenance():
            self.fail()
        self.assertTrue(self.marker.exists())
        self.assertEqual(json.loads((self.root/'operation.json').read_text())['recovery_error'], 'TimeoutExpired')

    def test_record_error_does_not_hide_interruption(self):
        with self.assertRaises(OSError), fdm.tracked(self.root, 'migrate', False):
            try:
                raise subprocess.TimeoutExpired(['docker'], 5)
            finally:
                raise OSError('record unavailable')
        self.assertTrue(self.marker.exists())
