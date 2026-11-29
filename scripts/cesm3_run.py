"""Configure the VIIRS, ERA5, and QFED inputs for the CAM7 run."""

import ctypes as ct
from datetime import date, datetime, time, timedelta
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from cesm3_cam import AOD_COUPLING_STEPS_PER_DAY, AOD_TIMES_PER_DAY, observation_filename, verify_aod_header
from cesm3_inputs import DeploymentError, atomic_json, file_stamp, read_json
from cesm3_output import progress, report_command


START_DATE = "2026-06-01"
END_DATE = "2026-06-30"
AMI_INPUTS = Path("/CERES/sarb/aviudezm")
VIIRS_TEMPLATE = "%y/%m/%d/MODIS_VIIRS_AOD_3hr_f09.%y%m%d.%s.nc"
AMI_VIIRS_TEMPLATE = "%y/%m/%d/CER_AOD-3hr-f09_VIIRS-NOAA20.%y%m%d.%s.nc"
ERA5_TEMPLATE = "%y/%m/ERA5_fv09.cam7.i.%y-%m-%d-%s.nc"
ERA5_LEVELS = 32  # F2000dev in the pinned CAM checkout
EXPERIMENT_FIELDS = (
    "AODVIS", "AODVISdn", "AODUV", "AODUVdn", "AODNIR", "AODNIRdn", "AODABS", "AODABSdn",
    "AODNDG_MODEL_PRE", "AODNDG_MODEL_POST",
)
WINDOW_SECONDS = 86400 // AOD_TIMES_PER_DAY
AEROSOL_QFED = {"pom_a4", "SO2", "so4_a1"}


def noleap_neighbor(day, delta):
    day += timedelta(days=delta)
    if (day.month, day.day) == (2, 29):
        day += timedelta(days=delta)
    return day


def run_days(start, stop):
    while start < stop:
        yield start
        start = noleap_neighbor(start, 1)


def run_namelist(config, aod_fields):
    aod = config["aod"]
    experiment = config["experiment"]
    start = date.fromisoformat(aod["start_date"])
    end = date.fromisoformat(experiment["end_date"])
    stop = noleap_neighbor(end, 1)
    fields = ", ".join(f"'{name}'" for name in ("PS", *aod_fields, *EXPERIMENT_FIELDS))
    return (
        "aod_nudge_on = .true.\naod_tropo_only = .true.\naod_diag_on = .true.\n"
        "aod_optics_on = .false.\n"
        f"aod_obs_path = '{aod['path']}'\naod_obs_template = '{aod['template']}'\n"
        f"aod_times_per_day = {AOD_TIMES_PER_DAY}\n"
        f"aod_beg_ymd = {start:%Y%m%d}\naod_end_ymd = {end:%Y%m%d}\n"
        "nudge_model = .true.\nnudge_force_opt = 0\nnudge_timescale_opt = 1\n"
        f"nudge_path = '{experiment['era5_path']}'\n"
        f"nudge_file_template = '{experiment['era5_template']}'\n"
        f"nudge_times_per_day = {AOD_TIMES_PER_DAY}\nmodel_times_per_day = {AOD_COUPLING_STEPS_PER_DAY}\n"
        f"nudge_beg_year = {start.year}\nnudge_beg_month = {start.month}\nnudge_beg_day = {start.day}\n"
        f"nudge_end_year = {stop.year}\nnudge_end_month = {stop.month}\nnudge_end_day = {stop.day}\n"
        "nudge_ucoef = 0.25\nnudge_vcoef = 0.25\nnudge_tcoef = 0.25\nnudge_qcoef = 0.25\n"
        "nudge_uprof = 1\nnudge_vprof = 1\nnudge_tprof = 1\nnudge_qprof = 1\n"
        "empty_htapes = .true.\navgflag_pertape = 'I'\nnhtfrq = -3\nmfilt = 8\n"
        f"fincl1 = {fields}\n"
    )


def namelist_value(text, name):
    pattern = rf"(?ims)^[ \t]*{name}[ \t]*=[ \t]*(.*?)(?=^[ \t]*(?:\w+(?:\(\d+\))?[ \t]*=|[/&])|\Z)"
    match = re.search(pattern, text)
    return match[1].strip() if match else ""


def emission_entries(text):
    value = namelist_value(text, "srf_emis_specifier")
    entries = re.findall(r"""['"]([^'"]+)['"]""", value)
    if not entries or any("->" not in entry for entry in entries):
        raise DeploymentError("The generated CAM namelist is missing its surface emissions list")
    return entries


def qfed_filename(species, year):
    return f"qfed.emis_{species}_0.9x1.25_mol_{year}.nc"


def merge_qfed_entries(entries, directory, year, staged_dir):
    """Match the stock surface fire entries by their source species."""
    merged, selected, preserved = [], {}, []
    for entry in entries:
        target, _, rhs = entry.partition("->")
        multiplier, star, filename = rhs.strip().rpartition("*")
        fire = re.match(r"emissions-cmip6_(.+)_bb_surface_", Path(filename).name)
        if not fire:
            merged.append(entry)
            continue
        species = fire[1]
        source = directory / qfed_filename(species, year)
        if not source.is_file() and species not in AEROSOL_QFED:
            preserved.append(species)
            merged.append(entry)
            continue
        destination = staged_dir / source.name
        selected[species] = (source, destination)
        merged.append(f"{target.strip()} -> {multiplier}{star}{destination}")
    if missing := AEROSOL_QFED - selected.keys():
        raise DeploymentError(f"Stock surface fire sources do not match QFED species {', '.join(sorted(missing))}")
    return merged, selected, sorted(set(preserved))


def prepare_qfed(config, baseline, run_command):
    experiment = config["experiment"]
    start = date.fromisoformat(config["aod"]["start_date"])
    stop = noleap_neighbor(date.fromisoformat(experiment["end_date"]), 1)
    if namelist_value(baseline, "srf_emis_type").strip("'\"").upper() != "CYCLICAL":
        raise DeploymentError("Expected cyclical surface emissions in the default F2000dev namelist")
    cycle_year = int(namelist_value(baseline, "srf_emis_cycle_yr"))
    if cycle_year <= 0:
        raise DeploymentError("Expected a positive surface emissions cycle year in the F2000dev namelist")
    work = Path(config["directory"])
    path = work / "qfed.json"
    staged_dir = work / "qfed"
    directory = Path(experiment["qfed_dir"])
    entries, selected, preserved = merge_qfed_entries(emission_entries(baseline), directory, start.year, staged_dir)
    for source, _ in selected.values():
        if not source.is_file():
            raise DeploymentError(f"Missing QFED surface fire input {source}")
    records = read_json(path, {})
    if (work / "case-ready.json").is_file() and records.keys() != selected.keys():
        raise DeploymentError(f"QFED species for the configured case changed in {directory}")
    staged_dir.mkdir(exist_ok=True)
    prefix = Path(config["build_prefix"])
    for species, (source, destination) in sorted(selected.items()):
        command = [prefix / "bin/python", Path(__file__).resolve(), "_stage_qfed", prefix / "lib/libnetcdf.so",
                   source, destination, start.isoformat(), stop.isoformat(), str(cycle_year)]
        source_stat = file_stamp(source.stat())
        record = records.get(species)
        if record and record["source_stat"] != source_stat:
            raise DeploymentError(f"QFED source for this deployment changed since staging: {source}")
        if record and destination.is_file() and record["staged_stat"] == file_stamp(destination.stat()):
            report_command(command, skip_reason="QFED file already staged and verified")
        else:
            run_command(command)
            if source_stat != file_stamp(source.stat()):
                raise DeploymentError(f"QFED source changed during staging: {source}")
            records[species] = {"source": str(source), "source_stat": source_stat,
                                "staged": str(destination), "staged_stat": file_stamp(destination.stat())}
            atomic_json(path, records)
    progress(f"Verified QFED surface fire inputs for {', '.join(sorted(selected))}")
    if preserved:
        progress(f"Using default fire inputs without matching QFED files for {', '.join(preserved)}")
    values = ",\n  ".join(f"'{entry}'" for entry in entries)
    return f"srf_emis_specifier = {values}\n", entries


def observation_windows(config):
    aod, experiment = config["aod"], config["experiment"]
    start = date.fromisoformat(aod["start_date"])
    stop = noleap_neighbor(date.fromisoformat(experiment["end_date"]), 1)
    windows = [(day, second) for day in run_days(start, stop) for second in range(0, 86400, WINDOW_SECONDS)]
    windows.append((stop, 0))
    viirs = [(noleap_neighbor(start, -1), 86400 - WINDOW_SECONDS), *windows]
    return {
        "VIIRS": [Path(aod["path"]) / observation_filename(aod["template"], day, second) for day, second in viirs],
        "ERA5": [Path(experiment["era5_path"]) / observation_filename(experiment["era5_template"], day, second)
                 for day, second in windows],
    }


def verify_era5_header(path, header):
    for axis, length in (("lat", 192), ("lon", 288), ("lev", ERA5_LEVELS)):
        if not re.search(rf"(?m)^[ \t]*{axis}\s*=\s*{length}\s*;", header):
            raise DeploymentError(f"Expected ERA5 f09/L{ERA5_LEVELS} {axis} dimension in {path}")
    for field in ("U", "V", "T", "Q", "PS"):
        match = re.search(rf"(?m)^\s*(?:float|double)\s+{field}\(([^)]+)\)\s*;", header)
        dimensions = {"lat", "lon"} if field == "PS" else {"lev", "lat", "lon"}
        if match is None or {axis.strip() for axis in match[1].split(",")} - {"time"} != dimensions:
            raise DeploymentError(f"Expected ERA5 {field} on the f09 CAM grid in {path}")


def require_run_inputs(config):
    year = date.fromisoformat(config["aod"]["start_date"]).year
    for species in sorted(AEROSOL_QFED):
        path = Path(config["experiment"]["qfed_dir"]) / qfed_filename(species, year)
        if not path.is_file():
            raise DeploymentError(f"Missing QFED surface fire input {path}")
    windows = observation_windows(config)
    for product, paths in windows.items():
        if len(set(paths)) != len(paths):
            raise DeploymentError(f"The {product} filename template must distinguish all three-hour windows")
        # CAM can use the adjacent in-run snapshot when an exterior AOD window is absent.
        required = paths[1:-1] if product == "VIIRS" else paths
        missing = [path for path in required if not path.is_file()]
        if missing:
            examples = "\n".join(map(str, missing[:8]))
            raise DeploymentError(
                f"{len(missing)} of {len(required)} required {product} windows are missing or inaccessible\n{examples}"
            )
    return windows


def verify_run_observations(config, windows, ncdump, env):
    path = Path(config["directory"]) / "observations.json"
    receipts = read_json(path, {})
    verified = {}
    for product, check_header in (("VIIRS", verify_aod_header), ("ERA5", verify_era5_header)):
        paths = windows[product]
        optional = {paths[0], paths[-1]} if product == "VIIRS" else set()
        count = 0
        for file in paths:
            command = [ncdump, "-h", file]
            if file in optional and not file.exists():
                report_command(command, skip_reason="optional VIIRS boundary window absent, CAM can use adjacent retrievals")
                continue
            stamp = file_stamp(file.stat())
            if receipts.get(str(file)) == stamp:
                report_command(command, skip_reason=f"{product} header already verified")
            else:
                report_command(command)
                check_header(file, subprocess.check_output(command, env=env, text=True, stderr=subprocess.PIPE))
            verified[str(file)] = stamp
            count += 1
        progress(f"Verified {count} {product} windows for the CAM7 run")
    atomic_json(path, verified)
    return {name: stamp[2] for name, stamp in verified.items()}


def stage_qfed(library, source, destination, start, stop, cycle_year):
    """Copy a QFED file and rebase the CAM date axis to the stock emissions cycle."""
    lib = ct.CDLL(str(library))
    lib.nc_strerror.restype = ct.c_char_p

    def nc(function, *args):
        status = getattr(lib, "nc_" + function)(*args)
        if status:
            raise DeploymentError(f"{source}: {function}: {lib.nc_strerror(status).decode()}")

    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".qfed-") as directory:
        copy = Path(directory) / destination.name
        shutil.copyfile(source, copy)
        dataset = ct.c_int()
        nc("open", os.fsencode(copy), 1, ct.byref(dataset))  # NC_WRITE
        try:
            def dimension(name):
                axis, length = ct.c_int(), ct.c_size_t()
                nc("inq_dimid", dataset, name, ct.byref(axis))
                nc("inq_dimlen", dataset, axis, ct.byref(length))
                return axis.value, length.value

            time_dim, length = dimension(b"time")
            lat_dim, nlat = dimension(b"lat")
            lon_dim, nlon = dimension(b"lon")
            if (nlat, nlon) != (192, 288):
                raise DeploymentError(f"{source}: expected an f09 QFED emissions grid")
            count = ct.c_int()
            nc("inq_nvars", dataset, ct.byref(count))
            sectors = 0
            for variable in range(count.value):
                rank = ct.c_int()
                nc("inq_varndims", dataset, variable, ct.byref(rank))
                if rank.value == 3:
                    axes = (ct.c_int * 3)()
                    nc("inq_vardimid", dataset, variable, axes)
                    if set(axes) != {time_dim, lat_dim, lon_dim}:
                        raise DeploymentError(f"{source}: QFED surface flux must use time, lat, and lon")
                    sectors += 1
            if not sectors:
                raise DeploymentError(f"{source}: no QFED surface flux variables")
            axis_values = ct.c_int * length

            def read_axis(name, optional=False):
                variable, shape, axis = ct.c_int(), ct.c_int(), ct.c_int()
                status = lib.nc_inq_varid(dataset, name, ct.byref(variable))
                if status == -49 and optional:  # NC_ENOTVAR
                    return None, axis_values()
                if status:
                    raise DeploymentError(f"{source}: cannot read QFED {name.decode()} axis")
                nc("inq_varndims", dataset, variable, ct.byref(shape))
                if shape.value != 1:
                    raise DeploymentError(f"{source}: QFED {name.decode()} must be a one-dimensional time axis")
                nc("inq_vardimid", dataset, variable, ct.byref(axis))
                if axis.value != time_dim:
                    raise DeploymentError(f"{source}: QFED {name.decode()} must use the time dimension")
                values = axis_values()
                nc("get_var_int", dataset, variable, values)
                return variable, values

            date_id, dates = read_axis(b"date")
            _, seconds = read_axis(b"datesec", optional=True)
            times = []
            for value, second in zip(dates, seconds):
                day = date(value // 10000, value // 100 % 100, value % 100)
                if not 0 <= second < 86400 or (day.month, day.day) == (2, 29):
                    raise DeploymentError(f"{source}: invalid QFED no-leap date or time {value}/{second}")
                if day.year == start.year:
                    times.append(datetime.combine(day, time()) + timedelta(seconds=second))
            if (not times or times[0] > datetime.combine(start, time())
                    or times[-1] < datetime.combine(stop, time())
                    or any(a >= b for a, b in zip(times, times[1:]))):
                raise DeploymentError(f"{source}: QFED dates do not bracket the run from {start} through {stop} 00 UTC")
            # CAM indexes 'date' and 'datesec'. Keep the original CF 'time' and values.
            offset = (cycle_year - start.year) * 10000
            nc("put_var_int", dataset, date_id, axis_values(*(value + offset for value in dates)))
            nc("redef", dataset)
            nc("put_att_text", dataset, -1, b"input_method", ct.c_size_t(8), b"CYCLICAL")  # NC_GLOBAL
            nc("enddef", dataset)
        finally:
            nc("close", dataset)
        copy.replace(destination)
    progress(f"Staged {destination.name} with its verified QFED dates mapped to cycle year {cycle_year}")


if __name__ == "__main__":
    if len(sys.argv) != 8 or sys.argv[1] != "_stage_qfed":
        sys.exit("Use run_cam7.py to configure a CAM7 run")
    _, _, lib, source, target, start, stop, cycle = sys.argv
    try:
        stage_qfed(Path(lib), Path(source), Path(target), date.fromisoformat(start), date.fromisoformat(stop), int(cycle))
    except (DeploymentError, OSError, ValueError) as error:
        sys.exit(str(error))
