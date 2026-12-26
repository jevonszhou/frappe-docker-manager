"""Read-only release checks. No writes to the deployment or to live sites."""
import json
import subprocess
import time
from contextlib import redirect_stdout
from io import StringIO

from .backups import backup_folders, backup_root, read_manifest, resolve_backup
from .base import SERVICES
from .runtime import recovery_required


def check_backup(manager,hours):
    base=backup_root(manager)
    for path in backup_folders(base):
        folder=resolve_backup(base,path.name)
        manifest=read_manifest(folder)
        if manifest.get('kind')=='checkpoint':
            continue
        if manifest.get('schema_version')!=3:
            raise ValueError('最新普通备份需要 V3 格式')
        age=time.time_ns()-int(folder.name.rsplit('-',1)[1])
        if not 0<=age<=hours*3600*10**9:
            raise ValueError('备份过期或时间异常')
        with redirect_stdout(StringIO()):
            manager.restore(folder,dry_run=True)
        return folder.name
    raise ValueError('缺少普通完整备份')


def readiness(manager,hours=24):
    root=manager.root
    issues=[]
    if (root/'pending.json').exists():
        issues.append('存在中断操作')
    last=root/'operation.json'
    if last.exists():
        record=json.loads(last.read_text())
        if (recovery_required(record) or record.get('manual_check') or
                record.get('status') in ('in_progress','recovering','failed')):
            issues.append('最近操作需要核查 '+str(record.get('id','')))
    issues.extend(manager.health(SERVICES))
    names=manager.site_names()
    if manager.primary_site not in names or manager.selected() not in names:
        raise ValueError('主站或当前站点不存在')
    manager.independent(names)
    if len(names)>1:
        header=manager.dc('exec','-T','frontend','printenv','FRAPPE_SITE_NAME_HEADER',capture=True)
        if header.strip()!='$host':
            issues.append('frontend 未按 Host 路由')
    initial=manager.c,manager.multi
    try:
        for name in names:
            manager.scope(name,names)
            try:
                config=manager.site_config(name)
                for flag in ('maintenance_mode','pause_scheduler','mute_emails'):
                    if config.get(flag,0) not in (0,'0'):
                        issues.append(name+' 启用 '+flag)
                manager.ping()
                batch=check_backup(manager,hours)
                print(name,'HTTP 正常，恢复预检通过',batch)
            except (RuntimeError,ValueError,KeyError,OSError,subprocess.SubprocessError) as error:
                detail=str(error) if isinstance(error,(RuntimeError,ValueError)) else type(error).__name__
                issues.append(name+' '+detail)
    finally:
        manager.c,manager.multi=initial
    for issue in issues:
        print('未通过',issue)
    print('站点数量',len(names),'异常数量',len(issues))
    return int(bool(issues))
