"""The saved Zillow table: updates on a timetable, chosen places, deletion of old data, and its two pages.
Zillow itself is never contacted: files with its layout are put where a download would be saved."""

import os
import time

import pytest
from playwright.sync_api import expect, sync_playwright
from test_zillow import fill

from app import config, db, zillow, zillow_updates
from app.files.errors import FileProblem

NEW_YORK, MIAMI, TAMPA = "0", "1", "2"  # the numbers in the RegionID column


@pytest.fixture
def ready():
    db.init()
    fill(config.DATA_DIR)

    def choose(**settings):
        before = zillow.settings()
        after = zillow.Settings(enabled=True, **settings)
        zillow.save(after)
        zillow_updates.settings_changed(before, after)
        return zillow_updates.Updater()
    return choose


def names(**query):
    return [row["region"] for row in zillow_updates.saved_rows(zillow.Saved(**query))["rows"]]


def age(days, where="1"):
    with db.connect() as connection:
        connection.execute(f"UPDATE zillow_rows SET updated_at = ? WHERE {where}", (db.now(-days * 1440),))


def test_an_update_runs_when_due_and_plans_the_next(ready):
    updater = ready(every_hours=6)
    updater.tick()
    assert names() == ["New York", "Miami", "Tampa"]
    state = zillow_updates.state()
    assert state["status"] == "completed"
    assert db.now(6 * 60 - 1) <= state["next_at"] <= db.now(6 * 60)
    age(1)
    updater.tick()  # not due yet
    assert all(row["updated_at"] < db.now(-60) for row in zillow_updates.saved_rows(zillow.Saved())["rows"])
    zillow_updates.remember(next_at=db.now(-1))  # its time has come, or it came while the app was closed
    updater.tick()
    result = zillow_updates.saved_rows(zillow.Saved())
    assert result["total"] == 3 and all(row["updated_at"] > db.now(-5) for row in result["rows"])  # replaced, not doubled


def test_only_the_chosen_places_are_collected(ready):
    ready(cities=[{"id": MIAMI, "name": "Miami", "state": "FL"}]).tick()
    assert names() == ["Miami"]
    ready(states=["ny"], cities=[{"id": TAMPA, "name": "Tampa", "state": "FL"}]).tick()
    assert names() == ["New York", "Tampa"]  # a whole state and one more city; Miami's saved row is not shown any more
    assert names(state="FL") == ["Tampa"] and names(text="QUEENS") == ["New York"] and names(text="%") == []
    assert names(sort="high") == ["Tampa", "New York"] and names(month="2026-01") == ["New York"]


def test_changed_settings_move_the_next_update(ready):
    ready(every_hours=24).tick()
    ready(every_hours=48)
    assert zillow_updates.state()["next_at"] > db.now(47 * 60)
    ready(every_hours=48, states=["FL"])  # other places: now
    assert zillow_updates.state()["next_at"] <= db.now()
    ready(auto=False)
    assert zillow_updates.state()["next_at"] is None


def test_without_automatic_updates_only_a_request_updates(ready):
    updater = ready(auto=False)
    updater.tick()
    assert names() == []
    updater.ask()
    updater.tick()
    assert len(names()) == 3 and not updater.running


def test_nothing_happens_while_the_section_is_off(ready, monkeypatch):
    updater = ready()
    zillow.save(zillow.Settings(enabled=False))
    monkeypatch.setattr(zillow, "data_file", lambda *a: pytest.fail("Zillow was contacted"))
    updater.ask()
    updater.tick()
    assert not updater.running


def test_a_failed_update_keeps_the_rows_and_tries_again_soon(ready, monkeypatch):
    updater = ready(every_hours=72)
    updater.tick()
    good = zillow_updates.state()["updated_at"]

    def broken(*args):
        raise FileProblem("Zillow did not answer.")

    monkeypatch.setattr(zillow, "data_file", broken)
    updater.ask()
    updater.tick()
    state = zillow_updates.state()
    assert state["status"] == "failed" and "did not answer" in state["message"] and state["updated_at"] == good
    assert state["next_at"] <= db.now(60) and len(names()) == 3


def test_old_rows_and_files_are_deleted(ready):
    ready(keep_days=30, every_hours=24).tick()
    age(31, f"region_id = '{TAMPA}'")
    saved = next((config.DATA_DIR / "zillow").glob("City_zhvi_uc_condo*.csv"))
    os.utime(saved, (time.time() - 31 * 86400,) * 2)
    assert zillow_updates.clean(0) == 0 and saved.exists()  # 0 keeps everything
    zillow_updates.Updater().tick()  # the background thread does it by itself
    assert names() == ["New York", "Miami"] and not saved.exists()


@pytest.mark.parametrize("wrong", [{"every_hours": 0}, {"every_hours": 48, "keep_days": 1}, {"metrics": []}, {"states": ["XX"]},
                                   {"metrics": ["inventory"]}, {"cities": [{"id": "1 OR 1", "name": "x", "state": "FL"}]}])
def test_wrong_settings_are_refused(wrong):
    with pytest.raises(ValueError):
        zillow.Settings(**wrong)


@pytest.mark.parametrize("width", [1280, 390])
def test_the_two_pages(server, width):
    fill(server.database.parent)
    server.client.put("/api/zillow/settings", json={"enabled": False, "cities": [], "states": [], "auto": False,
                                                    "metrics": ["condo_value"]})
    with server.connect() as connection:
        connection.execute("DELETE FROM zillow_rows")
    assert server.client.get("/api/zillow/data").status_code == 409
    assert server.client.post("/api/zillow/update").status_code == 409
    problems = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": width, "height": 850})
            page.set_default_timeout(10000)
            page.on("pageerror", lambda error: problems.append(str(error)))
            page.goto(server.url + "/#/zillow/settings")
            page.get_by_label("Turn on the Zillow section").check()
            expect(page.locator("#view")).to_contain_text("Zillow is in the menu")
            page.get_by_label("Update automatically").check()
            page.get_by_label("Update every").fill("3")
            page.get_by_label("Delete after (days)").fill("2")
            page.get_by_label("City name").fill("mia")
            page.get_by_role("button", name="Find city").click()
            page.get_by_role("button", name="+ Miami, FL").click()
            page.get_by_role("button", name="Save settings").click()
            expect(page.locator(".problem")).to_contain_text("deleted before the next update")
            page.get_by_label("Delete after (days)").fill("90")
            page.get_by_role("button", name="Save settings").click()
            expect(page.locator("#view")).to_contain_text("The next update follows the new settings")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            if os.getenv("ZILLOW_SHOTS"):
                page.screenshot(path=f"{os.environ['ZILLOW_SHOTS']}/settings-{width}.png", full_page=True)
            page.reload()
            expect(page.get_by_label("Update every")).to_have_value("3")
            expect(page.get_by_role("button", name="Remove Miami, FL")).to_be_visible()
            saved = server.client.get("/api/zillow/settings").json()
            assert (saved["enabled"], saved["every_hours"], saved["keep_days"]) == (True, 72, 90)

            page.goto(server.url + "/#/zillow")  # the first update runs by itself and its rows appear
            rows = page.locator("#view table tbody tr")
            expect(rows).to_have_count(1, timeout=25000)
            expect(rows).to_contain_text("Miami")
            expect(page.locator("#view")).to_contain_text("next update")
            server.client.put("/api/zillow/settings", json={"cities": [], "states": ["FL"]})
            expect(rows).to_have_count(2, timeout=30000)  # an open page follows an update it did not start
            page.get_by_role("button", name="Update now").click()
            expect(page.get_by_role("button", name="Update now")).to_be_enabled(timeout=15000)
            page.get_by_label("Order").select_option("low")
            expect(rows.first).to_contain_text("Tampa")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            if os.getenv("ZILLOW_SHOTS"):
                page.screenshot(path=f"{os.environ['ZILLOW_SHOTS']}/data-{width}.png", full_page=True)
            with page.expect_download() as download:
                page.get_by_role("button", name="Download all rows").click()
            assert download.value.suggested_filename == "zillow-condo_value-saved.csv"
        finally:
            browser.close()
            server.client.put("/api/zillow/settings", json={"enabled": False, "states": []})
    assert not problems


def test_the_switch_in_general_settings_keeps_the_other_settings(server):
    server.client.put("/api/zillow/settings", json={"every_hours": 30, "auto": False})
    server.client.put("/api/zillow/settings", json={"enabled": False})
    assert server.client.get("/api/zillow/settings").json()["every_hours"] == 30
    wrong = server.client.put("/api/zillow/settings", json={"every_hours": -1})
    assert wrong.status_code == 422 and wrong.json()["detail"][0]["loc"] == ["body", "every_hours"]
