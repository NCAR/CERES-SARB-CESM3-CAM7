from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import cesm3_batch as batch
import cesm3_cam as cam
import cesm3_inputs as inputs
from cesm3_output import Tee, stream_command
import deploy_cesm3 as deploy


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.sites = inputs.read_json(deploy.CONFIG / "sites.json")

    def test_default_case_enables_f09_tropospheric_aod(self):
        args = ["plan", "--machine", "ami", "--root", str(self.root)]
        default = deploy.settings(deploy.parse_args(args))
        stock = deploy.settings(deploy.parse_args([*args, "--stock-smoke"]))
        self.assertEqual(default["grid"], "f09_f09_mg17")
        self.assertEqual(default["aod"]["start_date"], "2008-07-01")
        names = deploy.managed_namelists(default)["user_nl_cam"]
        self.assertIn("aod_nudge_on = .true.\naod_tropo_only = .true.", names)
        self.assertIn("CER_AOD-3hr-f09_MODIS-Terra-Aqua", names)
        self.assertIn(deploy.AOD_INITIAL_FILE, names)
        self.assertEqual(stock["grid"], "ne3pg3_ne3pg3_mt232")
        self.assertNotIn("aod_nudge_on", deploy.managed_namelists(stock)["user_nl_cam"])
        self.assertNotEqual(default["source"], stock["source"])
        self.assertEqual(default["inputdata"], stock["inputdata"])

    def test_quiet_subprocess_reports_live_progress_to_terminal_and_log(self):
        transcript = self.root / "transcript.log"
        child = self.root / "quiet_build.py"
        child.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "import time\n"
            "for _ in range(200):\n"
            "    if 'still compiling' in Path(sys.argv[1]).read_text():\n"
            "        break\n"
            "    time.sleep(0.01)\n"
            "else:\n"
            "    raise SystemExit('no live heartbeat')\n"
            "print('finished')\n"
        )
        console = StringIO()
        with transcript.open("w") as log:
            result = stream_command([sys.executable, child, transcript], stream=Tee(console, log),
                                    heartbeat=lambda: "still compiling", interval=0.02)
        self.assertEqual(result, 0)
        self.assertIn("still compiling", console.getvalue())
        self.assertIn("finished", console.getvalue())
        self.assertEqual(console.getvalue(), transcript.read_text())

    def test_verifies_both_aod_schemas_and_bounding_windows(self):
        template = "%y/%m/%d/CER_AOD-3hr-f09_VIIRS-NOAA20.%y%m%d.%s.nc"
        args = ["plan", "--machine", "ami", "--aod-obs-path", str(self.root),
                "--aod-obs-template", template, "--start-date", "2020-03-01"]
        config = deploy.settings(deploy.parse_args(args))
        relative_paths = ["2020/02/28/CER_AOD-3hr-f09_VIIRS-NOAA20.20200228.75600.nc",
                          "2020/03/01/CER_AOD-3hr-f09_VIIRS-NOAA20.20200301.00000.nc",
                          "2020/03/01/CER_AOD-3hr-f09_VIIRS-NOAA20.20200301.10800.nc"]
        for relative in relative_paths:
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"observation")
        for field in ("AOD_mean", "aod_weighted_mean"):
            with self.subTest(field=field):
                header = f"dimensions:\n lat = 192 ;\n lon = 288 ;\nvariables:\n double time ;\n float {field}(lat, lon) ;\n"
                with patch.object(cam.subprocess, "check_output", return_value=header), redirect_stderr(StringIO()):
                    files = cam.verify_aod_observations(config["aod"], config["steps"], "ncdump", {})
                self.assertEqual(list(files), [str(self.root / name) for name in relative_paths])

    def test_aod_history_requires_tropo_activation_and_observation_reads(self):
        (self.root / "CaseStatus").write_text("case.run success\n")
        atm = self.root / "atm.log.1"
        atm.write_text(" AODNUDGE:     troposphere only= T\n AODNUDGE: reading /obs.nc\nEND OF MODEL RUN\n")
        (self.root / "med.log.1").write_text("SUCCESSFUL TERMINATION OF CMEPS\n")
        history = self.root / "case.cam.h0i.2008-07-01-01800.nc"
        history.touch()
        fields = ("AODNDG_MASK", "AODNDG_FIXED_PRE", "AODNDG_FIXED_POST")
        header = "\n".join(f"float {field}(time, lat, lon) ;" for field in ("PS", *fields))
        with patch.object(batch.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, header, "")):
            self.assertEqual(batch.verify_output(self.root, self.root, "ncdump", {}, 0, aod_fields=fields), [str(history)])
            atm.write_text(" AODNUDGE:     troposphere only= T\nEND OF MODEL RUN\n")
            with self.assertRaisesRegex(inputs.DeploymentError, "observation reads"):
                batch.verify_output(self.root, self.root, "ncdump", {}, 0, aod_fields=fields)

    def test_build_mirrors_live_subprocess_output_and_failures(self):
        child = self.root / "build_step.py"
        child.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "import time\n"
            "print('child stdout')\n"
            "print('child stderr', file=sys.stderr)\n"
            "for _ in range(200):\n"
            "    if 'child stdout\\nchild stderr\\n' in Path(sys.argv[1]).read_text():\n"
            "        break\n"
            "    time.sleep(0.01)\n"
            "else:\n"
            "    raise SystemExit('output was not mirrored while the process was running')\n"
            "raise SystemExit(int(sys.argv[2]))\n"
        )
        phase_log = self.root / "prepare.log"
        logs = set()

        def prepare(args, config, build):
            log, = set((self.root / "logs").glob("build-*.log")) - logs
            deploy.run([sys.executable, child, log, "7" if args.create_env else "0"], log=phase_log)
            config["key"] = "example"

        argv = ["build", "--machine", "ami", "--root", str(self.root)]
        with patch.object(deploy.platform, "system", return_value="Linux"), \
             patch.object(deploy.platform, "machine", return_value="x86_64"), \
             patch.object(deploy, "prepare", side_effect=prepare):
            for args, expected_status in ((argv, 0), ([*argv, "--create-env"], 1)):
                with self.subTest(expected_status=expected_status):
                    stdout, stderr = StringIO(), StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr):
                        self.assertEqual(deploy.main(args), expected_status)
                    log, = set((self.root / "logs").glob("build-*.log")) - logs
                    logs.add(log)
                    self.assertRegex(log.name, r"^build-\d{8}T\d{6}\.\d{6}Z-.+\.log$")
                    self.assertIn(str(log), stderr.getvalue())
                    text = log.read_text()
                    self.assertEqual(text, stderr.getvalue() + stdout.getvalue())
                    self.assertIn("child stdout\nchild stderr\n", text)
                    if expected_status:
                        self.assertIn("Command exited 7", text)
                    else:
                        self.assertEqual(json.loads(stdout.getvalue())["state"], "built")
        self.assertEqual(phase_log.read_text().count("child stdout\nchild stderr\n"), 2)

    def test_host_detection_and_scheduler_commands(self):
        for host, machine in [
            ("la2520-hn-grid-ami01-pi.cluster.net", "ami"),
            ("rbsp1.larc.nasa.gov", "ami"),
            ("k3bc-li2-ib0.ccf-beowulf.ndc.nasa.gov", "k4"),
            ("k4-li1-ib0", "k4"),
            ("k4r1n67", "k4"),
        ]:
            self.assertEqual(deploy.detect_machine(self.sites, host), machine)
        with self.assertRaises(inputs.DeploymentError):
            deploy.detect_machine(self.sites, "workstation")
        ami = batch.submission_command({**self.sites["ami"], "walltime": "01:00:00"}, self.root, "example", 4)
        self.assertEqual(ami[ami.index("-pe") + 1:ami.index("-pe") + 3], ["make", "4"])
        k4 = batch.submission_command({**self.sites["k4"], "walltime": "01:00:00"}, self.root, "example", 4)
        self.assertIn("select=1:ncpus=4:mpiprocs=4:ompthreads=1:mem=16gb", k4)

    def test_input_lists_are_required_and_resolved(self):
        buildconf = self.root / "Buildconf"
        buildconf.mkdir()
        with self.assertRaisesRegex(inputs.DeploymentError, "did not generate"):
            inputs.stock_inventory(self.root, lambda value: value)
        for component in ("cam", "ctsm", "cpl", "cice", "docn", "mosart"):
            (buildconf / f"{component}.input_data_list").write_text(
                "data_path = /directory/\nplaceholder = NULL\ndatafile = $DIN_LOC_ROOT/atm/example.nc\n"
            )
        paths = inputs.stock_inventory(self.root, lambda value: value.replace("$DIN_LOC_ROOT", str(self.root)))
        self.assertEqual(paths, [self.root / "atm/example.nc"])

    def test_git_modules_accepts_mixed_indentation_and_optional_externals(self):
        (self.root / ".gitmodules").write_text(
            '[submodule "optional"]\n  path = libraries/Optional\n'
            '  fxtag = v1\n\tfxrequired = ToplevelOptional\n'
        )
        modules = list(deploy.git_modules(self.root, os.environ.copy()))
        self.assertEqual(modules, [{"path": "libraries/Optional", "fxtag": "v1", "fxrequired": "ToplevelOptional"}])

    def test_gdex_prefers_the_working_public_route_for_each_site(self):
        director = "https://osdf-director.osg-htc.org/ncar/gdex/d651077/cesmdata/inputdata"
        direct = "https://data.gdex.ucar.edu/d651077/cesmdata/inputdata"
        config = self.root / "ccs_config/config_inputdata.xml"
        config.parent.mkdir()
        config.write_text(
            "<config_inputdata>"
            f"<server><protocol>wget</protocol><address>{inputs.GDEX_INPUT_MIRROR}/</address></server>"
            f"<server><protocol>wget</protocol><address>{direct}/</address></server>"
            "<server><protocol>wget</protocol><address>https://ftp.cgd.ucar.edu/cesm/inputdata/</address></server>"
            '<server CLM_USRDAT_NAME="NEON"><protocol>wget</protocol><address>https://neon/</address></server>'
            "</config_inputdata>"
        )
        fallback = [inputs.GDEX_INPUT_MIRROR, "https://ftp.cgd.ucar.edu/cesm/inputdata"]
        for site, order in (("ami", [direct, director]), ("k4", [director, direct])):
            with self.subTest(site=site):
                mirrors = inputs.input_mirrors(self.root, prefer_direct_gdex=self.sites[site].get("prefer_direct_gdex", False))
                self.assertEqual(mirrors, [*order, *fallback])

    def test_transfer_reports_live_percentage_and_time_remaining(self):
        url = "https://example.com/input.nc"
        redirects = "HTTP/2 307\r\nContent-Length: 173\r\n\r\n"
        known_size = "HTTP/2 200\r\ncOnTenT-LeNGTh: 4096\r\n\r\n"
        unknown_size = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        for get_headers, head_headers in ((known_size, None), (unknown_size, known_size), (unknown_size, "")):
            with self.subTest(get_headers=get_headers, head_headers=head_headers):
                stderr = StringIO()
                temporary = self.root / "input.nc"
                with patch.object(inputs.subprocess, "Popen") as popen, \
                     patch.object(inputs.subprocess, "run") as head, \
                     patch.object(inputs.time, "monotonic", side_effect=[0, 5]), redirect_stderr(stderr):
                    process = popen.return_value.__enter__.return_value
                    process.wait.side_effect = [subprocess.TimeoutExpired("curl", 5), 0]
                    process.poll.return_value = 0
                    head.return_value = subprocess.CompletedProcess([], 0, head_headers or "", "")

                    def start(command, **kwargs):
                        Path(command[command.index("--dump-header") + 1]).write_text(redirects + get_headers)
                        Path(command[command.index("--output") + 1]).write_bytes(b"x" * 2048)
                        return popen.return_value

                    popen.side_effect = start
                    self.assertEqual(inputs.transfer_file(temporary, url, {}), (0, ""))
                if head_headers is None:
                    head.assert_not_called()
                else:
                    head.assert_called_once()
                    self.assertIn("--head", head.call_args.args[0])
                if head_headers == "":
                    self.assertIn("2.0 KiB | 410 B/s | total size unknown | time remaining unknown", stderr.getvalue())
                else:
                    self.assertIn("50.0% | 2.0 KiB / 4.0 KiB | 410 B/s | time remaining 0:00:05", stderr.getvalue())

    def test_download_is_published_after_validation_and_reused(self):
        path = self.root / "atm/table.txt"
        data = b"CESM data"
        checksums = {Path("atm/table.txt"): hashlib.sha256(data).hexdigest()}

        def transfer(temporary, url, env):
            self.assertFalse(path.exists())
            if url.startswith("https://unreachable/"):
                return 28, "Connection timed out"
            temporary.write_bytes(b"partial" if url.startswith("https://first") else data)
            return 0, ""

        stderr = StringIO()
        urls = ["https://unreachable", "https://first", "https://second"]
        with patch.object(inputs, "input_mirrors", return_value=urls) as mirrors:
            with patch.object(inputs, "transfer_file", side_effect=transfer) as curl, redirect_stderr(stderr):
                call = (path,), self.root, self.root, checksums, "ncdump", {}
                self.assertEqual(inputs.stage_stock_inputs(*call, fetch=True), {str(path): len(data)})
                self.assertEqual(inputs.stage_stock_inputs(*call, fetch=True), {str(path): len(data)})
                self.assertEqual([call.args[1] for call in curl.call_args_list], [f"{url}/atm/table.txt" for url in urls])
            mirrors.assert_called_once()
        self.assertIn("curl exited 28 (Connection timed out)", stderr.getvalue())
        self.assertIn("Skipped curl --fail", stderr.getvalue())
        self.assertIn("inputs already verified in place", stderr.getvalue())
        self.assertIn("100%, time remaining 0:00:00", stderr.getvalue())
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_check_only_preserves_cache_and_detects_corruption(self):
        target = self.root / "table.txt"
        target.write_bytes(b"table")
        checksum = hashlib.sha256(b"table").hexdigest()
        args = (target,), self.root, self.root, {Path("table.txt"): checksum}, "ncdump", {}
        inputs.stage_stock_inputs(*args, fetch=False)
        self.assertEqual(list(self.root.iterdir()), [target])
        target.write_bytes(b"other")
        with self.assertRaisesRegex(inputs.DeploymentError, "SHA-256 mismatch"):
            inputs.stage_stock_inputs(*args, fetch=True)
        self.assertEqual(target.read_bytes(), b"other")

    def test_recovery_reconciles_pending_submission_by_name(self):
        site = self.sites["k4"]
        record = self.root / "submission.json"
        inputs.atomic_json(record, {"job_name": "example"})
        building = "Job Id: 123.pbssrv1\n    Job_Name = example\n    Job_Owner = model@host\n    job_state = R\n"
        finished = building.replace("job_state = R", "job_state = F") + "    Exit_status = 0\n"
        query = [subprocess.CompletedProcess([], 0, text, "") for text in ("123.pbssrv1\n", building, finished)]
        with patch.object(batch.subprocess, "run", side_effect=query) as commands:
            self.assertEqual(batch.smoke_status(site, self.root, "model", {})["state"], "active")
            self.assertEqual(json.loads(record.read_text())["job_id"], "123.pbssrv1")
            inputs.atomic_json(self.root / "worker.json", {"job_id": "123.pbssrv1", "state": "passed"})
            self.assertEqual(batch.smoke_status(site, self.root, "model", {})["state"], "passed")
        self.assertEqual([c.args[0][0] for c in commands.call_args_list], ["qselect", "qstat", "qstat"])

    def test_submit_with_unknown_state_never_queues_another_job(self):
        config = {"directory": str(self.root)}
        attempt = self.root / "attempts/001"
        attempt.mkdir(parents=True)
        inputs.atomic_json(attempt / "submission.json", {"job_name": "example", "command": ["qsub", "-q", "K4-debug", "job.sh"]})
        state = {"state": "submission-unconfirmed"}
        stderr = StringIO()
        with patch.object(deploy, "verify_build"), patch.object(deploy, "status", return_value=state):
            with patch.object(deploy, "run") as command, redirect_stderr(stderr):
                self.assertEqual(deploy.submit(config, retry=True), state)
        command.assert_not_called()
        self.assertIn("qsub -q K4-debug job.sh (smoke attempt 001 already recorded", stderr.getvalue())

    def test_allocation_checks_grid_engine_slots(self):
        hostfile = self.root / "hostfile"
        hostfile.write_text("node1.cluster 3 scf.q MASTER\nnode2.cluster 1 scf.q SLAVE\n")
        env = {"JOB_ID": "123", "PE_HOSTFILE": str(hostfile)}
        job_id, hosts = batch.allocation(self.sites["ami"], env, 4)
        self.assertEqual(job_id, "123")
        self.assertEqual(hosts, {"node1.cluster": 3, "node2.cluster": 1})
        with self.assertRaisesRegex(inputs.DeploymentError, "Expected 8 allocated slots"):
            batch.allocation(self.sites["ami"], env, 8)

    def test_grid_engine_accounting_matches_saved_attempt(self):
        site = self.sites["ami"]
        inputs.atomic_json(self.root / "submission.json", {"job_name": "example", "job_id": "321"})
        inputs.atomic_json(self.root / "worker.json", {"job_id": "321", "state": "passed"})
        qstat = "<job_info><queue_info/></job_info>"
        qacct = "jobname example  \nowner model  \nfailed 0\nexit_status 0\n"
        query = [subprocess.CompletedProcess([], 0, text, "") for text in (qstat, qacct)]
        with patch.object(batch.subprocess, "run", side_effect=query):
            self.assertEqual(batch.smoke_status(site, self.root, "model", {})["state"], "passed")

    def test_grid_engine_accounting_lag_uses_failed_worker_receipt(self):
        site = self.sites["ami"]
        inputs.atomic_json(self.root / "submission.json", {"job_name": "example", "job_id": "321"})
        inputs.atomic_json(self.root / "worker.json", {"job_id": "321", "state": "failed"})
        query = [subprocess.CompletedProcess([], 0, text, "")
                 for text in ("<job_info><queue_info/></job_info>", "accounting record unavailable\n")]
        with patch.object(batch.subprocess, "run", side_effect=query):
            result = batch.smoke_status(site, self.root, "model", {})
        self.assertEqual((result["state"], result["scheduler"]), ("failed", "unavailable"))

    def test_grid_engine_rejection_can_be_retried_after_an_invalid_queue(self):
        site = self.sites["ami"]
        inputs.atomic_json(self.root / "submission.json", {"job_name": "example"})
        query = subprocess.CompletedProcess([], 0, "<job_info><queue_info/></job_info>", "")
        with patch.object(batch.subprocess, "run", return_value=query):
            (self.root / "qsub.log").write_text("qsub: connection reset\n")
            self.assertEqual(batch.smoke_status(site, self.root, "model", {})["state"],
                             "submission-unconfirmed")
            (self.root / "qsub.log").write_text(
                'Job was rejected because job requests unknown queue "scf.q@bad-host".\n')
            result = batch.smoke_status(site, self.root, "model", {})
        self.assertEqual((result["state"], result["scheduler"]), ("failed", "rejected"))

    def test_ami_qrsh_uses_only_scheduler_assigned_hosts(self):
        qrsh = self.root / "bin/linux-x64/qrsh"
        qrsh.parent.mkdir(parents=True)
        qrsh.touch(mode=0o755)
        env = {"SGE_ROOT": str(self.root), "ARC": "linux-x64"}
        output = 'MCA ras: pbs\nMCA plm ssh: parameter "plm_ssh_disable_qrsh"\n'
        query = subprocess.CompletedProcess([], 0, output, "")
        with patch.object(batch.subprocess, "run", return_value=query):
            batch.configure_mpi(self.sites["ami"], self.root, self.root, env, {"node1.cluster": 3, "node2.cluster": 1})
        self.assertEqual(Path(env["CESM_SMOKE_MPI_HOSTFILE"]).read_text(),
                         "node1.cluster slots=3 max_slots=3\nnode2.cluster slots=1 max_slots=1\n")

    def test_verified_build_reuses_executable_and_detects_tampering(self):
        (self.root / "bld").mkdir()
        executable = self.root / "bld/cesm.exe"
        probe = self.root / "mpi-io-probe"
        for path in (executable, probe):
            path.write_bytes(b"built")
            path.chmod(0o755)
        inputs.atomic_json(self.root / "build.json", {"cesm_sha256": inputs.digest(executable),
                                                     "probe_sha256": inputs.digest(probe)})
        config = {"directory": str(self.root), "build_prefix": "/prefix"}
        stderr = StringIO()
        with patch.object(deploy, "run") as command, redirect_stderr(stderr):
            deploy.build_case(config, {}, self.root / "build.log")
        command.assert_not_called()
        self.assertIn("Skipped /prefix/bin/mpicc -Wall -Wextra", stderr.getvalue())
        self.assertIn(f"Skipped cd {self.root / 'case'} && ./case.build", stderr.getvalue())
        self.assertIn(f"Skipped ldd {executable}", stderr.getvalue())
        executable.write_bytes(b"changed")
        with self.assertRaisesRegex(inputs.DeploymentError, "changed verified executable"):
            deploy.build_case(config, {}, self.root / "build.log")

    def test_reuse_verified_build_after_run_input_changes(self):
        donor, work = (self.root / "deployments" / name for name in ("original", "new"))
        prefix = self.root / "toolchain"
        configs = {}
        for directory, start, complete, smp in (
                (donor, "2026-06-01", "TRUE", "a0i0"),
                (work, "2026-07-01", "FALSE", "0")):
            case = directory / "case"
            locked = case / "LockedFiles"
            locked.mkdir(parents=True)
            config = deploy.settings(deploy.parse_args(
                ["plan", "--root", str(self.root), "--build-prefix", str(prefix)], experiment=True))
            config["directory"] = str(directory)
            config["aod"].update(path=str(directory / "observations"), start_date=start)
            config["steps"] = 30 if directory == donor else 31
            configs[directory] = config
            inputs.atomic_json(directory / "provenance.json", {
                "configuration": config, "revisions": {"cam": "same"}, "packages": {"build": "same"},
                "configuration_sha256": {"/repo/scripts/check_cam7_coverage.py": start},
            })
            build_xml = (
                f'<file><entry id="EXEROOT" value="{directory / "bld"}"/>'
                '<entry id="CAM_CONFIG_OPTS" value="-phys cam7"/>'
                f'<entry id="BUILD_COMPLETE" value="{complete}"/>'
                f'<entry id="SMP_BUILD" value="{smp}"/></file>'
            )
            for name, contents in (
                    ("env_build.xml", build_xml),
                    ("env_mach_pes.xml", '<file><entry id="NTASKS" value="48"/></file>'),
                    ("env_run.xml", '<file><entry id="PIO_TYPENAME" value="pnetcdf"/></file>')):
                (case / name).write_text(contents)
                (locked / name).write_text(contents)
            (directory / "dependencies.cmake").write_text(f"set(EXAMPLE {directory / 'dependency'})\n")
        (donor / "bld").mkdir()
        receipt = {}
        for key, name in deploy.BUILD_EXECUTABLES.items():
            path = donor / name
            path.write_text(name)
            path.chmod(0o755)
            receipt[key] = inputs.digest(path)
        inputs.atomic_json(donor / "build.json", receipt)
        libraries = subprocess.CompletedProcess([], 0, "", "")
        (donor / "cesm.ldd.txt").write_text(libraries.stdout)
        self.assertEqual(deploy.compatible_build(work)[0], donor)

        config = configs[work]
        console = StringIO()
        with patch.object(deploy, "run", return_value=libraries) as command, \
                patch.object(deploy, "case_cmd") as case_command, redirect_stderr(console):
            deploy.build_case(config, {}, work / "build.log")
        command.assert_called_once()
        self.assertEqual(command.call_args.args[0], ["ldd", work / "bld/cesm.exe"])
        self.assertEqual(case_command.call_args.args[1:],
                         ("./xmlchange", "BUILD_COMPLETE=TRUE,SMP_BUILD=a0i0"))
        self.assertIn("Skipped", console.getvalue())
        self.assertEqual(inputs.read_json(work / "build.json")["reused_from"], str(donor))
        deploy.verify_build(config)

        current_xml = work / "case/env_build.xml"
        current_xml.write_text(current_xml.read_text().replace("-phys cam7", "-phys cam6"))
        self.assertIsNone(deploy.compatible_build(work))


if __name__ == "__main__":
    unittest.main()
