#!/usr/bin/env python3
"""
Збирає відкриті товари shambala.com.ua та формує YML для Prom.ua.

Налаштування:
- мінімальна ціна: 2000 грн;
- максимум: 2000 товарів;
- джерело: лише відкриті сторінки без входу в акаунт;
- вихідний файл: docs/shambala-prom.yml.
"""

from __future__ import annotations

import gzip
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from typing import Iterable
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from lxml import etree

BASE_URL = "https://shambala.com.ua/"
MIN_PRICE = 2000.0
MAX_PRODUCTS = 2000
OUTPUT_FILE = Path("docs/shambala-prom.yml")
REQUEST_DELAY = 0.7
TIMEOUT = 30

# За потреби сюди можна додати слова для виключення категорій/товарів.
EXCLUDE_KEYWORDS: list[str] = []

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "uk-UA,uk;q=0.9,ru;q=0.8",
}


@dataclass
class Product:
    product_id: str
    name: str
    url: str
    price: float
    currency: str = "UAH"
    available: bool = True
    vendor: str = ""
    sku: str = ""
    category: str = "Товари Shambala"
    description: str = ""
    pictures: list[str] = field(default_factory=list)
    params: dict[str, str] = field(default_factory=dict)


session = requests.Session()
session.headers.update(HEADERS)


def get(url: str) -> requests.Response:
    response = session.get(url, timeout=TIMEOUT)
    response.raise_for_status()
    return response


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", unescape(value)).strip()


def parse_price(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).replace("\xa0", " ").replace(",", ".")
    matches = re.findall(r"\d+(?:\.\d+)?", text.replace(" ", ""))
    if not matches:
        return None
    try:
        return float(matches[0])
    except ValueError:
        return None


def iter_sitemap_urls(sitemap_url: str, seen: set[str]) -> Iterable[str]:
    if sitemap_url in seen:
        return
    seen.add(sitemap_url)

    response = get(sitemap_url)
    content = response.content
    if sitemap_url.endswith(".gz") or response.headers.get("content-type", "").startswith("application/x-gzip"):
        content = gzip.decompress(content)

    root = etree.fromstring(content)
    namespace = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}

    if root.tag.endswith("sitemapindex"):
        for loc in root.xpath("//sm:sitemap/sm:loc/text()", namespaces=namespace):
            yield from iter_sitemap_urls(clean_text(loc), seen)
    else:
        for loc in root.xpath("//sm:url/sm:loc/text()", namespaces=namespace):
            yield clean_text(loc)


def discover_product_urls() -> list[str]:
    candidates = [
        urljoin(BASE_URL, "sitemap.xml"),
        urljoin(BASE_URL, "sitemap_index.xml"),
        urljoin(BASE_URL, "sitemap-index.xml"),
    ]

    urls: list[str] = []
    seen_sitemaps: set[str] = set()

    for sitemap in candidates:
        try:
            urls.extend(iter_sitemap_urls(sitemap, seen_sitemaps))
            if urls:
                break
        except Exception as exc:
            print(f"Не вдалося прочитати {sitemap}: {exc}")

    # Залишаємо сторінки сайту, відкидаємо службові URL та мовну копію /ru/.
    filtered: list[str] = []
    seen: set[str] = set()
    for url in urls:
        parsed = urlparse(url)
        if parsed.netloc not in {"shambala.com.ua", "www.shambala.com.ua"}:
            continue
        path = parsed.path.lower()
        if path.startswith("/ru/"):
            continue
        if any(part in path for part in (
            "/blog/", "/news/", "/article/", "/category/", "/catalog/",
            "/search/", "/profile/", "/checkout/", "/compare/", "/wishlist/"
        )):
            continue
        if url.rstrip("/") == BASE_URL.rstrip("/"):
            continue
        normalized = url.split("#")[0].split("?")[0]
        if normalized not in seen:
            seen.add(normalized)
            filtered.append(normalized)

    print(f"Знайдено потенційних сторінок: {len(filtered)}")
    return filtered


def extract_json_ld(soup: BeautifulSoup) -> list[dict]:
    objects: list[dict] = []
    for script in soup.select('script[type="application/ld+json"]'):
        raw = script.string or script.get_text()
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue

        stack = data if isinstance(data, list) else [data]
        for item in stack:
            if isinstance(item, dict) and "@graph" in item and isinstance(item["@graph"], list):
                objects.extend(x for x in item["@graph"] if isinstance(x, dict))
            elif isinstance(item, dict):
                objects.append(item)
    return objects


def first_meta(soup: BeautifulSoup, *selectors: str) -> str:
    for selector in selectors:
        node = soup.select_one(selector)
        if node:
            value = node.get("content") or node.get("href") or node.get_text(" ", strip=True)
            if value:
                return clean_text(value)
    return ""


def parse_product(url: str) -> Product | None:
    response = get(url)
    soup = BeautifulSoup(response.text, "lxml")
    json_ld = extract_json_ld(soup)

    product_data: dict = {}
    for item in json_ld:
        item_type = item.get("@type")
        types = item_type if isinstance(item_type, list) else [item_type]
        if "Product" in types:
            product_data = item
            break

    name = clean_text(product_data.get("name")) or first_meta(
        soup, 'meta[property="og:title"]', "h1"
    )

    offers = product_data.get("offers") or {}
    if isinstance(offers, list):
        offers = offers[0] if offers else {}

    price = parse_price(offers.get("price"))
    if price is None:
        price = parse_price(first_meta(
            soup,
            'meta[property="product:price:amount"]',
            '[itemprop="price"]',
            ".product-price",
            ".price"
        ))

    if not name or price is None or price < MIN_PRICE:
        return None

    searchable = f"{name} {url}".lower()
    if any(word.lower() in searchable for word in EXCLUDE_KEYWORDS):
        return None

    sku = clean_text(
        product_data.get("sku")
        or product_data.get("mpn")
        or first_meta(soup, '[itemprop="sku"]', ".product-code", ".sku")
    )
    if not sku:
        article_match = re.search(r"(?:Артикул|Код товару)\s*[:№]?\s*([A-Za-zА-Яа-яІіЇїЄє0-9._/-]+)", soup.get_text(" ", strip=True))
        sku = article_match.group(1) if article_match else ""

    brand = product_data.get("brand") or ""
    if isinstance(brand, dict):
        brand = brand.get("name", "")
    vendor = clean_text(str(brand))

    availability = clean_text(str(offers.get("availability", ""))).lower()
    available = not any(x in availability for x in ("outofstock", "soldout", "discontinued"))

    description = clean_text(product_data.get("description")) or first_meta(
        soup, 'meta[name="description"]', ".product-description", '[itemprop="description"]'
    )

    images = product_data.get("image") or []
    if isinstance(images, str):
        images = [images]
    elif isinstance(images, dict):
        images = [images.get("url", "")]
    pictures = []
    for image in images:
        if isinstance(image, dict):
            image = image.get("url", "")
        if image:
            absolute = urljoin(url, str(image))
            if absolute not in pictures:
                pictures.append(absolute)

    if not pictures:
        og_image = first_meta(soup, 'meta[property="og:image"]')
        if og_image:
            pictures.append(urljoin(url, og_image))

    breadcrumbs = [
        clean_text(x.get_text(" ", strip=True))
        for x in soup.select(".breadcrumb a, .breadcrumbs a, [itemtype*='BreadcrumbList'] a")
    ]
    category = breadcrumbs[-1] if breadcrumbs else "Товари Shambala"
    if category.lower() in {"головна", "shambala"}:
        category = "Товари Shambala"

    params: dict[str, str] = {}
    for row in soup.select("table tr"):
        cells = [clean_text(c.get_text(" ", strip=True)) for c in row.select("th, td")]
        if len(cells) >= 2 and cells[0] and cells[1]:
            params[cells[0][:100]] = cells[1][:500]
    for item in soup.select(".characteristics li, .features li, .product-features li"):
        text = clean_text(item.get_text(" ", strip=True))
        if ":" in text:
            key, value = text.split(":", 1)
            if key.strip() and value.strip():
                params[key.strip()[:100]] = value.strip()[:500]

    product_id = sku or re.sub(r"[^a-zA-Z0-9]+", "-", urlparse(url).path).strip("-")[-80:]
    return Product(
        product_id=product_id,
        name=name,
        url=url,
        price=price,
        available=available,
        vendor=vendor,
        sku=sku,
        category=category,
        description=description,
        pictures=pictures[:10],
        params=params,
    )


def cdata(parent: etree._Element, tag: str, text: str) -> etree._Element:
    node = etree.SubElement(parent, tag)
    node.text = etree.CDATA(text or "")
    return node


def build_yml(products: list[Product]) -> None:
    root = etree.Element("yml_catalog", date=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"))
    shop = etree.SubElement(root, "shop")

    cdata(shop, "name", "God Sport")
    cdata(shop, "company", "God Sport")
    cdata(shop, "url", "https://prom.ua/")
    etree.SubElement(shop, "currencies")
    etree.SubElement(shop.find("currencies"), "currency", id="UAH", rate="1")

    categories_node = etree.SubElement(shop, "categories")
    category_ids: dict[str, str] = {}
    for index, category in enumerate(sorted({p.category for p in products}), start=1):
        category_id = str(index)
        category_ids[category] = category_id
        node = etree.SubElement(categories_node, "category", id=category_id)
        node.text = category

    offers = etree.SubElement(shop, "offers")
    for product in products:
        offer = etree.SubElement(
            offers,
            "offer",
            id=product.product_id[:100],
            available="true" if product.available else "false",
        )
        cdata(offer, "name", product.name)
        etree.SubElement(offer, "url").text = product.url
        etree.SubElement(offer, "price").text = f"{product.price:.2f}"
        etree.SubElement(offer, "currencyId").text = product.currency
        etree.SubElement(offer, "categoryId").text = category_ids[product.category]

        for picture in product.pictures:
            etree.SubElement(offer, "picture").text = picture

        if product.vendor:
            cdata(offer, "vendor", product.vendor)
        if product.sku:
            cdata(offer, "vendorCode", product.sku)
        cdata(offer, "description", product.description)

        for key, value in product.params.items():
            node = etree.SubElement(offer, "param", name=key)
            node.text = value

    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    etree.ElementTree(root).write(
        str(OUTPUT_FILE),
        encoding="utf-8",
        xml_declaration=True,
        pretty_print=True,
    )
    print(f"Готово: {OUTPUT_FILE}; товарів: {len(products)}")


def main() -> None:
    urls = discover_product_urls()
    products: list[Product] = []
    used_ids: set[str] = set()

    for index, url in enumerate(urls, start=1):
        if len(products) >= MAX_PRODUCTS:
            break
        try:
            product = parse_product(url)
            if product and product.product_id not in used_ids:
                products.append(product)
                used_ids.add(product.product_id)
                print(f"[{len(products)}/{MAX_PRODUCTS}] {product.price:.2f} грн — {product.name}")
        except Exception as exc:
            print(f"[{index}/{len(urls)}] Помилка {url}: {exc}")
        time.sleep(REQUEST_DELAY)

    if not products:
        raise SystemExit(
            "Не знайдено товарів. Можливо, сайт змінив структуру або закрив доступ до sitemap."
        )
    build_yml(products)


if __name__ == "__main__":
    main()
