"""
Ceneo XML (IdoSell) -> RSS / Google Shopping + dodatkowe pola dla Doofindera.

Co trafia do feedu:
  * pola standardowe Google: g:id, g:title, g:link, g:price, g:availability, g:brand, g:gtin,
    g:mpn, g:condition, g:image_link, g:additional_image_link, g:description (czysty tekst),
    g:product_type, g:shipping_weight
  * WSZYSTKIE atrybuty z <attrs><a name="..."> jako osobne pola (nazwa -> bez polskich znakow,
    male litery, np. "Nuta głowy" -> <nuta_glowy>)
  * kategorie rozbite na poziomy: kategoria_1, kategoria_2, kategoria_3
  * dane Ceneo: ceneo_avail, ceneo_stock, ceneo_basket, ceneo_set
  * dane podmiotu odpowiedzialnego (GPSR) rozwiazane z identyfikatorow na nazwe, adres i e-mail
"""
import html
import re
import unicodedata
from collections import Counter
from decimal import Decimal, InvalidOperation

from lxml import etree

CURRENCY = "PLN"
MAX_EXTRA_IMAGES = 10
# Nazwy atrybutow Ceneo, ktorych NIE chcesz w feedzie, np. {"Akcja-parametry", "Rozmiar"}
EXCLUDE_ATTRS: set = set()
# True = zamienia w linkach ".ceneo.html" na ".html" (zeby wejscia z Doofindera nie liczyly sie w IdoSell jako Ceneo).
# Zostaw False, dopoki nie sprawdzisz w przegladarce, ze link bez ".ceneo" otwiera ten sam produkt.
STRIP_SOURCE_SUFFIX = False

RESERVED = {"id", "title", "link", "description", "image_link", "additional_image_link",
            "availability", "price", "sale_price", "brand", "gtin", "mpn", "condition",
            "product_type", "categories", "group_id", "item_group_id", "shipping_weight"}
GPSR_ATTRS = {"Producent odpowiedzialny": "producers", "Podmiot odpowiedzialny": "persons"}

_PL = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ", "acelnoszzACELNOSZZ")
_CTRL = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F]")
_BLOCK = re.compile(r"</?(?:br|p|div|li|ul|ol|h[1-6]|tr|td|table)\b[^>]*>", re.I)
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def esc(s) -> str:
    return _CTRL.sub("", str(s)).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def plain(s: str) -> str:
    s = _BLOCK.sub(" ", s or "")
    s = html.unescape(_TAG.sub("", s)).replace("\xa0", " ")
    return _WS.sub(" ", s).strip()


def root_name(path) -> str:
    for _, el in etree.iterparse(str(path), events=("start",), huge_tree=True):
        return etree.QName(el).localname
    return ""


class Slugger:
    """Zamienia nazwy atrybutow na poprawne nazwy elementow XML (bez kolizji)."""
    def __init__(self):
        self.by_name, self.used = {}, {}

    def __call__(self, name: str) -> str:
        if name in self.by_name:
            return self.by_name[name]
        s = unicodedata.normalize("NFKD", name.translate(_PL)).encode("ascii", "ignore").decode().lower()
        s = re.sub(r"[^a-z0-9]+", "_", s).strip("_") or "pole"
        if s[0].isdigit():
            s = "a_" + s
        if s in RESERVED:
            s = "attr_" + s
        base, i = s, 2
        while s in self.used and self.used[s] != name:
            s, i = f"{base}_{i}", i + 1
        self.used[s] = name
        self.by_name[name] = s
        return s


def _party(p) -> dict:
    g = lambda path: (p.findtext(path) or "").strip()
    street, zipc, city, cc = g("address/street"), g("address/postalCode"), g("address/city"), g("address/countryCode")
    addr = ", ".join(x for x in (street, " ".join(x for x in (zipc, city) if x), cc) if x)
    return {"name": g("name"), "address": addr, "email": g("contact/email")}


def _price(v: str) -> str:
    try:
        return f"{Decimal(v.strip()):.2f} {CURRENCY}"
    except (InvalidOperation, AttributeError):
        return ""


def convert(src, out) -> tuple[int, Counter]:
    """Konwertuje plik Ceneo `src` na RSS `out`. Zwraca (liczba produktow, licznik pol)."""
    slug = Slugger()
    parties = {"producers": {}, "persons": {}}
    fields: Counter = Counter()
    seen_ids = set()
    n = 0

    with open(out, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<rss xmlns:g="http://base.google.com/ns/1.0" version="2.0">\n<channel>\n'
                '<title>Ceneo to Doofinder</title>\n<link>https://www.ceneo.pl</link>\n'
                '<description>Doofinder feed</description>\n')
        for _, el in etree.iterparse(str(src), events=("end",), tag=("p", "o"), huge_tree=True):
            if el.tag == "p":
                parent = el.getparent().tag if el.getparent() is not None else ""
                kind = {"responsibleProducers": "producers", "responsiblePersons": "persons"}.get(parent)
                if kind:
                    parties[kind][el.get("id")] = _party(el)
                continue

            # --- oferta <o>
            oid = (el.get("id") or "").strip()
            if not oid or oid in seen_ids:
                raise ValueError(f"Brak lub zduplikowane id oferty: {oid!r}")
            seen_ids.add(oid)
            attrs = [(a.get("name") or "", (a.text or "").strip()) for a in el.findall("attrs/a")]
            attrs = [(k, v) for k, v in attrs if k and v and k not in EXCLUDE_ATTRS]
            amap = dict(attrs)

            name = (el.findtext("name") or "").strip()
            cat = (el.findtext("cat") or "").strip()
            desc = plain(el.findtext("desc") or "") or name
            stock = el.get("stock") or ""
            avail = el.get("avail") or ""
            try:
                has_stock = int(float(stock)) > 0
            except ValueError:
                has_stock = False
            availability = "preorder" if avail == "110" else \
                "in stock" if has_stock or avail in ("1", "3", "7") else "out of stock"

            out_fields = []  # (tag, value)
            add = lambda tag, val: out_fields.append((tag, val)) if val not in ("", None) else None
            add("g:id", oid)
            add("g:title", name)
            add("g:link", re.sub(r"\.ceneo\.html$", ".html", el.get("url") or "") if STRIP_SOURCE_SUFFIX else el.get("url"))
            add("g:price", _price(el.get("price", "")))
            add("g:availability", availability)
            add("g:brand", amap.get("Producent"))
            ean = re.sub(r"\s", "", amap.get("EAN", ""))
            if ean.isdigit() and len(ean) in (8, 12, 13, 14):
                add("g:gtin", ean)
            add("g:mpn", amap.get("Kod_producenta"))
            add("g:condition", "new")
            main = el.find("imgs/main")
            imgs = [i.get("url") for i in el.findall("imgs/i") if (i.get("url") or "").strip()]
            if main is not None and (main.get("url") or "").strip():
                add("g:image_link", main.get("url"))
            elif imgs:
                add("g:image_link", imgs.pop(0))
            for u in imgs[:MAX_EXTRA_IMAGES]:
                add("g:additional_image_link", u)
            add("g:description", desc)
            if cat:
                add("g:product_type", cat.replace("/", ">"))
                for i, part in enumerate(cat.split("/")[:3], 1):
                    add(f"kategoria_{i}", part.strip())
            if el.get("weight"):
                add("g:shipping_weight", f"{el.get('weight')} kg")
            add("ceneo_avail", avail)
            add("ceneo_stock", stock)
            add("ceneo_basket", el.get("basket"))
            add("ceneo_set", el.get("set"))

            for k, v in attrs:
                kind = GPSR_ATTRS.get(k)
                if kind:
                    party = parties[kind].get(v)
                    tag = slug(k)
                    if party:
                        add(tag, party["name"])
                        add(tag + "_adres", party["address"])
                        add(tag + "_email", party["email"])
                    add(tag + "_id", v)
                else:
                    add(slug(k), v)

            f.write("<item>\n")
            for tag, val in out_fields:
                f.write(f"<{tag}>{esc(val)}</{tag}>\n")
                fields[tag] += 1
            f.write("</item>\n")
            n += 1

            el.clear()
            while el.getprevious() is not None:
                del el.getparent()[0]
        f.write("</channel>\n</rss>\n")
    if n == 0:
        raise ValueError("W pliku Ceneo nie znaleziono zadnych ofert (<o>).")
    return n, fields
