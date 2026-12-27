"""Keeps the saved Zillow table up to date: updates it on the person's timetable and deletes what is too old.

A background thread does the work while ScrapeDesk is open. An update that came due while it was closed runs shortly
after the next start. Each place has one saved row per month, so repeated updates do not pile up copies.
"""

import json
import logging
import threading
import time

from app import db, zillow
from app.files.errors import FileProblem

log = logging.getLogger("scrapedesk")

STATE = "zillow-state"
RETRY_HOURS = 1  # after a failed update, unless the person's own period is shorter
REUSE_SECONDS = 600  # a file this new is not downloaded again
CHECK_SECONDS = 2
CLEAN_SECONDS = 60
COLUMNS = ("metric", "region_id", "region", "state", "metro", "county", "value", "month", "change_1_month_percent",
           "change_1_year_percent", "size_rank")
SHOWN = [*COLUMNS[2:], "updated_at"]
ORDER = {"size": "size_rank IS NULL, size_rank", "high": "value DESC", "low": "value",
         "growth": "change_1_year_percent IS NULL, change_1_year_percent DESC"}


# ---------------------------------------------------------------- what happened and what is next

def state() -> dict:
    saved = db.meta_get(STATE)
    return {"updated_at": None, "next_at": None, "status": "", "message": "", **(json.loads(saved) if saved else {})}


def remember(**changes) -> None:
    db.meta_set(STATE, json.dumps({**state(), **changes}))


def settings_changed(before: zillow.Settings, after: zillow.Settings) -> None:
    """Plan the next update after the settings were saved."""
    if not (after.enabled and after.auto):
        remember(next_at=None)
        return
    last = state()["updated_at"]
    same_data = (before.metrics, before.states, before.cities) == (after.metrics, after.states, after.cities)
    if last and same_data:
        remember(next_at=max(db.now(), later(last, after.every_hours)))
    else:
        remember(next_at=db.now())


def later(moment: str, hours: int) -> str:
    return (db.datetime.fromisoformat(moment) + db.timedelta(hours=hours)).isoformat(timespec="seconds")


# ---------------------------------------------------------------- the saved table

def store(metric: str, rows: list[dict]) -> None:
    """Save rows. A row for the same place and month is replaced."""
    names = ", ".join((*COLUMNS, "updated_at"))
    moment = db.now()
    with db.connect() as connection:
        connection.executemany(
            f"INSERT OR REPLACE INTO zillow_rows ({names}) VALUES ({', '.join('?' * (len(COLUMNS) + 1))})",
            [(metric, *(None if row[name] == "" and name in zillow.NUMBERS else row[name] for name in COLUMNS[1:]), moment)
             for row in rows])


def clean(keep_days: int) -> int:
    """Delete saved rows and downloaded files that were last updated more than `keep_days` ago. 0 keeps everything."""
    if not keep_days:
        return 0
    with db.connect() as connection:
        deleted = connection.execute("DELETE FROM zillow_rows WHERE updated_at < ?",
                                     (db.now(-keep_days * 24 * 60),)).rowcount
    zillow.delete_files(keep_days * 86400)
    return deleted


def chosen(selected: zillow.Settings) -> tuple[str, list]:
    """The SQL condition for the places chosen in the settings."""
    parts, values = [], []
    if selected.states:
        parts.append(f"state IN ({', '.join('?' * len(selected.states))})")
        values += selected.states
    if selected.cities:
        parts.append(f"region_id IN ({', '.join('?' * len(selected.cities))})")
        values += [city.id for city in selected.cities]
    return f"({' OR '.join(parts)})" if parts else "1", values


def saved_rows(query: zillow.Saved, limit: int | None = None, offset: int = 0) -> dict:
    """Saved rows for the places chosen in the settings: the newest month of each place, or one given month."""
    places, values = chosen(zillow.settings())
    where, values = f"metric = ? AND {places}", [query.metric, *values]
    with db.connect() as connection:
        months = [row[0] for row in connection.execute(
            f"SELECT DISTINCT month FROM zillow_rows WHERE {where} ORDER BY month DESC", values)]
        states = [row[0] for row in connection.execute(
            f"SELECT DISTINCT state FROM zillow_rows WHERE {where} ORDER BY state", values)]
        if query.month:
            where += " AND month = ?"
            values.append(query.month)
        else:
            where += (" AND month = (SELECT MAX(month) FROM zillow_rows AS other WHERE other.metric = zillow_rows.metric"
                      " AND other.region_id = zillow_rows.region_id)")
        if query.state:
            where += " AND state = ?"
            values.append(query.state)
        if query.text:
            pattern = "%" + query.text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where += " AND (region LIKE ? ESCAPE '\\' OR county LIKE ? ESCAPE '\\' OR metro LIKE ? ESCAPE '\\')"
            values += [pattern] * 3
        total = connection.execute(f"SELECT COUNT(*) FROM zillow_rows WHERE {where}", values).fetchone()[0]
        found = connection.execute(
            f"SELECT {', '.join(SHOWN)} FROM zillow_rows WHERE {where} ORDER BY {ORDER[query.sort]}, region, region_id, month"
            " LIMIT ? OFFSET ?", [*values, -1 if limit is None else limit, offset]).fetchall()
    rows = [{name: "" if value is None else value for name, value in dict(row).items()} for row in found]
    return {"columns": SHOWN, "rows": rows, "total": total, "months": months, "states": states,
            "unit": zillow.METRICS[query.metric]["unit"], "source": zillow.SOURCE}


# ---------------------------------------------------------------- updating

def update() -> None:
    """Fetch every chosen metric once and record how it went. A failure leaves the rows already saved untouched."""
    selected = zillow.settings()
    states, cities = set(selected.states), {city.id for city in selected.cities}
    problems, count = [], 0
    for metric in selected.metrics:
        label = zillow.METRICS[metric]["label"]
        try:
            path, note = zillow.data_file(metric, "City", REUSE_SECONDS)
            if note:  # only the old copy is there: keep the saved rows as they are, with their own date
                raise FileProblem(note)
            rows = [row for row in zillow.places(path, "City")
                    if not (states or cities) or row["state"] in states or row["region_id"] in cities]
        except FileProblem as problem:
            problems.append(f"{label}: {problem}")
            continue
        if not zillow.settings().enabled:  # switched off during the download
            return
        store(metric, rows)
        count += len(rows)
        if not rows:
            problems.append(f"{label}: Zillow has no figures for the chosen places.")
    failed = bool(problems) and not count
    current = zillow.settings()  # the period may have been changed meanwhile
    hours = min(current.every_hours, RETRY_HOURS) if failed else current.every_hours
    # Settings saved while this ran ask for another update right away; do not overwrite that.
    replan = (current.metrics, current.states, current.cities) == (selected.metrics, selected.states, selected.cities)
    changes = {"status": "failed" if failed else "partial" if problems else "completed",
               "message": " ".join(problems) or f"{count:,} rows updated."}
    if not failed:
        changes["updated_at"] = db.now()
    if not (current.enabled and current.auto):
        changes["next_at"] = None
    elif replan:
        changes["next_at"] = later(db.now(), hours)
    remember(**changes)


class Updater:
    def __init__(self):
        self.halt = threading.Event()
        self.asked = threading.Event()
        self.working = False
        self.cleaned = 0.0
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.halt.clear()
        self.asked.clear()
        self.cleaned = 0.0
        self.thread = threading.Thread(target=self._loop, daemon=True, name="zillow-updates")
        self.thread.start()

    def shutdown(self) -> None:
        self.halt.set()
        if self.thread:
            self.thread.join(timeout=5)

    def ask(self) -> None:
        self.asked.set()

    @property
    def running(self) -> bool:
        return self.working or self.asked.is_set()

    def _loop(self) -> None:
        while not self.halt.wait(CHECK_SECONDS):
            try:
                self.tick()
            except Exception:
                log.exception("Zillow update error")
                try:  # wait before the next try instead of repeating the error every few seconds
                    remember(status="failed", message="The update stopped unexpectedly. See the application log.",
                             next_at=db.now(RETRY_HOURS * 60) if zillow.settings().auto else None)
                except Exception:
                    log.exception("Zillow state could not be saved")

    def tick(self) -> None:
        selected = zillow.settings()
        if not selected.enabled:
            self.asked.clear()
            return
        due = selected.auto and (state()["next_at"] or "") <= db.now()
        if self.asked.is_set() or due:
            self.working = True
            self.asked.clear()
            try:
                update()
            finally:
                self.working = False
        if time.monotonic() - self.cleaned >= CLEAN_SECONDS or not self.cleaned:
            self.cleaned = time.monotonic()
            clean(zillow.settings().keep_days)


def status(updater: Updater) -> dict:
    return {**state(), "running": updater.running}
