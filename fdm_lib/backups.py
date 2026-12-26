import subprocess
import shutil
import gzip
import tarfile
import tempfile
import argparse
import json
import os
import re
import sys
import time
import hashlib
from pathlib import Path as P
from fdm_lib import base
from fdm_lib.base import (
    digest,
    run,
    write,
)

BACKUP_SUFFIXES = {'database':'-database.sql.gz','public_files':'-files.tar','private_files':'-private-files.tar','site_config':'-site_config_backup.json'}

def backup_batches(names, site):
    batches={}
    for name in names:
        for role,suffix in sorted(BACKUP_SUFFIXES.items(),key=lambda item:-len(item[1])):
            if name.endswith(suffix):
                prefix=name[:-len(suffix)]
                slug=site.replace('.','_')
                if re.fullmatch(r'\d{8}_\d{6}-.+',prefix) and prefix[16:] in (slug,slug.replace('-','_')):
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


def secondary(manager):
    return bool(manager.primary_site and manager.primary_site!=manager.c['site'])


def scoped_directory(manager,path):
    if secondary(manager):
        from .sites import site_name
        for part in ('by-site',site_name(manager.c['site'])):
            path=path/part
            if path.is_symlink(): raise ValueError('备份路径不可为符号链接')
    return path


def backup_root(manager):
    path=manager.root/'backups'
    if path.is_symlink(): raise ValueError('备份根目录不可为符号链接')
    return scoped_directory(manager,path)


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
    return scoped_directory(manager,path),token


def copy_backup(manager, folder, path, expected=None):
    target,token=target_directory(manager,path,expected=expected)
    m,_,_=verify_backup(folder)
    if m['site']!=manager.c['site']: raise ValueError('备份站点不符')
    target.mkdir(parents=True,exist_ok=True,mode=0o700)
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
    remote,target_token=target_directory(manager,offsite) if offsite else (None,None)
    cutoff=time.time_ns()-days*86400*10**9
    eligible=[]
    for folder in backup_folders(base):
        resolve_backup(base,folder.name)
        m=read_manifest(folder)
        if m['site']!=manager.c['site'] or m.get('schema_version')!=3: continue
        if m.get('kind')=='checkpoint': continue
        verify_backup(folder)
        eligible.append((folder,m))
    # Do not count an incompatible new ordinary backup as a replacement for
    # the last usable point. Preflight before planning AND before deletion.
    def protect_latest():
        if not eligible: return
        latest,reference=eligible[0]
        if resolve_backup(base,latest.name)!=latest or read_manifest(latest)!=reference:
            raise ValueError('保护批次已变化')
        manager.restore(latest,dry_run=True)
    protect_latest()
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
        protect_latest()
        if verify_backup(folder)[0]!=m: raise ValueError('清单已变更')
        if remote:
            active,token=target_directory(manager,offsite,expected=target_token)
            if active!=remote or verify_backup(resolve_backup(active,folder.name))[0]!=m:
                raise ValueError('异地副本已变化')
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
    verify=actions.add_parser('verify',help='离线校验完整性，--deep 同时预检当前站点恢复条件')
    choice=verify.add_mutually_exclusive_group()
    choice.add_argument('folder',nargs='?')
    choice.add_argument('--all',action='store_true')
    verify.add_argument('--deep',action='store_true')
    verify.add_argument('--from-dir')
    health=actions.add_parser('health',help='检查最近普通完整备份时效及恢复条件')
    health.add_argument('--max-age-hours',type=positive,default=24)
    health.add_argument('--from-dir')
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
    name='fdm-backup-'+hashlib.sha256((str(manager.root)+(':'+manager.c['site'] if secondary(manager) else '')).encode()).hexdigest()[:16]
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
    if not cli.is_file() or digest(cli)!=digest(P(getattr(__loader__,'archive',P(__file__).parent.parent/'fdm.py'))):
        raise ValueError('请先用 sh install.sh 安装同版 CLI')
    args=[cli,'--root',manager.root,'--lock-timeout','300','--command-timeout',str(base.COMMAND_TIMEOUT),'--site',manager.c['site'],'backup','run']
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
    if task in ('verify','health'):
        if a.from_dir: base=target_directory(manager,a.from_dir)[0]
        if task=='health':
            from .readiness import check_backup
            try:
                batch=check_backup(manager,a.max_age_hours,base)
                print('备份健康检查通过',manager.c['site'],batch,'时限(小时)',a.max_age_hours)
                return 0
            except (OSError,ValueError,KeyError,RuntimeError,subprocess.SubprocessError) as error:
                print('备份健康检查失败',manager.c['site'],str(error) if isinstance(error,ValueError) else type(error).__name__)
                return 1
        folders=backup_folders(base) if a.all else [resolve_backup(base,a.folder or 'latest')]
        if not folders: raise ValueError('没有备份')
        failed=0
        for item in folders:
            try:
                folder=resolve_backup(base,item.name)
                if a.deep: manager.restore(folder,dry_run=True)
                elif verify_backup(folder)[0]['site']!=manager.c['site']: raise ValueError('站点不匹配')
                print(item.name,'恢复预检通过' if a.deep else '离线完整性通过')
            except (OSError,ValueError,KeyError,RuntimeError,subprocess.SubprocessError) as error:
                failed+=1
                print(item.name,'失败',str(error) if isinstance(error,ValueError) else type(error).__name__)
        print('共',len(folders),'失败',failed)
        return int(bool(failed))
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
    if m.get('schema_version')==3: check_site_archives(folder,m,roles)
    return m,batch,roles


def check_site_archives(folder,manifest,roles):
    # Bench v16 strips two path components when unpacking into the target site.
    for role,area in (('public_files','public'),('private_files','private')):
        with tarfile.open(folder/roles[role],'r:') as archive:
            found=False
            for member in archive:
                found=True
                parts=member.name.split('/')
                if (parts[:2] not in (['.',manifest['site']],['sites',manifest['site']]) or
                        parts[2:4]!=[area,'files'] or '..' in parts or not (member.isfile() or member.isdir())):
                    raise ValueError('附件路径不符合站点和公开/私有目录: '+role)
            if not found: raise ValueError('空附件归档: '+role)


class BackupManager:
    def backup(self,kind='manual'):
        base=backup_root(self)
        base.mkdir(mode=0o700,parents=True,exist_ok=True)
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
                      id=stamp,fdm_version=self.version,image=self.c['image']+':'+self.c['tag'],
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
        if self.multi:
            if m.get('schema_version')!=3: raise ValueError('多站点恢复需要 V3 完整备份')
            self.independent(self.site_names())
        else: self.app_site()
        self.check_restore_keys(folder,roles)
        if dry_run:
            print('恢复预检通过，未执行写入。')
            return
        if input('输入站点名确认覆盖: ')!=self.c['site']: raise ValueError('取消')
        if verify_backup(folder)[0]!=m: raise ValueError('确认期间备份发生变化')
        self.check_restore_keys(folder,roles)
        record=dict(action='restore',site=self.c['site'],site_changed=False,source=str(folder),batch=batch)
        with (self.site_guard(record) if self.multi else self.maintenance(record)):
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
        target+='fdm-'+os.urandom(12).hex()+'/'
        self.dc('exec','-T','backend','mkdir','-p','-m','700',target)
        for p in (db,pub,priv):
            if digest(p)!=m['files'][p.name]: raise ValueError('预检后备份发生变化')
            # Stream into a private directory as the Bench user. Compose cp creates
            # root-owned files and a 0600 dump then fails at sha256sum / restore.
            with p.open('rb') as stream:
                self.dc('exec','-T','backend','sh','-ec','umask 077; set -C; cat > "$1"',
                        'sh',target+p.name,stdin=stream)
            if m.get('schema_version')==3:
                copied=self.exec('sha256sum','--',target+p.name,capture=True).split()
                if not copied or copied[0]!=m['files'][p.name]:
                    raise ValueError('容器内恢复文件校验失败: '+p.name)
        self.operation_record(record,phase='restore',site_changed=True)
        self.site('restore',target+db.name,'--with-public-files',target+pub.name,'--with-private-files',target+priv.name,'--db-root-password',self.c['db_password'])
        self.operation_record(record,phase='migrate',migration_started=True)
        self.site('migrate')
        self.operation_record(record,phase='migrated',migration_completed=True)
        self.dc('exec','-T','backend','rm','--',*(target+p.name for p in (db,pub,priv)))
        self.dc('exec','-T','backend','rmdir',target)
