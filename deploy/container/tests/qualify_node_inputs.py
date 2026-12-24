"""Check the real agent with a valid frame in a network-disabled container."""
import hashlib
import json
import struct
import subprocess

from qualify_ssh import ENV, check, provision_server


def valid_frame():
    # Public RFC 8032 fixture, not an owner credential.
    public = 'd75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a'
    config = dict(schema='m8s.vast-node/v1', instance_id=42,
        container_id='42', image_sha256='11'*32,
        owner_endpoint=public, owner_signing_key=public,
        mesh_owner_id=hashlib.sha256(bytes.fromhex(public)).hexdigest(), owner_address='127.0.0.1:1',
        bind_address='0.0.0.0:40100', trust=dict(version=1, policy='off'),
        program='/opt/mesh/mesh-llm',
        gguf='/models/qwen2.5-0.5b-instruct-q4_k_m.gguf',
        material_root='/var/lib/m8s/material',
        model='qwen2.5-0.5b-instruct-q4_k_m',
        heartbeat_ttl_seconds=30, max_lifetime_seconds=600,
        port=9337, console_port=3131)
    raw = json.dumps(config).encode('ascii')
    return b'M8S-PROVISION-V1\n' + struct.pack('>I', len(raw)) + raw + b'N' * 32 + b'11' * 32


def main():
    # Confirm the runner-built binary can load in the test image before SSH.
    usage = subprocess.run(['/usr/local/bin/m8s-agent', '--vast-node'],
                           capture_output=True, timeout=5, env=ENV)
    if usage.returncode != 2 or b'usage: m8s-agent --vast-node' not in usage.stderr:
        raise RuntimeError('the test image cannot start the Vast agent')
    with provision_server() as (_, args):
        result = subprocess.run(args, input=valid_frame(), capture_output=True, timeout=20, env=ENV)
        config = b'M8S_NODE_CONFIG_V1\n'
        identity = b'M8S_NODE_IDENTITY_V1\n'
        # Report only known stage names. Never include raw SSH output.
        if b'Vast provisioning refused' in result.stderr:
            raise RuntimeError('receiver rejected the valid frame or worker policy')
        if not result.stdout.startswith(config):
            raise RuntimeError('agent did not confirm configuration')
        if result.stdout != config + identity:
            raise RuntimeError('unexpected progress after agent configuration')
        check(result.returncode == 2 and b'secure Vast node refused' in result.stderr)
    print('PASS: agent validates the frame and identity, then refuses the offline credential')


if __name__ == '__main__':
    main()
