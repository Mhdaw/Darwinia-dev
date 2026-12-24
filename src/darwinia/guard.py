"""Run one evaluator that cannot outlive its broker.

The evaluator leads a session of its own. Signals that it sends to its process group do not reach
the guard, and the guard can find its helpers, including those that lead a group of their own, such
as timeout(1). The broker keeps the other end of the lifeline pipe. A byte on it, or its end for any
reason, including SIGKILL, stops the evaluator and everything it has started.
"""
import os
import selectors
import signal
import subprocess
import sys
import time
from contextlib import suppress


def _signal(send, target, number):
    """Say whether there still was a process that could receive the signal."""
    try:
        send(target, number)
    except (ProcessLookupError, PermissionError):  # macOS reports a finished group as a permission error.
        return False
    return True


def _parents(proc="/proc"):
    """Return the parent of every process, or nothing where the system does not tell."""
    if not os.path.exists(f"{proc}/self/stat"):
        with suppress(OSError, subprocess.SubprocessError):  # A sandbox can forbid this command.
            listed = subprocess.run(["/bin/ps", "-A", "-o", "pid=,ppid="], stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=5).stdout.split()
            return dict(zip(map(int, listed[::2]), map(int, listed[1::2])))
        return {}
    parents = {}
    for pid in filter(str.isdigit, os.listdir(proc)):
        with suppress(OSError), open(f"{proc}/{pid}/stat", "rb") as stat:  # It may have ended by now.
            parents[int(pid)] = int(stat.read().rpartition(b")")[2].split()[1])
    return parents


def _family(session):
    """Find the processes of a session, and those that they have started in sessions of their own."""
    parents, found = _parents(), set()
    for pid in parents:
        with suppress(OSError):
            if os.getsid(pid) == session:
                found.add(pid)
    while more := {pid for pid, parent in parents.items() if parent in found} - found:
        found |= more
    return found


def stop_session(session):
    """Kill an evaluator and everything that can still be traced back to it."""
    paused = set()
    while more := _family(session) - paused:  # A paused process cannot start another one in the meantime.
        for pid in more:
            _signal(os.kill, pid, signal.SIGSTOP)
        paused |= more
    for pid in paused:
        _signal(os.kill, pid, signal.SIGKILL)
    _signal(os.killpg, session, signal.SIGKILL)  # This does not need the list of processes.


def main(lifeline, status, *command):
    lifeline, status = int(lifeline), int(status)
    events, wakeup = os.pipe()
    os.set_blocking(wakeup, False)
    signal.set_wakeup_fd(wakeup)  # Each of these signals now writes its number into the pipe.
    numbers = {signal.SIGCHLD, signal.SIGTERM, signal.SIGINT, signal.SIGHUP}
    for number in numbers:
        signal.signal(number, lambda *_: None)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, numbers)  # The caller may have blocked them.
    sources = selectors.DefaultSelector()
    sources.register(lifeline, selectors.EVENT_READ)
    sources.register(events, selectors.EVENT_READ)
    evaluator = subprocess.Popen(command, stdin=subprocess.DEVNULL, start_new_session=True)
    session = evaluator.pid
    try:
        os.write(status, f"{session} ".encode())  # This fails if the broker has already ended.
        while evaluator.poll() is None:
            ready = {key.fd for key, _ in sources.select()}
            if lifeline in ready or os.read(events, 1)[0] != signal.SIGCHLD:
                stop_session(session)
                evaluator.wait()
        # The time limit applies to the evaluator, and not to the helpers that it leaves behind.
        os.write(status, f"{evaluator.returncode}\n".encode())
        # Python's resource tracker frees leaked shared memory just after the evaluator has ended.
        deadline = time.monotonic() + 0.5
        while _signal(os.killpg, session, 0) and time.monotonic() < deadline:
            time.sleep(0.002)
    finally:
        # Helpers left running would disturb the next measurement and hold its output open.
        stop_session(session)


if __name__ == "__main__":
    main(*sys.argv[1:])
