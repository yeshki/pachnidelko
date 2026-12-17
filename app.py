"""
IOF (IdoSell) -> RSS/Google Shopping XML dla Doofindera.

Tryby:
  serwer:    uvicorn app:app --host 0.0.0.0 --port 8000
             GET /feed.xml?token=...   (token tylko jesli ustawiono FEED_TOKEN)
  jednorazowo (cron / GitHub Actions):
             python app.py --once --out feed.xml

Konfiguracja (zmienne srodowiskowe):
  SOURCE_URL   adres pliku IOF (albo sciezka lokalna do pliku) - WYMAGANE
  CACHE_TTL    ile sekund wynik jest swiezy (domyslnie 3600)
  CACHE_DIR    gdzie trzymac wynik (domyslnie ./cache)
  FEED_TOKEN   opcjonalny sekret dopisywany do adresu (?token=...)
  MIN_PRODUCTS minimalna liczba produktow, ponizej ktorej wynik jest odrzucany (domyslnie 1)
"""
import argparse
import hmac
import logging
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path

import requests
from lxml import etree

import ceneo

log = logging.getLogger("iof2doofinder")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

BASE = Path(__file__).parent
SOURCE_URL = os.environ.get("SOURCE_URL", "")
CACHE_TTL = int(os.environ.get("CACHE_TTL", "3600"))
CACHE_DIR = Path(os.environ.get("CACHE_DIR", BASE / "cache"))
FEED_TOKEN = os.environ.get("FEED_TOKEN", "")
MIN_PRODUCTS = int(os.environ.get("MIN_PRODUCTS", "1"))
OUT_FILE = CACHE_DIR / "feed.xml"

_lock = threading.Lock()
_XSLT = etree.XSLT(etree.parse(str(BASE / "converter.xsl")))
G = "{http://base.google.com/ns/1.0}"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; FeedConverter/1.0)"}


def _download(dest: Path) -> None:
    """Pobiera zrodlo IOF do pliku tymczasowego (streaming, bez wczytywania do RAM)."""
    if os.path.exists(SOURCE_URL):
        shutil.copyfile(SOURCE_URL, dest)
        return
    with requests.get(SOURCE_URL, stream=True, timeout=(15, 180), headers=HEADERS) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)


def build() -> int:
    """Pobiera IOF, konwertuje, waliduje i atomowo podmienia plik wynikowy.
    Zwraca liczbe produktow. Przy bledzie zostawia poprzedni dobry plik."""
    if not SOURCE_URL:
        raise RuntimeError("Brak SOURCE_URL")
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "iof.xml"
        _download(src)
        kind = ceneo.root_name(src)
        if kind == "offers":  # Ceneo (strumieniowo, malo RAM)
            tmp_out = OUT_FILE.with_suffix(".tmp")
            n, fields = ceneo.convert(src, tmp_out)
            os.replace(tmp_out, OUT_FILE)
            log.info("Ceneo: %d produktow, %d roznych pol", n, len(fields))
            return n
        if kind != "offer":
            raise ValueError(f"Nieobslugiwany format (root=<{kind}>). Obslugiwane: IOF <offer>, Ceneo <offers>")
        tree = etree.parse(str(src), etree.XMLParser(huge_tree=True, recover=False))
        result = _XSLT(tree)
        items = result.getroot().findall("./channel/item")
        ids = [i.find(G + "id").text for i in items]
        if len(items) < MIN_PRODUCTS:
            raise ValueError(f"Za malo produktow w wyniku: {len(items)}")
        if any(not i for i in ids):
            raise ValueError("Znaleziono produkt z pustym g:id")
        if len(set(ids)) != len(ids):
            log.warning("Duplikaty g:id: %d", len(ids) - len(set(ids)))
        out_tmp = OUT_FILE.with_suffix(".tmp")
        result.write(str(out_tmp), encoding="UTF-8", xml_declaration=True, pretty_print=True)
        os.replace(out_tmp, OUT_FILE)  # atomowo
    log.info("Zapisano %s (%d produktow)", OUT_FILE, len(items))
    return len(items)


def _is_fresh() -> bool:
    return OUT_FILE.exists() and (time.time() - OUT_FILE.stat().st_mtime) < CACHE_TTL


def ensure_fresh() -> None:
    if _is_fresh():
        return
    with _lock:
        if _is_fresh():  # ktos inny zdazyl odswiezyc
            return
        try:
            build()
        except Exception:
            log.exception("Odswiezenie nie powiodlo sie")
            if not OUT_FILE.exists():
                raise  # nie mamy czego zaserwowac


# ---------------------------------------------------------------- serwer HTTP
try:
    from fastapi import FastAPI, HTTPException, Query
    from fastapi.responses import FileResponse

    app = FastAPI(title="IOF -> Doofinder", docs_url=None, redoc_url=None)

    @app.get("/health")
    def health():
        return {"ok": True, "cached": OUT_FILE.exists(),
                "age_s": int(time.time() - OUT_FILE.stat().st_mtime) if OUT_FILE.exists() else None}

    @app.get("/feed.xml")
    def feed(token: str = Query(default="")):
        if FEED_TOKEN and not hmac.compare_digest(token, FEED_TOKEN):
            raise HTTPException(status_code=403, detail="Zly token")
        try:
            ensure_fresh()
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Nie udalo sie zbudowac feedu: {e}")
        return FileResponse(OUT_FILE, media_type="application/xml; charset=utf-8")
except ImportError:  # tryb --once nie wymaga fastapi
    app = None


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="zbuduj feed raz i zakoncz")
    ap.add_argument("--out", help="skopiuj wynik pod ta sciezke")
    args = ap.parse_args()
    if not args.once:
        ap.error("Uruchom serwer przez: uvicorn app:app --host 0.0.0.0 --port 8000")
    n = build()
    if args.out:
        shutil.copyfile(OUT_FILE, args.out)
    print(f"OK: {n} produktow")
