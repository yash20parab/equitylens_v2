import os, csv, time, hashlib, hmac, secrets, functools, threading
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
import requests, pandas as pd, yfinance as yf
from flask import Flask, request, session, jsonify, abort

app = Flask(__name__)
app.json.sort_keys = False  # keep column order
app.secret_key = os.getenv("SECRET_KEY") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=bool(os.getenv("RENDER")))

def cached(ttl):
    def deco(f):
        store = {}
        @functools.wraps(f)
        def wrap(*a):
            hit = store.get(a)
            if hit and time.time() - hit[0] < ttl: return hit[1]
            value = f(*a)
            if len(store) > 300: store.clear()
            store[a] = (time.time(), value)
            return value
        return wrap
    return deco

with open("stocks.csv") as f:
    SYMBOLS = [r["symbol"] for r in csv.DictReader(f)]

def yahoo(s):  # numeric BSE scrip codes need .BO on Yahoo
    return s[:-3] + ".BO" if s.endswith(".NS") and s[:-3].isdigit() else s

@cached(3600)
def info(s): return yf.Ticker(yahoo(s)).info

@cached(300)
def history(s, period):
    h = yf.Ticker(yahoo(s)).history(period=period).dropna(subset=["Close"])
    if h.empty: raise ValueError(f"No price data for {s}")
    h.index = h.index.tz_localize(None).normalize()
    return h

def nums(series): return [None if pd.isna(v) else round(float(v), 2) for v in series]
def days(index): return [d.strftime("%Y-%m-%d") for d in index]
def rng(): 
    r = request.args.get("range", "1y")
    return r if r in ("1mo", "3mo", "6mo", "1y", "2y", "ytd", "max") else "1y"

@app.errorhandler(Exception)
def failed(e):
    code = getattr(e, "code", 500)
    if code == 500: app.logger.exception(e)
    return jsonify(error=getattr(e, "description", "Data source failed. Try again shortly.")), code

@app.get("/")
def home(): return app.send_static_file("index.html")

@app.get("/api/symbols")
def symbols(): return jsonify(SYMBOLS)

@app.get("/api/stock/<s>")
def stock(s):
    if s not in SYMBOLS: abort(404, "Unknown symbol")
    h, i = history(s, "max"), info(s)
    c = h.Close
    d = c.diff()
    rsi = 100 - 100 / (1 + d.clip(lower=0).rolling(14).mean() / (-d.clip(upper=0)).rolling(14).mean())
    cut = {"6mo": 126, "1y": 252, "2y": 504}.get(rng(), len(h))
    ma50, ma200 = c.rolling(50).mean(), c.rolling(200).mean()
    keys = "longName marketCap fiftyTwoWeekHigh trailingPE forwardPE priceToBook profitMargins returnOnEquity returnOnAssets enterpriseToRevenue enterpriseToEbitda debtToEquity dividendYield payoutRatio beta longBusinessSummary".split()
    return jsonify(info={k: i.get(k) for k in keys},
        last=nums(c[-1:])[0], change=nums(c.pct_change()[-1:] * 100)[0],
        volume=float(h.Volume.iloc[-1]), rsi=nums(rsi[-1:])[0],
        ma50=nums(ma50[-1:])[0], ma200=nums(ma200[-1:])[0],
        volatility=round(float(c[-252:].pct_change().std() * 252**.5 * 100), 2),
        volchange=nums([(h.Volume[-5:].mean() / h.Volume[-10:-5].mean() - 1) * 100])[0],
        x=days(h.index[-cut:]), ma50s=nums(ma50[-cut:]), ma200s=nums(ma200[-cut:]),
        **{k.lower(): nums(h[k][-cut:]) for k in ("Open", "High", "Low", "Close")},
        volumes=nums(h.Volume[-cut:]))

NIFTY = "TATASTEEL NTPC WIPRO ITC RELIANCE SHRIRAMFIN ONGC COALINDIA BHARTIARTL INDUSINDBK HINDALCO KOTAKBANK TATACONSUM HDFCLIFE LT TCS CIPLA TRENT ADANIENT BAJAJFINSV BRITANNIA BAJFINANCE TITAN NESTLEIND ULTRACEMCO HEROMOTOCO BAJAJ-AUTO MARUTI APOLLOHOSP HDFCBANK ICICIBANK INFY SBIN HINDUNILVR HCLTECH SUNPHARMA M&M AXISBANK POWERGRID TMPV ADANIPORTS JSWSTEEL ASIANPAINT BEL TECHM GRASIM EICHERMOT BPCL DRREDDY".split()

@cached(86400)
def meta():
    def one(s):
        try:
            i = info(s + ".NS")
            return s, (i.get("longName", s), i.get("sector", "Other"), i["marketCap"] / 1e7, i.get("sharesOutstanding"))
        except Exception: return s, None
    with ThreadPoolExecutor(8) as ex:
        out = {s: v for s, v in ex.map(one, NIFTY) if v}
    if not out: raise ValueError("No company data")
    return out

@cached(300)
def heat():
    m = meta()
    px = yf.download([s + ".NS" for s in m], period="7d", progress=False, auto_adjust=False)["Close"]
    rows = []
    for s, (name, sector, cap, shares) in m.items():
        c = px[s + ".NS"].dropna()
        if len(c) < 2: continue
        last = float(c.iloc[-1])
        rows.append(dict(name=name, sector=sector, cap=round(last * shares / 1e7 if shares else cap),
            price=round(last, 2), change=round((last / float(c.iloc[-2]) - 1) * 100, 2)))
    if not rows: raise ValueError("No prices")
    return rows

@app.get("/api/heatmap")
def heatmap(): return jsonify(heat())

# ---------- accounts and portfolio ----------
@functools.lru_cache
def db():
    url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY")
    if not (url and key): abort(503, "Set SUPABASE_URL and SUPABASE_KEY to enable accounts.")
    from supabase import create_client
    return create_client(url, key)

def pbkdf(pw, salt): return f"{salt}${hashlib.pbkdf2_hmac('sha256', pw.encode(), salt.encode(), 300000).hex()}"

def body():
    if not request.is_json: abort(415, "JSON only")
    return request.get_json()

def user():
    return session.get("u") or abort(401, "Please log in.")

@app.get("/api/me")
def me(): return jsonify(user=session.get("u"))

@app.post("/api/auth")
def auth():
    d = body()
    u, p = str(d.get("username", "")).strip(), str(d.get("password", ""))
    if not u or not p: abort(400, "Enter a username and password.")
    table = db().table("users")
    rows = table.select("password").eq("username", u).execute().data
    if d.get("mode") == "register":
        if rows: abort(409, "That username is taken.")
        if len(p) < 8: abort(400, "Use at least 8 characters.")
        db().table("users").insert({"username": u, "password": pbkdf(p, secrets.token_hex(16))}).execute()
    else:
        old = rows[0]["password"] if rows else ""
        legacy = "$" not in old
        test = hashlib.sha256(p.encode()).hexdigest() if legacy else pbkdf(p, old.split("$")[0])
        if not old or not hmac.compare_digest(old, test): abort(401, "Wrong username or password.")
        if legacy:  # upgrade accounts made by the old Streamlit app
            db().table("users").update({"password": pbkdf(p, secrets.token_hex(16))}).eq("username", u).execute()
    session["u"] = u
    return jsonify(user=u)

@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)

def holdings():
    return db().table("portfolios").select("ticker,shares,buy_price").eq("username", user()).execute().data

@app.post("/api/portfolio")
def edit():
    d, u = body(), user()
    action, t = d.get("action"), d.get("ticker")
    t_query = db().table("portfolios")
    if action == "clear":
        t_query.delete().eq("username", u).execute()
        return jsonify(ok=True)
    if t not in SYMBOLS: abort(400, "Pick a symbol from the list.")
    n, price = int(d.get("shares") or 0), float(d.get("price") or 0)
    old = next((r for r in holdings() if r["ticker"] == t), None)
    have, cost = (old["shares"], old["buy_price"]) if old else (0, 0)
    if n <= 0 or (action == "add" and price <= 0): abort(400, "Shares and price must be above zero.")
    if action == "remove":
        if n > have: abort(400, f"You only have {have} shares.")
        total = have - n
    else:
        total = have + n
        cost = (have * cost + n * price) / total
    row = {"username": u, "ticker": t, "shares": total, "buy_price": cost}
    if not total: db().table("portfolios").delete().eq("username", u).eq("ticker", t).execute()
    elif old: db().table("portfolios").update(row).eq("username", u).eq("ticker", t).execute()
    else: t_query.insert(row).execute()
    return jsonify(ok=True)

def analyse(period):
    hold = holdings()
    if not hold: return {"rows": []}
    nifty = history("^NSEI", period).Close
    nret = (nifty.iloc[-1] / nifty.iloc[0] - 1) * 100
    rows, prices, value = [], {}, {}
    for h in hold:
        t, n, buy = h["ticker"], h["shares"], h["buy_price"]
        hist, i = history(t, period), info(t)
        last, c = hist.Close.iloc[-1], hist.Close
        beta, pl, drift = i.get("beta") or 0, (last - buy) * n, c.diff().mean()
        prices[t], value[t] = c, c * n
        rows.append({"Ticker": t, "Shares": n, "Buy price": buy, "Price": last, "Value": last * n, "P/L": pl,
            "Beta": beta, "CAPM %": (.06 + beta * (nret / 100 - .06)) * 100,
            "Div yield %": i.get("dividendYield") or 0,
            "Day range %": (hist.High.iloc[-1] - hist.Low.iloc[-1]) / last * 100,
            "vs Nifty %": (c.iloc[-1] / c.iloc[0] - 1) * 100 - nret,
            "Breakeven days": int(-pl / (drift * n)) if pl < 0 and drift > 0 else None,
            "Sector": i.get("sector", "Unknown")})
    rows = [{k: round(float(v), 2) if isinstance(v, float) else v for k, v in r.items()} for r in rows]
    total = pd.DataFrame(value).ffill().dropna().sum(axis=1)
    both = pd.concat([total, nifty], axis=1, join="inner").dropna()
    r = both.pct_change().dropna()
    worth = sum(x["Value"] for x in rows)
    spent = sum(h["shares"] * h["buy_price"] for h in hold)
    weighted = lambda k: sum(x[k] * x["Value"] for x in rows) / worth
    stats = {"Invested ₹": spent, "Value ₹": worth, "P/L ₹": worth - spent, "P/L %": (worth / spent - 1) * 100,
        "Beta": weighted("Beta"), "CAPM %": weighted("CAPM %"), "Div yield %": weighted("Div yield %"),
        "Return %": (total.iloc[-1] / total.iloc[0] - 1) * 100, "Nifty return %": nret,
        "Tracking error %": (r.iloc[:, 0] - r.iloc[:, 1]).std() * 100, "Correlation": r.iloc[:, 0].corr(r.iloc[:, 1])}
    norm = lambda s: {"x": days(s.index), "y": nums(s / s.iloc[0] * 100)}
    return {"rows": rows, "stats": {k: None if pd.isna(v) else round(float(v), 2) for k, v in stats.items()},
        "compare": {"Portfolio": norm(both.iloc[:, 0]), "Nifty 50": norm(both.iloc[:, 1])},
        "stocks": {t: norm(s) for t, s in prices.items()}}

@app.get("/api/analysis")
def analysis(): return jsonify(analyse(rng()))

@app.post("/api/insights")
def insights():
    body(); user()
    key = os.getenv("GEMINI_API_KEY") or abort(503, "Set GEMINI_API_KEY to enable AI insights.")
    rows = analyse("1y")["rows"] or abort(400, "Add a stock first.")
    model = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
    res = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        headers={"x-goog-api-key": key}, timeout=90, json={"contents": [{"parts": [{"text":
        "Analyse this Indian stock portfolio in plain text: description, key risks, strengths.\n" + pd.DataFrame(rows).to_string()}]}]})
    if not res.ok: abort(502, f"Gemini returned {res.status_code}.")
    return jsonify(text="".join(p.get("text", "") for p in res.json()["candidates"][0]["content"]["parts"]))

@cached(600)
def headlines(t):
    res = requests.get(f"https://news.google.com/rss/search?q={quote(t.split('.')[0])}+stock&hl=en-IN&gl=IN&ceid=IN:en", timeout=6)
    res.raise_for_status()
    return [{"ticker": t, "title": i.findtext("title"), "link": i.findtext("link"), "source": i.findtext("source")}
            for i in ET.fromstring(res.content).findall(".//item")[:4]]

@app.get("/api/news")
def news():
    with ThreadPoolExecutor(6) as ex:
        return jsonify([n for group in ex.map(headlines, [h["ticker"] for h in holdings()]) for n in group])

def warm():
    try: heat()
    except Exception as e: app.logger.warning(e)
threading.Thread(target=warm, daemon=True).start()

if __name__ == "__main__": app.run(port=int(os.getenv("PORT", 5000)))
