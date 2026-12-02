"""Renault adapter against an offline fixture.

``tests/fixtures/renault/brochures.html`` keeps, verbatim, the navigation price cards and
every PDF link of ``www.renault.co.in/download-a-brochure.html`` as served on 2026-12-02
(scripts, images and layout markup removed). Expected values are read from that page.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from autohub.ingestion.adapters import registry
from autohub.ingestion.adapters.base import AdapterError, DiscoveryResult
from autohub.ingestion.adapters.renault import (
    RenaultAdapter,
    brochure_stem,
    layout_group_from_stem,
    model_hint_from_name,
    nav_prices,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "renault"
LISTING = "https://www.renault.co.in/download-a-brochure.html"
CDN = "https://cdn.group.renault.com/ren/in"
EXPECTED = {
    f"{CDN}/duster-adventure/brochures/duster-product-brochure-adv.pdf.asset.pdf/1784045170007.pdf": (
        "Duster",
        "New DUSTER",
        "duster-product-brochure-adv",
    ),
    f"{CDN}/duster2026/Duster-HEV-BROCHURE_3-NOV.pdf.asset.pdf/1794396868132.pdf": (
        "Duster",
        "New DUSTER",
        "duster-hev-brochure-3-nov",
    ),
    f"{CDN}/kiger-my26/kiger-my26-product-brochure.pdf.asset.pdf/1782290205071.pdf": (
        "Kiger",
        "KIGER",
        "kiger-my26-product-brochure",
    ),
    f"{CDN}/kwid-my26/docs/Kwid_Brochure_Revised_03072026.pdf.asset.pdf/1783076039383.pdf": (
        "Kwid",
        "KWID",
        "kwid-brochure-revised-03072026",
    ),
    f"{CDN}/triber2026/triber-turbo/triber-turbo-product-brochure.pdf.asset.pdf/1790590061553.pdf": (
        "Triber",
        "TRIBER",
        "triber-turbo-product-brochure",
    ),
}


class FixtureFetcher:
    def __init__(self, html: str | None = None, error: AdapterError | None = None) -> None:
        self.plain: list[str] = []
        self._html = html if html is not None else (FIXTURES / "brochures.html").read_text(encoding="utf-8")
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
        raise AdapterError("fetch", url, "HTTP 404")

    def get_rendered_html(self, url: str) -> str:
        raise AssertionError("the Renault brochure page is server-rendered; no browser is needed")


@pytest.fixture()
def result() -> DiscoveryResult:
    return RenaultAdapter().discover(FixtureFetcher())


def test_one_request_returns_every_brochure_once(result: DiscoveryResult) -> None:
    assert [b.source_url for b in result.brochures] == sorted(EXPECTED)
    assert result.errors == [] and result.pages_visited == 1


def test_model_hint_title_and_layout_group(result: DiscoveryResult) -> None:
    got = {b.source_url: (b.model_hint, b.title, b.layout_group) for b in result.brochures}
    assert got == EXPECTED
    assert all(b.is_primary_layout and b.brand == "Renault" for b in result.brochures)
    assert all(b.source_page_url == LISTING for b in result.brochures)


def test_investor_report_is_not_a_brochure(result: DiscoveryResult) -> None:
    assert not any("investor" in b.source_url for b in result.brochures)


def test_starting_prices_from_the_navigation_cards(result: DiscoveryResult) -> None:
    prices = {p.model_hint: (p.price_min, p.price_max) for p in result.prices}
    assert prices == {
        # "DUSTER strong hybrid E-Tech 160" starts at 16,99,000 and "New DUSTER" at 10,49,000.
        "Duster": (Decimal(1_049_000), None),
        "Triber": (Decimal(580_875), None),
        "Kiger": (Decimal(581_000), None),
        "Kwid": (Decimal(452_900), None),
    }
    assert all(p.brand == "Renault" and p.source_url == LISTING for p in result.prices)


def test_price_card_naming_a_model_without_a_brochure_keeps_its_own_name() -> None:
    card = (
        '<div class="VehicleModelCard__modelName_price"><span class="VehicleModelCard__modelName">'
        'BOREAL</span><span class="NormalizedPrice is-small">*starting from <!-- -->₹12,00,000.00</span></div>'
    )
    prices = nav_prices(card, LISTING, ["Duster"])
    assert [(p.model_hint, p.price_min) for p in prices] == [("Boreal", Decimal(1_200_000))]


def test_off_domain_brochure_link_is_reported() -> None:
    html = '<a href="https://cdn.example.net/ren/in/x/x-brochure.pdf.asset.pdf/1.pdf">KWID</a>'
    result = RenaultAdapter().discover(FixtureFetcher(html=html))
    assert [(e.stage, e.url.split("/")[2]) for e in result.errors] == [("scope", "cdn.example.net")]


def test_fetch_failure_is_returned_as_data() -> None:
    result = RenaultAdapter().discover(FixtureFetcher(error=AdapterError("tls", LISTING, "bad certificate")))
    assert result.brochures == [] and [e.stage for e in result.errors] == ["tls"]


def test_page_without_brochure_links_is_flagged_as_a_layout_change() -> None:
    result = RenaultAdapter().discover(FixtureFetcher(html="<h1>Brochures</h1>"))
    assert result.brochures == []
    assert [(e.stage, "no brochure links" in e.message) for e in result.errors] == [("parse", True)]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"{CDN}/kiger-my26/kiger-my26-product-brochure.pdf.asset.pdf/1782290205071.pdf", "kiger-my26-product-brochure"),
        (f"{CDN}/duster2026/Duster-HEV-BROCHURE_3-NOV.pdf.asset.pdf/1794396868132.pdf", "Duster-HEV-BROCHURE_3-NOV"),
        (f"{CDN}/investor-new/Renault_MGT_7%20FY22-23%20signed-filed.pdf.asset.pdf/1747641285641.pdf", None),
        ("https://cdn.group.renault.com/ren/fr/clio/clio-brochure.pdf.asset.pdf/1.pdf", None),  # not India
        (f"{CDN}/kwid-my26/kwid-brochure.pdf", None),  # not a published asset path
    ],
)  # fmt: skip
def test_brochure_stem(url: str, expected: str | None) -> None:
    assert brochure_stem(url) == expected


def test_layout_group_ignores_the_published_version() -> None:
    assert layout_group_from_stem("Duster-HEV-BROCHURE_3-NOV") == "duster-hev-brochure-3-nov"


@pytest.mark.parametrize(
    ("name", "expected"),
    [("New DUSTER", "Duster"), ("KWID", "Kwid"), ("Kiger", "Kiger"), ("download brochure", None), ("", None)],
)
def test_model_hint_from_name(name: str, expected: str | None) -> None:
    assert model_hint_from_name(name) == expected


def test_adapter_is_registered_with_official_scope() -> None:
    assert "renault" in registry.available_keys()
    adapter = registry.get_adapter("renault")
    assert isinstance(adapter, RenaultAdapter) and not adapter.requires_browser
    assert adapter.is_official(LISTING) and adapter.is_official(f"{CDN}/x.pdf")
    assert not adapter.is_official("https://cdn.renault.example.com/x.pdf")
    assert not adapter.is_official("https://www.renault.com/x.pdf")
