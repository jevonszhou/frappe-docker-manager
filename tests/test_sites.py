import argparse
import json
import unittest
import zipfile
from unittest.mock import Mock, call, patch

import test_backup_management as fixture
import fdm
from fdm_lib.sites import site_name
from fdm_lib.transfer import bundle, unpack, provision
from fdm_lib.backups import backup_root, target_directory, verify_backup


class SiteTests(unittest.TestCase):
    def setUp(self):
        f=fixture.BackupManagement()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f=f
        self.m=m=f.m
        self.names=['frappe.local','b.local']
        m.site_names.return_value=self.names
        m.site_config=Mock(side_effect=lambda n:dict(db_name=n))
        self.archive=f.root/'out.zip'

    def command(self,action,target=None,dry=True,**kwargs):
        return self.m.manage_sites(argparse.Namespace(action=action,target=target,dry_run=dry,site=None,**kwargs))

    def test_hyphen_slug(self):
        names=['20261226_121212-test-a_local'+suffix for suffix in fdm.BACKUP_SUFFIXES.values()]
        self.assertEqual(len(fdm.select_backup(names,'test-a.local')[1]),4)

    def test_reserved(self):
        for n in ['all','ALL','assets','..','a/b','a..b','*.example','a:80','--help','a\n','a'*64]:
            with self.assertRaises(ValueError): site_name(n)

    def test_selected_is_local(self):
        self.command('use','b.local',False)
        self.assertEqual(self.m.selected(),'b.local')
        self.assertFalse(self.m.state.exists())
        with self.assertRaises(ValueError): self.m.save()

    def test_delete_guard(self):
        for n in ('frappe.local','missing'):
            with self.assertRaises(ValueError): self.command('delete',n)
        self.command('use','b.local',False)
        with self.assertRaises(ValueError): self.command('delete','b.local')

    def test_created_site_not_default(self):
        self.m.bench=Mock()
        self.m.new_site('b.local',True)
        self.assertNotIn('--set-default',self.m.bench.call_args.args)
        self.assertEqual(self.m.primary_site,'frappe.local')

    def test_shared_db_blocked(self):
        self.m.site_config=Mock(return_value=dict(db_name='db'))
        with self.assertRaises(ValueError): self.command('delete','b.local')

    def test_no_overwrite(self):
        for a in ('clone','create','import'):
            with self.assertRaises(ValueError): self.command(a,'B.local')
        self.m.dc.assert_not_called()

    def test_backup_separation(self):
        self.f.init()
        self.m.scope('b.local',self.names)
        self.assertEqual(backup_root(self.m),self.f.base/'by-site/b.local')
        self.assertEqual(target_directory(self.m,self.f.remote)[0],self.f.remote/'by-site/b.local')
        with self.assertRaises(ValueError): fdm.resolve_backup(backup_root(self.m),'latest')

    def test_timers(self):
        self.f.init()
        with patch('fdm_lib.backups.run'):
            self.f.schedule()
            self.m.scope('b.local',self.names)
            self.f.schedule()
        contents=[p.read_text() for p in self.f.home.rglob('*.service')]
        self.assertEqual(len(contents),2)
        for n in self.names: self.assertTrue(any('"--site" "'+n+'"' in c for c in contents))

    def test_restore_rejects_other_site(self):
        folder=self.f.make()
        self.m.scope('b.local',self.names)
        with self.assertRaises(ValueError): self.m.restore(folder,True)

    def test_restore_does_not_stop_shared_services(self):
        folder=self.f.make()
        self.m.scope('frappe.local',self.names)
        with patch('builtins.input',return_value='frappe.local'),patch.object(self.m,'patch_site') as flags, \
                patch.object(self.m,'maintenance') as global_guard,patch.object(self.m,'restore_payload') as restore, \
                patch.object(self.m,'backup',return_value=folder) as checkpoint:
            self.m.restore(folder)
            global_guard.assert_not_called()
            checkpoint.assert_called_once_with('checkpoint')
            restore.assert_called_once()
            flags.assert_called_with(maintenance_mode=0,pause_scheduler=0)

    def test_failed_operation_keeps_pause(self):
        with patch.object(self.m,'patch_site') as flags,patch.object(self.m,'backup',return_value='checkpoint'):
            with self.assertRaises(RuntimeError):
                with self.m.site_guard(dict(action='site_migrate',site='frappe.local')):
                    raise RuntimeError()
            self.assertEqual(flags.call_args_list,[call(maintenance_mode=1,pause_scheduler=1)]*2)
            self.assertEqual(json.loads((self.f.root/'operation.json').read_text())['status'],'failed')

    def test_local_install(self):
        m=self.m
        m.scope('b.local',self.names)
        m.bench=Mock(return_value='frappe 16\nhrms 16\nerpnext 16')
        m.installed_apps.side_effect=[['frappe'],['frappe','erpnext','hrms']]
        m.local_metadata=Mock(side_effect=lambda n:{'erpnext':''} if n=='hrms' else {})
        with patch('builtins.input',return_value='install b.local erpnext hrms'),patch.object(m,'site_guard'):
            m.scoped_app('install',['hrms'])
        self.assertEqual(m.site.call_args_list,[call('install-app','erpnext'),call('install-app','hrms'),call('migrate')])

    def test_scoped_erpnext_uninstall(self):
        self.m.scope('b.local',self.names)
        self.m.uninstall_site_app('erpnext')
        cmd=self.m.exec.call_args.args
        self.assertEqual(cmd[-1],'b.local')
        self.assertIn("filelock('uninstall_app')",cmd[2])
        self.assertNotIn('force=True',cmd[2])

        self.m.installed_apps.return_value.append('erpnext')
        with self.assertRaises(ValueError): self.m.uninstall_site_app('erpnext')
        refresh=self.m.exec.call_args.args[2]
        self.assertIn('actual=frappe.get_installed_apps()',refresh)
        self.assertIn('update_versions()',refresh)
        self.assertNotIn('remove_app(',refresh)

    def test_reverse_dependency(self):
        m=self.m
        m.bench=Mock(return_value='frappe 16\ncrm 16\nerpnext 16')
        m.installed_apps.return_value.append('erpnext')
        m.local_metadata=Mock(side_effect=lambda n:{'erpnext':''} if n=='crm' else {})
        with self.assertRaisesRegex(ValueError,'仍依赖'): m.scoped_app('uninstall',['erpnext'])
        m.site.assert_not_called()

    def test_routing_revert(self):
        self.m.dc=Mock(side_effect=[None,RuntimeError(),None,None])
        with self.assertRaises(RuntimeError): self.m.domains('enable',False)
        self.assertFalse((self.f.root/'routing.json').exists())
        self.assertEqual(self.m.dc.call_count,4)

    def test_archive_round_trip(self):
        folder=self.f.make()
        manifest,_,roles=verify_backup(folder)
        for name in ('site_config.json',roles['site_config'],'common_site_config.json'):
            p=folder/name
            p.write_text(json.dumps(dict(db_password='private',encryption_key='key')))
            manifest['files'][name]=fdm.digest(p)
        manifest['artifacts']['site_config']['sha256']=fdm.digest(folder/'site_config.json')
        (folder/'manifest.json').write_text(json.dumps(manifest))
        bundle(self.m,folder,self.archive)
        self.assertNotIn(b'private"',self.archive.read_bytes())
        dest=self.f.root/'incoming'
        dest.mkdir()
        unpack(self.archive,dest)
        provision(self.m,dest,'new.local',True,'import')
        with patch.object(self.m,'new_site'),patch.object(self.m,'restore_payload'), \
                patch.object(self.m,'patch_site') as flags,patch('builtins.input',return_value='IMPORT new.local'):
            self.m.site_config.side_effect=lambda n:dict(db_name=n,encryption_key='key')
            provision(self.m,dest,'new.local',False,'import')
            flags.assert_called_with(maintenance_mode=1,pause_scheduler=1,mute_emails=1,encryption_key='key')
        self.m.revisions.return_value['crm']='different'
        with self.assertRaises(ValueError): provision(self.m,dest,'new.local',True,'import')
        (dest/'site_config.json').write_text('{}')
        with self.assertRaises(ValueError): verify_backup(dest)

    def test_unsafe_archive(self):
        with zipfile.ZipFile(self.archive,'x') as z:
            z.writestr('../outside','')
            for n in range(7): z.writestr(str(n),'')
        with self.assertRaises(ValueError): unpack(self.archive,self.f.root)
        self.assertFalse((self.f.root.parent/'outside').exists())
