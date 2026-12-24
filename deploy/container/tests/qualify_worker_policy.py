"""Disposable Linux network-none test. No credentials, model or real services."""
import errno
import os
from pathlib import Path
import resource
import runpy
import socket
import subprocess
import sys


def check(value):
    if not value:
        raise RuntimeError('worker isolation check refused')


def denied(call):
    try:
        call()
    except PermissionError as error:
        check(error.errno in (errno.EPERM, errno.EACCES))
        return
    raise RuntimeError('worker policy allowed forbidden operation')


def main():
    policy = runpy.run_path('/usr/local/lib/m8s/vast_provision.py')
    root = policy['ROOT']
    root.mkdir(mode=0o700)
    os.chown(root, policy['UID'], policy['GID'])
    os.setgroups([])
    os.setgid(policy['GID'])
    os.setuid(policy['UID'])
    outside = Path('/tmp/outside-worker')
    outside.write_text('before')
    with socket.socket() as target:
        # First show that the local target works without the policy.
        target.bind(('127.0.0.1', 2222))
        target.listen(1)
        with socket.create_connection(target.getsockname(), timeout=2):
            target.accept()[0].close()
        policy['restrict_worker']()
        check(resource.getrlimit(resource.RLIMIT_CORE) == (0, 0))
        check(policy['LIBC'].prctl(39, 0, 0, 0, 0) == 1)  # PR_GET_NO_NEW_PRIVS
        denied(lambda: outside.write_text('after'))
        denied(lambda: outside.unlink())
        denied(lambda: socket.create_connection(target.getsockname(), timeout=2))
        with socket.socket() as forbidden:
            denied(lambda: forbidden.bind(('127.0.0.1', 8888)))
        # A descendant must inherit the restriction across exec.
        child = subprocess.run([sys.executable, '-I', '-c',
                                "open('/tmp/outside-worker', 'w')"],
                               stderr=subprocess.PIPE, timeout=5)
        check(child.returncode != 0 and b'PermissionError' in child.stderr)
        check(outside.read_text() == 'before')
        (root / 'cache').write_text('inside')
        check((root / 'cache').stat().st_mode & 0o777 == 0o600)
        with socket.socket() as backend:
            backend.bind(('127.0.0.1', 0))
            backend.listen(1)
            with socket.create_connection(backend.getsockname(), timeout=2):
                backend.accept()[0].close()
    print('PASS: worker write and TCP restrictions hold, private cache and dynamic backend work')


if __name__ == '__main__':
    main()
