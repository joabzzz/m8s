"""Exercise the offline qualification verdict without a model or network."""
import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error
import qualify_inference_access as access


class InferenceAccess(unittest.TestCase):
    def exercise(self, bypass=None):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(access, 'FIXTURES', Path(temp)), \
                mock.patch.object(access, 'HOMES', Path(temp)), \
                mock.patch.object(access.os, 'chown'), mock.patch.object(access.os, 'killpg'), \
                mock.patch.object(access.subprocess, 'Popen') as process, \
                contextlib.redirect_stdout(io.StringIO()):
            process.return_value.poll.return_value = None
            root = Path(temp)
            (root / 'owner-id').write_text('launch')
            for name, owner in [('client', 'launch'), ('untrusted', 'other')]:
                directory = root / name
                directory.mkdir()
                (directory / 'owner-id').write_text(owner)
                (directory / 'node-id').write_text(name)
                for entry in ('node-key', 'node-ownership.json'):
                    (directory / entry).write_bytes(b'synthetic')
            completed = []

            def request(path, body=None, port=0):
                if port == 3131:
                    return {'token': 'synthetic'}
                if path == '/api/status':
                    return {'node_id': ['client', 'untrusted', 'unsigned'][port - 3141],
                            'is_client': True, 'is_host': False}
                if path == '/v1/models':
                    return {'data': [{'id': 'test'}] if port == 9341 else []}
                self.assertEqual(path, '/v1/chat/completions')
                completed.append(port)
                if port == 9341 or port == bypass:
                    return {'model': 'test', 'choices': [{'message': {'content': 'ok'}}]}
                raise urllib.error.HTTPError('', 503, 'no route', {}, None)

            access.exercise(request, lambda: None,
                            {('untrusted', 'UntrustedOwner'), ('unsigned', 'Unsigned')},
                            lambda: None, 'test')
            self.assertEqual(completed, [9341, 9342, 9343])

    def test_requires_positive_control_and_both_denials(self):
        self.exercise()
        for bypass in (9342, 9343):
            with self.assertRaisesRegex(RuntimeError, 'untrusted inference succeeded'):
                self.exercise(bypass)
