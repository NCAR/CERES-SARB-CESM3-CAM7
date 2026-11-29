from contextlib import redirect_stderr, redirect_stdout
import csv
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from cesm3_inputs import atomic_json


@unittest.skipUnless(find_spec("netCDF4") and find_spec("numpy"), "Requires the sarb-aod environment")
class AodMonitorTests(unittest.TestCase):
    def test_watch_compares_written_records_on_the_same_area_weighted_mask(self):
        import numpy as np
        from netCDF4 import Dataset
        import monitor_cam7_aod as monitor

        with tempfile.TemporaryDirectory() as directory:
            attempt = Path(directory)
            run = attempt / "run"
            run.mkdir()
            atomic_json(attempt / "submission.json", {"job_id": "42"})
            atomic_json(attempt / "worker.json", {"state": "running"})
            history = run / "case.cam.h0i.2026-06-01-10800.nc"
            values = {
                "AODNDG_MASK": [[1, 0], [1, 1]],
                "AODNDG_OBS": [[0.2, -999], [0.4, 0.8]],
                "AODNDG_MODEL_PRE": [[0.1, 0.2], [0.2, 1.0]],
                "AODNDG_MODEL_POST": [[0.19, 0.2], [0.4, 0.81]],
                "AODNDG_FIXED_PRE": [[0.08, 0.08], [0.08, 0.08]],
                "AODNDG_FIXED_POST": [[0.08, 0.08], [0.08, 0.085]],
            }
            with Dataset(history, "w") as data:
                data.createDimension("time", None)
                data.createDimension("lat", 2)
                data.createDimension("lon", 2)
                data.createVariable("lat", "f8", ("lat",))[:] = [-45, 45]
                data.createVariable("gw", "f8", ("lat",))[:] = [1, 3]
                clock = data.createVariable("time", "f8", ("time",))
                clock.units = "days since 2026-06-01 00:00:00"
                clock.calendar = "noleap"
                clock[:] = [0.125, 0.25]
                for field, columns in values.items():
                    data.createVariable(field, "f8", ("time", "lat", "lon"))[0, ...] = columns
                visible = data.createVariable("AODVISdn", "f8", ("time", "lon", "lat"))
                visible[0, ...] = np.ma.masked_invalid([[0.19, np.nan], [0.2, 0.81]])

            def finish_history(_):
                with Dataset(history, "a") as data:
                    for field, columns in values.items():
                        data[field][1, ...] = columns
                    data["AODVISdn"][1, ...] = np.asarray(values["AODNDG_MODEL_POST"]).T
                atomic_json(attempt / "worker.json", {"state": "passed"})

            output, status = StringIO(), StringIO()
            with redirect_stdout(output), redirect_stderr(status), \
                    patch.object(monitor.time, "sleep", side_effect=finish_history) as poll:
                self.assertEqual(monitor.monitor(attempt, watch=True, interval=1), 0)
            poll.assert_called_once_with(1)
            rows = list(csv.DictReader(StringIO(output.getvalue())))
            self.assertEqual([row["time_utc"] for row in rows],
                             ["2026-06-01T03:00:00Z", "2026-06-01T06:00:00Z"])
            self.assertEqual(rows[0]["matched_cells"], "3")
            self.assertAlmostEqual(float(rows[0]["matched_area_pct"]), 87.5)
            self.assertAlmostEqual(float(rows[0]["viirs_mean"]), 3.8 / 7)
            self.assertAlmostEqual(float(rows[0]["post_bias"]), 0.02 / 7)
            self.assertAlmostEqual(float(rows[0]["post_rmse"]), np.sqrt(0.0004 / 7))
            self.assertEqual(rows[0]["aodvisdn_cells"], "2")
            self.assertAlmostEqual(float(rows[0]["max_fixed_aod_change"]), 0.005)
            self.assertIn("incomplete AOD records", status.getvalue())
            self.assertIn("Worker passed. 2 AOD samples reported", status.getvalue())


if __name__ == "__main__":
    unittest.main()
