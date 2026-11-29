"""Inventory and stage input data for a configured CESM case."""

import contextlib
from datetime import timedelta
import fcntl
import hashlib
import json
from math import ceil
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.parse import quote
import xml.etree.ElementTree as ET

from cesm3_output import progress, report_command


GDEX_INPUT_MIRROR = "https://osdf-data.gdex.ucar.edu/ncar/gdex/d651077/cesmdata/inputdata"
GDEX_OSDF_DIRECTOR = "https://osdf-director.osg-htc.org/ncar/gdex/d651077/cesmdata/inputdata"
GDEX_DIRECT_MIRROR = "https://data.gdex.ucar.edu/d651077/cesmdata/inputdata"
CURL_HTTPS = ("curl", "--fail", "--silent", "--show-error", "--location", "--proto", "=https", "--proto-redir", "=https")
DOWNLOAD_PROGRESS_SECONDS = 5


class DeploymentError(Exception):
    pass


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def atomic_json(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(data, file, indent=2, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def read_json(path, default=None):
    return json.loads(path.read_text()) if path.is_file() else default


@contextlib.contextmanager
def locked(path):
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def stock_inventory(case, resolve):
    lists = sorted((case / "Buildconf").glob("*.input_data_list"))
    expected = {"cam", "ctsm", "cpl", "cice", "docn", "mosart"}
    missing = expected - {path.name.split(".")[0] for path in lists}
    if missing:
        raise DeploymentError(f"CIME did not generate input lists for {', '.join(sorted(missing))}")
    inputs = set()
    for path in lists:
        for raw_line in path.read_text().splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            name, separator, value = line.partition("=")
            if not separator:
                raise DeploymentError(f"Invalid input list entry in {path}: {raw_line}")
            name, value = name.strip(), value.strip()
            if name.endswith(("datapath", "data_path")) or name.lower() == "nudge_path" or value.endswith("/dev/null"):
                continue
            value = resolve(value)
            if "/" not in value or value.startswith("unknown"):
                continue  # CIME placeholders, such as NULL or same_as_TS.
            if not value.startswith("/") or "$" in value or value.endswith("/"):
                raise DeploymentError(f"Expected a resolved file in {path}: {value}")
            # Keep the namelist path, including any intentional symlink to a shared cache.
            inputs.add(Path(os.path.normpath(value)))
    if not inputs:
        raise DeploymentError(f"CIME generated an empty input inventory for {case}")
    return sorted(inputs)


def read_checksums(path):
    if path is None:
        return {}
    hashes = {}
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"([a-fA-F0-9]{64}) [ *](.+)", line)
        if not match:
            raise DeploymentError(f"Invalid SHA-256 entry in {path}: {line}")
        checksum, filename = match.groups()
        relative = Path(filename)
        if relative.is_absolute() or ".." in relative.parts:
            raise DeploymentError(f"Expected a path relative to the input cache in {path}: {filename}")
        previous = hashes.setdefault(relative, checksum.lower())
        if previous != checksum.lower():
            raise DeploymentError(f"Conflicting checksums in {path}: {filename}")
    return hashes


def file_stamp(stat):
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def input_problem(path, expected_hash, ncdump, env, receipt):
    try:
        stat = path.stat()
        if not path.is_file() or stat.st_size == 0:
            return "expected a nonempty file"
        with path.open("rb") as source:
            source.read(1)
    except OSError as error:
        return str(error)
    netcdf = path.suffix.lower() in {".nc", ".nc4", ".cdf"}
    check_header = [ncdump, "-k", path]
    # A prior verification remains valid only for the same file and checksum.
    fingerprint = file_stamp(stat)
    if receipt and receipt["stat"] == fingerprint and receipt.get("expected_sha256") == expected_hash:
        if netcdf:
            report_command(check_header, skip_reason="input unchanged since its verified cache receipt")
        return receipt
    if expected_hash and digest(path) != expected_hash:
        return "SHA-256 mismatch"
    if netcdf:
        report_command(check_header)
        result = subprocess.run(check_header, capture_output=True, text=True, env=env)
        if result.returncode:
            return f"invalid NetCDF header ({result.stderr.strip()})"
    return {"stat": fingerprint, "expected_sha256": expected_hash}


def input_mirrors(source, *, prefer_direct_gdex=False):
    config = ET.parse(source / "ccs_config/config_inputdata.xml")
    mirrors = [
        address.rstrip("/") for server in config.findall("server")
        if not server.attrib and server.findtext("protocol") == "wget"
        if (address := server.findtext("address", "")).startswith("https://")
    ]
    if GDEX_INPUT_MIRROR in mirrors:
        # Both public routes serve the same GDEX dataset if the configured origin is unavailable.
        index = mirrors.index(GDEX_INPUT_MIRROR)
        if prefer_direct_gdex:
            mirrors[index:index] = [GDEX_DIRECT_MIRROR, GDEX_OSDF_DIRECTOR]
        else:
            mirrors[index:index] = [GDEX_OSDF_DIRECTOR, GDEX_DIRECT_MIRROR]
    return list(dict.fromkeys(mirrors))


def download_command(output, headers, url):
    return [*CURL_HTTPS, "--retry", "2", "--retry-max-time", "8",
            "--connect-timeout", "10", "--speed-time", "90", "--speed-limit", "1024",
            "--dump-header", headers, "--output", output, url]


def response_size(headers):
    final = headers.replace("\r\n", "\n").strip().rsplit("\n\n", 1)[-1]
    if not re.match(r"HTTP/\S+ 200(?:\s|$)", final):
        return None
    length = re.search(r"^Content-Length:[ \t]*([0-9]{1,19})[ \t]*$", final, re.IGNORECASE | re.MULTILINE)
    return (int(length[1]) or None) if length else None


def head_size(url, env):
    command = [*CURL_HTTPS, "--head", "--connect-timeout", "5", "--max-time", "8", url]
    report_command(command)
    result = subprocess.run(command, capture_output=True, text=True, errors="replace", env=env)
    return response_size(result.stdout) if result.returncode == 0 else None


def file_size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def format_size(size):
    if size >= 1024**2:
        return f"{size / 1024**2:,.1f} MiB"
    if size >= 1024:
        return f"{size / 1024:,.1f} KiB"
    return f"{size:,.0f} B"


def report_transfer(received, total, rate):
    amount = format_size(received)
    speed = f"{format_size(rate)}/s"
    if total is None or received > total:
        progress(f"Download {amount} | {speed} | total size unknown | time remaining unknown")
        return
    remaining = "unknown"
    if received == total:
        remaining = timedelta(0)
    elif rate > 0:
        remaining = timedelta(seconds=ceil((total - received) / rate))
    progress(f"Download {100 * received / total:.1f}% | {amount} / {format_size(total)} | {speed} | time remaining {remaining}")


def transfer_file(temporary, url, env):
    with tempfile.NamedTemporaryFile(dir=temporary.parent) as headers, \
         tempfile.TemporaryFile(mode="w+t", errors="replace") as diagnostics:
        header_path = Path(headers.name)
        command = download_command(temporary, header_path, url)
        report_command(command)
        with subprocess.Popen(command, stdout=diagnostics, stderr=subprocess.STDOUT, env=env) as process:
            previous_time, previous_bytes = time.monotonic(), 0
            total, checked_head = None, False
            try:
                while True:
                    try:
                        returncode = process.wait(timeout=DOWNLOAD_PROGRESS_SECONDS)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    received = file_size(temporary)
                    if total is None:
                        total = response_size(header_path.read_text(errors="replace"))
                        if total is None and received and not checked_head:
                            checked_head = True
                            total = head_size(url, env)
                            received = file_size(temporary)
                    now = time.monotonic()
                    rate = max(0, (received - previous_bytes) / (now - previous_time))
                    report_transfer(received, total, rate)
                    previous_time, previous_bytes = now, received
            finally:
                if process.poll() is None:
                    process.terminate()
        diagnostics.seek(0)
        messages = diagnostics.read().strip()
    if messages:
        progress(messages)
    return returncode, messages


def download_file(target, relative, mirrors, expected_hash, ncdump, env):
    target.parent.mkdir(parents=True, exist_ok=True)
    errors = []
    with tempfile.TemporaryDirectory(prefix=".cesm-download-", dir=target.parent) as directory:
        temporary = Path(directory) / target.name
        for mirror in mirrors:
            url = f"{mirror}/{quote(relative.as_posix())}"
            returncode, messages = transfer_file(temporary, url, env)
            if not returncode:
                verified = input_problem(temporary, expected_hash, ncdump, env, None)
                if isinstance(verified, dict):
                    if target.exists():
                        raise DeploymentError(f"Cache path appeared during transfer: {target}")
                    temporary.replace(target)
                    stat = target.stat()
                    verified["stat"] = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
                    progress(f"Staged and verified {target} ({stat.st_size:,} bytes, 100%, time remaining 0:00:00)")
                    return verified
                errors.append(f"{url}: {verified}")
            else:
                errors.append(f"{url}: curl exited {returncode} ({messages})")
            progress(f"Input transfer failed for {errors[-1]}")
            temporary.unlink(missing_ok=True)
    raise DeploymentError(f"Unable to fetch {relative}\n" + "\n".join(errors))


def stage_stock_inputs(paths, cache, source, checksums, ncdump, env, fetch, *, prefer_direct_gdex=False):
    receipt_path = cache / ".cesm3-cam7-input-cache.json"
    # Serialize publishers of all smoke deployments sharing this cache.
    lock = locked(cache / ".cesm3-cam7-input-cache.lock") if fetch else contextlib.nullcontext()
    with lock:
        receipts = read_json(receipt_path, {})
        missing, blockers = [], []
        for path in paths:
            relative = path.relative_to(cache) if path.is_relative_to(cache) else None
            expected_hash = checksums.get(relative)
            if not path.exists() and not path.is_symlink() and relative is not None:
                # Preserve read-only mirrors reached through a symlink in the cache.
                if path.resolve().is_relative_to(cache):
                    missing.append((path, relative, expected_hash))
                    continue
            result = input_problem(path, expected_hash, ncdump, env, receipts.get(str(path)))
            if isinstance(result, str):
                blockers.append(f"{path}: {result}")
            else:
                receipts[str(path)] = result
        verified = len(paths) - len(missing) - len(blockers)
        progress(f"Checked {len(paths)} CESM inputs under {cache} "
                 f"({verified} verified in place, {len(missing)} missing, {len(blockers)} invalid)")
        if verified and fetch:
            report_command(download_command("<temporary-file>", "<response-headers>", "<CESM-input-URL>"),
                           skip_reason=f"download command template for inputs already verified in place ({verified} reusable)")
        if blockers or (missing and not fetch):
            failures = blockers + [f"Missing {path}" for path, _, _ in missing]
            raise DeploymentError("Input staging is incomplete\n" + "\n".join(failures))
        if missing:
            mirrors = input_mirrors(source, prefer_direct_gdex=prefer_direct_gdex)
            if not mirrors:
                raise DeploymentError("The pinned CESM configuration contains no HTTPS input mirrors")
            for path, relative, expected_hash in missing:
                receipts[str(path)] = download_file(path, relative, mirrors, expected_hash, ncdump, env)
        if fetch:
            atomic_json(receipt_path, receipts)
    return {str(path): path.stat().st_size for path in paths}


def verify_compute_inputs(files):
    for name, size in files.items():
        path = Path(name)
        with path.open("rb") as source:
            if os.fstat(source.fileno()).st_size != size or not source.read(1):
                raise DeploymentError(f"Input changed or is unreadable in the batch allocation: {path}")
