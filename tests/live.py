"""Opt-in integration suite. Only uses a newly generated disposable project."""
import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fdm import Manager
from fdm_lib.base import pull_image
from fdm_lib.backups import verify_backup, copy_backup, target_directory
from fdm_lib.transfer import bundle, unpack, provision

SITE='origin.test'
COPY='replica.test'
OLD='v16.64.0'
NEW='v16.64.1'


def check(ok,message):
    if not ok: raise RuntimeError(message)


def rejected(fn,*args):
    try: fn(*args)
    except ValueError as e:
        print('Expected refusal:',e)
        return
    raise RuntimeError('Missing safety guard')


def ready(m):
    for i in range(40):
        try:
            m.ping()
            return
        except (RuntimeError,OSError,ValueError):
            if i==39: raise
            time.sleep(2)


def seed(m):
    m.exec('sh','-ec','for d in public private; do echo "$d" > sites/origin.test/$d/files/fdm.txt; done')
    m.site('execute','frappe.db.set_default','--args','["fdm_probe","before"]')


def verify(m):
    ready(m)
    for d in ('public','private'):
        check(m.exec('cat',f"sites/{m.c['site']}/{d}/files/fdm.txt",capture=True).strip()==d,'wrong file')
    check('before' in m.site('execute','frappe.db.get_default','--args','["fdm_probe"]',capture=True),'database mismatch')


def exercise(m,scenario):
    if scenario in ('upgrade','group'): pull_image('frappe/erpnext:'+NEW)
    project='fdmtest'+secrets.token_hex(5)
    answers=iter([SITE,project,'18081','root','version-16','none',OLD])
    passwords=[secrets.token_hex(18) for _ in range(2)]
    if os.getenv('GITHUB_ACTIONS'):
        for value in passwords: print('::add-mask::'+value)
    if scenario=='deploy':
        cli=[sys.executable,str(Path(__file__).resolve().parents[1]/'fdm.py'),'--root',str(m.root)]
        cfg=m.root.parent/'spec.json'
        for name,password in zip(('admin','db'),passwords):
            (cfg.parent/name).write_text(password)
        cfg.write_text(json.dumps(dict(site=SITE,project=project,port=18081,apps=['erpnext'],tag=OLD,db_file='db',admin_file='admin')))
        for expected in ('planned','installed','existing'):
            result=subprocess.check_output([*cli,'ops','deploy',str(cfg),*(['--apply'] if expected!='planned' else [])],text=True)
            check(json.loads(result)['state']==expected,'declarative state')
            check(not any(p in result for p in passwords),'secret disclosed')
        m=Manager(m.root)
        ready(m)
        check('erpnext' in m.installed_apps(),'missing app')
        m.backup()
        for action in ['report','matrix']:
            data=subprocess.check_output([*cli,'ops',action],text=True)
            check(SITE in json.loads(data)['sites'] if action=='matrix' else SITE in data,'diagnostics')
        subprocess.run([*cli,'ops','soak','--count','3','--interval','2'],check=True)
        return
    with patch('fdm_lib.deployment.ask',side_effect=lambda *args:next(answers)), \
            patch('fdm_lib.deployment.secret',side_effect=passwords):
        m.install('persistent')
    m=Manager(m.root)
    ready(m)
    print('Upstream',subprocess.check_output(['git','-C',m.repo,'rev-parse','HEAD'],text=True))
    if scenario=='group':
        from fdm_lib.group import upgrade
        with patch('fdm_lib.sites.secret',return_value=secrets.token_hex(20)):
            m.manage_sites(argparse.Namespace(action='create',target=COPY,dry_run=False))
        m.domains('enable',False)
        m.scope(COPY,m.site_names())
        m.patch_site(pause_scheduler=1,mute_emails=1)
        m.scope(SITE,m.site_names())
        seed(m)
        args=argparse.Namespace(ops='upgrade',tag=NEW,apply=False)
        upgrade(m,args)
        args.apply=True
        previous=m.site
        def inject(*args,**kw):
            if args[0]=='migrate' and m.c['site']==COPY: raise ValueError('injected')
            return previous(*args,**kw)
        with patch.object(m,'site',side_effect=inject):
            try: upgrade(m,args)
            except ValueError as error:
                if str(error)!='injected': raise
            else: raise RuntimeError('expected interrupted migration')
        record=json.loads((m.root/'operation.json').read_text())
        check(record['done']==[SITE],'missing migration checkpoint')
        m=Manager(m.root)
        upgrade(m,argparse.Namespace(ops='resume',id=record['id'],apply=True))
        verify(m)
        check(m.site_config(COPY)['pause_scheduler']==1,'scheduler resumed')
        return
    if scenario=='sites':
        with patch('fdm_lib.sites.secret',return_value=secrets.token_hex(20)):
            m.manage_sites(argparse.Namespace(action='create',target=COPY,dry_run=False))
        m.scope(COPY,m.site_names())
        with patch('builtins.input',return_value='install '+COPY+' erpnext'):
            m.scoped_app('install',['erpnext'])
        check('erpnext' in m.installed_apps(),'ERPNext missing')
        m.scope(SITE,m.site_names())
        check('erpnext' not in m.installed_apps(),'installation leaked')
        ready(m)
        m.scope(COPY,m.site_names())
        with patch('builtins.input',return_value='uninstall '+COPY+' erpnext'):
            m.scoped_app('uninstall',['erpnext'])
        check('erpnext' not in m.installed_apps(),'uninstall failed')
        m=Manager(m.root)
        with patch('builtins.input',return_value='DROP '+COPY):
            m.manage_sites(argparse.Namespace(action='delete',target=COPY,dry_run=False))
        check(m.site_names()==[SITE],'wrong site deleted')
        m=Manager(m.root)
        ready(m)
        return
    m.site('install-app','erpnext')
    seed(m)
    verify(m)
    if scenario=='vault':
        from fdm_lib.vault import vault
        parent=m.root.parent
        password=parent/'key'
        password.write_text(secrets.token_hex(30))
        password.chmod(0o600)
        os.environ.update(RESTIC_REPOSITORY=str(parent/'vault'),RESTIC_PASSWORD_FILE=str(password))
        subprocess.run(['restic','init'],check=True)
        key=vault(m,argparse.Namespace(ops='snapshot',apply=True))['snapshot']
        verify(m)
        vault(m,argparse.Namespace(ops='drill',snapshot=key,destination=parent/'check'))
        dest=parent/'clone'
        args=argparse.Namespace(ops='clone',snapshot=key,destination=dest,project=project+'clone',port=18082,apply=True)
        vault(m,args)
        clone=Manager(dest)
        try:
            try: clone.dc('up','-d')
            except subprocess.CalledProcessError:
                clone.dc('logs','--tail','30','configurator')
                raise
            for _ in range(45):
                if not clone.health(('backend','db','redis-cache','redis-queue')): break
                time.sleep(2)
            for area in ('public','private'):
                check(clone.exec('cat',f'sites/{SITE}/{area}/files/fdm.txt',capture=True).strip()==area,'clone files')
            check('before' in clone.site('execute','frappe.db.get_default','--args','["fdm_probe"]',capture=True),'clone database')
        finally:
            clone.dc('down','-t','15')
        return
    if scenario=='upgrade':
        m.core_upgrade(NEW,True)
        for cycle in range(2):
            print('Upgrade cycle',cycle+1)
            with patch('builtins.input',return_value='UPGRADE '+SITE+' '+NEW):
                m.core_upgrade(NEW)
            verify(m)
            key=json.loads((m.root/'operation.json').read_text())['id']
            rejected(m.core_rollback,key,False,False)
            with patch('builtins.input',return_value='RESTORE '+SITE+' '+key):
                m.core_rollback(key,False,True)
            verify(m)
            check(m.c['tag']==OLD,'rollback tag')
        return
    folder=m.backup()
    remote=m.root.parent/'offsite'
    remote.mkdir()
    target_directory(m,remote,initialize=True)
    replica=copy_backup(m,folder,remote)
    manifest,_,roles=verify_backup(folder)
    for args in (['verify','latest','--deep'],['health']):
        subprocess.run([sys.executable,str(Path(__file__).resolve().parents[1]/'fdm.py'),
                        '--root',str(m.root),'backup',*args],check=True)
    (folder/roles['database']).write_bytes(b'fault')
    rejected(m.restore,folder,True)
    m.site('execute','frappe.db.set_default','--args','["fdm_probe","changed"]')
    m.exec('sh','-ec','rm sites/origin.test/public/files/fdm.txt sites/origin.test/private/files/fdm.txt')
    with patch('builtins.input',return_value=SITE):
        m.restore(replica)
    verify(m)
    archive=m.root/'transfer.zip'
    bundle(m,replica,archive)
    imported=m.root/'imported'
    imported.mkdir()
    unpack(archive,imported)
    with patch('builtins.input',return_value='IMPORT '+COPY):
        provision(m,imported,COPY,False,'import')
    rejected(m.app_site)
    rejected(m.core_upgrade,NEW,True)
    check(m.site_config(COPY)['maintenance_mode']==1,'clone exposed')
    m.domains('enable',False)
    from fdm_lib.runtime import guard_mutation
    record=dict(action='site_migrate',site=COPY)
    try:
        with m.site_guard(record):
            raise RuntimeError('simulated migration failure')
    except RuntimeError as exc:
        if str(exc)!='simulated migration failure': raise
    rejected(guard_mutation,m.root,argparse.Namespace(cmd='start'))
    with patch('builtins.input',return_value='RESOLVED '+COPY+' '+record['id']):
        m.resolve_site(COPY,record['id'],False)
    guard_mutation(m.root,argparse.Namespace(cmd='start'))
    check(m.site_config(COPY)['pause_scheduler']==1,'scheduler resumed')
    m.patch_site(maintenance_mode=0)
    verify(m)
    m.site('execute','frappe.db.set_default','--args','["fdm_probe","isolated"]')
    m.scope(SITE,m.site_names())
    verify(m)
    for _ in range(10): m.ping()
    print('Restore, transfer, isolation and HTTP probes passed')


def main(scenario):
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)/'deployment'
        root.mkdir()
        m=Manager(root)
        try:
            exercise(m,scenario)
        finally:
            if m.env.exists() and m.state.exists():
                m=Manager(root)
                try: m.dc('down','-v','-t','2')
                except subprocess.CalledProcessError: print('Cleanup failed for',m.c['project'])
                names=subprocess.check_output(['docker','volume','ls','-q'],text=True).splitlines()
                for name in names:
                    if name.startswith(m.c['project']+'_fdm_'):
                        subprocess.run(['docker','volume','rm',name],check=True)


if __name__=='__main__':
    if sys.argv[1:] not in (['upgrade'],['restore'],['sites'],['group'],['vault'],['deploy']): sys.exit('select upgrade, restore, sites, group, vault or deploy')
    main(sys.argv[1])
