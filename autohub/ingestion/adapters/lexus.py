"""Lexus India brochure discovery.

``/price-and-model-tools/model-brochures/`` is server-rendered WordPress: one ``<div class="card">``
per model version, each with its label (``<div class="card-label"><span>NX 350h</span>``), its
starting price (``<em>From INR 67,93,000</em>``) and links to a PDF under ``/wp-content/uploads/``.
Plain HTTP, one request (2026-12-03: seven cards, six PDFs).

Observed on 2026-12-03:

* The model comes from the card label, never the file name: the ES 500e brochure is
  ``Brochure_02_Low_res.pdf``.
* Labels are a family code plus a powertrain code ("RX 350h", "LX 500d"). The model is the family
  ("RX"), so the RX 350h and RX 500h cards, which share one PDF, give one RX brochure. A
  battery-electric label (code ending in "e") keeps its code: the ES 500e has its own brochure and
  is a separate model from the hybrid ES, as Creta Electric is from Creta.
* The "range brochure" sits outside the cards and covers every model, so it is not used; neither
  are footer PDFs (policies).
* Prices are starting prices ("From INR ...", the RX 500h card prints a bare "INR 1,10,55,000");
  a model's price is the lowest over its cards.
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

_CARD = re.compile(r'<div\b[^>]*\bclass="card"[^>]*>', re.IGNORECASE)
_LABEL = re.compile(
    r'<div\b[^>]*\bclass="card-label"[^>]*>\s*<span\b[^>]*>(.*?)</span>', re.IGNORECASE | re.DOTALL
)
_PRICE = re.compile(r"<em\b[^>]*>(.*?)</em>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_UPLOAD_PDF = re.compile(r"^/wp-content/uploads/(?:[^/]+/)*([^/]+)\.pdf$", re.IGNORECASE)
_LABEL_PARTS = re.compile(r"^([A-Za-z]{2,3})\s+(\d{3}[A-Za-z]*)$")


_DIV = re.compile(r"<(/?)div\b[^>]*>", re.IGNORECASE)


def _text(html: str) -> str:
    return " ".join(unescape(_TAG.sub(" ", html)).split())


def _element_end(html: str, start: int) -> int:
    """End of the ``<div>`` opened at ``start``: a card never borrows a later card's or the footer's links."""
    depth = 0
    for tag in _DIV.finditer(html, start):
        depth += -1 if tag.group(1) else 1
        if depth == 0:
            return tag.end()
    return len(html)


def model_name_from_label(label: str) -> str:
    """``NX 350h`` -> ``NX``; ``ES 500e`` -> ``ES 500e`` (battery electric); anything else as printed."""
    text = " ".join(label.split())
    match = _LABEL_PARTS.match(text)
    if match is None:
        return text
    family, code = match.group(1).upper(), match.group(2).lower()
    return f"{family} {code}" if code.endswith("e") else family


def pdf_stem(url: str) -> str | None:
    """File stem of a PDF under ``/wp-content/uploads/``, or None."""
    match = _UPLOAD_PDF.match(unquote(urlsplit(url).path))
    return match.group(1) if match else None


class LexusAdapter(BrandAdapter):
    key: ClassVar[str] = "lexus"
    brand_name: ClassVar[str] = "Lexus"
    country: ClassVar[str] = "Japan"
    website_url: ClassVar[str] = "https://www.lexusindia.co.in/"
    official_domains: ClassVar[tuple[str, ...]] = ("lexusindia.co.in",)
    requires_browser: ClassVar[bool] = False

    listing_url: ClassVar[str] = "https://www.lexusindia.co.in/price-and-model-tools/model-brochures/"

    def discover(self, fetcher: PageFetcher) -> DiscoveryResult:
        result = DiscoveryResult()
        try:
            html = fetcher.get_html(self.listing_url)
        except AdapterError as exc:
            result.errors.append(exc)
            result.pages_visited = fetcher.pages_visited
            return result

        labels: dict[str, list[str]] = {}  # PDF URL -> card labels, in page order
        models: dict[str, str] = {}  # PDF URL -> model
        prices: dict[str, Decimal] = {}  # model -> lowest starting price
        for card in _CARD.finditer(html):
            body = html[card.end() : _element_end(html, card.start())]
            label_match = _LABEL.search(body)
            label = _text(label_match.group(1)) if label_match else ""
            if not label:
                continue
            model = model_name_from_label(label)
            price_match = _PRICE.search(body)
            parsed = parse_price_range(_text(price_match.group(1))) if price_match else None
            if parsed is not None and (model not in prices or parsed[0] < prices[model]):
                prices[model] = parsed[0]

            pdf = next(
                (
                    link.url
                    for link in extract_links(body, self.listing_url)
                    if link.url.lower().endswith(".pdf")
                ),
                None,
            )
            if pdf is None:
                continue
            if not self.is_official(pdf) or pdf_stem(pdf) is None:
                result.errors.append(
                    AdapterError(
                        "scope", pdf, f"brochure link on {self.listing_url} is not an official upload"
                    )
                )
                continue
            parts = urlsplit(pdf)
            source_url = f"https://{(parts.hostname or '').lower()}{parts.path}"
            labels.setdefault(source_url, [])
            if label not in labels[source_url]:
                labels[source_url].append(label)
            models.setdefault(source_url, model)

        for source_url, card_labels in labels.items():
            stem = pdf_stem(source_url) or ""
            result.brochures.append(
                DiscoveredBrochure(
                    brand=self.brand_name,
                    source_url=source_url,
                    source_page_url=self.listing_url,
                    model_hint=models[source_url],
                    title=" / ".join(card_labels),
                    layout_group=re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-"),
                    is_primary_layout=True,
                )
            )
        result.prices = [
            DiscoveredPrice(
                brand=self.brand_name,
                model_hint=model,
                price_min=price,
                price_max=None,
                source_url=self.listing_url,
            )
            for model, price in prices.items()
        ]

        if not result.brochures and not result.errors:
            result.errors.append(
                AdapterError(
                    "parse", self.listing_url, "no brochure cards found; site layout may have changed"
                )
            )
        result.brochures.sort(key=lambda b: b.source_url)
        result.pages_visited = fetcher.pages_visited
        return result
