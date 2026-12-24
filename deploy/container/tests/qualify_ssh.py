"""Synthetic SSH fixture for disposable, network-disabled Linux containers."""
from contextlib import contextmanager
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import tempfile
import time

ENV = {'PATH': '/usr/bin:/bin'}
ADDRESS = ('127.0.0.1', 2222)
HOME = Path('/var/lib/m8s')
SSHD = Path('/run/m8s-sshd')


def check(value):
    if not value:
        raise RuntimeError('synthetic provisioning qualification failed')


def generate_key(path):
    subprocess.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(path)],
                   check=True, env=ENV, stdin=subprocess.DEVNULL, timeout=10)
    return ' '.join(path.with_suffix('.pub').read_text().split()[:2])


def wait_for_server(server):
    check(select.select([server.stdout], [], [], 10)[0])
    line = server.stdout.readline(1024).decode('ascii').strip()
    prefix = 'M8S_PROVISION_HOST_KEY_V1 '
    check(line.startswith(prefix))
    # Retry only TCP readiness, never a provisioning claim.
    until = time.monotonic() + 5
    while server.poll() is None:
        try:
            with socket.create_connection(ADDRESS, timeout=0.2):
                return line[len(prefix):]
        except OSError:
            check(time.monotonic() < until)
            time.sleep(0.05)
    raise RuntimeError('synthetic sshd exited before accepting connections')


def pinned_client(root, host, test_refusals):
    known = root / 'known_hosts'
    args = ['/usr/bin/ssh', '-F', '/dev/null', '-T', '-p', '2222',
            '-i', str(root / 'client'), '-o', 'BatchMode=yes',
            '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'UserKnownHostsFile=' + str(known),
            '-o', 'GlobalKnownHostsFile=/dev/null', '-o', 'ConnectTimeout=5',
            '-o', 'ConnectionAttempts=1', 'm8s@127.0.0.1', 'provision-v1']

    def expect_refusal(command):
        result = subprocess.run(command, input=b'', capture_output=True, timeout=10, env=ENV)
        check(result.returncode == 255 and not (HOME / 'provision-consumed').exists())

    if test_refusals:
        wrong = generate_key(root / 'wrong')
        known.write_text(f'[127.0.0.1]:2222 {wrong}\n')
        expect_refusal(args)
    known.write_text(f'[127.0.0.1]:2222 {host}\n')
    if test_refusals:
        wrong_client = args.copy()
        wrong_client[wrong_client.index('-i') + 1] = str(root / 'wrong')
        expect_refusal(wrong_client)
    return args


@contextmanager
def provision_server(*, test_refusals=False):
    check(os.geteuid() == 0 and not HOME.exists())
    with tempfile.TemporaryDirectory(prefix='m8s-ssh-fixture-') as temp:
        root = Path(temp)
        key = generate_key(root / 'client')
        server = subprocess.Popen(
            ['/usr/bin/python3', '-I', '/usr/local/lib/m8s/vast_provision.py', 'serve'],
            env=dict(ENV, M8S_PROVISION_SSH_KEY=key, CONTAINER_ID='42',
                     CONTAINER_API_KEY='synthetic-not-a-provider-credential'),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=True)
        try:
            host = wait_for_server(server)
            yield server, pinned_client(root, host, test_refusals)
            check(server.wait(timeout=10) == 0)
            check((HOME / 'provision-consumed').is_file())
            check(not (HOME / 'material').exists())
            check(not (HOME / 'instance-api-key').exists())
            check(not (SSHD / 'handoff').exists())
        finally:
            if server.poll() is None:
                try:
                    os.killpg(server.pid, signal.SIGTERM)
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(server.pid, signal.SIGKILL)
            server.communicate(timeout=5)
