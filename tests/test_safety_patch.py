import argparse
import json
import shutil
import unittest
from unittest.mock import Mock, patch

import fdm
import test_backup_management as fixture
from fdm_lib.runtime import guard_mutation


class SafetyPatch(unittest.TestCase):
    def setUp(self):
        self.f=f=fixture.BackupManagement()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.m=f.m
        self.root=f.root

    def guard(self,cmd,**kwargs):
        guard_mutation(self.root,argparse.Namespace(cmd=cmd,**kwargs))

    def bad_archive(self):
        folder=self.f.make()
        m,_,roles=fdm.verify_backup(folder)
        public=folder/roles['public_files']
        shutil.copyfile(folder/roles['private_files'],public)
        m['files'][public.name]=m['artifacts']['public_files']['sha256']=fdm.digest(public)
        (folder/'manifest.json').write_text(json.dumps(m))
        return folder

    def test_wrong_area_even_with_correct_digest(self):
        bad=self.bad_archive()
        with self.assertRaises(ValueError): fdm.verify_backup(bad)
        with self.assertRaises(ValueError): self.m.restore(bad,True)
        self.f.init()
        with self.assertRaises(ValueError): fdm.copy_backup(self.m,bad,self.f.remote)

    def test_never_prune_last_good(self):
        old=self.f.make(5)
        self.bad_archive()
        for apply in (False,True):
            with self.assertRaises(ValueError): fdm.prune_backups(self.m,1,0,apply)
            self.assertTrue(old.exists())

    def test_latest_not_compatible(self):
        old=self.f.make(5)
        self.m.c['tag']='v16.64.1'
        self.f.make()
        self.m.c['tag']='v16.64.0'
        with self.assertRaises(ValueError): fdm.prune_backups(self.m,1,0,True)
        self.assertTrue(old.exists())

    def test_pending_writes_blocked(self):
        for action in ('restore','migrate','install','image_update','remove','uninstall','image_install',
                       'site_migrate','site_import','site_uninstall','site_delete'):
            with self.subTest(action=action):
                self.m.operation_record(dict(action=action,site='b.local'),status='failed',manual_check=True)
                for cmd in ('start','restart','update','migrate'):
                    with self.assertRaises(ValueError): self.guard(cmd)
                self.guard('stop')
                self.guard('backup',task='run')
                with self.assertRaises(ValueError): self.guard('backup',task='run',keep=1)
                for p in (self.root/'site-recovery').glob('*.json'): p.unlink()
                (self.root/'operation.json').unlink()

    def test_site_isolation_and_resolution(self):
        from fdm_lib.runtime import unresolved
        m=self.m
        names=['frappe.local','b.local']
        m.scope('b.local',names)
        m.site_names.return_value=names
        m.site_config=Mock(side_effect=lambda n:dict(db_name=n,maintenance_mode=1,pause_scheduler=1))
        m.patch_site=Mock()
        m.backup=Mock(return_value='checkpoint')
        with self.assertRaises(RuntimeError):
            with m.site_guard(dict(action='site_migrate',site='b.local')): raise RuntimeError()
        failed=unresolved(self.root)[0]
        with self.assertRaises(ValueError): self.guard('site',action='activate',target='b.local')
        with self.assertRaises(ValueError): self.guard('restore',site='b.local')
        self.guard('migrate',site='frappe.local')
        m.scope('frappe.local',names)
        with m.site_guard(dict(action='site_migrate',site='frappe.local')): pass
        self.assertEqual(unresolved(self.root),[failed])
        with self.assertRaises(ValueError): m.resolve_site('b.local','999',False)
        with patch('builtins.input',return_value='RESOLVED b.local '+failed['id']):
            m.resolve_site('b.local',failed['id'],False)
        self.assertFalse(unresolved(self.root))
        self.guard('start')

    def test_deep_and_health(self):
        self.f.make()
        def report(**opts):
            return fdm.manage_backup(self.m,argparse.Namespace(from_dir=None,**opts))
        self.assertEqual(report(task='health',max_age_hours=24),0)
        self.bad_archive()
        self.assertEqual(report(task='verify',all=True,deep=True,folder=None),1)
        self.assertEqual(report(task='health',max_age_hours=24),1)

    def test_activation_preserves_mail_and_scheduler(self):
        self.m.site_names.return_value=['frappe.local','b.local']
        self.m.site_config=Mock(side_effect=lambda n:dict(db_name=n))
        self.m.patch_site=Mock()
        with patch('builtins.input',return_value='ACTIVATE b.local'):
            self.m.manage_sites(argparse.Namespace(action='activate',target='b.local',dry_run=False))
        self.m.patch_site.assert_called_once_with(maintenance_mode=0)


class LegacyEntry(unittest.TestCase):
    @unittest.skipUnless(shutil.which('bash') and __import__('sys').platform=='linux','Linux shell')
    def test_wrapper_requires_explicit_target(self):
        import subprocess
        result=subprocess.run(['bash','manage-runtime.sh','restore','latest'],env={'FDM_ROOT':''},
                              text=True,capture_output=True)
        self.assertEqual(result.returncode,2)
        self.assertIn('FDM_ROOT',result.stderr)
