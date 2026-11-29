from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import cesm3_inputs as inputs
import cesm3_run as run
import deploy_cesm3 as deploy


class Cam7RunTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.qfed = self.root / "source_qfed"
        self.qfed.mkdir()
        self.config = deploy.settings(deploy.parse_args(
            ["plan", "--root", str(self.root), "--qfed-dir", str(self.qfed)], experiment=True))
        self.config.update(directory=str(self.root), key="0123456789abcdef")

    def test_default_run_dates_physics_and_boundary_files(self):
        config = self.config
        self.assertEqual(config["compset"], deploy.AOD_COMPSET)
        self.assertEqual((config["stop_option"], config["steps"]), ("ndays", 30))
        nl = deploy.managed_namelists(config)["user_nl_cam"]
        for value in ("aod_nudge_on = .true.", "aod_tropo_only = .true.", "nudge_model = .true.",
                      "nudge_end_month = 7\nnudge_end_day = 1", "aod_end_ymd = 20260630"):
            self.assertIn(value, nl)
        windows = run.observation_windows(config)
        self.assertEqual((len(windows["VIIRS"]), len(windows["ERA5"])), (242, 241))
        viirs_root = Path("/CERES/sarb") / config["user"] / "VIIRS"
        self.assertEqual(config["aod"]["path"], f"{viirs_root}/")
        self.assertEqual(windows["VIIRS"][1].relative_to(viirs_root).as_posix(),
                         "2026/06/01/CER_AOD-3hr-f09_VIIRS-NOAA20.20260601.00000.nc")
        self.assertEqual(windows["VIIRS"][-2].relative_to(viirs_root).as_posix(),
                         "2026/06/30/CER_AOD-3hr-f09_VIIRS-NOAA20.20260630.75600.nc")
        self.assertIn("/2026/05/31/", str(windows["VIIRS"][0]))
        self.assertTrue(windows["VIIRS"][0].name.endswith(".20260531.75600.nc"))
        self.assertTrue(windows["VIIRS"][-1].name.endswith(".20260701.00000.nc"))
        era5_root = Path(config["experiment"]["era5_path"])
        self.assertEqual(windows["ERA5"][0].relative_to(era5_root).as_posix(),
                         "2026/06/ERA5_fv09.cam7.i.2026-06-01-00000.nc")
        self.assertEqual(windows["ERA5"][-1].relative_to(era5_root).as_posix(),
                         "2026/07/ERA5_fv09.cam7.i.2026-07-01-00000.nc")

    def test_run_accepts_legacy_and_ceres_viirs_path_overrides(self):
        args = ["plan", "--viirs-dir", str(self.root)]
        legacy = deploy.settings(deploy.parse_args(args, experiment=True))
        self.assertEqual(legacy["aod"]["path"], f"{self.root}/")
        self.assertEqual(legacy["aod"]["template"], "%y/%m/%d/MODIS_VIIRS_AOD_3hr_f09.%y%m%d.%s.nc")

        template = "%y/%m/%d/CER_AOD-3hr-f09_VIIRS-NOAA20.%y%m%d.%s.nc"
        ceres = deploy.settings(deploy.parse_args([*args, "--aod-obs-template", template], experiment=True))
        self.assertEqual(ceres["aod"]["path"], f"{self.root}/")
        self.assertEqual(ceres["aod"]["template"], template)

    def test_run_requests_column_aod_with_band_output_disabled(self):
        namelist = deploy.managed_namelists(self.config)["user_nl_cam"]
        self.assertEqual(run.namelist_value(namelist, "aod_optics_on"), ".false.")
        self.assertEqual(run.namelist_value(namelist, "empty_htapes"), ".true.")
        fields = [value.strip().strip("'") for value in run.namelist_value(namelist, "fincl1").split(",")]
        self.assertEqual(fields, ["PS", *deploy.AOD_FIELDS,
                                  "AODVIS", "AODVISdn", "AODUV", "AODUVdn",
                                  "AODNIR", "AODNIRdn", "AODABS", "AODABSdn",
                                  "AODNDG_MODEL_PRE", "AODNDG_MODEL_POST"])

    def stock(self):
        def entry(target, species, category, scale=""):
            return f"{target} -> {scale}/inputs/emissions-cmip6_{species}_{category}_surface_2000climo.nc"

        entries = [
            entry("pom_a4", "pom_a4", "anthro"),
            entry("pom_a4", "pom_a4", "bb"),
            entry("bc_a4", "bc_a4", "bb"),
            entry("num_a4", "num_bc_a4", "bb"),
            entry("SO2", "SO2", "bb"),
            entry("so4_a1", "so4_a1", "bb"),
            entry("SOAE", "BENZENE", "bb", "2.5592D0*"),
            entry("SOAE", "BENZENE", "anthro", "2.5592D0*"),
        ]
        for species in run.AEROSOL_QFED | {"BENZENE"}:
            (self.qfed / f"qfed.emis_{species}_0.9x1.25_mol_2026.nc").write_bytes(b"QFED")
        return entries

    def test_qfed_merge_keeps_the_stock_anthro_number_and_scale(self):
        entries = self.stock()
        merged, selected, preserved = run.merge_qfed_entries(entries, self.qfed, 2026, self.root / "qfed")
        self.assertEqual(set(selected), run.AEROSOL_QFED | {"BENZENE"})
        self.assertEqual(preserved, ["bc_a4", "num_bc_a4"])
        self.assertEqual([merged[index] for index in (0, 2, 3, 7)], [entries[index] for index in (0, 2, 3, 7)])
        self.assertTrue(merged[6].startswith("SOAE -> 2.5592D0*"))
        self.assertEqual(len(merged), len(entries))

    def test_qfed_staging_reuses_verified_files_and_detects_source_changes(self):
        entries = ",\n".join(f"'{entry}'" for entry in self.stock())
        baseline = f"&chem_inparm\nsrf_emis_type = 'CYCLICAL'\nsrf_emis_cycle_yr = 2000\nsrf_emis_specifier = {entries}\n/\n"
        staged = []

        def fake_stage(command):
            source, target = command[4:6]
            target.write_bytes(source.read_bytes())
            staged.append(source)

        stderr = StringIO()
        with redirect_stderr(stderr):
            result = run.prepare_qfed(self.config, baseline, fake_stage)
            self.assertEqual(result, run.prepare_qfed(self.config, baseline, fake_stage))
        self.assertEqual(len(staged), 4)
        self.assertIn("Skipped", stderr.getvalue())
        self.assertIn("QFED file already staged and verified", stderr.getvalue())
        staged[0].write_bytes(b"changed")
        with self.assertRaisesRegex(inputs.DeploymentError, "changed since staging"):
            run.prepare_qfed(self.config, baseline, fake_stage)

    def test_case_setup_reuses_generated_default_and_qfed_namelists(self):
        entries = ",\n".join(f"'{entry}'" for entry in self.stock())
        default_emissions = f"srf_emis_specifier = {entries}\n"
        case = self.root / "case"

        def launch(command, **_):
            if command[0].name == "create_newcase":
                (case / "CaseDocs").mkdir(parents=True)
            else:
                source, target = command[4:6]
                target.write_bytes(source.read_bytes())

        visited = []

        def case_command(config, *command, **_):
            visited.append(command)
            if command[0] == "./preview_namelists":
                text = (case / "user_nl_cam").read_text()
                if "srf_emis_specifier" not in text:
                    text += default_emissions
                (case / "CaseDocs/atm_in").write_text(
                    text + "cam_physpkg = 'cam7'\nsrf_emis_type = 'CYCLICAL'\nsrf_emis_cycle_yr = 2000\n")

        with patch.object(deploy, "run", side_effect=launch) as launched:
            with patch.object(deploy, "case_cmd", side_effect=case_command):
                with patch.object(deploy, "stock_inventory", return_value=[]), redirect_stderr(StringIO()):
                    deploy.prepare_case(self.config, {}, None)
                    deploy.prepare_case(self.config, {}, None)
        self.assertEqual(visited.count(("./preview_namelists",)), 2)
        self.assertEqual(visited.count(("./case.setup",)), 1)
        self.assertIn("STOP_OPTION=ndays,STOP_N=30", visited[0][1])
        self.assertFalse(any("CAM_CONFIG_OPTS" in arg for command in visited for arg in command))
        self.assertEqual(sum(call.args[0][0].name == "create_newcase" for call in launched.call_args_list), 1)

    def test_run_observations_require_in_run_viirs_and_era5_with_optional_viirs_bounds(self):
        self.stock()
        self.config["experiment"]["end_date"] = "2026-06-01"
        self.config["aod"]["path"] = str(self.root / "viirs")
        self.config["experiment"]["era5_path"] = str(self.root / "era5")
        windows = run.observation_windows(self.config)
        headers = {
            "VIIRS": "lat = 192 ;\n lon = 288 ;\n double time ;\n float AOD_mean(lat, lon) ;\n",
            "ERA5": "lat = 192 ;\n lon = 288 ;\n lev = 32 ;\n float PS(time, lat, lon) ;\n"
            + "".join(f" float {field}(time, lev, lat, lon) ;\n" for field in "UVTQ"),
        }
        contents = {}
        for product, paths in windows.items():
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"verified file")
                contents[path] = headers[product]
        stderr = StringIO()
        viirs_bounds = (windows["VIIRS"][0], windows["VIIRS"][-1])
        with patch.object(run.subprocess, "check_output", side_effect=lambda cmd, **_: contents[cmd[-1]]) as command:
            with redirect_stderr(stderr):
                self.assertEqual(windows, run.require_run_inputs(self.config))
                files = run.verify_run_observations(self.config, windows, "ncdump", {})
                self.assertEqual(files, run.verify_run_observations(self.config, windows, "ncdump", {}))
                for boundary in viirs_bounds:
                    boundary.unlink()
                self.assertEqual(windows, run.require_run_inputs(self.config))
                without_bounds = run.verify_run_observations(self.config, windows, "ncdump", {})
        self.assertEqual(command.call_count, len(contents))
        self.assertEqual(set(files), {str(path) for path in contents})
        self.assertEqual(set(without_bounds), set(files) - {str(path) for path in viirs_bounds})
        self.assertEqual(stderr.getvalue().count("optional VIIRS boundary window absent"), 2)

        in_run = windows["VIIRS"][1]
        in_run.unlink()
        with self.assertRaisesRegex(inputs.DeploymentError, "1 of 8 required VIIRS windows"):
            run.require_run_inputs(self.config)
        in_run.write_bytes(b"verified file")
        windows["ERA5"][-1].unlink()
        with self.assertRaisesRegex(inputs.DeploymentError, "1 of 9 required ERA5 windows"):
            run.require_run_inputs(self.config)

    def test_repeat_submit_reuses_grid_engine_job(self):
        inputs.atomic_json(self.root / "inputs.json", {})
        active = {"state": "active", "job_id": "12345"}
        result = subprocess.CompletedProcess(["qsub"], 0, "12345\n", "")
        stderr = StringIO()
        with patch.object(deploy, "verify_build"), patch.object(deploy, "scheduler_environment", return_value={}):
            with patch.object(deploy.shutil, "which", return_value="/bin/qsub"):
                with patch.object(deploy, "status", return_value=active), patch.object(deploy, "run", return_value=result) as command:
                    with redirect_stderr(stderr):
                        self.assertEqual(deploy.submit(self.config, retry=False), active)
                        self.assertEqual(deploy.submit(self.config, retry=False), active)
        command.assert_called_once()
        args = command.call_args.args[0]
        self.assertEqual(args[args.index("-pe") + 1:args.index("-pe") + 3], ["make", "48"])
        self.assertIn("Skipped ", stderr.getvalue())
        self.assertEqual(inputs.read_json(self.root / "attempts/001/submission.json")["job_id"], "12345")

    def test_retry_saved_case_with_a_grid_engine_queue_instance(self):
        key = self.config["key"]
        work = self.root / "deployments" / key
        work.mkdir(parents=True)
        saved = {**self.config, "directory": str(work)}
        saved["site"]["walltime"] = "12:00:00"
        inputs.atomic_json(work / "deployment.json", saved)
        queue = "scf.q@la2520-cn-grid-ami01-pi.cluster.net"
        args = ["submit", "--retry", "--deployment", key, "--root", str(self.root), "--queue", queue]
        with patch.object(deploy.platform, "system", return_value="Linux"), \
                patch.object(deploy.platform, "machine", return_value="x86_64"), \
                patch.object(deploy, "prepare") as prepare, \
                patch.object(deploy, "submit", return_value={"state": "active"}) as submit, \
                redirect_stderr(StringIO()), patch("sys.stdout", new_callable=StringIO):
            self.assertEqual(deploy.main(args, experiment=True), 0)
        prepare.assert_not_called()
        submit.assert_called_once()
        config = submit.call_args.args[0]
        self.assertEqual(submit.call_args.kwargs, {"retry": True})
        self.assertEqual(config["directory"], str(work))
        self.assertEqual(config["site"]["queue"], queue)
        self.assertEqual(config["site"]["walltime"], "12:00:00")
        self.assertEqual(inputs.read_json(work / "deployment.json")["site"]["queue"], "scf.q")
