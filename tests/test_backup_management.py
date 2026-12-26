import argparse
import contextlib
import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import fdm


class BackupManagement(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.home = root/'home'
        self.root = root/'deployment'
        self.root.mkdir()
        self.base = self.root/'backups'
        self.remote = root/'NAS'
        self.remote.mkdir()
        self.m = fdm.Manager(self.root)
        self.m.c = dict(site='frappe.local', mode='persistent', image='frappe/erpnext', tag='v16.64.0',
                        project='frappe', db_password='not-in-manifest')
        self.m.dc = Mock(side_effect=self.compose)
        self.m.installed_apps = Mock(return_value=['crm','frappe'])
        self.m.revisions = Mock(return_value={'crm':'commit','frappe':'image:v16'})
        self.m.site = Mock()
        self.m.app_site = Mock()
        self.m.primary_site = self.m.c['site']
        self.m.site_names = Mock(return_value=[self.m.primary_site])
        self.m.exec = Mock(return_value='{}')
        self.inventory = False
        self.names = ['20261226_121212-frappe_local'+suffix for suffix in fdm.BACKUP_SUFFIXES.values()]

    def compose(self, op, *args, **kwargs):
        if op=='exec':
            self.inventory = not self.inventory
            return '' if self.inventory else '\n'.join(self.names)
        if op=='cp':
            dest = args[-1]
            if dest.name.endswith('.gz'):
                dest.write_bytes(gzip.compress(b'SELECT 1;'))
            elif dest.name.endswith('.tar'):
                with tarfile.open(dest,'w') as tar:
                    area='private' if '-private-files' in dest.name else 'public'
                    info=tarfile.TarInfo('./'+self.m.c['site']+'/'+area+'/files/'+dest.name)
                    info.size=3
                    tar.addfile(info,io.BytesIO(b'abc'))
            else:
                dest.write_text('{}')

    def make(self, days=0, kind='manual'):
        stamp = time.time_ns()-days*86400*10**9
        with patch('fdm.time.time_ns',return_value=stamp):
            return self.m.backup(kind)

    def init(self):
        return fdm.target_directory(self.m,self.remote,initialize=True)[1]

    def test_full_and_restore_preview(self):
        folder=self.make()
        meta,batch,roles=fdm.verify_backup(folder)
        self.assertEqual(meta['schema_version'],3)
        self.assertEqual(len(meta['files']),8)
        self.assertNotEqual(roles['public_files'],roles['private_files'])
        self.assertNotIn('not-in-manifest',str(meta))
        self.m.site.reset_mock()
        self.m.restore(folder,True)
        self.m.site.assert_not_called()
        self.m.installed_apps.return_value=['frappe']
        with self.assertRaisesRegex(ValueError,'APP 清单'):
            self.m.restore(folder,True)

    def test_partial_never_published(self):
        self.m.installed_apps.return_value=[]
        with self.assertRaises(ValueError):
            self.make()
        self.assertFalse(list(self.base.iterdir()))

    def test_copy_and_repeat(self):
        source=self.make()
        token=self.init()
        target=fdm.copy_backup(self.m,source,self.remote,token)
        self.assertEqual(fdm.verify_backup(source),fdm.verify_backup(target))
        self.assertEqual(fdm.copy_backup(self.m,source,self.remote,token),target)
        (target/'site_config.json').write_text('changed')
        with self.assertRaises(ValueError):
            fdm.copy_backup(self.m,source,self.remote,token)
        self.assertEqual((target/'site_config.json').read_text(),'changed')

    def test_interrupted_copy_cannot_prune(self):
        self.init()
        previous=self.make(10)
        args=argparse.Namespace(task='run',keep=1,offsite=self.remote,days=None)
        with patch('fdm.shutil.copyfile',side_effect=OSError('disk full')),self.assertRaises(OSError):
            fdm.manage_backup(self.m,args)
        self.assertTrue(previous.is_dir())
        self.assertEqual(len(list(self.base.iterdir())),2)
        self.assertEqual([p.name for p in self.remote.iterdir()],[fdm.TARGET_MARKER])

    def test_mount_loss_and_mismatch(self):
        token=self.init()
        folder=self.make()
        marker=self.remote/fdm.TARGET_MARKER
        marker.unlink()
        with self.assertRaises(ValueError): fdm.copy_backup(self.m,folder,self.remote,token)
        self.init()
        with self.assertRaises(ValueError): fdm.copy_backup(self.m,folder,self.remote,token)

    def test_target_overlap(self):
        for path in [self.root,self.root.parent,Path('relative')]:
            with self.assertRaises(ValueError): fdm.target_directory(self.m,path,initialize=True)

    def test_retention_age_count_checkpoint(self):
        checkpoint=self.make(31,'checkpoint')
        old=self.make(30)
        kept=self.make(15)
        recent=self.make(1,'scheduled')
        self.assertEqual(fdm.prune_backups(self.m,2,7),[old.name])
        self.assertTrue(old.exists())
        self.assertFalse(fdm.prune_backups(self.m,1,40,True))
        fdm.prune_backups(self.m,2,7,True)
        self.assertFalse(old.exists())
        self.assertTrue(all(p.exists() for p in (checkpoint,kept,recent)))
        with self.assertRaises(ValueError): fdm.prune_backups(self.m,0,0,True)

    def test_prune_needs_verified_copy(self):
        self.init()
        old=self.make(10)
        self.make()
        fdm.prune_backups(self.m,1,0,True,self.remote)
        self.assertTrue(old.exists())
        replica=fdm.copy_backup(self.m,old,self.remote)
        fdm.prune_backups(self.m,1,0,True,self.remote)
        self.assertFalse(old.exists())
        self.assertTrue(replica.exists())

    def test_newest_damaged_no_fallback_or_prune(self):
        old=self.make(5)
        latest=self.make()
        (latest/'common_site_config.json').unlink()
        self.assertEqual(fdm.resolve_backup(self.base,'latest'),latest)
        with self.assertRaises(ValueError): self.m.restore(latest,True)
        with self.assertRaises(ValueError): fdm.prune_backups(self.m,1,0,True)
        self.assertTrue(old.exists())
        with self.assertRaises(ValueError): fdm.list_backups(self.base,'frappe.local',True)

    def test_extra_file_blocks_prune(self):
        old=self.make(4)
        self.make()
        extra=old/'unmanaged'
        extra.write_text('preserve')
        with self.assertRaises(ValueError): fdm.prune_backups(self.m,1,0,True)
        self.assertTrue(extra.is_file())

    def test_untrusted_ids(self):
        for key in ('../x','/path','..',''):
            with self.assertRaises(ValueError): fdm.resolve_backup(self.base,key)

    @unittest.skipUnless(os.name=='posix','symlink permissions')
    def test_symlink_rejected(self):
        old=self.make(2)
        other=self.root/'other'
        old.rename(other)
        old.symlink_to(other,target_is_directory=True)
        with self.assertRaises(ValueError): fdm.prune_backups(self.m,1,0,True)
        self.assertTrue((other/'manifest.json').is_file())

    def schedule(self,action='schedule',at='03:10'):
        cli=self.home/'.local/bin/fdm'
        cli.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(fdm.__file__,cli)
        cli.chmod(0o700)
        args=argparse.Namespace(task=action,at=at,offsite=self.remote,keep=7,days=14)
        with patch.object(Path,'home',return_value=self.home),patch.dict(os.environ,{'XDG_CONFIG_HOME':str(self.home)}):
            fdm.manage_backup(self.m,args)

    def test_schedule_lifecycle(self):
        token=self.init()
        with patch('fdm_lib.backups.run') as run:
            self.schedule()
            timer=next(self.home.rglob('*.timer'))
            service=timer.with_suffix('.service')
            self.assertIn('03:10:00',timer.read_text())
            self.assertIn(token,service.read_text())
            self.assertIn('"--keep" "7"',service.read_text())
            run.assert_called_with('systemctl','--user','enable','--now',timer.name)
            self.schedule(at='04:30')
            self.assertIn('04:30:00',timer.read_text())
            self.schedule('unschedule')
            self.assertFalse(timer.exists() or service.exists())

    def test_schedule_rollback(self):
        self.init()
        with patch('fdm_lib.backups.run'):
            self.schedule()
        with patch('fdm_lib.backups.run',side_effect=[None,RuntimeError('failed'),None]),self.assertRaises(RuntimeError):
            self.schedule(at='06:00')
        self.assertIn('03:10:00',next(self.home.rglob('*.timer')).read_text())

    def test_invalid_time(self):
        with self.assertRaises(ValueError): self.schedule(at='25:10')

    def test_cli_backup_and_restore_by_id(self):
        self.addCleanup(os.umask,os.umask(0o077))
        self.addCleanup(setattr,fdm.base,'COMMAND_TIMEOUT',fdm.base.COMMAND_TIMEOUT)
        def invoke(*args):
            with patch.object(sys,'argv',['fdm','--root',str(self.root),*args]), \
                 patch('fdm.operation_lock',return_value=contextlib.nullcontext()),patch('fdm.Manager',return_value=self.m):
                return fdm.main()
        invoke('backup')
        latest=fdm.resolve_backup(self.base,'latest')
        invoke('backup','list','--verify')
        invoke('backup','show','latest')
        invoke('backup','init-target',str(self.remote))
        invoke('backup','copy',latest.name,'--offsite',str(self.remote))
        invoke('restore','latest','--from-dir',str(self.remote),'--dry-run')
        invoke('restore',latest.name,'--dry-run')

    @unittest.skipUnless(sys.platform=='linux' and shutil.which('systemd-analyze'),'Linux systemd-analyze')
    def test_unit_files_parse(self):
        self.init()
        with patch('fdm_lib.backups.run'):
            self.schedule()
        timer=next(self.home.rglob('*.timer'))
        subprocess.run(['systemd-analyze','verify',str(timer),str(timer.with_suffix('.service'))],
                       check=True,timeout=30)

    def test_container_hash_failure_precedes_database_change(self):
        folder=self.make()
        self.m.dc=Mock()
        self.m.site.reset_mock()
        self.m.maintenance=Mock(return_value=contextlib.nullcontext())
        self.m.exec.side_effect=lambda *args,**kw: 'wrong hash' if args[0]=='sha256sum' else '{}'
        with patch('builtins.input',return_value='frappe.local'),self.assertRaisesRegex(ValueError,'容器内'):
            self.m.restore(folder)
        self.m.site.assert_not_called()

    def test_legacy_and_checkpoint_not_removed(self):
        old=self.make(60)
        manifest=old/'manifest.json'
        data=json.loads(manifest.read_text())
        data['schema_version']=2
        manifest.write_text(json.dumps(data))
        self.make(5)
        self.make()
        fdm.prune_backups(self.m,1,0,True)
        self.assertTrue(old.exists())
        fdm.verify_backup(old)

    def test_official_image_backup(self):
        self.m.c['mode']='official'
        folder=self.make()
        self.assertNotIn('apps-lock.json',fdm.verify_backup(folder)[0]['files'])
        self.m.restore(folder,True)
        self.m.revisions.assert_not_called()
