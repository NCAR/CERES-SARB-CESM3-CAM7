"""Report deployment commands and mirror console output to a run log."""

import codecs
import contextlib
from datetime import datetime, timezone
import locale
import os
import selectors
import shlex
import subprocess
import sys
import tempfile
import time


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


def stream_command(command, *, cwd=None, env=None, stream=None, heartbeat=None, interval=30):
    stream = sys.stderr if stream is None else stream
    report_command(command, cwd=cwd, stream=stream)
    env = {**(os.environ if env is None else env), "PYTHONUNBUFFERED": "1"}
    decoder = codecs.getincrementaldecoder(locale.getpreferredencoding(False))(errors="replace")
    with subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process, \
            selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        update_at = time.monotonic() + interval
        while True:
            timeout = None if heartbeat is None else max(0, update_at - time.monotonic())
            if selector.select(timeout):
                chunk = os.read(process.stdout.fileno(), 65536)
                # Keep carriage returns used by subprocess progress bars.
                stream.write(decoder.decode(chunk, final=not chunk))
                stream.flush()
                if not chunk:
                    break
            if heartbeat is not None and time.monotonic() >= update_at:
                print(f"{timestamp()} {heartbeat()}", file=stream, flush=True)
                update_at = time.monotonic() + interval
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
