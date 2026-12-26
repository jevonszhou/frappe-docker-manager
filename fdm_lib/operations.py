"""Host operations. The Web worker invokes these same guarded CLI entry points."""
import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time

from .base import SERVICES, run, valid, write
from .apps import CAT, load_registry
from .core import version_map
from .runtime import operation_lock, unresolved, tracked, guard_mutation
from .sites import site_name


def configure(sub):
    p=sub.add_parser('ops',help='实例、诊断、声明式部署、灾备和 Web')
    actions=p.add_subparsers(dest='ops',required=True)
    for action in ('report','matrix','instances','tokens','monitor','web','proxy','deploy','cleanup',
                   'stage-app','snapshot','drill','retain','clone','upgrade','resume','register','unregister','soak'):
        q=actions.add_parser(action)
        if action in ('register','unregister'): q.add_argument('name')
        if action in ('deploy','monitor','web'): q.add_argument('config',type=Path)
        if action in ('web','clone'): q.add_argument('--port',type=int,default=8787 if action=='web' else None)
        if action=='deploy': q.add_argument('--repair',action='store_true')
        if action=='proxy': q.add_argument('domain',type=site_name)
        if action in ('monitor','soak'):
            q.add_argument('--interval',type=int,default=300)
            q.add_argument('--count',type=int,default=1)
        if action=='stage-app': q.add_argument('app'); q.add_argument('tag')
        if action in ('stage-app','cleanup','deploy','retain','upgrade','clone','resume','snapshot'): q.add_argument('--apply',action='store_true')
        if action=='upgrade': q.add_argument('tag')
        if action=='resume': q.add_argument('id')
        if action in ('drill','clone'):
            q.add_argument('snapshot')
            q.add_argument('destination',type=Path)
        if action=='clone': q.add_argument('--project',required=True)
        if action=='cleanup': q.add_argument('--days',type=int,default=30)


def private(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077 or path.stat().st_uid!=os.getuid():
        raise ValueError('需要当前用户拥有的 0600 私有文件')
    return path.read_text(encoding='utf-8').strip()


def emit(value):
    print(json.dumps(value,ensure_ascii=False),flush=True)


def inventory(root,action='instances',name=None):
    directory=Path.home()/'.local/share/fdm/fleet'
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    path=directory/'instances.json'
    with operation_lock(directory):
        data=json.loads(path.read_text()) if path.exists() else {}
        if name:
            valid(name,r'[a-z][a-z0-9_-]{0,47}')
            if action=='unregister':
                if data.get(name)!=str(root): raise ValueError('实例与目录不匹配')
                del data[name]
            else:
                if name in data and data[name]!=str(root): raise ValueError('实例名已注册')
                data[name]=str(root)
        from .config import normalize
        seen=set()
        for folder in data.values():
            base=Path(folder)
            c=normalize(json.loads((base/'state.json').read_text()))
            for key in (base,c['port'],c['project']):
                if key in seen: raise ValueError('部署目录、项目或端口冲突')
                seen.add(key)
            if any(base in Path(other).parents for other in data.values()): raise ValueError('部署目录不能嵌套')
        if name: write(path,json.dumps(data))
        return data


def plan_for(path):
    spec=json.loads(path.read_text())
    if not isinstance(spec,dict) or set(spec)!={'site','project','port','tag','apps','db_file','admin_file'}:
        raise ValueError('部署字段不完整或含额外字段')
    site_name(spec['site'])
    valid(spec['project'],r'[a-z0-9][a-z0-9_-]{0,47}')
    valid(spec['tag'],r'v16\.\d+\.\d+')
    if type(spec['port'])!=int or not 1<=spec['port']<=65535: raise ValueError('非法端口')
    if not isinstance(spec['apps'],list) or not set(spec['apps'])<={'erpnext'}:
        raise ValueError('自动部署仅允许镜像内 ERPNext，第三方 APP 需单独审查')
    spec['branch']='version-16'
    for key in ('db','admin'):
        value=private(path.parent/spec.pop(key+'_file'))
        if len(value)<12 or any(ch in value for ch in "\0\n\r'\\"): raise ValueError('密码格式错误或长度不足 12')
        spec[key+'_password']=value
    if spec['db_password']==spec['admin_password']: raise ValueError('管理员密码不得复用数据库密码')
    return spec


def available(project,port):
    existing=run('docker','ps','-aq','--filter','label=com.docker.compose.project='+project,capture=True)
    volumes=run('docker','volume','ls','-q',capture=True).splitlines()
    if existing.strip() or any(n.startswith(project+'_') for n in volumes):
        raise ValueError('Compose 项目或卷已存在')
    with socket.socket() as sock: sock.bind(('',port))


def deploy(m,a):
    spec=plan_for(a.config)
    run('docker','compose','version',capture=True)
    run('docker','info',capture=True)
    run('git','--version',capture=True)
    if shutil.disk_usage(m.root).free < 5*1024**3: raise ValueError('部署目录可用空间不足 5 GiB')
    fields=('site','project','port','branch','tag','apps')
    journal=m.root/'deploy-plan.json'
    summary={k:spec[k] for k in fields}
    if m.c:
        if any(m.c.get(k)!=spec[k] for k in ('site','project','port','branch','tag','db_password')) or m.c['mode']!='persistent':
            raise ValueError('声明与当前部署不一致，拒绝覆盖')
        if not journal.exists():
            if set(m.installed_apps())!={'frappe',*spec['apps']}: raise ValueError('已安装应用与声明不符')
            return dict(state='existing',plan=summary)
        if json.loads(journal.read_text())!=summary or not a.repair: raise ValueError('核对安装记录后指定 --repair')
    else:
        available(spec['project'],spec['port'])
        if m.repo.exists(): raise ValueError('部署目录已有上游仓库')
    if a.apply:
        write(journal,json.dumps(summary))
        if m.c: m.prepare_install(spec['admin_password'])
        else: m.install('persistent',spec)
        journal.unlink()
    return dict(state='installed' if a.apply else 'planned',plan=summary)


def report(m):
    result={'version':m.version,'free_bytes':shutil.disk_usage(m.root).free,
            'interrupted':(m.root/'pending.json').exists(),'unresolved':[r['id'] for r in unresolved(m.root)],
            'install_pending':(m.root/'deploy-plan.json').exists(),
            'insecure':[p.name for p in (m.root,m.state,m.env) if p.exists() and p.stat().st_mode & 0o077]}
    if m.c:
        result.update(project=m.c['project'],port=m.c['port'],tag=m.c['tag'],mode=m.c['mode'])
        result['services']=m.health(SERVICES)
        result['sites']=[]
        for name in m.site_names():
            cfg=m.site_config(name)
            result['sites'].append(dict(name=name,**{k:bool(int(cfg.get(k,0))) for k in
                ('maintenance_mode','pause_scheduler','mute_emails')}))
    return result


def matrix(m):
    versions=version_map(m.bench('version',capture=True))
    names=m.site_names()
    rows=[]
    for app,version in versions.items():
        valid(app,r'[a-z][a-z0-9_]*')
        deps=m.local_metadata(app)
        issues=[]
        for dep,spec in deps.items():
            if dep not in versions: issues.append(dep)
            elif spec and spec!='*':
                result=m.exec('env/bin/python','-c','import sys;from packaging.specifiers import SpecifierSet;'
                              'print(SpecifierSet(sys.argv[1]).contains(sys.argv[2]))',spec,versions[dep],capture=True)
                if result.strip()!='True': issues.append(dep)
        rows.append(dict(app=app,version=version,registered=app in CAT,requires=deps,conflicts=issues))
    sites={}
    for name in names:
        m.scope(name,names)
        apps=m.installed_apps()
        sites[name]=dict(installed=apps,missing=sorted((set(apps)-versions.keys()) |
            {d for row in rows if row['app'] in apps for d in row['requires'] if d not in apps}))
    return dict(bench=m.exec('bench','--version',capture=True).strip(),apps=rows,sites=sites)


def cleanup(root,days,apply):
    if days<1: raise ValueError('至少保留一天')
    files=[p for p in root.glob('events.jsonl.*') if re.fullmatch(r'events\.jsonl\.[1-4]',p.name)
           and not p.is_symlink() and p.is_file() and p.stat().st_mtime<time.time()-days*86400]
    if apply:
        for path in files: path.unlink()
    return {'apply':apply,'expired_logs':[p.name for p in files]}


def proxy(m,name):
    if name not in m.site_names(): raise ValueError('目标站点不存在')
    if name!=m.primary_site and not (m.root/'routing.json').is_file(): raise ValueError('请先启用 Host 路由')
    return f"""server {{
    listen 80;
    server_name {name};
    return 301 https://{name}$request_uri;
}}
server {{
    listen 443 ssl;
    server_name {name};
    ssl_certificate /www/server/panel/vhost/cert/{name}/fullchain.pem;
    ssl_certificate_key /www/server/panel/vhost/cert/{name}/privkey.pem;
    client_max_body_size 100m;
    location / {{
        proxy_pass http://127.0.0.1:{int(m.c['port'])};
        proxy_http_version 1.1;
        proxy_set_header Host {name};
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 300;
    }}
}}"""


def execute(cls,root,a):
    op=a.ops
    if op in ('register','unregister','instances'):
        emit(inventory(root,op,getattr(a,'name',None)))
        return
    if op in ('tokens','web','monitor','soak'):
        from .console import service
        return service(cls,root,a)
    write_op=getattr(a,'apply',False)
    with operation_lock(root,a.lock_timeout,shared=not write_op):
        if write_op and op!='resume': guard_mutation(root,a)
        m=cls(root)
        load_registry(root)
        if op=='proxy':
            print(proxy(m,a.domain))
            return
        with contextlib.ExitStack() as stack:
            if write_op: stack.enter_context(tracked(root,'ops '+op,False))
            with contextlib.redirect_stdout(sys.stderr):
                if not m.c and op not in ('report','cleanup','deploy','clone','drill'): raise ValueError('尚未初始化')

                if op=='deploy': result=deploy(m,a)
                elif op=='stage-app': result=m.stage_app(a.app,a.tag,a.apply)
                elif op=='report': result=report(m)
                elif op=='matrix': result=matrix(m)
                elif op=='cleanup': result=cleanup(root,a.days,a.apply)
                elif op in ('upgrade','resume'):
                    from .group import upgrade
                    result=upgrade(m,a)
                else:
                    from .vault import vault
                    result=vault(m,a)
        emit(result)
