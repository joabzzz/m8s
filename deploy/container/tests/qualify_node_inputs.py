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
    with provision_server() as (_, args):
        result = subprocess.run(args, input=valid_frame(), capture_output=True, timeout=20, env=ENV)
        check(result.returncode != 0)
        check(result.stdout == b'M8S_NODE_CONFIG_V1\nM8S_NODE_IDENTITY_V1\n')
        check(b'secure Vast node refused' in result.stderr)
    print('PASS: agent validates the frame and identity, then refuses the offline credential')


if __name__ == '__main__':
    main()
