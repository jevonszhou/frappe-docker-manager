import os
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from fdm import Manager


class SafetyTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.m=m=Manager(self.root)
        m.c=dict(site='frappe.local',mode='persistent')
        m.exec=Mock(return_value='{}')
        m.dc=Mock(return_value='backend frontend scheduler')
        m.health=Mock(return_value=[])
        m.site=Mock(return_value='frappe\ncrm\n')
        m.backup=Mock(return_value=self.root/'checkpoint')

    def last(self):
        return json.loads((self.root/'operation.json').read_text())

    def test_preserve_mode_and_subset(self):
        m=self.m
        for initial in ('1',1,True,'0',0,False):
            m.exec.return_value=json.dumps(dict(maintenance_mode=initial))
            with m.maintenance(): pass
            self.assertEqual(m.site.call_args,call('set-maintenance-mode','on' if int(initial) else 'off'))
            m.dc.assert_any_call('start','frontend','scheduler')
            self.assertFalse(any(c.args[0]=='up' for c in m.dc.call_args_list))
        self.assertEqual(len(list((self.root/'operations').glob('*.json'))),6)

    def test_no_frontend_running(self):
        m=self.m
        m.dc.return_value='backend'
        with m.maintenance(): pass
        self.assertFalse(any(c.args[0] in ('start','up','stop') for c in m.dc.call_args_list))

    def test_backup_error(self):
        m=self.m
        m.backup.side_effect=RuntimeError()
        with self.assertRaises(RuntimeError), m.maintenance(): self.fail()
        m.dc.assert_any_call('start','frontend','scheduler')
        self.assertEqual(self.last()['failed_phase'],'backup')
        self.assertTrue(self.last()['services_restored'])

    def test_migrate_interrupt(self):
        with self.assertRaises(KeyboardInterrupt), self.m.maintenance(): raise KeyboardInterrupt()
        self.assertTrue(self.last()['manual_check'])
        self.assertNotIn(call('set-maintenance-mode','off'),self.m.site.call_args_list)

    def test_resume_failure(self):
        self.m.health.side_effect=RuntimeError('backend unavailable')
        with self.assertRaises(RuntimeError), self.m.maintenance(): pass
        self.assertEqual(self.last()['failed_phase'],'resume')
        self.m.site.assert_called_with('set-maintenance-mode','on')

    def test_multiple_sites(self):
        m=self.m
        for sites in ('frappe.local\nb.local','b.local',''):
            m.exec.return_value=sites
            with self.assertRaises(ValueError): m.dynamic('update',['crm'])
            with self.assertRaises(ValueError): m.update('v16.1.0')
        m.backup.assert_not_called()
        m.site.assert_not_called()

    def test_update_after_dependency_change_stays_closed(self):
        m=self.m
        record=dict(site='frappe.local',action='update',site_changed=False,environment_changed=True)
        with self.assertRaises(RuntimeError), m.maintenance(record):
            m.operation_record(record,phase='assets')
            raise RuntimeError()
        with self.assertRaises(ValueError): m.recover_pre_site(record)
        self.assertTrue(self.last()['manual_check'])
        self.assertNotIn(call('set-maintenance-mode','off'),m.site.call_args_list)

    def test_git_rollback_with_user_edits(self):
        m=self.m
        (self.root/'checkpoint').mkdir()
        (self.root/'checkpoint'/'manifest.json').write_text(json.dumps(dict(
            schema_version=3,kind='checkpoint',mode='persistent',id='checkpoint',site='frappe.local',image='test',files={})))
        (self.root/'checkpoint'/'installed-apps.json').write_text('["crm","frappe"]')
        repo=self.root/'apps'/'crm'
        repo.mkdir(parents=True)
        def git(*args):
            return subprocess.check_output(['git','-C',repo,*args],text=True).strip()
        git('init','-b','main')
        git('config','user.email','test@example.org')
        git('config','user.name','FDM test')
        f=repo/'file'
        f.write_text('old')
        git('add','file')
        git('commit','-m','old')
        old=git('rev-parse','HEAD')
        (self.root/'checkpoint'/'apps-lock.json').write_text(json.dumps({'crm':old}))
        f.write_text('new')
        git('commit','-am','new')
        new=git('rev-parse','HEAD')
        git('branch','next')
        git('checkout','-b','original',old)
        git('remote','add','upstream',str(repo))
        f.write_text('mine')
        (repo/'untracked').write_text('extra')
        def execute(*args,**kw):
            if args[0]=='git':
                if args[3]=='fetch' and os.name=='nt':
                    # The local fixture already contains both commits. Avoid Git Bash on Windows.
                    (repo/'.git/FETCH_HEAD').write_text(new+'\t\tlocal fixture\n')
                    return ''
                result=git(*args[3:])
                if args[3]=='checkout' and args[-1]==new: raise RuntimeError('simulated interrupt')
                return result
            return dict(ls='crm',cat='{}',sh='yes',uv='')[args[0]]
        m.exec.side_effect=execute
        m.app_site=Mock()
        m.revisions=Mock(side_effect=lambda:dict(crm=git('rev-parse','HEAD')))
        m.bench=Mock(return_value='[APPS]...')
        m.dependency_plan=Mock(return_value=(['crm'],{},dict(crm=new)))
        with patch('fdm_lib.apps.resolve_ref',return_value='refs/heads/next'),self.assertRaisesRegex(RuntimeError,'simulated'):
            m.dynamic('update',['crm'],'next','stash')
        self.assertEqual(git('branch','--show-current'),'original')
        self.assertEqual(git('rev-parse','HEAD'),old)
        self.assertEqual(f.read_text(),'mine')
        self.assertEqual((repo/'untracked').read_text(),'extra')
        self.assertTrue(git('stash','list'))
        self.assertEqual(self.last()['failed_phase'],'checkout')
        self.assertEqual(self.last()['status'],'recovered')
        m.dc.assert_any_call('start','frontend','scheduler')

    def test_image_update_recreates_only_running_services(self):
        m=self.m
        m.c.update(mode='official',image='frappe/erpnext',tag='v16.1.0')
        m.app_site=Mock()
        m.save=Mock()
        with patch('fdm_lib.deployment.run'):
            m.update('v16.2.0')
        m.dc.assert_any_call('up','-d','--no-deps','frontend','scheduler')
        self.assertFalse(any(c.args==('up','-d') for c in m.dc.call_args_list))
        self.assertEqual(self.last()['status'],'completed')

    def test_rollback_conflict(self):
        m=self.m
        record=dict(site='frappe.local',action='update',site_changed=False,environment_changed=False,
                    git_changes={'crm':dict(old='a',new='b',branch='main')})
        with self.assertRaises(RuntimeError),m.maintenance(record):
            m.operation_record(record,phase='checkout')
            m.exec.return_value=' M local'
            raise RuntimeError()
        self.assertEqual(self.last()['recovery_error'],'ValueError')
        self.assertTrue(self.last()['manual_check'])
        self.assertFalse(any('checkout' in c.args for c in m.exec.call_args_list))

    def test_failed_isolation_is_reported(self):
        m=self.m
        with self.assertRaises(RuntimeError),m.maintenance():
            m.site.side_effect=RuntimeError('not recorded')
            m.dc.side_effect=RuntimeError('not recorded')
            raise RuntimeError('primary')
        self.assertEqual(set(self.last()['isolation_errors']),{'maintenance','stop'})
        self.assertNotIn('not recorded',str(self.last()))
