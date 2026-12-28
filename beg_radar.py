#!/usr/bin/env python3
"""BEG Radar: prati cene letova iz Beograda i javlja kad iskoči dobra ponuda."""
import html, json, os, secrets, sqlite3, statistics, subprocess, sys, threading, time, webbrowser
import urllib.parse, urllib.request
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DIR = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(DIR, "podesavanja.json")
DB = os.path.join(DIR, "cene.db")
PORT = 8765
DEFAULTS = {"token": "", "tg_token": "", "tg_chat": "", "interval": 2, "pad": 30,
            "plafon": 40, "zelje": "BKK:450, PEK:350", "trzista": "rs,de,ru"}
NAMES = {"BKK": "Bangkok", "HKT": "Phuket", "PEK": "Peking", "BJS": "Peking", "SHA": "Šangaj",
         "CAN": "Guangdžou", "HKG": "Hong Kong", "TYO": "Tokio", "SEL": "Seul", "DPS": "Bali",
         "MLE": "Maldivi", "DXB": "Dubai", "IST": "Istanbul", "NYC": "Njujork", "MIA": "Majami",
         "LON": "London", "PAR": "Pariz", "ROM": "Rim", "BCN": "Barselona", "MIL": "Milano"}
STATE = {"deals": [], "poslednje": "još nije provereno", "greska": ""}
LOCK = threading.Lock()
WAKE = threading.Event()
FORM_KEY = secrets.token_hex(16)

def load():
    try:
        with open(CFG, encoding="utf-8") as f:
            return {**DEFAULTS, **json.load(f)}
    except FileNotFoundError:
        return dict(DEFAULTS)

def save(c):
    with open(CFG, "w", encoding="utf-8") as f:
        json.dump(c, f, indent=2, ensure_ascii=False)

def db():
    c = sqlite3.connect(DB)
    c.execute("CREATE TABLE IF NOT EXISTS dnevno(ruta TEXT, dan TEXT, cena REAL, PRIMARY KEY(ruta, dan))")
    c.execute("CREATE TABLE IF NOT EXISTS javljeno(ruta TEXT PRIMARY KEY, cena REAL, kad REAL)")
    return c

def fetch(cfg):
    out, errors, ok = [], [], 0
    for market in [m.strip() for m in cfg["trzista"].split(",") if m.strip()]:
        for one_way in ("true", "false"):
            q = urllib.parse.urlencode({"origin": "BEG", "currency": "eur", "one_way": one_way,
                "sorting": "price", "unique": "false", "limit": 1000, "market": market})
            req = urllib.request.Request("https://api.travelpayouts.com/aviasales/v3/prices_for_dates?" + q,
                                         headers={"X-Access-Token": cfg["token"]})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    j = json.load(r)
                if not j.get("success"):
                    raise RuntimeError(j.get("error", "API greška"))
                ok += 1
                for x in j.get("data", []):
                    out.append({**x, "one_way": one_way == "true"})
            except Exception as e:
                errors.append(f"{market}: {e}")
            time.sleep(0.5)
    if not ok:
        raise RuntimeError("; ".join(errors) or "nema tržišta u podešavanjima")
    return out

def wishes(text):
    res = {}
    for part in text.split(","):
        k, _, v = part.partition(":")
        try:
            res[k.strip().upper()] = float(v)
        except ValueError:
            pass
    return res

def analyze(rows, cfg, con, today=None):
    """Vraća (sve najjeftinije po ruti, nove ponude za javljanje)."""
    today = today or date.today().isoformat()
    best = {}
    for x in rows:
        price, dest, dep = x.get("price"), x.get("destination"), str(x.get("departure_at", ""))[:10]
        if not price or not dest or dep < today:
            continue
        key = f"{dest}|{'jedan smer' if x['one_way'] else 'povratna'}"
        if key not in best or price < best[key]["price"]:
            best[key] = x
    deals, news, want = [], [], wishes(cfg["zelje"])
    for key, x in best.items():
        dest, kind = key.split("|")
        price = float(x["price"])
        hist = [r[0] for r in con.execute(
            "SELECT cena FROM dnevno WHERE ruta=? AND dan<? AND dan>=date(?, '-60 day')", (key, today, today))]
        normal = statistics.median(hist) if len(hist) >= 5 else None
        drop = round((1 - price / normal) * 100) if normal else None
        reasons = []
        if drop is not None and drop >= float(cfg["pad"]):
            reasons.append(f"{drop}% ispod uobičajene ({normal:.0f} €)")
        if dest in want and price <= want[dest]:
            reasons.append(f"ispod tvog limita od {want[dest]:.0f} €")
        if price <= float(cfg["plafon"]):
            reasons.append(f"ispod {float(cfg['plafon']):.0f} €")
        dep = str(x["departure_at"])[:10]
        link = str(x.get("link", ""))
        d = {"ruta": key, "dest": NAMES.get(dest, dest), "tip": kind, "cena": price, "pad": drop,
             "polazak": dep, "povratak": str(x.get("return_at") or "")[:10],
             "presedanja": x.get("transfers"), "razlog": ", ".join(reasons),
             "lastminute": (date.fromisoformat(dep) - date.fromisoformat(today)).days <= 21,
             "link": "https://www.aviasales.com" + link if link.startswith("/") else "https://www.aviasales.com"}
        deals.append(d)
        if reasons:
            old = con.execute("SELECT cena, kad FROM javljeno WHERE ruta=?", (key,)).fetchone()
            if not old or price <= old[0] * 0.95 or time.time() - old[1] > 3 * 86400:
                news.append(d)
        con.execute("INSERT INTO dnevno VALUES(?,?,?) ON CONFLICT(ruta,dan) DO UPDATE SET cena=min(cena,excluded.cena)",
                    (key, today, price))
    con.commit()
    deals.sort(key=lambda d: (not d["razlog"], -(d["pad"] or 0), d["cena"]))
    news.sort(key=lambda d: (-(d["pad"] or 0), d["cena"]))
    return deals, news

def desktop(title, body):
    try:
        if sys.platform == "darwin":
            subprocess.run(["osascript", "-e", "on run a", "-e",
                "display notification (item 2 of a) with title (item 1 of a) sound name \"Glass\"",
                "-e", "end run", title, body], timeout=15)
        elif os.name == "nt":
            ps = ("Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
                  "$n=New-Object System.Windows.Forms.NotifyIcon;$n.Icon=[System.Drawing.SystemIcons]::Information;"
                  "$n.Visible=$true;$n.ShowBalloonTip(10000,$env:BR_T,$env:BR_B,'Info');Start-Sleep 10;$n.Dispose()")
            subprocess.Popen(["powershell", "-NoProfile", "-Command", ps],
                             env={**os.environ, "BR_T": title, "BR_B": body})
        else:
            subprocess.run(["notify-send", title, body], timeout=15)
    except Exception as e:
        print("Notifikacija nije uspela:", e)

def telegram(cfg, text):
    if not (cfg["tg_token"] and cfg["tg_chat"]):
        return True
    data = urllib.parse.urlencode({"chat_id": cfg["tg_chat"], "text": text}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{cfg['tg_token']}/sendMessage", data, timeout=20).close()
        return True
    except Exception as e:
        print("Telegram nije uspeo:", e)
        return False

def connect_telegram():
    cfg = load()
    if not cfg["tg_token"]:
        return "Prvo upiši Telegram bot token."
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{cfg['tg_token']}/getUpdates", timeout=20) as r:
            updates = json.load(r)["result"]
    except Exception as e:
        return f"Telegram greška (proveri token): {e}"
    chats = [u["message"]["chat"] for u in updates if u.get("message", {}).get("chat", {}).get("type") == "private"]
    if chats:
        cfg["tg_chat"] = str(chats[-1]["id"])
        save(cfg)
    elif not cfg["tg_chat"]:
        return "Ne vidim poruku. Pošalji svom botu /start pa klikni ponovo."
    if telegram(cfg, "✈ BEG Radar je povezan. Ovde ti stižu ponude."):
        return "Telegram povezan, proveri telefon."
    return "Slanje nije uspelo, proveri token."

def line(d):
    back = f" – {d['povratak']}" if d["povratak"] else ""
    return f"{d['dest']} {d['cena']:.0f} € ({d['tip']}, {d['polazak']}{back}): {d['razlog']}"

def check(popup=True):
    cfg = load()
    if not cfg["token"]:
        return
    try:
        rows = fetch(cfg)
        con = db()
        try:
            deals, news = analyze(rows, cfg, con)
            if news:
                top = news[:5]
                extra = f" (+{len(news) - 5} na tabli)" if len(news) > 5 else ""
                if popup:
                    desktop(f"✈ {len(news)} novih ponuda", line(top[0])[:200])
                sent = telegram(cfg, "✈ BEG Radar" + extra + "\n\n" + "\n\n".join(line(d) + "\n" + d["link"] for d in top))
                if sent:
                    for d in news:
                        con.execute("INSERT OR REPLACE INTO javljeno VALUES(?,?,?)", (d["ruta"], d["cena"], time.time()))
                    con.commit()
                elif not popup:
                    raise RuntimeError("Telegram slanje nije uspelo")
        finally:
            con.close()
        with LOCK:
            STATE.update(deals=deals, greska="", poslednje=datetime.now().strftime("%d.%m. %H:%M"))
        print(f"{STATE['poslednje']}: {len(deals)} ruta, {len(news)} novih ponuda")
    except Exception as e:
        with LOCK:
            STATE["greska"] = str(e)
        print("Greška:", e)

def loop():
    while True:
        check()
        WAKE.wait(max(1, int(load()["interval"])) * 60)
        WAKE.clear()

def page():
    c, e = load(), lambda v: html.escape(str(v), quote=True)
    def field(k, label, kind="text"):
        return f'<label>{label}<input name="{k}" type="{kind}" value="{e(c[k])}"></label>'
    with LOCK:
        st = dict(STATE)
    rows = "".join(
        f"<tr class='{'hit' if d['razlog'] else ''}'><td>{e(d['dest'])}{' ⚡' if d['lastminute'] else ''}</td>"
        f"<td><b>{d['cena']:.0f} €</b></td><td>{e(d['tip'])}</td><td>{e(d['polazak'])} {e(d['povratak'])}</td>"
        f"<td>{e(d['presedanja'])}</td><td>{e(d['razlog'])}</td><td><a href='{e(d['link'])}' target='_blank' rel='noopener'>otvori</a></td></tr>"
        for d in st["deals"][:300])
    return f"""<!doctype html><html lang="sr"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>BEG Radar</title><style>body{{font:15px system-ui;max-width:1000px;margin:0 auto;padding:16px;background:#14161b;color:#eceae4}}
h1{{font-family:monospace;color:#ffc021}}a{{color:#8fb0ff}}table{{width:100%;border-collapse:collapse}}td,th{{padding:6px;border-bottom:1px solid #2c313b;text-align:left}}
.hit{{background:#3a2f0b}}label{{display:block;margin:8px 0}}input{{display:block;width:100%;max-width:420px;padding:7px}}button{{padding:9px 16px;margin:6px 0}}</style>
<h1>BEG ✈ RADAR</h1><p>Poslednja provera: {e(st['poslednje'])} <span style="color:#ff8a80">{e(st['greska'])}</span></p><p><b>{e(st.get('tg', ''))}</b></p><p><a href="/">Osveži</a></p>
<details {'open' if not c['token'] else ''}><summary>Podešavanja</summary><form method="post"><input type="hidden" name="key" value="{FORM_KEY}">
{field('token', 'Travelpayouts API token', 'password')}{field('tg_token', 'Telegram bot token (opciono)', 'password')}{field('tg_chat', 'Telegram chat ID (opciono)')}
{field('interval', 'Proveravaj na koliko minuta (najmanje 1)', 'number')}{field('pad', 'Javi kad je % jeftinije od uobičajenog', 'number')}
{field('plafon', 'Uvek javi sve ispod (€)', 'number')}{field('zelje', 'Želje, npr. BKK:450, PEK:350')}{field('trzista', 'Tržišta')}
<button>Sačuvaj i proveri</button> <button name="akcija" value="telegram">Poveži Telegram i pošalji probu</button></form></details>
<p>Žuto = dobra ponuda. ⚡ = polazak u naredne 3 nedelje. Osveži stranicu za nove rezultate.</p>
<table><tr><th>Kuda</th><th>Cena</th><th>Tip</th><th>Datumi</th><th>Presedanja</th><th>Zašto</th><th></th></tr>{rows}</table></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def local(self):
        return self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")
    def do_GET(self):
        if not self.local():
            return self.send_error(403)
        body = page().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        f = {k: v[0].strip() for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode(), keep_blank_values=True).items()}
        if not self.local() or f.get("key") != FORM_KEY:
            return self.send_error(403)
        c = load()
        for k in DEFAULTS:
            if k in f:
                if k in ("interval", "pad", "plafon"):
                    try:
                        c[k] = max(0, int(float(f[k])))
                    except ValueError:
                        pass
                else:
                    c[k] = f[k]
        save(c)
        if f.get("akcija") == "telegram":
            result = connect_telegram()
            with LOCK:
                STATE["tg"] = result
        WAKE.set()
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()

def once():
    """Jedna provera, za server (GitHub Actions). Podešavanja dolaze iz okruženja."""
    cfg = dict(DEFAULTS)
    for key, env in (("token", "TRAVELPAYOUTS_TOKEN"), ("tg_token", "TG_TOKEN"), ("tg_chat", "TG_CHAT"),
                     ("zelje", "ZELJE"), ("pad", "PAD"), ("plafon", "PLAFON")):
        if os.environ.get(env, "").strip():
            cfg[key] = os.environ[env].strip()
    missing = [k for k in ("token", "tg_token", "tg_chat") if not cfg[k]]
    if missing:
        sys.exit("Nedostaju tajne (secrets): " + ", ".join(missing))
    save(cfg)
    if os.environ.get("PROBA") == "true" and not telegram(cfg, "✈ BEG Radar na GitHubu je povezan."):
        sys.exit(1)
    check(popup=False)
    if STATE["greska"]:
        sys.exit(1)

if __name__ == "__main__":
    if "--jednom" in sys.argv:
        once()
        sys.exit()
    url = f"http://127.0.0.1:{PORT}"
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    except OSError:
        webbrowser.open(url)
        sys.exit("Izgleda da BEG Radar već radi.")
    threading.Thread(target=loop, daemon=True).start()
    print("BEG Radar radi na", url, "- ne zatvaraj ovaj prozor.")
    webbrowser.open(url)
    server.serve_forever()
