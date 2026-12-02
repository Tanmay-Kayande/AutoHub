"""Volkswagen India brochure discovery.

There is no brochure listing page. ``www.volkswagen.co.in/en/models.html`` links one page per
current model (``/en/models/<slug>.html``; six on 2026-12-02), and each model page is
server-rendered with "Download Brochure" links to a PDF under
``/idhub/content/dam/onehub_pkw/importers/in/models/<folder>/``. Plain HTTP, one request
per page (seven on 2026-12-02).

Observed on 2026-12-02:

* Only real ``<a href>`` links are used. The page-data JSON embedded in each page also names
  other models' PDFs (the Taigun page names the Virtus Chrome brochure).
* Contest terms and owner's manuals sit beside the brochures; only file names containing
  "brochure" are kept.
* Virtus Sport and Virtus Chrome have their own pages and brochures but are editions of the
  Virtus: a page whose slug extends another listed model's slug (``virtus-chrome``) belongs to
  that model, and its own name is kept in the brochure title.
* ``tayron-r-line.html`` serves the Tayron page, ``tiguan-r-line.html`` the models overview
  (model retired), and ``the-new-virtus.html`` is a "Coming Soon" teaser; none is linked
  from the models page.

Prices are the starting prices a model page prints in its ``technical-data`` list
("Price starting ₹ 10.99 Lakh*", "Ex-showroom Price: ₹ 50 90 900*"); the Virtus page prints
its only in ``<title>`` ("... Starting ₹10.70 Lakh*"). A model's price is the lowest starting
price over its pages. The JSON-LD offers are not used (see the Kia adapter for why).
"""

from __future__ import annotations

import re
from decimal import Decimal
from html import unescape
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

_MODEL_PAGE = re.compile(r"^/en/models/([a-z0-9-]+)\.html$")
_BROCHURE_PATH = re.compile(
    r"^/idhub/content/dam/onehub_pkw/importers/in/models/[^/]+/([^/]*brochure[^/]*)\.pdf$", re.IGNORECASE
)
_UPPER_WORDS = {"gti", "gt", "tsi"}
_TECH_LIST = re.compile(r'<ul\b[^>]*data-testid="technical-data"[^>]*>(.*?)</ul>', re.IGNORECASE | re.DOTALL)
_TECH_ITEM = re.compile(r"<li\b[^>]*>(.*?)</li>", re.IGNORECASE | re.DOTALL)
_SPAN = re.compile(r"<span\b[^>]*>(.*?)</span>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_TITLE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_TITLE_PRICE = re.compile(r"₹\s*(\d[\d.,]*\s*(?:lakh|l)\b)", re.IGNORECASE)


def _text(html: str) -> str:
    return " ".join(unescape(_TAG.sub(" ", html)).split())


def brochure_stem(url: str) -> str | None:
    """File stem of a VW India model brochure, or None (terms, manuals, other countries)."""
    match = _BROCHURE_PATH.match(unquote(urlsplit(url).path))
    return match.group(1) if match else None


def layout_group_from_stem(stem: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")


def model_name_from_slug(slug: str) -> str:
    """``golf-gti`` -> ``Golf GTI``; ``virtus-chrome`` -> ``Virtus Chrome``."""
    return " ".join(w.upper() if w in _UPPER_WORDS else w.capitalize() for w in slug.split("-") if w)


def base_slugs(slugs: list[str]) -> dict[str, str]:
    """Slug -> the slug of the model it belongs to: an edition page (``virtus-chrome``)
    belongs to the listed model whose slug it extends (``virtus``)."""
    listed = set(slugs)
    out: dict[str, str] = {}
    for slug in slugs:
        parts = slug.split("-")
        out[slug] = next(
            ("-".join(parts[:n]) for n in range(1, len(parts)) if "-".join(parts[:n]) in listed), slug
        )
    return out


def page_prices(html: str) -> list[Decimal]:
    """Starting prices a model page prints: the ``technical-data`` entries labelled as a price,
    else the price in ``<title>``."""
    found: list[Decimal] = []
    for block in _TECH_LIST.findall(html):
        for item in _TECH_ITEM.findall(block):
            spans = [_text(s) for s in _SPAN.findall(item)]
            spans = [s for s in spans if s]
            if len(spans) < 2 or "price" not in spans[0].lower():
                continue
            parsed = parse_price_range(spans[1])
            if parsed is not None:
                found.append(parsed[0])
    if found:
        return found
    title = _TITLE.search(html)
    match = _TITLE_PRICE.search(_text(title.group(1))) if title else None
    parsed = parse_price_range(match.group(1)) if match else None
    return [parsed[0]] if parsed else []


class VolkswagenAdapter(BrandAdapter):
    key: ClassVar[str] = "volkswagen"
    brand_name: ClassVar[str] = "Volkswagen"
    country: ClassVar[str] = "India"
    website_url: ClassVar[str] = "https://www.volkswagen.co.in/en.html"
    official_domains: ClassVar[tuple[str, ...]] = ("volkswagen.co.in",)
    requires_browser: ClassVar[bool] = False

    listing_url: ClassVar[str] = "https://www.volkswagen.co.in/en/models.html"

    def discover(self, fetcher: PageFetcher) -> DiscoveryResult:
        result = DiscoveryResult()
        try:
            listing = fetcher.get_html(self.listing_url)
        except AdapterError as exc:
            result.errors.append(exc)
            result.pages_visited = fetcher.pages_visited
            return result

        pages: dict[str, str] = {}  # URL -> slug
        for link in extract_links(listing, self.listing_url):
            match = _MODEL_PAGE.match(urlsplit(link.url).path)
            if match is None or not self.is_official(link.url):
                continue
            split = urlsplit(link.url)
            pages.setdefault(f"https://{(split.hostname or '').lower()}{split.path}", match.group(1))
        if not pages:
            result.errors.append(
                AdapterError("parse", self.listing_url, "no model pages linked; site layout may have changed")
            )
            result.pages_visited = fetcher.pages_visited
            return result

        bases = base_slugs(sorted(set(pages.values())))
        seen: set[str] = set()
        lowest: dict[str, tuple[Decimal, str]] = {}  # model -> (price, page)
        for url in sorted(pages):
            slug = pages[url]
            model = model_name_from_slug(bases[slug])
            try:
                html = fetcher.get_html(url)
            except AdapterError as exc:
                result.errors.append(exc)
                continue
            self._collect(html, url, model, model_name_from_slug(slug), seen, result)
            for price in page_prices(html):
                # On a tie the model's own page is the source (Virtus and Virtus Chrome both 10.70 lakh).
                if (
                    model not in lowest
                    or price < lowest[model][0]
                    or (price == lowest[model][0] and slug == bases[slug])
                ):
                    lowest[model] = (price, url)

        if not result.brochures and not result.errors:
            result.errors.append(
                AdapterError(
                    "parse",
                    self.listing_url,
                    f"no brochure links found on {len(pages)} model pages; site layout may have changed",
                )
            )
        result.brochures.sort(key=lambda b: b.source_url)
        result.prices.extend(
            DiscoveredPrice(
                brand=self.brand_name,
                model_hint=model,
                price_min=price,
                price_max=None,  # the pages print starting prices only
                source_url=page,
            )
            for model, (price, page) in sorted(lowest.items())
        )
        result.pages_visited = fetcher.pages_visited
        return result

    def _collect(
        self, html: str, page_url: str, model: str, page_name: str, seen: set[str], result: DiscoveryResult
    ) -> None:
        for link in extract_links(html, page_url):
            stem = brochure_stem(link.url)
            if stem is None:
                continue
            if not self.is_official(link.url):
                result.errors.append(
                    AdapterError(
                        "scope", link.url, f"brochure link on {page_url} is not on an official domain"
                    )
                )
                continue
            split = urlsplit(link.url)
            source_url = f"https://{(split.hostname or '').lower()}{split.path}"
            if source_url in seen:
                continue
            seen.add(source_url)
            result.brochures.append(
                DiscoveredBrochure(
                    brand=self.brand_name,
                    source_url=source_url,
                    source_page_url=page_url,
                    model_hint=model,
                    title=f"{page_name} Brochure",
                    layout_group=layout_group_from_stem(stem),
                    is_primary_layout=True,  # one layout per brochure
                )
            )
