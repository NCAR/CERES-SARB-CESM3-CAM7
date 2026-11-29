"""Submit and verify a CESM smoke job under PBS or Grid Engine."""

from collections import Counter
import gzip
import os
from pathlib import Path
import re
import subprocess
import xml.etree.ElementTree as ET

from cesm3_inputs import DeploymentError, atomic_json, read_json
from cesm3_output import report_command


def scheduler_environment(site):
    if "settings" not in site:
        return os.environ.copy()
    settings = site["settings"]
    command = 'source "$1" >/dev/null && env -0'
    result = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", command, "bash", settings],
                            capture_output=True, text=True)
    if result.returncode:
        raise DeploymentError(f"Unable to initialize Grid Engine from {settings}: {result.stderr.strip()}")
    return dict(item.split("=", 1) for item in result.stdout.split("\0") if item)


def submission_command(site, attempt, job_name, ranks):
    output = str(attempt / "scheduler.log")
    command = ["qsub", "-q", site["queue"], "-N", job_name, "-S", "/bin/bash", "-o", output]
    if site["scheduler"] == "pbs":
        resources = f"select=1:ncpus={ranks}:mpiprocs={ranks}:ompthreads=1:mem={site['memory']}"
        command += ["-j", "oe", "-m", "n", "-l", resources, "-l", f"walltime={site['walltime']}"]
    else:
        command += ["-terse", "-j", "y", "-m", "n", "-pe", site["parallel_environment"], str(ranks),
                    "-l", f"h_rt={site['walltime']}"]
    return command + [str(attempt / "job.sh")]


def valid_job_id(site, job_id):
    pattern = r"\d+(?:\.[a-zA-Z0-9][a-zA-Z0-9_.-]*)?" if site["scheduler"] == "pbs" else r"\d+"
    return isinstance(job_id, str) and re.fullmatch(pattern, job_id) is not None


def active_job_ids(site, job_name, user, env):
    if site["scheduler"] == "pbs":
        result = subprocess.run(["qselect", "-u", user, "-N", job_name],
                                capture_output=True, text=True, env=env)
        if result.returncode:
            return None
        return [line.strip() for line in result.stdout.splitlines() if valid_job_id(site, line.strip())]
    result = subprocess.run(["qstat", "-xml", "-u", user], capture_output=True, text=True, env=env)
    if result.returncode:
        return None
    try:
        job_info = ET.fromstring(result.stdout)
    except ET.ParseError as error:
        raise DeploymentError(f"Grid Engine qstat returned malformed XML: {error}") from error
    return [
        job.findtext("JB_job_number") for job in job_info.iter("job_list")
        if job.findtext("JB_name") == job_name and valid_job_id(site, job.findtext("JB_job_number"))
    ]


def scheduler_outcome(site, job_id, job_name, user, env):
    if site["scheduler"] == "pbs":
        result = subprocess.run(["qstat", "-fx", job_id], capture_output=True, text=True, env=env)
        if result.returncode:
            return "unavailable", None
        fields = dict(re.findall(r"^[ \t]*(\w+)[ \t]+=[ \t]+([^\r\n]+)", result.stdout, re.MULTILINE))
        if fields.get("Job_Name") != job_name or fields.get("Job_Owner", "").split("@", 1)[0] != user:
            raise DeploymentError(f"PBS job {job_id} does not belong to {user}/{job_name}")
        if fields.get("job_state") in {"F", "X"}:
            return "finished", int(fields["Exit_status"]) if "Exit_status" in fields else None
        return "active", None
    active = active_job_ids(site, job_name, user, env)
    if active is not None and job_id in active:
        return "active", None
    result = subprocess.run(["qacct", "-j", job_id, "-o", user], capture_output=True, text=True, env=env)
    if result.returncode:
        return "unavailable", None
    rows = (line.strip().split(maxsplit=1) for line in result.stdout.splitlines())
    fields = dict(row for row in rows if len(row) == 2)
    if not fields.get("jobname") or not fields.get("owner"):
        return "unavailable", None
    if fields.get("jobname") != job_name or fields.get("owner") != user:
        raise DeploymentError(f"Grid Engine job {job_id} does not belong to {user}/{job_name}")
    if "failed" in fields and "exit_status" in fields:
        code = int(fields["failed"].split()[0]) or int(fields["exit_status"])
        return "finished", code
    return "unavailable", None


def smoke_status(site, attempt, user, env):
    submission_path = attempt / "submission.json"
    submission = read_json(submission_path)
    result = read_json(attempt / "worker.json", {})
    job_name = submission["job_name"]
    job_id = submission.get("job_id")
    if job_id is None:
        job_id = result.get("job_id")
        if not valid_job_id(site, job_id):
            matches = active_job_ids(site, job_name, user, env) or []
            if len(matches) > 1:
                raise DeploymentError(f"Multiple jobs with name {job_name}: {', '.join(matches)}")
            job_id = matches[0] if matches else None
        if job_id is not None:
            submission["job_id"] = job_id
            atomic_json(submission_path, submission)
    if job_id is None:
        diagnostics = attempt / "qsub.log"
        if (site["scheduler"] == "gridengine" and diagnostics.is_file()
                and re.search(r"(?m)^Job was rejected because\b", diagnostics.read_text(errors="replace"))):
            return {"state": "failed", "scheduler": "rejected", "job_name": job_name, "attempt": str(attempt)}
        return {"state": "submission-unconfirmed", "job_name": job_name, "attempt": str(attempt)}
    state, code = scheduler_outcome(site, job_id, job_name, user, env)
    verified = result.get("state") == "passed" and result.get("job_id") == job_id
    if state == "active":
        status = "active"
    elif state == "finished":
        status = "passed" if code == 0 and verified else "failed"
    elif verified:
        status = "model-passed"
    elif result.get("state") == "failed" and result.get("job_id") == job_id:
        status = "failed"
    else:
        status = "scheduler-unconfirmed"
    return {"state": status, "scheduler": state, "scheduler_exit": code, "job_id": job_id,
            "attempt": str(attempt), "worker": result}


def allocation(site, env, ranks):
    hostfile_var = "PBS_NODEFILE" if site["scheduler"] == "pbs" else "PE_HOSTFILE"
    job_id = env.get("PBS_JOBID" if site["scheduler"] == "pbs" else "JOB_ID")
    if not valid_job_id(site, job_id) or not env.get(hostfile_var):
        raise DeploymentError(f"A {site['scheduler']} allocation and {hostfile_var} are required")

    hosts = Counter()
    for line in Path(env[hostfile_var]).read_text().splitlines():
        if not line.strip():
            continue
        fields = line.split()
        slots = 1 if site["scheduler"] == "pbs" else int(fields[1])
        if slots < 1 or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", fields[0]):
            raise DeploymentError(f"Invalid allocated host or slot count: {line}")
        hosts[fields[0]] += slots
    if sum(hosts.values()) != ranks:
        raise DeploymentError(f"Expected {ranks} allocated slots, got {dict(hosts)}")
    return job_id, hosts


def short_hostname(name):
    return name.split(".", 1)[0].lower()


def configure_mpi(site, build_prefix, run_dir, env, hosts):
    info = subprocess.run([build_prefix / "bin/prte_info", "--all"], capture_output=True,
                          text=True, check=True, env=env).stdout
    engine = site["scheduler"] == "gridengine"
    component = "gridengine" if engine else "tm"
    native_allocation = re.search(rf"\bras:\s+{component}\b", info)
    if native_allocation and (engine or re.search(r"\bplm:\s+tm\b", info)):
        return
    if len(hosts) == 1:
        env["CESM_SMOKE_MPI_HOST"] = f"localhost:{sum(hosts.values())}"
        return
    if engine and env.get("SGE_ROOT") and env.get("ARC"):
        # PRRTE's ssh PLM also supports Grid Engine's qrsh job launcher. Supply
        # the slot counts ourselves when its Grid Engine RAS is unavailable.
        qrsh = Path(env["SGE_ROOT"]) / "bin" / env["ARC"] / "qrsh"
        if os.access(qrsh, os.X_OK) and "plm_ssh_disable_qrsh" in info:
            hostfile = run_dir / "mpi.hostfile"
            hostfile.write_text("".join(f"{host} slots={slots} max_slots={slots}\n" for host, slots in hosts.items()))
            env["CESM_SMOKE_MPI_HOSTFILE"] = str(hostfile)
            return
    raise DeploymentError(f"Open MPI needs scheduler-aware {component} launch support for {dict(hosts)}")


def verify_mpi(site, deployment, run_dir, env, hosts):
    configure_mpi(site, Path(deployment["build_prefix"]), run_dir, env, hosts)
    work = Path(deployment["directory"])
    probe_output = run_dir / "mpi-io-probe.nc"
    command = [work / "mpiexec.sh", "-n", str(sum(hosts.values())), work / "mpi-io-probe", probe_output]
    report_command(command)
    result = subprocess.run(command, capture_output=True, text=True, env=env)
    print(result.stdout, end="", flush=True)
    print(result.stderr, end="", flush=True)
    if result.returncode:
        raise DeploymentError(f"MPI/parallel NetCDF probe failed with exit code {result.returncode}")
    actual = Counter(short_hostname(host) for host in re.findall(r"^rank=\d+ host=(\S+)$", result.stdout, re.M))
    allocated = Counter()
    for host, slots in hosts.items():
        allocated[short_hostname(host)] += slots
    if actual != allocated:
        raise DeploymentError(f"MPI rank placement {dict(actual)} differs from allocation {dict(hosts)}")
    return dict(actual)


def log_contains(path, marker):
    opener = gzip.open if path.suffix == ".gz" else Path.open
    pattern = re.compile(marker)
    with opener(path, "rt", errors="replace") as log:
        return any(pattern.search(line) for line in log)


def verify_output(case, run_dir, ncdump, env, status_offset, *, aod_fields=(), era5_path=None, qfed_files=()):
    status = (case / "CaseStatus").read_text()[status_offset:]
    if "case.run success" not in status:
        raise DeploymentError("CIME did not record a successful case.run for this attempt")
    for pattern, marker in [("atm.log.*", "END OF MODEL RUN"), ("med.log.*", "SUCCESSFUL TERMINATION OF CMEPS")]:
        if not any(log_contains(path, marker) for path in run_dir.glob(pattern)):
            raise DeploymentError(f"Missing {marker} in {run_dir / pattern}")
    if aod_fields:
        for marker in (r"AODNUDGE:\s*troposphere only=\s*T\b", r"AODNUDGE:\s*reading\s+"):
            if not any(log_contains(path, marker) for path in run_dir.glob("atm.log.*")):
                raise DeploymentError(f"Missing tropospheric AOD activation or observation reads in {run_dir}")
    if era5_path:
        cam_logs = tuple(run_dir.glob("atm.log.*"))
        markers = [rf"PIO_OPEN:\s*file=\s*{re.escape(era5_path)}",
                   r"AODNUDGE hit-rate.*nudged_frac=\s*(?:[1-9]\d*\.\d+|0\.\d*[1-9]\d*)\b"]
        markers += [rf"srf_emissions_inti.*{re.escape(path)}" for path in qfed_files]
        for marker in markers:
            if not any(log_contains(path, marker) for path in cam_logs):
                raise DeploymentError(f"Missing CAM run evidence matching {marker} in {run_dir}")
    history = sorted(path for tape in ("h0", "h0i") for path in run_dir.glob(f"*.cam.{tape}.*.nc"))
    if not history:
        raise DeploymentError(f"No CAM history files found in {run_dir}")
    for path in history:
        command = [ncdump, "-h", path]
        report_command(command)
        header = subprocess.run(command, capture_output=True, text=True, check=True, env=env).stdout
        for name in ("PS", *aod_fields):
            if not re.search(rf"\b(?:float|double)\s+{name}\(\s*time\s*,", header):
                raise DeploymentError(f"CAM history is missing the expected {name}(time, ...) field in {path}")
    return [str(path) for path in history]
