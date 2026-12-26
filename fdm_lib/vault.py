"""Cold persistent snapshots in a user-provisioned encrypted restic repository."""
import json
import os
import sys
from pathlib import Path
import shutil
import tempfile
import time
import subprocess
from .base import run, valid, digest, write, SERVICES
from .operations import available, private
from .config import normalize
from .sites import site_name

CONFIG=('state.json','persistent.json','routing.json','registry.json','selected-site.json')


def restic(*args,cwd=None):
    if not os.getenv('RESTIC_PASSWORD_FILE') or not os.getenv('RESTIC_REPOSITORY') or not private(Path(os.environ['RESTIC_PASSWORD_FILE'])):
        raise ValueError('请配置 RESTIC_REPOSITORY 和 RESTIC_PASSWORD_FILE')
    return run('restic',*args,capture=True,cwd=cwd)


def mounted(m):
    config=json.loads(m.dc('config','--format','json',capture=True))
    volumes={}
    for service in config['services'].values():
        for mount in service.get('volumes',[]):
            if mount['type']!='volume' or not mount.get('source'): raise ValueError('只支持 Compose 命名卷')
            key=valid(mount['source'],r'[a-zA-Z0-9][\w.-]*')
            volumes[key]=valid(config['volumes'][key]['name'],r'[a-zA-Z0-9][\w.-]*')
    if not {'sites','bench-data','db-data'}<=volumes.keys() or len(set(volumes.values()))!=len(volumes):
        raise ValueError('数据库、Bench、站点卷布局不受支持')
    return config,volumes


def archive(volume,folder,key,image,restore=False):
    run('docker','volume','inspect',volume,capture=True)
    if run('docker','ps','-q','--filter','volume='+volume,capture=True).strip():
        raise ValueError('存在仍在使用冷备卷的容器')
    cmd=['docker','run','--rm','-i','--network','none','--user','0','--entrypoint','tar',
         '--mount','type=volume,src='+volume+',dst=/data,volume-nocopy'+('' if restore else ',readonly'),image]
    with (folder/(key+'.tar')).open('rb' if restore else 'xb') as stream:
        if restore: subprocess.run(cmd+['-xpf','-','-C','/data'],stdout=sys.stderr,stdin=stream,check=True,timeout=86400)
        else: subprocess.run(cmd+['-cpf','-','-C','/data','.'],stdout=stream,check=True,timeout=86400)


def snapshot(m,apply):
    if (m.root/'isolated-clone').exists(): raise ValueError('隔离实例不可作为生产冷备源')
    if m.c['mode']!='persistent': raise ValueError('冷备需 persistent 模式')
    cfg,volumes=mounted(m)
    if m.health(SERVICES): raise ValueError('服务异常，禁止自动冷备')
    restic('cat','config')
    images={}
    for name in {s['image'] for s in cfg['services'].values()}:
        images[name]=run('docker','image','inspect','--format','{{.Id}}',name,capture=True).strip()
    image=cfg['services']['backend']['image']
    revision=run('git','-C',m.repo,'rev-parse','HEAD',capture=True).strip()
    if run('git','-C',m.repo,'status','--porcelain',capture=True).strip(): raise ValueError('上游仓库有修改')
    if not apply: return dict(stop_required=True,volumes=sorted(volumes),images=images)
    project=m.c['project']
    with tempfile.TemporaryDirectory(dir=m.root) as tmp:
        folder=Path(tmp)
        for name in CONFIG:
            src=m.root/name
            if src.is_symlink(): raise ValueError('配置文件为链接')
            if src.exists(): shutil.copyfile(src,folder/name)
        record=dict(site=m.primary_site,action='cold_snapshot',site_changed=False)
        m.operation_record(record,status='in_progress',phase='stop')
        try:
            m.dc('stop','-t','15','frontend','scheduler','websocket')
            m.dc('stop','-t','120','queue-long','queue-short','backend')
            m.dc('stop','-t','120','db','redis-cache','redis-queue')
            stopped=json.loads(m.dc('ps','--all','--format','json','db',capture=True))
            if isinstance(stopped,list): stopped=stopped[0]
            if stopped['State']!='exited' or stopped['ExitCode']!=0: raise ValueError('数据库未正常关闭')
            for key,volume in volumes.items(): archive(volume,folder,key,image)
        finally:
            m.dc('start',*SERVICES)
            m.wait_services(SERVICES,120)
            m.operation_record(record,status='completed',phase='restarted')
        meta=dict(project=project,revision=revision,volumes=sorted(volumes),image=image,images=images,
                  files={p.name:digest(p) for p in folder.iterdir()})
        write(folder/'manifest.json',json.dumps(meta))
        logs=restic('backup','--json','--tag','fdm-'+project,'.',cwd=folder)
        summary=json.loads(logs.strip().splitlines()[-1])
        if not summary.get('snapshot_id'): raise ValueError('缺少备份编号')
        return {'snapshot':summary['snapshot_id'],'project':project}


def unpack(m,a,folder):
    key=valid(a.snapshot,r'[0-9a-f]{8,64}')
    restic('restore',key,'--target',str(folder),'--verify')
    meta=json.loads((folder/'manifest.json').read_text())
    required={'state.json','persistent.json'}|{valid(k,r'[a-zA-Z0-9][\w.-]*')+'.tar' for k in meta['volumes']}
    if not required<=meta['files'].keys() or not {'sites','bench-data','db-data'}<=set(meta['volumes']):
        raise ValueError('缺少必要卷或配置')
    if {p.name for p in folder.iterdir()}!=set(meta['files'])|{'manifest.json'}: raise ValueError('归档内容异常')
    for name,sha in meta['files'].items():
        p=folder/name
        if Path(name).name!=name or p.is_symlink() or not p.is_file() or digest(p)!=sha: raise ValueError('恢复校验失败')
    return meta


def restore(m,a):
    dest=a.destination.resolve()
    if dest.exists() or dest==m.root or m.root in dest.parents: raise ValueError('请使用部署外的新路径')
    if a.ops=='clone':
        valid(a.project,r'[a-z0-9][a-z0-9_-]*')
        if not a.port or not 1<=a.port<=65535: raise ValueError('需要有效的新端口')
        available(a.project,a.port)
        if not a.apply: return dict(destination=str(dest),project=a.project,port=a.port,offline=True)
    dest.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        folder=Path(tmp)
        meta=unpack(m,a,folder)
        if a.ops=='drill':
            dest_info=dict(verified=True,volumes=meta['volumes'])
        else:
            c=normalize(json.loads((folder/'state.json').read_text()))
            if c['project']==a.project or c['port']==a.port: raise ValueError('请使用不同项目名及端口')
            for image,sha in meta['images'].items():
                if run('docker','image','inspect','--format','{{.Id}}',image,capture=True).strip()!=sha:
                    raise ValueError('目标主机镜像缺失或摘要不同')
            revision=valid(meta['revision'],r'[0-9a-f]{40}')
            run('git','clone','https://github.com/frappe/frappe_docker',dest/'upstream')
            run('git','-C',dest/'upstream','checkout','--detach',revision)
            c.update(project=a.project,port=a.port,upstream_revision=revision)
            target=type(m)(dest)
            target.c=c
            target.persistent_config()
            for name in ('routing.json','registry.json','selected-site.json'):
                if (folder/name).exists(): write(dest/name,(folder/name).read_text())
            override=json.loads((dest/'persistent.json').read_text())
            # Compose resolves inherited network names and port mappings below.
            for service in ('scheduler','queue-short','queue-long'):
                override['services'][service].update(entrypoint=['sleep','infinity'],command=[])
            for key in meta['volumes']:
                name=a.project+'_fdm_'+os.urandom(10).hex()
                run('docker','volume','create','--label','fdm.clone='+a.project,name,capture=True)
                archive(name,folder,key,meta['image'],True)
                override['volumes'][key]={'external':True,'name':name}
            write(dest/'persistent.json',json.dumps(override))
            target.environment()
            cfg=json.loads(target.dc('config','--format','json',capture=True))
            # Keep restored site settings intact, including the original encryption
            # keys. Verify the restored mount instead of running new-install setup.
            cfg['services']['configurator'].update(entrypoint=['sh','-ec'],
                command=['test -s sites/common_site_config.json && test -s sites/apps.txt'])
            for network in cfg['networks'].values():
                if network.get('external'): raise ValueError('克隆环境不能使用外部网络')
                network['internal']=True
            for service in cfg['services'].values():
                if service.get('network_mode') or any(v['type']!='volume' for v in service.get('volumes',[])):
                    raise ValueError('克隆环境存在非隔离配置')
                for port in service.get('ports',[]): port['host_ip']='127.0.0.1'
            write(dest/'sandbox.json',json.dumps(cfg).replace('$','$$'))
            write(dest/'isolated-clone',a.snapshot)
            target.save()
            dest_info=dict(project=a.project,offline=True,root=str(dest))
    if a.ops=='drill': dest.rmdir()
    return dest_info


def vault(m,a):
    if a.ops=='snapshot': return snapshot(m,a.apply)
    if a.ops=='retain':
        args=['forget','--tag','fdm-'+m.c['project'],'--group-by','host,tags','--keep-last','2',
              '--keep-daily','7','--keep-weekly','4','--keep-monthly','12','--json']
        if not a.apply: args.append('--dry-run')
        else: restic('check','--read-data')
        return json.loads(restic(*args))
    return restore(m,a)
