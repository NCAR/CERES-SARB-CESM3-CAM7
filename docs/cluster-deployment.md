# CESM3 CAM7 deployment on AMI and K4

## June 2026 VIIRS run on AMI

Use these commands from the repository root on AMI.

~~~bash
python3 scripts/run_cam7.py plan
python3 scripts/run_cam7.py submit
python3 scripts/run_cam7.py status
~~~

The run covers June 1 through June 30, 2026 using F2000dev on the f09 grid.
It uses three-hour NOAA-20 VIIRS AOD with troposphere-only scaling and nudges
U, V, temperature, and humidity to the three-hour ERA5 analyses. The default
allocation is 48 MPI slots in scf.q with a 24-hour walltime.
Use prepare for case and input setup, or build to stop after compilation.
Add --create-env if the build or tools Conda environment needs to be installed.
Use --help for date, input path, and scheduler options.

The driver reads published VIIRS observations under `/CERES/sarb/$USER/VIIRS/`
with the `YYYY/MM/DD/CER_AOD-3hr-f09_VIIRS-NOAA20.YYYYMMDD.SSSSS.nc` layout
and the `AOD_mean` field. Use `--viirs-dir` and `--aod-obs-template` together
for a different CERES input directory. ERA5 and QFED inputs are under
`/CERES/sarb/aviudezm`. The ERA5 files are directly in the year and month
directories under `ERA5_fv09_from_NCL`. The driver requires all June VIIRS
windows and ERA5 analyses through July 1 at 00 UTC. It checks the May 31
21 UTC and July 1 00 UTC VIIRS windows when present. CAM uses valid adjacent June
retrievals when either of those VIIRS windows is absent. The driver replaces
matching surface fire emission entries with QFED, retaining the stock
anthropogenic and elevated emissions and any fire sources without a matching
QFED file. F2000dev uses year-2000 climatological forcing. The staged QFED
copies keep the June 2026 fluxes and their original NetCDF time coordinate,
with a date axis mapped to the year CAM uses to look up cyclical emissions.

The driver mirrors console output to UTC-timestamped logs under
/CERES/sarb/$USER/cesm3-cam7/logs. Repeating submit for the same configuration
reuses the verified setup, inputs, build, and recorded job. It prints the
commands skipped for completed work. Use submit --retry after a recorded
failure or submit --wait to follow a job. CAM logs and three-hour AOD history
are under the printed deployment directory in attempts/001/run for the first
attempt. The worker verifies that CAM applied VIIRS nudging and opened the
ERA5 and QFED inputs.

To retry a failed job with a verified build, use
`submit --retry --deployment DEPLOYMENT_KEY`. This reuses the saved case.
On AMI, `--queue scf.q@COMPUTE_HOST` requests a single queue instance for
the retry. Choose a host with enough slots for the saved MPI allocation.

Changing observation paths, dates, or scheduler options can create a new
case with distinct run receipts. The driver reuses an existing verified
executable and MPI probe when the source, toolchain, CIME build settings,
processor layout, and build inputs match. It verifies the copied binaries
and their runtime links before submitting the new case. During compilation,
the terminal and build log report elapsed time and the latest component
log's size and age every 30 seconds.

Test history has three-hour column AOD at 550, 350, and 1020 nm and 550 nm
absorption AOD. CAM saves both daytime and day/night fields alongside the AOD
nudging diagnostics. The 3D spectral-band writer is disabled for this test.

### Monitor the 550 nm AOD comparison

Run from the CAM7 checkout on AMI. The monitor uses eight three-hour samples
per UTC day, from 03 UTC through the next midnight. It shows daily series
for the globe and the twelve DAVINCI aerosol regions from `sarb_aod`.
Each series has one column per region. Two 30 by 30 degree maps for the
latest complete day use two decimals. The tables and maps fit within
80 columns. Add `--watch` to refresh the full series when another day
completes, until the worker finishes.

~~~bash
~/miniforge3/envs/sarb-aod/bin/python -Bu scripts/monitor_cam7_aod.py
~~~

Use `--deployment` and `--attempt` to select a saved run. Use `--series`
for time series alone. Repeat `--region` to select individual regions,
such as `global` and `east_asia`.

The whole-region table averages `AODVISdn` with a complete model field
in each sample. The paired model and VIIRS means, bias, RMSE, and map values
use the same available cells and times, weighted by CAM cell area. Coverage
is the share of domain area and time included in the comparison. The VIIRS
values are the targets CAM recorded at the nudging step.

Use `--csv` for one row per three-hour sample, including before-and-after
nudging errors and the maximum absolute change in the part of column AOD
excluded from scaling. If CAM is still writing a record, the monitor
checks it again on the next watch interval.

### Check AMI input coverage beyond June

Run from the CAM7 checkout on AMI using the VIIRS processing environment.

~~~bash
~/miniforge3/envs/sarb-aod/bin/python -Bu scripts/check_cam7_coverage.py
~~~

The default inventory spans June 1 through November 30, 2026. It reports the
latest continuous date with published VIIRS and the date possible with more
gridding from readable NOAA-20 DB 002 and DT 021 granules. ERA5 coverage
includes the next day at 00 UTC. For QFED it reads the source date axes for
the required species and matching replacements recorded by prior setups.
The inventory reads file metadata and date coordinates. CAM7 submission
runs the input validation before it queues the model.

## Smoke deployment

The driver uses CESM `cesm3_0_beta08` at `8ce857e8ba55` with CAM `cam6_4_161`
and the GNU compatibility patch tested on Orion. By default it installs the
SARB overlay in a dedicated CAM checkout and builds the six-step CAM7
f09/L32/MAM4 case with year-2000 climatological forcing, four MPI ranks,
`aod_nudge_on = .true.` and `aod_tropo_only = .true.`. The worker checks CAM
logs for activation and observation reads, and checks history for surface
pressure and AOD diagnostics. Use `--stock-smoke` for the original CAM7
LT-58L case on `ne3pg3_ne3pg3_mt232`.

## Run on the target cluster

From the repository root, use Python 3.9 or newer on the AMI or K login shell.
The driver uses the site's batch scheduler to run the smoke case. Run the
build from a filesystem and host suitable for compilation and source staging.

```bash
python3 scripts/deploy_cesm3.py plan
python3 scripts/deploy_cesm3.py build --create-env
python3 scripts/deploy_cesm3.py submit --wait
```

`plan` prints the selected profile and paths. `prepare` goes through case
configuration and input staging. `build` also builds `cesm.exe` and the MPI
probe, and `submit` builds as needed before submitting the smoke job. Repeat
the same options if you change a path or queue. `--machine ami` and
`--machine k4` override hostname detection. `status` reports the latest
deployment for the selected machine and root. Use `status --deployment KEY`
with the printed key to inspect an earlier deployment.

### Observation inputs

The AOD case starts on July 1, 2008 by default. On AMI it uses the documented
MODIS publication at `/CERES/sarb/$USER/MODIS/` with the template
`%y/%m/%d/CER_AOD-3hr-f09_MODIS-Terra-Aqua.%y%m%d.%s.nc`. On K4 it looks
under `<root>/observations/` with the legacy filename template
`MODIS_VIIRS_AOD_3hr_f09.%y%m%d.%s.nc`. The reader accepts `aod_weighted_mean`
and `AOD_mean`. Supply `--aod-obs-path`, `--aod-obs-template`, and
`--start-date YYYY-MM-DD` to use another f09 product such as VIIRS. When
`--aod-obs-path` is specified, the legacy template is the default.

`submit` validates the initial three observation windows, including the
21:00 UTC window on the preceding model day, and checks that the files are
visible inside the allocation. `build` can compile with the observation
paths configured before those files are staged. A production experiment
needs its selected forcing, user mods, and any ERA5 or optics inputs.

Deployment commands stream progress to the terminal and print the path to a
new UTC-timestamped log under `<root>/logs/`. On AMI this defaults to
`/CERES/sarb/$USER/cesm3-cam7/logs/`. Each log mirrors console output, including
errors. On a rerun, a `Skipped` line shows the command and why it was skipped.
For cached input downloads it shows the `curl` command template because the
mirror URL and temporary filename are chosen only when a transfer is needed.
`plan` prints the configuration without creating deployment files.

The default build and tools prefixes are `cesm3-build` and `cesm3-tools`
under the detected Conda installation's `envs` directory. Set `--conda`,
`--build-prefix`, or `--tools-prefix` to use another installation. With
`--create-env`, the driver fills missing prefixes from the explicit Linux
x86-64 package locks. Build compute packages use GCC and Open MPI with
matching parallel NetCDF, HDF5, PnetCDF, ParallelIO, and ESMF builds. The
tools prefix provides Perl and XML::LibXML for CTSM. The driver records
the actual installed package versions and build identifiers.

The [site profiles](../config/cesm/sites.json) use `scf.q` and the `make`
parallel environment on AMI, and `K4-debug` with one node on K4. Override the
queue with `--queue`. The default smoke walltime is one hour. Both profiles
submit a site-native job that checks the allocation and inputs before running
CIME within that allocation. A multi-host AMI job uses Open MPI's Grid Engine
integration or passes Grid Engine's exact host and slot list to its `qrsh`
launcher. Every smoke job checks rank placement and collective NetCDF
write/read before launching CESM.

## Input data and restartable staging

The default roots are `/CERES/sarb/$USER/cesm3-cam7` on AMI and
`/hpnobackup2/$USER/cesm3-cam7` on K4. Override with `--root` and point
`--inputdata` at a compute-readable cache to reuse it. Use
`prepare --check-inputs-only` to inventory a case against a pre-staged or
read-only cache. An optional `--checksums FILE` accepts a `sha256sum` manifest
whose paths are relative to the cache root.

Input staging uses CIME's generated `Buildconf/*.input_data_list` files and
the HTTPS mirrors configured by the pinned CESM checkout. The six-step case
initializes active CLM6 land, so its inventory includes a land restart to
interpolate and the SNICAR snow aging and optics tables. For NCAR GDEX dataset
`d651077`, AMI tries direct GDEX HTTPS first. K4 tries the public OSDF cache
via the director first. Each site can fall back to the other public route
and the configured mirrors. Connection attempts time out after ten seconds,
with retries reserved for faster transient failures.
Each missing stock file is downloaded beside its destination and moved into
place after verification. During a download, the terminal and run log show
bytes received, current rate, percent complete, and estimated time remaining.
The driver checks the response for the total size and tries a HEAD request if
the response omits it. Percentage and ETA require a known total size. Transfers
preserve the cache layout so it can be seeded from a verified copy if the
target host lacks HTTPS access. A build
uses an existing source tree selected by `--source`, or clones its own pinned
checkout and initializes required components with `git-fleximod`. Source
staging also fetches the yaml-cpp revision required by TUV-x. To use a
pre-staged checkout, supply `--yaml-cpp` with that revision.

Each deployment directory holds provenance, build logs, hashes of both
executables, and `attempts/NNN` records. Identical builds reuse the verified
executables. An existing job is tracked by its saved scheduler ID or recovered
by job name after an interrupted submission. `submit --retry` starts a fresh
attempt after a recorded failure. If submission is ambiguous, `status`
reports that ambiguity and preserves the saved job identity for reconciliation.
An exit status of 2 indicates incomplete scheduler evidence. The worker log
and receipt record the input check, MPI placement, CIME outcome, and history
files. The worker mirrors its output to a timestamped log under its attempt's
`logs/` directory. A fully verified attempt includes matching successful
scheduler accounting.
