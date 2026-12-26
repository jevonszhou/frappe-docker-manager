"""Run explicitly with python -m unittest discover -s tests -p compose_smoke.py."""
import json
import tempfile
import unittest
import uuid
from pathlib import Path

from fdm import Manager


class ComposeSmoke(unittest.TestCase):
    def test_service_lifecycle(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            m = Manager(root)
            m.c = {'project': 'fdmtest' + uuid.uuid4().hex}
            m.env.touch()
            overrides = m.repo / 'overrides'
            overrides.mkdir(parents=True)
            for name in ('mariadb', 'redis', 'noproxy'):
                (overrides / f'compose.{name}.yaml').write_text('services: {}\n')
            service = dict(image='alpine:3.21', command=['sleep', '300'],
                           healthcheck=dict(test=['CMD', 'true'], interval='1s', retries=3))
            (m.repo / 'compose.yaml').write_text(json.dumps({'services': {'backend': service, 'frontend': service}}))
            try:
                m.dc('up', '-d')
                m.wait_services(['frontend'], seconds=30)
                m.dc('stop', '-t', '1', 'frontend')
                self.assertTrue(m.health(['frontend']))
                self.assertFalse(m.health(['backend']))
                m.dc('start', 'frontend')
                m.wait_services(['frontend'], seconds=30)
            finally:
                m.dc('down', '-t', '1')


class PersistentVolumeSmoke(unittest.TestCase):
    """Real Docker volumes and Compose, with a minimal substitute for Bench."""
    def test_stage_switch_and_reverse(self):
        from fdm_lib import core
        from fdm_lib.base import run
        project='fdmci'+uuid.uuid4().hex
        image=project+':test'
        name=project+'_fdm_123'
        volumes=[name+'_bench',name+'_bench_assets',name+'_sites']
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            m=Manager(root)
            m.c={'project':project,'mode':'persistent','site':'frappe.local','image':'frappe/erpnext'}
            m.env.touch()
            overrides=m.repo/'overrides'
            overrides.mkdir(parents=True)
            for n in ('mariadb','redis','noproxy'):
                (overrides/f'compose.{n}.yaml').write_text('services: {}\n')
            (root/'bench').write_text("""#!/bin/sh
set -eu
case "$1" in
  build) grep -q socketio_port sites/common_site_config.json; mkdir -p sites/assets; echo fresh > sites/assets/build ;;
  version) printf 'frappe 16.2.0\\nerpnext 16.1.0\\n' ;;
  --version) echo 5.32.0 ;;
  *) exit 2 ;;
esac
""")
            (root/'Dockerfile').write_text("""FROM python:3.12-slim
RUN useradd -m frappe
WORKDIR /home/frappe/frappe-bench
COPY bench /usr/local/bin/bench
RUN chmod +x /usr/local/bin/bench && ln -s /bin/true /usr/local/bin/uv && mkdir -p env/bin apps sites/assets && ln -s /usr/local/bin/python env/bin/python && chown -R frappe:frappe .
USER frappe
CMD ["sleep","300"]
""")
            run('docker','build','-t',image,str(root))
            service=dict(image=image,volumes=['sites:'+core.SITES])
            (m.repo/'compose.yaml').write_text(json.dumps(dict(
                services={n:service for n in core.STACK},volumes={'sites':{}})))
            m.persistent_config()
            try:
                m.dc('up','-d','backend')
                m.exec('sh','-ec','mkdir -p sites/frappe.local/private; echo {} > sites/frappe.local/site_config.json; echo data > sites/frappe.local/private/file; echo old > sites/assets/build')
                m.primary_site='frappe.local'
                m.exec('sh','-ec','mkdir sites/b.local; echo {} > sites/b.local/site_config.json')
                self.assertEqual(m.site_names(),['b.local','frappe.local'])
                with self.assertRaises(ValueError): m.core_layout()
                m.scope('b.local',m.site_names())
                m.patch_site(maintenance_mode=1,pause_scheduler=1)
                self.assertEqual(m.site_config('b.local')['maintenance_mode'],1)
                self.assertEqual(m.site_config('frappe.local'),{})
                m.scope('frappe.local',['frappe.local'])
                m.exec('rm','sites/b.local/site_config.json')
                m.domains('enable',False)
                self.assertEqual(m.dc('exec','-T','frontend','printenv','FRAPPE_SITE_NAME_HEADER',capture=True).strip(),'$host')
                m.domains('disable',False)
                old=m.core_layout()
                plan=dict(old=old,extras=[],image=image,target=old['versions'])
                bench,sites=m.stage_bench(plan,'123')
                m.clone_sites(plan,bench,sites)
                (root/'persistent.json').write_text(json.dumps(core.make_override(image,bench,sites)))
                m.start_core(dict(old,bench=bench,sites=sites))
                self.assertEqual(m.exec('cat','sites/assets/build',capture=True).strip(),'fresh')
                self.assertEqual(m.exec('cat','sites/frappe.local/private/file',capture=True).strip(),'data')
                m.exec('sh','-ec','echo new > sites/frappe.local/private/file')
                m.persistent_config()
                m.start_core(old)
                self.assertEqual(m.exec('cat','sites/assets/build',capture=True).strip(),'old')
                self.assertEqual(m.exec('cat','sites/frappe.local/private/file',capture=True).strip(),'data')
            finally:
                m.dc('down','-v','-t','1')
                import subprocess
                for v in volumes:
                    subprocess.run(['docker','volume','rm',v],check=False)
                subprocess.run(['docker','image','rm',image],check=False)
