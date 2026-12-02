"""Renault India brochure discovery.

``www.renault.co.in/download-a-brochure.html`` is server-rendered (observed 2026-12-02): one
card per brochure whose name link (``RangeModelCard__name``: "New DUSTER", "KWID") and
"download brochure" button both point at the PDF on Renault's group CDN
``cdn.group.renault.com``. One HTTP request.

* The CDN publishes a file as ``/ren/in/<folder>/<name>.pdf.asset.pdf/<version>.pdf``. The
  URL changes with each published version; the layout group is the file name, so it stays.
* Duster has two brochures (``Duster-HEV-BROCHURE`` and ``duster-product-brochure-adv``),
  both carded "New DUSTER"; each is its own document.
* The same page's footer links an investor filing on the CDN; only file names containing
  "brochure" are kept.

Prices come from the same page: the navigation's vehicle cards print each model's starting
price ("New DUSTER *starting from ₹10,49,000.00", "DUSTER strong hybrid E-Tech 160 *starting
from ₹16,99,000.00"). A card counts for the brochure model its name starts with, and a model's
price is its lowest starting price.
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

_BROCHURE_PATH = re.compile(r"^/ren/in/(?:[^/]+/)*([^/]+)\.pdf\.asset\.pdf/\d+\.pdf$", re.IGNORECASE)
_GENERIC_TEXT = {"download brochure", "download", "brochure", "investors"}
_NEW_PREFIX = re.compile(r"^\s*(?:the\s+)?(?:all[\s-]new\s+|new\s+)?", re.IGNORECASE)
_CARD = re.compile(
    r'<span\b[^>]*class="[^"]*\bVehicleModelCard__modelName\b[^"]*"[^>]*>(.*?)</span>.*?'
    r'class="[^"]*\bNormalizedPrice\b[^"]*"[^>]*>(.*?)</?span',
    re.IGNORECASE | re.DOTALL,
)
_RUPEES = re.compile(r"₹\s*(\d{1,3}(?:,\d{2,3})+)(?:\.\d{2})?")
_TAG = re.compile(r"<!--.*?-->|<[^>]+>", re.DOTALL)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _text(html: str) -> str:
    return " ".join(unescape(_TAG.sub(" ", html)).split())


def brochure_stem(url: str) -> str | None:
    """File name (without ``.pdf``) of a Renault India brochure asset, or None if it is not one."""
    match = _BROCHURE_PATH.match(unquote(urlsplit(url).path))
    if match is None or "brochure" not in match.group(1).lower():
        return None
    return match.group(1)


def layout_group_from_stem(stem: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")


def model_hint_from_name(name: str) -> str | None:
    """``New DUSTER`` -> ``Duster``; ``KWID`` -> ``Kwid``; a generic button label -> None."""
    text = " ".join(name.split())
    if not text or text.lower() in _GENERIC_TEXT:
        return None
    text = _NEW_PREFIX.sub("", text)
    return " ".join(w.capitalize() if w.isupper() and len(w) > 2 else w for w in text.split()) or None


def _key(name: str) -> str:
    return _NON_ALNUM.sub("", name.lower())


def nav_prices(html: str, url: str, models: list[str]) -> list[DiscoveredPrice]:
    """Lowest starting price per model from the navigation cards.

    A card belongs to the brochure model its name starts with ("DUSTER strong hybrid E-Tech
    160" -> "Duster"); a card matching none keeps its own name.
    """
    lowest: dict[str, Decimal] = {}
    for raw_name, raw_price in _CARD.findall(html):
        name = model_hint_from_name(_text(raw_name))
        amount = _RUPEES.search(_text(raw_price))
        parsed = parse_price_range(amount.group(1)) if amount else None
        if name is None or parsed is None:
            continue
        model = next(
            (m for m in sorted(models, key=len, reverse=True) if _key(name).startswith(_key(m))), name
        )
        if model not in lowest or parsed[0] < lowest[model]:
            lowest[model] = parsed[0]
    return [
        DiscoveredPrice(
            brand=RenaultAdapter.brand_name,
            model_hint=model,
            price_min=price,
            price_max=None,  # the site prints starting prices only
            source_url=url,
        )
        for model, price in lowest.items()
    ]


class RenaultAdapter(BrandAdapter):
    key: ClassVar[str] = "renault"
    brand_name: ClassVar[str] = "Renault"
    country: ClassVar[str] = "India"
    website_url: ClassVar[str] = "https://www.renault.co.in/"
    # www.renault.co.in (pages) and Renault's group CDN (the PDFs).
    official_domains: ClassVar[tuple[str, ...]] = ("renault.co.in", "cdn.group.renault.com")
    requires_browser: ClassVar[bool] = False

    listing_url: ClassVar[str] = "https://www.renault.co.in/download-a-brochure.html"

    def discover(self, fetcher: PageFetcher) -> DiscoveryResult:
        result = DiscoveryResult()
        try:
            html = fetcher.get_html(self.listing_url)
        except AdapterError as exc:
            result.errors.append(exc)
            result.pages_visited = fetcher.pages_visited
            return result

        names: dict[str, str | None] = {}  # source URL -> card name, in page order
        stems: dict[str, str] = {}
        for link in extract_links(html, self.listing_url):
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
            split = urlsplit(link.url)
            source_url = f"https://{(split.hostname or '').lower()}{split.path}"
            stems.setdefault(source_url, stem)
            if not names.get(source_url):
                text = " ".join(link.text.split())
                names[source_url] = text if model_hint_from_name(text) else None

        for source_url, stem in stems.items():
            name = names.get(source_url)
            result.brochures.append(
                DiscoveredBrochure(
                    brand=self.brand_name,
                    source_url=source_url,
                    source_page_url=self.listing_url,
                    model_hint=model_hint_from_name(name) if name else None,
                    title=name,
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
        models = sorted({b.model_hint for b in result.brochures if b.model_hint})
        result.prices.extend(nav_prices(html, self.listing_url, models))
        result.pages_visited = fetcher.pages_visited
        return result
