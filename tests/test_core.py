import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch, call

import fdm
from fdm_lib import core, config
from packaging.specifiers import SpecifierSet
import test_backup_management as fixture


def state():
    return dict(site='frappe.local', project='frappe', image='frappe/erpnext',
                mode='persistent', tag='v16.64.0', db_password='never-print',
                port=8000, apps=['erpnext','crm'])


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/'state.json'
        self.addCleanup(os.umask,os.umask(0o077))
        self.addCleanup(setattr,fdm.base,'COMMAND_TIMEOUT',fdm.base.COMMAND_TIMEOUT)

    def invoke(self,*args):
        with patch.object(sys,'argv',['fdm','--root',str(self.root),*args]), \
             patch('fdm.operation_lock',return_value=contextlib.nullcontext()):
            fdm.main()

    def test_preview_auto_migration_and_idempotence(self):
        raw=state()
        raw.update(http_port='8000',future_field=['preserve'])
        del raw['port']
        self.path.write_text(json.dumps(raw))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.invoke('config','migrate','--dry-run')
            with patch.object(fdm.Manager,'dc'):
                self.invoke('status')
                self.assertEqual(json.loads(self.path.read_text()),raw)
                self.invoke('start')
                self.invoke('start')
        self.assertNotIn('never-print',out.getvalue())
        saved=json.loads(self.path.read_text())
        self.assertEqual(saved['schema_version'],2)
        self.assertEqual(saved['future_field'],['preserve'])
        self.assertEqual(saved['port'],8000)
        originals=list((self.root/'config-backups').glob('*.json'))
        self.assertEqual(len(originals),1)
        self.assertEqual(json.loads(originals[0].read_text()),raw)
        self.assertFalse((self.root/'frappe.env').exists())

    def test_unknown_version_or_conflicting_alias(self):
        for bad in (dict(schema_version=3),dict(site_name='other'),dict(port=0),dict(persistent=False)):
            raw={**state(),**bad}
            self.path.write_text(json.dumps(raw))
            with self.assertRaises(ValueError): self.invoke('config','migrate')
            self.assertEqual(json.loads(self.path.read_text()),raw)

    def test_migration_backup_failure_leaves_state(self):
        self.path.write_text(json.dumps(state()))
        with patch('fdm_lib.config.write',side_effect=OSError('full')),self.assertRaises(OSError):
            config.migrate(fdm.Manager(self.root))
        self.assertEqual(json.loads(self.path.read_text()),state())

    def test_legacy_aliases(self):
        raw=state()
        raw.pop('mode')
        raw['persistent']=True
        raw['site_name']=raw.pop('site')
        self.assertEqual(config.normalize(raw),dict(state(),schema_version=2))


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixture.BackupManagement()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.m=m=self.fixture.m
        m.c=dict(state(),schema_version=2)
        m.save()
        m.persistent_config()
        m.health=Mock(return_value=[])
        m.installed_apps.return_value=['crm','erpnext','frappe']
        m.revisions.return_value={'crm':'abc','frappe':'image:v16','erpnext':'image:v16'}
        m.dc.side_effect=self.dc
        m.app_git=Mock(return_value='')
        self.old=dict(image='sha256:old',reference='frappe/erpnext:v16.64.0',bench='oldbench',sites='oldsites',
                      cli='5.30.0',versions=dict(frappe='16.66.0',erpnext='16.64.0',crm='16.9.0'))
        self.target=dict(frappe='16.68.0',erpnext='16.65.0',crm='16.9.0')
        self.plan=dict(old=self.old,target=self.target,cli='5.32.0',tag='v16.65.0',image='frappe/erpnext@sha256:target',
                       image_id='sha256:target',extras=['crm'],installed=m.installed_apps(),revisions=m.revisions())
        m.core_layout=Mock(return_value=self.old)
        self.pin=patch('fdm_lib.core.run',side_effect=self.run_cmd)
        self.run_mock=self.pin.start()
        self.addCleanup(self.pin.stop)
        self.calls=[]

    def dc(self,op,*args,**kw):
        if op=='ps': return 'backend frontend scheduler'
        if op=='cp' and isinstance(args[0],Path): return
        return self.fixture.compose(op,*args,**kw)

    def run_cmd(self,*args,**kw):
        if args[:3]==('docker','image','inspect'):
            if '--format' in args: return self.old['image']
            return json.dumps([dict(RepoDigests=[self.plan['image']],Id=self.plan['image_id'])])
        if args[1]=='run':
            if args[-1]=='--version': return '5.32.0'
            if args[-1]==core.PROBE:
                return json.dumps(dict(frappe=['16.68.0','',''],erpnext=['16.65.0','[tool.bench.frappe-dependencies]\nfrappe=">=16,<17"','']))
            if args[-1]=='--help': return '[APPS]...'
        return ''

    def last(self):
        return json.loads((self.m.root/'operation.json').read_text())

    def prepare(self):
        m=self.m
        m.core_plan=Mock(return_value=self.plan)
        m.stage_bench=Mock(return_value=('newbench','newsites'))
        m.clone_sites=Mock()
        m.start_core=Mock()
        self.confirm=patch('builtins.input',return_value='UPGRADE frappe.local v16.65.0')
        self.confirm.start()
        self.addCleanup(self.confirm.stop)

    def upgrade(self):
        self.m.core_upgrade('v16.65.0')

    def test_preview_no_write_or_pull(self):
        self.m.local_metadata=Mock(return_value={'frappe':'>=16'})
        self.m.core_upgrade('v16.65.0',True)
        self.assertFalse(any(c.args[1]=='pull' for c in self.run_mock.call_args_list))
        self.assertFalse((self.m.root/'operation.json').exists())
        self.m.dc.assert_not_called()

    def test_incompatible_constraints_downgrades_and_missing_apps(self):
        check=lambda v,s:v in SpecifierSet(s)
        for target,dep in ((self.target,{'frappe':'>=17'}),(self.target,{'missing':'*'}),
                           (dict(self.target,frappe='16.60.0'),{}),(dict(self.target,frappe='17.0.0'),{}),
                           (dict(self.target,erpnext='16.67.0'),{})):
            with self.assertRaises(ValueError):
                core.compatible(self.old['versions'],target,'v16.65.0',self.plan['installed'],{'crm':dep},check)

    def test_invalid_version_and_dirty_tree(self):
        for tag in ('latest','v17.0.0','v16.0'):
            with self.assertRaises(ValueError): self.m.core_plan(tag,True)
        self.m.app_git.return_value=' M yarn.lock'
        with self.assertRaisesRegex(ValueError,'修改'): self.m.core_plan('v16.65.0',True)

    def test_success_snapshot_and_workers(self):
        self.prepare()
        self.upgrade()
        record=self.last()
        self.assertEqual(record['status'],'completed')
        self.assertTrue(record['migration_completed'])
        self.assertNotIn('never-print',str(record))
        self.assertEqual(self.m.c['tag'],'v16.65.0')
        self.assertEqual(self.m.previous_core(record)[1]['tag'],'v16.64.0')
        override=json.loads((self.m.root/'persistent.json').read_text())
        self.assertEqual(override['volumes']['sites']['name'],'newsites')
        self.m.dc.assert_any_call('up','-d','--no-deps','frontend','scheduler')

    def test_build_error_does_not_enter_maintenance(self):
        self.prepare()
        self.m.stage_bench.side_effect=RuntimeError('build')
        with self.assertRaises(RuntimeError): self.upgrade()
        self.m.site.assert_not_called()
        self.assertFalse((self.m.root/'operation.json').exists())

    def test_clone_error_reopens_old_site(self):
        self.prepare()
        self.m.clone_sites.side_effect=RuntimeError('copy')
        with self.assertRaises(RuntimeError): self.upgrade()
        self.assertEqual(self.last()['status'],'recovered')
        self.m.start_core.assert_not_called()
        self.m.site.assert_any_call('set-maintenance-mode','off')

    def test_switch_failure_restores_config(self):
        self.prepare()
        before={n:(self.m.root/n).read_text() for n in core.CONFIG}
        self.m.start_core.side_effect=[RuntimeError('bad backend'),None]
        with self.assertRaises(RuntimeError): self.upgrade()
        self.assertEqual(self.last()['status'],'recovered')
        self.assertEqual(before,{n:(self.m.root/n).read_text() for n in core.CONFIG})
        self.assertNotIn(call('migrate'),self.m.site.call_args_list)

    def test_failed_revert_stays_closed(self):
        self.prepare()
        self.m.start_core.side_effect=RuntimeError('backend')
        with self.assertRaises(RuntimeError): self.upgrade()
        self.assertTrue(fdm.recovery_required(self.last()))
        self.assertNotIn(call('set-maintenance-mode','off'),self.m.site.call_args_list)

    def test_migration_failure_never_auto_reverts(self):
        self.prepare()
        def fail(*args,**kw):
            if args[0]=='migrate': raise RuntimeError('migration')
        self.m.site.side_effect=fail
        with self.assertRaises(RuntimeError): self.upgrade()
        record=self.last()
        self.assertTrue(fdm.recovery_required(record))
        self.assertTrue(record['site_changed'])
        self.m.start_core.assert_called_once()
        self.assertNotIn(call('set-maintenance-mode','off'),self.m.site.call_args_list)

    def test_rollback_guard_and_recovery(self):
        self.prepare()
        self.upgrade()
        record=self.last()
        self.m.core_layout.return_value=record['target_layout']
        self.m.restore_payload=Mock()
        self.m.core_rollback(record['id'],True)
        with self.assertRaisesRegex(ValueError,'restore-backup'): self.m.core_rollback(record['id'])
        self.m.restore_payload.assert_not_called()
        with patch('builtins.input',return_value='RESTORE frappe.local '+record['id']):
            self.m.core_rollback(record['id'],restore_backup=True)
        self.m.restore_payload.assert_called_once()
        self.assertEqual(self.last()['source_id'],record['id'])
        self.assertEqual(self.m.c['tag'],'v16.64.0')

    def test_corrupted_config_prevents_rollback(self):
        self.prepare()
        self.upgrade()
        key=self.last()['id']
        (self.m.root/'core-snapshots'/key/'state.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'快照'): self.m.core_rollback(key,True)

    def test_dependency_order_and_cycle(self):
        target=dict(self.target,telephony='1.0.0')
        deps={'crm':{'telephony':'*'},'telephony':{'frappe':'*'}}
        self.assertEqual(core.compatible(self.old['versions'],target,'v16.65.0',list(target),deps,None),
                         ['telephony','crm'])
        deps['telephony']={'crm':'*'}
        with self.assertRaisesRegex(ValueError,'循环'):
            core.compatible(self.old['versions'],target,'v16.65.0',list(target),deps,None)

    def test_core_guard(self):
        self.prepare()
        self.m.start_core.side_effect=RuntimeError('backend')
        with self.assertRaises(RuntimeError): self.upgrade()
        from argparse import Namespace
        with self.assertRaises(ValueError): fdm.guard_mutation(self.m.root,Namespace(cmd='start'))
        fdm.guard_mutation(self.m.root,Namespace(cmd='core',action='rollback'))

    def test_stage_pins_app_and_isolates_old_volumes(self):
        def result(*args,**kwargs):
            if args[-1]=='--help': return '[APPS]...'
            if args[-1]=='HEAD': return 'abc'
            if args[-1]=='version': return 'frappe 16.68.0\nerpnext 16.65.0\ncrm 16.9.0'
            return ''
        self.run_mock.side_effect=result
        bench,sites=self.m.stage_bench(self.plan,'42')
        self.m.clone_sites(self.plan,bench,sites)
        mounts=[v for c in self.run_mock.call_args_list for v in c.args if isinstance(v,str) and 'type=volume,src=old' in v]
        self.assertEqual(len(mounts),2)
        self.assertTrue(all(m.endswith(',readonly') for m in mounts))

    def test_official_assets_do_not_rebuild(self):
        plan=dict(self.plan,extras=[],target={'frappe':'16.68.0','erpnext':'16.64.1'})
        def result(*args,**kw):
            if args[-1]=='version': return 'frappe 16.68.0\nerpnext 16.64.1'
            if 'echo baked' in args[-1]: return 'baked\n'
            return ''
        self.run_mock.side_effect=result
        self.m.stage_bench(plan,'43')
        commands=[c.args for c in self.run_mock.call_args_list]
        self.assertTrue(any(cmd[-3:]==('-a','assets','sites/assets') for cmd in commands))
        self.assertFalse(any(cmd[-1]=='build' for cmd in commands))
