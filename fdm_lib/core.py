"""Stage immutable image upgrades in fresh Docker volumes. Never remove the old pair."""
import json
from .base import pull_image
import re
import subprocess
import time
from pathlib import Path

from .apps import declared_dependencies, release_number, requirements_args
from .backups import backup_root, resolve_backup, verify_backup
from .base import digest, run, write
from .config import normalize
from .runtime import operation_by_id, site_write_started

BENCH='/home/frappe/frappe-bench'
SITES=BENCH+'/sites'
WORKERS=('frontend','websocket','scheduler','queue-short','queue-long')
STACK=('backend','configurator',*WORKERS)
CONFIG=('state.json','frappe.env','persistent.json')

# Read metadata in the target Python environment without importing any application.
PROBE="""import json, pathlib, importlib.metadata as md
p=pathlib.Path
out={}
for n in ('frappe','erpnext'):
    app=p('apps')/n
    out[n]=[md.version(n),(app/'pyproject.toml').read_text(),(app/n/'hooks.py').read_text()]
print(json.dumps(out))
"""

COPY_APPS="""import pathlib, shutil, sys, json
# Temporary sites volume only. Vite imports this key even during offline builds.
pathlib.Path('sites/common_site_config.json').write_text(json.dumps({'socketio_port':9000}))
for n in sys.argv[1:]:
    src=pathlib.Path('/fdm-old/apps')/n
    if src.is_symlink() or not src.is_dir(): raise RuntimeError('Invalid app source')
    shutil.copytree(src,pathlib.Path('apps')/n,symlinks=True,
                    ignore=shutil.ignore_patterns('node_modules','__pycache__','.venv'))
pathlib.Path('sites/apps.txt').write_text('\\n'.join(['frappe','erpnext',*sys.argv[1:]])+'\\n')
"""

# Copy into a new empty volume, keeping the original sites and assets untouched.
COPY_SITES="""set -eu
test -z "$(ls -A /fdm-next)"
test -d sites/assets
for file in /fdm-sites/* /fdm-sites/.[!.]* /fdm-sites/..?*; do
    [ -e "$file" ] || [ -L "$file" ] || continue
    [ "$file" != /fdm-sites/assets ] || continue
    cp -a "$file" /fdm-next/
done
cp -a sites/assets /fdm-next/
chown --reference=/fdm-sites /fdm-next
chmod --reference=/fdm-sites /fdm-next
"""


def core_parser(sub):
    actions=sub.add_parser('core',help='持久化 Bench 与核心镜像').add_subparsers(dest='action',required=True)
    actions.add_parser('status')
    upgrade=actions.add_parser('upgrade',help='切换同一主版本的精确镜像')
    upgrade.add_argument('--tag',required=True)
    upgrade.add_argument('--dry-run',action='store_true',help='使用本地镜像预检')
    rollback=actions.add_parser('rollback')
    rollback.add_argument('id')
    rollback.add_argument('--dry-run',action='store_true')
    rollback.add_argument('--restore-backup',action='store_true')


def volume(name,target,ro=False):
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]+',name):
        raise ValueError('Docker 卷名无效')
    return ['--mount',f'type=volume,src={name},dst={target}'+(',readonly' if ro else '')]


def version_map(output):
    versions={}
    for line in output.splitlines():
        fields=line.split()
        if len(fields)>=2 and re.fullmatch('[a-z][a-z0-9_]*',fields[0]):
            versions[fields[0]]=fields[1]
    if not {'frappe','erpnext'}<=versions.keys():
        raise ValueError('无法确定当前 Framework 和 ERPNext 版本')
    return versions


def compatible(current, target, tag, installed, dependencies, satisfies):
    requested=release_number(tag)
    if requested!=release_number(target['erpnext']):
        raise ValueError('镜像标签与 ERPNext 实际版本不一致')
    for name in ('frappe','erpnext'):
        old,new=release_number(current[name]),release_number(target[name])
        if old[0]!=requested[0] or new[0]!=requested[0] or new<old:
            raise ValueError(name+' 不允许跨主版本或降级')
    if all(current[n]==target[n] for n in ('frappe','erpnext')):
        raise ValueError('核心版本未发生变化')
    ordered=[]
    visiting=set()
    def visit(name):
        if name in visiting: raise ValueError('核心升级依赖循环: '+name)
        if name in ordered: return
        visiting.add(name)
        for dep in dependencies.get(name,{}): visit(dep)
        visiting.remove(name)
        ordered.append(name)
    for app,deps in dependencies.items():
        for dep,spec in deps.items():
            if dep not in target or (app in installed and dep not in installed):
                raise ValueError(f'{app} 缺少依赖 {dep}')
            if spec and spec!='*' and not satisfies(target[dep],spec):
                raise ValueError(f'{app} 要求 {dep} {spec}，目标为 {target[dep]}')
        visit(app)
    return [n for n in ordered if n not in ('frappe','erpnext')]


def make_override(image,bench,sites):
    return {'services':{n:{'image':image,'volumes':['bench-data:'+BENCH,'sites:'+SITES]}
                        for n in STACK},
            'volumes':{'bench-data':{'external':True,'name':bench},
                       'sites':{'external':True,'name':sites}}}


class CoreManager:
    def core_layout(self):
        if self.c['mode']!='persistent' or self.c['image']!='frappe/erpnext':
            raise ValueError('核心管理需要基于 frappe/erpnext 的持久化部署')
        if getattr(self,'group_sites',None):
            if self.site_names()!=self.group_sites: raise ValueError('站点集合已变化')
            self.independent(self.group_sites)
        else: self.app_site()
        container=self.dc('ps','-q','backend',capture=True).strip()
        if not re.fullmatch('[0-9a-f]{12,64}',container):
            raise ValueError('需要唯一运行中的 backend')
        info=json.loads(run('docker','inspect',container,capture=True))[0]
        mounts={v['Destination']:v['Name'] for v in info['Mounts'] if v['Type']=='volume'}
        if BENCH not in mounts or SITES not in mounts or mounts[BENCH]==mounts[SITES]:
            raise ValueError('未找到独立的 Bench 和 sites 命名卷')
        if any(v['Destination'].startswith(BENCH+'/') and v['Destination'] not in (SITES,BENCH+'/logs')
               for v in info['Mounts']):
            raise ValueError('发现额外的 Bench 挂载，请人工核查')
        override=json.loads((self.root/'persistent.json').read_text())
        legacy={'services':{n:{'volumes':['bench-data:'+BENCH]} for n in STACK},'volumes':{'bench-data':{}}}
        expected=make_override(info['Config']['Image'],mounts[BENCH],mounts[SITES])
        if override!=legacy and override!=expected:
            raise ValueError('非标准持久化配置，禁止覆盖')
        config=json.loads(self.dc('config','--format','json',capture=True))
        for name in STACK:
            service=config['services'][name]
            service_volumes={v['target']:v.get('source') for v in service.get('volumes',[])}
            if service_volumes.get(BENCH)!='bench-data' or service_volumes.get(SITES)!='sites':
                raise ValueError('服务挂载不一致: '+name)
        for name,path in [('bench-data',BENCH),('sites',SITES)]:
            if config['volumes'][name]['name']!=mounts[path]: raise ValueError('卷配置与运行状态不符')
        return dict(bench=mounts[BENCH],sites=mounts[SITES],image=info['Image'],
                    reference=info['Config']['Image'],cli=self.exec('bench','--version',capture=True).strip(),
                    versions=version_map(self.bench('version',capture=True)))

    def core_plan(self,tag,preview):
        if not re.fullmatch(r'v\d+\.\d+\.\d+',tag): raise ValueError('请指定精确标签 vX.Y.Z')
        old=self.core_layout()
        if release_number(tag)[0]!=release_number(old['versions']['frappe'])[0]:
            raise ValueError('禁止跨主版本升级')
        if self.health(('backend','redis-cache','redis-queue','db')):
            raise ValueError('基础服务未就绪')
        installed=self.installed_apps()
        if getattr(self,'group_sites',None):
            installed=sorted(set().union(*self.group_apps.values()))
        revisions=self.revisions()
        if not set(installed)<=revisions.keys() or 'frappe' not in installed:
            raise ValueError('站点已安装 APP 与源码不一致')
        extras=sorted(set(revisions)-{'frappe','erpnext'})
        for n,rev in revisions.items():
            if not rev.startswith('image:') and self.app_git(n,'status','--porcelain'):
                raise ValueError('APP 存在修改，请先保留并核查: '+n)
            if n in extras and (rev.startswith('image:') or not re.fullmatch('[a-z][a-z0-9_]*',n)):
                raise ValueError('第三方 APP 缺少可核对的 Git 提交: '+n)
        ref=self.c['image']+':'+tag
        if not preview: pull_image(ref,run)
        try:
            info=json.loads(run('docker','image','inspect',ref,capture=True))[0]
        except subprocess.CalledProcessError as exc:
            raise ValueError('请先拉取预检镜像: docker pull '+ref) from exc
        pinned=next((r for r in info.get('RepoDigests',[]) if r.startswith(self.c['image']+'@sha256:')),None)
        if not pinned: raise ValueError('目标镜像缺少仓库摘要')
        def probe(*cmd):
            return run('docker','run','--rm','--network','none','--user','frappe','-w',BENCH,
                       '--entrypoint',cmd[0],pinned,*cmd[1:],capture=True).strip()
        cli=probe('bench','--version')
        if release_number(cli)[0]!=release_number(old['cli'])[0] or release_number(cli)<release_number(old['cli']):
            raise ValueError('Bench CLI 跨主版本或降级')
        raw=json.loads(probe(BENCH+'/env/bin/python','-c',PROBE))
        if set(old['versions'])!=set(revisions):
            raise ValueError('Bench 版本输出与 APP 目录不一致')
        target={n:old['versions'][n] for n in extras}
        dependencies={n:self.local_metadata(n) for n in extras}
        for n in ('frappe','erpnext'):
            version,project,hooks=raw[n]
            target[n]=version
            dependencies[n]=declared_dependencies(project,hooks)
        def satisfies(version,spec):
            try:
                self.exec('env/bin/python','-c',
                          'import sys; from packaging.specifiers import SpecifierSet; sys.exit(0 if sys.argv[1] in SpecifierSet(sys.argv[2]) else 1)',
                          version,spec)
            except subprocess.CalledProcessError: return False
            return True
        extras=compatible(old['versions'],target,tag,installed,dependencies,satisfies)
        if extras: requirements_args(probe('bench','setup','requirements','--help'),extras[0])
        plan=dict(old=old,target=target,tag=tag,cli=cli,image=pinned,image_id=info['Id'],extras=extras,
                  installed=installed,revisions=revisions)
        print('Bench CLI:',old['cli'],'->',cli)
        for n in ('frappe','erpnext'): print(n,old['versions'][n],'->',target[n])
        print('目标镜像:',pinned,'保留 APP:',', '.join(extras) or '无')
        return plan

    def stage_bench(self,plan,key):
        name=self.c['project']+'_fdm_'+key
        bench=name+'_bench'
        sites=name+'_sites'
        print('本轮新卷:',bench,sites,bench+'_assets',flush=True)
        for vol in (bench,sites,bench+'_assets'):
            if vol in run('docker','volume','ls','-q',capture=True).splitlines():
                raise ValueError('新卷名称冲突')
            run('docker','volume','create','--label','fdm.operation='+key,vol)
        def stage(*cmd,extra=(),capture=False):
            return run('docker','run','--rm','--user','frappe','-w',BENCH,
                       *volume(bench,BENCH),*volume(bench+'_assets',SITES),*extra,'--entrypoint',cmd[0],plan['image'],*cmd[1:],capture=capture)
        stage(BENCH+'/env/bin/python','-c',COPY_APPS,*plan['extras'],extra=volume(plan['old']['bench'],'/fdm-old',True))
        if plan['extras']:
            helptext=stage('bench','setup','requirements','--help',capture=True)
            for app in plan['extras']:
                if app==plan.get('stage_app'):
                    stage('git','-C','apps/'+app,'fetch',plan['remote'],plan['ref'])
                    if stage('git','-C','apps/'+app,'rev-parse','FETCH_HEAD^{commit}',capture=True).strip()!=plan['pin']:
                        raise ValueError('目标 APP 提交漂移')
                    stage('git','-C','apps/'+app,'checkout','--detach',plan['pin'])
                stage('bench',*requirements_args(helptext,app))
                if stage('git','-C','apps/'+app,'rev-parse','HEAD',capture=True).strip()!=plan.get('expected_revisions',plan['revisions'])[app]:
                    raise ValueError('第三方 APP 提交不匹配: '+app)
        stage('uv','pip','check','--python',BENCH+'/env/bin/python')
        # Official images already ship matching compiled assets. Keep them
        # when there are no additional apps, including on subsequent starts.
        if not plan['extras'] and stage('sh','-c','test -s assets/assets.json && echo baked || true',capture=True).strip()=='baked':
            stage('cp','-a','assets','sites/assets')
        else:
            stage('bench','build')
        versions=version_map(stage('bench','version',capture=True))
        if versions!=plan['target']: raise ValueError('暂存 Bench 实际版本与计划不符')
        return bench,sites

    def clone_sites(self,plan,bench,sites):
        run('docker','run','--rm','--network','none','--user','0','-w',BENCH,
            *volume(bench,BENCH,True),*volume(bench+'_assets',SITES,True),*volume(plan['old']['sites'],'/fdm-sites',True),
            *volume(sites,'/fdm-next'),'--entrypoint','sh',plan['image'],'-ec',COPY_SITES)


    def core_snapshot(self,record):
        snapshot=self.root/'core-snapshots'/record['id']
        snapshot.mkdir(mode=0o700,parents=True)
        for name in CONFIG:
            write(snapshot/name,(self.root/name).read_text())
        hashes={n:digest(snapshot/n) for n in CONFIG}
        self.operation_record(record,config_hashes=hashes)

    def previous_core(self,record):
        folder=self.root/'core-snapshots'/record['id']
        old=record['plan']['old']
        for name in CONFIG:
            path=folder/name
            if path.is_symlink() or digest(path)!=record['config_hashes'][name]:
                raise ValueError('升级前配置快照已变化')
        state=normalize(json.loads((folder/'state.json').read_text()))
        if state['site']!=self.c['site'] or state['project']!=self.c['project']:
            raise ValueError('站点或 Compose 项目标识不匹配')
        for name in ('bench','sites'):
            run('docker','volume','inspect',old[name],capture=True)
        actual=run('docker','image','inspect','--format','{{.Id}}',old['reference'],capture=True).strip()
        if actual!=old['image']: raise ValueError('原镜像不存在或标签已经移动')
        return folder,state

    def start_core(self,expected):
        self.dc('config','--quiet')
        self.dc('up','-d','--no-deps','--force-recreate','backend')
        self.wait_services([])
        actual=self.core_layout()
        for key in ('image','bench','sites','versions','cli'):
            if expected[key]!=actual[key]: raise ValueError('切换后核验失败: '+key)
        self.exec('uv','pip','check','--python',BENCH+'/env/bin/python')

    def revert_core(self,source):
        snapshot,state=self.previous_core(source)
        for name in CONFIG: write(self.root/name,(snapshot/name).read_text())
        self.c=state
        self.start_core(source['plan']['old'])
        if self.revisions()!=source['plan']['revisions']: raise ValueError('旧 Bench 源码漂移')

    def stage_app(self,app,tag,apply):
        from .base import valid
        valid(app,r'[a-z][a-z0-9_]*')
        valid(tag,r'v?\d+\.\d+\.\d+')
        if app in ('frappe','erpnext'): raise ValueError('核心 APP 请使用 core upgrade')
        old=self.core_layout()
        revisions=self.revisions()
        installed=self.installed_apps()
        if app not in installed or set(revisions)!=set(old['versions']): raise ValueError('核对已安装 APP')
        extras=sorted(set(revisions)-{'frappe','erpnext'})
        for name in extras:
            if not re.fullmatch('[0-9a-f]{40}',revisions[name]) or self.app_git(name,'status','--porcelain'):
                raise ValueError('要求第三方 APP 具有干净的 Git 工作区')
        remote=next((r for r in ('upstream','origin') if r in self.app_git(app,'remote').split()),None)
        if not remote or release_number(tag)<=release_number(old['versions'][app]): raise ValueError('请指定更高的正式版本及有效远程仓库')
        ref='refs/tags/'+tag
        plans={app:(remote,ref)}
        order,_,pins=self.dependency_plan([app],list(revisions),set(installed),{},tag,'update',plans,preview=True)
        if set(order)-set(installed) or set(pins)!={app}: raise ValueError('请先安装并验证缺少的依赖')
        info=json.loads(run('docker','image','inspect',old['image'],capture=True))[0]
        image=next((r for r in info['RepoDigests'] if r.startswith(self.c['image']+'@sha256:')),None)
        if not image: raise ValueError('镜像缺少摘要')
        target=dict(old['versions'])
        target[app]=tag.lstrip('v')
        plan=dict(old=old,target=target,tag=self.c['tag'],cli=old['cli'],image=image,image_id=old['image'],
                  extras=extras,installed=installed,revisions=revisions,stage_app=app,ref=ref,remote=remote,
                  pin=pins[app],expected_revisions={**revisions,app:pins[app]})
        if apply: self.core_upgrade(self.c['tag'],app_plan=plan)
        return dict(app=app,versions=target,commit=pins[app],applied=apply)

    def core_upgrade(self,tag,preview=False,app_plan=None):
        plan=app_plan or self.core_plan(tag,preview)
        if preview: return
        phrase='UPGRADE '+self.c['site']+' '+tag
        if not app_plan and input('输入 '+phrase+' 确认切换并迁移: ')!=phrase: raise ValueError('已取消')
        record=dict(action='core_upgrade',plan=plan,site=self.c['site'],site_changed=False)
        # Build in isolation. A failed build leaves both the running site and its history intact.
        record['id']=str(time.time_ns())
        bench,sites=self.stage_bench(plan,record['id'])
        record['target_layout']=dict(bench=bench,sites=sites,image=plan['image_id'],
                                     versions=plan['target'],cli=plan['cli'])
        if self.core_layout()!=plan['old'] or self.revisions()!=plan['revisions'] or self.installed_apps()!=plan['installed']:
            raise ValueError('准备期间部署已变化')
        with self.maintenance(record):
            self.operation_record(record,phase='core_snapshot')
            checkpoint=Path(record['backup'])
            if json.loads((checkpoint/'apps-lock.json').read_text())!=plan['revisions']:
                raise ValueError('保护备份的版本记录不匹配')
            self.operation_record(record,manifest_hash=digest(checkpoint/'manifest.json'))
            self.core_snapshot(record)
            self.previous_core(record)
            self.operation_record(record,phase='clone_sites')
            if any(self.app_git(n,'status','--porcelain') for n in plan['extras']):
                raise ValueError('准备期间第三方 APP 有新修改')
            self.clone_sites(plan,bench,sites)
            self.operation_record(record,phase='switch_core',switch_started=True)
            write(self.root/'persistent.json',json.dumps(make_override(plan['image'],bench,sites),indent=2))
            self.c['tag']=tag
            self.save()
            self.start_core(record['target_layout'])
            if self.installed_apps()!=plan['installed']: raise ValueError('切换后站点 APP 不一致')
            self.operation_record(record,phase='migrate',site_changed=True,migration_started=True)
            self.site('migrate')
            self.operation_record(record,phase='core_verify',migration_completed=True)
            self.site('clear-cache')
            self.site('clear-website-cache')
            if self.installed_apps()!=plan['installed']: raise ValueError('迁移后 APP 清单异常')
        print('核心升级完成，保留旧卷。操作编号:',record['id'])

    def core_rollback_plan(self,key):
        source=operation_by_id(self.root,key)
        if source!=json.loads((self.root/'operation.json').read_text()) or source.get('action')!='core_upgrade':
            raise ValueError('仅能回退最近一次核心升级')
        if source.get('status') not in ('completed','failed','in_progress') or not source.get('switch_started'):
            raise ValueError('未切换核心或已恢复')
        plan=source['plan']
        _,state=self.previous_core(source)
        current=self.core_layout()
        if any(current[k]!=v for k,v in source['target_layout'].items()):
            raise ValueError('当前核心版本或数据卷与升级记录不一致')
        if self.installed_apps()!=plan['installed']: raise ValueError('APP 清单已变化')
        revisions=self.revisions()
        if set(revisions)!=set(plan['revisions']): raise ValueError('源码清单已变化')
        for n in plan['extras']:
            if revisions.get(n)!=plan.get('expected_revisions',plan['revisions'])[n] or self.app_git(n,'status','--porcelain'):
                raise ValueError('第三方 APP 已变化: '+n)
        folder=resolve_backup(backup_root(self),Path(source['backup']).name)
        m,_,roles=verify_backup(folder)
        if (digest(folder/'manifest.json')!=source['manifest_hash'] or m.get('kind')!='checkpoint'
                or m['site']!=state['site'] or m['image']!=state['image']+':'+state['tag']
                or json.loads((folder/'apps-lock.json').read_text())!=plan['revisions']
                or json.loads((folder/'installed-apps.json').read_text())!=plan['installed']):
            raise ValueError('配套备份已变化')
        self.check_restore_keys(folder,roles)
        print('回退到:',state['tag'],'配套备份:',folder.name)
        if site_write_started(source): print('迁移已开始，必须指定 --restore-backup，会覆盖数据库和附件。')
        return source,folder,m,roles

    def core_rollback(self,key,preview=False,restore_backup=False):
        source,folder,m,roles=self.core_rollback_plan(key)
        if preview: return
        database=site_write_started(source)
        if database!=restore_backup: raise ValueError('迁移后必须指定 --restore-backup，迁移前禁止数据库覆盖')
        phrase=('RESTORE ' if database else 'ROLLBACK ')+self.c['site']+' '+key
        if input('输入 '+phrase+' 确认回退: ')!=phrase: raise ValueError('取消回退')
        if self.core_rollback_plan(key)[0]!=source: raise ValueError('操作记录已变化')
        record=dict(action='core_rollback',source_id=key,site=self.c['site'],site_changed=False,manual_check=True)
        with self.maintenance(record):
            self.operation_record(record,phase='switch_previous')
            self.revert_core(source)
            if database:
                if verify_backup(folder)[0]!=m: raise ValueError('回退期间备份已变化')
                self.check_restore_keys(folder,roles)
                self.restore_payload(record,folder,m,roles)
            if self.installed_apps()!=source['plan']['installed']: raise ValueError('旧站点 APP 不匹配')
            self.site('clear-cache')
            self.site('clear-website-cache')
            if source['status']!='completed':
                record['running_before']=source['running_before']
                record['maintenance_before']=source['maintenance_before']
        print('已回退核心版本，升级后的卷保留。')
