import json
import subprocess
import unittest
from unittest.mock import Mock, patch

import fdm
import test_backup_management as fixture
from fdm_lib.readiness import readiness


class Readiness(unittest.TestCase):
    def setUp(self):
        self.f=f=fixture.BackupManagement()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.m=m=f.m
        m.health=Mock(return_value=[])
        m.site_config=Mock(side_effect=lambda n:dict(db_name=n))
        m.ping=Mock()

    def test_healthy(self):
        self.f.make()
        self.assertEqual(readiness(self.m),0)
        self.m.site.assert_called_once_with('backup','--with-files')

    def test_expired_cannot_hide_behind_checkpoint(self):
        self.f.make(days=3)
        self.f.make(kind='checkpoint')
        self.assertEqual(readiness(self.m),1)
        self.assertEqual(readiness(self.m,96),0)

    def test_corrupt(self):
        folder=self.f.make()
        (folder/'site_config.json').write_text('changed')
        self.assertEqual(readiness(self.m),1)

    def test_pending_and_health(self):
        self.f.make()
        (self.f.root/'pending.json').write_text('{}')
        self.assertEqual(readiness(self.m),1)
        (self.f.root/'pending.json').unlink()
        self.m.health.return_value=['db=missing']
        self.assertEqual(readiness(self.m),1)

    def test_partial_failure_continues(self):
        self.m.site_names.return_value=['b.local','frappe.local']
        self.m.dc=Mock(return_value='$host')
        self.m.ping.side_effect=[RuntimeError('offline'),None]
        with patch('fdm_lib.readiness.check_backup',return_value='backup'):
            self.assertEqual(readiness(self.m),1)
        self.assertEqual(self.m.ping.call_count,2)
        self.assertEqual(self.m.c['site'],'frappe.local')
        self.assertFalse(self.m.multi)

    def test_routing_and_flags(self):
        self.m.site_names.return_value=['b.local','frappe.local']
        self.m.dc=Mock(return_value='frappe.local')
        with patch('fdm_lib.readiness.check_backup',return_value='backup'):
            self.assertEqual(readiness(self.m),1)
            self.m.dc.return_value='$host'
            self.assertEqual(readiness(self.m),0)
            self.m.site_config.side_effect=lambda n:dict(db_name=n,pause_scheduler=1)
            self.assertEqual(readiness(self.m),1)

    @patch('time.sleep')
    def test_pull_retries_only_failed_commands(self,sleep):
        failed=subprocess.CalledProcessError(1,['docker','pull'])
        runner=Mock(side_effect=[failed,None])
        fdm.base.pull_image('image',runner)
        self.assertEqual(runner.call_count,2)
        runner=Mock(side_effect=failed)
        with self.assertRaises(subprocess.CalledProcessError):
            fdm.base.pull_image('image',runner)
        self.assertEqual(runner.call_count,4)
        runner=Mock(side_effect=subprocess.TimeoutExpired('docker',1))
        with self.assertRaises(subprocess.TimeoutExpired):
            fdm.base.pull_image('image',runner)
        self.assertEqual(runner.call_count,1)

    def test_order(self):
        versions=['1.0.0-alpha','1.0.0-beta','1.0.0-rc','1.0.0']
        for version in versions:
            self.assertEqual(fdm.tool_version('VERSION='+json.dumps(version)),version)
        self.assertEqual(sorted(reversed(versions),key=fdm.tool_version_key),versions)
