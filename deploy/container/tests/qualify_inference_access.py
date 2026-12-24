"""Offline companion to qualify_native_model. Only synthetic client identities.

Require a successful owner-routed completion and explicit server-side rejection
of unsigned and other-issuer clients with the same invite. Unreachable clients and timeouts fail.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import urllib.error


def check(condition):
    if not condition:
        raise RuntimeError('private inference qualification refused')


FIXTURES = Path('/fixture')
HOMES = Path('/tmp')


def exercise(request, drain, rejections, identity, model):
    token = request('/api/status', port=3131)['token']
    check(isinstance(token, str) and 0 < len(token) <= 16384)
    owner = (FIXTURES / 'owner-id').read_text()
    body = {'model': model, 'messages': [{'role': 'user', 'content': 'Say hello.'}],
            'max_tokens': 24, 'stream': False}
    for index, name in enumerate(('client', 'untrusted', 'unsigned')):
        home = HOMES / ('m8s-access-' + name)
        home.mkdir(mode=0o700)
        api, console = 9341 + index, 3141 + index
        cmd = ['/opt/mesh/mesh-llm', 'client', '--join-file', str(home / 'join-token'),
               '--config', str(home / 'runtime.toml'), '--trust-policy', 'allowlist',
               '--trust-owner', owner, '--headless', '--no-default-plugins',
               '--port', str(api), '--console', str(console)]
        env = {'HOME': str(home), 'MESH_LLM_ANALYTICS': '0', 'DO_NOT_TRACK': '1'}
        files = {'join-token': token.encode(), 'runtime.toml': b''}
        node = None
        if name != 'unsigned':
            fixture = FIXTURES / name
            check(((fixture / 'owner-id').read_text() == owner) == (name == 'client'))
            node = (fixture / 'node-id').read_text()
            for entry in ('node-key', 'node-ownership.json'):
                files[entry] = (fixture / entry).read_bytes()
            env['MESH_LLM_NODE_KEY_PATH'] = str(home / 'node-key')
            cmd.extend(['--node-ownership', str(home / 'node-ownership.json'),
                        '--node-ownership-required'])
        for entry, data in files.items():
            path = home / entry
            path.write_bytes(data)
            path.chmod(0o600)
            os.chown(path, 65532, 65532)
        os.chown(home, 65532, 65532)
        if name == 'untrusted':
            # Let this client trust itself AND the server. Only the worker's
            # policy should prevent admission.
            cmd.extend(['--trust-owner', (fixture / 'owner-id').read_text()])
        child = subprocess.Popen(cmd, env=env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True,
                                 preexec_fn=identity)
        try:
            until = time.monotonic() + 45
            while time.monotonic() < until:
                drain()
                check(child.poll() is None)
                try:
                    status = request('/api/status', port=console)
                    models = request('/v1/models', port=api)
                except (OSError, ValueError):
                    time.sleep(.2)
                    continue
                if node is None:
                    node = status['node_id']
                check(node and status['node_id'] == node and status['is_client'] and not status['is_host'])
                visible = model in {item['id'] for item in models['data']}
                if name == 'client' and visible:
                    result = request('/v1/chat/completions', body, port=api)
                    check(result['model'] == model and result['choices'][0]['message']['content'].strip())
                    break
                if name != 'client':
                    check(not visible)
                    reason = 'Unsigned' if name == 'unsigned' else 'UntrustedOwner'
                    if (node, reason) in rejections:
                        try:
                            request('/v1/chat/completions', body, port=api)
                        except urllib.error.HTTPError as error:
                            check(error.code in (400, 403, 404, 503))
                            break
                        raise RuntimeError('untrusted inference succeeded')
                time.sleep(.2)
            else:
                raise RuntimeError('missing admission or rejection evidence')
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=5)
    print(json.dumps({'schema': 'm8s.offline-inference-access/v1',
                      'certified_client_completion': True, 'other_owner_refused': True,
                      'unsigned_refused': True}))
