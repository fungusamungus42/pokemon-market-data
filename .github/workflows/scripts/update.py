#!/usr/bin/env python3
"""Daily TCGplayer price capture for English Pokémon singles (via tcgcsv.com).

Writes (all in data/):
  groups.json      every English Pokémon set: {groupId: {n, a, d, s}}
  catalog.json     every single card: {productId: {g, n, no, r, t}}
  hist.json.gz     price history for the investment universe:
                   {"dates": [...], "p": {"productId|subtype": [market or null, ...]}}
                   universe = any card printing whose market price reached $5+
  latest.json.gz   today's full price list: {"date", "p": {"pid|sub": [market, low, mid]}}
  state.json       bookkeeping (backfill done, last date)
Backfill: on the first run (or when control/backfill.txt changes) monthly points
from tcgcsv's daily archives, every month since Feb 2024, are added to hist.json.gz.
"""
import datetime as dt, gzip, io, json, os, shutil, sys, tempfile, time, urllib.request

BASE = "https://tcgcsv.com/tcgplayer/3"
ARCH = "https://tcgcsv.com/archive/tcgplayer/prices-{d}.ppmd.7z"
UA = {"User-Agent": "pokemon-market-data/1.0 (+https://github.com/fungusamungus42/pokemon-market-data)"}
DATA = "data"
UNIVERSE_MIN = 5.0
KEEP_DAILY_DAYS = 120
SUB = {"Normal": "N", "Holofoil": "H", "Reverse Holofoil": "R", "1st Edition": "1", "Unlimited": "U",
       "1st Edition Holofoil": "1H", "Unlimited Holofoil": "UH"}


def log(*a):
    print(*a, flush=True)


def get(url, tries=5, timeout=90):
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa
            if k == tries - 1:
                raise
            log(f"  retry {k+1} {url}: {e}")
            time.sleep(4 * (k + 1))


def jget(url):
    return json.loads(get(url))


def load(name, default):
    p = os.path.join(DATA, name)
    if not os.path.exists(p):
        return default
    if p.endswith(".gz"):
        with gzip.open(p, "rt", encoding="utf-8") as f:
            return json.load(f)
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save(name, obj):
    p = os.path.join(DATA, name)
    tmp = p + ".tmp"
    if p.endswith(".gz"):
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=9) as f:
            json.dump(obj, f, separators=(",", ":"), ensure_ascii=False)
    else:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    os.replace(tmp, p)


def ext(prod, key):
    for e in prod.get("extendedData") or []:
        if e.get("name") == key:
            return (e.get("value") or "").strip()
    return ""


def price_rows(rows):
    out = {}
    for r in rows:
        m = r.get("marketPrice")
        sub = SUB.get(r.get("subTypeName") or "", (r.get("subTypeName") or "X")[:3])
        out[f"{r['productId']}|{sub}"] = [m, r.get("lowPrice"), r.get("midPrice")]
    return out


def refresh_catalog():
    groups = jget(BASE + "/groups")["results"]
    G, cat, prices = {}, {}, {}
    for i, g in enumerate(groups):
        gid = str(g["groupId"])
        G[gid] = {"n": g.get("name"), "a": g.get("abbreviation"), "d": (g.get("publishedOn") or "")[:10],
                  "s": bool(g.get("isSupplemental"))}
        try:
            prods = jget(f"{BASE}/{gid}/products")["results"]
            pr = jget(f"{BASE}/{gid}/prices")["results"]
        except Exception as e:  # noqa
            log(f"  group {gid} {g.get('name')}: {e}")
            continue
        for p in prods:
            no, rar = ext(p, "Number"), ext(p, "Rarity")
            if not no or not rar or rar.lower() == "code card":
                continue  # sealed product, code cards
            cat[str(p["productId"])] = {"g": gid, "n": p.get("name"), "no": no, "r": rar, "t": ext(p, "CardType")}
        prices.update(price_rows(pr))
        if i % 40 == 0:
            log(f"  {i+1}/{len(groups)} groups")
        time.sleep(0.15)
    return G, cat, prices


def archive_prices(day):
    """All English Pokémon prices from tcgcsv's archive for one day."""
    import py7zr
    tmp = tempfile.mkdtemp()
    try:
        path = os.path.join(tmp, "a.7z")
        with open(path, "wb") as f:
            f.write(get(ARCH.format(d=day), timeout=600))
        with py7zr.SevenZipFile(path) as z:
            names = [n for n in z.getnames() if n.startswith(f"{day}/3/") and n.endswith("/prices")]
        with py7zr.SevenZipFile(path) as z:
            z.extract(path=tmp, targets=names)
        out = {}
        for n in names:
            fp = os.path.join(tmp, n)
            if os.path.exists(fp):
                with open(fp, encoding="utf-8") as f:
                    out.update(price_rows(json.load(f).get("results", [])))
        return out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def add_point(H, day, prices, cat):
    """Add one dated column; grow the universe with any single at $5+."""
    if day in H["dates"]:
        return False
    for k, v in prices.items():
        if k.split("|")[0] in cat and v[0] is not None and v[0] >= UNIVERSE_MIN and k not in H["p"]:
            H["p"][k] = [None] * len(H["dates"])
    # insert in date order
    idx = sorted(H["dates"] + [day]).index(day)
    H["dates"].insert(idx, day)
    for k, ser in H["p"].items():
        v = prices.get(k)
        ser.insert(idx, None if v is None or v[0] is None else round(v[0], 2))
    return True


def thin(H, today):
    t = dt.date.fromisoformat(today)
    keep, seen = [], set()
    for k, d in enumerate(H["dates"]):
        dd = dt.date.fromisoformat(d)
        wk = dd.isocalendar()[:2]
        if (t - dd).days <= KEEP_DAILY_DAYS or d.endswith("-22") or wk not in seen:
            keep.append(k)
            seen.add(wk)
    if len(keep) == len(H["dates"]):
        return
    H["dates"] = [H["dates"][k] for k in keep]
    for key in H["p"]:
        H["p"][key] = [H["p"][key][k] for k in keep]


def main():
    os.makedirs(DATA, exist_ok=True)
    state = load("state.json", {})
    stamp = get("https://tcgcsv.com/last-updated.txt").decode().strip()
    today = stamp[:10]
    log("tcgcsv last updated", stamp)
    G, cat, prices = refresh_catalog()
    if len(cat) < 5000 or len(prices) < 20000:
        log(f"FAILED: catalog {len(cat)} cards, {len(prices)} prices; keeping previous data")
        sys.exit(1)
    save("groups.json", G)
    save("catalog.json", cat)
    save("latest.json.gz", {"date": today, "p": prices})
    H = load("hist.json.gz", {"dates": [], "p": {}})
    added = add_point(H, today, prices, cat)
    log(f"catalog {len(cat)} singles in {len(G)} sets; {len(prices)} prices; today {'added' if added else 'already stored'}")

    ctl = ""
    if os.path.exists("control/backfill.txt"):
        ctl = open("control/backfill.txt").read().strip()
    if ctl and state.get("backfill") != ctl:
        start = dt.date(2024, 2, 22)
        days, d = [], start
        while d.isoformat() < today:
            days.append(d.isoformat())
            y, m = (d.year + (d.month // 12), d.month % 12 + 1)
            d = dt.date(y, m, 22)
        days = [x for x in days if x not in H["dates"]]
        log(f"backfill {len(days)} monthly points")
        snaps = {}
        for day in days:
            try:
                ap = archive_prices(day)
                snaps[day] = {k: v[0] for k, v in ap.items() if k.split("|")[0] in cat and v[0] is not None}
                log(f"  {day}: {len(snaps[day])} single prices")
            except Exception as e:  # noqa
                log(f"  {day}: FAILED {e}")
        # universe across every date, so a card's history before it reached $5 is kept too
        uni = set(H["p"])
        for sp in snaps.values():
            uni.update(k for k, m in sp.items() if m >= UNIVERSE_MIN)
        for k in uni:
            H["p"].setdefault(k, [None] * len(H["dates"]))
        for day in sorted(snaps):
            sp = snaps[day]
            idx = sorted(H["dates"] + [day]).index(day)
            H["dates"].insert(idx, day)
            for k, ser in H["p"].items():
                m = sp.get(k)
                ser.insert(idx, None if m is None else round(m, 2))
        snaps = None
        ti = H["dates"].index(today)
        for k, ser in H["p"].items():
            v = prices.get(k)
            if ser[ti] is None and v is not None and v[0] is not None:
                ser[ti] = round(v[0], 2)
        state["backfill"] = ctl
    thin(H, today)
    save("hist.json.gz", H)
    state["last"] = today
    state["universe"] = len(H["p"])
    state["points"] = len(H["dates"])
    save("state.json", state)
    log(f"history: {len(H['p'])} card printings, {len(H['dates'])} dates ({H['dates'][0]} to {H['dates'][-1]})")


if __name__ == "__main__":
    main()
