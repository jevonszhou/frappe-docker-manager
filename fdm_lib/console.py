"""Loopback console and automation API. Never evaluate user-supplied command lines."""
import concurrent.futures
from contextlib import closing
import hmac
import json
import os
from pathlib import Path
import secrets
import smtplib
import sqlite3
import ssl
import subprocess
import sys
import time
import urllib.request
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .base import valid, write
from .operations import inventory, private, emit
from .sites import site_name
from .runtime import operation_lock

ROLES=('viewer','operator','admin')
ACTIONS={'report':(0,'ops report'),'matrix':(0,'ops matrix'),'health':(0,'backup health'),
         'readiness':(0,'readiness'),'backups':(0,'backup list'),'verify':(0,'backup verify latest --deep'),
         'backup':(1,'backup run'),'start':(2,'start'),'stop':(2,'stop'),'restart':(2,'restart'),
         'upgrade':(1,'core upgrade --dry-run --tag'),'update':(1,'app update --dry-run --latest'),
         'select':(2,'site use'),'migrate':(2,'migrate'),'group':(1,'ops upgrade')}
SITE_ACTIONS=('select','backup','backups','verify','migrate','health')


def command(role,action,value):
    level,cmd=ACTIONS[action]
    if ROLES.index(role)<level: raise PermissionError()
    argv=cmd.split()
    if action in SITE_ACTIONS:
        name=site_name(value)
        if action=='select': argv.append(name)
        else: argv=['--site',name,*argv]
    elif action=='update': argv.append(valid(value,r'[a-z][a-z0-9_]*'))
    elif action in ('upgrade','group'): argv.append(valid(value,r'v16\.\d+\.\d+'))
    elif value: raise ValueError('unexpected parameter')
    return argv


def invoke(root,argv):
    # Works from both source checkout and the installed zipapp.
    return subprocess.run([sys.executable,str(Path(sys.argv[0]).resolve()),'--root',str(root),*argv],
        stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,
        errors='replace',env={**os.environ,'GIT_TERMINAL_PROMPT':'0'})


def alert(config,message):
    if not config: raise ValueError('未配置通知渠道')
    for kind,endpoint in config.items():
        if kind=='smtp':
            mail=EmailMessage()
            mail['Subject']='FDM readiness'
            mail['To']=endpoint['to']
            mail['From']=endpoint['from']
            mail.set_content(message)
            with smtplib.SMTP_SSL(endpoint['host'],int(endpoint.get('port',465)),timeout=15,
                                  context=ssl.create_default_context()) as server:
                server.login(endpoint['user'],endpoint['password'])
                server.send_message(mail)
        elif kind in ('webhook','wecom') and endpoint.startswith('https://'):
            payload={'msgtype':'text','text':{'content':message}} if kind=='wecom' else {'message':message}
            req=urllib.request.Request(endpoint,json.dumps(payload).encode(),{'Content-Type':'application/json'})
            with urllib.request.urlopen(req,timeout=15) as reply:
                if kind=='wecom' and json.load(reply).get('errcode')!=0: raise RuntimeError('企业微信投递失败')
        else: raise ValueError('通知配置异常')


def watch(root,a):
    if a.interval<1 or a.count<0: raise ValueError('间隔或次数无效')
    config=json.loads(private(a.config)) if a.ops=='monitor' else None
    last=None
    count=failures=0
    while not a.count or count<a.count:
        ok=invoke(root,['readiness']).returncode==0
        count+=1
        failures+=int(not ok)
        emit(dict(time=time.time(),iteration=count,ok=ok,failures=failures))
        if config is not None and ok!=last and (not ok or last is not None):
            try: alert(config,'FDM '+root.name+(' recovered' if ok else ' readiness failed'))
            except Exception:
                print('通知投递失败，将于下次检测重试',file=sys.stderr)
                failures+=1
            else: last=ok
        else: last=ok
        if not a.count or count<a.count: time.sleep(a.interval)
    return int(failures>0)


class Queue:
    def __init__(self,path):
        self.path=path
        self.worker=concurrent.futures.ThreadPoolExecutor(max_workers=1)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, ts REAL, actor TEXT, instance TEXT, action TEXT, value TEXT, status TEXT, output TEXT)')
            db.execute("UPDATE jobs SET status='interrupted' WHERE status IN ('running','queued')")

    def list(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory=sqlite3.Row
            return [dict(r) for r in db.execute('SELECT * FROM jobs ORDER BY ts DESC LIMIT 40')]

    def enqueue(self,actor,role,roots,body):
        action=body['action']
        value=body.get('value','')
        if not isinstance(value,str) or len(value)>253: raise ValueError()
        instance=body['instance']
        root=roots[instance]
        args=command(role,action,value)
        if action in ('start','stop','restart','migrate','select') and body.get('confirm')!=instance+'/'+action+'/'+value:
            raise ValueError('confirmation required')
        key=secrets.token_hex(12)
        with closing(sqlite3.connect(self.path)) as db, db:
            if db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]>=12:
                raise ValueError('queue full')
            db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)',(key,time.time(),actor,instance,action,value,'queued',''))
        self.worker.submit(self.process,key,root,args,action)
        return key

    def process(self,key,root,args,action):
        def update(status,output=''):
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute('UPDATE jobs SET status=?, output=? WHERE id=?',(status,output,key))
        update('running')
        try:
            result=invoke(root,args)
            if result.returncode:
                update('failed','请在主机运行 fdm doctor 并核对操作记录')
                return
            output=''
            if action in ('matrix','report','group'):
                output=json.dumps(json.loads(result.stdout),ensure_ascii=False,indent=2)
            elif action in ('backups','upgrade','update'):
                import re
                output='\n'.join(line for line in result.stdout.splitlines()
                    if re.fullmatch(r'[\w. ,:→>\-年月日]+',line) and not re.search('password|token|secret|key',line,re.I))
            update('done',output[:32000])
        except Exception: update('failed')


def handler(accounts,queue,roots,port):
    from .dashboard import PAGE
    host='127.0.0.1:'+str(port)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass

        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def send(self,status,data,page=False):
            body=data.encode() if page else json.dumps(data).encode()
            self.send_response(status)
            self.send_header('Content-Type',('text/html' if page else 'application/json')+'; charset=utf-8')
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('Content-Security-Policy',"default-src 'none'; connect-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
            self.send_header('Content-Length',str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.headers.get('Host')!=host or self.headers.get('Origin','http://'+host)!='http://'+host:
                return self.send(403,{})
            if self.path=='/' and self.command=='GET': return self.send(200,PAGE,True)
            auth=self.headers.get('Authorization','').encode()
            for actor,user in accounts.items():
                if hmac.compare_digest(auth,('Bearer '+user['token']).encode()): break
            else: return self.send(401,{})
            role=user['role']
            if self.command=='GET' and self.path=='/api/status':
                return self.send(200,dict(actor=actor,role=role,instances=list(roots),jobs=queue.list(),
                            actions=[n for n,(level,_) in ACTIONS.items() if ROLES.index(role)>=level]))
            if self.command=='POST' and self.path=='/api/jobs':
                try:
                    size=int(self.headers.get('Content-Length',0))
                    if not 0<size<=2048 or self.headers.get_content_type()!='application/json': raise ValueError()
                    key=queue.enqueue(actor,role,roots,json.loads(self.rfile.read(size)))
                    return self.send(202,dict(id=key))
                except PermissionError: return self.send(403,{})
                except (ValueError,TypeError,KeyError,AttributeError): return self.send(400,{})
            return self.send(404,{})
        do_POST=do_GET
    return Handler


def service(cls,root,a):
    if a.ops in ('monitor','soak'): return watch(root,a)
    if a.ops=='tokens':
        path=root/'console-users.json'
        with path.open('x') as out:
            json.dump({r:dict(role=r,token=secrets.token_urlsafe(32)) for r in ROLES},out,indent=2)
        print(path)
        return
    accounts=json.loads(private(a.config))
    if not accounts: raise ValueError('缺少账号')
    for actor,item in accounts.items():
        valid(actor,r'[A-Za-z0-9_-]{1,48}')
        valid(item['token'],r'[A-Za-z0-9_-]{40,100}')
        if item['role'] not in ROLES: raise ValueError('角色错误')
    if len({i['token'] for i in accounts.values()})!=len(accounts): raise ValueError('令牌重复')
    roots=inventory(root) or {'local':str(root)}
    directory=root/'web'
    directory.mkdir(mode=0o700,exist_ok=True)
    with operation_lock(directory,0):
        queue=Queue(directory/'tasks.db')
        with ThreadingHTTPServer(('127.0.0.1',a.port),handler(accounts,queue,roots,a.port)) as server:
            print('http://127.0.0.1:'+str(a.port),flush=True)
            server.serve_forever()
