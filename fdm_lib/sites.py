"""Site operations never save scoped state to state.json."""
import json
import re
import secrets
import subprocess
from contextlib import contextmanager
from pathlib import Path

from .base import secret, valid, write


def site_name(name):
    if (not isinstance(name,str) or len(name)>253 or
            name.lower() in {'all','assets','logs','apps.txt','common_site_config.json','apps.json'} or
            not all(re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?',part)
                    for part in name.split('.'))):
        raise ValueError('无效或保留的站点名')
    return name


def site_parser(sub):
    actions=sub.add_parser('site',help='多站点管理').add_subparsers(dest='action',required=True)
    actions.add_parser('list')
    for action in ('use','create','delete','activate','clone','export','import','domains'):
        p=actions.add_parser(action)
        if action=='activate':
            p.add_argument('--resume-scheduler',action='store_true')
            p.add_argument('--enable-email',action='store_true')
        if action in ('export','import'): p.add_argument('archive',type=Path)
        if action=='domains': p.add_argument('mode',choices=('enable','disable','show'))
        elif action!='export': p.add_argument('target',type=site_name)
        p.add_argument('--dry-run',action='store_true')


def confirm(text):
    if input('输入 '+text+' 确认操作: ').strip()!=text:
        raise ValueError('已取消')


PATCH_CONFIG="""import json,os,sys,tempfile
path=sys.argv[1]
with open(path) as src:
    config=json.load(src)
config.update(json.load(sys.stdin))
with tempfile.NamedTemporaryFile('w',dir=os.path.dirname(path),delete=False) as tmp:
    json.dump(config,tmp,indent=2)
os.replace(tmp.name,path)
"""


DRAIN="""import os,sys,time
os.chdir('sites')
import frappe
from frappe.utils.background_jobs import get_redis_conn
from rq import Worker,Queue
frappe.init(site=sys.argv[1])
conn=get_redis_conn()
def pending():
    for worker in Worker.all(connection=conn):
        job=worker.get_current_job()
        if job and job.kwargs.get('site') in (None,sys.argv[1]): return True
    if sys.argv[2:] == ['active']: return False
    for q in Queue.all(connection=conn):
        if len(q)>500: raise RuntimeError('queue backlog exceeds inspection limit')
        for job in q.jobs:
            if job.kwargs.get('site') in (None,sys.argv[1]): return True
    return False
for _ in range(60):
    if not pending(): break
    time.sleep(2)
else: raise RuntimeError('site jobs not drained')
"""


class Sites:
    multi=False

    def site_names(self):
        raw=self.exec('sh','-c',
            'for d in sites/*; do f="$d/site_config.json"; [ -f "$f" ] || continue; '
            '[ ! -L "$f" ] && [ ! -L "$d" ] || exit 1; basename "$d"; done',capture=True)
        names=sorted(site_name(n) for n in raw.splitlines())
        if len(set(n.lower() for n in names))!=len(names):
            raise ValueError('站点域名冲突')
        return names

    def selected(self):
        path=self.root/'selected-site.json'
        return site_name(json.loads(path.read_text()) if path.exists() else self.c['site'])

    def scope(self,name,names):
        if site_name(name) not in names or self.primary_site not in names:
            raise ValueError('所选站点或主站不存在，请检查 site list')
        self.c=dict(self.c,site=name)
        self.multi=len(names)>1

    def site_config(self,name):
        return json.loads(self.exec('cat','sites/'+site_name(name)+'/site_config.json',capture=True))

    def independent(self,names):
        databases=set()
        users=set()
        for name in names:
            config=self.site_config(name)
            db=config.get('db_name')
            user=config.get('db_user') or db
            if not db or db in databases or user in users or user=='root':
                raise ValueError('站点数据库或用户缺失、重复或不安全')
            databases.add(db)
            users.add(user)

    def patch_site(self,**updates):
        self.dc('exec','-T','backend','env/bin/python','-c',PATCH_CONFIG,
                'sites/'+site_name(self.c['site'])+'/site_config.json',stdin=json.dumps(updates))

    @contextmanager
    def site_guard(self,record):
        name=self.c['site']
        names=self.site_names()
        if name not in names: raise ValueError('站点已变化')
        self.independent(names)
        cfg=self.site_config(name)
        before={k:cfg.get(k,0) for k in ('maintenance_mode','pause_scheduler')}
        record.update(site_scoped=True)
        self.operation_record(record,status='in_progress',phase='site_pause',before=before)
        try:
            self.patch_site(maintenance_mode=1,pause_scheduler=1)
            self.exec('env/bin/python','-c',DRAIN,name)
            checkpoint=self.backup('checkpoint')
            self.operation_record(record,phase='site_write',checkpoint=str(checkpoint))
            yield
            if record['action']!='site_delete': self.patch_site(**before)
        except BaseException as exc:
            from .runtime import interrupted
            self.operation_record(record,status='failed',manual_check=True)
            if not interrupted(exc) and not record.get('action')=='site_delete':
                try: self.patch_site(maintenance_mode=1,pause_scheduler=1)
                except Exception as isolation:
                    self.operation_record(record,isolation_error=type(isolation).__name__)
            print('站点操作失败，请核查维护状态、检查点和任务后再启用:',name)
            raise
        self.operation_record(record,status='completed',phase='done')

    def scoped_app(self,action,names):
        installed=set(self.installed_apps())
        versions={v[0]:v[1] for line in self.bench('version',capture=True).splitlines()
                  if len(v:=line.split())>=2}
        if not names or not installed<=versions.keys() or 'frappe' not in installed:
            raise ValueError('请指定 APP 并检查 Bench 源码')
        order=[]
        visiting=set()
        def visit(n):
            valid(n,r'[a-z][a-z0-9_]*')
            if n in order: return
            if n in visiting or n not in versions:
                raise ValueError('依赖循环或共享 Bench 缺少 APP: '+n)
            visiting.add(n)
            for dep,spec in self.local_metadata(n).items():
                if action=='uninstall' and dep in names and n not in names:
                    raise ValueError(n+' 仍依赖 '+dep)
                visit(dep)
                if spec and spec!='*' and action=='install':
                    try:
                        self.exec('env/bin/python','-c',
                            'from packaging.specifiers import SpecifierSet; import sys; '
                            'sys.exit(0 if SpecifierSet(sys.argv[1]).contains(sys.argv[2]) else 1)',
                            spec,versions[dep])
                    except subprocess.CalledProcessError:
                        raise ValueError(n+' 的依赖不满足: '+dep+' '+spec)
            visiting.remove(n)
            order.append(n)
        for n in sorted(installed.union(names)): visit(n)
        if action=='uninstall':
            if 'frappe' in names or not set(names)<=installed: raise ValueError('不可卸载该 APP')
            plan=[n for n in reversed(order) if n in names]
        else:
            plan=[n for n in order if n not in installed]
        if not plan: return
        name=self.c['site']
        confirm(action+' '+name+' '+' '.join(plan))
        with self.site_guard(dict(action='site_'+action,site=name,apps=plan)):
            for n in plan:
                if action=='install': self.site('install-app',n)
                else: self.uninstall_site_app(n)
            self.site('migrate')
            expected=installed.union(plan) if action=='install' else installed.difference(plan)
            if set(self.installed_apps())!=expected: raise ValueError('站点 APP 结果不符')

    def new_site(self,name,copy=False):
        password=secrets.token_urlsafe(30) if copy else secret('新站 Administrator 密码')
        self.bench('new-site',name,'--db-root-username','root','--db-root-password',
                   self.c['db_password'],'--admin-password',password,'--mariadb-user-host-login-scope=%')
        self.scope(name,self.site_names())

    def domains(self,mode,dry):
        path=self.root/'routing.json'
        old=path.read_text() if path.exists() else None
        print('当前路由:', 'Host' if old else self.primary_site)
        if mode=='show' or dry: return
        def apply(data):
            if data is None: path.unlink(missing_ok=True)
            else: write(path,data)
            self.dc('config','--quiet')
            self.dc('up','-d','--no-deps','--force-recreate','frontend')
        override={'services':{'frontend':{'environment':{'FRAPPE_SITE_NAME_HEADER':'$$host'}}}}
        try: apply(json.dumps(override) if mode=='enable' else None)
        except BaseException:
            apply(old)
            raise

    def manage_sites(self,a):
        from .transfer import transfer
        names=self.site_names()
        action=a.action
        if action=='list':
            for n in names:
                print(n,'主站' if n==self.primary_site else '', '当前' if n==self.selected() else '',
                      '维护' if self.site_config(n).get('maintenance_mode') in (1,'1') else '')
            return
        if self.primary_site not in names: raise ValueError('部署主站不存在')
        if action=='domains': return self.domains(a.mode,a.dry_run)
        target=getattr(a,'target',None)
        if action in ('create','clone','import'):
            if target.lower() in {n.lower() for n in names}: raise ValueError('目标站点已存在')
            self.exec('sh','-c','test ! -e "$1" && test ! -L "$1"','sh','sites/'+target)
            self.independent(names)
        if action in ('clone','export','import'):
            if action!='import': self.scope(a.site or self.selected(),names)
            return transfer(self,a)
        if action=='create':
            if not a.dry_run:
                record=dict(action='site_create',site=target)
                self.operation_record(record,status='in_progress',phase='new_site')
                try: self.new_site(target)
                except BaseException:
                    self.operation_record(record,status='failed',manual_check=True)
                    raise
                self.operation_record(record,status='completed',phase='done')
            return
        selected=self.selected()
        self.scope(target,names)
        if action=='use':
            if not a.dry_run: write(self.root/'selected-site.json',json.dumps(target))
            return
        self.independent(names)
        if action=='activate':
            if not a.dry_run:
                confirm('ACTIVATE '+target)
                self.site('list-apps',capture=True)
                changes={'maintenance_mode':0}
                if getattr(a,'resume_scheduler',False): changes['pause_scheduler']=0
                if getattr(a,'enable_email',False): changes['mute_emails']=0
                self.patch_site(**changes)
            return
        if target in (self.primary_site,selected) or len(names)<2:
            raise ValueError('禁止删除主站、当前或最后一个站点')
        if not a.dry_run:
            confirm('DROP '+target)
            with self.site_guard(dict(action='site_delete',site=target)):
                self.bench('drop-site',target,'--db-root-password',self.c['db_password'])
                if target in self.site_names(): raise ValueError('删除未完成')
