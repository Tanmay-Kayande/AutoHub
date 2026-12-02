"""Nissan India brochure discovery.

``www.nissan.in/vehicles/brochures.html`` is server-rendered (observed 2026-12-02): one
block per model, headed by an ``<h2 class="heading">`` ("All-New Nissan Tekton", "Magnite
KURO Special Edition"), with a "Download Brochure" link to a PDF under
``/content/dam/Nissan/in/brochures/`` on Nissan's own CDN host ``www-asia.nissan-cdn.net``.
One HTTP request; each file is a separate brochure (no Desktop/Mobile pairs).

Special-edition brochures (the Magnite KURO) belong to their base model: the model hint is
"Magnite" and the heading is kept as the title, as Tata edition brochures are handled.

The CDN host answers ``/robots.txt`` with HTTP 403 (2026-12-02), which the crawl policy reads
as "no rules stated" (RFC 9309 section 2.3.1.3).

Prices come from ``www.nissan.in/prices-list.html``: one ``<h2 class="heading">`` per model,
then one table per transmission with "Variant" and "Ex-Showroom Price (INR)" columns. A
model's price is the range over its variant rows. The CNG-pack cost tables on the same page
have no ex-showroom column and are ignored. X-Trail has no price on that page.
"""

from __future__ import annotations

import re
from decimal import Decimal
from html.parser import HTMLParser
from typing import ClassVar
from urllib.parse import unquote, urlsplit

from autohub.ingestion.adapters.base import (
    AdapterError,
    BrandAdapter,
    DiscoveredBrochure,
    DiscoveredPrice,
    DiscoveryResult,
    PageFetcher,
)
from autohub.ingestion.html import extract_links
from autohub.ingestion.prices import parse_price_range

_BROCHURE_PATH = re.compile(r"^/content/dam/Nissan/in/brochures/(?:[^/]+/)*([^/]+)\.pdf$", re.IGNORECASE)
_HEADING_PREFIX = re.compile(r"^\s*(?:all[\s-]new\b\s*|new\b\s*)?(?:nissan\b\s*)?", re.IGNORECASE)
# "Magnite KURO Special Edition" -> "Magnite": an edition belongs to its base model.
_EDITION_SUFFIX = re.compile(r"\s+\S+\s+special\s+edition\s*$", re.IGNORECASE)
_PRICE_COLUMN = re.compile(r"ex-?showroom\s+price", re.IGNORECASE)


def brochure_stem(url: str) -> str | None:
    """File stem (percent-decoded) of a Nissan India brochure URL, or None if it is not one."""
    match = _BROCHURE_PATH.match(unquote(urlsplit(url).path))
    return match.group(1) if match else None


def layout_group_from_stem(stem: str) -> str:
    """``38050825_Nissan Magnite_Kuro-Launch-Brochure-WEB`` -> ``38050825-nissan-magnite-kuro-...``."""
    return re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")


def model_hint_from_heading(heading: str | None) -> str | None:
    """``All-New Nissan Tekton`` -> ``Tekton``; ``Magnite KURO Special Edition`` -> ``Magnite``."""
    if not heading:
        return None
    name = _HEADING_PREFIX.sub("", " ".join(heading.split()))
    return _EDITION_SUFFIX.sub("", name).strip() or None


class _PriceTables(HTMLParser):
    """(model heading, ex-showroom amount text) for every variant row on the price list."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[tuple[str, str]] = []
        self._model: str | None = None
        self._heading: list[str] | None = None
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._price_column: int | None = None  # per table, from its header row

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "h2" and "heading" in (dict(attrs).get("class") or "").split():
            self._heading = []
        elif tag == "table":
            self._price_column = None
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "h2" and self._heading is not None:
            self._model = " ".join("".join(self._heading).split()) or None
            self._heading = None
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self._take(self._row)
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._heading is not None:
            self._heading.append(data)
        if self._cell is not None:
            self._cell.append(data)

    def _take(self, row: list[str]) -> None:
        if self._price_column is None:
            self._price_column = next((i for i, c in enumerate(row) if _PRICE_COLUMN.search(c)), None)
            return
        if self._model and self._price_column < len(row):
            self.rows.append((self._model, row[self._price_column]))


def prices_from_page(html: str, url: str) -> list[DiscoveredPrice]:
    """One price range per model: lowest to highest variant ex-showroom price."""
    parser = _PriceTables()
    parser.feed(html)
    parser.close()
    ranges: dict[str, tuple[Decimal, Decimal]] = {}
    for heading, text in parser.rows:
        model = model_hint_from_heading(heading)
        parsed = parse_price_range(text)
        if model is None or parsed is None or parsed[1] is not None:
            continue
        amount = parsed[0]
        low, high = ranges.get(model, (amount, amount))
        ranges[model] = (min(low, amount), max(high, amount))
    return [
        DiscoveredPrice(
            brand=NissanAdapter.brand_name, model_hint=model, price_min=low, price_max=high, source_url=url
        )
        for model, (low, high) in sorted(ranges.items())
    ]


class NissanAdapter(BrandAdapter):
    key: ClassVar[str] = "nissan"
    brand_name: ClassVar[str] = "Nissan"
    country: ClassVar[str] = "India"
    website_url: ClassVar[str] = "https://www.nissan.in/"
    # www.nissan.in (pages) and Nissan's own CDN (www-asia.nissan-cdn.net: the PDFs).
    official_domains: ClassVar[tuple[str, ...]] = ("nissan.in", "nissan-cdn.net")
    requires_browser: ClassVar[bool] = False

    listing_url: ClassVar[str] = "https://www.nissan.in/vehicles/brochures.html"
    prices_url: ClassVar[str] = "https://www.nissan.in/prices-list.html"

    def discover(self, fetcher: PageFetcher) -> DiscoveryResult:
        result = DiscoveryResult()
        try:
            html = fetcher.get_html(self.listing_url)
        except AdapterError as exc:
            result.errors.append(exc)
            result.pages_visited = fetcher.pages_visited
            return result

        seen: set[str] = set()
        for link in extract_links(html, self.listing_url, heading_tags=("h2",)):
            stem = brochure_stem(link.url)
            if stem is None:
                continue
            if not self.is_official(link.url):
                result.errors.append(
                    AdapterError(
                        "scope", link.url, f"brochure link on {self.listing_url} is not on an official domain"
                    )
                )
                continue
            # The path identifies the file; a query string would only be a cache-buster.
            split = urlsplit(link.url)
            source_url = f"https://{(split.hostname or '').lower()}{split.path}"
            if source_url in seen:
                continue
            seen.add(source_url)
            heading = " ".join(link.heading.split()) if link.heading else None
            result.brochures.append(
                DiscoveredBrochure(
                    brand=self.brand_name,
                    source_url=source_url,
                    source_page_url=self.listing_url,
                    model_hint=model_hint_from_heading(heading),
                    title=heading,
                    layout_group=layout_group_from_stem(stem),
                    is_primary_layout=True,  # one layout per brochure
                )
            )

        if not result.brochures and not result.errors:
            result.errors.append(
                AdapterError(
                    "parse", self.listing_url, "no brochure links found; site layout may have changed"
                )
            )
        result.brochures.sort(key=lambda b: b.source_url)
        try:
            result.prices.extend(prices_from_page(fetcher.get_html(self.prices_url), self.prices_url))
        except AdapterError as exc:
            result.errors.append(exc)
        result.pages_visited = fetcher.pages_visited
        return result
