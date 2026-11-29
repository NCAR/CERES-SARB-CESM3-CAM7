#!/usr/bin/env python3
"""Build and verify the pinned CESM3/CAM7 tropospheric AOD case on AMI or K4."""

import argparse
from contextlib import ExitStack, nullcontext
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import platform
import pwd
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

from cesm3_batch import (
    allocation, scheduler_environment, smoke_status, submission_command, valid_job_id,
    verify_mpi, verify_output,
)
from cesm3_cam import (
    AOD_COUPLING_STEPS_PER_DAY, AOD_TIMES_PER_DAY, observation_filename, overlay_assets,
    prepare_cam_overlay, verify_aod_observations,
)
from cesm3_inputs import (
    DeploymentError, atomic_json, digest, locked, read_checksums, read_json,
    stage_stock_inputs, stock_inventory, verify_compute_inputs,
)
from cesm3_output import Tee, deployment_log, progress, report_command, stream_command, timestamp
import cesm3_run as experiment_run


SCRIPTS = Path(__file__).resolve().parent
CONFIG = SCRIPTS.parent / "config" / "cesm"
CESM_URL = "https://github.com/ESCOMP/CESM.git"
CESM_TAG = "cesm3_0_beta08"
CESM_COMMIT = "8ce857e8ba55bf7aeca11d93562e36abd635e5a0"
YAML_CPP_URL = "https://github.com/jbeder/yaml-cpp.git"
YAML_CPP_COMMIT = "65c1c270dbe7eec37b2df2531d7497c4eea79aee"
CAM_PATCH = "cam6_4_161-orion-gnu15.patch"
CAM_POSTIMAGES = {"cime_config/buildlib": "c2686f40", "src/chemistry/mozart/mo_tuvx.F90": "7644277f"}
STOCK_COMPSET = "2000_CAM70%LT_CLM60%SP_CICE%PRES_DOCN%DOM_MOSART_SGLC_SWAV"
STOCK_GRID = "ne3pg3_ne3pg3_mt232"
AOD_COMPSET = "2000_CAM70_CLM60%SP_CICE%PRES_DOCN%DOM_MOSART_SGLC_SWAV"
AOD_GRID = "f09_f09_mg17"
AOD_CAM_OPTIONS = "-phys cam7 -chem ghg_mam4 -nlev 32"
AOD_INITIAL_FILE = "atm/cam/inic/fv/cami-mam3_0000-01-01_0.9x1.25_L32_c141031.nc"
AOD_START_DATE = "2008-07-01"
AOD_TEMPLATE = "MODIS_VIIRS_AOD_3hr_f09.%y%m%d.%s.nc"
AMI_AOD_TEMPLATE = "%y/%m/%d/CER_AOD-3hr-f09_MODIS-Terra-Aqua.%y%m%d.%s.nc"
AOD_FIELDS = ("AODNDG_OBS", "AODNDG_RATIO", "AODNDG_MASK", "AODNDG_FIXED_PRE", "AODNDG_FIXED_POST")
RANKS = 4
STEPS = 6
NAMELISTS = {
    "user_nl_clm": "use_init_interp = .true.\n",
    "user_nl_cam": f"empty_htapes = .true.\nnhtfrq = 1\nmfilt = {STEPS}\nfincl1 = 'PS'\n",
}


def run(command, *, cwd=None, env=None, log=None, capture=False, check=True, heartbeat=None):
    command = [str(arg) for arg in command]
    if capture:
        return subprocess.run(command, cwd=cwd, env=env, text=True, capture_output=True, check=check)
    with (log.open("a", encoding="utf-8", errors="backslashreplace") if log is not None else nullcontext()) as file:
        stream = Tee(sys.stderr, file) if file is not None else sys.stderr
        returncode = stream_command(command, cwd=cwd, env=env, stream=stream, heartbeat=heartbeat)
    result = subprocess.CompletedProcess(command, returncode)
    if result.returncode and check:
        if log is not None:
            raise DeploymentError(f"Command exited {result.returncode}: {shlex.join(command)}\nSee {log}")
        result.check_returncode()
    return result


def output(command, **options):
    return run(command, capture=True, **options).stdout.strip()


def detect_machine(sites, hostname):
    matches = [name for name, site in sites.items() if re.search(site["hostname"], hostname.lower())]
    if len(matches) == 1:
        return matches[0]
    raise DeploymentError(f"Cannot detect AMI or K4 from {hostname}. Specify --machine ami or k4.")


def absolute_path(path):
    resolved = Path(path).expanduser().resolve()
    if not re.fullmatch(r"/[A-Za-z0-9/._+-]+", str(resolved)):
        raise DeploymentError(f"Use an absolute path with shell-safe characters for CIME: {resolved}")
    return resolved


def observation_template(template, product):
    if (not re.fullmatch(r"(?:[A-Za-z0-9/._+-]|%[ymds%])+", template)
            or Path(template).is_absolute() or ".." in Path(template).parts):
        raise DeploymentError(f"Use a relative {product} filename template with CAM's %y, %m, %d and %s placeholders")
    return template


def settings(args):
    username = pwd.getpwuid(os.getuid()).pw_name
    hostname = socket.getfqdn()
    sites = read_json(CONFIG / "sites.json")
    machine = args.machine or detect_machine(sites, hostname)
    site = {**sites[machine], "queue": args.queue or sites[machine]["queue"],
            "walltime": args.walltime or ("24:00:00" if args.experiment else "01:00:00")}
    queue_name = r"[a-zA-Z0-9][a-zA-Z0-9_.-]*"
    queue_pattern = rf"{queue_name}(?:@{queue_name})?" if site["scheduler"] == "gridengine" else queue_name
    if not re.fullmatch(queue_pattern, site["queue"]):
        raise DeploymentError(f"Invalid queue name: {site['queue']}")
    walltime = re.fullmatch(r"(\d{2}):([0-5]\d):([0-5]\d)", site["walltime"])
    if not walltime:
        raise DeploymentError("Walltime must use HH:MM:SS")
    h, m, s = (int(value) for value in walltime.groups())
    seconds = 3600 * h + 60 * m + s
    if seconds == 0 or (site["queue"].split("@", 1)[0] in {"short.q", "K4-debug"} and seconds > 7200):
        raise DeploymentError(f"Walltime is outside the usable range for {site['queue']}")
    root = absolute_path(args.root or site["root"].format(user=username))
    conda = args.conda or os.environ.get("CONDA_EXE") or shutil.which("conda")
    if conda is None:
        conda = next((p for p in (Path.home() / "miniforge3/bin/conda", Path.home() / "miniconda3/bin/conda")
                      if p.is_file()), Path.home() / "miniforge3/bin/conda")
    conda = absolute_path(conda)
    prefixes = conda.parent.parent / "envs"
    source_name = CESM_TAG
    aod = None
    experiment = None
    if not args.stock_smoke:
        default_observations = root / "observations"
        default_template = AOD_TEMPLATE
        start = args.start_date or date.fromisoformat(experiment_run.START_DATE if args.experiment else AOD_START_DATE)
        if args.experiment:
            intended_inputs = experiment_run.AMI_INPUTS
            default_observations = Path("/CERES/sarb") / username / "VIIRS"
            default_template = (experiment_run.AMI_VIIRS_TEMPLATE if args.aod_obs_path is None
                                else experiment_run.VIIRS_TEMPLATE)
            end = args.end_date or date.fromisoformat(experiment_run.END_DATE)
            if end < start or end.year != start.year or (end.month, end.day) == (2, 29) or end == date.max:
                raise DeploymentError("The run dates must span an inclusive interval within one no-leap QFED year")
            era5_path = str(absolute_path(args.era5_dir or intended_inputs / "ERA5_fv09_from_NCL")).rstrip("/") + "/"
            era5_template = observation_template(args.era5_template or experiment_run.ERA5_TEMPLATE, "ERA5")
            if len(era5_template) > 80 or len(era5_path + observation_filename(era5_template, start, 0)) > 256:
                raise DeploymentError("CAM allows 80 characters for the ERA5 template and 256 for the full filename")
            experiment = {"end_date": end.isoformat(), "era5_path": era5_path, "era5_template": era5_template,
                          "qfed_dir": str(absolute_path(args.qfed_dir or intended_inputs / f"emissions/qfed_v2.6/{start.year}"))}
        elif machine == "ami" and args.aod_obs_path is None:
            default_observations = Path("/CERES/sarb") / username / "MODIS"
            default_template = AMI_AOD_TEMPLATE
        template = observation_template(args.aod_obs_template or default_template, "AOD")
        obs_path = str(absolute_path(args.aod_obs_path or default_observations)).rstrip("/") + "/"
        if (start.month, start.day) == (2, 29) or start == date.min:
            raise DeploymentError("The AOD start date and its preceding day must fit the no-leap calendar")
        if len(obs_path + observation_filename(template, start, 0)) > 256:
            raise DeploymentError("The full AOD observation filename must fit in CAM's 256-character path")
        aod = {"path": obs_path, "template": template, "start_date": start.isoformat(),
               "aod_nudge_on": True, "aod_tropo_only": True}
        assets = [CONFIG / "patches" / CAM_PATCH, *overlay_assets()]
        fingerprint = hashlib.sha256("".join(digest(file) for file in assets).encode()).hexdigest()[:12]
        source_name = f"{CESM_TAG}-sarb-{fingerprint}"
    config = {
        "machine": machine, "site": site, "user": username, "hostname": hostname,
        "root": str(root), "conda": str(conda),
        "build_prefix": str(absolute_path(args.build_prefix or prefixes / "cesm3-build")),
        "tools_prefix": str(absolute_path(args.tools_prefix or prefixes / "cesm3-tools")),
        "source": str(absolute_path(args.source or root / "source" / source_name)),
        "yaml_cpp": str(absolute_path(args.yaml_cpp or root / "source/yaml-cpp")),
        "inputdata": str(absolute_path(args.inputdata or root / "inputdata")),
        "build_jobs": args.build_jobs, "ranks": RANKS, "aod": aod,
        "compset": AOD_COMPSET if aod else STOCK_COMPSET, "grid": AOD_GRID if aod else STOCK_GRID,
        "steps": STEPS, "cesm_tag": CESM_TAG, "cesm_commit": CESM_COMMIT,
    }
    if experiment:
        stop = experiment_run.noleap_neighbor(end, 1)
        config.update({"experiment": experiment, "stop_option": "ndays",
                       "steps": sum(1 for _ in experiment_run.run_days(start, stop)), "ranks": args.ranks})
    return config


def tool_environment(config, base=None):
    env = (os.environ if base is None else base).copy()
    # Use the same compiler and library search order in the CIME subprocesses and PBS/SGE.
    clear = {
        "CC", "CXX", "FC", "F77", "F90", "MPICC", "MPIFC", "LDFLAGS", "CPPFLAGS", "CFLAGS",
        "CXXFLAGS", "FFLAGS", "CPATH", "LIBRARY_PATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH",
        "LD_LIBRARY_PATH", "CMAKE_PREFIX_PATH", "CMAKE_TOOLCHAIN_FILE", "PKG_CONFIG_LIBDIR",
        "PKG_CONFIG_PATH", "PYTHONPATH", "PYTHONHOME", "PERL5LIB", "PERL_LOCAL_LIB_ROOT",
        "CESM_SMOKE_MPI_HOST", "CESM_SMOKE_MPI_HOSTFILE",
    }
    active_prefix = env.get("CONDA_PREFIX")
    for name in tuple(env):
        if name in clear or name.startswith(("OMPI_", "PMIX_MCA_", "PRTE_MCA_")):
            del env[name]
    prefix = config["build_prefix"]
    tools = config["tools_prefix"]
    host_paths = [path for path in env.get("PATH", os.defpath).split(os.pathsep)
                  if path and (not active_prefix or not Path(path).is_relative_to(active_prefix))]
    env.update({
        "PATH": os.pathsep.join([f"{tools}/bin", f"{prefix}/bin", *host_paths, os.defpath]),
        "CONDA_PREFIX": prefix,
        "CIME_MODEL": "cesm", "CIME_DRIVER": "nuopc", "SRCROOT": config["source"],
        "NETCDF_PATH": prefix, "NETCDF_C_PATH": prefix, "NETCDF_FORTRAN_PATH": prefix,
        "PNETCDF_PATH": prefix, "ESMFMKFILE": f"{prefix}/lib/esmf.mk",
        "LD_LIBRARY_PATH": f"{prefix}/lib", "PKG_CONFIG_PATH": f"{prefix}/lib/pkgconfig",
        "OMPI_CC": f"{prefix}/bin/gcc", "OMPI_CXX": f"{prefix}/bin/g++", "OMPI_FC": f"{prefix}/bin/gfortran",
        "OMP_STACKSIZE": "256M", "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
    })
    if "directory" in config:
        env["CMAKE_TOOLCHAIN_FILE"] = str(Path(config["directory"]) / "dependencies.cmake")
    return env


def prepare_environment(config, create, log):
    resolved = {}
    for kind in ("build", "tools"):
        prefix = Path(config[f"{kind}_prefix"])
        lockfile = CONFIG / "environments" / f"cesm3-{kind}-linux-64.lock"
        command = [config["conda"], "create", "--verbose", "--yes", "--prefix", prefix, "--file", lockfile]
        installed = (prefix / "conda-meta/history").is_file()
        if not installed:
            if not create:
                raise DeploymentError(f"Conda environment missing at {prefix}. Use --create-env or select a prepared prefix.")
            if prefix.exists() and (not prefix.is_dir() or any(prefix.iterdir())):
                raise DeploymentError(f"The selected Conda prefix is occupied: {prefix}")
            run(command, log=log)
        packages = {}
        for path in (prefix / "conda-meta").glob("*.json"):
            record = read_json(path)
            packages[record["name"]] = [record[key] for key in ("version", "build", "channel")]
        if not packages:
            raise DeploymentError(f"No Conda package inventory at {prefix}")
        if installed:
            report_command(command, skip_reason=f"{kind} environment already installed with {len(packages)} packages")
        else:
            progress(f"Installed {kind} Conda environment at {prefix} with {len(packages)} packages")
        resolved[kind] = packages
    build_packages = resolved["build"]
    for package in ("esmf", "hdf5", "libnetcdf", "netcdf-fortran", "libpnetcdf", "parallelio"):
        if not build_packages.get(package, ["", ""])[1].startswith("mpi_openmpi_"):
            raise DeploymentError(f"The build prefix needs the Open MPI variant of {package}")
    env = tool_environment(config)
    build = Path(config["build_prefix"])
    tools = Path(config["tools_prefix"])
    commands = [build / "bin" / name for name in ("gcc", "g++", "gfortran", "mpicc", "mpicxx", "mpif90",
                                                  "mpiexec", "prte_info", "cmake", "make", "m4", "python",
                                                  "nc-config", "nf-config", "ncdump")]
    commands.append(tools / "bin/perl")
    absent = [str(command) for command in commands if not os.access(command, os.X_OK)]
    if absent or not (build / "lib/esmf.mk").is_file():
        raise DeploymentError(f"CESM toolchain incomplete in {build}: {', '.join(absent) or 'lib/esmf.mk'}")
    if output([build / "bin/nc-config", "--has-parallel4"], env=env) != "yes":
        raise DeploymentError("NetCDF-C is missing parallel HDF5 support")
    run([tools / "bin/perl", "-MXML::LibXML", "-e", "1"], env=env, log=log)
    progress("Verified the GNU/Open MPI toolchain, parallel NetCDF support, and Perl XML tools")
    return resolved


def git(path, *args, env=None, check=True):
    return run(["git", "-C", path, *args], capture=True, env=env, check=check)


def git_head(path, env):
    return git(path, "rev-parse", "HEAD", env=env).stdout.strip()


def git_dirty(path, env):
    dirty = git(path, "status", "--porcelain", "--ignore-submodules=all", "--untracked-files=normal", "-z", env=env)
    return sorted(item for item in dirty.stdout.split("\0") if item)


def git_modules(path, env):
    if not (path / ".gitmodules").is_file():
        return []
    values = git(path, "config", "--null", "--file", ".gitmodules", "--list", env=env).stdout
    modules = {}
    for entry in values.rstrip("\0").split("\0"):
        key, _, value = entry.partition("\n")
        if key.startswith("submodule."):
            component, _, field = key.rpartition(".")
            modules.setdefault(component, {})[field] = value
    return modules.values()


def scan_source(root, env, allow_clean_cam, sarb_overlay=False):
    revisions, missing = {}, []

    def visit(path):
        name = path.relative_to(root).as_posix()
        revisions[name] = git_head(path, env)
        changes = git_dirty(path, env)
        # The SARB installer verifies all CAM edits against its pinned preimages
        # and generated overlay. Other components use the standard checks here.
        if (name != "components/cam" or not sarb_overlay) and (
            changes or (name == "components/cam" and not allow_clean_cam)
        ):
            allowed = sorted(f" M {filename}" for filename in CAM_POSTIMAGES)
            if name != "components/cam" or changes != allowed or not all(
                git(path, "hash-object", filename, env=env).stdout.startswith(blob)
                for filename, blob in CAM_POSTIMAGES.items()
            ):
                raise DeploymentError(f"Unexpected changes in {path}: {changes}")

        for component in git_modules(path, env):
            if "path" not in component:
                continue
            requirement = component.get("fxrequired", "AlwaysRequired").lower()
            if path != root and requirement.startswith("toplevel"):
                continue
            child = path / component["path"]
            if not (child / ".git").exists():
                if "optional" not in requirement:
                    missing.append(str(child.relative_to(root)))
                continue
            pin = component.get("fxtag") or component.get("hash")
            link = git(path, "rev-parse", f"HEAD:{component['path']}", env=env).stdout.strip()
            if pin:
                expected = git(child, "rev-parse", f"{pin}^{{commit}}", env=env).stdout.strip()
                if path == root and link != expected:
                    raise DeploymentError(f"{child} {pin} disagrees with the pinned CESM tree ({link})")
            else:
                expected = link
            visit(child)
            if revisions[child.relative_to(root).as_posix()] != expected:
                raise DeploymentError(f"{child} does not match its pinned revision {pin or expected}")

    if git_head(root, env) != CESM_COMMIT:
        raise DeploymentError(f"Expected {CESM_TAG} at {CESM_COMMIT} in {root}")
    visit(root)
    return revisions, missing


def prepare_source(config, env, log):
    source = Path(config["source"])
    sarb_overlay = bool(config.get("aod"))
    source.parent.mkdir(parents=True, exist_ok=True)
    with locked(source.parent / f".{source.name}.lock"):
        clone = ["git", "clone", "--progress", "--depth", "1", "--branch", CESM_TAG, CESM_URL, source]
        if source.exists():
            report_command(clone, skip_reason="CESM checkout already present")
        else:
            run(clone, env=env, log=log)
        if not (source / ".git").exists():
            raise DeploymentError(f"Expected a dedicated CESM checkout at {source}")
        _, missing = scan_source(source, env, allow_clean_cam=True, sarb_overlay=sarb_overlay)
        update = [source / "bin/git-fleximod", "update"]
        if missing:
            progress(f"Initializing {len(missing)} missing CESM external repositories")
            run(update, cwd=source, env=env, log=log)
            _, missing = scan_source(source, env, allow_clean_cam=True, sarb_overlay=sarb_overlay)
            if missing:
                raise DeploymentError(f"CESM required externals still missing: {', '.join(missing)}")
        else:
            report_command(update, cwd=source, skip_reason="required CESM externals already initialized and pinned")
        cam = source / "components/cam"
        patch = CONFIG / "patches" / CAM_PATCH
        if sarb_overlay:
            prepare_cam_overlay(cam, patch, env)
        else:
            patched = bool(git_dirty(cam, env))
            for options in (["--check"], []):
                command = ["git", "-C", cam, "apply", "--unidiff-zero", *options, patch]
                if patched:
                    report_command(command, skip_reason="CAM compatibility patch already applied and verified")
                else:
                    run(command, env=env, log=log)
        revisions, _ = scan_source(source, env, allow_clean_cam=False, sarb_overlay=sarb_overlay)
        progress(f"Verified CESM {CESM_TAG}, {len(revisions) - 1} external revisions, and the staged CAM sources")

    yaml_cpp = Path(config["yaml_cpp"])
    yaml_cpp.parent.mkdir(parents=True, exist_ok=True)
    with locked(yaml_cpp.parent / f".{yaml_cpp.name}.lock"):
        init = ["git", "init", yaml_cpp]
        if yaml_cpp.exists():
            report_command(init, skip_reason="yaml-cpp checkout already present")
        else:
            run(init, env=env, log=log)
        if not (yaml_cpp / ".git").exists():
            raise DeploymentError(f"Expected a dedicated yaml-cpp checkout at {yaml_cpp}")
        commands = [
            ["git", "-C", yaml_cpp, "fetch", "--progress", "--depth", "1", YAML_CPP_URL, YAML_CPP_COMMIT],
            ["git", "-C", yaml_cpp, "checkout", "--detach", YAML_CPP_COMMIT],
        ]
        existing_head = git(yaml_cpp, "rev-parse", "--verify", "HEAD", env=env, check=False).returncode == 0
        if not existing_head:
            for command in commands:
                run(command, env=env, log=log)
        if git_head(yaml_cpp, env) != YAML_CPP_COMMIT or git_dirty(yaml_cpp, env):
            raise DeploymentError(f"Expected a clean yaml-cpp checkout at {YAML_CPP_COMMIT}: {yaml_cpp}")
        if existing_head:
            for command in commands:
                report_command(command, skip_reason="pinned yaml-cpp checkout already verified")
        progress(f"Verified yaml-cpp {YAML_CPP_COMMIT} at {yaml_cpp}")
    revisions["yaml-cpp"] = YAML_CPP_COMMIT
    return revisions


def deployment_key(config, revisions, packages, checksums):
    files = [*SCRIPTS.glob("*.py"), *CONFIG.glob("*.in"), CONFIG / "mpi_io_probe.c",
             CONFIG / "patches" / CAM_PATCH]
    if config.get("aod"):
        files.extend(overlay_assets())
    # CIME layers any user macros over repo-local macros. Include the files in
    # provenance so a change causes a separate build.
    cime_home = Path.home() / ".cime"
    files += [*cime_home.glob("*.cmake"), *(file for file in cime_home.glob("config*") if file.is_file())]
    provenance = {
        "configuration": {key: value for key, value in config.items() if key != "hostname"},
        "revisions": revisions,
        "packages": packages,
        "checksums": {str(path): value for path, value in checksums.items()},
        "configuration_sha256": {str(path): digest(path) for path in files},
    }
    key = hashlib.sha256(json.dumps(provenance, sort_keys=True).encode()).hexdigest()[:16]
    return key, provenance


def write_configuration(config):
    work = Path(config["directory"])
    machine_dir = work / "machine"
    (machine_dir / "cmake_macros").mkdir(parents=True, exist_ok=True)
    tokens = {
        "MACHINE": f"sarb-{config['machine']}", "DEPLOYMENT": config["directory"],
        "INPUTDATA": config["inputdata"], "BUILD_PREFIX": config["build_prefix"],
        "BUILD_JOBS": config["build_jobs"], "RANKS": config["ranks"],
    }
    for name, destination in [("config_machines.xml", machine_dir / "config_machines.xml"),
                              ("gnu.cmake", machine_dir / "cmake_macros" / f"{tokens['MACHINE']}.cmake")]:
        text = (CONFIG / f"{name}.in").read_text()
        for key, value in tokens.items():
            text = text.replace(f"@{key}@", str(value))
        destination.write_text(text)
    (work / "dependencies.cmake").write_text(
        f'set(FETCHCONTENT_SOURCE_DIR_YAML-CPP "{config["yaml_cpp"]}" CACHE PATH "Pinned yaml-cpp source")\n'
    )
    launcher = work / "mpiexec.sh"
    mpi = shlex.quote(config["build_prefix"] + "/bin/mpiexec")
    launcher.write_text(
        '#!/bin/bash\n'
        'if [[ -n ${CESM_SMOKE_MPI_HOSTFILE:-} ]]; then\n'
        f'    exec {mpi} --hostfile "$CESM_SMOKE_MPI_HOSTFILE" --prtemca plm ssh '
        '--prtemca plm_ssh_disable_qrsh 0 "$@"\n'
        'elif [[ -n ${CESM_SMOKE_MPI_HOST:-} ]]; then\n'
        f'    exec {mpi} --host "$CESM_SMOKE_MPI_HOST" "$@"\n'
        f'fi\nexec {mpi} "$@"\n'
    )
    launcher.chmod(0o755)
    runtime = work / "runtime"
    runtime.mkdir(exist_ok=True)
    for file in ("deploy_cesm3.py", "cesm3_batch.py", "cesm3_cam.py", "cesm3_inputs.py", "cesm3_output.py", "cesm3_run.py"):
        shutil.copy2(SCRIPTS / file, runtime / file)


def case_cmd(config, *command, env, log=None, capture=False, check=True, heartbeat=None):
    return run(command, cwd=Path(config["directory"]) / "case", env=env, log=log, capture=capture,
               check=check, heartbeat=heartbeat)


def case_value(config, name, env):
    return case_cmd(config, "./xmlquery", name, "--value", env=env, capture=True).stdout.strip()


def managed_namelists(config):
    aod = config.get("aod")
    if not aod:
        return NAMELISTS
    if config.get("experiment"):
        return {**NAMELISTS, "user_nl_cam": experiment_run.run_namelist(config, AOD_FIELDS)}
    fields = ", ".join(f"'{name}'" for name in ("PS", *AOD_FIELDS))
    initial = Path(config["inputdata"]) / AOD_INITIAL_FILE
    return {**NAMELISTS, "user_nl_cam": (
        f"ncdata = '{initial}'\n"
        "aod_nudge_on = .true.\naod_tropo_only = .true.\naod_diag_on = .true.\n"
        f"aod_obs_path = '{aod['path']}'\naod_obs_template = '{aod['template']}'\n"
        f"aod_times_per_day = {AOD_TIMES_PER_DAY}\niradsw = -1\n"
        f"empty_htapes = .true.\navgflag_pertape = 'I'\nnhtfrq = 1\nmfilt = {STEPS}\nfincl1 = {fields}\n"
    )}


def prepare_case(config, env, log):
    work = Path(config["directory"])
    case = work / "case"
    configured = work / "case-ready.json"
    source = Path(config["source"])
    aod = config.get("aod")
    experiment = config.get("experiment")
    base_ready = work / "case-base.json" if experiment else configured
    baseline = work / "atm_in.stock"
    atm_in = case / "CaseDocs/atm_in"
    ranks, steps = config["ranks"], config["steps"]
    namelists = managed_namelists(config)
    create = [source / "cime/scripts/create_newcase", "--case", case, "--compset", config["compset"],
              "--res", config["grid"],
              "--machine", f"sarb-{config['machine']}", "--compiler", "gnu", "--mpilib", "openmpi",
              "--extra-machines-dir", work / "machine", "--pecount", ranks,
              "--handle-preexisting-dirs", "u", "--run-unsupported"]
    change = ("./xmlchange", f"EXEROOT={work / 'bld'},RUNDIR={work / 'preview'},"
              f"NTASKS={ranks},NTHRDS=1,STOP_OPTION={config.get('stop_option', 'nsteps')},STOP_N={steps},"
              "RUN_TYPE=startup,CONTINUE_RUN=FALSE,GET_REFCASE=FALSE,REST_OPTION=never,RESUBMIT=0,DOUT_S=FALSE")
    changes = [change]
    if aod:
        changes.append(("./xmlchange", f"RUN_STARTDATE={aod['start_date']},START_TOD=0,CALENDAR=NO_LEAP,"
                        f"ATM_NCPL={AOD_COUPLING_STEPS_PER_DAY},NCPL_BASE_PERIOD=day"))
        if not experiment:
            changes.append(("./xmlchange", f"CAM_CONFIG_OPTS={AOD_CAM_OPTIONS}"))
    setup = ("./case.setup",)
    preview = ("./preview_namelists",)
    if base_ready.is_file():
        reason = "CIME case setup and namelist generation already recorded"
        report_command(create, cwd=work, skip_reason=reason)
        for command in (*changes, setup, preview):
            report_command(command, cwd=case, skip_reason=reason)
    else:
        if case.exists():
            # Preserve evidence from an interrupted case creation.
            preserved = work / f"case-incomplete-{time.time_ns()}"
            case.rename(preserved)
            progress(f"Preserved the incomplete CIME case at {preserved}")
        run(create, cwd=work, env=env, log=log)
        for command in changes:
            case_cmd(config, *command, env=env, log=log)
        case_cmd(config, *setup, env=env, log=log)
        for name, value in namelists.items():
            (case / name).write_text(value)
        case_cmd(config, *preview, env=env, log=log)
        if experiment:
            shutil.copyfile(atm_in, baseline)
            atomic_json(base_ready, {"atm_in_sha256": digest(baseline)})
    if experiment:
        if digest(baseline) != read_json(base_ready)["atm_in_sha256"]:
            raise DeploymentError(f"The saved default CAM namelist changed: {baseline}")
        default_cam = baseline.read_text()
        if experiment_run.namelist_value(default_cam, "cam_physpkg").strip("'\"") != "cam7":
            raise DeploymentError(f"The default case did not select CAM7 physics in {baseline}")
        override, entries = experiment_run.prepare_qfed(config, default_cam, lambda cmd: run(cmd, env=env, log=log))
        namelists["user_nl_cam"] += override
        if configured.is_file():
            report_command(preview, cwd=case, skip_reason="QFED namelist already generated")
        else:
            (case / "user_nl_cam").write_text(namelists["user_nl_cam"])
            case_cmd(config, *preview, env=env, log=log)
        generated_cam = atm_in.read_text()
        if experiment_run.emission_entries(generated_cam) != entries:
            raise DeploymentError(f"Generated CAM surface emissions differ from the verified QFED merge in {atm_in}")
        for name in ("cam_physpkg", "srf_emis_type", "srf_emis_cycle_yr", "ext_frc_specifier", "ext_frc_type"):
            if experiment_run.namelist_value(default_cam, name) != experiment_run.namelist_value(generated_cam, name):
                raise DeploymentError(f"The QFED configuration changed the compset default for {name} in {atm_in}")
        progress(f"Verified the QFED replacements and default CAM forcing in {atm_in}")
        for name, value in (("aod_optics_on", ".false."), ("empty_htapes", ".true.")):
            if experiment_run.namelist_value(generated_cam, name).lower() != value:
                raise DeploymentError(f"Expected {name} = {value} in {atm_in}")
        fields = re.findall(r"'([^']+)'", experiment_run.namelist_value(generated_cam, "fincl1"))
        if fields != ["PS", *AOD_FIELDS, *experiment_run.EXPERIMENT_FIELDS]:
            raise DeploymentError(f"Unexpected test history field list in {atm_in}")
        progress(f"Verified the column AOD history and disabled 3D band writer in {atm_in}")
    for name, value in namelists.items():
        if (case / name).read_text() != value:
            raise DeploymentError(f"Managed namelist changed: {case / name}")
    if aod:
        generated = atm_in.read_text()
        enabled = ("aod_nudge_on", "aod_tropo_only", "nudge_model") if experiment else ("aod_nudge_on", "aod_tropo_only")
        for name in enabled:
            if not re.search(rf"(?im)^\s*{name}\s*=\s*\.true\.\s*$", generated):
                raise DeploymentError(f"Expected {name} = .true. in {atm_in}")
    progress(f"Verified managed namelists in {case}")

    # A list can contain CIME XML variables. Resolve those through the case rather
    # than using shell expansion, which would use unrelated login variables.
    variables = {}

    def resolve(text):
        def variable(match):
            name = match.group(1) or match.group(2)
            if name not in variables:
                variables[name] = case_value(config, name, env)
            return variables[name]
        return re.sub(r"\$\{(\w+)\}|\$(\w+)", variable, text)

    inputs = stock_inventory(case, resolve)
    if not configured.exists():
        atomic_json(configured, {"configured": timestamp()})
    return inputs


def build_activity(directory, started):
    elapsed = int(time.monotonic() - started)
    message = f"CIME build running for {elapsed // 60}m {elapsed % 60:02d}s"
    recent = []
    for file in directory.glob("*.bldlog.*"):
        try:
            info = file.stat()
            recent.append((info.st_mtime, file.name, info.st_size))
        except OSError:
            continue
    if not recent:
        return f"{message}. Waiting for a component log in {directory}"
    updated, filename, size = max(recent)
    age = max(0, int(time.time() - updated))
    return f"{message}. Latest component log {filename}, {size:,} bytes, updated {age}s ago"


BUILD_EXECUTABLES = {"cesm_sha256": "bld/cesm.exe", "probe_sha256": "mpi-io-probe"}
CIME_BUILD_STATE = {"BUILD_COMPLETE", "BUILD_STATUS", "SMP_BUILD", "SMP_VALUE", "NINST_BUILD", "NINST_VALUE"}


def build_settings(work, *, verified=False):
    """Compare compile inputs separately from the date, data paths and submission settings."""
    provenance = read_json(work / "provenance.json")
    if provenance is None:
        return None
    config = provenance["configuration"]
    fields = ("machine", "source", "yaml_cpp", "inputdata", "build_prefix", "tools_prefix",
              "cesm_commit", "compset", "grid", "ranks", "build_jobs")
    assets = {path: sha for path, sha in provenance["configuration_sha256"].items()
              if not (Path(path).parent.name == "scripts" and Path(path).suffix == ".py")}
    case = work / "case"
    xml_root = case / "LockedFiles" if verified else case
    xml_inputs, build_state = {}, {}
    for filename in ("env_build.xml", "env_mach_pes.xml"):
        original = (xml_root / filename).read_text()
        if verified and original != (case / filename).read_text():
            return None
        xml = ET.fromstring(original.replace(str(work), "@DEPLOYMENT@"))
        entries = []
        for entry in xml.iter("entry"):
            if entry.get("id") in CIME_BUILD_STATE:
                build_state[entry.get("id")] = entry.get("value", entry.findtext("value"))
            else:
                entries.append([(node.tag, node.attrib, (node.text or "").strip()) for node in entry.iter()])
        xml_inputs[filename] = entries
    # PIO can change component file types during the build. Only adopt an
    # executable when the new case selects the file types it supported.
    xml_run = ET.parse(case / "env_run.xml")
    pio = [[(node.attrib, (node.text or "").strip()) for node in entry.iter("value")]
           + [entry.attrib] for entry in xml_run.iter("entry") if entry.get("id", "").endswith("PIO_TYPENAME")]
    macros = [work / "dependencies.cmake", *(work / "machine").rglob("*.cmake"),
              *(case / "cmake_macros").rglob("*.cmake")]
    cmake = {str(path.relative_to(work)): path.read_text().replace(str(work), "@DEPLOYMENT@") for path in macros}
    source_mods = {str(path.relative_to(case)): digest(path) for path in (case / "SourceMods").rglob("*")
                   if path.is_file()}
    inputs = (tuple(config[name] for name in fields), bool(config["aod"]), bool(config.get("experiment")),
              provenance["revisions"], provenance["packages"], assets, xml_inputs, pio, cmake, source_mods)
    return inputs, build_state


def compatible_build(work):
    try:
        current = build_settings(work)
    except (OSError, ValueError, KeyError, ET.ParseError) as error:
        progress(f"Could not compare this case for build reuse ({error})")
        return None
    if current is None:
        return None
    for receipt in sorted(work.parent.glob("*/build.json")):
        donor = receipt.parent
        if donor == work:
            continue
        try:
            saved = build_settings(donor, verified=True)
            if saved is None or saved[0] != current[0] or str(saved[1].get("BUILD_COMPLETE")).upper() != "TRUE":
                continue
            if str(donor) in (donor / "cesm.ldd.txt").read_text():
                continue
            verify_build({"directory": donor})
        except (DeploymentError, OSError, ValueError, KeyError, ET.ParseError):
            continue
        return donor, saved[1], read_json(receipt)
    return None


def copy_verified_build(work, donor, receipt):
    with tempfile.TemporaryDirectory(dir=work) as directory:
        temporary = Path(directory)
        for key, relative in BUILD_EXECUTABLES.items():
            copied = temporary / Path(relative).name
            shutil.copy2(donor / relative, copied)
            if digest(copied) != receipt[key]:
                raise DeploymentError(f"Verified build changed while copying {donor / relative}")
        for relative in BUILD_EXECUTABLES.values():
            destination = work / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            (temporary / destination.name).replace(destination)


def build_case(config, env, log):
    work = Path(config["directory"])
    case = work / "case"
    prefix = Path(config["build_prefix"])
    receipt = work / "build.json"
    executable = work / "bld/cesm.exe"
    probe = work / "mpi-io-probe"
    compile_probe = [prefix / "bin/mpicc", "-Wall", "-Wextra", CONFIG / "mpi_io_probe.c", "-o", probe,
                     "-I" + str(prefix / "include"), "-L" + str(prefix / "lib"),
                     "-Wl,-rpath," + str(prefix / "lib"), "-lnetcdf"]
    compile_case = ("./case.build",)
    check_links = ["ldd", executable]
    if receipt.is_file():
        verify_build(config)
        reason = "CESM and MPI probe executables match their verified build receipt"
        report_command(compile_probe, skip_reason=reason)
        report_command(compile_case, cwd=case, skip_reason=reason)
        report_command(check_links, skip_reason=reason)
        return

    reused = compatible_build(work)
    build_record = {}
    if reused:
        donor, state, original = reused
        copy_verified_build(work, donor, original)
        reason = f"compatible verified build at {donor}"
        report_command(compile_probe, skip_reason=reason)
        report_command(compile_case, cwd=case, skip_reason=reason)
        build_record["reused_from"] = str(donor)
    else:
        progress(f"Preparing the CAM7 build in {work / 'bld'} (build log {log})")
        run(compile_probe, env=env, log=log)
        if case_value(config, "BUILD_COMPLETE", env) == "TRUE":
            report_command(compile_case, cwd=case, skip_reason="CIME already marks the build complete")
        else:
            started = time.monotonic()
            case_cmd(config, *compile_case, env=env, log=log,
                     heartbeat=lambda: build_activity(work / "bld", started))
        status = (case / "CaseStatus").read_text()
        if not os.access(executable, os.X_OK) or "case.build success" not in status:
            raise DeploymentError(f"CIME did not record a successful build of {executable}")
    report_command(check_links)
    links = run(check_links, env=env, capture=True)
    (work / "cesm.ldd.txt").write_text(links.stdout + links.stderr)
    if "not found" in links.stdout + links.stderr:
        raise DeploymentError(f"Unresolved runtime libraries in {work / 'cesm.ldd.txt'}")
    for line in links.stdout.splitlines():
        resolved = re.search(r"^\s*(lib(?:mpi|netcdf|netcdff|hdf5|pnetcdf|gfortran|stdc\+\+)[^\s]*)\s+=>\s+(\S+)", line)
        if resolved and not Path(resolved.group(2)).resolve().is_relative_to(prefix):
            raise DeploymentError(f"{resolved.group(1)} is linked outside {prefix}: {resolved.group(2)}")
    if reused:
        # Mirror the pinned CIME post-build state and lock this case's XML.
        settings = ",".join(f"{name}={value}" for name, value in sorted(state.items()) if value is not None)
        case_cmd(config, "./xmlchange", settings, env=env, log=log)
        shutil.copy2(case / "env_build.xml", case / "LockedFiles/env_build.xml")
    build_record["built"] = timestamp()
    build_record.update({key: digest(work / path) for key, path in BUILD_EXECUTABLES.items()})
    atomic_json(receipt, build_record)
    progress(f"Verified {executable}, the MPI probe, and runtime library links")


def verify_build(config):
    work = Path(config["directory"])
    receipt = read_json(work / "build.json", {})
    for key, relative in BUILD_EXECUTABLES.items():
        path = work / relative
        if not os.access(path, os.X_OK) or receipt.get(key) != digest(path):
            raise DeploymentError(f"Missing or changed verified executable: {path}")


def prepare(args, config, build):
    root = Path(config["root"])
    root.mkdir(parents=True, exist_ok=True)
    log = root / "prepare.log"
    windows = experiment_run.require_run_inputs(config) if config.get("experiment") else None
    progress(f"CESM input data cache at {config['inputdata']}")
    packages = prepare_environment(config, args.create_env, log)
    revisions = prepare_source(config, tool_environment(config), log)
    checksums = read_checksums(args.checksums)
    key, provenance = deployment_key(config, revisions, packages, checksums)
    config.update({"key": key, "directory": str(root / "deployments" / key)})
    work = Path(config["directory"])
    work.mkdir(parents=True, exist_ok=True)
    record = work / "deployment.json"
    if not record.is_file():
        write_configuration(config)
        atomic_json(work / "provenance.json", provenance)
        atomic_json(record, config)
        progress(f"Wrote deployment configuration at {work}")
    else:
        progress(f"Reusing deployment configuration at {work}")
    log = work / "build.log"
    env = tool_environment(config)
    cache = Path(config["inputdata"])
    if not args.check_inputs_only:
        cache.mkdir(parents=True, exist_ok=True)
    paths = prepare_case(config, env, log)
    ncdump = Path(config["build_prefix"]) / "bin/ncdump"
    observations = experiment_run.verify_run_observations(config, windows, ncdump, env) if windows else {}
    files = stage_stock_inputs(paths, cache, Path(config["source"]), checksums, ncdump, env, not args.check_inputs_only,
                               prefer_direct_gdex=config["site"].get("prefer_direct_gdex", False))
    # The generated inventory itself is independent of individual job attempts.
    # A running job uses its own snapshot, so refreshing this file is safe.
    atomic_json(work / "inputs.json", {**files, **observations})
    check_inputs = ("./check_input_data",)
    inputs_ready = work / "cime-inputs-ready.json"
    if (work / "attempts").exists() or (config.get("experiment") and inputs_ready.is_file()):
        report_command(check_inputs, cwd=work / "case",
                       skip_reason="CIME inputs already checked and staged inputs passed verification")
    else:
        case_cmd(config, *check_inputs, env=env, log=log)
        if config.get("experiment"):
            atomic_json(inputs_ready, {"verified": timestamp()})
    if build:
        build_case(config, env, log)
    atomic_json(root / current_deployment_file(config), {"deployment": key})
    progress(f"Deployment {key} at {work}")


def current_deployment_file(config):
    kind = "run-current" if config.get("experiment") else "current"
    return f"{config['machine']}-{kind}.json"


def latest_attempt(config):
    directory = Path(config["directory"]) / "attempts"
    attempts = sorted(attempt for attempt in directory.glob("[0-9][0-9][0-9]")
                      if (attempt / "submission.json").is_file())
    return attempts[-1] if attempts else None


def status(config):
    attempt = latest_attempt(config)
    if attempt is None:
        return {"state": "built" if (Path(config["directory"]) / "build.json").is_file() else "prepared",
                "deployment": config["key"]}
    return smoke_status(config["site"], attempt, config["user"], scheduler_environment(config["site"]))


def submit(config, retry):
    work = Path(config["directory"])
    verify_build(config)
    prior = latest_attempt(config)
    if prior is not None:
        current = status(config)
        if not (retry and current["state"] == "failed"):
            kind = "CAM7 run" if config.get("experiment") else "smoke"
            reason = f"{kind} attempt {prior.name} already recorded with state {current['state']}"
            command = read_json(prior / "submission.json", {}).get("command")
            if command:
                report_command(command, cwd=prior, skip_reason=reason)
            else:
                progress(f"Skipped qsub ({reason})")
            return current
    number = int(prior.name) + 1 if prior else 1
    if number > 999:
        raise DeploymentError("No attempt numbers remain for this deployment")
    files = read_json(work / "inputs.json")
    if not isinstance(files, dict):
        raise DeploymentError(f"Missing verified input inventory at {work / 'inputs.json'}")
    if config.get("aod") and not config.get("experiment"):
        ncdump = Path(config["build_prefix"]) / "bin/ncdump"
        files.update(verify_aod_observations(config["aod"], config["steps"], ncdump, tool_environment(config)))
    attempt = work / "attempts" / f"{number:03d}"
    attempt.mkdir(parents=True, exist_ok=True)
    job_name = f"c7{config['key'][:10]}{number:03d}"
    atomic_json(attempt / "inputs.json", files)
    task = [Path(config["build_prefix"]) / "bin/python", work / "runtime/deploy_cesm3.py", "_worker", attempt]
    (attempt / "job.sh").write_text('#!/bin/bash\nset -e\nexec >> ' + shlex.quote(str(attempt / "worker.log"))
                                    + ' 2>&1\nexec ' + shlex.join(map(str, task)) + '\n')
    env = scheduler_environment(config["site"])
    command = submission_command(config["site"], attempt, job_name, config["ranks"])
    if shutil.which(command[0], path=env.get("PATH")) is None:
        raise DeploymentError(f"{command[0]} is unavailable for {config['machine']}")
    submission = {"job_name": job_name, "command": command, "started": timestamp()}
    path = attempt / "submission.json"
    # Write the job identity before talking to the scheduler. A retry after an
    # interrupted qsub reconciles the saved identity rather than queuing twice.
    atomic_json(path, submission)
    report_command(command, cwd=attempt)
    result = run(command, cwd=attempt, env=env, capture=True, check=False)
    diagnostics = result.stdout + result.stderr
    (attempt / "qsub.log").write_text(diagnostics)
    if diagnostics:
        progress(diagnostics.rstrip("\n"))
    ids = [line.strip() for line in result.stdout.splitlines() if valid_job_id(config["site"], line.strip())]
    if len(ids) == 1:
        submission["job_id"] = ids[0]
        atomic_json(path, submission)
    else:
        print(f"qsub returned {result.returncode}; inspect {attempt / 'qsub.log'}", file=sys.stderr)
    return status(config)


def worker(attempt):
    work = attempt.parent.parent
    config = read_json(work / "deployment.json")
    env = tool_environment(config, scheduler_environment(config["site"]))
    job_id, hosts = allocation(config["site"], env, config["ranks"])
    receipt = attempt / "worker.json"
    result = {"job_id": job_id, "state": "running", "started": timestamp(), "allocated_hosts": dict(hosts)}
    atomic_json(receipt, result)
    try:
        verify_build(config)
        files = read_json(attempt / "inputs.json")
        verify_compute_inputs(files)
        progress(f"Verified the built executables and {len(files)} inputs in the batch allocation")
        run_dir = attempt / "run"
        run_dir.mkdir()
        result["mpi_hosts"] = verify_mpi(config["site"], config, run_dir, env, hosts)
        case_cmd(config, "./xmlchange", f"RUNDIR={run_dir}", env=env)
        offset = len((work / "case/CaseStatus").read_text())
        case_cmd(config, "./case.submit", "--no-batch", env=env)
        aod_fields = AOD_FIELDS if config.get("aod") else ()
        experiment = config.get("experiment")
        if experiment:
            aod_fields += experiment_run.EXPERIMENT_FIELDS
        qfed = read_json(work / "qfed.json", {}) if experiment else {}
        result["history"] = verify_output(work / "case", run_dir, Path(config["build_prefix"]) / "bin/ncdump", env,
                                          offset, aod_fields=aod_fields,
                                          era5_path=experiment["era5_path"] if experiment else None,
                                          qfed_files=tuple(record["staged"] for record in qfed.values()))
        result["state"] = "passed"
        progress(f"Verified {'CAM7' if experiment else 'smoke'} run and {len(result['history'])} CAM history files in {run_dir}")
    except (DeploymentError, OSError, subprocess.CalledProcessError) as error:
        result.update({"state": "failed", "error": str(error)})
        raise
    finally:
        result["finished"] = timestamp()
        atomic_json(receipt, result)


def parse_args(argv, *, experiment=False):
    description = "Configure, build, and submit the CAM7 VIIRS, ERA5, and QFED run on AMI." if experiment else __doc__
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("action", choices=("plan", "prepare", "build", "submit", "status"))
    parser.set_defaults(experiment=experiment, stock_smoke=False)
    if experiment:
        parser.add_argument("--machine", choices=("ami",), default="ami", help="AMI Grid Engine site")
        parser.add_argument("--end-date", type=date.fromisoformat, help=f"Inclusive last day (default {experiment_run.END_DATE})")
        parser.add_argument("--era5-dir", type=Path, help="Root directory for f09/L32 ERA5 analyses")
        parser.add_argument("--era5-template", help="Relative CAM ERA5 analysis filename template")
        parser.add_argument("--qfed-dir", type=Path, help="Directory of f09 QFED surface emissions for the run year")
        parser.add_argument("--ranks", type=int, default=48, help="AMI MPI slots (default 48)")
        parser.add_argument("--aod-obs-path", "--viirs-dir", type=Path, help="Root directory for f09 VIIRS AOD observations")
    else:
        parser.add_argument("--machine", choices=("ami", "k4"), help="Override hostname detection")
        parser.add_argument("--stock-smoke", action="store_true", help="Select the stock CAM7 ne3pg3 smoke case")
        parser.add_argument("--aod-obs-path", type=Path, help="Root directory for f09 MODIS or VIIRS observations")
    parser.add_argument("--aod-obs-template", help="Relative CAM AOD observation filename template")
    start = experiment_run.START_DATE if experiment else AOD_START_DATE
    parser.add_argument("--start-date", type=date.fromisoformat, help=f"Start date (YYYY-MM-DD, default {start})")
    parser.add_argument("--root", type=Path, help="Deployment and output directory")
    parser.add_argument("--inputdata", type=Path, help="Persistent CESM DIN_LOC_ROOT directory")
    parser.add_argument("--source", type=Path, help="Dedicated beta08 CESM checkout")
    parser.add_argument("--yaml-cpp", type=Path, help="Dedicated checkout of the yaml-cpp revision used by TUV-x")
    parser.add_argument("--conda", type=Path, help="Conda executable for --create-env")
    parser.add_argument("--build-prefix", type=Path, help="Conda GNU/Open MPI prefix")
    parser.add_argument("--tools-prefix", type=Path, help="Conda Perl/XML prefix")
    parser.add_argument("--create-env", action="store_true", help="Create missing environments from the Linux locks")
    parser.add_argument("--build-jobs", type=int, default=2, help="CIME GMAKE_J (default: 2)")
    parser.add_argument("--check-inputs-only", action="store_true", help="Require inputs to be staged already")
    parser.add_argument("--checksums", type=Path, help="SHA-256 list with paths relative to DIN_LOC_ROOT")
    parser.add_argument("--queue", help="Override the machine's default queue")
    walltime = "24:00:00" if experiment else "01:00:00"
    parser.add_argument("--walltime", help=f"Job walltime (default {walltime})")
    parser.add_argument("--deployment", help="Inspect or retry a saved deployment key")
    parser.add_argument("--retry", action="store_true", help="Submit a fresh attempt after a failed job")
    parser.add_argument("--wait", action="store_true", help="Poll a submitted job to completion")
    args = parser.parse_args(argv)
    if args.build_jobs < 1:
        parser.error("--build-jobs must be positive")
    if experiment and args.ranks < 1:
        parser.error("--ranks must be positive")
    if args.stock_smoke and (args.aod_obs_path or args.aod_obs_template or args.start_date):
        parser.error("AOD observation and start-date options require the f09 AOD case")
    if args.deployment and (not re.fullmatch(r"[0-9a-f]{16}", args.deployment)
                            or (args.action != "status" and not (args.action == "submit" and args.retry))):
        parser.error("--deployment expects a 16-digit deployment key and status or submit --retry")
    if args.retry and args.action != "submit":
        parser.error("--retry requires submit")
    if args.wait and args.action not in ("status", "submit"):
        parser.error("--wait requires submit or status")
    return args


def execute(argv, logs, *, experiment=False):
    if len(argv) == 2 and argv[0] == "_worker":
        attempt = Path(argv[1])
        logs.enter_context(deployment_log(attempt, "worker"))
        worker(attempt)
        return 0
    args = parse_args(argv, experiment=experiment)
    config = settings(args)
    root = Path(config["root"])
    if args.action == "plan":
        print(json.dumps(config, indent=2, sort_keys=True))
        return 0
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise DeploymentError("Deployment requires Linux x86-64 on the target cluster")
    if args.action != "status":
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise DeploymentError(f"No deployment root at {root}")
    logs.enter_context(deployment_log(root, f"run-{args.action}" if experiment else args.action))
    progress(f"{timestamp()} {args.action} on {config['machine'].upper()} at {root}")
    progress(f"Acquiring deployment lock at {root / '.deploy.lock'}")
    with locked(root / ".deploy.lock"):
        if args.action == "status" or args.deployment:
            current = read_json(root / current_deployment_file(config), {})
            key = args.deployment or current.get("deployment")
            if not key:
                raise DeploymentError(f"No recorded {config['machine']} deployment under {root}")
            saved = read_json(root / "deployments" / key / "deployment.json")
            if saved is None:
                raise DeploymentError(f"Unknown deployment {key} under {root}")
            if args.action == "submit":
                if saved["machine"] != config["machine"] or bool(saved.get("experiment")) != experiment:
                    raise DeploymentError(f"Deployment {key} belongs to a different run or machine")
                overrides = {name: config["site"][name] for name in ("queue", "walltime")
                             if getattr(args, name) is not None}
                saved["site"].update(overrides)
                result = submit(saved, retry=True)
                atomic_json(root / current_deployment_file(saved), {"deployment": key})
            else:
                result = status(saved)
            config = saved
        else:
            prepare(args, config, build=args.action != "prepare")
            result = (submit(config, args.retry) if args.action == "submit" else
                      {"state": "built" if args.action == "build" else "prepared", "deployment": config["key"]})
    print(json.dumps(result, indent=2, sort_keys=True), flush=True)
    if args.wait and result["state"] in {"active", "scheduler-unconfirmed"}:
        progress(f"Waiting for job {result['job_id']} (worker output at {Path(result['attempt']) / 'worker.log'})")
    while args.wait and result["state"] in {"active", "scheduler-unconfirmed"}:
        time.sleep(15)
        with locked(root / ".deploy.lock"):
            updated = status(config)
        if updated != result:
            print(json.dumps(updated, indent=2, sort_keys=True), flush=True)
        result = updated
    if result["state"] in {"model-passed", "submission-unconfirmed", "scheduler-unconfirmed"}:
        return 2
    return int(result["state"] == "failed")


def main(argv, *, experiment=False):
    with ExitStack() as logs:
        try:
            return execute(argv, logs, experiment=experiment)
        except (DeploymentError, OSError, ValueError, subprocess.CalledProcessError) as error:
            if isinstance(error, subprocess.CalledProcessError) and error.stderr:
                progress(error.stderr.strip())
            progress(f"CESM3 deployment: {error}")
            return 1
        except KeyboardInterrupt:
            progress("CESM3 deployment interrupted")
            return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
