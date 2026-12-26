import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch, call

import fdm
import test_backup_management as backup_fixture


class RollbackTests(unittest.TestCase):
    def setUp(self):
        self.fixture=backup_fixture.BackupManagement()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.m=m=self.fixture.m
        self.root=m.root
        self.head='old'
        self.branch='main'
        self.dirty=False
        self.files={}
        self.pins={}
        self.live=['frontend','scheduler']
        self.fail_restore=False
        m.revisions=Mock(side_effect=lambda:dict(crm=self.head,frappe='image:v16'))
        m.exec=Mock(side_effect=self.execute)
        m.dc=Mock(side_effect=self.compose)
        m.c["port"]=8000
        m.bench=Mock(return_value='[APPS]...')
        m.health=Mock(return_value=[])
        m.site=Mock(side_effect=self.site)

    def compose(self,op,*args,**kw):
        if op=='ps': return ' '.join(['backend']+self.live)
        if op=='exec' and 'stdin' in kw:
            path=Path(kw['stdin'].name)
            self.files[path.name]=fdm.digest(path)
            return
        if op=='exec' and args[2] in ('mkdir','rm','rmdir'): return
        return self.fixture.compose(op,*args,**kw)

    def site(self,*args,**kwargs):
        if args[0]=='restore' and self.fail_restore: raise RuntimeError('restore interrupted')
        if args[0]=='list-apps': return 'frappe\ncrm'

    def execute(self,*args,**kw):
        if args[0]=='cat': return '{}'
        if args[0]=='uv': return ''
        if args[0]=='sha256sum': return self.files[Path(args[-1]).name]+' file'
        if args[0]!='git': raise AssertionError(args)
        op=args[3]
        if op=='update-ref':
            self.pins[args[4]]=args[5]
            return ''
        if op=='branch': return self.branch
        if op=='status': return ' M tracked' if self.dirty else ''
        if op=='rev-parse':
            if args[-1]=='HEAD': return self.head
            if args[-1]=='refs/heads/main': return 'old'
            return self.pins[args[-1]]
        if op=='checkout':
            self.branch='main'
            self.head='old'
            return ''
        raise AssertionError(args)

    def prepare(self,after=True,failed=False):
        m=self.m
        r=dict(action='update',site=m.c['site'],apps=['crm'],pins={'crm':'new'},
               revisions_before=m.revisions(),installed_before=m.installed_apps(),
               running_before=['frontend','scheduler'],maintenance_before=False,
               status='in_progress',site_changed=False,environment_changed=True,
               backup=str(m.backup('checkpoint')))
        m.operation_record(r,phase='prepared')
        m.update_snapshot(r,{'crm':('origin','target')},set())
        r['git_changes']={'crm':dict(old='old',new='new',branch='main')}
        self.head='new'
        self.branch=''
        if failed: self.live=[]
        m.operation_record(r,site_changed=after,migration_started=after,manual_check=failed,
                           status='failed' if failed else 'completed',phase='migrate' if after else 'assets')
        self.key=r['id']
        self.record=r
        m.site.reset_mock()
        m.dc.reset_mock()
        return r

    def last(self):
        return json.loads((self.root/'operation.json').read_text())

    def test_dry_run_then_confirm_database_rollback(self):
        r=self.prepare()
        self.m.rollback(self.key,dry_run=True)
        self.assertEqual(self.last(),r)
        self.m.dc.assert_not_called()
        self.m.site.assert_not_called()
        with self.assertRaisesRegex(ValueError,'restore-backup'):
            self.m.rollback(self.key)
        with patch('builtins.input',return_value='wrong'),self.assertRaises(ValueError):
            self.m.rollback(self.key,restore_backup=True)
        self.m.dc.assert_not_called()
        with patch('builtins.input',return_value='RESTORE frappe.local '+self.key):
            self.m.rollback(self.key,restore_backup=True)
        last=self.last()
        self.assertEqual(last['source_id'],self.key)
        self.assertNotEqual(last['backup'],r['backup'])
        self.assertEqual(last['status'],'completed')
        self.assertTrue(last['migration_completed'])
        self.assertEqual(self.head,'old')
        self.assertEqual(fdm.operation_by_id(self.root,self.key),r)
        calls=[c.args[0] for c in self.m.site.call_args_list]
        self.assertLess(calls.index('backup'),calls.index('restore'))
        self.assertLess(calls.index('restore'),calls.index('migrate'))
        self.assertNotIn('not-in-manifest',str(last))
        self.m.bench.assert_any_call('build','--app','crm')

    def test_before_migration_recover_without_database_write(self):
        self.prepare(after=False,failed=True)
        with self.assertRaises(ValueError): self.m.rollback(self.key,restore_backup=True)
        with patch('builtins.input',return_value='ROLLBACK frappe.local '+self.key):
            self.m.recover()
        self.assertEqual(self.last()['status'],'completed')
        self.assertFalse(any(c.args[0] in ('restore','migrate') for c in self.m.site.call_args_list))
        self.m.dc.assert_any_call('start','frontend','scheduler')

    def test_failed_migration_refuses_recover_and_retries(self):
        self.prepare(failed=True)
        with self.assertRaisesRegex(ValueError,'禁止自动'): self.m.recover()
        for cmd in ('start','restart','migrate','update','restore'):
            with self.assertRaises(ValueError): fdm.guard_mutation(self.root,argparse.Namespace(cmd=cmd))
        fdm.guard_mutation(self.root,argparse.Namespace(cmd='app',action='rollback'))
        self.m.dc.assert_not_called()

    def test_failure_during_database_restore_stays_closed(self):
        self.prepare()
        self.fail_restore=True
        with patch('builtins.input',return_value='RESTORE frappe.local '+self.key),self.assertRaises(RuntimeError):
            self.m.rollback(self.key,restore_backup=True)
        last=self.last()
        self.assertTrue(last['site_changed'])
        self.assertTrue(fdm.recovery_required(last))
        self.assertEqual(last['failed_phase'],'restore')
        self.assertNotIn(call('set-maintenance-mode','off'),self.m.site.call_args_list)
        self.assertFalse(any(c.args[0]=='start' for c in self.m.dc.call_args_list))

    def test_drift_before_confirm(self):
        self.prepare()
        def change(prompt):
            self.head='unexpected'
            return 'RESTORE frappe.local '+self.key
        with patch('builtins.input',side_effect=change),self.assertRaises(ValueError):
            self.m.rollback(self.key,restore_backup=True)
        self.m.dc.assert_not_called()

    def test_dirty_worktree_blocks(self):
        self.prepare()
        self.dirty=True
        with self.assertRaisesRegex(ValueError,'工作区'): self.m.rollback(self.key,True)

    def test_missing_pin_blocks(self):
        self.prepare()
        self.pins['refs/fdm/'+self.key+'/before']='different'
        with self.assertRaisesRegex(ValueError,'引用'): self.m.rollback(self.key,True)

    def test_snapshot_change_blocks(self):
        self.prepare()
        (self.root/'snapshots'/(self.key+'.json')).write_text('{}')
        with self.assertRaisesRegex(ValueError,'快照'): self.m.rollback(self.key,True)

    def test_checkpoint_corruption_blocks(self):
        r=self.prepare()
        (Path(r['backup'])/'site_config.json').write_text('wrong')
        with self.assertRaisesRegex(ValueError,'校验失败'): self.m.rollback(self.key,True)

    def test_older_operation_blocked(self):
        self.prepare()
        self.m.operation_record(dict(action='migrate'),status='completed')
        with self.assertRaisesRegex(ValueError,'最近'): self.m.rollback(self.key,True)

    def test_site_boundary_independent_of_single_flag(self):
        r=self.prepare(failed=True)
        self.m.operation_record(r,site_changed=False,migration_started=False,phase='cache')
        with self.assertRaisesRegex(ValueError,'restore-backup'): self.m.rollback(self.key)
        self.m.dc.assert_not_called()

    def test_history_filters_and_traversal(self):
        self.prepare(failed=True)
        out=io.StringIO()
        args=argparse.Namespace(app='crm',status='failed',show=None,limit=3)
        with contextlib.redirect_stdout(out): fdm.operation_history(self.root,args)
        self.assertIn(self.key,out.getvalue())
        args.app='other'
        with contextlib.redirect_stdout(io.StringIO()) as output: fdm.operation_history(self.root,args)
        self.assertNotIn(self.key,output.getvalue())
        with self.assertRaises(ValueError): fdm.operation_by_id(self.root,'../operation')

    def test_manual_resolution_checks(self):
        self.prepare(failed=True)
        self.m.ping=Mock()
        self.m.health.return_value=['frontend missing']
        with self.assertRaises(ValueError): self.m.recover(resolve=self.key)
        self.m.health.return_value=[]
        with patch('builtins.input',return_value='RESOLVED frappe.local '+self.key):
            self.m.recover(resolve=self.key)
        self.assertFalse(fdm.recovery_required(self.last()))

    def test_actual_git_update_and_stash_rollback(self):
        repo=self.root/'crm'
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(['git','-C',repo,*args],text=True).strip()
        git('init','-b','main')
        git('config','user.email','test@example.org')
        git('config','user.name','test')
        file=repo/'file'
        file.write_text('old')
        git('add','file')
        git('commit','-m','old')
        old=git('rev-parse','HEAD')
        git('checkout','-b','next')
        file.write_text('new')
        git('commit','-am','new')
        new=git('rev-parse','HEAD')
        git('checkout','main')
        git('remote','add','origin',str(repo))
        file.write_text('edited')
        git('add','file')
        (repo/'extra').write_text('extra')
        def execute(*args,**kwargs):
            if args[0]=='git':
                if os.name=='nt' and args[3]=='fetch':
                    (repo/'.git/FETCH_HEAD').write_text(new+'\t\tfixture\n')
                    return ''
                return git(*args[3:])
            if args[0]=='ls': return 'frappe crm'
            if args[0]=='sh': return 'yes'
            return self.execute(*args,**kwargs)
        self.m.exec.side_effect=execute
        self.m.revisions.side_effect=lambda:dict(crm=git('rev-parse','HEAD'),frappe='image:v16')
        self.m.dependency_plan=Mock(return_value=(['crm'],{},dict(crm=new)))
        with patch('fdm_lib.apps.resolve_ref',return_value='refs/heads/next'):
            self.m.dynamic('update',['crm'],'next','stash')
        key=self.last()['id']
        self.assertEqual(git('rev-parse','refs/fdm/'+key+'/before'),old)
        self.assertEqual(git('rev-parse','HEAD'),new)
        with patch('builtins.input',return_value='RESTORE frappe.local '+key):
            self.m.rollback(key,restore_backup=True)
        self.assertEqual(git('branch','--show-current'),'main')
        self.assertEqual(git('rev-parse','HEAD'),old)
        self.assertEqual(file.read_text(),'edited')
        self.assertEqual(git('diff','--cached','--name-only'),'file')
        self.assertEqual((repo/'extra').read_text(),'extra')
        self.assertTrue(git('stash','list'))

    def test_failed_protective_backup_preserves_source(self):
        r=self.prepare()
        self.m.backup=Mock(side_effect=RuntimeError('disk full'))
        with patch('builtins.input',return_value='RESTORE frappe.local '+self.key),self.assertRaises(RuntimeError):
            self.m.rollback(self.key,restore_backup=True)
        self.assertEqual(self.last(),r)
        self.assertEqual(self.head,'new')
        self.m.rollback(self.key,True)

    def test_changed_baseline_before_snapshot(self):
        record=self.prepare()
        record['installed_before']=['frappe']
        with self.assertRaisesRegex(ValueError,'基线'):
            self.m.update_snapshot(record,{'crm':('origin','next')},set())

    def test_cli_history_and_preview(self):
        self.prepare()
        self.addCleanup(os.umask,os.umask(0o077))
        self.addCleanup(setattr,fdm.base,'COMMAND_TIMEOUT',fdm.base.COMMAND_TIMEOUT)
        for args in (['history','--show',self.key],['app','rollback',self.key,'--dry-run']):
            with patch.object(sys,'argv',['fdm','--root',str(self.root),*args]),patch('fdm.Manager',return_value=self.m), \
                 patch('fdm.operation_lock',return_value=contextlib.nullcontext()),contextlib.redirect_stdout(io.StringIO()):
                fdm.main()
        self.assertFalse((self.root/'pending.json').exists())
        self.m.dc.assert_not_called()
