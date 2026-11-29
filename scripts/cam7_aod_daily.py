"""Aggregate the terminal AOD report on matched cell-times and the full grid."""

from dataclasses import dataclass
from datetime import timedelta

import numpy as np

from sarb_aod.evaluation.regions import AEROSOL_REGIONS, REGION_DISPLAY_NAMES, get_region, spatial_mask


LONGITUDE_CENTERS = range(-165, 180, 30)
LATITUDE_CENTERS = range(-75, 90, 30)
WINDOW_ENDS = set(range(3, 25, 3))
BOX_COUNT = len(LATITUDE_CENTERS) * len(LONGITUDE_CENTERS)
DIVIDER = "-" * 77
COLUMN_NAMES = {
    "global": "Glob", "north_atlantic_ocean": "NAtl", "south_atlantic_ocean": "SAtl",
    "north_indian_ocean": "NInd", "north_africa": "NAfr", "southern_africa": "SAfr",
    "eastern_us": "E-US", "western_us": "W-US", "canada": "Can", "south_america": "SAm",
    "middle_east": "MidE", "east_asia": "EAs", "india": "Ind", "southern_ocean": "SOcn",
}


def region_names(requested):
    if not requested or "all" in requested:
        return ("global", *AEROSOL_REGIONS)
    names = tuple(dict.fromkeys(get_region(name).key for name in requested))
    for name in names:
        if get_region(name).start_date is not None:
            raise ValueError(f"{name} is specific to a historical event")
    return names


def grid_regions(latitude, longitude, regions):
    if (latitude.ndim != 1 or longitude.ndim != 1
            or not np.isfinite(latitude).all() or not np.isfinite(longitude).all()
            or np.any(np.abs(latitude) > 90)):
        raise ValueError("Expected finite rectilinear CAM latitude and longitude coordinates")
    lat_bin = np.minimum(np.floor((latitude + 90) / 30).astype(int), len(LATITUDE_CENTERS) - 1)
    lon_bin = np.floor(np.mod(longitude + 180, 360) / 30).astype(int)
    boxes = lat_bin[:, None] * len(LONGITUDE_CENTERS) + lon_bin[None, :]
    domains = {name: spatial_mask(name, longitude[None, :], latitude[:, None]) for name in regions}
    return boxes, domains


@dataclass
class AodSums:
    area: float
    cam_area: float
    cam_total: float
    paired_area: float
    viirs_paired: float
    cam_paired: float
    squared_error: float


def domain_sums(domain, model_valid, paired, weights, target, model):
    available = domain & model_valid
    matched = domain & paired
    match_weights = weights[matched]
    delta = model[matched] - target[matched]
    return AodSums(
        area=weights[domain].sum(),
        cam_area=weights[available].sum(),
        cam_total=np.sum(weights[available] * model[available]),
        paired_area=match_weights.sum(),
        viirs_paired=np.sum(match_weights * target[matched]),
        cam_paired=np.sum(match_weights * model[matched]),
        squared_error=np.sum(match_weights * delta ** 2),
    )


@dataclass
class Window:
    day: str
    end_hour: int
    regions: dict
    box_area: np.ndarray
    box_viirs: np.ndarray
    box_cam: np.ndarray


def summarize_window(stamp, weights, matched, target, model, grid):
    # CIME stamps each three-hour sample at the end of its interval.
    # Subtract a second on the model calendar to assign midnight correctly.
    if stamp.minute or stamp.second or stamp.hour % 3:
        raise ValueError(f"{stamp} is outside the three-hour CAM7 history schedule")
    day = (stamp - timedelta(seconds=1)).strftime("%Y-%m-%d")
    boxes, domains = grid
    model_valid = np.isfinite(model) & (model >= 0)
    paired = matched & model_valid
    selected = boxes[paired]
    area = weights[paired]
    return Window(
        day=day, end_hour=stamp.hour or 24,
        regions={name: domain_sums(domain, model_valid, paired, weights, target, model)
                 for name, domain in domains.items()},
        box_area=np.bincount(selected, weights=area, minlength=BOX_COUNT),
        box_viirs=np.bincount(selected, weights=area * target[paired], minlength=BOX_COUNT),
        box_cam=np.bincount(selected, weights=area * model[paired], minlength=BOX_COUNT),
    )


def daily_values(windows, region):
    samples = [window.regions[region] for window in windows]
    area = sum(sample.area for sample in samples)
    cam_area = sum(sample.cam_area for sample in samples)
    paired = sum(sample.paired_area for sample in samples)
    cam_full = (sum(sample.cam_total for sample in samples) / area
                if area > 0 and np.isclose(cam_area, area, rtol=1e-10, atol=0) else None)
    if paired > 0:
        viirs = sum(sample.viirs_paired for sample in samples) / paired
        cam = sum(sample.cam_paired for sample in samples) / paired
        bias = cam - viirs
        rmse = np.sqrt(sum(sample.squared_error for sample in samples) / paired)
    else:
        viirs, cam, bias, rmse = None, None, None, None
    coverage = 100 * paired / area if area > 0 else None
    return {"cam_full": cam_full, "viirs": viirs, "cam": cam,
            "bias": bias, "rmse": rmse, "coverage": coverage}


def aod_label(value, digits=2, width=5):
    if value is None or not np.isfinite(value):
        return "--"
    for precision in range(digits, -1, -1):
        text = f"{value:.{precision}f}"
        if text.startswith("0."):
            text = text[1:]
        if len(text) <= width:
            return text
    mantissa, exponent = f"{value:.0e}".split("e")
    return f"{mantissa}e{int(exponent)}"


def print_map(title, sums, area):
    values = np.divide(sums, area, out=np.full(BOX_COUNT, np.nan), where=area > 0)
    print(title)
    print(" " * 5 + "".join(f"{lon:6d}" for lon in LONGITUDE_CENTERS))
    rows = values.reshape(len(LATITUDE_CENTERS), len(LONGITUDE_CENTERS))
    for latitude, row in zip(reversed(LATITUDE_CENTERS), rows[::-1]):
        print(f"{latitude:5d}" + "".join(f"{aod_label(value):>6}" for value in row))


def print_series(title, field, days, regions):
    print(f"\n{DIVIDER}\n{title}")
    print(f"{'UTC day':11}" + "".join(f"{COLUMN_NAMES[name]:>5}" for name in regions))
    print(DIVIDER)
    for day, values in days.items():
        print(f"{day:11}" + "".join(f"{aod_label(values[name][field], 3, 4):>5}" for name in regions))


def print_region_key(regions):
    print(f"\n{DIVIDER}\nDAILY 550 nm AOD | REGION COLUMNS")
    labels = [f"{COLUMN_NAMES[name]:4}  {REGION_DISPLAY_NAMES[name]}" for name in regions]
    for index in range(0, len(labels), 2):
        print("".join(f"{label:36}" for label in labels[index:index + 2]).rstrip())
    print("Paired means use the same CAM and VIIRS cells and times.")
    print("-- indicates missing data.")


class DailyReport:
    def __init__(self, regions, *, maps):
        self.regions = regions
        self.maps = maps
        self.days = {}
        self.reported = set()

    def add(self, window):
        self.days.setdefault(window.day, {})[window.end_hour] = window

    def show_new(self):
        complete = [day for day, windows in sorted(self.days.items())
                    if set(windows) == WINDOW_ENDS and day not in self.reported]
        if not complete:
            return
        if not self.reported:
            print_region_key(self.regions)
        values = {day: {name: daily_values(self.days[day].values(), name) for name in self.regions}
                  for day in complete}
        print_series("CAM7 AODVISdn | whole-region daily means", "cam_full", values, self.regions)
        print_series("VIIRS target | paired daily means", "viirs", values, self.regions)
        print_series("CAM7 AODVISdn | paired daily means", "cam", values, self.regions)
        latest = complete[-1]
        global_values = values[latest].get("global")
        if global_values and global_values["bias"] is not None:
            print(f"\n{latest} global paired bias {global_values['bias']:+.4f}"
                  f"  RMSE {global_values['rmse']:.4f}  Coverage {global_values['coverage']:.1f}%")
        if self.maps:
            windows = self.days[latest].values()
            area = np.sum([window.box_area for window in windows], axis=0)
            print(f"\n{DIVIDER}\n{latest} | MATCHED 550 nm AOD | 30 x 30 DEGREE BOXES\n{DIVIDER}")
            print_map("VIIRS target", np.sum([window.box_viirs for window in windows], axis=0), area)
            print()
            print_map("CAM7 AODVISdn", np.sum([window.box_cam for window in windows], axis=0), area)
            print(f"{DIVIDER}\nLatitude and longitude labels are box centers in degrees.")
        self.reported.update(complete)
