import contextlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path as P
from fdm_lib.base import (
    SERVICES,
    digest,
    valid,
    write,
)
from fdm_lib.runtime import (
    interrupted,
    unresolved,
    is_site_operation,
    operation_by_id,
    recovery_required,
    service_issues,
    site_write_started,
)
from fdm_lib.apps import (
    requirements_args,
)
from fdm_lib.backups import (
    backup_root,
    read_manifest,
    resolve_backup,
    verify_backup,
)

class RecoveryManager:
    def operation_record(self, record, **changes):
        now=time.time()
        record.setdefault('id',str(time.time_ns()))
        record.setdefault('started',now)
        record.update(changes,time=now)
        event={k:record[k] for k in ('time','phase','status','current_app') if k in record}
        record.setdefault('events',[]).append(event)
        history=self.root/'operations'
        history.mkdir(mode=0o700,exist_ok=True)
        key=str(record['id'])
        if not re.fullmatch('[0-9]+',key): raise ValueError('操作编号无效')
        data=json.dumps(record,indent=2)
        latest=self.root/'operation.json'
        scoped=is_site_operation(record)
        directory=self.root/'site-recovery'
        if directory.is_symlink(): raise ValueError('站点保护目录异常')
        ticket=directory/(key+'.json')
        previous=json.loads(latest.read_text()) if latest.exists() else {}
        pinned=recovery_required(previous) and previous.get('id')!=key
        if scoped and recovery_required(record):
            directory.mkdir(mode=0o700,exist_ok=True)
            write(ticket,data)
        write(history/(key+'.json'),data)
        # Preserve an unresolved pointer even when another site succeeds.
        if not (scoped and pinned): write(latest,data)
        if scoped and not recovery_required(record): ticket.unlink(missing_ok=True)

    def health(self, required):
        return service_issues(self.dc('ps','--all','--format','json',capture=True),required)

    def wait_services(self, services, seconds=60):
        deadline=time.monotonic()+seconds
        while True:
            issues=self.health({'backend',*services})
            if not issues:
                return
            remaining=deadline-time.monotonic()
            if remaining<=0:
                raise RuntimeError('服务未就绪：'+', '.join(issues))
            time.sleep(min(2,remaining))

    def ping(self):
        import http.client
        conn=http.client.HTTPConnection('127.0.0.1',int(self.c['port']),timeout=5)
        try:
            conn.request('GET','/api/method/ping',headers={'Host':self.c['site']})
            response=conn.getresponse()
            payload=json.loads(response.read(4096)) if response.status==200 else None
            if not isinstance(payload,dict) or payload.get('message')!='pong':
                raise RuntimeError('站点 ping 响应异常')
        except http.client.HTTPException as exc:
            raise RuntimeError('站点 HTTP 协议错误') from exc
        finally:
            conn.close()

    def resume_services(self,record,restart=True):
        if restart: self.dc('restart','backend')
        services=record['running_before']
        if services:
            if record.get('action') in ('image_update','core_upgrade','core_rollback'):
                self.dc('up','-d','--no-deps',*services)
            else:
                self.dc('start',*services)
        if record.get('verify_services'):
            self.wait_services(services)
        self.site('set-maintenance-mode','on' if record['maintenance_before'] else 'off')

    def app_git(self,name,*args):
        valid(name,r'[a-z][a-z0-9_]*')
        return (self.exec('git','-C','apps/'+name,*args,capture=True) or '').strip()

    def update_snapshot(self,record,plans,dirty):
        key=record['id']
        checkpoint=P(record['backup'])
        manifest=read_manifest(checkpoint)
        if (manifest.get('kind')!='checkpoint' or manifest.get('mode')!='persistent'
                or manifest.get('schema_version')!=3 or manifest.get('id')!=checkpoint.name
                or manifest['site']!=record['site']
                or json.loads((checkpoint/'apps-lock.json').read_text())!=record['revisions_before']
                or json.loads((checkpoint/'installed-apps.json').read_text())!=record['installed_before']):
            raise ValueError('保护备份与更新前基线不一致')
        apps={}
        for n in record['apps']:
            if n not in plans: continue
            old=record['revisions_before'][n]
            if self.app_git(n,'rev-parse','HEAD')!=old:
                raise ValueError('快照前源码已变化: '+n)
            changed=bool(self.app_git(n,'status','--porcelain'))
            if changed!=(n in dirty): raise ValueError('快照前工作区已变化: '+n)
            branch=self.app_git(n,'branch','--show-current')
            self.app_git(n,'update-ref','refs/fdm/'+key+'/before',old,'')
            apps[n]=dict(old=old,new=record['pins'][n],branch=branch,dirty=changed)
        payload={k:record[k] for k in ('id','site','installed_before','revisions_before','running_before','maintenance_before')}
        payload.update(schema=1,changes=apps,backup_id=checkpoint.name,
                       manifest_hash=digest(checkpoint/'manifest.json'))
        directory=self.root/'snapshots'
        directory.mkdir(mode=0o700,exist_ok=True)
        path=directory/(key+'.json')
        if path.exists(): raise ValueError('快照已存在')
        write(path,json.dumps(payload,indent=2))
        self.operation_record(record,phase='snapshot_saved',snapshot_hash=digest(path))
        print('更新快照:',key,'保护备份:',checkpoint.name,flush=True)
        return apps

    def rollback_plan(self,key):
        record=operation_by_id(self.root,key)
        if record!=json.loads((self.root/'operation.json').read_text()):
            raise ValueError('仅允许回滚最近一次维护操作，禁止跨操作回退')
        if record.get('action')!='update' or record.get('status') not in ('completed','failed','in_progress'):
            raise ValueError('当前记录不是可回滚的 APP 更新')
        if self.c['mode']!='persistent' or self.c['site']!=record['site']:
            raise ValueError('站点或部署模式不符')
        snapshot=self.root/'snapshots'/(key+'.json')
        if snapshot.is_symlink() or not snapshot.is_file() or digest(snapshot)!=record.get('snapshot_hash'):
            raise ValueError('快照缺失或已变化')
        snap=json.loads(snapshot.read_text())
        for field in ('id','site','installed_before','revisions_before','maintenance_before','running_before'):
            if snap[field]!=record[field]: raise ValueError('快照与操作记录不符')
        if snap['schema']!=1 or set(snap['changes'])!=set(record['apps']):
            raise ValueError('更新包含新增依赖或安装操作，不能自动回滚')
        if site_write_started(record) and set(record['git_changes'])!=set(snap['changes']):
            raise ValueError('站点已变化且源码操作不完整，需人工恢复')
        folder=resolve_backup(backup_root(self),snap['backup_id'])
        if digest(folder/'manifest.json')!=snap['manifest_hash']:
            raise ValueError('配套备份清单已变更')
        m,_,roles=verify_backup(folder)
        if (m.get('schema_version')!=3 or m.get('kind')!='checkpoint' or m['mode']!='persistent'
            or m['site']!=record['site'] or m['image']!=self.c['image']+':'+self.c['tag']
            or json.loads((folder/'apps-lock.json').read_text())!=snap['revisions_before']
            or json.loads((folder/'installed-apps.json').read_text())!=snap['installed_before']):
            raise ValueError('配套备份与更新快照不匹配')
        self.app_site()
        self.check_restore_keys(folder,roles)
        if self.installed_apps()!=snap['installed_before']: raise ValueError('站点 APP 已变化')
        if not isinstance(snap['maintenance_before'],bool) or not set(snap['running_before'])<=set(SERVICES[1:6]):
            raise ValueError('快照服务状态无效')
        expected=snap['revisions_before'].copy()
        changes=record['git_changes']
        if not changes or not set(changes)<=set(snap['changes']): raise ValueError('无可回滚的 Git 变更')
        for n,item in changes.items():
            original=snap['changes'][n]
            if any(item[k]!=original[k] for k in ('old','new','branch')) or item.get('stash_pending') or item.get('restored'):
                raise ValueError('源码回退状态异常: '+n)
            if original['dirty']!=bool(item.get('stash')): raise ValueError('暂存记录不完整: '+n)
            for ref,sha in [('before',item['old']),('stash',item.get('stash'))]:
                if sha and self.app_git(n,'rev-parse','refs/fdm/'+key+'/'+ref)!=sha:
                    raise ValueError('Git 快照引用不符: '+n)
            if item['branch'] and self.app_git(n,'rev-parse','refs/heads/'+item['branch'])!=item['old']:
                raise ValueError('原分支已移动: '+n)
            if self.app_git(n,'status','--porcelain'): raise ValueError('工作区存在修改，禁止覆盖: '+n)
            if self.app_git(n,'branch','--show-current'): raise ValueError('当前分支已改变: '+n)
            expected[n]=item['new']
            print(n,item['new'],'->',item['old'],'恢复 stash' if item.get('stash') else '')
        if self.revisions()!=expected: raise ValueError('当前源码版本与更新记录不符')
        helptext=self.bench('setup','requirements','--help',capture=True)
        for n in changes: requirements_args(helptext,n)
        print('配套备份:',folder.name)
        if site_write_started(record):
            print('已越过站点写入边界，必须使用 --restore-backup，备份之后的数据库和附件变更可能丢失。')
        else:
            print('未进入站点写入阶段，仅恢复代码、依赖、资源和服务。')
        return record,folder,m,roles,helptext,expected

    def rollback(self,key,dry_run=False,restore_backup=False):
        source,folder,m,roles,helptext,expected=self.rollback_plan(key)
        database=site_write_started(source)
        if dry_run: return
        if database!=restore_backup: raise ValueError('迁移或站点写入后必须指定 --restore-backup，写入前禁止覆盖数据')
        phrase=('RESTORE ' if database else 'ROLLBACK ')+self.c['site']+' '+key
        if input('输入 '+phrase+' 确认回滚: ')!=phrase: raise ValueError('取消回滚')
        if self.rollback_plan(key)[0]!=source: raise ValueError('确认期间操作记录变化')
        record=dict(action='rollback',source_id=key,site=self.c['site'],apps=source['apps'],
                    git_changes=source['git_changes'],revisions_before=expected,site_changed=False,
                    restore_checkpoint=folder.name if database else None,manual_check=True)
        with self.maintenance(record):
            self.operation_record(record,phase='rollback_check',changes_started=True)
            if self.revisions()!=expected or self.installed_apps()!=source['installed_before']:
                raise ValueError('保护备份期间源码或站点 APP 变化')
            self.rollback_checkouts(record)
            if self.revisions()!=source['revisions_before']: raise ValueError('回退后源码版本不符')
            for n in record['git_changes']:
                self.operation_record(record,phase='rollback_dependencies',current_app=n)
                self.bench(*requirements_args(helptext,n))
                self.build_assets(record,n,'app')
            self.operation_record(record,phase='rollback_check')
            self.exec('uv','pip','check','--python','/home/frappe/frappe-bench/env/bin/python')
            if database:
                if verify_backup(folder)[0]!=m: raise ValueError('配套备份已变化')
                self.check_restore_keys(folder,roles)
                self.restore_payload(record,folder,m,roles)
            self.operation_record(record,phase='rollback_cache')
            self.site('clear-cache')
            self.site('clear-website-cache')
            if self.installed_apps()!=source['installed_before']: raise ValueError('恢复后 APP 清单异常')
            if source['status']!='completed':
                record['running_before']=source['running_before']
                record['maintenance_before']=source['maintenance_before']
        print('回滚完成，请核查站点数据、附件和后台任务。')

    def rollback_checkouts(self,record):
        for name,item in reversed(list(record.get('git_changes',{}).items())):
            def git(*args):
                return (self.exec('git','-C','apps/'+name,*args,capture=True) or '').strip()
            if item.get('stash_pending'): raise ValueError('暂存操作未确认，请检查 Git stash')
            if git('status','--porcelain') or git('rev-parse','HEAD') not in (item['old'],item['new']):
                raise ValueError('工作区发生变化，需人工检查 '+name)
            branch=item['branch']
            if branch and git('rev-parse','refs/heads/'+branch)!=item['old']:
                raise ValueError('原分支已变化 '+name)
            if branch: git('checkout',branch,'--')
            else: git('checkout','--detach',item['old'])
            if item.get('stash'): git('stash','apply','--index',item['stash'])
            item['restored']=True
            self.operation_record(record,phase='rollback_git')

    def recover_pre_site(self, record):
        if record.get('error') in ('TimeoutExpired','KeyboardInterrupt') or record.get('recovery_error') in ('TimeoutExpired','KeyboardInterrupt'):
            raise ValueError('上次维护被中断，请人工检查后恢复')
        if record.get('site')!=self.c['site'] or site_write_started(record):
            raise ValueError('无法确认站点状态，禁止自动恢复')
        if record.get('action')=='update':
            if record.get('environment_changed') is not False or not record.get('rollback_verified'):
                raise ValueError('尚未确认源码及依赖安全，禁止自动恢复')
        elif record.get('action')!='install':
            raise ValueError('该操作不支持自动恢复')
        if record.get('status') not in ('in_progress','failed','recovering'):
            raise ValueError('没有可恢复的操作')
        if self.installed_apps()!=record['installed_before']:
            raise ValueError('站点 APP 清单发生变化，禁止自动恢复')
        current=self.revisions()
        if record['action']=='update' and current!=record['revisions_before']:
            raise ValueError('更新前后源码清单不同，禁止自动恢复')
        if any(current.get(n)!=rev for n,rev in record['revisions_before'].items()):
            raise ValueError('原有 APP 版本发生变化，禁止自动恢复')
        self.exec('uv','pip','check','--python','/home/frappe/frappe-bench/env/bin/python')
        self.site('clear-cache'); self.site('clear-website-cache')
        self.operation_record(record,status='recovering')
        try:
            self.resume_services(record)
            self.operation_record(record,status='recovered',phase='service_recovery',manual_check=False)
        except (Exception,KeyboardInterrupt) as exc:
            self.operation_record(record,status='failed',recovery_error=type(exc).__name__,manual_check=True)
            if interrupted(exc):
                raise
            try:
                self.site('set-maintenance-mode','on')
            finally:
                if record['running_before']: self.dc('stop',*record['running_before'])
            raise
        print('已尝试恢复原有服务，请验证网页和静态资源。',flush=True)
    def resolve_site(self,name,key,dry_run):
        matches=[r for r in unresolved(self.root) if r.get('site')==name and
                 (is_site_operation(r))]
        if not matches: raise ValueError('该站点没有独立待核查操作')
        for item in matches: print(name,item['id'],item.get('phase'),item.get('checkpoint',''))
        if not key and dry_run: return
        record=next((r for r in matches if r['id']==key),None)
        if not record: raise ValueError('请核查后用 --resolve 指定匹配的站点操作编号')
        names=self.site_names()
        self.independent(names)
        if name in names:
            self.scope(name,names)
            if 'frappe' not in self.installed_apps(): raise ValueError('无法确认站点 APP')
        elif record['action'] not in ('site_delete','site_create','site_import','site_clone'):
            raise ValueError('站点不存在')
        if dry_run: return
        phrase='RESOLVED '+name+' '+key
        if input('仅在人工核实数据、附件及任务状态后输入 '+phrase+': ')!=phrase:
            raise ValueError('取消确认')
        self.operation_record(record,status='resolved',manual_check=False,phase='manual_resolution')
        print('已解除操作保护，未更改维护、调度或邮件状态')

    def recover(self,dry_run=False,resolve=None):
        pending=unresolved(self.root)
        if pending and all(is_site_operation(r) for r in pending):
            for r in pending: print(r['site'],r['id'],r.get('phase'))
            if dry_run and not resolve: return
            raise ValueError('请使用 fdm --site NAME recover --resolve ID')
        path=self.root/'operation.json'
        if not path.exists(): raise ValueError('无操作记录')
        record=json.loads(path.read_text())
        if record.get('site')!=self.c['site']: raise ValueError('操作站点不符')
        if resolve:
            if resolve!=record.get('id') or not recovery_required(record): raise ValueError('待核查编号不匹配')
            if record['action']=='group_upgrade':
                names=self.site_names()
                if record['names']!=names: raise ValueError('站点集合发生变化')
                self.independent(names)
                from .group import each, flag_state
                if (each(self,names,lambda _:self.installed_apps())!=record['apps'] or
                        each(self,names,lambda name:flag_state(self,name))!=record['flags']):
                    raise ValueError('请核实各站点应用和维护状态')
            else: self.app_site()
            if self.health(SERVICES): raise ValueError('仍有服务异常')
            config=json.loads(self.exec('cat','sites/'+self.c['site']+'/site_config.json',capture=True))
            if config.get('maintenance_mode',0) not in (0,'0'): raise ValueError('站点仍在维护中')
            self.ping()
            self.exec('uv','pip','check','--python','/home/frappe/frappe-bench/env/bin/python')
            if dry_run: return
            phrase='RESOLVED '+self.c['site']+' '+resolve
            if input('仅在已人工修复并核实数据库和附件后输入 '+phrase+': ')!=phrase: raise ValueError('取消确认')
            self.operation_record(record,status='resolved',manual_check=False,phase='manual_resolution')
            return
        if record['action'] in ('core_upgrade','core_rollback') and not resolve:
            print('核心维护:',record['id'],record['status'],record.get('failed_phase',record.get('phase')))
            if record['action']=='core_upgrade' and record.get('switch_started') and recovery_required(record):
                print('请执行 fdm core rollback '+record['id']+' --dry-run')
            if dry_run: return
            raise ValueError('核心升级需使用 core rollback 或人工核查')
        if dry_run:
            print('操作:',record.get('id'),record['action'],record['status'],record.get('failed_phase',record.get('phase')))
            print('保护备份:',record.get('backup','无'))
            if site_write_started(record): print('站点写入可能已开始，禁止自动恢复服务。')
            if record.get('action')=='update' and record.get('snapshot_hash') and recovery_required(record):
                self.rollback_plan(record['id'])
                print('请核查后使用 fdm app rollback',record['id'])
            elif recovery_required(record): print('需要人工核查。')
            return
        if record.get('action')=='update' and recovery_required(record) and record.get('snapshot_hash'):
            if site_write_started(record):
                raise ValueError('已触及站点数据，禁止自动恢复。请先执行 fdm app rollback '+record['id']+' --dry-run')
            if not record.get('rollback_verified'):
                return self.rollback(record['id'])
        if not all(k in record for k in ('installed_before','revisions_before','running_before','maintenance_before')):
            raise ValueError('旧版记录缺少恢复基线，请按 README 手动检查恢复')
        self.app_site()
        self.recover_pre_site(record)
    @contextlib.contextmanager
    def maintenance(self, record=None):
        if record is None:
            record=dict(action='migrate',site=self.c['site'],site_changed=False)
        services=('frontend','scheduler','queue-short','queue-long','websocket')
        self.operation_record(record,status='in_progress',phase='snapshot')
        touched=False
        try:
            running=[n for n in self.dc('ps','--services','--status','running',capture=True).split() if n in services]
            config=json.loads(self.exec('cat','sites/'+self.c['site']+'/site_config.json',capture=True))
            prior=config.get('maintenance_mode',0)
            if prior not in (0,1,'0','1'): raise ValueError('无法确定维护状态')
            self.operation_record(record,running_before=running,verify_services=True,maintenance_before=bool(int(prior)),phase='maintenance')
            touched=True
            self.site('set-maintenance-mode','on')
            self.operation_record(record,phase='stop')
            if running: self.dc('stop',*running)
            self.operation_record(record,phase='backup')
            backup=self.backup('checkpoint')
            self.operation_record(record,backup=str(backup),phase='prepared')
            if record['action']=='migrate': self.operation_record(record,phase='migrate',site_changed=True)
            yield
            self.operation_record(record,phase='resume')
            self.resume_services(record)
            self.operation_record(record,status='completed',phase='completed',manual_check=False)
        except (Exception,KeyboardInterrupt) as error:
            failed=record['phase']
            return_to_source=False
            record.update(failed_phase=failed,error=type(error).__name__,status='failed')
            try:
                if touched and interrupted(error):
                    record['manual_check']=True
                elif record['action'] in ('rollback','core_rollback') and failed in ('snapshot','maintenance','stop','backup','prepared'):
                    if touched: self.resume_services(record,restart=False)
                    previous=operation_by_id(self.root,record['source_id'])
                    self.operation_record(record,manual_check=False,changes_started=False)
                    write(self.root/'operation.json',json.dumps(previous,indent=2))
                    print('回滚准备失败，未切换源码，保留原更新记录。',file=sys.stderr)
                    return_to_source=True
                elif touched and record['action']=='core_upgrade' and not site_write_started(record):
                    if record.get('switch_started'): self.revert_core(record)
                    self.resume_services(record,restart=False)
                    record.update(status='recovered',services_restored=True,manual_check=False)
                elif touched and record['action'] in ('rollback','core_rollback'):
                    record['manual_check']=True
                elif touched and failed in ('maintenance','stop','backup','prepared','copy','snapshot_saved'):
                    self.resume_services(record,restart=False)
                    record['services_restored']=True
                elif touched and not record['site_changed'] and record['action']=='update' and not record['environment_changed']:
                    self.rollback_checkouts(record)
                    record['rollback_verified']=True
                    self.recover_pre_site(record)
                elif touched and not record['site_changed'] and record['action']=='install':
                    self.recover_pre_site(record)
                elif touched:
                    record['manual_check']=True
            except (Exception,KeyboardInterrupt) as recovery:
                record.update(status='failed',manual_check=True,recovery_error=type(recovery).__name__)
                if interrupted(recovery):
                    self.operation_record(record)
                    raise
            if return_to_source: raise
            if record.get('manual_check') and not interrupted(error):
                running=sorted(set(running)|set(record.get('running_before',[])))
                for label,fn,args in [('maintenance',self.site,('set-maintenance-mode','on')),('stop',self.dc,('stop',*running))]:
                    if label=='stop' and not running: continue
                    try: fn(*args)
                    except subprocess.TimeoutExpired:
                        record.setdefault('isolation_errors',{})[label]='TimeoutExpired'
                        self.operation_record(record)
                        raise
                    except Exception as exc: record.setdefault('isolation_errors',{})[label]=type(exc).__name__
                print('请检查维护模式、服务及备份，勿直接启动或重复迁移。',file=sys.stderr)
            self.operation_record(record)
            print('失败阶段:',failed,'记录:',self.root/'operation.json',file=sys.stderr)
            raise
