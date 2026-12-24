#!/usr/bin/env python3
import gzip, tarfile, ast, tempfile, tomllib, argparse, contextlib, getpass, json, os, re, subprocess, sys, time, pathlib, hashlib, fcntl
P=pathlib.Path
VERSION="0.2.13-alpha"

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
        subprocess.run(['sh',str(repo/'install.sh')],check=True,cwd=repo)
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

def doctor(root):
    path=root/'.lock'
    print('部署目录：',root)
    print('锁文件：',path)
    print('持锁 PID：',lock_holders(path) if path.exists() else '无锁文件')
    try:
        with operation_lock(root,0): print('独占锁检查：可获取')
    except LockTimeout: print('独占锁检查：占用中'); return 1
    return 0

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
    return subprocess.run(list(map(str,args)),check=True,cwd=cwd,text=True,stdout=subprocess.PIPE if capture else None).stdout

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
    result=dict(deps)
    if hooks:
        for node in ast.parse(hooks).body:
            if isinstance(node,(ast.Assign,ast.AnnAssign)):
                targets=node.targets if isinstance(node,ast.Assign) else [node.target]
                if any(isinstance(t,ast.Name) and t.id=='required_apps' for t in targets):
                    try: values=ast.literal_eval(node.value)
                    except (ValueError,TypeError): raise ValueError('required_apps 非静态声明，需人工确认')
                    if isinstance(values,str): values=[values]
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
        if not version:
            match=re.search(r'''(?m)^__version__\s*=\s*['"]([^'"]+)['"]''',read(name+'/__init__.py'))
            if match: version=match.group(1)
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

def verify_backup(folder):
    folder=P(folder).resolve()
    m=json.loads((folder/'manifest.json').read_text())
    if m.get('schema_version',1) not in (1,2): raise ValueError('未知备份清单版本')
    files=m['files']
    for name,h in files.items():
        path=folder/name
        if P(name).name!=name or path.is_symlink() or not path.is_file() or digest(path)!=h: raise ValueError('备份校验失败: '+name)
    batch,roles=select_backup(files,m['site'])
    if m.get('schema_version')==2 and (m.get('backup_id')!=batch or m.get('artifacts')!={role:{'file':name,'sha256':files[name]} for role,name in roles.items()}): raise ValueError('备份批次清单不匹配')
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
        record.update(changes, time=time.time())
        write(self.root/'operation.json',json.dumps(record,indent=2))
    def recover_pre_site(self, record):
        if record.get('site')!=self.c['site'] or record.get('action')!='install' or record.get('site_changed') is not False:
            raise ValueError('无法确认未变更站点数据库，禁止自动恢复')
        if record.get('status') not in ('in_progress','failed','recovering'):
            raise ValueError('没有可恢复的安装操作')
        if self.installed_apps()!=record['installed_before']:
            raise ValueError('站点 APP 清单发生变化，禁止自动恢复')
        current=self.revisions()
        if any(current.get(n)!=rev for n,rev in record['revisions_before'].items()):
            raise ValueError('原有 APP 版本发生变化，禁止自动恢复')
        self.exec('uv','pip','check','--python','/home/frappe/frappe-bench/env/bin/python')
        self.site('clear-cache'); self.site('clear-website-cache')
        self.operation_record(record,status='recovering')
        try:
            self.dc('restart','backend')
            services=record['running_before']
            if services: self.dc('start',*services)
            if not record['maintenance_before']: self.site('set-maintenance-mode','off')
            self.operation_record(record,status='recovered',phase='service_recovery')
        except Exception:
            self.site('set-maintenance-mode','on')
            raise
        print('原有服务已尝试恢复；请验证网页和静态资源。失败 APP 源码保留。',flush=True)
    def recover(self):
        path=self.root/'operation.json'
        if not path.exists(): raise ValueError('无操作记录')
        record=json.loads(path.read_text())
        if not all(k in record for k in ('installed_before','revisions_before','running_before','maintenance_before')):
            raise ValueError('旧版记录缺少恢复基线，请按 README 手动检查恢复')
        self.recover_pre_site(record)
    @contextlib.contextmanager
    def maintenance(self, record=None):
        services=('frontend','scheduler','queue-short','queue-long','websocket')
        running=[n for n in self.dc('ps','--services','--status','running',capture=True).split() if n in services]
        config=json.loads(self.exec('cat','sites/'+self.c['site']+'/site_config.json',capture=True))
        prior=bool(config.get('maintenance_mode',0))
        if record is not None:
            self.operation_record(record,running_before=running,maintenance_before=prior,phase='backup')
        self.site('set-maintenance-mode','on')
        try:
            if running: self.dc('stop',*running)
            backup=self.backup()
            if record is not None: self.operation_record(record,backup=str(backup),phase='prepared')
        except Exception:
            if running: self.dc('start',*running)
            if not prior: self.site('set-maintenance-mode','off')
            raise
        try:
            yield
            self.dc('restart','backend')
            # Successful operations also recover services stopped by an earlier failed install.
            self.dc('up','-d')
            self.site('set-maintenance-mode','off')
        except Exception:
            if record is not None:
                self.operation_record(record,status='failed')
                if record.get('action')=='install' and record.get('site_changed') is False:
                    try: self.recover_pre_site(record)
                    except Exception as err:
                        self.operation_record(record,status='failed',recovery_error=type(err).__name__)
                        print('自动恢复检查未通过，保留维护模式；请人工检查。',file=sys.stderr)
                    raise
            print('变更阶段失败：保持维护模式，请检查 APP 状态后手动恢复。',file=sys.stderr)
            raise
    def local_metadata(self,n):
        def read(path):
            return self.exec('sh','-c','if test -f "$1"; then cat "$1"; fi','sh','apps/'+n+'/'+path,capture=True)
        return declared_dependencies(read('pyproject.toml'),read(n+'/hooks.py'))
    def dependency_plan(self,names,available,installed,explicit,ref,action,plans):
        versions={l.split()[0]:l.split()[1] for l in self.bench('version',capture=True).splitlines() if len(l.split())>=2}
        cache={}; tag_cache={}; attempts=0
        def remote(n, url, target):
            key=(n,url,target)
            if key not in cache: cache[key]=remote_metadata(url,target,n)
            return cache[key]
        def check(n,dep,spec,version):
            if not spec or spec=='*': return
            if not version: raise CompatibilityError(f'无法确认 {dep} 版本约束 {spec}')
            try: self.exec('env/bin/python','-c','from packaging.specifiers import SpecifierSet; from packaging.version import Version; import sys; sys.exit(0 if Version(sys.argv[1]) in SpecifierSet(sys.argv[2]) else 1)',str(version),str(spec))
            except subprocess.CalledProcessError: raise CompatibilityError(f'{n} 依赖 {dep} {spec}，目标版本 {version} 不满足或约束无法解析')
        def evaluate(choices):
            order=[]; visiting=set(); metadata={}; selected={}; pins={}
            def visit(n):
                if n in visiting: raise CompatibilityError('循环依赖: '+n)
                if n in order: return
                visiting.add(n)
                if n in plans and action=='update':
                    remote_name,target=plans[n]; url=self.exec('git','-C','apps/'+n,'remote','get-url',remote_name,capture=True).strip()
                    sha,deps,version=remote(n,url,target); pins[n]=sha
                elif n not in available:
                    if n not in CAT: discover_repo(self.root,n)
                    url,_=CAT[n]; branch=explicit.get(n) or (ref if action=='install' and n in names else None)
                    if not branch or branch=='latest':
                        if n not in choices: raise NeedRelease(n)
                        branch=choices[n]
                    target=resolve_ref(url,branch); sha,deps,version=remote(n,url,target); selected[n]=branch; pins[n]=sha
                    if not version and re.fullmatch(r'v?\d+\.\d+\.\d+',branch): version=branch.lstrip('v')
                else:
                    deps=self.local_metadata(n); version=versions.get(n)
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
                    for dep,spec in self.local_metadata(n).items():
                        if dep in metadata: check(n,dep,spec,metadata[dep][1])
            return order,selected,pins
        def search(choices):
            nonlocal attempts
            attempts+=1
            if attempts>100: raise ValueError('自动版本搜索超过 100 次；请显式指定兼容 APP@REF')
            try: return evaluate(choices)
            except NeedRelease as e:
                n=e.name
                if n not in tag_cache: tag_cache[n]=stable_tags(CAT[n][0])
                last='没有正式版本标签'
                for tag in tag_cache[n]:
                    try: return search({**choices,n:tag})
                    except CompatibilityError as err: last=str(err)
                raise CompatibilityError(f'{n} 无可确认兼容的正式版本：{last}；请显式指定 APP@REF')
        result=search({})
        for n,tag in result[1].items(): print(f'{n} 选定版本: {tag}',flush=True)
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
        self.backup()
        for n in names:
            if action=='install': self.site('install-app',n)
            else: self.site('uninstall-app',n,'--yes')
    def dynamic(self,action,names,ref=None,dirty="ask"):
        explicit={}
        for item in names:
            name,sep,value=item.partition("@")
            if sep:
                if not value or ref or action not in ("install","update"): raise ValueError("版本参数冲突")
                explicit[name]=value
        names=list(dict.fromkeys(item.partition("@")[0] for item in names))
        dirty_apps=set()
        if self.c['mode']!='persistent': raise ValueError('此操作需要持久化模式')
        if action in ('install','uninstall','remove'): self.app_site()
        available=self.exec('ls','apps',capture=True).split()
        installed={line.split()[0] for line in self.site('list-apps',capture=True).splitlines() if line.strip()}
        plans={}
        if action=='install':
            if ref and len(names)!=1: raise ValueError('--ref 仅支持单个目标 APP')
            requested=set(names)
        for n in names:
            valid(n,r'[a-z][a-z0-9_]*')
            if n=='frappe' and action in ('remove','uninstall'): raise ValueError('不可移除或安装 Framework')
            if action in ('update','remove') and n not in available: raise ValueError('APP 不存在: '+n)
            if action=='remove' and n in installed: raise ValueError('请先从站点卸载 '+n)
            if action=='update':
                if self.exec('sh','-c','test -e "$1/.git" && echo yes || true','sh','apps/'+n,capture=True).strip()!='yes': raise ValueError('镜像预置 APP 不支持 Git 更新: '+n)
                print(n+' 当前 Commit: '+self.exec('git','-C','apps/'+n,'rev-parse','HEAD',capture=True).strip(),flush=True)
                target=choose_ref(n,explicit.get(n) or ref); valid(target,r'[A-Za-z0-9][A-Za-z0-9._/-]*')
                status=self.exec('git','-C','apps/'+n,'status','--porcelain',capture=True).strip()
                if status:
                    print(f'{n} 本地修改:\n{status}')
                    choice=dirty
                    if choice=='ask':
                        choice=input('输入 stash 保存修改后更新，其他输入取消: ').strip() if sys.stdin.isatty() else 'abort'
                    if choice not in ('stash','backup'): raise ValueError('取消更新: '+n)
                    dirty_apps.add(n)
                remotes=self.exec('git','-C','apps/'+n,'remote',capture=True).split()
                remote=next((r for r in ('upstream','origin') if r in remotes),None)
                if remote is None and len(remotes)==1: remote=remotes[0]
                if remote is None: raise ValueError('无法确定 Git remote: '+n)
                url=self.exec('git','-C','apps/'+n,'remote','get-url',remote,capture=True).strip()
                target=resolve_ref(url,target)
                plans[n]=(remote,target)
                print(n+' 目标: '+target,flush=True)
        selected={}; pins={}
        if action in ('install','update'):
            order,selected,pins=self.dependency_plan(names,available,installed,explicit,ref,action,plans)
            names=[n for n in order if n in plans or n not in installed]
            print('依赖执行计划: '+ ' -> '.join(names),flush=True)
            if not names: print('无需变更'); return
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
        record=dict(action=action,apps=names,status='in_progress',site=self.c['site'],site_changed=False,installed_before=sorted(installed),revisions_before=self.revisions())
        self.operation_record(record,phase='preflight')
        with self.maintenance(record):
            for n in names:
                self.operation_record(record,phase='app_prepare',current_app=n)
                print('执行 '+action+': '+n,flush=True)
                if action=='install' or (action=='update' and n not in plans):
                    if n not in available:
                        url,branch=CAT[n]; self.bench('get-app','--skip-assets','--branch',selected[n],url); available.append(n)
                        if self.exec('git','-C','apps/'+n,'rev-parse','HEAD',capture=True).strip()!=pins[n]: raise ValueError('远程版本已变化，请重新预检: '+n)
                        self.operation_record(record,phase='assets')
                        self.bench('build','--app',n)
                    elif n not in installed and n in available and n not in ('frappe','erpnext'):
                        self.bench(*requirements_args(helptext,n))
                        self.operation_record(record,phase='assets')
                        self.bench('build','--app',n)
                    if n not in installed:
                        self.operation_record(record,phase='site_install',site_changed=True)
                        self.site('install-app',n); installed.add(n)
                elif action=='update':
                    remote,target=plans[n]
                    if n in dirty_apps:
                        before=self.exec('git','-C','apps/'+n,'rev-parse','HEAD',capture=True).strip()
                        self.exec('git','-C','apps/'+n,'stash','push','--include-untracked','-m','fdm-before-update-'+str(time.time_ns()))
                        stash=self.exec('git','-C','apps/'+n,'rev-parse','refs/stash',capture=True).strip()
                        dest=self.root/'code-backups'; dest.mkdir(mode=0o700,exist_ok=True)
                        stash_record=dest/(n+'-'+str(time.time_ns())+'.json')
                        write(stash_record,json.dumps(dict(app=n,head=before,stash=stash,target=target)))
                        print('本地修改保存在 Git stash（不自动恢复）: '+stash+'; '+str(stash_record),flush=True)
                    if self.exec('git','-C','apps/'+n,'status','--porcelain',capture=True).strip(): raise ValueError('工作区仍有修改: '+n)
                    self.exec('git','-C','apps/'+n,'fetch',remote,target)
                    if self.exec('git','-C','apps/'+n,'rev-parse','FETCH_HEAD^{commit}',capture=True).strip()!=pins[n]: raise ValueError('远程版本已变化: '+n)
                    self.exec('git','-C','apps/'+n,'checkout','--detach','FETCH_HEAD')
                    print(n+' 更新后 Commit: '+self.exec('git','-C','apps/'+n,'rev-parse','HEAD',capture=True).strip(),flush=True)
                    self.bench(*requirements_args(helptext,n))
                    self.bench('build','--app',n)
                elif action=='uninstall': self.site('uninstall-app',n,'--yes')
                elif action=='remove': self.bench('remove-app',n)
            self.exec('uv','pip','check','--python','/home/frappe/frappe-bench/env/bin/python')
            self.operation_record(record,phase='migrate',site_changed=True)
            self.site('migrate')
            self.site('clear-cache')
            self.site('clear-website-cache')
        self.c['apps']=self.exec('ls','apps',capture=True).split(); self.save()
        self.operation_record(record,status='completed',phase='completed')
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
    def backup(self):
        stamp=time.strftime('%Y%m%d-%H%M%S')+'-'+str(time.time_ns()); dest=self.root/'backups'/stamp; dest.mkdir(parents=True,mode=0o700)
        base='/home/frappe/frappe-bench/sites/'+self.c['site']; source=base+'/private/backups/'
        def inventory():
            return set(self.dc('exec','-T','backend','sh','-c','if [ -d "$1" ]; then ls -1 "$1"; fi','sh',source,capture=True).splitlines())
        before=inventory(); self.site('backup','--with-files'); after=inventory()
        batch,roles=select_backup(after-before,self.c['site'])
        for name in roles.values(): self.dc('cp','backend:'+source+name,dest/name)
        self.dc('cp','backend:'+base+'/site_config.json',dest/'site_config.json')
        if self.c['mode']=='persistent': write(dest/'apps-lock.json',json.dumps(self.revisions(),indent=2))
        files={p.name:digest(p) for p in dest.iterdir() if p.is_file()}
        write(dest/'manifest.json',json.dumps(dict(schema_version=2,site=self.c['site'],image=self.c['image']+':'+self.c['tag'],backup_id=batch,files=files,artifacts={role:{'file':name,'sha256':files[name]} for role,name in roles.items()}),indent=2))
        try: verify_backup(dest)
        except Exception:
            (dest/'manifest.json').unlink(); raise
        print(dest); return dest
    def restore(self,folder,dry_run=False):
        folder=P(folder).resolve(); m,batch,roles=verify_backup(folder)
        if m['site']!=self.c['site'] or m['image']!=self.c['image']+':'+self.c['tag']: raise ValueError('站点或镜像不匹配')
        if self.c['mode']=='persistent' and ('apps-lock.json' not in m['files'] or json.loads((folder/'apps-lock.json').read_text())!=self.revisions()): raise ValueError('APP 版本不匹配')
        db,pub,priv=(folder/roles[role] for role in ('database','public_files','private_files'))
        print('恢复批次: '+batch); print(json.dumps(roles,ensure_ascii=False,indent=2))
        if dry_run: return
        if input('输入站点名确认覆盖: ')!=self.c['site']: raise ValueError('取消')
        current=json.loads(self.dc('exec','-T','backend','cat','sites/'+self.c['site']+'/site_config.json',capture=True)); saved=json.loads((folder/roles['site_config']).read_text())
        if current.get('encryption_key')!=saved.get('encryption_key'): raise ValueError('加密密钥不匹配，禁止自动恢复')
        self.backup(); self.site('set-maintenance-mode','on'); self.dc('stop','frontend','scheduler','queue-short','queue-long','websocket')
        base='/home/frappe/frappe-bench/sites/'+self.c['site']; target=base+'/private/backups/'
        for p in (db,pub,priv): self.dc('cp',p,'backend:'+target+p.name)
        self.site('restore',target+db.name,'--with-public-files',target+pub.name,'--with-private-files',target+priv.name,'--db-root-password',self.c['db_password'])
        self.site('migrate'); self.site('set-maintenance-mode','off'); self.dc('up','-d')
    def update(self,tag):
        if self.c['mode']=='custom': image,tag=self.build(self.c['apps'])
        else:
            image=self.c['image']; valid(tag,r'v(?:1[6-9]|[2-9][0-9])\.\d+\.\d+'); run('docker','pull',image+':'+tag)
        self.site('set-maintenance-mode','on'); self.dc('stop','frontend','scheduler','queue-short','queue-long','websocket'); self.backup(); write(self.root/'previous.json',json.dumps(self.c)); self.c.update(image=image,tag=tag); self.save(); self.dc('up','-d','backend'); self.site('migrate'); self.site('set-maintenance-mode','off'); self.dc('up','-d')

def main():
    p=argparse.ArgumentParser(description='Frappe Docker Manager '+VERSION); p.add_argument('--version',action='version',version='Frappe Docker Manager '+VERSION); p.add_argument('--root',default=os.environ.get('FDM_ROOT','~/gitops/frappe')); p.add_argument('--lock-timeout',type=lock_timeout,default=30,help='操作锁等待秒数（默认 30）'); p.add_argument('--debug',action='store_true',help='显示异常调用位置（不输出命令参数）'); sub=p.add_subparsers(dest='cmd',required=True); sub.add_parser('doctor')
    i=sub.add_parser('install'); i.add_argument('--mode',choices=['official','custom','persistent'],default='official')
    for n in ['start','stop','restart','status','backup','list','available','version']: sub.add_parser(n)
    for n in ['app-install','app-uninstall']: sub.add_parser(n).add_argument('apps',nargs='+')
    r=sub.add_parser('restore'); r.add_argument('folder'); r.add_argument('--dry-run',action='store_true'); sub.add_parser('verify-backup').add_argument('folder'); sub.add_parser('update').add_argument('--tag',default='')
    app=sub.add_parser('app'); actions=app.add_subparsers(dest='action',required=True)
    for action in ('install','update','uninstall','remove'):
        q=actions.add_parser(action); q.add_argument('names',nargs='*'); q.add_argument('--ref','--tag','--branch',dest='ref'); q.add_argument('--dirty',choices=['ask','abort','stash','backup'],default='ask'); q.add_argument('--all',action='store_true'); q.add_argument('--latest',action='store_true',help='安装时自动选择兼容正式标签（默认）')
    reg=actions.add_parser('registry').add_subparsers(dest='registry_action',required=True)
    reg.add_parser('list')
    add=reg.add_parser('add'); add.add_argument('name'); add.add_argument('url')
    reg.add_parser('remove').add_argument('name')
    for action in ('releases','branches','search'): actions.add_parser(action).add_argument('name')
    sub.add_parser('migrate'); sub.add_parser('recover',help='仅恢复有完整基线且未进入站点安装的失败操作')
    sub.add_parser('check-update',help='检查 GitHub 工具版本')
    su=sub.add_parser('self-update',help='从 GitHub 更新工具'); su.add_argument('--yes',action='store_true')
    a=p.parse_args();
    if a.cmd in ('check-update','self-update'): return self_update(a.cmd=='check-update',getattr(a,'yes',False))
    if a.cmd=='verify-backup':
        _,batch,roles=verify_backup(a.folder); print('校验通过: '+batch); print(json.dumps(roles,ensure_ascii=False,indent=2)); return
    root=P(a.root).expanduser().resolve(); root.mkdir(parents=True,mode=0o700,exist_ok=True)
    os.umask(0o077)
    if a.cmd=='doctor': return doctor(root)
    with operation_lock(root,a.lock_timeout,shared=a.cmd in ('status','list','available','version')):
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
            names=a.names
            if a.latest and (a.action!='install' or a.ref): raise ValueError('--latest 仅用于安装且不可与 --ref 同用')
            if a.all and a.action=='update': names=[n for n,r in m.revisions().items() if not r.startswith('image:')]
            if not names: raise ValueError('请指定 APP')
            if m.c['mode']!='persistent' and a.action in ('install','uninstall'):
                if a.ref or a.latest or any('@' in n for n in names): raise ValueError('镜像模式不支持指定 APP 版本')
                return m.image_app(a.action,names)
            if a.action=='install': names=normalize_install_sources(root,names)
            return m.dynamic(a.action,names,a.ref,a.dirty)
        if a.cmd=='recover': return m.recover()
        if a.cmd=='migrate':
            with m.maintenance(): m.site('migrate')
            return
        if a.cmd=='backup': return m.backup()
        if a.cmd=='restore': return m.restore(a.folder,a.dry_run)
        if a.cmd=='update':
            if m.c['mode']=='persistent': return m.dynamic('update',[n for n,r in m.revisions().items() if not r.startswith('image:')])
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
    except (ValueError,RuntimeError,OSError,subprocess.CalledProcessError,subprocess.TimeoutExpired) as e:
        if '--debug' in sys.argv:
            import traceback
            for frame in traceback.extract_tb(e.__traceback__):
                print(f'{frame.filename}:{frame.lineno} {frame.name}',file=sys.stderr)
        print('操作失败；请检查日志和部署状态，勿删除数据卷。 '+(str(e) if isinstance(e,(ValueError,RuntimeError)) else type(e).__name__),file=sys.stderr); sys.exit(1)
