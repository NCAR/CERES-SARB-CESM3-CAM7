#!/usr/bin/env python3
"""Compare CAM7 550 nm history with the VIIRS target used at each nudging step."""

import argparse
import csv
from datetime import timedelta
import os
from pathlib import Path
import pwd
import re
import sys
import time

import numpy as np
from netCDF4 import Dataset, num2date

from cesm3_inputs import DeploymentError, file_stamp, read_json
from cesm3_output import progress, timestamp
from deploy_cesm3 import CONFIG, current_deployment_file, latest_attempt


FIXED = ("AODNDG_FIXED_PRE", "AODNDG_FIXED_POST")
COLUMNS = (
    "time_utc", "matched_cells", "matched_area_pct", "viirs_mean",
    "pre_mean", "post_mean", "pre_bias", "post_bias", "pre_rmse", "post_rmse",
    "aodvisdn_cells", "aodvisdn_bias", "aodvisdn_rmse", "max_fixed_aod_change",
)


def samples_at(variable, index):
    dimensions = variable.dimensions
    if len(dimensions) != 3 or set(dimensions) != {"time", "lat", "lon"}:
        raise ValueError(f"{variable.name} has unexpected dimensions {dimensions}")
    selector = tuple(index if dim == "time" else slice(None) for dim in dimensions)
    values = np.ma.asarray(variable[selector], dtype=float).filled(np.nan)
    horizontal = tuple(dim for dim in dimensions if dim != "time")
    return values if horizontal == ("lat", "lon") else values.T


def area_weights(history):
    latitude = np.ma.asarray(history["lat"][:], dtype=float).filled(np.nan)
    if latitude.ndim != 1 or latitude.size < 2 or not np.isfinite(latitude).all():
        raise ValueError("Expected a finite one-dimensional CAM latitude grid")
    if "gw" in history.variables:
        weights = np.ma.asarray(history["gw"][:], dtype=float).filled(np.nan)
    else:
        descending = latitude[0] > latitude[-1]
        poles = (90.0, -90.0) if descending else (-90.0, 90.0)
        edges = np.r_[poles[0], (latitude[1:] + latitude[:-1]) / 2, poles[1]]
        weights = np.abs(np.diff(np.sin(np.deg2rad(edges))))
    if (weights.shape != latitude.shape or not np.isfinite(weights).all()
            or np.any(weights < 0) or weights.sum() <= 0):
        raise ValueError("Invalid CAM latitude area weights")
    return np.broadcast_to(weights[:, None], (latitude.size, len(history.dimensions["lon"])))


def errors(model, obs, weights):
    delta = model - obs
    return np.average(delta, weights=weights), np.sqrt(np.average(delta ** 2, weights=weights))


def observation_at(history, index):
    mask = samples_at(history["AODNDG_MASK"], index)
    obs = samples_at(history["AODNDG_OBS"], index)
    if not np.isin(mask, (0.0, 1.0)).all():
        return None
    matched = mask == 1
    eligible = obs[matched]
    if not np.isfinite(eligible).all() or np.any(eligible < 0):
        return None
    return matched, obs


def compare(history, index, weights, observation):
    before = samples_at(history["AODNDG_MODEL_PRE"], index)
    after = samples_at(history["AODNDG_MODEL_POST"], index)
    if not np.isfinite(before).all() or not np.isfinite(after).all():
        return None
    matched, obs = observation
    paired = weights[matched]
    matched_area = paired.sum()
    row = {"matched_cells": int(matched.sum()), "matched_area_pct": 100 * matched_area / weights.sum()}
    if matched_area > 0:
        target = obs[matched]
        row["viirs_mean"] = np.average(target, weights=paired)
        for name, model in (("pre", before[matched]), ("post", after[matched])):
            row[f"{name}_mean"] = np.average(model, weights=paired)
            row[f"{name}_bias"], row[f"{name}_rmse"] = errors(model, target, paired)
    if "AODVISdn" in history.variables:
        visible = samples_at(history["AODVISdn"], index)
        valid = matched & np.isfinite(visible) & (visible >= 0)
        row["aodvisdn_cells"] = int(valid.sum())
        if weights[valid].sum() > 0:
            row["aodvisdn_bias"], row["aodvisdn_rmse"] = errors(visible[valid], obs[valid], weights[valid])
    if all(name in history.variables for name in FIXED):
        fixed_before, fixed_after = [samples_at(history[name], index) for name in FIXED]
        if not np.isfinite(fixed_before).all() or not np.isfinite(fixed_after).all():
            return None
        row["max_fixed_aod_change"] = np.max(np.abs(fixed_after - fixed_before))
    return row


def read_samples(path, seen, daily=None):
    with Dataset(path, "r") as history:
        weights = area_weights(history)
        if daily is not None:
            from cam7_aod_daily import grid_regions, summarize_window
            latitude = np.ma.asarray(history["lat"][:], dtype=float).filled(np.nan)
            longitude = np.ma.asarray(history["lon"][:], dtype=float).filled(np.nan)
            grid = grid_regions(latitude, longitude, daily.regions)
        clock = history["time"]
        rows, pending = [], len(clock) == 0
        for index, value in enumerate(clock[:]):
            record = (path, index)
            if record in seen:
                continue
            if np.ma.is_masked(value) or not np.isfinite(value):
                pending = True
                continue
            observation = observation_at(history, index)
            if observation is None:
                pending = True
                continue
            stamp = num2date(value, clock.units, calendar=getattr(clock, "calendar", "standard"))
            stamp = (stamp + timedelta(microseconds=500000)).replace(microsecond=0)
            if daily is None:
                row = compare(history, index, weights, observation)
                if row is None:
                    pending = True
                    continue
                row["time_utc"] = stamp.strftime("%Y-%m-%dT%H:%M:%SZ")
                rows.append((record, row))
            else:
                visible = samples_at(history["AODVISdn"], index)
                if not np.isfinite(visible).any():
                    pending = True
                    continue
                rows.append((record, summarize_window(stamp, weights, *observation, visible, grid)))
        return rows, pending


def monitor(attempt, watch, interval, daily=None):
    run_dir = attempt / "run"
    submission = read_json(attempt / "submission.json", {})
    progress(f"CAM7 job {submission.get('job_id', 'pending')} AOD history at {run_dir}")
    if daily is None:
        writer = csv.DictWriter(sys.stdout, fieldnames=COLUMNS)
        writer.writeheader()
        sys.stdout.flush()
    seen, scanned = set(), {}
    while True:
        emitted, pending = 0, []
        for path in sorted(run_dir.glob("*.cam.h0i.*.nc")):
            try:
                stamp = file_stamp(path.stat())
                if scanned.get(path) == stamp:
                    continue
                rows, incomplete = read_samples(path, seen, daily)
                if stamp != file_stamp(path.stat()):
                    pending.append(f"{path.name} is changing")
                    continue
            except (AttributeError, KeyError, OSError, RuntimeError, ValueError) as error:
                pending.append(f"{path.name} ({error})")
                continue
            if incomplete:
                pending.append(f"{path.name} has incomplete AOD records")
            else:
                scanned[path] = stamp
            for record, row in rows:
                if daily is None:
                    writer.writerow({key: f"{value:.8g}" if isinstance(value, float) else value
                                     for key, value in row.items()})
                else:
                    daily.add(row)
                seen.add(record)
                emitted += 1
        displayed = emitted
        partial_days = False
        if daily is not None:
            previous = len(daily.reported)
            daily.show_new()
            displayed = len(daily.reported) - previous
            partial_days = not daily.reported or len(daily.days) != len(daily.reported)
        sys.stdout.flush()
        worker = read_json(attempt / "worker.json", {})
        state = worker.get("state", "awaiting worker")
        if not displayed or pending or state in {"passed", "failed"}:
            detail = f". Pending history {pending[0]}" if pending else ""
            count = (f"{len(seen)} AOD samples reported" if daily is None else
                     f"{len(daily.reported)} complete days from {len(seen)} three-hour samples")
            progress(f"{timestamp()} Worker {state}. {count}{detail}")
        if not watch or state in {"passed", "failed"}:
            return int(state == "failed" or (state == "passed" and (not seen or pending or partial_days)))
        time.sleep(interval)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deployment", help="Saved deployment key (default: current AMI CAM7 run)")
    parser.add_argument("--attempt", type=int, help="Attempt number (default: latest submitted attempt)")
    parser.add_argument("--root", type=Path, help="AMI deployment root")
    parser.add_argument("--watch", action="store_true", help="Report new records until the worker finishes")
    parser.add_argument("--interval", type=int, default=30, help="Watch interval in seconds (default: 30)")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--csv", action="store_true", help="Print the detailed three-hour CSV")
    output.add_argument("--series", action="store_true", help="Print daily means without the maps")
    parser.add_argument("--region", action="append", default=[],
                        help="Region for the daily series. Repeat or use 'all' for the DAVINCI regions.")
    args = parser.parse_args(argv)
    if args.interval < 1 or (args.attempt is not None and not 1 <= args.attempt <= 999):
        parser.error("Use a positive interval and an attempt between 1 and 999.")
    if args.csv and args.region:
        parser.error("--region applies to the daily report.")
    try:
        daily = None
        if not args.csv:
            from cam7_aod_daily import DailyReport, region_names
            daily = DailyReport(region_names(args.region), maps=not args.series)
        user = pwd.getpwuid(os.getuid()).pw_name
        site = read_json(CONFIG / "sites.json")["ami"]
        root = args.root or Path(site["root"].format(user=user))
        pointer = current_deployment_file({"machine": "ami", "experiment": True})
        key = args.deployment or read_json(root / pointer, {}).get("deployment", "")
        if not re.fullmatch(r"[0-9a-f]{16}", key):
            raise DeploymentError(f"Expected a saved CAM7 deployment key under {root}")
        work = root / "deployments" / key
        attempt = (work / "attempts" / f"{args.attempt:03d}" if args.attempt is not None
                   else latest_attempt({"directory": work}))
        if attempt is None or not (attempt / "submission.json").is_file():
            raise DeploymentError(f"No submitted CAM7 attempt under {work}")
        return monitor(attempt, args.watch, args.interval, daily)
    except (DeploymentError, ImportError, OSError, ValueError, KeyError) as error:
        progress(f"CAM7 AOD monitor: {error}")
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
