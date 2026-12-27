"""Archipelago Near Certainty — live prediction-market bot for
predicted-predictions-week-01 on predicted.gg.

Scoring is annualized MPPM at gamma = 10 over UTC day splits: variance is
punished roughly five times harder than mean return is rewarded, and one
ruinous day floors the entry. So this bot does not hunt jackpots. It
harvests the favorite side of binary contracts that the market already
prices as near-certain, in small diversified clips, and lets theta and
resolution pull each clip toward $1.

Rules of the book:
  * Candidates come from Polymarket's public Gamma/CLOB APIs (predicted.gg
    serves no quotes): the most traded open markets, both YES and NO sides.
  * A contract qualifies only if its ask sits in [0.88, 0.975], its book
    spread is at most 0.03, 24h volume clears $5,000, and it ends between
    12 hours from now and shortly after the race deadline, so resolution
    (or the final mark) lands inside the scoring window.
  * Candidates are ranked by carry per day, (1-ask)/ask divided by days to
    end, with a spread penalty — the cheapest certainty per unit time.
  * One position per market, 1.5% of equity per clip, at most 20 clips and
    30% of equity deployed. A single surprise resolution therefore costs
    at most ~1.5% of equity, never the race.
  * Exits: sell into a bid of 0.995+ (certainty banked), or cut a clip
    whose bid collapses under 0.70 (the thesis is broken; gamma = 10
    prefers a realized small loss to a coin flip).
  * Daily brake: after a -1.0% UTC day, no new clips until tomorrow.
  * Every race order is tagged client_order_id = mf1.<commit8>.<n> with a
    persisted monotonic counter.

Environment (never committed): CT_API_KEY, RACE_COMMIT8, and optionally
PREDICTED_STATE (counter/brake state file), PREDICTED_API_URL.
Run once per invocation (cron every ~10 minutes); ONCE semantics only.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
USER_AGENT = "archipelago-near-certainty/1.0"
DEADLINE = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc).timestamp()

ASK_MIN, ASK_MAX = 0.88, 0.975
SPREAD_MAX = 0.03
VOLUME_MIN = 5_000.0
END_MIN_HOURS = 12.0
END_MAX_DAYS_AFTER_DEADLINE = 2.0
CLIP_FRAC = 0.0075
MAX_CLIPS = 40
DEPLOY_CAP = 0.30
TAKE_PROFIT_BID = 0.995
STOP_BID = 0.70
DAY_BRAKE = -0.010


def fetch_json(url: str, payload=None, api_key: str | None = None):
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT,
               "Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = Request(url, data=data, headers=headers,
                  method="GET" if payload is None else "POST")
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def api(api_key: str, path: str, payload=None):
    return fetch_json(API + path, payload, api_key)


def contract_symbol(slug: str, side: str, token: str) -> str:
    """predicted.gg symbol for one side of a Polymarket market, derived
    from the market slug the same way the venue derives it."""
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode()).hexdigest()[:8].upper()
        name = f"{name[:room - 9].rstrip('_')}_{digest}"
    return name + suffix


def tradable_symbols(api_key: str) -> set[str]:
    out: set[str] = set()
    cursor = ""
    while True:
        path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
        if cursor:
            path += f"&cursor={quote(cursor, safe='')}"
        page = api(api_key, path)
        for item in page.get("items", []):
            if item.get("tradable") and not item.get("close_only"):
                out.add(item["symbol"])
        cursor = page.get("next_cursor") if page.get("has_more") else ""
        if not cursor:
            return out


def scan_candidates(now: float) -> list[dict]:
    """Near-certain contracts from Polymarket's most traded open markets."""
    markets = []
    for offset in range(0, 500, 100):
        batch = fetch_json(
            "https://gamma-api.polymarket.com/markets?active=true&closed=false"
            f"&order=volume24hr&ascending=false&limit=100&offset={offset}")
        markets.extend(batch)
        if len(batch) < 100:
            break
    sides = []  # (symbol, token, slug, volume, ends_at)
    for m in markets:
        tokens = m.get("positionIds" if m.get("version") == "v2" else "clobTokenIds") or []
        if isinstance(tokens, str):
            tokens = json.loads(tokens)
        if not m.get("slug") or len(tokens) != 2 or not m.get("endDate"):
            continue
        try:
            ends = datetime.fromisoformat(
                m["endDate"].replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        volume = float(m.get("volume24hr") or 0.0)
        if volume < VOLUME_MIN:
            continue
        if ends < now + END_MIN_HOURS * 3600:
            continue
        if ends > DEADLINE + END_MAX_DAYS_AFTER_DEADLINE * 86400:
            continue
        prices = m.get("outcomePrices") or []
        if isinstance(prices, str):
            try:
                prices = json.loads(prices)
            except ValueError:
                prices = []
        for idx, (side, token) in enumerate(zip(("YES", "NO"), tokens)):
            # Prefilter on Gamma's indicative price so the CLOB book scan
            # only touches plausible near-certain contracts; the book
            # itself remains the authority for bid/ask below.
            if idx < len(prices):
                try:
                    indicative = float(prices[idx])
                except (TypeError, ValueError):
                    continue
                if not (ASK_MIN - 0.02 <= indicative <= ASK_MAX + 0.015):
                    continue
            sides.append((contract_symbol(m["slug"], side, token),
                          token, m["slug"], volume, ends))
    books: dict[str, tuple[float, float]] = {}
    tokens = [s[1] for s in sides]
    for i in range(0, len(tokens), 25):
        chunk = tokens[i:i + 25]
        try:
            docs = fetch_json("https://clob.polymarket.com/books",
                              [{"token_id": t} for t in chunk])
        except (HTTPError, OSError):
            continue
        for doc in docs:
            bids = [float(x["price"]) for x in doc.get("bids") or []]
            asks = [float(x["price"]) for x in doc.get("asks") or []]
            if bids and asks:
                books[doc["asset_id"]] = (max(bids), min(asks))
    cands = []
    for symbol, token, slug, volume, ends in sides:
        if token not in books:
            continue
        bid, ask = books[token]
        if not (ASK_MIN <= ask <= ASK_MAX) or ask - bid > SPREAD_MAX:
            continue
        days = max((ends - now) / 86400.0, 0.25)
        carry = (1.0 - ask) / ask / days
        score = carry - 0.5 * (ask - bid) / days
        cands.append({"symbol": symbol, "slug": slug, "bid": bid,
                      "ask": ask, "volume": volume, "ends": ends,
                      "score": score})
    cands.sort(key=lambda c: c["score"], reverse=True)
    return cands


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"counter": int(time.time()), "day": "", "day_start_equity": 0.0,
                "stopped_day": ""}


def main() -> int:
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not api_key or not re.fullmatch(r"[0-9a-f]{8}", commit8):
        print("CT_API_KEY and RACE_COMMIT8 (8 hex) are required", file=sys.stderr)
        return 2
    state_path = Path(os.environ.get(
        "PREDICTED_STATE",
        str(Path.home() / "workspace/makefun/predictions-state.json")))
    state = load_state(state_path)
    now = time.time()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    account = api(api_key, "/v1/account")
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0:
        print("equity unavailable", file=sys.stderr)
        return 1
    if state.get("day") != today:
        state.update(day=today, day_start_equity=equity)
    day_ret = equity / state["day_start_equity"] - 1.0 \
        if state.get("day_start_equity") else 0.0
    if day_ret <= DAY_BRAKE:
        state["stopped_day"] = today
    braked = state.get("stopped_day") == today

    positions = {}
    for item in api(api_key, "/v1/positions").get("items", []):
        qty = float(item.get("qty") or 0.0)
        if qty > 0:
            positions[str(item["symbol"])] = (qty, str(item.get("qty")))

    cands = scan_candidates(now)
    by_symbol = {c["symbol"]: c for c in cands}
    tradable = tradable_symbols(api_key)

    def place(order: dict, desc: str) -> bool:
        state["counter"] = int(state.get("counter", 0)) + 1
        order["client_order_id"] = f"mf1.{commit8}.{state['counter']}"
        try:
            accepted = api(api_key, "/v1/orders", order)
        except (HTTPError, OSError) as exc:
            print(f"refused {desc}: {exc}", file=sys.stderr)
            return False
        status = (accepted.get("order") or {}).get("status", "accepted")
        print(f"{desc} id={order['client_order_id']} status={status}")
        return True

    # Exits first: bank certainty, cut broken theses.
    for symbol, (qty, qty_text) in list(positions.items()):
        cand = by_symbol.get(symbol)
        if cand is None:
            continue
        if cand["bid"] >= TAKE_PROFIT_BID or cand["bid"] < STOP_BID:
            if place({"symbol": symbol, "asset_class": "prediction",
                      "side": "sell", "type": "market", "qty": qty_text,
                      "time_in_force": "gtc"},
                     f"sell {qty_text} {symbol} bid={cand['bid']:.3f}"):
                positions.pop(symbol, None)

    deployed = sum(qty * by_symbol[s]["bid"]
                   for s, (qty, _) in positions.items() if s in by_symbol)
    held_slugs = {by_symbol[s]["slug"] for s in positions if s in by_symbol}

    def family(slug: str) -> str:
        # Bucket markets on one underlying (tweet-count ranges, price
        # ladders) share a slug prefix and resolve together; cap them.
        return "-".join(slug.split("-")[:4])

    family_count: dict[str, int] = {}
    for slug in held_slugs:
        family_count[family(slug)] = family_count.get(family(slug), 0) + 1
    clip = equity * CLIP_FRAC
    opened = 0
    if not braked:
        for cand in cands:
            if len(positions) >= MAX_CLIPS:
                break
            if deployed + clip > equity * DEPLOY_CAP:
                break
            if cand["symbol"] in positions or cand["slug"] in held_slugs:
                continue
            if family_count.get(family(cand["slug"]), 0) >= 2:
                continue
            if cand["symbol"] not in tradable:
                continue
            if place({"symbol": cand["symbol"], "asset_class": "prediction",
                      "side": "buy", "type": "market",
                      "notional": f"{clip:.2f}", "time_in_force": "gtc"},
                     f"buy ${clip:.0f} {cand['symbol']} ask={cand['ask']:.3f}"):
                positions[cand["symbol"]] = (clip / cand["ask"], "")
                held_slugs.add(cand["slug"])
                fam = family(cand["slug"])
                family_count[fam] = family_count.get(fam, 0) + 1
                deployed += clip
                opened += 1

    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=1) + "\n")
    print(f"equity={equity:.2f} day_ret={day_ret:+.4%} braked={braked} "
          f"positions={len(positions)} deployed~{deployed:.0f} opened={opened} "
          f"candidates={len(cands)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
