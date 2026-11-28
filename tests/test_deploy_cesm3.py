import hashlib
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
import cesm3_inputs as inputs
import deploy_cesm3 as deploy


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.sites = inputs.read_json(deploy.CONFIG / "sites.json")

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

    def test_download_is_published_after_validation_and_reused(self):
        path = self.root / "atm/table.txt"
        data = b"CESM data"
        checksums = {Path("atm/table.txt"): hashlib.sha256(data).hexdigest()}

        def transfer(args, **kwargs):
            temporary = Path(args[args.index("--output") + 1])
            self.assertFalse(path.exists())
            temporary.write_bytes(b"partial" if args[-1].startswith("https://first") else data)
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch.object(inputs, "input_mirrors", return_value=["https://first", "https://second"]):
            with patch.object(inputs.subprocess, "run", side_effect=transfer) as curl:
                call = (path,), self.root, self.root, checksums, "ncdump", {}
                self.assertEqual(inputs.stage_stock_inputs(*call, fetch=True), {str(path): len(data)})
                self.assertEqual(inputs.stage_stock_inputs(*call, fetch=True), {str(path): len(data)})
                self.assertEqual(curl.call_count, 2)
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
        inputs.atomic_json(attempt / "submission.json", {"job_name": "example"})
        state = {"state": "submission-unconfirmed"}
        with patch.object(deploy, "verify_build"), patch.object(deploy, "status", return_value=state):
            with patch.object(deploy, "run") as command:
                self.assertEqual(deploy.submit(config, retry=True), state)
        command.assert_not_called()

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
        qacct = "jobname example\nowner model\nfailed 0\nexit_status 0\n"
        query = [subprocess.CompletedProcess([], 0, text, "") for text in (qstat, qacct)]
        with patch.object(batch.subprocess, "run", side_effect=query):
            self.assertEqual(batch.smoke_status(site, self.root, "model", {})["state"], "passed")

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
        with patch.object(deploy, "run") as command:
            deploy.build_case(config, {}, self.root / "build.log")
        command.assert_not_called()
        executable.write_bytes(b"changed")
        with self.assertRaisesRegex(inputs.DeploymentError, "changed verified executable"):
            deploy.build_case(config, {}, self.root / "build.log")


if __name__ == "__main__":
    unittest.main()
