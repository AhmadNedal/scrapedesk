"""The Zillow section, against files with the layout of Zillow Research's downloads. Zillow itself is never contacted."""

import csv
import io
import os
import time

import pytest
from netsupport import Site, reply
from playwright.sync_api import expect, sync_playwright

from app import config, db, zillow
from app.files.errors import FileProblem

MONTHS = [f"{2025 + n // 12}-{n % 12 + 1:02}-28" for n in range(13)]


def table(*places, extra=("State", "Metro", "CountyName")) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["RegionID", "SizeRank", "RegionName", "RegionType", "StateName", *extra, *MONTHS])
    for number, (name, kind, state, more, values) in enumerate(places):
        writer.writerow([number, number, name, kind, state, *more, *values])
    return out.getvalue()


CITY = table(
    ("New York", "city", "NY", ("NY", "New York-Newark", "Queens County"), [100000] * 12 + [110000]),
    ("Miami", "city", "FL", ("FL", "Miami-Fort Lauderdale", "Miami-Dade County"), [200000] * 11 + [250000, 240000]),
    ("Tampa", "city", "FL", ("FL", "Tampa-St. Petersburg", "Hillsborough County"), [""] * 11 + [150000, ""]),
    ("Empty", "city", "FL", ("FL", "", ""), [""] * 13),
)
STATE = table(("California", "state", "", (), [700000] * 13), ("Texas", "state", "", (), [300000] * 13), extra=())
METRO = table(("United States", "country", "", (), [1000] * 13), ("Miami, FL", "msa", "FL", (), [2500.4] * 13), extra=())
FILES = {"City_zhvi_uc_condo": CITY, "State_zhvi_uc_condo": STATE, "Metro_zori": METRO}


def fill(folder):
    (folder / "zillow").mkdir(parents=True, exist_ok=True)
    for metric, details in zillow.METRICS.items():
        for level in details["levels"]:
            name = details["file"].format(level=level).rsplit("/", 1)[1]
            for start, text in FILES.items():
                if name.startswith(start):
                    (folder / "zillow" / name).write_text(text, encoding="utf-8")


def find(**query):
    return zillow.search(zillow.Search(**query))


def test_states_filter_and_newest_values():
    fill(config.DATA_DIR)
    everything = find()
    assert [row["region"] for row in everything["rows"]] == ["New York", "Miami", "Tampa"]
    rows = find(states=["fl"])["rows"]
    assert {row["state"] for row in rows} == {"FL"}
    miami, tampa = rows
    assert (miami["value"], miami["month"]) == (240000, "2026-01")
    assert (miami["change_1_month_percent"], miami["change_1_year_percent"]) == (-4.0, 20.0)
    assert (tampa["value"], tampa["month"], tampa["change_1_year_percent"]) == (150000, "2025-12", "")
    assert [r["region"] for r in find(sort="high")["rows"]] == ["Miami", "Tampa", "New York"]
    assert [r["region"] for r in find(text="queens")["rows"]] == ["New York"]


def test_state_and_metro_files():
    fill(config.DATA_DIR)
    states = find(level="State", states=["TX"])
    assert [(r["region"], r["state"], r["value"]) for r in states["rows"]] == [("Texas", "TX", 300000)]
    assert "county" not in states["columns"]
    assert [r["region"] for r in find(metric="rent", level="Metro")["rows"]] == ["Miami, FL"]  # not "United States"


@pytest.mark.parametrize("query", [{"states": ["XX"]}, {"metric": "rent", "level": "State"}, {"metric": "other"}])
def test_wrong_choices_are_refused(query):
    with pytest.raises(ValueError):
        zillow.Search(**query)


def test_a_file_is_downloaded_once_and_an_old_copy_survives_a_failure(monkeypatch, allow):
    answers = [(200, CITY), (200, "<html>Sorry</html>"), (500, "")]
    asked = []

    def city(handler):
        asked.append(handler.path)
        status, body = answers[min(len(asked) - 1, 2)]
        reply(handler, status, body.encode(), "text/csv")

    site = Site({"/zhvi/": city, "/robots.txt": lambda h: reply(h, 404)})
    allow(site)
    monkeypatch.setattr(zillow, "FILES", site.url)
    assert len(find()["rows"]) == len(find()["rows"]) == 3
    assert len(asked) == 1
    saved, _ = zillow.data_file("condo_value", "City")
    for _ in range(2):  # an error page, then a server error
        os.utime(saved, (time.time() - 2 * zillow.FRESH_SECONDS,) * 2)
        old = find()
        assert len(old["rows"]) == 3 and "copy saved on" in old["note"]
    assert len(asked) == 3
    saved.unlink()
    with pytest.raises(FileProblem):
        find()


def test_it_is_off_until_turned_on():
    db.init()
    assert not zillow.settings().enabled
    zillow.save(zillow.Settings(enabled=True))
    assert zillow.settings().enabled


@pytest.mark.parametrize("width", [1280, 390])
def test_the_switch_the_page_and_the_download(server, width):
    fill(server.database.parent)
    server.client.put("/api/zillow/settings", json={"auto": False})
    server.client.put("/api/zillow/settings", json={"enabled": False})
    assert server.client.post("/api/zillow/search", json={}).status_code == 409
    assert server.client.get("/api/zillow/export").status_code == 409
    problems = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": width, "height": 850})
            page.set_default_timeout(8000)
            page.on("pageerror", lambda error: problems.append(str(error)))
            page.goto(server.url + "/#/zillow")
            expect(page.locator("#view")).to_contain_text("The Zillow section is off")
            link = page.locator('a[data-nav="zillow"]')
            expect(link).to_be_hidden()
            page.goto(server.url + "/#/settings")
            page.get_by_label("Turn on the Zillow section").check()
            expect(page.locator("#view")).to_contain_text("Zillow is in the menu")
            page.reload()
            expect(page.get_by_label("Turn on the Zillow section")).to_be_checked()
            expect(link).not_to_have_attribute("hidden", "")
            page.goto(server.url + "/#/zillow/search")
            page.get_by_label("Florida (FL)").check()
            page.get_by_role("button", name="Get data").click()
            expect(page.locator("#view table tbody tr")).to_have_count(2)
            expect(page.locator("#view table")).to_contain_text("Miami")
            expect(page.locator("#view table")).not_to_contain_text("New York")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            if os.getenv("ZILLOW_SHOTS"):
                page.screenshot(path=f"{os.environ['ZILLOW_SHOTS']}/zillow-{width}.png", full_page=True)
            page.get_by_label("Download format").select_option("csv")
            with page.expect_download() as download:
                page.get_by_role("button", name="Download all rows").click()
            assert download.value.suggested_filename == "zillow-condo_value-city-2026-01.csv"
            with open(download.value.path(), encoding="utf-8-sig", newline="") as handle:
                assert [row["region"] for row in csv.DictReader(handle)] == ["Miami", "Tampa"]
            page.goto(server.url + "/#/settings")
            page.get_by_label("Turn on the Zillow section").uncheck()
            expect(link).to_be_hidden()
        finally:
            browser.close()
    assert not problems
    assert server.client.post("/api/zillow/search", json={}).status_code == 409
