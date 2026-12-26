#!/usr/bin/env python3
import shutil, gzip, tarfile, ast, tempfile, tomllib, argparse, contextlib, getpass, json, os, re, subprocess, sys, time, pathlib, hashlib
if os.name == "posix":
    import fcntl
P=pathlib.Path
VERSION="0.2.18-alpha"

TOOL_REPO = 'https://github.com/jevonszhou/frappe-docker-manager.git'

def tool_version(source):
    tree=ast.parse(source)
    for node in tree.body:
        if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='VERSION' for t in node.targets):
            value=ast.literal_eval(node.value)
            if isinstance(value,str) and re.fullmatch(r'\d+\.\d+\.\d+(?:-alpha)?',value): return value
    raise ValueError('远程源码缺少有效版本号')

def tool_version_key(value):
    base,_,suffix=value.partition('-')
    return (*map(int,base.split('.')),not suffix)

def tool_git(*args, capture=False):
    return subprocess.run(['git',*map(str,args)],check=True,text=True,stdout=subprocess.PIPE if capture else None,timeout=180,env={**os.environ,'GIT_TERMINAL_PROMPT':'0'}).stdout

def self_update(check=False, yes=False):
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
        tool_git('-C',repo,'fetch','origin','main')
        commit=tool_git('-C',repo,'rev-parse','FETCH_HEAD',capture=True).strip()
        source=tool_git('-C',repo,'show',commit+':fdm.py',capture=True)
        remote=tool_version(source)
        print(f'当前版本：{VERSION}；GitHub main：{remote}；Commit：{commit}')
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

COMMAND_TIMEOUT = 3600
SERVICES = ('backend','frontend','scheduler','queue-short','queue-long','websocket','db','redis-cache','redis-queue')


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
    return (record.get('action') in ('update','rollback') and
            (record.get('manual_check') or record.get('status') in ('in_progress','recovering') or
             (record.get('status')=='failed' and site_write_started(record))))


def guard_mutation(root,args):
    path=root/'operation.json'
    if not path.exists(): return
    record=json.loads(path.read_text())
    if not recovery_required(record): return
    if args.cmd in ('recover','stop') or (args.cmd=='app' and args.action=='rollback'): return
    if args.cmd=='backup' and args.task in (None,'run','copy','unschedule') and not getattr(args,'keep',None): return
    raise ValueError('上次 APP 操作待核查，已阻止变更。请执行 fdm history --show '+record['id']+' 和 fdm recover --dry-run')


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


def requirements_args(helptext, app):
    if re.search(r"\[APPS?\]\s*\.\.\.", helptext, re.I):
        return ("setup", "requirements", app)
    if re.search(r"(?m)^\s*--app(?:\s|=)", helptext):
        return ("setup", "requirements", "--app", app)
    raise ValueError("当前 Bench 不支持按 APP 更新依赖；禁止全局更新")

CAT={k: [f'https://github.com/frappe/{k}', b] for k,b in [('erpnext','version-16'),('hrms','version-16'),('crm','main'),('lms','main'),('helpdesk','main'),('telephony','main'),('insights','main'),('payments','main'),('education','version-16'),('builder','main'),('drive','main'),('gameplan','main'),('wiki','main'),('print_designer','main'),('webshop','main'),('lending','version-16')]}
CAT['frappe_translation']=['https://github.com/jevonszhou/frappe_translation','main']
BUILTIN_CAT = dict(CAT)

def registry_url(url):
    # Restrict to explicit HTTPS GitHub repositories; no credentials or Git transport helpers.
    return valid(url, r'https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')

def load_registry(root):
    CAT.clear(); CAT.update(BUILTIN_CAT)
    path=root/'registry.json'
    data=json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(data,dict): raise ValueError('registry.json 格式错误')
    for name,url in data.items():
        valid(name,r'[a-z][a-z0-9_]*')
        if name in BUILTIN_CAT or name=='frappe': raise ValueError('禁止覆盖内置 APP: '+name)
        CAT[name]=[registry_url(url),'main']
    return data

def registry_command(root, action, name=None, url=None):
    data=load_registry(root)
    if action=='list':
        for n,(u,_) in sorted(CAT.items()): print(n,u,'custom' if n in data else 'builtin')
        return
    valid(name,r'[a-z][a-z0-9_]*')
    if action=='add':
        if name in CAT or name=='frappe': raise ValueError('APP 已登记或为保留名称: '+name)
        url=registry_url(url)
        run('git','ls-remote','--exit-code',url,'HEAD',capture=True)
        data[name]=url
    elif action=='remove':
        if name not in data: raise ValueError('只能删除自定义登记: '+name)
        del data[name]
    write(root/'registry.json',json.dumps(data,indent=2))
    print('仓库登记已更新；未修改 APP 或站点')

def canonical_url(url):
    url=registry_url(url.rstrip('/')).removesuffix('.git')
    if any(part in ('.','..','') for part in url.split('/')[3:]): raise ValueError('非法仓库路径')
    return url

def online_search(name):
    from urllib.request import Request, urlopen
    from urllib.parse import urlencode
    from urllib.error import URLError
    valid(name,r'[a-z][a-z0-9_]*')
    query=urlencode({'q':name+' in:name archived:false fork:false','per_page':30})
    try:
        with urlopen(Request('https://api.github.com/search/repositories?'+query,headers={'Accept':'application/vnd.github+json','User-Agent':'Frappe-Docker-Manager'}),timeout=15) as response:
            data=json.load(response)
    except (URLError,TimeoutError,ValueError) as e: raise ValueError('GitHub 搜索失败（网络或 API 限额）；可直接指定仓库 URL') from e
    results=[]
    for item in data.get('items',[]):
        if item.get('private') or item.get('archived') or item.get('fork'): continue
        if item.get('name','').lower().replace('-','_')!=name: continue
        try: url=canonical_url(item['html_url'])
        except (ValueError,KeyError): continue
        if url not in results: results.append(url)
    return sorted(results,key=lambda u:(not u.lower().startswith('https://github.com/frappe/'),u.lower()))

def discover_repo(root,name):
    urls=online_search(name)
    if not urls: raise ValueError('未找到同名公开仓库: '+name+'；请直接指定 URL 或登记仓库')
    for i,url in enumerate(urls,1): print(f'{i}. {url}')
    if not sys.stdin.isatty(): raise ValueError('非交互环境请明确指定仓库 URL')
    choice=input('选择并信任仓库编号（回车取消）: ').strip()
    if not choice.isdecimal() or not 1<=int(choice)<=len(urls): raise ValueError('取消仓库选择')
    register_source(root,name,urls[int(choice)-1])

def register_source(root,name,url):
    url=canonical_url(url); valid(name,r'[a-z][a-z0-9_]*')
    if name=='frappe': raise ValueError('禁止覆盖 Framework')
    if name in CAT:
        if canonical_url(CAT[name][0]).lower()!=url.lower(): raise ValueError('APP 名称与已登记仓库冲突: '+name)
        return
    registry_command(root,'add',name,url)
    CAT[name]=[url,'main']

def normalize_install_sources(root,names):
    result=[]
    for item in names:
        source,sep,ref=item.partition('@')
        if source.startswith('https://'):
            url=canonical_url(source)
            name=valid(url.rsplit('/',1)[-1].lower().replace('-','_'),r'[a-z][a-z0-9_]*')
            register_source(root,name,url)
            result.append(name+(sep+ref if sep else ''))
        else: result.append(item)
    return result

def run(*args, capture=False, cwd=None):
    return subprocess.run(list(map(str,args)),check=True,cwd=cwd,timeout=COMMAND_TIMEOUT,text=True,stdout=subprocess.PIPE if capture else None).stdout

def resolve_ref(url, ref):
    valid(ref,r'[A-Za-z0-9][A-Za-z0-9._/-]*')
    out=run('git','ls-remote','--exit-code','--refs',url,'refs/heads/'+ref,'refs/tags/'+ref,capture=True)
    matches=[line.split()[1] for line in out.splitlines() if len(line.split())==2]
    if len(matches)!=1: raise ValueError('Git ref 不存在或有歧义: '+ref)
    return matches[0]

def choose_ref(name, supplied=None):
    if supplied: return supplied
    if not sys.stdin.isatty(): raise ValueError('非交互环境请为 '+name+' 指定 --ref 或 APP@REF')
    ref=input(f'{name} 请输入发行标签或分支（必填）: ').strip()
    if not ref: raise ValueError('未指定版本: '+name)
    return ref

def release_number(version):
    match=re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)',version or '')
    if not match:
        raise ValueError('无法自动比较版本，请指定 --ref: '+str(version))
    return tuple(map(int,match.groups()))


def asset_scope(paths):
    # Use git diff --no-renames so removed assets are also considered.
    if not paths:
        return 'app'
    for path in paths:
        if path in ('README.md','CHANGELOG.md','LICENSE'):
            continue
        if path.endswith('.py') and path.split('/')[-1] not in ('hooks.py','setup.py','build.py') and '/public/' not in '/'+path:
            continue
        return 'app'
    return 'skip'


def stable_tags(url):
    out=run('git','ls-remote','--tags','--refs',url,capture=True)
    tags=[]
    for line in out.splitlines():
        fields=line.split()
        if len(fields)!=2: continue
        match=re.fullmatch(r'refs/tags/(v?(\d+)\.(\d+)\.(\d+))',fields[1])
        if match: tags.append((tuple(map(int,match.groups()[1:])),match[1]))
    return [tag for _,tag in sorted(tags,reverse=True)]

class CompatibilityError(ValueError): pass
class NeedRelease(Exception):
    def __init__(self,name): self.name=name

def dependency_order(names):
    result=[]
    for n in names:
        for dep in {'helpdesk':['telephony'],'hrms':['erpnext']}.get(n,[]):
            if dep not in result: result.append(dep)
        if n not in result: result.append(n)
    return result

def declared_dependencies(pyproject, hooks):
    data=tomllib.loads(pyproject) if pyproject else {}
    deps=data.get('tool',{}).get('bench',{}).get('frappe-dependencies',{})
    if not isinstance(deps,dict): raise ValueError('无法解析 frappe-dependencies')
    if any(not isinstance(spec,str) or not spec.strip() for spec in deps.values()):
        raise ValueError('APP 依赖约束必须是非空字符串')
    result=dict(deps)
    if hooks:
        try: body=ast.parse(hooks).body
        except SyntaxError as exc: raise ValueError('无法解析 hooks.py') from exc
        for node in body:
            if isinstance(node,ast.AugAssign) and isinstance(node.target,ast.Name) and node.target.id=='required_apps':
                raise ValueError('required_apps 非静态声明，需人工确认')
            if isinstance(node,(ast.Assign,ast.AnnAssign)):
                targets=node.targets if isinstance(node,ast.Assign) else [node.target]
                if any(isinstance(t,ast.Name) and t.id=='required_apps' for t in targets):
                    try: values=ast.literal_eval(node.value)
                    except (ValueError,TypeError): raise ValueError('required_apps 非静态声明，需人工确认')
                    if isinstance(values,str): values=[values]
                    if not isinstance(values,(list,tuple)) or not all(isinstance(v,str) for v in values):
                        raise ValueError('required_apps 必须为字符串或静态字符串列表')
                    for value in values:
                        name=value.rstrip('/').split('/')[-1].removesuffix('.git')
                        result.setdefault(name,'')
    return {valid(n,r'[a-z][a-z0-9_]*'):v for n,v in result.items()}

def remote_metadata(url, ref, name):
    with tempfile.TemporaryDirectory(prefix='fdm-preflight-') as d:
        run('git','init','-q',d)
        run('git','-C',d,'fetch','--depth=1',url,ref)
        sha=run('git','-C',d,'rev-parse','FETCH_HEAD^{commit}',capture=True).strip()
        def read(path):
            files=run('git','-C',d,'ls-tree','--name-only','FETCH_HEAD',path,capture=True)
            return run('git','-C',d,'show','FETCH_HEAD:'+path,capture=True) if files.strip() else ''
        py=read('pyproject.toml'); hooks=read(name+'/hooks.py')
        if not hooks: raise CompatibilityError('仓库缺少目标 APP hooks.py: '+name)
        if py and tomllib.loads(py).get('project',{}).get('name',name).replace('-','_')!=name: raise CompatibilityError('仓库 APP 标识不匹配: '+name)
        version=tomllib.loads(py).get('project',{}).get('version') if py else None
        if version is not None and not isinstance(version,str): raise CompatibilityError('APP 版本声明无效: '+name)
        if not version:
            match=re.search(r'''(?m)^__version__\s*=\s*['"]([^'"]+)['"]''',read(name+'/__init__.py'))
            if match: version=match.group(1)
        tag=ref.removeprefix('refs/tags/')
        if ref.startswith('refs/tags/') and re.fullmatch(r'v?\d+\.\d+\.\d+',tag) and version and tag.lstrip('v')!=version.lstrip('v'):
            raise CompatibilityError(f'{name} 标签 {tag} 与源码版本 {version} 不一致')
        return sha, declared_dependencies(py,hooks), version

def ask(label, default): return input(f'{label} [{default}]: ').strip() or default

def valid(value, pattern):
    if not re.fullmatch(pattern,value): raise ValueError('非法配置: '+value)
    return value

def secret(label):
    a=getpass.getpass(label+': ')
    if not a or any(c in a for c in "\n\r'\\"): raise ValueError('密码不能为空或包含换行、单引号、反斜线')
    return a

def write(path, data):
    tmp=path.with_suffix('.tmp'); tmp.write_text(data); tmp.chmod(0o600); tmp.replace(path)

def digest(p):
    with p.open('rb') as f:
        h=hashlib.sha256()
        for chunk in iter(lambda:f.read(1048576),b''): h.update(chunk)
        return h.hexdigest()

BACKUP_SUFFIXES = {'database':'-database.sql.gz','public_files':'-files.tar','private_files':'-private-files.tar','site_config':'-site_config_backup.json'}

def backup_batches(names, site):
    batches={}
    for name in names:
        for role,suffix in sorted(BACKUP_SUFFIXES.items(),key=lambda item:-len(item[1])):
            if name.endswith(suffix):
                prefix=name[:-len(suffix)]
                if re.fullmatch(r'\d{8}_\d{6}-'+re.escape(site.replace('.','_').replace('-','_')),prefix):
                    batches.setdefault(prefix,{})[role]=name
                break
    return batches

def select_backup(names, site):
    batches=backup_batches(names,site)
    if not batches: raise ValueError('未找到站点备份批次')
    batch=max(batches); roles=batches[batch]
    missing=set(BACKUP_SUFFIXES)-roles.keys()
    if missing: raise ValueError('最新批次缺件: '+batch+' '+', '.join(sorted(missing)))
    return batch,roles


BACKUP_ID=r'[0-9]{8}-[0-9]{6}-[0-9]{19}'
TARGET_MARKER='.fdm-target'


def backup_root(manager):
    path=manager.root/'backups'
    if path.is_symlink(): raise ValueError('备份根目录不可为符号链接')
    return path


def backup_folders(base):
    if not base.exists(): return []
    return sorted((p for p in base.iterdir() if re.fullmatch(BACKUP_ID,p.name)),
                  key=lambda p:int(p.name.rsplit('-',1)[1]),reverse=True)


def resolve_backup(base, key):
    if key=='latest':
        folders=backup_folders(base)
        if not folders: raise ValueError('没有备份')
        folder=folders[0]
    else:
        if not re.fullmatch(BACKUP_ID,key): raise ValueError('备份编号无效')
        folder=base/key
    if folder.is_symlink() or not folder.is_dir(): raise ValueError('备份目录异常: '+folder.name)
    return folder


def list_backups(base,site,verify=False):
    bad=0
    for folder in backup_folders(base):
        try:
            resolve_backup(base,folder.name)
            m=verify_backup(folder)[0] if verify else read_manifest(folder)
            if m['site']!=site: raise ValueError('站点不匹配')
            size=sum((folder/name).stat().st_size for name in m['files'])
            print(folder.name,m.get('kind','legacy'),m['site'],m['image'],size,'bytes',
                  '校验通过' if verify else '未深度校验')
        except (OSError,ValueError,KeyError,TypeError,AttributeError):
            print(folder.name,'异常，请单独核查')
            bad+=1
    if bad: raise ValueError(f'{bad} 个异常备份')


def target_directory(manager, path, initialize=False, expected=None):
    path=P(path).expanduser()
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise ValueError('异地目标须为已存在的绝对目录')
    path=path.resolve()
    if path==manager.root or manager.root in path.parents or path in manager.root.parents:
        raise ValueError('异地目录与部署目录不能重叠')
    marker=path/TARGET_MARKER
    if initialize:
        if any(path.iterdir()): raise ValueError('请使用独立空目录初始化异地目标')
        with marker.open('x') as f: f.write(os.urandom(16).hex())
    if marker.is_symlink() or not marker.is_file(): raise ValueError('异地目标未初始化或挂载丢失')
    token=marker.read_text().strip()
    if not re.fullmatch('[a-f0-9]{32}',token) or (expected and token!=expected):
        raise ValueError('异地目标标记不匹配')
    return path,token


def copy_backup(manager, folder, path, expected=None):
    target,token=target_directory(manager,path,expected=expected)
    m,_,_=verify_backup(folder)
    if m['site']!=manager.c['site']: raise ValueError('备份站点不符')
    dest=target/folder.name
    if dest.exists() or dest.is_symlink():
        if dest.is_symlink() or verify_backup(dest)[0]!=m:
            raise ValueError('异地存在同名但内容不同的备份')
        print('异地副本已校验:',dest)
        return dest
    with tempfile.TemporaryDirectory(dir=target,prefix='.copy-') as tmp:
        stage=P(tmp)/'data'
        stage.mkdir(mode=0o700)
        for name in [*m['files'],'manifest.json']:
            shutil.copyfile(folder/name,stage/name)
        if verify_backup(stage)[0]!=m: raise ValueError('异地副本不一致')
        target_directory(manager,path,expected=token)
        if dest.exists() or dest.is_symlink(): raise ValueError('异地备份编号冲突')
        stage.rename(dest)
    print('异地备份已校验:',dest)
    return dest


def prune_backups(manager, keep, days, apply=False, offsite=None):
    # Only fully verified ordinary v3 batches are managed. Never recursively delete.
    if not keep or keep<1 or days<0: raise ValueError('至少保留一个备份，天数不能为负')
    base=backup_root(manager)
    remote=target_directory(manager,offsite)[0] if offsite else None
    cutoff=time.time_ns()-days*86400*10**9
    eligible=[]
    for folder in backup_folders(base):
        resolve_backup(base,folder.name)
        m=read_manifest(folder)
        if m['site']!=manager.c['site'] or m.get('schema_version')!=3: continue
        if m.get('kind')=='checkpoint': continue
        verify_backup(folder)
        eligible.append((folder,m))
    candidates=[]
    for folder,m in eligible[keep:]:
        if int(folder.name.rsplit('-',1)[1])>=cutoff: continue
        if remote:
            replica=remote/folder.name
            if not replica.exists():
                print('保留未复制批次:',folder.name)
                continue
            if replica.is_symlink() or verify_backup(replica)[0]!=m:
                raise ValueError('异地副本不一致，停止清理')
        candidates.append((folder,m))
    for folder,m in candidates:
        print('删除' if apply else '预览删除',folder.name)
        if not apply: continue
        resolve_backup(base,folder.name)
        if read_manifest(folder)!=m: raise ValueError('清单已变更')
        # Hide the batch before removing individual files so interruption cannot
        # leave a visible half-deleted restore point.
        retired=base/('.pruning-'+folder.name)
        if retired.exists() or retired.is_symlink(): raise ValueError('存在未完成的清理目录')
        folder.rename(retired)
        for name in [*m['files'],'manifest.json']:
            (retired/name).unlink()
        retired.rmdir()
    print('清理候选数量:',len(candidates))
    return [p.name for p,_ in candidates]


def read_manifest(folder):
    manifest=folder/'manifest.json'
    if manifest.is_symlink() or not manifest.is_file(): raise ValueError('缺少有效清单')
    m=json.loads(manifest.read_text())
    if not isinstance(m,dict) or m.get('schema_version',1) not in (1,2,3):
        raise ValueError('未知备份清单版本')
    if not isinstance(m.get('site'),str) or not isinstance(m.get('image'),str) or not isinstance(m.get('files'),dict):
        raise ValueError('备份清单格式错误')
    for name in m['files']:
        if name in ('','.','..','manifest.json') or '/' in name or '\\' in name or P(name).name!=name:
            raise ValueError('非法备份文件名')
    return m


def validate_v3(folder,m,roles):
    if m.get('mode') not in ('official','custom','persistent') or m.get('kind') not in ('manual','scheduled','checkpoint'):
        raise ValueError('备份类型错误')
    if not re.fullmatch(BACKUP_ID,str(m.get('id',''))) or (re.fullmatch(BACKUP_ID,folder.name) and m['id']!=folder.name):
        raise ValueError('备份编号不一致')
    expected=set(roles.values())|{'site_config.json','common_site_config.json','installed-apps.json'}
    if m['mode']=='persistent': expected.add('apps-lock.json')
    if set(m['files'])!=expected or {p.name for p in folder.iterdir()}!=expected|{'manifest.json'}:
        raise ValueError('备份目录存在缺件或额外文件')
    def load(name):
        return json.loads((folder/name).read_text())
    configs=[load(n) for n in ('site_config.json',roles['site_config'],'common_site_config.json')]
    if not all(isinstance(c,dict) for c in configs) or configs[0].get('encryption_key')!=configs[1].get('encryption_key'):
        raise ValueError('站点配置或加密密钥不一致')
    apps=load('installed-apps.json')
    if not isinstance(apps,list) or 'frappe' not in apps or any(not isinstance(n,str) for n in apps):
        raise ValueError('已安装 APP 清单无效')
    if m['mode']=='persistent':
        pins=load('apps-lock.json')
        if not isinstance(pins,dict) or not set(apps)<=pins.keys() or not all(isinstance(r,str) and r for r in pins.values()):
            raise ValueError('APP 版本记录不完整')



def positive(value):
    number=int(value)
    if number<1: raise argparse.ArgumentTypeError('须为正整数')
    return number


def backup_parser(sub):
    parser=sub.add_parser('backup',help='创建或管理站点备份')
    actions=parser.add_subparsers(dest='task')
    listing=actions.add_parser('list')
    listing.add_argument('--verify',action='store_true')
    listing.add_argument('--from-dir')
    show=actions.add_parser('show',help='校验并显示备份详情')
    show.add_argument('id')
    show.add_argument('--from-dir')
    actions.add_parser('init-target').add_argument('path')
    copy=actions.add_parser('copy')
    copy.add_argument('id')
    copy.add_argument('--offsite',required=True)
    for action in ('run','schedule','prune'):
        cmd=actions.add_parser(action)
        cmd.add_argument('--offsite')
        cmd.add_argument('--keep',type=positive,required=action=='prune',help='至少保留最新 N 个普通备份')
        cmd.add_argument('--days',type=positive,help='同时保留最近 N 天')
        if action=='prune': cmd.add_argument('--apply',action='store_true')
        if action=='schedule': cmd.add_argument('--at',required=True,help='本地时间 HH:MM')
        if action=='run': cmd.add_argument('--scheduled-target',help=argparse.SUPPRESS)
    actions.add_parser('unschedule')
    actions.add_parser('status')


def schedule_backup(manager,a):
    name='fdm-backup-'+hashlib.sha256(str(manager.root).encode()).hexdigest()[:16]
    directory=P(os.environ.get('XDG_CONFIG_HOME') or P.home()/'.config')/'systemd/user'
    service=directory/(name+'.service')
    timer=directory/(name+'.timer')
    def control(*args):
        return run('systemctl','--user',*args)
    if a.task=='status':
        if not timer.exists(): print('未配置定时备份'); return
        print(timer.read_text(),re.sub(r'"--scheduled-target" "[^"]+"','"--scheduled-target" "***"',service.read_text()))
        control('list-timers','--all',timer.name,'--no-pager')
        control('show',service.name,'-p','Result','-p','ExecMainStatus','-p','ExecMainExitTimestamp')
        return
    for unit in (timer,service):
        if unit.is_symlink() or (unit.exists() and not unit.read_text().startswith('# Managed by FDM\n')):
            raise ValueError('发现非 FDM 单元，停止操作')
    if a.task=='unschedule':
        if timer.exists(): control('disable','--now',timer.name)
        timer.unlink(missing_ok=True)
        service.unlink(missing_ok=True)
        control('daemon-reload')
        return
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',a.at): raise ValueError('时间应为 HH:MM')
    cli=P.home()/'.local/bin/fdm'
    if not cli.is_file() or digest(cli)!=digest(P(__file__)):
        raise ValueError('请先用 sh install.sh 安装同版 CLI')
    args=[cli,'--root',manager.root,'--lock-timeout','300','--command-timeout',str(COMMAND_TIMEOUT),'backup','run']
    token='local'
    if a.offsite:
        path,token=target_directory(manager,a.offsite)
        args.extend(['--offsite',path])
    args.extend(['--scheduled-target',token])
    if a.keep: args.extend(['--keep',a.keep])
    if a.days: args.extend(['--days',a.days])
    def quote(value):
        value=str(value)
        if any(ord(c)<32 for c in value): raise ValueError('路径包含控制字符')
        return '"'+value.replace('\\','\\\\').replace('"','\\"').replace('%','%%').replace('$','$$')+'"'
    header='# Managed by FDM\n'
    command=' '.join(map(quote,args))
    service_text=header+'[Service]\nType=oneshot\nUMask=0077\nExecStart='+command+'\n'
    timer_text=header+f'[Timer]\nOnCalendar=*-*-* {a.at}:00\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n'
    directory.mkdir(parents=True,exist_ok=True)
    old={p:p.read_text() if p.exists() else None for p in (service,timer)}
    try:
        write(service,service_text)
        write(timer,timer_text)
        control('daemon-reload')
        control('enable','--now',timer.name)
        if old[timer]: control('restart',timer.name)
    except Exception:
        for p,data in old.items():
            if data is None: p.unlink(missing_ok=True)
            else: write(p,data)
        control('daemon-reload')
        raise
    print('每日备份已配置:',a.at,timer.name)


def manage_backup(manager,a):
    task=a.task or 'run'
    base=backup_root(manager)
    if task in ('show','list'):
        if a.from_dir: base=target_directory(manager,a.from_dir)[0]
        if task=='show':
            folder=resolve_backup(base,a.id)
            m,batch,roles=verify_backup(folder)
            if m['site']!=manager.c['site']: raise ValueError('备份站点不符')
            print('已校验:',folder.name,batch,m['site'],m['image'],m.get('kind','legacy'))
            if m.get('schema_version')==3:
                print('APP:',', '.join(json.loads((folder/'installed-apps.json').read_text())))
            for name in sorted(m['files']):
                print(name,(folder/name).stat().st_size,'bytes',m['files'][name])
            return
        return list_backups(base,manager.c['site'],a.verify)
    if task=='init-target':
        print('已初始化目标:',target_directory(manager,a.path,initialize=True)[0])
        return
    if task=='copy':
        copy_backup(manager,resolve_backup(base,a.id),a.offsite)
        return
    if getattr(a,'days',None) and not a.keep: raise ValueError('--days 须配合 --keep')
    if task in ('schedule','unschedule','status'): return schedule_backup(manager,a)
    if task=='prune':
        prune_backups(manager,a.keep,a.days or 0,a.apply,a.offsite)
        return
    scheduled=getattr(a,'scheduled_target',None)
    folder=manager.backup('scheduled' if scheduled else 'manual')
    if getattr(a,'offsite',None):
        try:
            copy_backup(manager,folder,a.offsite,scheduled)
        except (OSError,ValueError) as exc:
            print('异地复制未完成，本地备份保留，未执行清理。可重试 fdm backup copy '+folder.name+' --offsite 目标目录',file=sys.stderr)
            raise
    if getattr(a,'keep',None):
        prune_backups(manager,a.keep,a.days or 0,True,a.offsite)


def verify_backup(folder):
    folder=P(folder).resolve()
    m=read_manifest(folder)
    files=m['files']
    for name,h in files.items():
        path=folder/name
        if P(name).name!=name or path.is_symlink() or not path.is_file() or digest(path)!=h: raise ValueError('备份校验失败: '+name)
    batch,roles=select_backup(files,m['site'])
    if m.get('schema_version')==3: validate_v3(folder,m,roles)
    if m.get('schema_version') in (2,3) and (m.get('backup_id')!=batch or m.get('artifacts')!={role:{'file':name,'sha256':files[name]} for role,name in roles.items()}): raise ValueError('备份批次清单不匹配')
    if 'site_config.json' not in files: raise ValueError('缺少站点配置清单')
    try:
        with gzip.open(folder/roles['database'],'rb') as f:
            if not f.read(1): raise ValueError('数据库备份为空')
            while f.read(1048576): pass
        for role in ('public_files','private_files'):
            with tarfile.open(folder/roles[role],'r:') as archive:
                for member in archive:
                    path=P(member.name)
                    if path.is_absolute() or '..' in path.parts or not (member.isfile() or member.isdir()): raise ValueError('不安全的附件归档成员')
                    if member.isfile():
                        with archive.extractfile(member) as f:
                            while f.read(1048576): pass
    except (OSError,EOFError,tarfile.TarError) as e: raise ValueError('备份归档损坏') from e
    return m,batch,roles

class Manager:
    def __init__(self, root):
        self.root=root; self.repo=root/'upstream'; self.state=root/'state.json'; self.env=root/'frappe.env'
        self.c=json.loads(self.state.read_text()) if self.state.exists() else {}
    def save(self):
        write(self.state,json.dumps(self.c,indent=2)); self.environment()
    def environment(self):
        c=self.c; vals=dict(CUSTOM_IMAGE=c['image'],CUSTOM_TAG=c['tag'],ERPNEXT_VERSION=c['tag'],PULL_POLICY='missing',DB_PASSWORD=c['db_password'],HTTP_PUBLISH_PORT=c['port'],FRAPPE_SITE_NAME_HEADER=c['site'])
        write(self.env,''.join(f"{k}='{v}'\n" for k,v in vals.items()))
    def dc(self,*args,capture=False):
        files=['compose.yaml','overrides/compose.mariadb.yaml','overrides/compose.redis.yaml','overrides/compose.noproxy.yaml']
        if self.c.get('mode')=='persistent': files.append(str(self.root/'persistent.json'))
        return run('docker','compose','--env-file',self.env,'-p',self.c['project'],*[v for f in files for v in ('-f',self.repo/f)],*args,capture=capture,cwd=self.repo)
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
        write(history/(key+'.json'),data)
        write(self.root/'operation.json',data)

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
            if record.get('action')=='image_update':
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
    def recover(self,dry_run=False,resolve=None):
        path=self.root/'operation.json'
        if not path.exists(): raise ValueError('无操作记录')
        record=json.loads(path.read_text())
        if record.get('site')!=self.c['site']: raise ValueError('操作站点不符')
        if resolve:
            if resolve!=record.get('id') or not recovery_required(record): raise ValueError('待核查编号不匹配')
            self.app_site()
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
                elif record['action']=='rollback' and failed in ('snapshot','maintenance','stop','backup','prepared'):
                    if touched: self.resume_services(record,restart=False)
                    previous=operation_by_id(self.root,record['source_id'])
                    self.operation_record(record,manual_check=False,changes_started=False)
                    write(self.root/'operation.json',json.dumps(previous,indent=2))
                    print('回滚准备失败，未切换源码，保留原更新记录。',file=sys.stderr)
                    return_to_source=True
                elif touched and record['action']=='rollback':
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

    def local_metadata(self,n):
        def read(path):
            return self.exec('sh','-c','if test -f "$1"; then cat "$1"; fi','sh','apps/'+n+'/'+path,capture=True)
        return declared_dependencies(read('pyproject.toml'),read(n+'/hooks.py'))
    def dependency_plan(self,names,available,installed,explicit,ref,action,plans,preview=False):
        versions={l.split()[0]:l.split()[1] for l in self.bench('version',capture=True).splitlines() if len(l.split())>=2}
        cache={}; tag_cache={}; attempts=0
        urls={n:self.exec('git','-C','apps/'+n,'remote','get-url',remote,capture=True).strip()
              for n,(remote,target) in plans.items()}
        local_cache={}
        def local(n):
            if n not in local_cache: local_cache[n]=self.local_metadata(n)
            return local_cache[n]
        def remote(n, url, target):
            key=(n,url,target)
            if key not in cache: cache[key]=remote_metadata(url,target,n)
            return cache[key]
        def check(n,dep,spec,version):
            if not spec or spec=='*': return
            if not version: raise CompatibilityError(f'无法确认 {dep} 版本约束 {spec}')
            try: self.exec('env/bin/python','-c','from packaging.specifiers import SpecifierSet; from packaging.version import Version; import sys; sys.exit(0 if Version(sys.argv[1]) in SpecifierSet(sys.argv[2]) else 1)',str(version),str(spec))
            except subprocess.CalledProcessError: raise CompatibilityError(f'{n} 依赖 {dep} {spec}，目标版本 {version} 不满足或约束无法解析')
        if installed-set(available):
            raise CompatibilityError('已安装 APP 缺少源码: '+', '.join(sorted(installed-set(available))))
        def evaluate(choices):
            order=[]; visiting=set(); metadata={}; selected={}; pins={}
            def visit(n):
                if n in visiting: raise CompatibilityError('循环依赖: '+n)
                if n in order: return
                visiting.add(n)
                if n in plans and action=='update':
                    _,target=plans[n]
                    if target=='latest':
                        if n not in choices: raise NeedRelease(n)
                        tag=choices[n]
                        target='refs/tags/'+tag if tag else None
                        selected[n]=tag or '保留当前版本'
                    if target:
                        sha,deps,version=remote(n,urls[n],target)
                        if n in selected:
                            if not version or version.removeprefix('v')!=tag.removeprefix('v'):
                                raise CompatibilityError(f'{n} 标签 {tag} 与源码版本 {version} 不一致')
                        pins[n]=sha
                    else:
                        deps=local(n); version=versions[n]
                elif n not in available:
                    if n=='frappe': raise CompatibilityError('Bench 中缺少 Frappe')
                    if n not in CAT:
                        if preview: raise CompatibilityError('请先登记依赖仓库: '+n)
                        discover_repo(self.root,n)
                    url,_=CAT[n]; branch=explicit.get(n) or (ref if action=='install' and n in names else None)
                    if not branch or branch=='latest':
                        if n not in choices: raise NeedRelease(n)
                        branch=choices[n]
                    target=resolve_ref(url,branch); sha,deps,version=remote(n,url,target); selected[n]=branch; pins[n]=sha
                    if not version and re.fullmatch(r'v?\d+\.\d+\.\d+',branch): version=branch.lstrip('v')
                else:
                    deps=local(n); version=versions.get(n)
                    wanted=explicit.get(n) or (ref if action=='install' and n in names else None)
                    if wanted and wanted!='latest':
                        if n not in CAT: raise ValueError('无法核对已有 APP 版本: '+n)
                        target=resolve_ref(CAT[n][0],wanted); sha,_,_=remote(n,CAT[n][0],target)
                        if self.exec('git','-C','apps/'+n,'rev-parse','HEAD',capture=True).strip()!=sha: raise ValueError('已有源码版本不同，请先 app update '+n)
                metadata[n]=(deps,version)
                for dep,spec in deps.items():
                    visit(dep); check(n,dep,spec,metadata[dep][1])
                visiting.remove(n); order.append(n)
            for n in names: visit(n)
            # Protect already installed consumers when a dependency is updated.
            for n in installed-set(metadata):
                if n in available:
                    for dep,spec in local(n).items():
                        if dep in metadata: check(n,dep,spec,metadata[dep][1])
            for n in plans:
                print(f'{n} 版本: {versions.get(n) or "未知"} -> {metadata[n][1] or "未知"}')
            return order,selected,pins
        def search(choices):
            nonlocal attempts
            attempts+=1
            if attempts>100: raise ValueError('自动版本搜索超过 100 次；请显式指定兼容 APP@REF')
            try: return evaluate(choices)
            except NeedRelease as e:
                n=e.name
                if n not in tag_cache:
                    tags=stable_tags(urls[n] if n in urls else CAT[n][0])
                    if n in urls:
                        current=release_number(versions.get(n))
                        if not tags: raise CompatibilityError(n+' 无正式版本，请指定 --ref')
                        tags=[t for t in tags if release_number(t)>current]+[None]
                    tag_cache[n]=tags
                last='没有正式版本标签'
                for tag in tag_cache[n]:
                    try: return search({**choices,n:tag})
                    except CompatibilityError as err:
                        last=str(err)
                        if n in urls and tag: print(f'{n} 跳过 {tag}: {last}')
                raise CompatibilityError(f'{n} 无可确认兼容的正式版本：{last}；请显式指定 APP@REF')
        result=search({})
        for n,tag in result[1].items():
            if n in plans and n in result[2]:
                plans[n]=(plans[n][0],'refs/tags/'+tag)
            print(f'{n} 选定版本: {tag}',flush=True)
        return result
    def app_site(self):
        # Only site directories containing site_config.json count as sites.
        raw=self.exec('sh','-c','for f in sites/*/site_config.json; do [ -f "$f" ] || continue; d=${f%/site_config.json}; printf "%s\\n" "${d#sites/}"; done',capture=True)
        sites=sorted(set(raw.splitlines()))
        if not sites: raise ValueError('未发现站点，取消 APP 操作')
        if len(sites)!=1: raise ValueError('检测到多个站点；当前版本仅支持单站点 APP 管理，取消操作: '+', '.join(sites))
        if sites[0]!=self.c['site']: raise ValueError('实际站点与部署配置不一致，取消 APP 操作: '+sites[0])
        print('自动选择站点: '+sites[0],flush=True)
        return sites[0]
    def confirm_app_removal(self, names):
        if not sys.stdin.isatty(): raise ValueError('卸载或移除 APP 需要交互确认')
        if input('确认卸载或移除 APP '+', '.join(names)+'（可能删除数据）？[y/N]: ').strip().lower() not in ('y','yes'):
            raise ValueError('取消')
    def image_app(self, action, names):
        self.app_site()
        if action=='install':
            if any(n not in self.c['apps'] for n in names): raise ValueError('APP 不在镜像清单中')
        elif action=='uninstall':
            if 'frappe' in names: raise ValueError('不可卸载 Framework')
            self.confirm_app_removal(names)
        else: raise ValueError('此操作需要持久化模式')
        record=dict(action='image_'+action,site=self.c['site'],site_changed=False)
        with self.maintenance(record):
            for n in names:
                self.operation_record(record,phase=action,current_app=n,site_changed=True)
                if action=='install': self.site('install-app',n)
                else: self.site('uninstall-app',n,'--yes')
    def build_assets(self,record,name,policy,before=None):
        scope='app'
        if policy=='auto' and before:
            raw=self.exec('git','-C','apps/'+name,'diff','--no-renames','--name-only','-z',before,'HEAD','--',capture=True)
            scope=asset_scope(raw.rstrip('\0').split('\0')) if raw else 'app'
            if scope=='skip':
                # If public assets are present, require the expected Bench link to resolve.
                link=self.exec('sh','-c','if [ ! -d "apps/$1/$1/public" ] || [ "sites/assets/$1" -ef "apps/$1/$1/public" ]; then echo ok; fi','sh',name,capture=True)
                if link.strip()!='ok': scope='app'
        record.setdefault('asset_plan',{})[name]=scope
        self.operation_record(record,phase='assets')
        print(f'{name} 资源构建: {scope}',flush=True)
        if scope=='app':
            self.bench('build','--app',name)

    def dynamic(self,action,names,ref=None,dirty="ask",preview=False,assets='auto'):
        explicit={}
        for item in names:
            name,sep,value=item.partition("@")
            if sep:
                if not value or ref or action not in ("install","update"): raise ValueError("版本参数冲突")
                if name in explicit: raise ValueError("重复指定 APP 版本: "+name)
                explicit[name]=value
        names=list(dict.fromkeys(item.partition("@")[0] for item in names))
        dirty_apps=set()
        if self.c['mode']!='persistent': raise ValueError('此操作需要持久化模式')
        self.app_site()
        available=self.exec('ls','apps',capture=True).split()
        installed={line.split()[0] for line in self.site('list-apps',capture=True).splitlines() if line.strip()}
        plans={}; heads={}
        if action=='install':
            if ref and len(names)!=1: raise ValueError('--ref 仅支持单个目标 APP')
            requested=set(names)
        for n in names:
            valid(n,r'[a-z][a-z0-9_]*')
            if n=='frappe' and action in ('remove','uninstall','update'): raise ValueError('不支持通过 APP 命令变更 Framework')
            if action in ('update','remove') and n not in available: raise ValueError('APP 不存在: '+n)
            if action=='remove' and n in installed: raise ValueError('请先从站点卸载 '+n)
            if action=='update':
                if self.exec('sh','-c','test -e "$1/.git" && echo yes || true','sh','apps/'+n,capture=True).strip()!='yes': raise ValueError('镜像预置 APP 不支持 Git 更新: '+n)
                heads[n]=self.exec('git','-C','apps/'+n,'rev-parse','HEAD',capture=True).strip()
                print(n+' 当前 Commit: '+heads[n],flush=True)
                target=choose_ref(n,explicit.get(n) or ref or ('latest' if preview else None)); valid(target,r'[A-Za-z0-9][A-Za-z0-9._/-]*')
                status=self.exec('git','-C','apps/'+n,'status','--porcelain',capture=True).strip()
                if status:
                    print(f'{n} 本地修改:\n{status}')
                    dirty_apps.add(n)
                remotes=self.exec('git','-C','apps/'+n,'remote',capture=True).split()
                remote=next((r for r in ('upstream','origin') if r in remotes),None)
                if remote is None and len(remotes)==1: remote=remotes[0]
                if remote is None: raise ValueError('无法确定 Git remote: '+n)
                url=self.exec('git','-C','apps/'+n,'remote','get-url',remote,capture=True).strip()
                if target!='latest': target=resolve_ref(url,target)
                plans[n]=(remote,target)
                print(n+' 目标: '+target,flush=True)
        selected={}; pins={}
        if action in ('install','update'):
            order,selected,pins=self.dependency_plan(names,available,installed,explicit,ref,action,plans,preview=preview)
            changes={n for n in plans if n in pins and pins[n]!=heads[n]}
            if action=='update' and not changes:
                print('无需变更')
                return
            names=[n for n in order if n in changes or (n not in plans and n not in installed)]
            for n in names:
                print(f'{n} 目标提交: {pins.get(n,"复用本地源码")}，资源: {assets if n in plans else "app"}')
            print('依赖执行计划: '+ ' -> '.join(names),flush=True)
            if not names: print('无需变更'); return
            if preview:
                print('预检结束，未修改部署。')
                return
            for n in sorted(dirty_apps.intersection(names)):
                choice=dirty
                if choice=='ask':
                    choice=input(n+' 输入 stash 保存修改后更新，其他输入取消: ').strip() if sys.stdin.isatty() else 'abort'
                if choice not in ('stash','backup'): raise ValueError('取消更新: '+n)
        if action in ('remove','uninstall'):
            for other in available:
                if other not in names and (action=='remove' or other in installed):
                    overlap=set(names)&set(self.local_metadata(other))
                    if overlap: raise ValueError(f'{other} 依赖 {sorted(overlap)}，禁止移除')
        if action in ('remove','uninstall'): self.confirm_app_removal(names)
        if action=='update' or (action=='install' and any(n in available and n not in installed for n in names)):
            helptext=self.bench('setup','requirements','--help',capture=True)
            requirements_args(helptext, next(iter(plans),names[0]))
        if action in ('install','update') and any(n not in available for n in names):
            if '--skip-assets' not in self.bench('get-app','--help',capture=True):
                raise ValueError('当前 Bench 不支持分阶段 get-app --skip-assets')
        record=dict(action=action,selected=selected,pins=pins,environment_changed=False,git_changes={},apps=names,status='in_progress',site=self.c['site'],site_changed=False,installed_before=sorted(installed),revisions_before=self.revisions())
        self.operation_record(record,phase='preflight')
        with self.maintenance(record):
            if action=='update': snapshot=self.update_snapshot(record,plans,dirty_apps)
            for n in names:
                self.operation_record(record,phase='app_prepare',current_app=n)
                print('执行 '+action+': '+n,flush=True)
                if action=='install' or (action=='update' and n not in plans):
                    self.operation_record(record,environment_changed=True,phase='dependencies')
                    if n not in available:
                        url,branch=CAT[n]; self.bench('get-app','--skip-assets','--branch',selected[n],url); available.append(n)
                        if self.exec('git','-C','apps/'+n,'rev-parse','HEAD',capture=True).strip()!=pins[n]: raise ValueError('远程版本已变化，请重新预检: '+n)
                        self.build_assets(record,n,assets)
                    elif n not in installed and n in available and n not in ('frappe','erpnext'):
                        self.bench(*requirements_args(helptext,n))
                        self.build_assets(record,n,assets)
                    if n not in installed:
                        self.operation_record(record,phase='site_install',site_changed=True)
                        self.site('install-app',n); installed.add(n)
                elif action=='update':
                    remote,target=plans[n]
                    before=self.exec('git','-C','apps/'+n,'rev-parse','HEAD',capture=True).strip()
                    if before!=record['revisions_before'][n] or before!=heads[n]: raise ValueError('更新前版本已变化')
                    self.operation_record(record,phase='fetch')
                    self.exec('git','-C','apps/'+n,'fetch',remote,target)
                    if self.exec('git','-C','apps/'+n,'rev-parse','FETCH_HEAD^{commit}',capture=True).strip()!=pins[n]: raise ValueError('远程版本已变化: '+n)
                    item=dict(old=before,new=pins[n],branch=self.exec('git','-C','apps/'+n,'branch','--show-current',capture=True).strip())
                    if item['branch']!=snapshot[n]['branch']: raise ValueError('更新前分支已变化')
                    record['git_changes'][n]=item
                    if n in dirty_apps:
                        if not self.exec('git','-C','apps/'+n,'status','--porcelain',capture=True).strip(): raise ValueError('工作区已变化')
                        item['stash_pending']=True
                        self.operation_record(record,phase='stash')
                        marker='fdm-before-update-'+str(time.time_ns())
                        self.exec('git','-C','apps/'+n,'stash','push','--include-untracked','-m',marker)
                        stash=self.exec('git','-C','apps/'+n,'rev-parse','refs/stash',capture=True).strip()
                        if not self.exec('git','-C','apps/'+n,'log','-1','--format=%s',stash,capture=True).strip().endswith(': '+marker):
                            raise ValueError('无法确认本次 Git stash')
                        self.app_git(n,'update-ref','refs/fdm/'+record['id']+'/stash',stash,'')
                        item.update(stash=stash,stash_pending=False)
                        self.operation_record(record,phase='stash_saved')
                        dest=self.root/'code-backups'; dest.mkdir(mode=0o700,exist_ok=True)
                        stash_record=dest/(n+'-'+str(time.time_ns())+'.json')
                        write(stash_record,json.dumps(dict(app=n,head=before,stash=stash,target=target)))
                        print('本地修改保存在 Git stash（更新成功后不自动应用）: '+stash+'; '+str(stash_record),flush=True)
                    if self.exec('git','-C','apps/'+n,'status','--porcelain',capture=True).strip(): raise ValueError('工作区仍有修改: '+n)
                    self.operation_record(record,phase='checkout')
                    self.exec('git','-C','apps/'+n,'checkout','--detach',pins[n])
                    self.operation_record(record,phase='dependencies',environment_changed=True)
                    self.bench(*requirements_args(helptext,n))
                    self.build_assets(record,n,assets,before if n not in dirty_apps else None)
                elif action=='uninstall':
                    self.operation_record(record,phase='uninstall',site_changed=True)
                    self.site('uninstall-app',n,'--yes')
                elif action=='remove':
                    self.operation_record(record,phase='remove',environment_changed=True)
                    self.bench('remove-app',n)
            self.operation_record(record,phase='dependency_check')
            self.exec('uv','pip','check','--python','/home/frappe/frappe-bench/env/bin/python')
            self.operation_record(record,phase='migrate',site_changed=True,migration_started=True)
            self.site('migrate')
            self.operation_record(record,phase='cache',migration_completed=True)
            self.site('clear-cache')
            self.site('clear-website-cache')
            self.operation_record(record,phase='save')
            self.c['apps']=self.exec('ls','apps',capture=True).split()
            self.save()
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
        site=valid(ask('站点','frappe.local'),r'[a-zA-Z0-9][a-zA-Z0-9.-]*'); project=valid(ask('Compose 项目','frappe'),r'[a-z0-9][a-z0-9_-]*'); port=int(ask('HTTP 端口','8000'))
        if not 1<=port<=65535: raise ValueError('端口超出范围')
        dbuser=ask('数据库管理员（内置 MariaDB 仅支持 root）','root')
        if dbuser!='root': raise ValueError('内置数据库仅支持 root')
        db=secret('数据库 root 密码'); admin=secret('Administrator 密码'); branch=valid(ask('Framework 分支','version-16'),r'version-(?:1[6-9]|[2-9][0-9])')
        apps=['erpnext'] if mode=='official' else ask('APP 空格分隔，可填 none','erpnext hrms').split(); apps=[] if apps==['none'] else apps
        if any(n not in CAT for n in apps): raise ValueError('未知 APP')
        if 'hrms' in apps and 'erpnext' not in apps: raise ValueError('HRMS 需要 ERPNext')
        apps=dependency_order(apps)
        self.c=dict(site=site,project=project,port=port,db_password=db,branch=branch,apps=apps,mode=mode,image='frappe/erpnext',tag='')
        if mode in ('official','persistent'): self.c['tag']=valid(ask('官方镜像精确标签','v16.64.0'),r'v(?:1[6-9]|[2-9][0-9])\.\d+\.\d+')
        run('git','clone','https://github.com/frappe/frappe_docker',self.repo)
        if mode=='custom': self.c['image'],self.c['tag']=self.build(apps)
        else: run('docker','pull',self.c['image']+':'+self.c['tag'])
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
    def backup(self,kind='manual'):
        base=backup_root(self)
        base.mkdir(mode=0o700,exist_ok=True)
        stamp=time.strftime('%Y%m%d-%H%M%S')+'-'+str(time.time_ns())
        final=base/stamp
        with tempfile.TemporaryDirectory(dir=base,prefix='.building-') as tmp:
            dest=P(tmp)/'data'
            dest.mkdir(mode=0o700)
            self.collect_backup(dest,stamp,kind)
            verify_backup(dest)
            if final.exists() or final.is_symlink(): raise ValueError('备份编号冲突')
            dest.rename(final)
        print('已校验本地备份:',final,flush=True)
        return final

    def collect_backup(self,dest,stamp,kind):
        base='/home/frappe/frappe-bench/sites/'+self.c['site']; source=base+'/private/backups/'
        def inventory():
            return set(self.dc('exec','-T','backend','sh','-c','if [ -d "$1" ]; then ls -1 "$1"; fi','sh',source,capture=True).splitlines())
        before=inventory(); self.site('backup','--with-files'); after=inventory()
        batch,roles=select_backup(after-before,self.c['site'])
        for name in roles.values(): self.dc('cp','backend:'+source+name,dest/name)
        self.dc('cp','backend:'+base+'/site_config.json',dest/'site_config.json')
        self.dc('cp','backend:/home/frappe/frappe-bench/sites/common_site_config.json',dest/'common_site_config.json')
        write(dest/'installed-apps.json',json.dumps(self.installed_apps(),indent=2))
        if self.c['mode']=='persistent': write(dest/'apps-lock.json',json.dumps(self.revisions(),indent=2))
        files={p.name:digest(p) for p in dest.iterdir() if p.is_file()}
        manifest=dict(schema_version=3,site=self.c['site'],mode=self.c['mode'],kind=kind,
                      id=stamp,fdm_version=VERSION,image=self.c['image']+':'+self.c['tag'],
                      backup_id=batch,files=files,
                      artifacts={role:{'file':name,'sha256':files[name]} for role,name in roles.items()})
        write(dest/'manifest.json',json.dumps(manifest,indent=2))

    def restore(self,folder,dry_run=False):
        folder=P(folder).resolve(); m,batch,roles=verify_backup(folder)
        if m['site']!=self.c['site'] or m['image']!=self.c['image']+':'+self.c['tag']: raise ValueError('站点或镜像不匹配')
        if self.c['mode']=='persistent' and ('apps-lock.json' not in m['files'] or json.loads((folder/'apps-lock.json').read_text())!=self.revisions()): raise ValueError('APP 版本不匹配')
        if m.get('schema_version')==3:
            if m['mode']!=self.c['mode'] or json.loads((folder/'installed-apps.json').read_text())!=self.installed_apps():
                raise ValueError('部署模式或已安装 APP 清单不匹配')
        print('恢复批次: '+batch); print(json.dumps(roles,ensure_ascii=False,indent=2))
        self.app_site()
        self.check_restore_keys(folder,roles)
        if dry_run:
            print('恢复预检通过，未执行写入。')
            return
        if input('输入站点名确认覆盖: ')!=self.c['site']: raise ValueError('取消')
        if verify_backup(folder)[0]!=m: raise ValueError('确认期间备份发生变化')
        self.check_restore_keys(folder,roles)
        record=dict(action='restore',site=self.c['site'],site_changed=False,source=str(folder),batch=batch)
        with self.maintenance(record):
            self.operation_record(record,phase='copy')
            self.check_restore_keys(folder,roles)
            self.restore_payload(record,folder,m,roles)

    def check_restore_keys(self,folder,roles):
        current=json.loads(self.exec('cat','sites/'+self.c['site']+'/site_config.json',capture=True))
        for name in (roles['site_config'],'site_config.json'):
            saved=json.loads((folder/name).read_text())
            if not isinstance(saved,dict) or not isinstance(current,dict): raise ValueError('站点配置无效')
            if current.get('encryption_key')!=saved.get('encryption_key'): raise ValueError('加密密钥不匹配，禁止自动恢复')

    def restore_payload(self,record,folder,m,roles):
        db,pub,priv=(folder/roles[role] for role in ('database','public_files','private_files'))
        target='/home/frappe/frappe-bench/sites/'+self.c['site']+'/private/backups/'
        for p in (db,pub,priv):
            if digest(p)!=m['files'][p.name]: raise ValueError('预检后备份发生变化')
            self.dc('cp',p,'backend:'+target+p.name)
            if m.get('schema_version')==3:
                copied=self.exec('sha256sum','--',target+p.name,capture=True).split()
                if not copied or copied[0]!=m['files'][p.name]:
                    raise ValueError('容器内恢复文件校验失败: '+p.name)
        self.operation_record(record,phase='restore',site_changed=True)
        self.site('restore',target+db.name,'--with-public-files',target+pub.name,'--with-private-files',target+priv.name,'--db-root-password',self.c['db_password'])
        self.operation_record(record,phase='migrate',migration_started=True)
        self.site('migrate')
        self.operation_record(record,phase='migrated',migration_completed=True)

    def update(self,tag):
        self.app_site()
        if self.c['mode']=='custom': image,tag=self.build(self.c['apps'])
        else:
            image=self.c['image']; valid(tag,r'v(?:1[6-9]|[2-9][0-9])\.\d+\.\d+'); run('docker','pull',image+':'+tag)
        record=dict(action='image_update',site=self.c['site'],site_changed=False,target=tag)
        with self.maintenance(record):
            self.operation_record(record,phase='image_switch')
            write(self.root/'previous.json',json.dumps(self.c))
            self.c.update(image=image,tag=tag)
            self.save()
            self.dc('up','-d','--no-deps','backend')
            self.operation_record(record,phase='migrate',site_changed=True)
            self.site('migrate')

def main():
    global COMMAND_TIMEOUT
    p=argparse.ArgumentParser(description='Frappe Docker Manager '+VERSION)
    p.add_argument('--version',action='version',version='Frappe Docker Manager '+VERSION)
    p.add_argument('--root',default=os.environ.get('FDM_ROOT','~/gitops/frappe'))
    p.add_argument('--lock-timeout',type=lock_timeout,default=30,help='操作锁等待秒数（默认 30）')
    p.add_argument('--debug',action='store_true',help='显示异常调用位置（不输出命令参数）')
    p.add_argument('--command-timeout',type=command_timeout,default=os.environ.get('FDM_COMMAND_TIMEOUT','3600'),help='每条部署外部命令的超时秒数，默认 3600')
    sub=p.add_subparsers(dest='cmd',required=True)
    hist=sub.add_parser('history',help='命令事件或维护操作记录')
    hist.add_argument('--limit',type=event_limit,default=20)
    hist.add_argument('--operations',action='store_true')
    hist.add_argument('--show',metavar='ID')
    hist.add_argument('--app')
    hist.add_argument('--status')
    sub.add_parser('doctor').add_argument('--lock-only',action='store_true')
    sub.add_parser('acknowledge',help='确认已人工核查中断的操作').add_argument('id')
    i=sub.add_parser('install'); i.add_argument('--mode',choices=['official','custom','persistent'],default='official')
    for n in ['start','stop','restart','status','list','available','version']: sub.add_parser(n)
    for n in ['app-install','app-uninstall']: sub.add_parser(n).add_argument('apps',nargs='+')
    backup_parser(sub)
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
    sub.add_parser('check-update',help='检查 GitHub 工具版本')
    su=sub.add_parser('self-update',help='从 GitHub 更新工具'); su.add_argument('--yes',action='store_true')
    a=p.parse_args()
    COMMAND_TIMEOUT=a.command_timeout
    if a.cmd in ('check-update','self-update'): return self_update(a.cmd=='check-update',getattr(a,'yes',False))
    if a.cmd=='verify-backup':
        _,batch,roles=verify_backup(a.folder); print('校验通过: '+batch); print(json.dumps(roles,ensure_ascii=False,indent=2)); return
    root=P(a.root).expanduser().resolve(); root.mkdir(parents=True,mode=0o700,exist_ok=True)
    os.umask(0o077)
    if a.cmd=='history':
        if a.show or a.operations or a.app or a.status: return operation_history(root,a)
        return history(root,a.limit)
    if a.cmd=='doctor': return doctor(root,a.lock_only)
    if getattr(a,'dry_run',False):
        with operation_lock(root,a.lock_timeout,shared=True):
            return dispatch(root,a)
    if a.cmd=='backup' and (a.task in ('status','list','show') or (a.task=='prune' and not a.apply)):
        with operation_lock(root,a.lock_timeout,shared=True):
            return dispatch(root,a)
    readonly=a.cmd in ('status','list','available','version') or (
        a.cmd=='app' and (a.action in ('search','releases','branches') or
                          (a.action=='registry' and a.registry_action=='list')))
    with operation_lock(root,a.lock_timeout,shared=readonly):
        if a.cmd=='acknowledge':
            return acknowledge(root,a.id)
        name='app '+a.action if a.cmd=='app' else a.cmd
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
