"""Report deployment commands and mirror console output to a run log."""

import contextlib
from datetime import datetime, timezone
from io import TextIOWrapper
import os
import shlex
import subprocess
import sys
import tempfile


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def progress(message):
    print(message, file=sys.stderr, flush=True)


def report_command(command, *, cwd=None, skip_reason=None, stream=None):
    text = shlex.join(map(str, command))
    if cwd is not None:
        text = f"cd {shlex.quote(str(cwd))} && {text}"
    message = f"Skipped {text} ({skip_reason})" if skip_reason is not None else f"Running {text}"
    print(f"{timestamp()} {message}", file=sys.stderr if stream is None else stream, flush=True)


def stream_command(command, *, cwd=None, env=None, stream=None, tail=None):
    stream = sys.stderr if stream is None else stream
    report_command(command, cwd=cwd, stream=stream)
    env = {**(os.environ if env is None else env), "PYTHONUNBUFFERED": "1"}
    with subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
        # Keep carriage returns so transfer progress can update the same terminal line.
        with TextIOWrapper(process.stdout, errors="replace", newline="") as output:
            for line in output:
                stream.write(line)
                stream.flush()
                if tail is not None:
                    tail.append(line)
    return process.returncode


class Tee:
    def __init__(self, stream, log):
        self.stream = stream
        self.log = log

    def write(self, text):
        self.log.write(text)
        return self.stream.write(text)

    def flush(self):
        self.log.flush()
        self.stream.flush()


@contextlib.contextmanager
def deployment_log(root, action):
    directory = root / "logs"
    directory.mkdir(exist_ok=True)
    started = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", errors="backslashreplace", buffering=1,
                                     prefix=f"{action}-{started}-", suffix=".log", dir=directory, delete=False) as log:
        with contextlib.redirect_stdout(Tee(sys.stdout, log)), contextlib.redirect_stderr(Tee(sys.stderr, log)):
            progress(f"Deployment log {log.name}")
            yield
