"""
Feed Hub: wklejasz adres XML z IdoSell, dostajesz stały link zgodny z Doofinderem,
ktory odswieza sie sam.

Obslugiwane zrodla:
  * IOF z IdoSell (<offer>)               -> konwersja na RSS/Google Shopping
  * Ceneo z IdoSell (<offers>)            -> konwersja + wszystkie atrybuty
  * Google Shopping (<rss> z g:id)        -> przekazywane bez zmian
Inne formaty sa odrzucane z czytelnym komunikatem (nie psuja ostatniego dobrego feedu).

Zmienne srodowiskowe:
  ADMIN_PASSWORD  haslo do panelu (WYMAGANE)
  ADMIN_USER      login (domyslnie: admin)
  DATA_DIR        gdzie trzymac konfiguracje i feedy (domyslnie ./data)
  BASE_URL        publiczny adres aplikacji, np. https://feed.moja-domena.pl
  ALLOW_LOCAL     "1" tylko do testow: pozwala na pliki lokalne i adresy prywatne
"""
import hmac, html, ipaddress, json, logging, os, secrets, shutil, socket, tempfile, threading, time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import requests
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from lxml import etree

import ceneo

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("feedhub")

BASE = Path(__file__).parent
DATA = Path(os.environ.get("DATA_DIR", BASE / "data"))
OUT = DATA / "out"
CONF = DATA / "feeds.json"
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")
ALLOW_LOCAL = os.environ.get("ALLOW_LOCAL") == "1"
MAX_DOWNLOAD = 400 * 1024 * 1024

G = "{http://base.google.com/ns/1.0}"
_XSLT = etree.XSLT(etree.parse(str(BASE / "converter.xsl")))
_conf_lock = threading.Lock()
_work_lock = threading.Lock()  # jedna konwersja naraz (oszczedza pamiec)
security = HTTPBasic()


# ------------------------------------------------------------------ konfiguracja
def load() -> list:
    if not CONF.exists():
        return []
    return json.loads(CONF.read_text(encoding="utf-8"))


def save(feeds: list) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = CONF.with_suffix(".tmp")
    tmp.write_text(json.dumps(feeds, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, CONF)


def update(fid: str, **fields) -> None:
    with _conf_lock:
        feeds = load()
        for f in feeds:
            if f["id"] == fid:
                f.update(fields)
        save(feeds)


# ------------------------------------------------------------------ pobieranie i konwersja
def check_url(url: str) -> None:
    if ALLOW_LOCAL and os.path.exists(url):
        return
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Adres musi zaczynac sie od http:// lub https://")
    if ALLOW_LOCAL:
        return
    for info in socket.getaddrinfo(p.hostname, None):
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise ValueError("Adres wskazuje na siec wewnetrzna - niedozwolone")


def download(url: str, dest: Path) -> None:
    if ALLOW_LOCAL and os.path.exists(url):
        shutil.copyfile(url, dest)
        return
    size = 0
    with requests.get(url, stream=True, timeout=(15, 180), headers={"User-Agent": "Mozilla/5.0 (compatible; FeedConverter/1.0)"}) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                size += len(chunk)
                if size > MAX_DOWNLOAD:
                    raise ValueError("Plik jest wiekszy niz 400 MB")
                f.write(chunk)


def convert(src: Path, out: Path) -> tuple[str, int]:
    """Zwraca (nazwa formatu, liczba produktow); zapisuje wynik do `out`."""
    name = ceneo.root_name(src)
    if name == "offers":
        n, _ = ceneo.convert(src, out)
        return "Ceneo -> Google Shopping + atrybuty", n
    tree = etree.parse(str(src), etree.XMLParser(huge_tree=True))
    root = tree.getroot()
    if name == "offer":
        res = _XSLT(tree)
        items = res.getroot().findall("./channel/item")
        fmt = "IOF -> Google Shopping"
        if not items:
            raise ValueError("Po konwersji nie ma zadnych produktow (brak code_on_card?). "
                             "Sprawdz, czy w IdoSell nie wlaczono sterownika - potrzebny jest surowy IOF.")
        res.write(str(out), encoding="UTF-8", xml_declaration=True, pretty_print=True)
    elif name == "rss":
        items = root.findall("./channel/item")
        fmt = "Google Shopping (bez zmian)"
        if not items:
            raise ValueError("Plik RSS nie zawiera zadnych <item> (to moze byc pusty eksport).")
        shutil.copyfile(src, out)
    else:
        raise ValueError(f"Nieobslugiwany format (glowny element <{name}>). "
                         "Obsluguje IOF z IdoSell (<offer>), Ceneo (<offers>) i Google Shopping (<rss>).")
    ids = [i.find(G + "id") for i in items]
    if any(i is None or not (i.text or "").strip() for i in ids):
        raise ValueError("Czesc produktow nie ma g:id - Doofinder odrzucilby taki feed.")
    return fmt, len(items)


def refresh(fid: str) -> None:
    feeds = [f for f in load() if f["id"] == fid]
    if not feeds:
        return
    f = feeds[0]
    update(fid, last_try=time.time(), status="running", message="")
    with _work_lock, tempfile.TemporaryDirectory() as tmp:
        try:
            check_url(f["url"])
            src, out = Path(tmp) / "src.xml", Path(tmp) / "out.xml"
            download(f["url"], src)
            fmt, n = convert(src, out)
            OUT.mkdir(parents=True, exist_ok=True)
            part = OUT / f"{fid}.part"
            shutil.copyfile(out, part)
            os.replace(part, OUT / f"{fid}.xml")  # atomowa podmiana
            update(fid, status="ok", message="", products=n, format=fmt, last_ok=time.time())
            log.info("Feed %s odswiezony: %d produktow", f["name"], n)
        except Exception as e:  # zostawiamy poprzedni dobry plik
            log.exception("Feed %s: blad", f["name"])
            update(fid, status="error", message=str(e)[:400])


def refresh_async(fid: str) -> None:
    threading.Thread(target=refresh, args=(fid,), daemon=True).start()


def scheduler() -> None:
    while True:
        try:
            for f in load():
                due = time.time() - f.get("last_try", 0) >= f.get("interval_min", 240) * 60
                if due and f.get("status") != "running":
                    refresh(f["id"])
        except Exception:
            log.exception("Blad harmonogramu")
        time.sleep(60)


@asynccontextmanager
async def lifespan(_):
    # po restarcie "running" nie ma sensu
    for f in load():
        if f.get("status") == "running":
            update(f["id"], status="pending")
    threading.Thread(target=scheduler, daemon=True).start()
    yield


app = FastAPI(docs_url=None, redoc_url=None, lifespan=lifespan)


def admin(cred: HTTPBasicCredentials = Depends(security)):
    ok = ADMIN_PASSWORD and hmac.compare_digest(cred.password, ADMIN_PASSWORD) \
        and hmac.compare_digest(cred.username, ADMIN_USER)
    if not ok:
        raise HTTPException(401, headers={"WWW-Authenticate": 'Basic realm="Feed Hub"'})


# ------------------------------------------------------------------ publiczny feed
@app.get("/f/{key}.xml")
def public_feed(key: str):
    fid, _, token = key.partition("-")
    for f in load():
        if f["id"] == fid and hmac.compare_digest(f["token"], token):
            path = OUT / f"{fid}.xml"
            if not path.exists():
                raise HTTPException(503, "Feed jeszcze nie jest zbudowany")
            return FileResponse(path, media_type="application/xml; charset=utf-8")
    raise HTTPException(404)


@app.get("/health")
def health():
    return {"ok": True}


# ------------------------------------------------------------------ panel
def ago(ts):
    if not ts:
        return "-"
    s = int(time.time() - ts)
    return f"{s//86400} d temu" if s >= 86400 else f"{s//3600} h temu" if s >= 3600 else f"{s//60} min temu" if s >= 60 else "przed chwila"


PAGE = """<!DOCTYPE html><html lang="pl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Feed Hub</title><style>
:root{--bg:#f6f7f9;--card:#fff;--text:#1d2330;--muted:#677084;--line:#dde1e8;--accent:#2563eb;--ok:#15803d;--err:#b91c1c;--warn:#b45309}
@media(prefers-color-scheme:dark){:root{--bg:#14171d;--card:#1d222b;--text:#e8ebf1;--muted:#98a2b3;--line:#2e3542;--accent:#6b9bff;--ok:#4ade80;--err:#f87171;--warn:#fbbf24}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,sans-serif;padding:24px}
main{max-width:900px;margin:0 auto}h1{font-size:1.4rem;margin:0 0 4px}.sub{color:var(--muted);margin:0 0 20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px;margin-bottom:16px}
input,select{font:inherit;padding:9px 10px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--text);width:100%}
.row{display:grid;grid-template-columns:1fr 2fr 140px auto;gap:10px;align-items:end}label{font-size:.85rem;color:var(--muted)}
button{font:inherit;font-weight:600;border:0;border-radius:8px;padding:9px 14px;background:var(--accent);color:#fff;cursor:pointer}
button.sec{background:transparent;color:var(--text);border:1px solid var(--line)}button.del{background:transparent;color:var(--err);border:1px solid var(--line)}
.feed h3{margin:0 0 6px;font-size:1.05rem}.meta{color:var(--muted);font-size:.88rem;margin:4px 0}
.ok{color:var(--ok)}.err{color:var(--err)}.run{color:var(--warn)}.btns{display:flex;gap:8px;margin-top:10px}
@media(max-width:700px){.row{grid-template-columns:1fr}}
</style></head><body><main>
<h1>Feed Hub</h1><p class="sub">Wklej adres XML z IdoSell. Dostaniesz stały link dla Doofindera, który odświeża się sam.</p>
<form class="card row" method="post" action="/add">
<div><label>Nazwa</label><input name="name" required placeholder="np. euroland.pl"></div>
<div><label>Adres pliku XML z IdoSell</label><input name="url" required placeholder="https://..."></div>
<div><label>Odświeżaj co</label><select name="interval"><option value="60">1 godzinę</option><option value="240" selected>4 godziny</option><option value="720">12 godzin</option><option value="1440">24 godziny</option></select></div>
<button>Dodaj</button></form>
__FEEDS__
</main></body></html>"""


def render(request: Request) -> str:
    base = BASE_URL or str(request.base_url).rstrip("/")
    cards = []
    for f in load():
        link = f"{base}/f/{f['id']}-{f['token']}.xml"
        st = f.get("status", "pending")
        stt = {"ok": '<span class="ok">działa</span>', "error": '<span class="err">błąd</span>',
               "running": '<span class="run">trwa odświeżanie…</span>'}.get(st, '<span class="run">oczekuje</span>')
        msg = f'<div class="meta err">{html.escape(f.get("message",""))}</div>' if f.get("message") else ""
        keep = '<div class="meta">Serwowana jest ostatnia dobra wersja pliku.</div>' if st == "error" and f.get("last_ok") else ""
        info = f'{f.get("products","-")} produktów · {html.escape(f.get("format","-"))} · ostatnio OK: {ago(f.get("last_ok"))} · co {f.get("interval_min",240)//60} h'
        cards.append(f"""<div class="card feed"><h3>{html.escape(f['name'])} · {stt}</h3>
<div class="meta">{info}</div>{msg}{keep}
<div style="margin-top:10px"><label>Link dla Doofindera</label><input readonly value="{html.escape(link)}" onclick="this.select()"></div>
<div class="btns"><form method="post" action="/refresh/{f['id']}"><button class="sec">Odśwież teraz</button></form>
<form method="post" action="/delete/{f['id']}" onsubmit="return confirm('Usunąć ten feed? Link przestanie działać.')"><button class="del">Usuń</button></form></div></div>""")
    return PAGE.replace("__FEEDS__", "".join(cards) or '<p class="sub">Nie dodano jeszcze żadnego feedu.</p>')


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(admin)])
def index(request: Request):
    return render(request)


@app.post("/add", dependencies=[Depends(admin)])
def add(name: str = Form(...), url: str = Form(...), interval: int = Form(240)):
    url = url.strip()
    try:
        check_url(url)
    except Exception as e:
        raise HTTPException(400, str(e))
    fid = secrets.token_hex(4)
    with _conf_lock:
        feeds = load()
        feeds.append({"id": fid, "token": secrets.token_urlsafe(12).replace("-", "x").replace("_", "y"),
                      "name": name.strip()[:80], "url": url, "interval_min": max(30, interval),
                      "created": time.time(), "status": "pending"})
        save(feeds)
    refresh_async(fid)
    return RedirectResponse("/", 303)


@app.post("/refresh/{fid}", dependencies=[Depends(admin)])
def do_refresh(fid: str):
    refresh_async(fid)
    return RedirectResponse("/", 303)


@app.post("/delete/{fid}", dependencies=[Depends(admin)])
def delete(fid: str):
    with _conf_lock:
        save([f for f in load() if f["id"] != fid])
    (OUT / f"{fid}.xml").unlink(missing_ok=True)
    return RedirectResponse("/", 303)
