"""Verify one-shot SSH provisioning with an invalid frame and no provider calls."""
import errno
import socket
import subprocess
import time

from qualify_ssh import ADDRESS, ENV, HOME, SSHD, check, provision_server


def main():
    with provision_server(test_refusals=True) as (server, args):
        # Keep the original session open while testing the retired listener.
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=ENV) as session:
            until = time.monotonic() + 10
            while (SSHD / 'host_key').exists():
                check(time.monotonic() < until and session.poll() is None)
                time.sleep(0.05)
            check(server.poll() is None and session.poll() is None)
            with socket.socket() as probe:
                probe.settimeout(2)
                check(probe.connect_ex(ADDRESS) == errno.ECONNREFUSED)
            check(not (HOME / 'instance-api-key').exists())
            check(not (SSHD / 'handoff').exists())
            _, error = session.communicate(b'bad-frame', timeout=10)
            check(session.returncode == 1)
            check(b'Vast provisioning refused; owner cleanup required' in error)
        check(not (HOME / 'config.json').exists())
    print('PASS: SSH rejects unpinned keys, closes the listener and preserves the original session')


if __name__ == '__main__':
    main()
