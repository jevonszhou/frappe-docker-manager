import unittest,tempfile,json,gzip,tarfile,io
from pathlib import Path
from unittest.mock import Mock
from fdm import BACKUP_SUFFIXES,select_backup,verify_backup,digest,Manager
class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup); self.root=Path(self.tmp.name)
        self.batch='20261223_214217-frappe_local'; self.roles={k:self.batch+v for k,v in BACKUP_SUFFIXES.items()}
        for k,n in self.roles.items():
            p=self.root/n
            if k=='database': p.write_bytes(gzip.compress(b'SELECT 1;'))
            elif k=='site_config': p.write_text('{}')
            else:
                with tarfile.open(p,'w') as t:
                    data=k.encode(); info=tarfile.TarInfo('files/test.txt'); info.size=len(data); t.addfile(info,io.BytesIO(data))
        (self.root/'site_config.json').write_text('{}'); self.manifest()
    def manifest(self,v2=False):
        files={p.name:digest(p) for p in self.root.iterdir() if p.name!='manifest.json'}
        m=dict(site='frappe.local',image='frappe/erpnext:v16.64.0',files=files)
        if v2: m.update(schema_version=2,backup_id=self.batch,artifacts={k:dict(file=n,sha256=files[n]) for k,n in self.roles.items()})
        (self.root/'manifest.json').write_text(json.dumps(m))
    def test_distinct(self): self.assertEqual(verify_backup(self.root)[2],self.roles)
    def test_v2(self): self.manifest(True); self.assertEqual(verify_backup(self.root)[2],self.roles)
    def test_missing_public(self):
        (self.root/self.roles['public_files']).unlink(); self.manifest()
        with self.assertRaises(ValueError): verify_backup(self.root)
    def test_missing_private(self):
        (self.root/self.roles['private_files']).unlink(); self.manifest()
        with self.assertRaises(ValueError): verify_backup(self.root)
    def test_missing_db(self):
        (self.root/self.roles['database']).unlink(); self.manifest()
        with self.assertRaises(ValueError): verify_backup(self.root)
    def test_cross_batch(self):
        p=self.root/self.roles['public_files']; p.rename(self.root/('20261224_214217-frappe_local-files.tar')); self.manifest()
        with self.assertRaises(ValueError): verify_backup(self.root)
    def test_unlisted(self):
        (self.root/'20261224_214217-frappe_local-files.tar').touch(); self.assertEqual(verify_backup(self.root)[1],self.batch)
    def test_hash(self):
        (self.root/self.roles['public_files']).write_bytes(b'bad')
        with self.assertRaises(ValueError): verify_backup(self.root)
    def test_bad_tar(self):
        (self.root/self.roles['public_files']).write_bytes(b'bad'); self.manifest()
        with self.assertRaises(ValueError): verify_backup(self.root)
    def test_bad_gzip(self):
        (self.root/self.roles['database']).write_bytes(b'bad'); self.manifest()
        with self.assertRaises(ValueError): verify_backup(self.root)
    def test_dry_run(self):
        m=Manager(self.root); m.c=dict(site='frappe.local',image='frappe/erpnext',tag='v16.64.0',mode='official'); m.dc=Mock(); m.site=Mock(); m.backup=Mock(); m.exec=Mock(side_effect=['frappe.local','{}']); m.restore(self.root,True); m.dc.assert_not_called(); m.site.assert_not_called(); m.backup.assert_not_called()
    def test_preflight_no_mutation(self):
        (self.root/self.roles['public_files']).unlink(); self.manifest(); m=Manager(self.root); m.dc=Mock(); m.site=Mock()
        with self.assertRaises(ValueError): m.restore(self.root)
        m.dc.assert_not_called(); m.site.assert_not_called()
    def manager(self):
        m=Manager(self.root)
        m.c=dict(site='frappe.local',image='frappe/erpnext',tag='v16.64.0',mode='official',db_password='never-log-this')
        m.app_site=Mock()
        m.exec=Mock(return_value='{}')
        m.dc=Mock(return_value='backend frontend')
        m.health=Mock(return_value=[])
        m.site=Mock()
        m.backup=Mock(return_value=self.root/'checkpoint')
        return m

    def test_key_mismatch_before_prompt(self):
        for preview in (True,False):
            m=self.manager()
            m.exec.return_value='{"encryption_key":"different"}'
            with self.assertRaisesRegex(ValueError,'密钥'): m.restore(self.root,preview)
            m.site.assert_not_called()
            m.dc.assert_not_called()
            m.backup.assert_not_called()

    def test_inconsistent_config_copies(self):
        m=self.manager()
        (self.root/'site_config.json').write_text('{"encryption_key":"x"}')
        self.manifest(True)
        with self.assertRaisesRegex(ValueError,'密钥'): m.restore(self.root,True)

    def test_key_changed_after_prompt(self):
        from unittest.mock import patch
        m=self.manager()
        m.exec.side_effect=['{}','{"encryption_key":"new"}']
        with patch('builtins.input',return_value='frappe.local'), self.assertRaisesRegex(ValueError,'密钥'):
            m.restore(self.root)
        m.site.assert_not_called()

    def test_restore_success(self):
        from unittest.mock import patch,call
        m=self.manager()
        with patch('builtins.input',return_value='frappe.local'): m.restore(self.root)
        args=next(c.args for c in m.site.call_args_list if c.args[0]=='restore')
        for opt,key in [('--with-public-files','public_files'),('--with-private-files','private_files')]:
            self.assertEqual(Path(args[args.index(opt)+1]).name,self.roles[key])
        self.assertIn(call('start','frontend'),m.dc.call_args_list)
        self.assertEqual(m.site.call_args_list[-1],call('set-maintenance-mode','off'))
        self.assertEqual(json.loads((self.root/'operation.json').read_text())['status'],'completed')

    def test_restore_failure_points(self):
        from unittest.mock import patch,call
        for phase in ('copy','restore','migrate'):
            m=self.manager()
            def simulate(*args,**kwargs):
                if args[0]==phase or (phase=='copy' and 'stdin' in kwargs): raise RuntimeError('never-log-this')
                return 'frontend backend'
            m.dc.side_effect=m.site.side_effect=simulate
            with patch('builtins.input',return_value='frappe.local'),self.assertRaises(RuntimeError): m.restore(self.root)
            raw=(self.root/'operation.json').read_text()
            self.assertNotIn('never-log-this',raw)
            record=json.loads(raw)
            self.assertEqual(record['failed_phase'],phase)
            self.assertEqual(record['site_changed'],phase!='copy')
            self.assertEqual(record['backup'],str(self.root/'checkpoint'))
            self.assertEqual(call('start','frontend') in m.dc.call_args_list,phase=='copy')
            self.assertEqual(call('set-maintenance-mode','off') in m.site.call_args_list,phase=='copy')
