"""The Zillow section: housing prices and rents by US state, from the CSV files Zillow Research publishes for download.

It reads only those files (https://www.zillow.com/research/data/). It does not open Zillow's listing pages: they are
protected against automated access and ScrapeDesk does not get around that. The section is off until the person turns it
on in General settings; while it is off the server refuses every request for it.
"""

import csv
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app import config, db
from app.files import fetch
from app.files.errors import FileProblem

FILES = "https://files.zillowstatic.com/research/public_csvs"
SOURCE = "https://www.zillow.com/research/data/"
SETTING = "zillow-settings"
FRESH_SECONDS = 24 * 3600  # Zillow publishes once a month
MONTH = re.compile(r"\d{4}-\d{2}-\d{2}")
COLUMNS = ("region", "state", "metro", "county", "city", "value", "month", "change_1_month_percent",
           "change_1_year_percent", "size_rank")
NUMBERS = ("value", "change_1_month_percent", "change_1_year_percent", "size_rank")

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky",
    "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota",
    "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
CODES = {name.lower(): code for code, name in STATES.items()}
LEVELS = {"State": "State", "Metro": "Metro area", "County": "County", "City": "City", "Zip": "ZIP code"}
# Zillow does not publish every metric for every kind of place, so each metric names its own levels.
METRICS = {
    "condo_value": {"label": "Apartment (condo) value", "unit": "USD", "levels": ("State", "Metro", "County", "City"),
                    "file": "zhvi/{level}_zhvi_uc_condo_tier_0.33_0.67_sm_sa_month.csv"},
    "home_value": {"label": "Home value, all types", "unit": "USD", "levels": ("State", "Metro", "County", "City", "Zip"),
                   "file": "zhvi/{level}_zhvi_uc_sfrcondo_tier_0.33_0.67_sm_sa_month.csv"},
    "rent": {"label": "Monthly rent", "unit": "USD per month", "levels": ("Metro", "County", "City", "Zip"),
             "file": "zori/{level}_zori_uc_sfrcondomfr_sm_month.csv"},
    "inventory": {"label": "Homes for sale", "unit": "listings", "levels": ("Metro",),
                  "file": "invt_fs/{level}_invt_fs_uc_sfrcondo_sm_month.csv"},
}
SORTS = {"size": "Largest places first", "high": "Highest value first", "low": "Lowest value first",
         "growth": "Fastest yearly growth first"}

_downloading = threading.Lock()  # one download at a time: a second click waits and then finds the saved copy


def state_codes(codes: list[str]) -> list[str]:
    codes = sorted({code.upper() for code in codes})
    if unknown := set(codes) - set(STATES):
        raise ValueError(f"Unknown state: {', '.join(sorted(unknown))}. Use two-letter codes such as CA.")
    return codes


class City(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str = Field(pattern=r"^\d{1,12}$")  # Zillow's own number: several cities share a name
    name: str = Field(min_length=1, max_length=100)
    state: str = Field(pattern=r"^[A-Z]{2}$")


class Settings(BaseModel):
    """The switch, and how the saved table (app/zillow_updates.py) is kept."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    auto: bool = True
    every_hours: int = Field(default=7 * 24, ge=1, le=365 * 24)
    keep_days: int = Field(default=365, ge=0, le=3650)  # 0 keeps everything
    metrics: list[Literal["condo_value", "home_value", "rent"]] = Field(default=["condo_value"], min_length=1, max_length=3)
    states: list[str] = Field(default=[], max_length=len(STATES))  # every city in these states ...
    cities: list[City] = Field(default=[], max_length=500)  # ... and these cities; both empty means the whole country

    @model_validator(mode="after")
    def check(self):
        self.states = state_codes(self.states)
        self.metrics = [key for key in METRICS if key in self.metrics]
        self.cities = list({city.id: city for city in self.cities}.values())
        if self.auto and self.keep_days and self.keep_days * 24 < self.every_hours:
            raise ValueError("Data would be deleted before the next update. Keep it at least as long as the time "
                             "between updates.")
        return self


class Saved(BaseModel):
    """What to show from the saved table."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    metric: Literal["condo_value", "home_value", "rent"] = "condo_value"
    state: str = Field(default="", pattern=r"^([A-Z]{2})?$")
    month: str = Field(default="", pattern=r"^(\d{4}-\d{2})?$")  # empty means the newest month of each place
    text: str = Field(default="", max_length=100)
    sort: Literal["size", "high", "low", "growth"] = "size"


class Search(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    metric: Literal["condo_value", "home_value", "rent", "inventory"] = "condo_value"
    level: Literal["State", "Metro", "County", "City", "Zip"] = "City"
    states: list[str] = Field(default=[], max_length=len(STATES))  # empty means every state
    text: str = Field(default="", max_length=100)
    sort: Literal["size", "high", "low", "growth"] = "size"

    @model_validator(mode="after")
    def check(self):
        self.states = state_codes(self.states)
        if self.level not in METRICS[self.metric]["levels"]:
            offered = ", ".join(LEVELS[level] for level in METRICS[self.metric]["levels"])
            raise ValueError(f"Zillow data for this metric is available by: {offered}.")
        return self


def settings() -> Settings:
    if not config.DB_PATH.exists():
        return Settings()
    saved = db.meta_get(SETTING)
    return Settings.model_validate_json(saved) if saved else Settings()


def save(selected: Settings) -> None:
    db.meta_set(SETTING, selected.model_dump_json())


def options() -> dict:
    return {"metrics": [{"key": key, "label": m["label"], "unit": m["unit"], "levels": m["levels"]}
                        for key, m in METRICS.items()],
            "levels": LEVELS, "states": STATES, "sorts": SORTS, "source": SOURCE}


# ---------------------------------------------------------------- getting the file

def data_file(metric: str, level: str, max_age: float = FRESH_SECONDS) -> tuple[Path, str]:
    """The saved copy of one Zillow file, downloaded when it is missing or older than `max_age` seconds, and a note if
    it is out of date."""
    address = f"{FILES}/{METRICS[metric]['file'].format(level=level)}"
    folder = config.DATA_DIR / "zillow"
    saved = folder / address.rsplit("/", 1)[1]
    with _downloading:
        if saved.is_file() and time.time() - saved.stat().st_mtime < max_age:
            return saved, ""
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder) as work:
            try:
                downloaded = fetch.download(address, Path(work)).path
                header(downloaded)  # never replace a good copy with an error page
                shutil.copyfile(downloaded, saved.with_suffix(".new"))
                os.replace(saved.with_suffix(".new"), saved)
            except FileProblem as problem:
                if saved.is_file():
                    day = time.strftime("%Y-%m-%d", time.localtime(saved.stat().st_mtime))
                    return saved, f"Zillow could not be reached, so this is the copy saved on {day}. {problem}"
                raise
    return saved, ""


def delete_files(max_age: float) -> None:
    """Delete downloaded files older than `max_age` seconds."""
    with _downloading:
        for path in (config.DATA_DIR / "zillow").glob("*.csv"):
            try:
                if time.time() - path.stat().st_mtime > max_age:
                    path.unlink()
            except OSError:
                pass  # in use by a search on Windows: the next cleaning gets it


def header(path: Path) -> list[str]:
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as handle:
        names = next(csv.reader(handle), [])
    if not {"RegionName", "RegionType"} <= set(names) or not any(MONTH.fullmatch(name) for name in names):
        raise FileProblem("Zillow's file does not look as expected. Zillow may have changed its format.", "format")
    return names


# ---------------------------------------------------------------- reading it

def number(text: str | None) -> float | None:
    try:
        value = float(text or "")
    except ValueError:
        return None
    return value if value == value and abs(value) != float("inf") else None


def change(now: float, before: float | None) -> float | None:
    return round((now / before - 1) * 100, 1) if before else None


def state_of(row: dict) -> str:
    if row.get("RegionType") == "state":
        return CODES.get((row.get("RegionName") or "").lower(), "")
    return row.get("State") or row.get("StateName") or ""


def places(path: Path, level: str) -> Iterator[dict]:
    """Every US place in a file, with its newest value."""
    months = sorted(name for name in header(path) if MONTH.fullmatch(name))
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as handle:
        for row in csv.DictReader(handle):
            state = state_of(row)
            last = next((i for i in range(len(months) - 1, -1, -1) if number(row.get(months[i])) is not None), None)
            if state not in STATES or last is None:  # the first also skips the "United States" row
                continue
            value = number(row[months[last]])
            rank = number(row.get("SizeRank"))
            found = {"region_id": row.get("RegionID") or "", "region": row["RegionName"], "state": state,
                     "metro": row.get("Metro") or "",
                     "county": (row["RegionName"] if level == "County" else row.get("CountyName")) or "",
                     "city": row.get("City") or "", "value": round(value), "month": months[last][:7],
                     "change_1_month_percent": change(value, number(row.get(months[last - 1])) if last >= 1 else None),
                     "change_1_year_percent": change(value, number(row.get(months[last - 12])) if last >= 12 else None),
                     "size_rank": None if rank is None else int(rank)}
            yield {name: "" if value is None else value for name, value in found.items()}


def search(query: Search) -> dict:
    """The newest value of every matching place. Raises FileProblem when the data cannot be read."""
    path, note = data_file(query.metric, query.level)
    newest = max(name for name in header(path) if MONTH.fullmatch(name))
    wanted, text = set(query.states), query.text.lower()
    rows = [row for row in places(path, query.level)
            if (not wanted or row["state"] in wanted)
            and (not text or any(text in row[name].lower() for name in ("region", "state", "metro", "county", "city")))]
    order = {"size": lambda r: (r["size_rank"] == "", r["size_rank"] or 0),
             "high": lambda r: -r["value"], "low": lambda r: r["value"],
             "growth": lambda r: (r["change_1_year_percent"] == "", -(r["change_1_year_percent"] or 0))}
    rows.sort(key=order[query.sort])
    unused = {"State": {"metro", "county", "city"}, "Metro": {"metro", "county", "city"}, "County": {"county", "city"},
              "City": {"city"}, "Zip": set()}[query.level]
    columns = [name for name in COLUMNS if name not in unused]
    return {"columns": columns, "rows": [{name: row[name] for name in columns} for row in rows], "note": note,
            "month": newest[:7], "unit": METRICS[query.metric]["unit"], "source": SOURCE}


def find_cities(text: str, metrics: list[str], limit: int = 30) -> list[dict]:
    """Cities whose name contains `text`, largest first, from the files of the given metrics."""
    found = {}
    for metric in metrics:
        path, _ = data_file(metric, "City")
        for row in places(path, "City"):
            if text.lower() in row["region"].lower():
                found.setdefault(row["region_id"], row)
    best = sorted(found.values(), key=lambda r: (not r["region"].lower().startswith(text.lower()),
                                                 r["size_rank"] == "", r["size_rank"] or 0))
    return [{"id": r["region_id"], "name": r["region"], "state": r["state"], "county": r["county"]} for r in best[:limit]]
