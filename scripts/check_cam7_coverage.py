#!/usr/bin/env python3
"""Report continuous AMI input coverage for the CAM7 VIIRS run."""

import argparse
from datetime import date, datetime, time, timedelta
from fnmatch import fnmatchcase
import os
from pathlib import Path
from stat import S_ISREG
import sys

from cesm3_cam import AOD_TIMES_PER_DAY
from cesm3_inputs import DeploymentError, read_json
from cesm3_output import timestamp
from cesm3_run import (
    AEROSOL_QFED, START_DATE, noleap_neighbor, observation_windows, qfed_filename, run_days,
)
from deploy_cesm3 import parse_args, settings


VIIRS_ARCHIVE = Path("/ASDC_archive/VIIRS/J1")
AUDIT_END_DATE = date(2026, 11, 30)


def readable_file(path):
    try:
        info = path.stat()
        return S_ISREG(info.st_mode) and info.st_size > 0 and os.access(path, os.R_OK)
    except OSError:
        return False


def has_granule(day, algorithm, token):
    directory = VIIRS_ARCHIVE / token / f"{day:%Y/%j}"
    pattern = f"AER{algorithm}_L2_VIIRS_NOAA20.A{day:%Y%j}.*.{token}.*.nc"
    try:
        with os.scandir(directory) as entries:
            return any(fnmatchcase(entry.name, pattern) and readable_file(Path(entry.path))
                       for entry in entries)
    except OSError:
        return False


def qfed_dates(path, year, dataset):
    with dataset(path, "r") as source:
        dates = source["date"][:].tolist()
        seconds = source["datesec"][:].tolist() if "datesec" in source.variables else [0] * len(dates)
    times = []
    for value, second in zip(dates, seconds):
        value, second = int(value), int(second)
        day = date(value // 10000, value // 100 % 100, value % 100)
        if not 0 <= second < 86400 or (day.month, day.day) == (2, 29):
            raise ValueError(f"invalid QFED date or second {value}/{second}")
        if day.year == year:
            times.append(datetime.combine(day, time()) + timedelta(seconds=second))
    if not times or any(a >= b for a, b in zip(times, times[1:])):
        raise ValueError("empty or non-increasing QFED date axis")
    return times


def qfed_days(config, days, dataset):
    year = days[0].year
    directory = Path(config["experiment"]["qfed_dir"])
    species = set(AEROSOL_QFED)
    for receipt in (Path(config["root"]) / "deployments").glob("*/qfed.json"):
        for name, record in read_json(receipt, {}).items():
            if record["source"] == str(directory / qfed_filename(name, year)):
                species.add(name)
    available = set(days)
    for name in sorted(species):
        path = directory / qfed_filename(name, year)
        try:
            times = qfed_dates(path, year, dataset)
        except (OSError, KeyError, ValueError, TypeError) as error:
            print(f"QFED {name} unavailable ({error})")
            available.clear()
            continue
        print(f"QFED {name} from {times[0]} to {times[-1]} UTC")
        dates = {stamp.date() for stamp in times}
        available.intersection_update(
            day for day in days
            if day in dates and noleap_neighbor(day, 1) in dates
            and times[0] <= datetime.combine(day, time())
            and datetime.combine(noleap_neighbor(day, 1), time()) <= times[-1]
        )
    return available


def report_span(label, days, requirements):
    for day in days:
        missing = [name for name, available in requirements.items() if day not in available]
        if missing:
            gap = f"First gap {day} in {', '.join(missing)}"
            if day == days[0]:
                print(f"{label}. {gap}")
            else:
                print(f"{label} through {noleap_neighbor(day, -1)}. {gap}")
            return
    print(f"{label} through {days[-1]}")


def audit(config, dataset):
    start = date.fromisoformat(config["aod"]["start_date"])
    end = date.fromisoformat(config["experiment"]["end_date"])
    days = list(run_days(start, noleap_neighbor(end, 1)))
    windows = observation_windows(config)
    print(f"AMI input inventory at {timestamp()} for {start} through {end}", flush=True)
    qfed = qfed_days(config, days, dataset)
    published, era5 = set(), set()
    for index, day in enumerate(days):
        first = index * AOD_TIMES_PER_DAY
        last = first + AOD_TIMES_PER_DAY
        if all(readable_file(path) for path in windows["VIIRS"][first + 1:last + 1]):
            published.add(day)
        if all(readable_file(path) for path in windows["ERA5"][first:last + 1]):
            era5.add(day)
    report_span("With published VIIRS", days, {"VIIRS": published, "ERA5": era5, "QFED": qfed})

    db = {day for day in days if has_granule(day, "DB", "002")}
    dt = {day for day in days if has_granule(day, "DT", "021")}
    report_span("With more VIIRS gridding", days, {
        "DB002": published | db, "DT021": published | dt, "ERA5": era5, "QFED": qfed,
    })
    print("Month     Days  Published  DB002  DT021  ERA5  QFED")
    for month in sorted({day.replace(day=1) for day in days}):
        month_days = {day for day in days if day.month == month.month}
        counts = [len(month_days & available) for available in (published, db, dt, era5, qfed)]
        print(f"{month:%Y-%m} {len(month_days):6d} {counts[0]:10d}"
              + "".join(f"{count:6d}" for count in counts[1:]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", type=date.fromisoformat, default=date.fromisoformat(START_DATE))
    parser.add_argument("--end-date", type=date.fromisoformat, default=AUDIT_END_DATE)
    args = parser.parse_args(argv)
    try:
        from netCDF4 import Dataset
    except ImportError:
        print("Run with the sarb-aod Python environment to read the QFED date axes.", file=sys.stderr)
        return 1
    options = parse_args(["plan"], experiment=True)
    options.start_date, options.end_date = args.start_date, args.end_date
    try:
        audit(settings(options), Dataset)
    except (DeploymentError, OSError, ValueError) as error:
        print(f"CAM7 coverage check failed ({error})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
