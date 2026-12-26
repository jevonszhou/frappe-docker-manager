import argparse
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import fdm
from fdm_lib import console, operations, group, vault
from fdm_lib.base import write
from fdm_lib.runtime import audit


class Platform(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)

    def test_permissions(self):
        for role in ('viewer','operator'):
            for action in ('stop','migrate','restart'):
                with self.assertRaises(PermissionError): console.command(role,action,'a.test')
        with self.assertRaises(PermissionError): console.command('viewer','backup','a.test')
        self.assertEqual(console.command('operator','backup','a.test'),['--site','a.test','backup','run'])

    def test_arguments(self):
        for action,value in [('update','--all'),('backup','../a'),('upgrade','main'),('start','x')]:
            with self.assertRaises(ValueError): console.command('admin',action,value)
        self.assertEqual(console.command('operator','group','v16.64.1'),['ops','upgrade','v16.64.1'])

    def test_console(self):
        queue=console.Queue(self.root/'queue.db')
        self.addCleanup(queue.worker.shutdown)
        token='a'*43
        server=console.ThreadingHTTPServer(('127.0.0.1',0),console.BaseHTTPRequestHandler)
        self.addCleanup(server.server_close)
        server.RequestHandlerClass=console.handler({'reader':dict(role='viewer',token=token)},queue,{'local':'test'},server.server_port)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        def request(path,body=None,auth=True,origin=None):
            c=http.client.HTTPConnection(*server.server_address,timeout=4)
            headers={'Content-Type':'application/json'}
            if auth: headers['Authorization']='Bearer '+token
            if origin: headers['Origin']=origin
            c.request('POST' if body else 'GET',path,json.dumps(body) if body else None,headers)
            r=c.getresponse()
            data=r.read()
            c.close()
            return r.status,data
        self.assertEqual(request('/api/status',auth=False)[0],401)
        self.assertEqual(request('/api/status',origin='https://other.test')[0],403)
        self.assertNotIn(token.encode(),request('/')[1])
        self.assertNotIn(b'"stop"',request('/api/status')[1])
        self.assertEqual(request('/api/jobs',dict(action='stop',instance='local'))[0],403)
        with patch.object(console,'invoke',return_value=Mock(returncode=0,stdout='{"ok":true}')):
            self.assertEqual(request('/api/jobs',dict(action='report',instance='local'))[0],202)
            queue.worker.shutdown()
        self.assertEqual(queue.list()[0]['status'],'done')
        self.assertEqual(queue.list()[0]['actor'],'reader')

    def test_confirm(self):
        q=console.Queue(self.root/'queue.db')
        self.addCleanup(q.worker.shutdown)
        with self.assertRaises(ValueError): q.enqueue('alice','admin',{'a':'root'},dict(action='restart',instance='a'))

    def test_recovery(self):
        db=self.root/'queue'
        q=console.Queue(db)
        with console.closing(console.sqlite3.connect(db)) as conn, conn:
            conn.execute("insert into jobs(id,status) values('test','running')")
        q.worker.shutdown()
        q=console.Queue(db)
        self.assertEqual(q.list()[0]['status'],'interrupted')
        q.worker.shutdown()

    def test_monitor_transition(self):
        opts=argparse.Namespace(ops='monitor',config=None,interval=1,count=5)
        with patch.object(console,'private',return_value='{}'), patch.object(console,'alert') as notify, \
                patch.object(console,'invoke',side_effect=[Mock(returncode=n) for n in (0,1,1,0,0)]),patch('time.sleep'):
            self.assertEqual(console.watch(self.root,opts),1)
            self.assertEqual(notify.call_count,2)

    def test_cleanup(self):
        (self.root/'events.jsonl').write_bytes(b'x'*(8*1024*1024))
        audit(self.root,dict(status='done'))
        old=self.root/'events.jsonl.1'
        os.utime(old,(0,0))
        self.assertEqual(operations.cleanup(self.root,3,False)['expired_logs'],[old.name])
        operations.cleanup(self.root,3,True)
        self.assertFalse(old.exists())
        self.assertTrue((self.root/'events.jsonl').is_file())

    def test_report(self):
        data=operations.report(fdm.Manager(self.root))
        self.assertNotIn('password',json.dumps(data))
        self.assertGreater(data['free_bytes'],0)

    def test_proxy(self):
        m=Mock(primary_site='a.test',c={'port':8000})
        m.site_names.return_value=['a.test']
        self.assertIn('https://a.test',operations.proxy(m,'a.test'))
        with self.assertRaises(ValueError): operations.proxy(m,'b.test')

    @unittest.skipUnless(os.name=='posix','POSIX file modes')
    def test_plan(self):
        cfg=self.root/'deploy.json'
        key=self.root/'pass'
        write(key,'secret-value-0123')
        write(self.root/'admin','other-secret-4567')
        write(cfg,json.dumps(dict(site='a.test',port=8000,project='test',apps=[],tag='v16.64.0',db_file='pass',admin_file='admin')))
        self.assertEqual(operations.plan_for(cfg)['site'],'a.test')
        key.chmod(0o644)
        with self.assertRaises(ValueError): operations.plan_for(cfg)

    def test_journal_preserves_scope(self):
        m=fdm.Manager(self.root)
        m.primary_site='a.test'
        m.c={'site':'a.test'}
        with self.assertRaises(RuntimeError):
            group.each(m,['a.test','b.test'],lambda n: (_ for _ in ()).throw(RuntimeError()) if n=='b.test' else n)
        self.assertEqual(m.c['site'],'a.test')

    def test_resume_requires_stopped_workers(self):
        m=Mock(c={'site':'a.test'})
        m.dc.return_value='running'
        with self.assertRaises(ValueError): group.pause(m,['a.test'],True)
        m.exec.assert_not_called()

    def test_resume_skips_done(self):
        m=Mock(primary_site='a.test')
        names=['a.test','b.test']
        m.site_names.return_value=names
        m.installed_apps.return_value=['frappe']
        rec=dict(id='1',names=names,apps={n:['frappe'] for n in names},flags={n:{} for n in names},done=[names[0]])
        group.finish(m,rec)
        self.assertEqual([c.args for c in m.site.call_args_list],[('migrate',),('clear-cache',)])

    def test_no_bind(self):
        m=Mock()
        m.dc.return_value=json.dumps({'services':{'db':{'volumes':[{'type':'bind'}]}}})
        with self.assertRaises(ValueError): vault.mounted(m)

    def test_drill_no_overwrite(self):
        with self.assertRaises(ValueError): vault.restore(Mock(),argparse.Namespace(destination=self.root))

    def test_snapshot_without_password(self):
        with patch.dict(os.environ,{},clear=True):
            with self.assertRaises(ValueError): vault.restic('snapshots')

    def test_secrets_absent_from_host_args(self):
        m=fdm.Manager(self.root)
        m.dc=Mock()
        m.bench('new-site','a.test','--admin-password','sensitive')
        self.assertNotIn('sensitive',repr(m.dc.call_args.args))

    def test_stable_channel(self):
        p=subprocess.run([sys.executable,'fdm.py','check-update','--help'],text=True,capture_output=True)
        self.assertIn('--channel',p.stdout)
