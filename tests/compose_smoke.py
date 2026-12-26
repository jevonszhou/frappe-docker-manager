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
