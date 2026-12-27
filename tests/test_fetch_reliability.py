"""Pages that load, but used to give no data: slow requests, long page headers, and words that only sound like a bot check."""

import time

import pytest
from netsupport import Site, probe, reply

from app import netguard
from app.engine import smart
from app.engine.detect import detect
from app.engine.extract import looks_js_rendered, looks_like_challenge

CARDS = "".join(f'<article class="card"><h3>Product {n}</h3><b class="price">${n}.50</b><a href="/p/{n}">Item {n}</a>'
                "</article>" for n in range(1, 13))
MORE = CARDS.replace("Product ", "Extra ")
FILL = ('<script>fetch("/data").then(r => r.text()).then(t => document.getElementById("%s").innerHTML = t)</script>')
HEADER = "<header>" + "Welcome to our store. Free delivery and easy returns. " * 6 + "</header>"


def page(body: str) -> bytes:
    return f"<!doctype html><html><head><title>Shop</title></head><body>{body}</body></html>".encode()


def later(seconds: float, body: str):
    def route(handler):
        time.sleep(seconds)
        reply(handler, 200, body.encode())
    return route


@pytest.fixture
def site():
    made = []

    def make(routes):
        made.append(Site(routes))
        return made[-1]
    yield make
    for each in made:
        each.stop()


def items(result: dict) -> int:
    assert not result["error"], result
    found = detect(result["page"]["html"], result["page"]["url"])
    return found[0]["count"] if found else 0


@pytest.mark.parametrize("seconds", [2, 6])
def test_browser_mode_waits_for_a_slow_data_request(site, seconds):
    shop = site({"/": lambda h: reply(h, 200, page('<div id="root">Loading</div>' + FILL % "root")),
                 "/data": later(seconds, CARDS)})
    # 30 seconds is the application's default; the test helper normally shortens it to 5
    assert items(probe({"mode": "browser", "start_url": shop.url + "/"}, allow=[shop.allow],
                       env={"REQUEST_TIMEOUT": "30"})) == 12


def test_browser_mode_waits_for_slow_data_after_a_scroll(site):
    script = ('<script>let done; addEventListener("scroll", () => { if (done) return; done = 1; fetch("/data")'
              '.then(r => r.text()).then(t => document.querySelector("#list").innerHTML = t); });</script>')
    shop = site({"/": lambda h: reply(h, 200, page('<div id="list">' + CARDS + '</div><div style="height:3000px"></div>' + script)),
                 "/data": later(3, MORE)})
    result = probe({"mode": "browser", "start_url": shop.url + "/", "scroll_times": 1}, allow=[shop.allow])
    assert items(result) == 12 and "Extra 12" in result["page"]["html"]


def test_a_request_that_never_ends_does_not_hold_the_page_forever(site):
    shop = site({"/": lambda h: reply(h, 200, page(CARDS + '<script>fetch("/data")</script>')), "/data": later(60, "")})
    result = probe({"mode": "browser", "start_url": shop.url + "/"}, allow=[shop.allow])
    assert items(result) == 12 and result["seconds"] < 45


@pytest.mark.parametrize("body", [
    HEADER + '<div id="root"></div><script src="/app.js"></script>',
    HEADER + '<div id="app"><p>Loading...</p></div><script src="/app.js"></script>',
    HEADER + "<main></main><script src='/app.js'></script>",
    HEADER + '<div id="results"></div><script src="/app.js"></script>',
])
def test_smart_mode_uses_the_browser_when_only_the_content_area_is_empty(body):
    assert smart.decide(200, "text/html", "https://shop.example/list", page(body).decode()).mode == "browser"


def test_server_rendered_text_stays_in_fast_mode():
    body = HEADER + '<div id="root"><p>' + "A long article. " * 40 + "</p></div><script></script>"
    assert not looks_js_rendered(page(body).decode())
    assert smart.decide(200, "text/html", "https://shop.example/text", page(body).decode()).mode == "http"


@pytest.mark.parametrize("extra", ["<footer>Before you comment we verify you are human.</footer>",
                                   '<script src="https://ct.captcha-delivery.com/c.js"></script>'])
def test_a_page_with_content_is_not_a_bot_check(extra):
    html = page(CARDS + extra).decode()
    assert not looks_like_challenge(html)
    assert smart.decide(200, "text/html", "https://shop.example/list", html).classification == "list"


@pytest.mark.parametrize("body", [
    "<h1>shop.example</h1><p>Verify you are human by completing the action below.</p><a href='/help'>Help</a>",
    '<p>Please enable JS</p><script src="https://ct.captcha-delivery.com/c.js"></script>',
    '<p>Checking your browser</p><script>window._cf_chl_opt = {}</script>' + CARDS,
    '<nav>' + '<a href="/x">x</a>' * 9 + "</nav><p>Verify you are human</p>",
])
def test_a_real_bot_check_still_stops(body):
    html = page(body).decode()
    assert looks_like_challenge(html)
    assert smart.decide(200, "text/html", "https://shop.example/list", html).classification == "blocked"


def test_a_placeholder_address_from_a_vpn_is_refused_and_explained():
    with pytest.raises(netguard.BlockedDestination, match="VPN"):
        netguard.vet("shop.example.com", 443, ["198.18.0.7"])
    with pytest.raises(netguard.BlockedDestination) as other:
        netguard.vet("shop.example.com", 443, ["10.0.0.7"])
    assert "VPN" not in other.value.message
