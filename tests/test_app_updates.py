import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from packaging.specifiers import SpecifierSet
import fdm


class AppUpdates(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.m = m = fdm.Manager(self.root)
        m.c = dict(mode='persistent', site='frappe.local')
        m.bench = Mock(return_value='frappe 16.68.0\ncrm 16.9.0\nconsumer 1.0.0')
        m.local_metadata = Mock(side_effect=lambda n: {'crm': '<16.11'} if n=='consumer' else {})
        m.exec = Mock(side_effect=self.execute)
        m.site = Mock(return_value='frappe\ncrm\nconsumer')
        m.app_site = Mock()
        m.maintenance = Mock(side_effect=AssertionError('must stay read-only'))
        self.tags = ['v17.0.0','v16.11.0','v16.10.0','v16.9.0']
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch('fdm_lib.apps.stable_tags', return_value=self.tags))
        self.remote = stack.enter_context(patch('fdm_lib.apps.remote_metadata', side_effect=self.metadata))

    def execute(self, *args, **kwargs):
        if args[0]=='env/bin/python':
            if args[-2] not in SpecifierSet(args[-1]):
                raise subprocess.CalledProcessError(1,args)
            return ''
        if args[0]=='git':
            return {'remote':'https://github.com/example/crm' if len(args)>4 else 'origin',
                    'rev-parse':'old', 'status':' M yarn.lock'}[args[3]]
        return {'ls':'frappe crm consumer', 'sh':'yes'}[args[0]]

    def metadata(self, url, target, name):
        self.assertEqual(url, 'https://github.com/example/crm')
        version=target.split('/')[-1][1:]
        return 'commit-'+version, {'frappe':'>=17' if version.startswith('17') else '>=16'}, version

    def plan(self):
        plans = {'crm':('origin','latest')}
        result = self.m.dependency_plan(['crm'],['frappe','consumer','crm'],{'frappe','consumer','crm'},
                                        {},'latest','update',plans)
        return result, plans

    def test_current_framework_and_reverse_dependency(self):
        (order, selected, pins), plans = self.plan()
        self.assertEqual(order, ['frappe','crm'])
        self.assertEqual(selected,{'crm':'v16.10.0'})
        self.assertEqual(pins,{'crm':'commit-16.10.0'})
        self.assertEqual(plans['crm'], ('origin','refs/tags/v16.10.0'))

    def test_no_downgrade(self):
        self.tags[:] = ['v16.9.0','v16.8.0']
        (_, _, pins), _ = self.plan()
        self.assertFalse(pins)
        self.remote.assert_not_called()

    def test_mismatched_tag_rejected(self):
        self.remote.side_effect = None
        self.remote.return_value = ('bad', {}, '1.0.0')
        self.assertEqual(self.plan()[0][2],{})

    def test_unknown_current_version(self):
        self.m.bench.return_value='crm 16.9.0-dev'
        with self.assertRaisesRegex(ValueError,'--ref'):
            self.plan()

    def test_missing_installed_source(self):
        with self.assertRaisesRegex(ValueError,'缺少源码'):
            self.m.dependency_plan(['crm'],['crm'],{'crm','missing'},{},None,'install',{})

    def test_preview_cli_no_writes_or_prompts(self):
        import os
        self.addCleanup(os.umask,os.umask(0o077))
        self.addCleanup(setattr,fdm.base,'COMMAND_TIMEOUT',fdm.base.COMMAND_TIMEOUT)
        out=io.StringIO()
        with patch.object(sys,'argv',['fdm','--root',str(self.root),'app','update','crm','--dry-run']), \
             patch('fdm.Manager',return_value=self.m), patch('builtins.input',side_effect=AssertionError()), \
             patch('fdm.operation_lock',return_value=contextlib.nullcontext()), contextlib.redirect_stdout(out):
            fdm.main()
        self.assertIn('commit-16.10.0',out.getvalue())
        self.assertIn('yarn.lock',out.getvalue())
        self.assertEqual(list(self.root.iterdir()),[])
        self.m.maintenance.assert_not_called()
        self.m.site.assert_called_once_with('list-apps',capture=True)

    def test_same_head_skips_even_if_dirty(self):
        self.remote.side_effect=None
        self.remote.return_value=('old',{},'16.10.0')
        self.m.dynamic('update',['crm'],'latest')
        self.m.maintenance.assert_not_called()

    def test_preview_unknown_dependency_no_discovery(self):
        self.remote.side_effect=None
        self.remote.return_value=('new',{'unknown_app':''},'16.10.0')
        with patch('fdm_lib.apps.discover_repo',side_effect=AssertionError()):
            self.m.dynamic('update',['crm'],'latest',preview=True)

    def test_invalid_dependency_formats(self):
        for hooks in ('required_apps = 1','required_apps = [False]', 'required_apps += ["x"]'):
            with self.assertRaises(ValueError):
                fdm.declared_dependencies('',hooks)
        with self.assertRaises(ValueError):
            fdm.declared_dependencies('[tool.bench.frappe-dependencies]\nfrappe = 16','')

    def test_asset_scope(self):
        self.assertEqual(fdm.asset_scope(['crm/api.py','README.md']),'skip')
        for path in ('crm/hooks.py','crm/public/x.py','ui/package.json','yarn.lock',
                     'crm/translations/zh.csv','deleted.bundle.js','unrecognized'):
            self.assertEqual(fdm.asset_scope(['crm/api.py',path]),'app')

    def test_resource_link_and_override(self):
        for policy, link, expected in [('auto','ok','skip'),('auto','','app'),('app','ok','app')]:
            self.m.exec=Mock(side_effect=['crm/api.py\0',link])
            self.m.bench.reset_mock()
            record={}
            self.m.build_assets(record,'crm',policy,'old')
            self.assertEqual(record['asset_plan']['crm'], expected)
            if expected=='app':
                self.m.bench.assert_called_once_with('build','--app','crm')
            else:
                self.m.bench.assert_not_called()
            if policy=='app':
                self.m.exec.assert_not_called()

    def test_new_install_always_builds(self):
        self.m.build_assets({},'crm','auto')
        self.m.exec.assert_not_called()
        self.m.bench.assert_called_once_with('build','--app','crm')
