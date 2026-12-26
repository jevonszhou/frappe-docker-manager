"""One staged Bench switch with site checkpoints and forward-only migration."""
import json
import time
from .base import SERVICES, write
from .core import make_override, WORKERS
from .runtime import unresolved, operation_by_id
from .backups import verify_backup


def each(m,names,fn):
    original=m.c
    try:
        results={}
        for name in names:
            m.scope(name,names)
            results[name]=fn(name)
        return results
    finally:
        m.c=original


def flag_state(m,name):
    cfg=m.site_config(name)
    return {key:int(cfg.get(key,0)) for key in ('maintenance_mode','pause_scheduler','mute_emails')}


def pause(m,names,resume=False):
    each(m,names,lambda _:m.patch_site(maintenance_mode=1,pause_scheduler=1))
    # Close request and scheduler intake before waiting for actual queue workers.
    m.dc('stop','-t','15','scheduler','frontend','websocket')
    from .sites import DRAIN
    # A completed migration can enqueue post-migrate work. Do not start
    # consumers on a partially migrated Bench or discard these jobs.
    if resume and m.dc('ps','--status','running','-q','queue-short','queue-long',capture=True).strip():
        raise ValueError('迁移续跑前须核对后台任务并停止队列服务')
    for name in names: m.exec('env/bin/python','-c',DRAIN,name,'active' if resume else 'all')
    m.dc('stop','-t','180','queue-short','queue-long')
    output=m.dc('ps','--all','--format','json',*WORKERS,capture=True)
    rows=json.loads(output) if output.lstrip().startswith('[') else [json.loads(x) for x in output.splitlines() if x]
    stopped={row['Service'] for row in rows if row['State']=='exited' and (not row['Service'].startswith('queue-') or row['ExitCode']!=137)}
    if stopped!=set(WORKERS): raise ValueError('服务未正常停止，请核对后台任务')


def finish(m,rec):
    names=rec['names']
    if m.site_names()!=names: raise ValueError('站点集合发生变化')
    m.independent(names)
    for name in names:
        if name in rec['done']: continue
        m.scope(name,names)
        m.operation_record(rec,phase='migrate',current=name,migration_started=True,site_changed=True)
        m.site('migrate')
        m.site('clear-cache')
        if m.installed_apps()!=rec['apps'][name]: raise ValueError('迁移后应用清单变化')
        rec['done'].append(name)
        m.operation_record(rec,phase='verified')
    m.scope(m.primary_site,names)
    m.dc('up','-d','--no-deps',*WORKERS)
    m.wait_services(WORKERS,120)
    each(m,names,lambda n:m.patch_site(**rec['flags'][n]))
    m.operation_record(rec,phase='done',status='completed',manual_check=False)
    return dict(id=rec['id'],migrated=rec['done'])


def upgrade(m,a):
    names=m.site_names()
    if len(names)<2 or m.primary_site not in names: raise ValueError('共享升级需要多个站点')
    m.independent(names)
    m.group_sites=names
    m.group_apps=each(m,names,lambda _:m.installed_apps())
    if a.ops=='resume':
        rec=operation_by_id(m.root,a.id)
        if unresolved(m.root)!=[rec] or rec['action']!='group_upgrade' or not rec.get('switched'):
            raise ValueError('仅允许恢复已完成切换且唯一未解决的共享升级')
        if names!=rec['names'] or m.group_apps!=rec['apps']: raise ValueError('站点或应用变化')
        if m.core_layout()!=rec['layout'] or m.revisions()!=rec['revisions']: raise ValueError('目标 Bench 已变化')
        for name,path in rec['checkpoints'].items():
            if verify_backup(path)[0]['site']!=name: raise ValueError('检查点不匹配')
        if not a.apply: return dict(id=a.id,completed=rec['done'],remaining=sorted(set(names)-set(rec['done'])))
    else:
        if m.health(SERVICES): raise ValueError('服务异常')
        plan=m.core_plan(a.tag,not a.apply)
        for name,apps in m.group_apps.items():
            if 'frappe' not in apps or not set(apps)<=plan['target'].keys(): raise ValueError('站点缺少应用: '+name)
            for app in apps:
                if not m.local_metadata(app).keys()<=set(apps): raise ValueError('站点缺少依赖: '+name)
        if not a.apply: return dict(sites=m.group_apps,target=plan['target'],bench=plan['cli'])
        rec=dict(id=str(time.time_ns()),action='group_upgrade',site=m.primary_site,apps=m.group_apps,
                 flags=each(m,names,lambda n:flag_state(m,n)),names=names,done=[],plan=plan,site_changed=False)
        bench,sites=m.stage_bench(plan,rec['id'])
        if m.core_layout()!=plan['old'] or m.revisions()!=plan['revisions']: raise ValueError('升级基线变化')
    m.operation_record(rec,status='in_progress',phase='drain')
    try:
        pause(m,names,a.ops=='resume')
        if a.ops=='upgrade':
            rec['checkpoints']=each(m,names,lambda _:str(m.backup('checkpoint')))
            m.operation_record(rec,phase='snapshot')
            m.core_snapshot(rec)
            m.clone_sites(plan,bench,sites)
            m.operation_record(rec,phase='switch',switch_started=True)
            write(m.root/'persistent.json',json.dumps(make_override(plan['image'],bench,sites)))
            m.c['tag']=a.tag
            m.save()
            m.start_core(dict(bench=bench,sites=sites,image=plan['image_id'],versions=plan['target'],cli=plan['cli']))
            m.operation_record(rec,phase='switched',switched=True,layout=m.core_layout(),revisions=m.revisions())
        return finish(m,rec)
    except BaseException:
        m.operation_record(rec,status='failed',manual_check=True)
        raise
