import json
from .base import pull_image
from .core import CoreManager
from .config import normalize, SCHEMA
import subprocess
import time
from fdm_lib.base import (
    ask,
    run,
    secret,
    valid,
    write,
)
from fdm_lib.apps import (
    AppManager,
    CAT,
    choose_ref,
    dependency_order,
    resolve_ref,
)
from fdm_lib.backups import (
    BackupManager,
)
from fdm_lib.recovery import (
    RecoveryManager,
)

from .sites import Sites, site_name

# Known Compose layout for the v1 deployment path. Existing checkouts are left alone.
UPSTREAM_REVISION='2555cfab0968e35a770920191ec22b893312d19e'


class Deployment(Sites, CoreManager, AppManager, BackupManager, RecoveryManager):
    def __init__(self, root):
        self.root=root; self.repo=root/'upstream'; self.state=root/'state.json'; self.env=root/'frappe.env'
        self.c=normalize(json.loads(self.state.read_text())) if self.state.exists() else {}
        self.primary_site=site_name(self.c['site']) if self.c else None
    def save(self):
        if self.primary_site and self.c['site']!=self.primary_site: raise ValueError('不能将临时站点写为主站')
        write(self.state,json.dumps(self.c,indent=2)); self.environment()
    def environment(self):
        c=self.c; vals=dict(CUSTOM_IMAGE=c['image'],CUSTOM_TAG=c['tag'],ERPNEXT_VERSION=c['tag'],PULL_POLICY='missing',DB_PASSWORD=c['db_password'],HTTP_PUBLISH_PORT=c['port'],FRAPPE_SITE_NAME_HEADER=c['site'])
        write(self.env,''.join(f"{k}='{v}'\n" for k,v in vals.items()))
    def dc(self,*args,capture=False,stdin=None):
        files=['compose.yaml','overrides/compose.mariadb.yaml','overrides/compose.redis.yaml','overrides/compose.noproxy.yaml']
        if self.c.get('mode')=='persistent': files.append(str(self.root/'persistent.json'))
        if (self.root/'routing.json').exists(): files.append(str(self.root/'routing.json'))
        return run('docker','compose','--env-file',self.env,'-p',self.c['project'],*[v for f in files for v in ('-f',self.repo/f)],*args,capture=capture,cwd=self.repo,stdin=stdin)
    def bench(self,*args,capture=False): return self.dc('exec','-T','backend','bench',*args,capture=capture)
    def persistent_config(self):
        # Share the entire bench at its original absolute path, including editable installs.
        services={n:{'volumes':['bench-data:/home/frappe/frappe-bench']} for n in ('backend','frontend','websocket','scheduler','queue-short','queue-long','configurator')}
        write(self.root/'persistent.json',json.dumps({'services':services,'volumes':{'bench-data':{}}},indent=2))
    def exec(self,*args,capture=False): return self.dc('exec','-T','backend',*args,capture=capture)
    def revisions(self):
        versions={line.split()[0]:line.split()[1] for line in self.bench('version',capture=True).splitlines() if len(line.split())>=2}
        result={}
        for n in self.exec('ls','apps',capture=True).split():
            if self.exec('sh','-c','test -e "$1/.git" && echo yes || true','sh','apps/'+n,capture=True).strip()=='yes':
                result[n]=self.exec('git','-C','apps/'+n,'rev-parse','HEAD',capture=True).strip()
            else:
                if n not in versions: raise ValueError('无法识别 APP 版本: '+n)
                result[n]='image:'+self.c['image']+':'+self.c['tag']+':'+versions[n]
        return result
    def installed_apps(self):
        return sorted({line.split()[0] for line in self.site('list-apps',capture=True).splitlines() if line.strip()})
    def site(self,*args,capture=False): return self.bench('--site',self.c['site'],*args,capture=capture)
    def build(self,apps):
        refs={}
        for name in apps:
            url,_=CAT[name]; branch=choose_ref(name); resolve_ref(url,branch); refs[name]=branch
        path=self.root/'apps.json'; write(path,json.dumps([dict(url=CAT[n][0],branch=refs[n]) for n in apps]))
        tag=time.strftime('%Y%m%d%H%M%S'); image='fdm/'+self.c['project']
        run('docker','build','--pull','--build-arg','FRAPPE_BRANCH='+self.c['branch'],'--build-arg','CACHE_BUST='+tag,'--secret',f'id=apps_json,src={path}','-t',image+':'+tag,'-f',self.repo/'images/layered/Containerfile',self.repo)
        return image,tag
    def install(self,mode):
        if self.c or self.repo.exists(): raise ValueError('已有部署或未完成安装；禁止覆盖')
        run('docker','compose','version'); run('git','--version')
        site=site_name(ask('站点','frappe.local')); project=valid(ask('Compose 项目','frappe'),r'[a-z0-9][a-z0-9_-]*'); port=int(ask('HTTP 端口','8000'))
        if not 1<=port<=65535: raise ValueError('端口超出范围')
        dbuser=ask('数据库管理员（内置 MariaDB 仅支持 root）','root')
        if dbuser!='root': raise ValueError('内置数据库仅支持 root')
        db=secret('数据库 root 密码'); admin=secret('Administrator 密码'); branch=valid(ask('Framework 分支','version-16'),r'version-(?:1[6-9]|[2-9][0-9])')
        apps=['erpnext'] if mode=='official' else ask('APP 空格分隔，可填 none','erpnext hrms').split(); apps=[] if apps==['none'] else apps
        if any(n not in CAT for n in apps): raise ValueError('未知 APP')
        if 'hrms' in apps and 'erpnext' not in apps: raise ValueError('HRMS 需要 ERPNext')
        apps=dependency_order(apps)
        self.c=dict(schema_version=SCHEMA,site=site,project=project,port=port,db_password=db,branch=branch,apps=apps,mode=mode,image='frappe/erpnext',tag='')
        if mode in ('official','persistent'): self.c['tag']=valid(ask('官方镜像精确标签','v16.64.0'),r'v(?:1[6-9]|[2-9][0-9])\.\d+\.\d+')
        run('git','clone','https://github.com/frappe/frappe_docker',self.repo)
        run('git','-C',self.repo,'checkout','--detach',UPSTREAM_REVISION)
        self.c['upstream_revision']=UPSTREAM_REVISION
        if mode=='custom': self.c['image'],self.c['tag']=self.build(apps)
        else: pull_image(self.c['image']+':'+self.c['tag'],run)
        if mode=='persistent': self.persistent_config()
        self.save(); self.dc('config','--quiet'); self.dc('up','-d')
        for i in range(60):
            try: self.dc('exec','-T','db','healthcheck.sh','--connect','--innodb_initialized',capture=True); break
            except subprocess.CalledProcessError: time.sleep(5)
        else: raise RuntimeError('数据库未就绪')
        self.bench('new-site',site,'--db-root-username','root','--db-root-password',db,'--admin-password',admin,'--mariadb-user-host-login-scope=%','--set-default')
        if mode=='persistent':
            if apps: self.dynamic('install',apps)
        else:
            for n in apps: self.site('install-app',n)
        self.dc('ps')
    def update(self,tag):
        self.app_site()
        if self.c['mode']=='custom': image,tag=self.build(self.c['apps'])
        else:
            image=self.c['image']; valid(tag,r'v(?:1[6-9]|[2-9][0-9])\.\d+\.\d+'); pull_image(image+':'+tag,run)
        record=dict(action='image_update',site=self.c['site'],site_changed=False,target=tag)
        with self.maintenance(record):
            self.operation_record(record,phase='image_switch')
            write(self.root/'previous.json',json.dumps(self.c))
            self.c.update(image=image,tag=tag)
            self.save()
            self.dc('up','-d','--no-deps','backend')
            self.operation_record(record,phase='migrate',site_changed=True)
            self.site('migrate')
