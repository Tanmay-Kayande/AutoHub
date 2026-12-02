"""Nissan adapter against offline fixtures.

``tests/fixtures/nissan/brochures.html`` and ``prices.html`` are the model blocks of
``www.nissan.in/vehicles/brochures.html`` and the price section of
``www.nissan.in/prices-list.html`` as served on 2026-12-02, with scripts, images and inline
styles removed. ``expected.json`` maps each brochure URL to [model hint, title], read from
the page.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from autohub.ingestion.adapters import registry
from autohub.ingestion.adapters.base import AdapterError, DiscoveryResult
from autohub.ingestion.adapters.nissan import (
    NissanAdapter,
    brochure_stem,
    layout_group_from_stem,
    model_hint_from_heading,
    prices_from_page,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "nissan"
LISTING = "https://www.nissan.in/vehicles/brochures.html"
PRICES = "https://www.nissan.in/prices-list.html"
CDN = "https://www-asia.nissan-cdn.net/content/dam/Nissan/in/brochures"
EXPECTED: dict[str, list[str]] = json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))

# Links the adapter must ignore: a duplicate with a cache-buster, an off-domain copy and a
# PDF outside the brochure folder.
NOISE = (
    f'<h2 class="heading"><span>Nissan X-Trail</span></h2>'
    f'<a href="{CDN}/Nissan-X-Trail-Launch-Brochure.pdf?v=2">Download Brochure</a>'
    '<a href="https://cdn.example.net/content/dam/Nissan/in/brochures/Fake.pdf">Download Brochure</a>'
    '<a href="//www-asia.nissan-cdn.net/content/dam/Nissan/in/legal/Privacy-Policy.pdf">Privacy</a>'
)


class FixtureFetcher:
    def __init__(self, html: str | None = None, prices: str | None = None, error: AdapterError | None = None):
        self.plain: list[str] = []
        self._html = (
            html if html is not None else _read("brochures.html").replace("</body>", NOISE + "</body>")
        )
        self._prices = prices if prices is not None else _read("prices.html")
        self._error = error

    @property
    def pages_visited(self) -> int:
        return len(self.plain)

    def get_html(self, url: str) -> str:
        self.plain.append(url)
        if self._error is not None:
            raise self._error
        if url == LISTING:
            return self._html
        if url == PRICES:
            return self._prices
        raise AdapterError("fetch", url, "HTTP 404")

    def get_rendered_html(self, url: str) -> str:
        raise AssertionError("the Nissan pages are server-rendered; no browser is needed")


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture()
def result() -> DiscoveryResult:
    return NissanAdapter().discover(FixtureFetcher())


def test_returns_every_brochure_once(result: DiscoveryResult) -> None:
    assert len(EXPECTED) == 5
    assert [b.source_url for b in result.brochures] == sorted(EXPECTED)


def test_model_hint_and_title(result: DiscoveryResult) -> None:
    assert {b.source_url: [b.model_hint, b.title] for b in result.brochures} == EXPECTED


def test_every_brochure_is_its_own_primary_layout(result: DiscoveryResult) -> None:
    assert len({b.layout_group for b in result.brochures}) == 5
    assert all(b.is_primary_layout and b.brand == "Nissan" for b in result.brochures)
    assert all(b.source_page_url == LISTING for b in result.brochures)


def test_off_domain_link_is_reported_and_other_pdfs_ignored(result: DiscoveryResult) -> None:
    assert [(e.stage, e.url.split("/")[2]) for e in result.errors] == [("scope", "cdn.example.net")]
    assert not any("Privacy" in b.source_url or "?" in b.source_url for b in result.brochures)


def test_model_prices_span_every_variant_row(result: DiscoveryResult) -> None:
    prices = {p.model_hint: (p.price_min, p.price_max) for p in result.prices}
    assert prices == {
        "Tekton": (Decimal(1_049_000), Decimal(1_879_000)),
        # "908,500" is how the site prints the Tekna Launch Edition EZ Shift.
        "Gravite": (Decimal(573_400), Decimal(908_500)),
        # The KURO Special Edition table (7,85,000 .. 9,99,400) is part of the Magnite range.
        "Magnite": (Decimal(569_400), Decimal(1_099_000)),
    }
    assert all(p.brand == "Nissan" and p.source_url == PRICES for p in result.prices)


def test_cng_pack_tables_are_not_prices() -> None:
    page = (
        '<h2 class="heading"><span>Nissan Gravite</span></h2>'
        "<table><tr><td>CNG Pack Pricing</td><td>Amount</td><td>Total Amount</td></tr>"
        "<tr><td>CNG Kit Cost</td><td>27375</td><td>3,23,030</td></tr></table>"
    )
    assert prices_from_page(page, PRICES) == []


def test_plain_http_only_listing_then_price_list() -> None:
    fetcher = FixtureFetcher()
    result = NissanAdapter().discover(fetcher)
    assert fetcher.plain == [LISTING, PRICES]
    assert result.pages_visited == 2


def test_price_list_failure_is_reported_and_brochures_still_returned() -> None:
    class NoPrices(FixtureFetcher):
        def get_html(self, url: str) -> str:
            if url == PRICES:
                self.plain.append(url)
                raise AdapterError("fetch", url, "HTTP 503")
            return super().get_html(url)

    result = NissanAdapter().discover(NoPrices())
    assert len(result.brochures) == 5 and result.prices == []
    assert ("fetch", PRICES) in [(e.stage, e.url) for e in result.errors]


def test_fetch_failure_is_returned_as_data() -> None:
    result = NissanAdapter().discover(FixtureFetcher(error=AdapterError("tls", LISTING, "bad certificate")))
    assert result.brochures == [] and [e.stage for e in result.errors] == ["tls"]
    assert result.pages_visited == 1


def test_page_without_brochure_links_is_flagged_as_a_layout_change() -> None:
    result = NissanAdapter().discover(FixtureFetcher(html="<h2>Brochures</h2><p>Coming soon</p>", prices=""))
    assert result.brochures == []
    assert [(e.stage, "no brochure links" in e.message) for e in result.errors] == [("parse", True)]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"{CDN}/2026/FINAL-TEKTON-BROCHURE.pdf", "FINAL-TEKTON-BROCHURE"),
        (f"{CDN}/38050825_Nissan%20Magnite_Kuro-Launch-Brochure-WEB.pdf", "38050825_Nissan Magnite_Kuro-Launch-Brochure-WEB"),
        ("https://www-asia.nissan-cdn.net/content/dam/Nissan/in/legal/Privacy-Policy.pdf", None),
        ("https://www-asia.nissan-cdn.net/content/dam/Nissan/gb/brochures/Qashqai.pdf", None),  # not India
        (f"{CDN}/2026/Tekton.jpg", None),
    ],
)  # fmt: skip
def test_brochure_stem(url: str, expected: str | None) -> None:
    assert brochure_stem(url) == expected


def test_layout_group_from_stem() -> None:
    assert layout_group_from_stem("38050825_Nissan Magnite_Kuro-Launch-Brochure-WEB") == (
        "38050825-nissan-magnite-kuro-launch-brochure-web"
    )


@pytest.mark.parametrize(
    ("heading", "expected"),
    [
        ("All-New Nissan Tekton", "Tekton"),
        ("New Nissan Gravite", "Gravite"),
        ("Nissan Magnite", "Magnite"),
        ("New Nissan Magnite", "Magnite"),
        ("Magnite KURO Special Edition", "Magnite"),
        ("Nissan Magnite Kuro Special Edition", "Magnite"),
        ("Nissan X-Trail", "X-Trail"),
        ("Nissan", None),
        ("", None),
        (None, None),
    ],
)
def test_model_hint_from_heading(heading: str | None, expected: str | None) -> None:
    assert model_hint_from_heading(heading) == expected


def test_adapter_is_registered_with_official_scope() -> None:
    assert "nissan" in registry.available_keys()
    adapter = registry.get_adapter("nissan")
    assert isinstance(adapter, NissanAdapter) and not adapter.requires_browser
    assert adapter.is_official(LISTING) and adapter.is_official(f"{CDN}/x.pdf")
    assert not adapter.is_official("https://notnissan.in/x.pdf")
    assert not adapter.is_official("https://nissan-cdn.net.example.com/x.pdf")
