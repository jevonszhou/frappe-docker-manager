import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path as P
if os.name=="posix":
    import fcntl
from fdm_lib.base import (
    write,
)

class LockTimeout(RuntimeError):
    pass

def lock_holders(path):
    # Linux kernel lock table, matched by device and inode, not stale PID files.
    try:
        st=path.stat(); holders=[]
        for line in P('/proc/locks').read_text().splitlines():
            fields=line.split()
            if len(fields)<6 or fields[1]=='->' or fields[1]!='FLOCK': continue
            dev=fields[5].split(':')
            if len(dev)==3 and (int(dev[0],16),int(dev[1],16),int(dev[2]))==(os.major(st.st_dev),os.minor(st.st_dev),st.st_ino):
                holders.append(fields[4])
        return ', '.join(holders) or '未知（可能已释放或不可见）'
    except (OSError,ValueError): return '未知'

@contextlib.contextmanager
def operation_lock(root, timeout=30, shared=False):
    if os.name != 'posix':
        raise RuntimeError('部署操作需要 Linux 文件锁，请在 Linux 主机运行')
    path=root/'.lock'
    with path.open('a') as lock:
        deadline=time.monotonic()+timeout
        warned=False
        while True:
            try:
                fcntl.flock(lock,(fcntl.LOCK_SH if shared else fcntl.LOCK_EX)|fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not warned:
                    print(f'等待 FDM 操作锁：{path}；持锁 PID：{lock_holders(path)}',file=sys.stderr,flush=True)
                    warned=True
                remaining=deadline-time.monotonic()
                if remaining<=0:
                    raise LockTimeout(f'操作锁等待超时（{timeout:g} 秒）：{path}；持锁 PID：{lock_holders(path)}。本次操作未开始，请勿删除锁文件。')
                time.sleep(min(0.25,remaining))
        try: yield
        finally: fcntl.flock(lock,fcntl.LOCK_UN)

def lock_timeout(value):
    import math
    try: seconds=float(value)
    except ValueError: raise argparse.ArgumentTypeError('等待时间必须为数字')
    if not math.isfinite(seconds) or not 0<=seconds<=3600: raise argparse.ArgumentTypeError('等待时间须在 0 至 3600 秒之间')
    return seconds


def command_timeout(value):
    try:
        seconds=int(value)
    except ValueError:
        seconds=0
    if not 1 <= seconds <= 86400:
        raise argparse.ArgumentTypeError('命令超时须为 1 至 86400 秒的整数')
    return seconds


def event_limit(value):
    limit=int(value)
    if not 1 <= limit <= 10000:
        raise argparse.ArgumentTypeError('日志条数须在 1 至 10000 之间')
    return limit


def service_issues(output, required):
    # Compose v2 emits either a JSON array or one object per line.
    rows=json.loads(output) if output.lstrip().startswith('[') else [
        json.loads(line) for line in output.splitlines() if line.strip()]
    missing=set(required)
    issues=[]
    for row in rows:
        if not isinstance(row,dict):
            raise ValueError('Compose 状态格式错误')
        name=row.get('Service')
        if name not in required:
            continue
        missing.discard(name)
        state=row.get('State')
        health=row.get('Health')
        if state!='running' or health not in ('healthy','',None):
            issues.append(f'{name}={state}/{health or "-"}')
    return issues+[name+'=missing' for name in sorted(missing)]


def audit(root, event):
    # Only callers' fixed command names and status fields. Never store argv or output.
    path=root/'events.jsonl'
    with path.open('a',encoding='utf-8') as log:
        log.write(json.dumps(dict(event,time=time.time(),pid=os.getpid()))+'\n')


def interrupted(exc):
    # A failed cleanup or record write may mask the original timeout.
    seen=set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc,(subprocess.TimeoutExpired,KeyboardInterrupt,SystemExit)):
            return True
        seen.add(id(exc))
        exc=exc.__context__
    return False


@contextlib.contextmanager
def tracked(root, command, readonly):
    marker=root/'pending.json'
    if not readonly and marker.exists():
        raise RuntimeError('上次操作未确认结束。先运行 fdm doctor，核实容器任务和站点状态后再使用 acknowledge')
    event=dict(command=command,id=str(time.time_ns()))
    audit(root,dict(event,status='started'))
    if not readonly:
        write(marker,json.dumps(event))
    start=time.monotonic()
    status='completed'
    try:
        yield
    except BaseException as exc:
        status='failed'
        event['error']=type(exc).__name__
        if interrupted(exc):
            status='interrupted'
        raise
    finally:
        audit(root,dict(event,status=status,seconds=round(time.monotonic()-start,3)))
        if not readonly and status!='interrupted':
            marker.unlink()


def operation_by_id(root,key):
    if not re.fullmatch('[0-9]+',key): raise ValueError('操作编号无效')
    path=root/'operations'/(key+'.json')
    if path.is_symlink() or not path.is_file(): raise ValueError('未找到操作记录: '+key)
    record=json.loads(path.read_text())
    if not isinstance(record,dict) or record.get('id')!=key: raise ValueError('操作记录编号不匹配')
    return record


def operation_history(root,args):
    if args.show:
        record=operation_by_id(root,args.show)
        print(json.dumps(record,ensure_ascii=False,indent=2))
        return
    count=0
    for path in sorted((root/'operations').glob('*.json'),reverse=True):
        if not path.stem.isdigit(): continue
        record=operation_by_id(root,path.stem)
        apps=record.get('apps',[])
        if args.app and args.app not in apps: continue
        if args.status and record.get('status')!=args.status: continue
        when=time.strftime('%Y-%m-%d %H:%M:%S',time.localtime(record['started']))
        print(record['id'],when,record['action'],record['status'],record.get('failed_phase') or record.get('phase'),
              ','.join(apps) or '-', '备份:',P(record.get('backup') or '-').name)
        count+=1
        if count>=args.limit: break
    if not count: print('暂无匹配的维护记录')


def site_write_started(record):
    if record.get('site_changed') is not False or record.get('migration_started') or record.get('migration_completed'):
        return True
    return record.get('status')=='completed' or any(
        e.get('phase') in ('migrate','restore','site_install') for e in record.get('events',[]))


def recovery_required(record):
    return (record.get('action') in ('update','rollback','core_upgrade','core_rollback') and
            (record.get('manual_check') or record.get('status') in ('in_progress','recovering') or
             (record.get('status')=='failed' and site_write_started(record))))


def guard_mutation(root,args):
    path=root/'operation.json'
    if not path.exists(): return
    record=json.loads(path.read_text())
    if not recovery_required(record): return
    if args.cmd in ('recover','stop') or (args.cmd in ('core','app') and args.action=='rollback'): return
    if args.cmd=='backup' and args.task in (None,'run','copy','unschedule') and not getattr(args,'keep',None): return
    raise ValueError('上次维护操作待核查，已阻止变更。请执行 fdm history --show '+record['id']+' 和 fdm recover --dry-run')


def history(root, limit):
    from collections import deque
    path=root/'events.jsonl'
    if not path.exists():
        print('暂无命令记录')
        return
    with path.open(encoding='utf-8') as log:
        for line in deque(log,maxlen=limit):
            print(line.rstrip())


def acknowledge(root, expected):
    path=root/'pending.json'
    if not path.exists() or json.loads(path.read_text())['id']!=expected:
        raise ValueError('未找到匹配的待确认操作')
    audit(root,dict(id=expected,status='acknowledged'))
    path.unlink()
    print('已确认中断。未改变站点、服务或维护保护状态。')
