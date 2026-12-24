"""Run one evaluator that cannot outlive its broker.

The broker starts this file as the leader of a new process group and keeps the
other end of the lifeline pipe open. The pipe closes when the broker ends for any
reason, including SIGKILL, and the whole group is then killed.
"""
import os
import signal
import subprocess
import sys
import threading


def _kill_group():
    os.killpg(os.getpgrp(), signal.SIGKILL)


def _watch(lifeline):
    os.read(lifeline, 1)
    _kill_group()


def main(lifeline, status, *command):
    threading.Thread(target=_watch, args=(int(lifeline),), daemon=True).start()
    code = subprocess.call(command, stdin=subprocess.DEVNULL)
    os.write(int(status), str(code).encode())
    # Helpers left running would disturb the next measurement and hold its output open.
    _kill_group()


if __name__ == "__main__":
    main(*sys.argv[1:])
