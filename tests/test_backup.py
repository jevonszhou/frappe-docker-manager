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
        m=Manager(self.root); m.c=dict(site='frappe.local',image='frappe/erpnext',tag='v16.64.0',mode='official'); m.dc=Mock(); m.site=Mock(); m.backup=Mock(); m.restore(self.root,True); m.dc.assert_not_called(); m.site.assert_not_called(); m.backup.assert_not_called()
    def test_preflight_no_mutation(self):
        (self.root/self.roles['public_files']).unlink(); self.manifest(); m=Manager(self.root); m.dc=Mock(); m.site=Mock()
        with self.assertRaises(ValueError): m.restore(self.root)
        m.dc.assert_not_called(); m.site.assert_not_called()
