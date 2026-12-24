import base64
import importlib.util
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location('provision', Path(__file__).parents[1] / 'vast_provision.py')
P = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(P)


class Provision(unittest.TestCase):
    def config(self):
        c = dict.fromkeys(P.CONFIG_FIELDS, 'synthetic')
        c.update(schema='m8s.vast-node/v1', program='/opt/mesh/mesh-llm',
                 bind_address='0.0.0.0:40100', port=9337, console_port=3131,
                 gguf='/models/' + P.MODEL + '.gguf', model=P.MODEL,
                 material_root=str(P.ROOT / 'material'))
        return c

    def frame(self, config=None):
        raw = json.dumps(config or self.config()).encode()
        return P.MAGIC + struct.pack('>I', len(raw)) + raw + bytes([7])*32 + b'a'*64

    def test_public_key_is_exact_ed25519_wire_key_without_options(self):
        key = 'ssh-ed25519 ' + base64.b64encode(
            b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20' + bytes([9])*32).decode()
        self.assertEqual(P.public_key(key), key)
        for bad in [key + '\n', key + ' comment', 'restrict ' + key,
                    key.replace('ssh-ed25519', 'ssh-rsa', 1), 'ssh-ed25519 AAAA']:
            with self.assertRaises((ValueError, TypeError)):
                P.public_key(bad)

    def test_sshd_has_no_static_authorization_or_forwarding_fallback(self):
        config = dict(line.split(' ', 1) for line in P.SSHD_CONFIG.splitlines())
        self.assertEqual(config['AuthorizedKeysFile'], 'none')
        self.assertEqual(config['AuthorizedKeysCommandUser'], 'm8s')
        self.assertEqual(config['AuthorizedKeysCommand'],
                         '/usr/bin/python3 -I /usr/local/lib/m8s/vast_provision.py authorize')
        self.assertEqual(config['AuthenticationMethods'], 'publickey')
        self.assertEqual(config['PubkeyAcceptedAlgorithms'], 'ssh-ed25519')
        self.assertEqual(config['DisableForwarding'], 'yes')
        self.assertEqual(config['PermitUserRC'], 'no')
        self.assertEqual(config['ForceCommand'],
                         '/usr/bin/python3 -I /usr/local/lib/m8s/vast_provision.py receive')

    def test_ssh_key_retires_at_first_attempt_even_if_frame_is_invalid(self):
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(P, 'ROOT', Path(root)), \
                mock.patch.object(P, 'SSHD', Path(root)), \
                mock.patch.object(P.os, 'geteuid', return_value=P.UID), \
                mock.patch.dict(P.os.environ, SSH_ORIGINAL_COMMAND='provision-v1'), \
                mock.patch.object(P.signal, 'alarm'), \
                mock.patch.object(P.sys, 'stdin', buffer=io.BytesIO(b'bad-frame')), \
                mock.patch.object(P.sys, 'stdout', buffer=io.BytesIO()) as output:
            (P.SSHD / 'authorized_keys').write_bytes(b'synthetic-only')
            P.authorize()
            self.assertEqual(output.buffer.getvalue(), b'synthetic-only')
            output.buffer = io.BytesIO()
            with self.assertRaises(ValueError):
                P.receive()
            P.authorize()
            self.assertEqual(output.buffer.getvalue(), b'')
            with self.assertRaises(FileExistsError):
                P.receive()

    def test_raw_nonce_and_node_key_are_separate_from_public_config(self):
        config, raw, nonce, node_key = P.packet(io.BytesIO(self.frame()))
        self.assertEqual(config, self.config())
        self.assertEqual(json.loads(raw), config)
        self.assertEqual(nonce, bytes([7])*32)
        self.assertEqual(node_key, b'a'*64)

    def test_truncated_oversized_or_trailing_frames_refuse(self):
        frame = self.frame()
        for bad in [b'', frame[:5], frame[:-1], frame + b'x',
                    P.MAGIC + struct.pack('>I', 8193),
                    frame[:-64] + b'Z'*64]:
            with self.assertRaises(ValueError):
                P.packet(io.BytesIO(bad))

    def test_fixed_paths_unknown_fields_and_duplicate_keys_refuse(self):
        for field, value in [('bind_address', '0.0.0.0:9999'),
                             ('port', 2222), ('console_port', 2222), ('port', 9337.0),
                             ('program', '/bin/sh'), ('gguf', '/tmp/other.gguf'),
                             ('material_root', '/tmp/other'), ('model', 'other'),
                             ('owner_private_key', 'synthetic')]:
            config = self.config()
            config[field] = value
            with self.assertRaises(ValueError):
                P.packet(io.BytesIO(self.frame(config)))
        with self.assertRaises(ValueError):
            P.unique([('schema', 'one'), ('schema', 'two')])

    def test_flint_uses_pinned_mesh_model_selection(self):
        config = self.config()
        config.update(model=P.FLINT_MODEL_REF, gguf=None)
        self.assertEqual(P.packet(io.BytesIO(self.frame(config)))[0], config)
        for bad in ['/models/flint-nvfp4.gguf', '', '/tmp/model.gguf']:
            config['gguf'] = bad
            with self.assertRaises(ValueError):
                P.packet(io.BytesIO(self.frame(config)))
        config.update(model='RecursiveSI/flint-nvfp4-gguf@main/flint-nvfp4.gguf', gguf=None)
        with self.assertRaises(ValueError):
            P.packet(io.BytesIO(self.frame(config)))

    def test_qwen38_uses_exact_native_pin_without_packaged_fixture(self):
        config = self.config()
        config.update(model=P.QWEN38_MODEL_REF, gguf=None)
        self.assertEqual(P.packet(io.BytesIO(self.frame(config)))[0], config)
        config['gguf'] = '/models/' + P.MODEL + '.gguf'
        with self.assertRaises(ValueError):
            P.packet(io.BytesIO(self.frame(config)))
        for model in ['Qwen/Qwen3.8-27B',
                      P.QWEN38_MODEL_REF.replace('@4ca720788d1e01f1bff70c033e0d0028fd02e502/', '@main/'),
                      P.QWEN38_MODEL_REF.replace('Qwen3.8', 'Qwen3.5')]:
            config.update(model=model, gguf=None)
            with self.assertRaises(ValueError):
                P.packet(io.BytesIO(self.frame(config)))

    def test_inputs_are_created_once_and_never_overwritten(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / 'nonce'
            P.write_new(target, b'synthetic-first')
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                P.write_new(target, b'synthetic-second')
            self.assertEqual(target.read_bytes(), b'synthetic-first')


if __name__ == '__main__':
    unittest.main()
