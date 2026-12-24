#!/usr/bin/python3
"""Restricted SSH provisioning for one Vast node; never an owner signer.

Public SSH host identity is emitted for exact-instance authenticated log lookup.
The caller must pin that identity before opening the provisioning connection.
Only the public config is JSON; nonce and node key are separate raw frames.
"""
import base64
import ctypes
import json
import os
from pathlib import Path
import resource
import signal
import socket
import struct
import subprocess
import sys

LIBC = ctypes.CDLL(None)
UID = 65532
GID = 65532
ROOT = Path('/var/lib/m8s')
SSHD = Path('/run/m8s-sshd')
MAGIC = b'M8S-PROVISION-V1\n'
MODEL = 'qwen2.5-0.5b-instruct-q4_k_m'
FLINT_MODEL_REF = 'RecursiveSI/flint-nvfp4-gguf@6ec43e19b565fc8d560e2d04985d7724f20673bf/flint-nvfp4.gguf'
QWEN38_MODEL_REF = 'unsloth/Qwen3.8-27B-GGUF@4ca720788d1e01f1bff70c033e0d0028fd02e502/Qwen3.8-27B-UD-Q4_K_M.gguf'
CONFIG_FIELDS = {'schema', 'instance_id', 'container_id', 'image_sha256',
                 'owner_endpoint', 'owner_signing_key', 'mesh_owner_id',
                 'owner_address', 'bind_address', 'trust', 'program', 'gguf',
                 'material_root', 'model', 'heartbeat_ttl_seconds',
                 'max_lifetime_seconds', 'port', 'console_port'}


def require(value):
    if not value:
        raise ValueError('provisioning refused')


def public_key(value):
    parts = value.split(' ')
    require(len(parts) == 2 and parts[0] == 'ssh-ed25519')
    raw = base64.b64decode(parts[1], validate=True)
    require(len(raw) == 51 and raw[:19] == b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20')
    require(base64.b64encode(raw).decode('ascii') == parts[1])
    return value


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result


def write_new(path, data, uid=UID, gid=GID):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
        stream.flush()
        if os.geteuid() == 0:
            os.fchown(stream.fileno(), uid, gid)
        os.fsync(stream.fileno())


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


SSHD_CONFIG = '''Port 2222
ListenAddress 0.0.0.0
HostKey /run/m8s-sshd/host_key
PidFile /run/m8s-sshd/sshd.pid
AuthorizedKeysFile none
AuthorizedKeysCommand /usr/bin/python3 -I /usr/local/lib/m8s/vast_provision.py authorize
AuthorizedKeysCommandUser m8s
StrictModes yes
AllowUsers m8s
AuthenticationMethods publickey
PubkeyAuthentication yes
PubkeyAcceptedAlgorithms ssh-ed25519
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
PermitRootLogin no
UsePAM no
DisableForwarding yes
AllowTcpForwarding no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
PermitTTY no
PermitUserEnvironment no
PermitUserRC no
MaxAuthTries 2
MaxSessions 1
MaxStartups 3:50:10
LoginGraceTime 20
LogLevel ERROR
ForceCommand /usr/bin/python3 -I /usr/local/lib/m8s/vast_provision.py receive
'''


def authorize():
    # OpenSSH may query twice per login. Retire the key as soon as receive()
    # claims the one attempt. Concurrent sessions still race on O_EXCL below.
    require(os.geteuid() == UID)
    try:
        (ROOT / 'provision-consumed').lstat()
    except FileNotFoundError:
        sys.stdout.buffer.write((SSHD / 'authorized_keys').read_bytes())


def close_listener(listener):
    # Only signal our own unreaped sshd master, never a PID from the filesystem.
    # Existing sessions have their own sshd processes.
    require(listener.poll() is None)
    listener.terminate()
    try:
        status = listener.wait(timeout=5)
    except subprocess.TimeoutExpired:
        listener.kill()
        listener.wait(timeout=5)
        raise
    require(status in (0, -signal.SIGTERM))


def handoff(listener, channel, credential):
    # Linux peer credentials are set by the kernel, not by the SSH client.
    _, uid, gid = struct.unpack('3i', channel.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
    require((uid, gid) == (UID, GID))
    require((ROOT / 'provision-consumed').is_file())
    close_listener(listener)
    # No key handoff until the public listener has actually exited.
    for name in ('handoff', 'authorized_keys', 'host_key', 'host_key.pub'):
        (SSHD / name).unlink()
    channel.sendall(b'\x01')
    # Only the protected agent requests the credential. An invalid SSH frame
    # closes the channel without requesting anything.
    channel.settimeout(95)
    request = channel.recv(1)
    if request:
        require(request == b'\x01')
        channel.sendall(credential)


def supervise(credential):
    # Become the parent of established SSH sessions after stopping the master.
    # Keep tini's direct child alive until the session and its agent exit.
    PR_SET_CHILD_SUBREAPER = 36
    require(LIBC.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as broker:
        path = SSHD / 'handoff'
        broker.bind(str(path))
        os.chown(path, 0, GID)
        os.chmod(path, 0o620)
        broker.listen(1)
        broker.settimeout(1)
        listener = subprocess.Popen(
            ['/usr/sbin/sshd', '-D', '-e', '-f', str(SSHD / 'sshd_config')],
            stdin=subprocess.DEVNULL, env={'PATH': '/usr/bin:/bin'})
        try:
            while listener.poll() is None:
                try:
                    channel, _ = broker.accept()
                except socket.timeout:
                    continue
                with channel:
                    channel.settimeout(5)
                    handoff(listener, channel, credential)
                return
            raise ValueError('listener exited')
        finally:
            if listener.poll() is None:
                close_listener(listener)


def serve():
    require(os.geteuid() == 0 and sys.platform == 'linux' and os.uname().machine == 'x86_64')
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    key = public_key(os.environ.get('M8S_PROVISION_SSH_KEY', ''))
    instance = os.environ.get('CONTAINER_ID', '')
    require(instance.isascii() and instance.isdecimal() and 0 < int(instance) < 2**64)
    credential = os.environ.pop('CONTAINER_API_KEY', '').encode('ascii')
    require(0 < len(credential) <= 4096 and all(33 <= b <= 126 for b in credential))
    # All directories and files belong to this new container. Existing state
    # refuses startup; no credential reset or destructive recovery is attempted.
    ROOT.mkdir(mode=0o700)
    os.chown(ROOT, UID, GID)
    SSHD.mkdir(mode=0o755)
    SSHD.chmod(0o755)
    write_new(ROOT / 'instance-id', instance.encode('ascii'))
    write_new(SSHD / 'authorized_keys',
              ('restrict,command="/usr/bin/python3 -I /usr/local/lib/m8s/vast_provision.py receive" '
               + key + '\n').encode('ascii'), 0, 0)
    # The authorization helper reads this as the target user. This file is
    # public and root-owned; host private keys in the same directory stay 0600.
    os.chmod(SSHD / 'authorized_keys', 0o444)
    # Host key is generated at runtime, never baked into a distributable image.
    subprocess.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '',
                    '-f', str(SSHD / 'host_key')], check=True,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, env={'PATH': '/usr/bin:/bin'})
    host = (SSHD / 'host_key.pub').read_text().split()
    require(len(host) >= 2)
    host = public_key(' '.join(host[:2]))
    write_new(SSHD / 'sshd_config', SSHD_CONFIG.encode('ascii'), 0, 0)
    sync_directory(ROOT)
    sync_directory(SSHD)
    print('M8S_PROVISION_HOST_KEY_V1 ' + host, flush=True)
    supervise(credential)
    del credential
    # The reaper needs no privileges or access to the worker's home.
    os.setgroups([])
    os.setgid(65534)
    os.setuid(65534)
    os.execve('/usr/bin/python3', ['/usr/bin/python3', '-I', __file__, 'reap'],
              {'PATH': '/usr/bin:/bin'})


def reap():
    require(os.geteuid() == 65534)
    while True:
        try:
            os.wait()
        except ChildProcessError:
            return


def exact(stream, size):
    data = bytearray()
    while len(data) < size:
        part = stream.read(size - len(data))
        require(part)
        data.extend(part)
    return bytes(data)


def packet(stream):
    require(exact(stream, len(MAGIC)) == MAGIC)
    length = struct.unpack('>I', exact(stream, 4))[0]
    require(0 < length <= 8192)
    config_bytes = exact(stream, length)
    config = json.loads(config_bytes, object_pairs_hook=unique)
    require(type(config) is dict and set(config) == CONFIG_FIELDS
            and config.get('schema') == 'm8s.vast-node/v1')
    # The full schema is additionally checked by the Rust node before bootstrap.
    require(config.get('bind_address') == '0.0.0.0:40100'
            and type(config.get('port')) is int and config['port'] == 9337
            and type(config.get('console_port')) is int and config['console_port'] == 3131)
    require(config.get('program') == '/opt/mesh/mesh-llm')
    require((config.get('model') == MODEL
             and config.get('gguf') == '/models/' + MODEL + '.gguf')
            or (config.get('model') in (FLINT_MODEL_REF, QWEN38_MODEL_REF) and config.get('gguf') is None))
    require(config.get('material_root') == str(ROOT / 'material'))
    nonce = exact(stream, 32)
    node_key = exact(stream, 64)
    require(all(b in b'0123456789abcdef' for b in node_key))
    require(stream.read(1) == b'')
    return config, config_bytes, nonce, node_key


# Linux UAPI, linux/landlock.h. The Vast images target Linux amd64.
# Fail closed on kernels or container profiles without TCP mediation (ABI 4).
CREATE_RULESET, ADD_RULE, RESTRICT_SELF = 444, 445, 446
RULE_PATH_BENEATH, RULE_NET_PORT = 1, 2
BIND_TCP, CONNECT_TCP = 1, 2
WRITE_FILE = 1 << 1
REMOVE_DIR, REMOVE_FILE = 1 << 4, 1 << 5
MAKE_DIR, MAKE_REG, MAKE_SOCK, MAKE_SYM = 1 << 7, 1 << 8, 1 << 9, 1 << 12
REFER, TRUNCATE = 1 << 13, 1 << 14
# Handle all mutation rights through ABI 4, including device and FIFO creation.
FS_MUTATIONS = WRITE_FILE | sum(1 << bit for bit in range(4, 15))
WORK_WRITES = (WRITE_FILE | REMOVE_DIR | REMOVE_FILE | MAKE_DIR | MAKE_REG
               | MAKE_SOCK | MAKE_SYM | REFER | TRUNCATE)


def landlock(call, *args):
    result = LIBC.syscall(call, *args)
    require(result >= 0)
    return result


def tcp_permissions(port_range):
    # MeshLLM picks an ephemeral loopback port, closes it, then binds it again
    # explicitly for Skippy HTTP. Landlock matches ports, not IP addresses.
    first, last = map(int, port_range.split())
    require(16384 <= first <= last <= 65535)
    yield 0, BIND_TCP
    yield 53, CONNECT_TCP
    yield 443, CONNECT_TCP
    yield 9337, BIND_TCP | CONNECT_TCP
    yield 3131, BIND_TCP
    for port in range(first, last + 1):
        yield port, BIND_TCP | CONNECT_TCP


def restrict_worker():
    require(os.geteuid() == UID and os.getegid() == GID)
    require(set(os.getgroups()) <= {GID})
    status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
    require(all(int(status[field], 16) == 0 for field in ('CapInh', 'CapPrm', 'CapEff', 'CapAmb')))
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    PR_SET_NO_NEW_PRIVS = 38
    require(LIBC.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) == 0)
    require(sys.platform == 'linux' and os.uname().machine == 'x86_64')
    require(landlock(CREATE_RULESET, None, 0, 1) >= 4)
    attrs = struct.pack('=QQ', FS_MUTATIONS, BIND_TCP | CONNECT_TCP)
    rules = landlock(CREATE_RULESET, attrs, len(attrs), 0)
    try:
        # The cache, configuration and node state live in the private home.
        # Allow GPU device I/O but no device creation, and POSIX shared memory.
        for path, rights in [(ROOT, WORK_WRITES), ('/dev', WRITE_FILE),
                             ('/dev/shm', WORK_WRITES)]:
            fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                landlock(ADD_RULE, rules, RULE_PATH_BENEATH, struct.pack('=Qi', rights, fd), 0)
            finally:
                os.close(fd)
        port_range = Path('/proc/sys/net/ipv4/ip_local_port_range').read_text()
        for port, rights in tcp_permissions(port_range):
            landlock(ADD_RULE, rules, RULE_NET_PORT, struct.pack('=QQ', rights, port), 0)
        landlock(RESTRICT_SELF, rules, 0)
    finally:
        os.close(rules)


def receive():
    require(os.geteuid() == UID and os.environ.get('SSH_ORIGINAL_COMMAND') == 'provision-v1')
    # Bound incomplete framing without putting any secret bytes in argv/logs.
    signal.alarm(90)
    write_new(ROOT / 'provision-consumed', b'consumed\n')
    sync_directory(ROOT)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.connect(str(SSHD / 'handoff'))
        require(channel.recv(1) == b'\x01')
        config, raw, nonce, node_key = packet(sys.stdin.buffer)
        instance = (ROOT / 'instance-id').read_text()
        require(type(config.get('instance_id')) is int and str(config['instance_id']) == instance)
        require(config.get('container_id') == instance)
        write_new(ROOT / 'config.json', raw)
        write_new(ROOT / 'nonce', nonce)
        write_new(ROOT / 'node-key', node_key)
        sync_directory(ROOT)
        restrict_worker()
        # Replace the exhausted SSH input with the root broker socket. Only the
        # agent reads the bounded credential. The model gets /dev/null as stdin.
        os.dup2(channel.fileno(), 0)
        signal.alarm(0)
        os.execve('/usr/local/bin/m8s-agent', ['m8s-agent', '--vast-node',
                  str(ROOT / 'config.json'), str(ROOT / 'nonce'), str(ROOT / 'node-key')],
                  {'PATH': '/usr/bin:/bin', 'CONTAINER_ID': instance})


if __name__ == '__main__':
    try:
        require(len(sys.argv) == 2 and sys.argv[1] in ('serve', 'authorize', 'receive', 'reap'))
        {'serve': serve, 'authorize': authorize, 'receive': receive, 'reap': reap}[sys.argv[1]]()
    except Exception:
        print('Vast provisioning refused; owner cleanup required', file=sys.stderr)
        sys.exit(1)
