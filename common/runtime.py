"""One deadline per profile, including nested Kubernetes + OVN phases."""
from contextlib import contextmanager
import http.client
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time


def redact(text):
    return re.sub(r"[a-z0-9]{6}\.[a-z0-9]{16}", "<redacted-token>", text)


def log(message):
    print(redact(message), file=sys.stderr, flush=True)


def wait_for(description, seconds, probe, interval=3):
    deadline = time.monotonic() + seconds
    reason = "condition not met"
    while time.monotonic() < deadline:
        try:
            result = probe()
            if result:
                return result
            reason = "condition not met"
        except (subprocess.SubprocessError, http.client.HTTPException, OSError) as exc:
            reason = type(exc).__name__
        time.sleep(min(interval, max(0, deadline - time.monotonic())))
    raise TimeoutError(f"{description}: {reason}")


class Runtime:
    def __init__(self, budget, logfile=None):
        self.deadline = time.monotonic() + budget
        self.logfile = logfile

    def log(self, message):
        log(message)
        if self.logfile:
            with self.logfile.open("a") as f:
                print(time.strftime("%H:%M:%S"), redact(message), file=f)

    def remaining(self, maximum, minimum=0):
        seconds = min(maximum, self.deadline - time.monotonic())
        if seconds <= 0 or seconds < minimum:
            raise TimeoutError("bootstrap deadline exhausted")
        return seconds

    @contextmanager
    def limit(self, seconds, *, reserve=0):
        previous = self.deadline
        self.deadline = min(previous - reserve, time.monotonic() + seconds)
        try:
            yield
        finally:
            self.deadline = previous

    def wait(self, description, seconds, probe, interval=3):
        self.log(f"waiting for {description} (up to {seconds:g}s)")
        with self.limit(seconds):
            return wait_for(description, self.remaining(seconds), probe, interval)

    def run(self, *command, root=False, timeout=20, check=True, data=None,
            output=None, sensitive=False, binary=False):
        """Run argv without a shell. Never echo argv, stdin or sensitive stream data."""
        seconds = self.remaining(timeout, minimum=0.001)
        args = [str(x) for x in command]
        # GNU timeout must live inside sudo to terminate privileged descendants.
        prefix = ["sudo", "-n"] if root and os.geteuid() else []
        args = prefix + ["timeout", "-k", "5", f"{seconds:.3f}", *args]
        result = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=seconds + 7, umask=0o022)
        stdout = result.stdout.decode(errors="replace") if not binary else result.stdout
        if not sensitive:
            path = output or self.logfile
            if path:
                with Path(path).open("a") as f:
                    if output and not binary:
                        f.write(redact(stdout))
                    f.write(redact(result.stderr.decode(errors="replace")))
        if result.returncode:
            if check:
                raise subprocess.CalledProcessError(result.returncode, [str(command[0])])
            return None
        return stdout if binary else stdout.rstrip("\n")

    def ok(self, *args, **kwargs):
        return self.run(*args, **kwargs, check=False) is not None

    def service(self, *args, **kwargs):
        return self.run("systemctl", *args, root=True, **kwargs)


def entry(action):
    def stop(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        action()
    except subprocess.CalledProcessError as exc:
        log(f"failed: {exc.cmd[0]} exit {exc.returncode}")
        return 1
    except subprocess.TimeoutExpired:
        log("failed: command timed out")
        return 124
    except (ValueError, RuntimeError, OSError) as exc:
        log(f"failed: {exc}")
        return 1
    return 0
