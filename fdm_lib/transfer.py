"""Clone or transfer a trusted V3 checkpoint into a new, paused site."""
import json
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from .backups import check_site_archives, verify_backup
from .base import digest, write
from .sites import confirm, site_name


def load(path):
    return json.loads(path.read_text())


def revisions(m,apps):
    current=m.revisions()
    if not set(apps)<=current.keys(): raise ValueError('目标 Bench 缺少所需 APP')
    return {n:current[n] for n in apps}


def bundle(m,folder,archive):
    manifest,_,roles=verify_backup(folder)
    pins=revisions(m,load(folder/'installed-apps.json'))
    manifest['transfer_v1']=pins
    config=load(folder/'site_config.json')
    safe={'encryption_key':config['encryption_key']} if config.get('encryption_key') else {}
    replacements={'common_site_config.json':{},'site_config.json':safe,roles['site_config']:safe}
    if manifest['mode']=='persistent': replacements['apps-lock.json']=pins
    with tempfile.TemporaryDirectory(dir=archive.parent) as temp:
        stage=Path(temp)
        with zipfile.ZipFile(stage/'data.zip','x') as z:
            for name in manifest['files']:
                path=folder/name
                if name in replacements:
                    path=stage/name
                    write(path,json.dumps(replacements[name]))
                    manifest['files'][name]=digest(path)
                z.write(path,name)
            for info in manifest['artifacts'].values():
                info['sha256']=manifest['files'][info['file']]
            z.writestr('manifest.json',json.dumps(manifest))
        with (stage/'data.zip').open('rb') as src,archive.open('xb') as dst:
            shutil.copyfileobj(src,dst)
        if digest(archive)!=digest(stage/'data.zip'): raise ValueError('迁移包写入校验失败')
    print('迁移包 SHA256',digest(archive))


def unpack(archive,folder):
    try:
        with zipfile.ZipFile(archive) as z:
            if len(z.infolist()) not in (8,9): raise ValueError('迁移包文件数量错误')
            for item in z.infolist():
                if (not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*',item.filename) or
                        item.compress_type!=zipfile.ZIP_STORED or item.flag_bits&1 or
                        item.external_attr>>28 not in (0,8)):
                    raise ValueError('不支持的迁移包成员')
                with z.open(item) as src,(folder/item.filename).open('xb') as dst:
                    shutil.copyfileobj(src,dst)
    except zipfile.BadZipFile:
        raise ValueError('迁移包已损坏')


def provision(m,folder,target,dry,action):
    manifest,_,roles=verify_backup(folder)
    source=site_name(manifest['site'])
    if (manifest.get('schema_version')!=3 or manifest['mode']!=m.c['mode'] or
            manifest['image']!=m.c['image']+':'+m.c['tag']):
        raise ValueError('需要 V3 完整备份且镜像和部署模式一致')
    check_site_archives(folder,manifest,roles)
    apps=load(folder/'installed-apps.json')
    pins=revisions(m,apps)
    if action=='import' and manifest.get('transfer_v1')!=pins:
        raise ValueError('迁移包 APP 版本与目标环境不一致')
    if m.c['mode']=='persistent':
        saved=load(folder/'apps-lock.json')
        if any(saved.get(n)!=rev for n,rev in pins.items()): raise ValueError('APP 提交不一致')
    print('站点复制',source,'→',target,'APP',', '.join(apps))
    if dry: return
    confirm(action.upper()+' '+target)
    if verify_backup(folder)[0]!=manifest: raise ValueError('备份已变化')
    flags=dict(maintenance_mode=1,pause_scheduler=1,mute_emails=1)
    key=load(folder/'site_config.json').get('encryption_key')
    if key:
        if not isinstance(key,str): raise ValueError('无效加密密钥')
        flags['encryption_key']=key
    record=dict(action='site_'+action,site=target,source_site=source,batch=manifest['backup_id'])
    m.operation_record(record,status='in_progress',phase='new_site')
    try:
        m.new_site(target,copy=True)
        try:
            m.patch_site(**flags)
            m.independent(m.site_names())
            m.restore_payload(record,folder,manifest,roles)
            if sorted(apps)!=m.installed_apps(): raise ValueError('复制后 APP 清单不符')
        finally:
            m.patch_site(**flags)
        if key and m.site_config(target).get('encryption_key')!=key:
            raise ValueError('复制后密钥不一致')
    except BaseException:
        m.operation_record(record,status='failed',manual_check=True)
        print('请检查目标站点和维护状态，未自动删除:',target)
        raise
    m.operation_record(record,status='completed',phase='paused')
    print('新站保留维护模式，请核查后执行 fdm site activate',target)


def transfer(m,a):
    if a.action=='import':
        with tempfile.TemporaryDirectory(dir=m.root) as tmp:
            unpack(a.archive,Path(tmp))
            return provision(m,Path(tmp),a.target,a.dry_run,a.action)
    if a.action=='export' and (a.archive.exists() or a.archive.is_symlink() or not a.archive.parent.is_dir()):
        raise ValueError('请指定有效且不存在的目标文件')
    revisions(m,m.installed_apps())
    if a.dry_run:
        print('源站及 APP 可用，未创建备份或目标站')
        return
    folder=m.backup('checkpoint')
    if a.action=='export': return bundle(m,folder,a.archive)
    return provision(m,folder,a.target,False,a.action)
