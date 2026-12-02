"""Volkswagen adapter against offline fixtures.

``tests/fixtures/volkswagen/`` holds, for ``www.volkswagen.co.in/en/models.html`` and each
model page it links, the ``<title>``, the ``technical-data`` lists and the PDF anchors copied
verbatim from the pages served on 2026-12-02. ``taigun.html`` also keeps the page-data JSON
that names the Virtus Chrome brochure, which is not a link on that page.
``expected.json``: brochure URL -> [model hint, title, page it was found on].
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from autohub.ingestion.adapters import registry
from autohub.ingestion.adapters.base import AdapterError, DiscoveryResult
from autohub.ingestion.adapters.volkswagen import (
    VolkswagenAdapter,
    base_slugs,
    brochure_stem,
    model_name_from_slug,
    page_prices,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "volkswagen"
SITE = "https://www.volkswagen.co.in"
LISTING = f"{SITE}/en/models.html"
DAM = f"{SITE}/idhub/content/dam/onehub_pkw/importers/in"
SLUGS = ("golf-gti", "taigun", "tayron", "virtus", "virtus-chrome", "virtus-sport")
PAGES = {f"{SITE}/en/models/{slug}.html": f"{slug}.html" for slug in SLUGS}
EXPECTED: dict[str, list[str]] = json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))


class FixtureFetcher:
    def __init__(self, listing: str | None = None, pages: dict[str, str] | None = None):
        self.plain: list[str] = []
        self._listing = listing if listing is not None else _read("models.html")
        self._pages = pages if pages is not None else {u: _read(f) for u, f in PAGES.items()}

    @property
    def pages_visited(self) -> int:
        return len(self.plain)

    def get_html(self, url: str) -> str:
        self.plain.append(url)
        if url == LISTING:
            return self._listing
        if url in self._pages:
            return self._pages[url]
        raise AdapterError("fetch", url, "HTTP 404")

    def get_rendered_html(self, url: str) -> str:
        raise AssertionError("the Volkswagen pages are server-rendered; no browser is needed")


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture()
def result() -> DiscoveryResult:
    return VolkswagenAdapter().discover(FixtureFetcher())


def test_returns_one_brochure_per_model_page(result: DiscoveryResult) -> None:
    assert len(EXPECTED) == 6
    assert [b.source_url for b in result.brochures] == sorted(EXPECTED)
    assert result.errors == []


def test_model_hint_title_and_page(result: DiscoveryResult) -> None:
    got = {b.source_url: [b.model_hint, b.title, b.source_page_url] for b in result.brochures}
    assert got == EXPECTED
    assert all(b.is_primary_layout and b.brand == "Volkswagen" for b in result.brochures)
    assert len({b.layout_group for b in result.brochures}) == 6


def test_terms_owner_manuals_and_page_data_json_are_ignored(result: DiscoveryResult) -> None:
    urls = " ".join(b.source_url for b in result.brochures)
    assert "terms-and-condition" not in urls and "owner_manual" not in urls
    # The Taigun page's JSON names the Virtus Chrome file; it is credited to the Virtus Chrome page.
    chrome = f"{DAM}/models/virtus/virtus-chrome-brochure.pdf"
    assert [b.source_page_url for b in result.brochures if b.source_url == chrome] == [
        f"{SITE}/en/models/virtus-chrome.html"
    ]


def test_visits_the_listing_then_each_model_page_once_in_order() -> None:
    fetcher = FixtureFetcher()
    result = VolkswagenAdapter().discover(fetcher)
    assert fetcher.plain == [LISTING, *sorted(PAGES)]
    assert result.pages_visited == 7


def test_starting_prices_per_model(result: DiscoveryResult) -> None:
    prices = {p.model_hint: (p.price_min, p.price_max, p.source_url) for p in result.prices}
    assert prices == {
        "Golf GTI": (Decimal(5_090_900), None, f"{SITE}/en/models/golf-gti.html"),
        "Taigun": (Decimal(1_099_000), None, f"{SITE}/en/models/taigun.html"),
        # Tayron Life 41.99 lakh; Tayron R-Line 47.74 lakh.
        "Tayron": (Decimal(4_199_000), None, f"{SITE}/en/models/tayron.html"),
        # Virtus prints its price only in <title>; Chrome 10.70, Sport 14.34 and 19.19 lakh.
        "Virtus": (Decimal(1_070_000), None, f"{SITE}/en/models/virtus.html"),
    }
    assert all(p.brand == "Volkswagen" for p in result.prices)


def test_page_prices_ignore_other_technical_data_and_offer_text() -> None:
    page = _read("golf-gti.html")  # also lists engine, power, torque and transmission
    assert page_prices(page) == [Decimal(5_090_900)]
    assert page_prices("<title>VW Tayron | 5 and 7-seater Luxury SUV</title>") == []


def test_a_failing_model_page_is_an_error_and_the_rest_still_count() -> None:
    pages = {u: _read(f) for u, f in PAGES.items() if "golf" not in u}
    result = VolkswagenAdapter().discover(FixtureFetcher(pages=pages))
    assert [(e.stage, e.url) for e in result.errors] == [("fetch", f"{SITE}/en/models/golf-gti.html")]
    assert len(result.brochures) == 5 and "Golf GTI" not in {p.model_hint for p in result.prices}


def test_listing_failure_is_returned_as_data() -> None:
    class Down(FixtureFetcher):
        def get_html(self, url: str) -> str:
            self.plain.append(url)
            raise AdapterError("tls", url, "bad certificate")

    result = VolkswagenAdapter().discover(Down())
    assert result.brochures == [] and [e.stage for e in result.errors] == ["tls"]
    assert result.pages_visited == 1


def test_listing_without_model_links_is_flagged_as_a_layout_change() -> None:
    result = VolkswagenAdapter().discover(FixtureFetcher(listing="<h1>Models</h1>"))
    assert result.brochures == []
    assert [(e.stage, "no model pages" in e.message) for e in result.errors] == [("parse", True)]


def test_off_domain_brochure_link_is_reported() -> None:
    page = '<a href="https://cdn.example.net/idhub/content/dam/onehub_pkw/importers/in/models/x/x-brochure.pdf">B</a>'
    pages = {f"{SITE}/en/models/taigun.html": page}
    listing = '<a href="/en/models/taigun.html">Taigun</a>'
    result = VolkswagenAdapter().discover(FixtureFetcher(listing=listing, pages=pages))
    assert [(e.stage, e.url.split("/")[2]) for e in result.errors] == [("scope", "cdn.example.net")]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"{DAM}/models/golf-gti/golf-gti-brochure.pdf", "golf-gti-brochure"),
        (f"{DAM}/models/new-taigun/the-new-taigun-brochure.pdf", "the-new-taigun-brochure"),
        (f"{DAM}/models/tayron-r-line/tayron-r-Line-brochure.pdf", "tayron-r-Line-brochure"),
        (f"{DAM}/models/golf-gti/new/terms-and-condition-golf-gti.pdf", None),
        (f"{DAM}/models/golf-gti/golf-gti-contest-terms-and-conditions.pdf", None),
        (f"{DAM}/pdf/virtus_owner_manual.pdf", None),
        (f"{SITE}/idhub/content/dam/onehub_pkw/importers/de/models/golf/golf-brochure.pdf", None),
    ],
)  # fmt: skip
def test_brochure_stem(url: str, expected: str | None) -> None:
    assert brochure_stem(url) == expected


def test_slug_helpers() -> None:
    assert model_name_from_slug("golf-gti") == "Golf GTI"
    assert model_name_from_slug("virtus-chrome") == "Virtus Chrome"
    assert model_name_from_slug("taigun") == "Taigun"
    # An edition page whose slug extends another model's slug belongs to that model.
    assert base_slugs(["golf-gti", "taigun", "virtus", "virtus-chrome", "virtus-sport"]) == {
        "golf-gti": "golf-gti",
        "taigun": "taigun",
        "virtus": "virtus",
        "virtus-chrome": "virtus",
        "virtus-sport": "virtus",
    }


def test_adapter_is_registered_with_official_scope() -> None:
    assert "volkswagen" in registry.available_keys()
    adapter = registry.get_adapter("volkswagen")
    assert isinstance(adapter, VolkswagenAdapter) and not adapter.requires_browser
    assert adapter.is_official(LISTING) and adapter.is_official(f"{DAM}/x.pdf")
    assert not adapter.is_official("https://volkswagen.co.in.example.com/x.pdf")
