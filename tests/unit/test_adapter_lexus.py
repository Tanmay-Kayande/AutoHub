"""Lexus adapter against an offline fixture.

``tests/fixtures/lexus/model_brochures.html`` is a small synthetic page with the card
structure, labels, prices and brochure file names lexusindia.co.in served on 2026-12-03,
plus links that must be ignored (the range brochure, a footer PDF, an off-domain card,
a card without a PDF).
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from autohub.ingestion.adapters import registry
from autohub.ingestion.adapters.base import AdapterError, DiscoveryResult
from autohub.ingestion.adapters.lexus import LexusAdapter, model_name_from_label
from autohub.ingestion.writer import edition_label

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "lexus"
LISTING = "https://www.lexusindia.co.in/price-and-model-tools/model-brochures/"
UPLOADS = "https://www.lexusindia.co.in/wp-content/uploads"

EXPECTED = {
    f"{UPLOADS}/2026/04/Brochure_02_Low_res.pdf": "ES 500e",
    f"{UPLOADS}/2026/08/ES-350h-Brochure-Aug-26.pdf": "ES",
    f"{UPLOADS}/2026/09/LX-500d-Brochure.pdf": "LX",
    f"{UPLOADS}/2026/09/Lexus-LM-350h-brochure.pdf": "LM",
    f"{UPLOADS}/2026/09/NX-350h-Brochure_2026_LR.pdf": "NX",
    f"{UPLOADS}/2026/09/RX-Brochure-2026_LR.pdf": "RX",
}


class FixtureFetcher:
    def __init__(self, html: str | None = None, error: AdapterError | None = None) -> None:
        self.plain: list[str] = []
        self._html = (
            html if html is not None else (FIXTURES / "model_brochures.html").read_text(encoding="utf-8")
        )
        self._error = error

    @property
    def pages_visited(self) -> int:
        return len(self.plain)

    def get_html(self, url: str) -> str:
        self.plain.append(url)
        if self._error is not None:
            raise self._error
        return self._html

    def get_rendered_html(self, url: str) -> str:
        raise AssertionError("the Lexus brochure page is server-rendered; no browser is needed")


@pytest.fixture()
def result() -> DiscoveryResult:
    return LexusAdapter().discover(FixtureFetcher())


def test_returns_one_brochure_per_model_pdf(result: DiscoveryResult) -> None:
    assert [b.source_url for b in result.brochures] == sorted(EXPECTED)


def test_model_is_the_card_label_family(result: DiscoveryResult) -> None:
    assert {b.source_url: b.model_hint for b in result.brochures} == EXPECTED


def test_file_name_alone_would_not_name_the_es_500e(result: DiscoveryResult) -> None:
    es500e = next(b for b in result.brochures if b.source_url.endswith("Brochure_02_Low_res.pdf"))
    assert es500e.model_hint == "ES 500e"


def test_one_rx_brochure_covers_both_powertrains(result: DiscoveryResult) -> None:
    assert len([b for b in result.brochures if b.model_hint == "RX"]) == 1


def test_title_names_no_edition_so_variant_names_stay_clean(result: DiscoveryResult) -> None:
    # A title "RX 350h / RX 500h" made the writer append "350h 500h" to both RX variant names
    # (dev run 229, 2026-12-03): card labels are powertrains, not editions.
    for brochure in result.brochures:
        assert edition_label(brochure.title, [brochure.model_hint or ""]) is None


def test_range_brochure_footer_pdfs_and_off_domain_links_are_not_brochures(result: DiscoveryResult) -> None:
    urls = " ".join(b.source_url for b in result.brochures)
    assert "Lexus-Range-Brochure" not in urls
    assert "Privacy-Policy" not in urls
    assert "example.com" not in urls


def test_off_domain_card_pdf_is_reported_as_scope_error(result: DiscoveryResult) -> None:
    assert [(e.stage, e.url) for e in result.errors] == [
        ("scope", "https://example.com/wp-content/uploads/2026/09/Fake-Brochure.pdf")
    ]


def test_each_brochure_is_its_own_primary_layout_with_source_tracking(result: DiscoveryResult) -> None:
    assert len({b.layout_group for b in result.brochures}) == len(result.brochures)
    for brochure in result.brochures:
        assert brochure.brand == "Lexus" and brochure.is_primary_layout
        assert brochure.source_page_url == LISTING


def test_prices_are_the_lowest_starting_price_per_model(result: DiscoveryResult) -> None:
    prices = {p.model_hint: (p.price_min, p.price_max, p.source_url) for p in result.prices}
    assert prices == {
        "NX": (Decimal("6793000"), None, LISTING),
        "RX": (Decimal("9044000"), None, LISTING),  # RX 350h; the RX 500h card says 1,10,55,000
        "LX": (Decimal("29125000"), None, LISTING),
        "ES": (Decimal("6610000"), None, LISTING),
        "ES 500e": (Decimal("9120000"), None, LISTING),
        "LM": (Decimal("22738000"), None, LISTING),
    }


def test_one_plain_http_request_and_no_browser() -> None:
    fetcher = FixtureFetcher()
    result = LexusAdapter().discover(fetcher)
    assert fetcher.plain == [LISTING] and result.pages_visited == 1


def test_fetch_failure_is_collected_not_raised() -> None:
    error = AdapterError("robots", LISTING, "disallowed")
    result = LexusAdapter().discover(FixtureFetcher(error=error))
    assert result.brochures == [] and result.prices == [] and result.errors == [error]


def test_page_without_cards_is_a_parse_error() -> None:
    result = LexusAdapter().discover(
        FixtureFetcher(html="<html><body><p>Under maintenance</p></body></html>")
    )
    assert result.brochures == []
    assert [e.stage for e in result.errors] == ["parse"]


@pytest.mark.parametrize(
    ("label", "model"),
    [
        ("NX 350h", "NX"),
        ("RX 500h", "RX"),
        ("LX 500d", "LX"),
        ("LM 350h", "LM"),
        ("ES 350h", "ES"),
        ("ES 500e", "ES 500e"),  # battery electric: its own model, like Creta Electric
        ("UX 300e", "UX 300e"),
        ("LBX", "LBX"),
        ("  nx   350h ", "NX"),
    ],
)
def test_model_name_from_label(label: str, model: str) -> None:
    assert model_name_from_label(label) == model


def test_registered_and_official_domain() -> None:
    adapter = registry.get_adapter("lexus")
    assert isinstance(adapter, LexusAdapter)
    assert adapter.is_official(f"{UPLOADS}/2026/09/LX-500d-Brochure.pdf")
    assert not adapter.is_official("https://www.lexus.com/models/LX")
