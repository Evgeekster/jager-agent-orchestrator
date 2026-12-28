"""Process 1 of the outer namespaces: finishes and filters the network, then becomes bwrap.

Run as a script by sandbox/runner.py (`python -I -S helper.py CONF ARGV...`), standard library only. It is root
in a user namespace that owns the network namespace, which is what lets it add the filter; bwrap then creates an
inner user namespace without any capability over them.
"""

import ctypes
import json
import os
import platform
import subprocess
import sys

READY_FD = 9
KEYCTL = {"x86_64": 250, "aarch64": 219}


def main() -> None:
    conf, argv = json.loads(sys.argv[1]), sys.argv[2:]
    os.write(conf["up"], b"1")
    os.close(conf["up"])
    if os.read(conf["go"], 1) != b"g":  # EOF: the service is gone, so nothing may start
        sys.exit("the service went away")
    os.close(conf["go"])
    for args in conf["setup"]:
        subprocess.run(args, check=True, env={}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    if conf["setup"] and os.path.exists("/proc/sys/net/ipv6"):
        for name in ("all", "default"):
            with open(f"/proc/sys/net/ipv6/conf/{name}/disable_ipv6", "w") as f:
                f.write("1")
    if platform.machine() in KEYCTL:  # a fresh session keyring instead of the author's
        ctypes.CDLL(None).syscall(KEYCTL[platform.machine()], 1, None)

    if conf["ready"] != READY_FD:
        os.dup2(conf["ready"], READY_FD)
    os.set_inheritable(READY_FD, True)
    keep = {0, 1, 2, READY_FD, *conf["keep"]}
    for fd in [int(name) for name in os.listdir("/proc/self/fd")]:
        if fd not in keep:
            try:
                os.close(fd)
            except OSError:
                pass  # the descriptor listdir itself used
    os.umask(0o022)  # the service's own 077 would make a project's tests fail
    os.execv(argv[0], argv)


if __name__ == "__main__":
    main()
