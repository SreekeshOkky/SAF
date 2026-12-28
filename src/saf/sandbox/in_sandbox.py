"""Runs inside the sandbox when ``sandbox.files`` is on. Never imported by SAF.

It runs ``main.py``, then writes the files it left in the output folder to stdout, after a
marker. Going out as text keeps the sandbox as closed as it is without files: no
writable host folder, no extra Docker call. This process is no more trusted than the code it
runs, so the executor checks everything again (see ``saf.sandbox.files``).

Each file is one JSON line, ``{"name": ..., "data": <base64>}``, and a last line
``{"end": true, "skipped": [...]}`` shows that nothing is missing.
"""

import base64
import json
import os
import signal
import stat
import subprocess
import sys

CHUNK = 57 * 1024  # a multiple of 3, so the base64 pieces join without padding
MAX_DEPTH = 8


def run(main, timeout):
    proc = subprocess.Popen([sys.executable, "-I", main], start_new_session=True)
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        code = 124  # as coreutils `timeout` says it
    kill(proc.pid, signal.SIGKILL)  # and whatever it left running
    return code if code >= 0 else 128 - code


def kill(group, sig):
    try:
        os.killpg(group, sig)
    except (ProcessLookupError, PermissionError):
        pass


def find(folder, prefix, skipped, depth=1):
    try:
        entries = sorted(os.scandir(folder), key=lambda e: e.name)
    except OSError as e:
        skipped.append("{}: {}".format(prefix or "the output folder", e.strerror))
        return
    for entry in entries:
        name = prefix + entry.name
        if entry.is_dir(follow_symlinks=False):
            if depth < MAX_DEPTH:
                yield from find(entry.path, name + "/", skipped, depth + 1)
            else:
                skipped.append(name + ": too many nested folders")
        elif entry.is_file(follow_symlinks=False):
            yield name, entry.path
        else:
            skipped.append(name + ": not a regular file")


def send(folder, max_files, max_bytes, out):
    skipped = []
    sent, room = 0, max_bytes
    for name, path in find(folder, "", skipped):
        if sent >= max_files:
            skipped.append(f"{name}: only {max_files} files are kept per run")
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as e:
            skipped.append(f"{name}: {e.strerror}")
            continue
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > room:
                skipped.append(f"{name}: over the limit of {max_bytes} bytes per run")
                continue
            left = info.st_size
            out.write(b'{"name": %s, "data": "' % json.dumps(name).encode())
            while left > 0:
                chunk = f.read(min(CHUNK, left))
                if not chunk:
                    break
                left -= len(chunk)
                out.write(base64.b64encode(chunk))
            out.write(b'"}\n')
            sent += 1
            room -= info.st_size
    if len(skipped) > 20:
        skipped = skipped[:20] + [f"and {len(skipped) - 20} more"]
    out.write(json.dumps({"end": True, "skipped": [s[:300] for s in skipped]}).encode() + b"\n")


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "saf_job.json")) as f:
        job = json.load(f)
    os.makedirs(job["folder"], exist_ok=True)
    code = run(os.path.join(here, "main.py"), job["timeout"])
    out = sys.stdout.buffer
    out.write(job["marker"].encode())
    send(job["folder"], job["max_files"], job["max_bytes"], out)
    out.flush()
    return code


if __name__ == "__main__":
    sys.exit(main())
