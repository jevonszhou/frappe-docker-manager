from contextlib import nullcontext
import unittest,tempfile,pathlib,os
from fdm import valid,write,digest
class Tests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(valid('frappe.local',r'[a-z.]+'),'frappe.local')
        with self.assertRaises(ValueError): valid('../x',r'[a-z.]+')
    def test_write(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/'state.json'; write(p,'abc')
            if os.name=='posix':
                self.assertEqual(p.stat().st_mode & 0o777,0o600)
            self.assertEqual(digest(p),'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad')

class ReleaseTests(unittest.TestCase):
    def test_crm(self):
        from fdm import CAT
        self.assertNotEqual(CAT['crm'][1], 'v16.10.0')
    def test_dependencies(self):
        from fdm import dependency_order
        self.assertEqual(dependency_order(['helpdesk','telephony','hrms']), ['telephony','helpdesk','erpnext','hrms'])
    def test_tag(self):
        from fdm import resolve_ref
        from unittest.mock import patch
        with patch('fdm_lib.apps.run',return_value='abc\trefs/tags/v16.10.0\n'):
            self.assertEqual(resolve_ref('url','v16.10.0'),'refs/tags/v16.10.0')

    def test_explicit_ref(self):
        from fdm import choose_ref
        self.assertEqual(choose_ref('crm','v16.10.0'),'v16.10.0')
    def test_missing_ref_noninteractive(self):
        from fdm import choose_ref
        from unittest.mock import patch
        with patch('fdm.sys.stdin.isatty',return_value=False):
            with self.assertRaises(ValueError): choose_ref('crm')

class RequirementsTests(unittest.TestCase):
    def test_bench_532(self):
        from fdm import requirements_args
        self.assertEqual(requirements_args('Usage: bench setup requirements [OPTIONS] [APPS]...\nOptions:\n  --node', 'crm'), ('setup','requirements','crm'))
    def test_legacy(self):
        from fdm import requirements_args
        self.assertEqual(requirements_args('Options:\n  --app TEXT', 'hrms'), ('setup','requirements','--app','hrms'))
    def test_fail_closed(self):
        from fdm import requirements_args
        with self.assertRaises(ValueError): requirements_args('Options:\n  --apple TEXT','crm')

class TimeoutTests(unittest.TestCase):
    def test_timeout_validation(self):
        import argparse
        from fdm import lock_timeout
        for x in ('-1','nan','inf','3601'):
            with self.assertRaises(argparse.ArgumentTypeError): lock_timeout(x)

@unittest.skipUnless(os.name=='posix','requires flock')
class LockTests(unittest.TestCase):
    def test_exclusive_conflict_and_release(self):
        from fdm import operation_lock, LockTimeout
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d)
            with operation_lock(root,0):
                with self.assertRaises(LockTimeout):
                    with operation_lock(root,0): self.fail('unexpected lock')
            with operation_lock(root,0): pass
    def test_shared_readers(self):
        from fdm import operation_lock, LockTimeout
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d)
            with operation_lock(root,0,shared=True):
                with operation_lock(root,0,shared=True): pass
                with self.assertRaises(LockTimeout):
                    with operation_lock(root,0): pass
    def test_release_on_exception(self):
        from fdm import operation_lock
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d)
            with self.assertRaises(RuntimeError):
                with operation_lock(root,0): raise RuntimeError('test')
            with operation_lock(root,0): pass
    def test_wait_for_other_process(self):
        import subprocess,sys
        from fdm import operation_lock
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d)
            proc=subprocess.Popen([sys.executable,'-c','import fcntl,sys,time; f=open(sys.argv[1],"a"); fcntl.flock(f,fcntl.LOCK_EX); print("ready",flush=True); time.sleep(.5)',str(root/'.lock')],stdout=subprocess.PIPE,text=True)
            try:
                self.assertEqual(proc.stdout.readline().strip(),'ready')
                with operation_lock(root,3): pass
            finally:
                proc.wait(timeout=5); proc.stdout.close()

class DependencyMetadataTests(unittest.TestCase):
    def test_metadata(self):
        from fdm import declared_dependencies
        self.assertEqual(declared_dependencies('[tool.bench.frappe-dependencies]\nfrappe=">=16,<17"\n', 'required_apps = ["frappe/payments"]'), {'frappe':'>=16,<17','payments':''})
    def test_dynamic_hooks_rejected(self):
        from fdm import declared_dependencies
        with self.assertRaises(ValueError): declared_dependencies('', 'required_apps = get_apps()')
    def test_recursive_plan_existing_lms(self):
        from fdm import Manager
        from unittest.mock import patch
        m=Manager(pathlib.Path('/tmp/nonexistent-fdm-test'))
        with patch.object(m,'bench',return_value='frappe 16.68.0\nlms 2.0.0'), patch.object(m,'local_metadata',side_effect=lambda n: {'payments':''} if n=='lms' else {}), patch('fdm_lib.apps.stable_tags',return_value=['chosen']), patch('fdm_lib.apps.resolve_ref',return_value='refs/heads/chosen'), patch('fdm_lib.apps.remote_metadata',return_value=('abc',{'frappe':''},'1.0')):
            order,selected,pins=m.dependency_plan(['lms'],['lms','frappe'],{'frappe'}, {},None,'install',{})
            self.assertEqual(order,['frappe','payments','lms']); self.assertEqual(selected,{'payments':'chosen'}); self.assertEqual(pins,{'payments':'abc'})
    def test_cycle(self):
        from fdm import Manager
        from unittest.mock import patch
        m=Manager(pathlib.Path('/tmp/nonexistent-fdm-test'))
        with patch.object(m,'bench',return_value=''), patch.object(m,'local_metadata',side_effect=lambda n: {'lms':''} if n=='payments' else {'payments':''}):
            with self.assertRaisesRegex(ValueError,'循环依赖'): m.dependency_plan(['lms'],['lms','payments'],set(),{},None,'install',{})

class AutomaticReleaseTests(unittest.TestCase):
    def test_numeric_stable_order(self):
        from unittest.mock import patch
        from fdm import stable_tags
        with patch('fdm_lib.apps.run',return_value='a refs/tags/v2.9.0\nb refs/tags/v2.10.0\nc refs/tags/v3.0.0-rc.1\nd refs/tags/v1.0.0\n'):
            self.assertEqual(stable_tags('url'),['v2.10.0','v2.9.0','v1.0.0'])
    def test_backtrack_framework_and_dependency(self):
        from unittest.mock import patch
        from fdm import Manager
        import subprocess
        from packaging.specifiers import SpecifierSet
        m=Manager(pathlib.Path('/tmp/fdm-test'))
        def meta(url,ref,n):
            tag=ref.split('/')[-1]
            if n=='lms': return tag,{'frappe':'>=17' if tag=='v3.0.0' else '>=16,<17','payments':'<2'},tag[1:]
            return tag,{'frappe':'>=16,<17'},tag[1:]
        def execute(*args,**kwargs):
            if args[-2] not in SpecifierSet(args[-1]): raise subprocess.CalledProcessError(1,args)
        with patch.object(m,'bench',return_value='frappe 16.68.0'),patch.object(m,'local_metadata',return_value={}),patch.object(m,'exec',side_effect=execute),patch('fdm_lib.apps.stable_tags',side_effect=lambda url:['v3.0.0','v2.0.0'] if url.endswith('/lms') else ['v2.0.0','v1.0.0']),patch('fdm_lib.apps.resolve_ref',side_effect=lambda u,t:'refs/tags/'+t),patch('fdm_lib.apps.remote_metadata',side_effect=meta):
            order,selected,pins=m.dependency_plan(['lms'],['frappe'],{'frappe'},{},None,'install',{})
            self.assertEqual(order,['frappe','payments','lms']); self.assertEqual(selected,{'lms':'v2.0.0','payments':'v1.0.0'})
    def test_no_stable_tags(self):
        from unittest.mock import patch
        from fdm import Manager
        m=Manager(pathlib.Path('/tmp/fdm-test'))
        with patch.object(m,'bench',return_value=''),patch('fdm_lib.apps.stable_tags',return_value=[]):
            with self.assertRaisesRegex(ValueError,'无可确认兼容'): m.dependency_plan(['lms'],[],set(),{},None,'install',{})

class SiteSelectionTests(unittest.TestCase):
    def manager(self):
        from fdm import Manager
        m=Manager(pathlib.Path('/tmp/nonexistent-fdm-test')); m.c={'site':'frappe.local','apps':['hrms'],'mode':'official'}; return m
    def test_single_site_no_input(self):
        from unittest.mock import patch
        m=self.manager()
        with patch.object(m,'exec',return_value='frappe.local\n'),patch('builtins.input',side_effect=AssertionError('unexpected prompt')):
            self.assertEqual(m.app_site(),'frappe.local')
    def test_missing_multiple_mismatch(self):
        from unittest.mock import patch
        m=self.manager()
        for raw in ('','other.local\n','frappe.local\nother.local\n'):
            with self.subTest(raw=raw),patch.object(m,'exec',return_value=raw),patch.object(m,'backup') as backup:
                with self.assertRaises(ValueError): m.image_app('install',['hrms'])
                backup.assert_not_called()
    def test_image_install_no_input(self):
        from unittest.mock import patch
        m=self.manager()
        with patch.object(m,'exec',return_value='frappe.local\n'),patch.object(m,'maintenance',return_value=nullcontext()),patch.object(m,'operation_record'),patch.object(m,'site') as site,patch('builtins.input',side_effect=AssertionError):
            m.image_app('install',['hrms']); site.assert_called_once_with('install-app','hrms')
    def test_uninstall_yes_no(self):
        from unittest.mock import patch
        m=self.manager()
        with patch.object(m,'exec',return_value='frappe.local\n'),patch.object(m,'backup') as backup,patch.object(m,'site') as site,patch('fdm.sys.stdin.isatty',return_value=True),patch('builtins.input',return_value='n'):
            with self.assertRaises(ValueError): m.image_app('uninstall',['hrms'])
            backup.assert_not_called(); site.assert_not_called()
        with patch.object(m,'exec',return_value='frappe.local\n'),patch.object(m,'maintenance',return_value=nullcontext()),patch.object(m,'operation_record'),patch.object(m,'site') as site,patch('fdm.sys.stdin.isatty',return_value=True),patch('builtins.input',return_value='y'):
            m.image_app('uninstall',['hrms']); site.assert_called_once_with('uninstall-app','hrms','--yes')

class RegistryTests(unittest.TestCase):
    def test_education_plan(self):
        from fdm import Manager, CAT, declared_dependencies
        from unittest.mock import patch
        from packaging.specifiers import SpecifierSet
        m=Manager(pathlib.Path('/tmp/nonexistent-fdm-test'))
        deps=declared_dependencies('[tool.bench.frappe-dependencies]\nfrappe=">=16.0.0,<17.0.0"','required_apps=["erpnext"]')
        self.assertIn('16.68.0',SpecifierSet(deps['frappe']))
        self.assertEqual(CAT['education'][0],'https://github.com/frappe/education')
        with patch.object(m,'bench',return_value='frappe 16.68.0\nerpnext 16.64.0'),patch.object(m,'local_metadata',return_value={}),patch.object(m,'exec'),patch('fdm_lib.apps.stable_tags',return_value=['v16.1.0']),patch('fdm_lib.apps.resolve_ref',return_value='refs/tags/v16.1.0'),patch('fdm_lib.apps.remote_metadata',return_value=('abc',deps,'16.1.0')):
            order,selected,_=m.dependency_plan(['education'],['frappe','erpnext'],{'frappe','erpnext'},{},None,'install',{})
            self.assertEqual(order,['frappe','erpnext','education']); self.assertEqual(selected,{'education':'v16.1.0'})
    def test_registry_roundtrip(self):
        from fdm import registry_command,load_registry,CAT
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d)
            try:
                with patch('fdm_lib.apps.run'):
                    registry_command(root,'add','my_app','https://github.com/example/my_app')
                load_registry(root); self.assertIn('my_app',CAT)
                registry_command(root,'remove','my_app'); load_registry(root); self.assertNotIn('my_app',CAT)
            finally: load_registry(root)
    def test_registry_rejects_unsafe(self):
        from fdm import registry_url,registry_command
        for url in ('ext::evil','https://github.com/user/repo?x=1','https://user@github.com/a/b'):
            with self.assertRaises(ValueError): registry_url(url)
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError): registry_command(pathlib.Path(d),'add','education','https://github.com/a/b')

class OnlineSourceTests(unittest.TestCase):
    def test_search_filters_and_orders(self):
        import io,json
        from unittest.mock import patch
        from fdm import online_search
        items=[dict(name='demo',html_url='https://github.com/'+owner+'/demo',fork=fork) for owner,fork in [('other',False),('frappe',False),('forker',True)]]
        with patch('urllib.request.urlopen',return_value=io.BytesIO(json.dumps({'items':items}).encode())):
            self.assertEqual(online_search('demo'),['https://github.com/frappe/demo','https://github.com/other/demo'])
    def test_url_and_ref(self):
        from fdm import normalize_install_sources
        from unittest.mock import patch
        with patch('fdm_lib.apps.register_source') as reg:
            self.assertEqual(normalize_install_sources(pathlib.Path('/tmp'),['https://github.com/example/my-app.git@v1.2.3']),['my_app@v1.2.3'])
            reg.assert_called_once_with(pathlib.Path('/tmp'),'my_app','https://github.com/example/my-app')
    def test_conflict(self):
        from fdm import register_source
        with self.assertRaises(ValueError): register_source(pathlib.Path('/tmp'),'education','https://github.com/other/education')
    def test_discovery_requires_confirmation(self):
        from fdm import discover_repo
        from unittest.mock import patch
        with patch('fdm_lib.apps.online_search',return_value=['https://github.com/other/demo']),patch('fdm.sys.stdin.isatty',return_value=False),patch('fdm_lib.apps.register_source') as reg:
            with self.assertRaises(ValueError): discover_repo(pathlib.Path('/tmp'),'demo')
            reg.assert_not_called()
    def test_discovery_selected(self):
        from fdm import discover_repo
        from unittest.mock import patch
        with patch('fdm_lib.apps.online_search',return_value=['https://github.com/other/demo']),patch('fdm.sys.stdin.isatty',return_value=True),patch('builtins.input',return_value='1'),patch('fdm_lib.apps.register_source') as reg:
            discover_repo(pathlib.Path('/tmp'),'demo'); reg.assert_called_once_with(pathlib.Path('/tmp'),'demo','https://github.com/other/demo')

class ToolUpdateTests(unittest.TestCase):
    def test_version_order(self):
        from fdm import tool_version_key
        self.assertGreater(tool_version_key('0.2.11-alpha'),tool_version_key('0.2.9-alpha'))
        self.assertGreater(tool_version_key('0.2.11'),tool_version_key('0.2.11-alpha'))
    def test_static_version(self):
        from fdm import tool_version
        self.assertEqual(tool_version('VERSION="0.2.12-alpha"'),'0.2.12-alpha')
        with self.assertRaises(ValueError): tool_version('VERSION="bad"')
    @unittest.skipUnless(os.name=='posix','requires flock and sh')
    def test_local_git_update(self):
        import fdm, subprocess, os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d); upstream=home/'upstream'; upstream.mkdir()
            def git(*args): subprocess.run(['git','-C',str(upstream),*args],check=True,stdout=subprocess.DEVNULL)
            git('init','-b','main'); git('config','user.name','test'); git('config','user.email','test@example.com')
            (upstream/'fdm.py').write_text('VERSION="99.0.0-alpha"\n')
            (upstream/'install.sh').write_text('printf installed > "$HOME/marker"\n')
            git('add','.'); git('commit','-m','test')
            with patch.object(fdm,'TOOL_REPO',str(upstream)),patch.dict(os.environ,{'HOME':d}):
                fdm.self_update(check=True); self.assertFalse((home/'marker').exists())
                fdm.self_update(yes=True); self.assertEqual((home/'marker').read_text(),'installed')
                (home/'.local/share/fdm/source/fdm.py').write_text('dirty')
                with self.assertRaises(ValueError): fdm.self_update(check=True)

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        from fdm import Manager
        from unittest.mock import Mock
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.m=Manager(pathlib.Path(self.tmp.name)); self.m.c={'site':'frappe.local'}
        self.m.installed_apps=Mock(return_value=['frappe'])
        self.m.revisions=Mock(return_value={'frappe':'abc','new':'xyz'})
        self.m.exec=Mock(); self.m.site=Mock(); self.m.dc=Mock()
        self.r=dict(site='frappe.local',action='install',site_changed=False,status='failed',installed_before=['frappe'],revisions_before={'frappe':'abc'},running_before=['frontend'],maintenance_before=False)
    def test_recover(self):
        self.m.recover_pre_site(self.r)
        self.assertEqual(self.r['status'],'recovered')
        self.m.dc.assert_any_call('start','frontend')
        self.m.site.assert_any_call('set-maintenance-mode','off')
    def test_database_boundary(self):
        self.r['site_changed']=True
        with self.assertRaises(ValueError): self.m.recover_pre_site(self.r)
        self.m.dc.assert_not_called()
    def test_changed_revision(self):
        self.m.revisions.return_value={'frappe':'different'}
        with self.assertRaises(ValueError): self.m.recover_pre_site(self.r)
        self.m.dc.assert_not_called()
    def test_dependency_failure(self):
        self.m.exec.side_effect=RuntimeError('dependency')
        with self.assertRaises(RuntimeError): self.m.recover_pre_site(self.r)
        self.m.dc.assert_not_called()
    def test_prior_maintenance(self):
        self.r['maintenance_before']=True
        self.m.recover_pre_site(self.r)
        self.assertNotIn(('set-maintenance-mode','off'),[c.args for c in self.m.site.call_args_list])
