import ast
import tempfile
import tomllib
import json
import re
import subprocess
import sys
import time
from fdm_lib.base import (
    run,
    valid,
    write,
)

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


# Frappe 16.68 still dispatches ERPNext SQLite search hooks while saving
# Installed Applications after dropping Item. Limit the workaround to this
# one uninstall process. Keep normal locking, dependencies, backups and hooks.
REMOVE_ERPNEXT="""import os, sys
os.chdir('sites')
import frappe
from frappe.installer import remove_app
from frappe.utils.synchronization import filelock
from frappe.search import sqlite_search

def remaining_indexes():
    classes = original()
    if not frappe.flags.in_uninstall:
        return classes
    return [cls for cls in classes if not cls.__module__.startswith('erpnext.')]

try:
    frappe.init(site=sys.argv[1])
    frappe.connect()
    with filelock('uninstall_app'):
        original = sqlite_search.get_search_classes
        sqlite_search.get_search_classes = remaining_indexes
        try:
            remove_app(app_name='erpnext', yes=True)

        finally:
            sqlite_search.get_search_classes = original
finally:
    frappe.destroy()
"""


REFRESH_INSTALLED="""import os,sys
os.chdir('sites')
import frappe
try:
    frappe.init(site=sys.argv[1])
    frappe.connect()
    from frappe.defaults import _clear_cache
    _clear_cache("__global")
    actual=frappe.get_installed_apps()
    if 'erpnext' in actual or 'frappe' not in actual:
        raise RuntimeError("ERPNext uninstall did not update installed_apps")
    frappe.get_single("Installed Applications").update_versions()
    frappe.db.commit()
    frappe.clear_cache()
finally:
    frappe.destroy()
"""


class AppManager:
    def uninstall_site_app(self,n):
        if n=='erpnext' and self.c.get('image')=='frappe/erpnext' and self.c.get('tag') in ('v16.64.0','v16.64.1'):
            self.exec('env/bin/python','-c',REMOVE_ERPNEXT,self.c['site'])
            if n in self.installed_apps():
                # The list-apps view can lag the authoritative installed_apps list.
                self.exec('env/bin/python','-c',REFRESH_INSTALLED,self.c['site'])
                if n in self.installed_apps(): raise ValueError('ERPNext 未卸载，请检查站点依赖')
        else:
            self.site('uninstall-app',n,'--yes')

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
        sites=self.site_names()
        if not sites: raise ValueError('未发现站点，取消 APP 操作')
        if len(sites)!=1: raise ValueError('检测到多个站点；禁止变更共享 Bench，取消操作: '+', '.join(sites))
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
                else: self.uninstall_site_app(n)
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
        if action=='update' or (action=='install' and any(n in available and n not in installed and n not in ('frappe','erpnext') for n in names)):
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
                    self.uninstall_site_app(n)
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
