#!/usr/bin/env python3
import shutil
import ast
import tempfile
import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path as P
from fdm_lib import base
from fdm_lib.config import migrate
from fdm_lib.readiness import readiness
from fdm_lib.core import core_parser
from fdm_lib.base import (
    COMMAND_TIMEOUT,
    SERVICES,
    ask,
    digest,
    run,
    secret,
    valid,
    write,
)
from fdm_lib.runtime import (
    LockTimeout,
    acknowledge,
    audit,
    command_timeout,
    event_limit,
    guard_mutation,
    unresolved,
    history,
    interrupted,
    lock_holders,
    lock_timeout,
    operation_by_id,
    operation_history,
    operation_lock,
    recovery_required,
    service_issues,
    site_write_started,
    tracked,
)
from fdm_lib.apps import (
    AppManager,
    BUILTIN_CAT,
    CAT,
    CompatibilityError,
    NeedRelease,
    asset_scope,
    canonical_url,
    choose_ref,
    declared_dependencies,
    dependency_order,
    discover_repo,
    load_registry,
    normalize_install_sources,
    online_search,
    register_source,
    registry_command,
    registry_url,
    release_number,
    remote_metadata,
    requirements_args,
    resolve_ref,
    stable_tags,
)
from fdm_lib.backups import (
    BACKUP_ID,
    BACKUP_SUFFIXES,
    BackupManager,
    TARGET_MARKER,
    backup_batches,
    backup_folders,
    backup_parser,
    backup_root,
    copy_backup,
    list_backups,
    manage_backup,
    positive,
    prune_backups,
    read_manifest,
    resolve_backup,
    schedule_backup,
    select_backup,
    target_directory,
    validate_v3,
    verify_backup,
)
from fdm_lib.recovery import (
    RecoveryManager,
)
from fdm_lib.deployment import (
    Deployment,
)

from fdm_lib.sites import site_parser, site_name

VERSION="2.0.0"

TOOL_REPO = 'https://github.com/jevonszhou/frappe-docker-manager.git'

def tool_version(source):
    tree=ast.parse(source)
    for node in tree.body:
        if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='VERSION' for t in node.targets):
            value=ast.literal_eval(node.value)
            if isinstance(value,str) and re.fullmatch(r'\d+\.\d+\.\d+(?:-(?:alpha|beta|rc))?',value): return value
    raise ValueError('远程源码缺少有效版本号')

def tool_version_key(value):
    base,_,suffix=value.partition('-')
    return (*map(int,base.split('.')),{'alpha':0,'beta':1,'rc':2,'':3}[suffix])

def tool_git(*args, capture=False):
    return subprocess.run(['git',*map(str,args)],check=True,text=True,stdout=subprocess.PIPE if capture else None,timeout=180,env={**os.environ,'GIT_TERMINAL_PROMPT':'0'}).stdout

def self_update(check=False, yes=False, channel="main"):
    # Dedicated checkout; never touch the deployment repository or data volumes.
    cache=P.home()/'.local/share/fdm'; cache.mkdir(parents=True,exist_ok=True,mode=0o700)
    repo=cache/'source'
    with operation_lock(cache,30):
        if not repo.exists():
            with tempfile.TemporaryDirectory(dir=cache) as temp:
                staged=P(temp)/'source'
                tool_git('clone','--branch','main','--single-branch',TOOL_REPO,staged)
                staged.rename(repo)
        if tool_git('-C',repo,'rev-parse','--show-toplevel',capture=True).strip()!=str(repo.resolve()): raise ValueError('工具源码目录不是独立 Git 仓库')
        if tool_git('-C',repo,'remote','get-url','origin',capture=True).strip()!=TOOL_REPO: raise ValueError('工具仓库 origin 不匹配')
        if tool_git('-C',repo,'status','--porcelain',capture=True).strip(): raise ValueError('工具源码存在本地修改，请人工处理')
        if tool_git('-C',repo,'branch','--show-current',capture=True).strip()!='main': raise ValueError('工具源码不在 main 分支')
        ref='main'
        if channel=='stable':
            tags=tool_git('-C',repo,'ls-remote','--tags','--refs','origin',capture=True)
            stable=[line.split()[1][10:] for line in tags.splitlines() if re.fullmatch(r'refs/tags/v\d+\.\d+\.\d+',line.split()[1])]
            if not stable: raise ValueError('未找到正式版本标签')
            ref='refs/tags/'+max(stable,key=lambda t:tool_version_key(t[1:]))
        tool_git('-C',repo,'fetch','origin',ref)
        commit=tool_git('-C',repo,'rev-parse','FETCH_HEAD^{commit}',capture=True).strip()
        source=tool_git('-C',repo,'show',commit+':fdm.py',capture=True)
        remote=tool_version(source)
        if channel=='stable' and ref!='refs/tags/v'+remote: raise ValueError('标签与源码版本不符')
        print(f'当前版本：{VERSION}；GitHub {ref}：{remote}；Commit：{commit}')
        if tool_version_key(remote)<=tool_version_key(VERSION):
            print('没有更高版本；不覆盖当前工具。'); return
        if check: print('发现更新，可执行 fdm self-update'); return
        if not yes and (not sys.stdin.isatty() or input('信任上述仓库并升级工具？[y/N]: ').strip().lower()!='y'):
            print('取消升级'); return
        tool_git('-C',repo,'merge','--ff-only',commit)
        if tool_git('-C',repo,'rev-parse','HEAD',capture=True).strip()!=commit: raise ValueError('源码 Commit 不一致')
        if (repo/'fdm.py').read_text()!=source: raise ValueError('源码内容不一致')
        compile(source,str(repo/'fdm.py'),'exec')
        subprocess.run(['sh',str(repo/'install.sh')],check=True,cwd=repo,timeout=180)
        print('工具升级完成；请执行 fdm --version')

def doctor(root, lock_only=False):
    path=root/'.lock'
    print('部署目录：',root)
    print('持锁 PID：',lock_holders(path) if path.exists() else '无锁文件')
    pending=root/'pending.json'
    try:
        with operation_lock(root,0):
            print('独占锁检查：可获取')
            if lock_only:
                return 0
            failed=False
            if pending.exists():
                item=json.loads(pending.read_text())
                print('待确认操作：',item['command'],item['id'])
                failed=True
            last=root/'operation.json'
            if last.exists():
                record=json.loads(last.read_text())
                print('最近维护操作：',record.get('id'),record.get('status'),record.get('phase'))
                if recovery_required(record):
                    failed=True
                    print('APP 维护保护中，请执行 fdm recover --dry-run')
                failed |= record.get('status') in ('in_progress','recovering') or bool(record.get('manual_check'))
            for item in unresolved(root):
                failed=True
                print('待解决操作',item.get('site',''),item['id'],item.get('phase'))
            m=Manager(root)
            if not m.c:
                print('尚未初始化')
                return 1
            issues=m.health(SERVICES)
            print('Compose：',', '.join(issues) or '运行正常')
            failed |= bool(issues)
            if not issues:
                config=json.loads(m.exec('cat','sites/'+m.c['site']+'/site_config.json',capture=True))
                if config.get('maintenance_mode',0) not in (0,'0'):
                    print('站点处于维护模式或状态未知')
                    failed=True
                else:
                    m.ping()
                    print('站点 HTTP ping 正常')
            return int(failed)
    except LockTimeout:
        print('独占锁检查：占用中')
        try:
            item=json.loads(pending.read_text())
            print('写操作记录：',item['command'],item['id'])
        except FileNotFoundError:
            pass
        return 1



class Manager(Deployment):
    version=VERSION

def main():
    p=argparse.ArgumentParser(description='Frappe Docker Manager '+VERSION)
    p.add_argument('--version',action='version',version='Frappe Docker Manager '+VERSION)
    p.add_argument('--root',default=os.environ.get('FDM_ROOT','~/gitops/frappe'))
    p.add_argument('--lock-timeout',type=lock_timeout,default=30,help='操作锁等待秒数（默认 30）')
    p.add_argument('--debug',action='store_true',help='显示异常调用位置（不输出命令参数）')
    p.add_argument('--command-timeout',type=command_timeout,default=os.environ.get('FDM_COMMAND_TIMEOUT','3600'),help='每条部署外部命令的超时秒数，默认 3600')
    p.add_argument('--site',type=site_name,help='临时指定站点，放在子命令前')
    sub=p.add_subparsers(dest='cmd',required=True)
    hist=sub.add_parser('history',help='命令事件或维护操作记录')
    hist.add_argument('--limit',type=event_limit,default=20)
    hist.add_argument('--operations',action='store_true')
    hist.add_argument('--show',metavar='ID')
    hist.add_argument('--app')
    hist.add_argument('--status')
    sub.add_parser('readiness',help='逐站检查上线条件').add_argument('--max-age-hours',type=int,default=24)
    sub.add_parser('doctor').add_argument('--lock-only',action='store_true')
    sub.add_parser('acknowledge',help='确认已人工核查中断的操作').add_argument('id')
    i=sub.add_parser('install'); i.add_argument('--mode',choices=['official','custom','persistent'],default='official')
    for n in ['start','stop','restart','status','list','available','version']: sub.add_parser(n)
    for n in ['app-install','app-uninstall']: sub.add_parser(n).add_argument('apps',nargs='+')
    backup_parser(sub)
    core_parser(sub)
    site_parser(sub)
    config=sub.add_parser('config').add_subparsers(dest='action',required=True)
    config.add_parser('migrate').add_argument('--dry-run',action='store_true')
    r=sub.add_parser('restore'); r.add_argument('folder'); r.add_argument('--from-dir'); r.add_argument('--dry-run',action='store_true'); sub.add_parser('verify-backup').add_argument('folder'); sub.add_parser('update').add_argument('--tag',default='')
    app=sub.add_parser('app'); actions=app.add_subparsers(dest='action',required=True)
    for action in ('install','update','uninstall','remove'):
        q=actions.add_parser(action); q.add_argument('names',nargs='*'); q.add_argument('--ref','--tag','--branch',dest='ref'); q.add_argument('--dirty',choices=['ask','abort','stash','backup'],default='ask'); q.add_argument('--all',action='store_true'); q.add_argument('--latest',action='store_true',help='自动选择兼容正式标签')
        if action=='update':
            q.add_argument('--dry-run',action='store_true',help='仅预检版本和依赖')
        if action in ('update','install'):
            q.add_argument('--assets',choices=('auto','app'),default='auto',help='自动判断或强制按 APP 构建')
    rb=actions.add_parser('rollback',help='回滚最近一次持久化 APP 更新')
    rb.add_argument('id')
    rb.add_argument('--dry-run',action='store_true')
    rb.add_argument('--restore-backup',action='store_true',help='恢复对应更新前数据库和附件')
    reg=actions.add_parser('registry').add_subparsers(dest='registry_action',required=True)
    reg.add_parser('list')
    add=reg.add_parser('add'); add.add_argument('name'); add.add_argument('url')
    reg.add_parser('remove').add_argument('name')
    for action in ('releases','branches','search'): actions.add_parser(action).add_argument('name')
    sub.add_parser('migrate')
    recovery=sub.add_parser('recover',help='恢复满足安全检查的安装或更新服务')
    recovery.add_argument('--dry-run',action='store_true')
    recovery.add_argument('--resolve',metavar='ID',help='人工修复后核实并标记完成')
    check=sub.add_parser('check-update',help='检查 GitHub 工具版本')
    su=sub.add_parser('self-update',help='从 GitHub 更新工具'); su.add_argument('--yes',action='store_true')
    for parser in (check,su): parser.add_argument('--channel',choices=('stable','main'),default='stable')
    from fdm_lib.operations import configure, execute
    configure(sub)
    a=p.parse_args()
    a.site_app=a.cmd in ('app-install','app-uninstall') or (a.cmd=='app' and a.action in ('install','uninstall'))
    if a.site and not (a.site_app or a.cmd in ('backup','restore','list','migrate','recover') or
                       (a.cmd=='site' and a.action in ('clone','export'))):
        p.error('此操作不能指定 --site')
    base.COMMAND_TIMEOUT=a.command_timeout
    if a.cmd in ('check-update','self-update'): return self_update(a.cmd=='check-update',getattr(a,'yes',False),a.channel)
    if a.cmd=='verify-backup':
        _,batch,roles=verify_backup(a.folder); print('校验通过: '+batch); print(json.dumps(roles,ensure_ascii=False,indent=2)); return
    root=P(a.root).expanduser().resolve(); root.mkdir(parents=True,mode=0o700,exist_ok=True)
    os.umask(0o077)
    if hasattr(a,'ops'): return execute(Manager,root,a)
    if a.cmd=='history':
        if a.show or a.operations or a.app or a.status: return operation_history(root,a)
        return history(root,a.limit)
    if a.cmd=='readiness':
        if not 1<=a.max_age_hours<=8760: p.error('备份时限必须为 1 到 8760 小时')
        with operation_lock(root,a.lock_timeout,shared=True):
            m=Manager(root)
            if not m.c: raise ValueError('尚未初始化')
            return readiness(m,a.max_age_hours)
    if a.cmd=='doctor': return doctor(root,a.lock_only)
    if getattr(a,'dry_run',False):
        with operation_lock(root,a.lock_timeout,shared=True):
            return dispatch(root,a)
    if a.cmd=='backup' and (a.task in ('status','list','show','health','verify') or (a.task=='prune' and not a.apply)):
        with operation_lock(root,a.lock_timeout,shared=True):
            return dispatch(root,a)
    readonly=(a.cmd=='site' and (a.action=='list' or (a.action=='domains' and a.mode=='show'))) or (a.cmd=='core' and a.action=='status') or a.cmd in ('status','list','available','version') or (
        a.cmd=='app' and (a.action in ('search','releases','branches') or
                          (a.action=='registry' and a.registry_action=='list')))
    with operation_lock(root,a.lock_timeout,shared=readonly):
        if a.cmd=='acknowledge':
            return acknowledge(root,a.id)
        name=a.cmd+' '+a.action if a.cmd in ('app','config','core','site') else a.cmd
        a.write_deployment=not readonly
        if a.cmd=='backup': name+=' '+(a.task or 'run')
        if not readonly: guard_mutation(root,a)
        with tracked(root,name,readonly):
            return dispatch(root,a)


def dispatch(root,a):
    load_registry(root)
    if a.cmd=='app' and a.action=='search':
        urls=online_search(a.name)
        print('\n'.join(urls) if urls else '未找到同名公开仓库')
        return
    if a.cmd=='app' and a.action=='registry': return registry_command(root,a.registry_action,getattr(a,'name',None),getattr(a,'url',None))
    if a.cmd=='app' and a.action in ('releases','branches'):
        if a.name not in CAT: raise ValueError('未知 APP: '+a.name)
        url=CAT[a.name][0]
        if a.action=='releases': print('\n'.join(stable_tags(url)))
        else: print(run('git','ls-remote','--heads',url,capture=True),end='')
        return
    m=Manager(root)
    if a.cmd=='install': return m.install(a.mode)
    if not m.c: raise ValueError('尚未初始化')
    if a.cmd=='config': return migrate(m,a.dry_run)
    if getattr(a,'write_deployment',False) and m.state.exists():
        migrate(m)
    if a.cmd=='recover' and getattr(a,'site',None):
        return m.resolve_site(a.site,a.resolve,a.dry_run)
    if a.cmd=='site': return m.manage_sites(a)
    if getattr(a,'site_app',False) or a.cmd in ('list','backup','restore','migrate'):
        chosen=getattr(a,'site',None) or (m.c['site'] if getattr(a,'scheduled_target',None) else m.selected())
        if a.cmd=='backup' and (a.task in ('list','show','status','unschedule','copy','init-target') or
                                (a.task=='verify' and not a.deep)):
            m.c=dict(m.c,site=site_name(chosen))
        elif a.cmd!='backup' or chosen!=m.c['site'] or getattr(a,'site',None) or a.task in ('prune','health','verify') or getattr(a,'keep',None):
            names=m.site_names()
            m.scope(chosen,names)
            if (not m.multi and a.cmd!='backup' and getattr(a,'write_deployment',False)
                    and unresolved(root)):
                raise ValueError('仍有站点待核查，禁止退回单站点共享维护流程')
            print('目标站点:',chosen)
            if m.multi and getattr(a,'site_app',False):
                if (getattr(a,'ref',None) or getattr(a,'latest',False) or getattr(a,'all',False)
                        or getattr(a,'assets','auto')!='auto' or getattr(a,'dirty','ask')!='ask'):
                    raise ValueError('共享 Bench 只支持已部署 APP，不支持变更源码、版本或资源')
                if a.cmd=='app': return m.scoped_app(a.action,a.names)
                return m.scoped_app(a.cmd[4:],a.apps)
            if m.multi and a.cmd=='migrate':
                with m.site_guard(dict(action='site_migrate',site=chosen)): m.site('migrate')
                return
    if a.cmd=='core':
        if a.action=='status':
            print(json.dumps(m.core_layout(),indent=2))
            return
        if a.action=='upgrade': return m.core_upgrade(a.tag,a.dry_run)
        if a.action=='rollback': return m.core_rollback(a.id,a.dry_run,a.restore_backup)
    if a.cmd in ['start','stop','restart','status']: return m.dc(*{'start':['up','-d'],'stop':['stop'],'restart':['restart'],'status':['ps']}[a.cmd])
    if a.cmd=='app':
        if a.action=='rollback': return m.rollback(a.id,a.dry_run,a.restore_backup)
        names=a.names
        if a.all and (a.action!='update' or names or a.ref): raise ValueError('--all 仅支持不指定 APP 和版本的更新')
        if a.latest and (a.action not in ('install','update') or a.ref or any('@' in n for n in names)):
            raise ValueError('--latest 仅用于安装或更新且不可同时指定版本')
        if a.action=='update' and a.ref and len(names)!=1: raise ValueError('--ref 仅支持单个目标 APP')
        if a.action=='update' and a.latest: a.ref='latest'
        if a.all and a.action=='update': names=[n for n,r in m.revisions().items() if n!='frappe' and not r.startswith('image:')]
        if not names: raise ValueError('请指定 APP')
        if m.c['mode']!='persistent' and a.action in ('install','uninstall'):
            if a.ref or a.latest or getattr(a,'assets','auto')!='auto' or any('@' in n for n in names): raise ValueError('镜像模式不支持指定 APP 版本')
            return m.image_app(a.action,names)
        if a.action=='install': names=normalize_install_sources(root,names)
        return m.dynamic(a.action,names,a.ref,a.dirty,getattr(a,'dry_run',False),getattr(a,'assets','auto'))
    if a.cmd=='recover': return m.recover(a.dry_run,a.resolve)
    if a.cmd=='migrate':
        m.app_site()
        with m.maintenance(): m.site('migrate')
        return
    if a.cmd=='backup': return manage_backup(m,a)
    if a.cmd=='restore':
        folder=a.folder
        if a.from_dir or folder=='latest' or re.fullmatch(BACKUP_ID,folder):
            base=target_directory(m,a.from_dir)[0] if a.from_dir else backup_root(m)
            folder=resolve_backup(base,folder)
        return m.restore(folder,a.dry_run)
    if a.cmd=='update':
        if m.c['mode']=='persistent' and a.tag:
            raise ValueError('持久化镜像升级请用 fdm core upgrade --tag TAG --dry-run')
        if m.c['mode']=='persistent': return m.dynamic('update',[n for n,r in m.revisions().items() if n!='frappe' and not r.startswith('image:')])
        return m.update(a.tag)
    if a.cmd=='list': return m.site('list-apps')
    if a.cmd=='available': return m.dc('exec','-T','backend','ls','apps')
    if a.cmd=='version': return m.bench('version')
    if a.cmd=='app-install':
        if m.c['mode']=='persistent':
            if len(a.apps)==2 and re.match(r'^(version-|v[0-9])',a.apps[1]): return m.dynamic('install',[a.apps[0]],a.apps[1])
            return m.dynamic('install',a.apps)
        return m.image_app('install',a.apps)
    if a.cmd=='app-uninstall':
        if m.c['mode']=='persistent': return m.dynamic('uninstall',a.apps)
        return m.image_app('uninstall',a.apps)
if __name__=='__main__':
    try:
        result=main()
        if isinstance(result,int): sys.exit(result)
    except KeyboardInterrupt:
        print('操作中断，请运行 fdm doctor 核实状态。',file=sys.stderr)
        sys.exit(130)
    except (ValueError,RuntimeError,OSError,KeyError,subprocess.CalledProcessError,subprocess.TimeoutExpired) as e:
        if isinstance(e,subprocess.TimeoutExpired):
            print('命令超时，容器内任务可能仍在执行。请先运行 fdm doctor，勿立即重试。',file=sys.stderr)
        if '--debug' in sys.argv:
            import traceback
            for frame in traceback.extract_tb(e.__traceback__):
                print(f'{frame.filename}:{frame.lineno} {frame.name}',file=sys.stderr)
        print('操作失败；请检查日志和部署状态，勿删除数据卷。 '+(str(e) if isinstance(e,(ValueError,RuntimeError)) else type(e).__name__),file=sys.stderr); sys.exit(1)
