"""Install the SARB CAM overlay on a dedicated pinned checkout."""

from datetime import date, timedelta
from io import BytesIO
import os
from pathlib import Path
import re
import stat
import subprocess
import tarfile
import tempfile
import xml.etree.ElementTree as ET

from cesm3_inputs import DeploymentError
from cesm3_output import progress, report_command


OVERLAY = Path(__file__).resolve().parents[1] / "src/cam"
DEFINITION = Path("bld/namelist_files/namelist_definition.xml")
DEFAULTS = Path("bld/namelist_files/namelist_defaults_cam.xml")
AOD_COUPLING_STEPS_PER_DAY = 48
AOD_TIMES_PER_DAY = 8


def overlay_assets():
    return [*sorted(OVERLAY.glob("*.F90")), *sorted(OVERLAY.glob("*.diff")),
            OVERLAY / "namelist" / DEFINITION.name, OVERLAY / "namelist" / DEFAULTS.name]


def merged_namelists(pristine):
    definition = pristine[DEFINITION].decode()
    entries = [entry for entry in ET.parse(OVERLAY / "namelist" / DEFINITION.name).getroot()
               if entry.get("group") in {"aod_nudging_nl", "aod_optics_nl"}]
    names = {entry.get("id") for entry in entries}
    if not entries or len(names) != len(entries) or names & {entry.get("id") for entry in ET.fromstring(definition)}:
        raise DeploymentError("Unexpected AOD definitions in the CAM namelist overlay or pinned checkout")
    definition_rows = [ET.tostring(entry, encoding="unicode").rstrip() for entry in entries]

    # CAM's XML::Lite accepts Fortran component names containing '%' in the
    # defaults file. Copy the selected AOD elements without reserializing it.
    defaults = pristine[DEFAULTS].decode()
    overlay_defaults = (OVERLAY / "namelist" / DEFAULTS.name).read_text()
    default_rows = list(re.finditer(r"(?m)^<(aod_[a-z0-9_]+)>[^\n]*?</\1>[ \t]*$", overlay_defaults))
    default_names = {row[1] for row in default_rows}
    if default_names != names - {"aod_obs_path"} or len(default_names) != len(default_rows):
        raise DeploymentError("The CAM AOD defaults do not match their namelist definitions")
    rows = [row[0].rstrip() for row in default_rows]
    definition_close = "</namelist_definition>"
    defaults_close = "</namelist_defaults>"
    if definition_close not in definition or defaults_close not in defaults:
        raise DeploymentError("Missing the closing namelist element in the pinned CAM checkout")
    return {
        DEFINITION: definition.replace(definition_close, "\n".join([*definition_rows, definition_close]), 1).encode(),
        DEFAULTS: defaults.replace(defaults_close, "\n".join([*rows, defaults_close]), 1).encode(),
    }


def prepare_cam_overlay(cam, gnu_patch, env):
    patches = [gnu_patch, *sorted(OVERLAY.glob("*.diff"))]
    git = ["git", "-C", cam]
    numstat = subprocess.check_output([*git, "apply", "--numstat", "-z", *patches], env=env, text=True)
    patched = [Path(record.split("\t", 2)[2]) for record in numstat.split("\0") if record]
    archive = subprocess.check_output([*git, "archive", "HEAD", *patched, DEFINITION, DEFAULTS], env=env)
    pristine, modes = {}, {}
    with tarfile.open(fileobj=BytesIO(archive)) as source:
        for name in dict.fromkeys([*patched, DEFINITION, DEFAULTS]):
            member = source.getmember(name.as_posix())
            with source.extractfile(member) as file:
                pristine[name] = file.read()
            modes[name] = 0o755 if member.mode & 0o111 else 0o644

    with tempfile.TemporaryDirectory(prefix="cesm-cam-overlay-") as directory:
        staging = Path(directory)
        for name in patched:
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(pristine[name])
            path.chmod(modes[name])
        subprocess.run(["git", "apply", "--unidiff-zero", *patches], cwd=staging, env=env,
                       check=True, capture_output=True, text=True)
        desired = {name: (staging / name).read_bytes() for name in patched}
    desired.update(merged_namelists(pristine))
    for path in sorted(OVERLAY.glob("*.F90")):
        name = Path("src/physics/cam") / path.name
        modes[name] = 0o644
        desired[name] = path.read_bytes()

    status = subprocess.check_output([*git, "status", "--porcelain", "--untracked-files=all", "-z"], env=env, text=True)
    for item in filter(None, status.split("\0")):
        if item[:3] not in {" M ", "?? "} or Path(item[3:]) not in desired:
            raise DeploymentError(f"Unexpected change in the dedicated CAM overlay checkout at {cam} ({item})")

    pending = []
    for name, expected in desired.items():
        path = cam / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise DeploymentError(f"Expected a regular CAM overlay file at {path}")
        existing = path.read_bytes() if path.is_file() else None
        if existing not in (pristine.get(name), expected) or (
            existing is not None and (stat.S_IMODE(path.stat().st_mode) & 0o111) != (modes[name] & 0o111)
        ):
            raise DeploymentError(f"Unexpected contents or executable mode in CAM overlay file {path}")
        if existing != expected:
            pending.append(name)

    for name in pending:
        target = cam / name
        with tempfile.NamedTemporaryFile(prefix=".cesm-overlay-", dir=target.parent, delete=False) as file:
            temporary = Path(file.name)
            try:
                file.write(desired[name])
                file.flush()
                temporary.chmod(modes[name])
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
    if pending:
        progress(f"Installed and verified the CAM overlay at {cam} ({len(pending)} files updated)")
    else:
        progress(f"Skipped installing the CAM overlay at {cam} ({len(desired)} files already verified)")


def observation_filename(template, day, second):
    tokens = {"%y": f"{day.year:04d}", "%m": f"{day.month:02d}", "%d": f"{day.day:02d}",
              "%s": f"{second:05d}", "%%": "%"}
    return re.sub(r"%[ymds%]", lambda match: tokens[match[0]], template)


def verify_aod_header(path, header):
    if not all(re.search(pattern, header, re.MULTILINE) for pattern in (
        r"^\s*lat\s*=\s*192\s*;", r"^\s*lon\s*=\s*288\s*;", r"^\s*(?:float|double)\s+time\s*;",
        r"^\s*(?:float|double)\s+(?:aod_weighted_mean|AOD_mean)\(\s*lat\s*,\s*lon\s*\)\s*;",
    )):
        raise DeploymentError(f"Expected an f09 AOD field and scalar time in {path}")


def verify_aod_observations(aod, steps, ncdump, env):
    start = date.fromisoformat(aod["start_date"])
    previous = start - timedelta(days=1)
    if (previous.month, previous.day) == (2, 29):
        previous -= timedelta(days=1)
    seconds_per_window = 86400 // AOD_TIMES_PER_DAY
    end = steps * (86400 // AOD_COUPLING_STEPS_PER_DAY)
    # Each observation is centered halfway through a three-hour window. CAM
    # reads the previous-day window at midnight and the next window ahead.
    last = (end - seconds_per_window // 2) // seconds_per_window + 1
    windows = [(previous, 86400 - seconds_per_window)]
    windows.extend((start, index * seconds_per_window) for index in range(last + 1))
    files = {}
    for day, second in windows:
        path = Path(aod["path"]) / observation_filename(aod["template"], day, second)
        if not path.is_file():
            raise DeploymentError(f"Missing CAM AOD observation window {path}")
        command = [ncdump, "-h", path]
        report_command(command)
        header = subprocess.check_output(command, env=env, text=True, stderr=subprocess.PIPE)
        verify_aod_header(path, header)
        files[str(path)] = path.stat().st_size
    progress(f"Verified {len(files)} f09 AOD observation windows for the tropospheric smoke case")
    return files
