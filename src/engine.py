from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

UA = "Mozilla/5.0 PolymarketClobEdgeMCP/1.0"
GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"


def _resolve_proxy(explicit_proxy: str | None = None) -> str | None:
    px = explicit_proxy
    if px is None:
        px = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or ""
    px = (px or "").strip()
    if ":7907" in px:
        raise ValueError("Refusing to route crypto/Polymarket traffic through :7907")
    return px or None


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    proxy: str | None = None,
    timeout: float = 12.0,
) -> Any:
    px = _resolve_proxy(proxy)
    handler = urllib.request.ProxyHandler({"http": px, "https": px}) if px else urllib.request.ProxyHandler({})
    opener = urllib.request.build_opener(handler)
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


def _parse_json_field(val: Any, default: Any = None) -> Any:
    if val is None:
        return default
    if isinstance(val, (list, dict)):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return default
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return default
    return default


def _to_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def normalize_book(raw_book: dict[str, Any]) -> dict[str, Any]:
    """Sort CLOB bids descending and asks ascending before reading top-of-book."""
    bids: list[tuple[float, float]] = []
    for lvl in raw_book.get("bids") or []:
        if not isinstance(lvl, dict):
            continue
        p = _to_float(lvl.get("price"))
        sz = _to_float(lvl.get("size"))
        if p > 0 and sz > 0:
            bids.append((p, sz))
    asks: list[tuple[float, float]] = []
    for lvl in raw_book.get("asks") or []:
        if not isinstance(lvl, dict):
            continue
        p = _to_float(lvl.get("price"))
        sz = _to_float(lvl.get("size"))
        if p > 0 and sz > 0:
            asks.append((p, sz))
    bids.sort(key=lambda x: x[0], reverse=True)
    asks.sort(key=lambda x: x[0])
    best_bid = bids[0][0] if bids else None
    best_ask = asks[0][0] if asks else None
    spread = round(best_ask - best_bid, 6) if (best_bid is not None and best_ask is not None) else None
    mid = round(0.5 * (best_bid + best_ask), 6) if (best_bid is not None and best_ask is not None) else None
    return {
        "asset_id": str(raw_book.get("asset_id") or raw_book.get("token_id") or ""),
        "bids": bids,
        "asks": asks,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "midpoint": mid,
        "spread": spread,
    }


def simulate_buy_fill(asks: list[tuple[float, float]], target_usd: float) -> dict[str, Any]:
    if not asks or target_usd <= 0:
        return {
            "best_ask": asks[0][0] if asks else None,
            "vwap_price": None,
            "filled_shares": 0.0,
            "filled_usd": 0.0,
            "fully_filled": False,
            "slippage_bps": 0.0,
            "available_depth_2pct_usd": 0.0,
            "levels_used": 0,
        }
    best_ask = asks[0][0]
    cap_px = best_ask * 1.02
    depth_2pct = sum(p * s for p, s in asks if p <= cap_px)
    rem = float(target_usd)
    shares = 0.0
    spent = 0.0
    levels = 0
    for p, s in asks:
        lvl_usd = p * s
        levels += 1
        if lvl_usd >= rem:
            shares += rem / p
            spent += rem
            rem = 0.0
            break
        shares += s
        spent += lvl_usd
        rem -= lvl_usd
    vwap = (spent / shares) if shares > 0 else None
    slip = ((vwap - best_ask) / best_ask * 10000.0) if (vwap is not None and best_ask > 0) else 0.0
    return {
        "best_ask": round(best_ask, 6),
        "vwap_price": round(vwap, 6) if vwap is not None else None,
        "filled_shares": round(shares, 6),
        "filled_usd": round(spent, 4),
        "fully_filled": rem <= 1e-6,
        "slippage_bps": round(slip, 2),
        "available_depth_2pct_usd": round(depth_2pct, 2),
        "levels_used": levels,
    }


def estimate_taker_fee_per_share(price: float, base_fee_bps: float | int | None, fees_enabled: bool = True) -> float:
    if not fees_enabled or base_fee_bps is None:
        return 0.0
    bps = _to_float(base_fee_bps)
    if bps <= 0 or price <= 0.0 or price >= 1.0:
        return 0.0
    theta = min(0.10, bps / 10000.0)
    return round(theta * price * (1.0 - price), 6)


def _fetch_books_batch(token_ids: list[str], proxy: str | None) -> tuple[dict[str, dict[str, Any]], str | None]:
    uniq = [str(t) for t in dict.fromkeys(token_ids) if t][:40]
    if not uniq:
        return {}, None
    books: dict[str, dict[str, Any]] = {}
    err: str | None = None
    for i in range(0, len(uniq), 25):
        chunk = [{"token_id": t} for t in uniq[i : i + 25]]
        try:
            raw_list = _http_json(
                f"{CLOB_BASE}/books",
                method="POST",
                headers={"Content-Type": "application/json"},
                body=json.dumps(chunk).encode("utf-8"),
                proxy=proxy,
                timeout=10.0,
            )
            if isinstance(raw_list, list):
                for raw in raw_list:
                    if isinstance(raw, dict):
                        norm = normalize_book(raw)
                        if norm["asset_id"]:
                            books[norm["asset_id"]] = norm
        except Exception as exc:
            err = f"{type(exc).__name__}: {str(exc)[:120]}"
            break
    return books, err


def _fetch_fee_rate_bps(token_id: str, proxy: str | None) -> int:
    try:
        qs = urllib.parse.urlencode({"token_id": str(token_id)})
        d = _http_json(f"{CLOB_BASE}/fee-rate?{qs}", proxy=proxy, timeout=6.0)
        return int(d.get("base_fee") or 0) if isinstance(d, dict) else 0
    except Exception:
        return 0


def _gamma_top_of_book(market: dict[str, Any]) -> tuple[float | None, float | None, float | None]:
    bb = market.get("bestBid")
    ba = market.get("bestAsk")
    best_bid = _to_float(bb) if bb not in (None, "") else None
    best_ask = _to_float(ba) if ba not in (None, "") else None
    prices = _parse_json_field(market.get("outcomePrices"), [])
    yes_px = _to_float(prices[0], -1.0) if (isinstance(prices, list) and prices) else -1.0
    mid = None
    if best_bid is not None and best_ask is not None and best_bid > 0 and best_ask > 0:
        mid = round(0.5 * (best_bid + best_ask), 6)
    elif 0.0 <= yes_px <= 1.0:
        mid = round(yes_px, 6)
        if best_bid is None:
            best_bid = round(max(0.0, yes_px - 0.005), 6)
        if best_ask is None:
            best_ask = round(min(1.0, yes_px + 0.005), 6)
    return best_bid, best_ask, mid


def scan_polymarket_clob(
    *,
    min_volume_24h: float = 10_000.0,
    max_results: int = 20,
    orderbook_depth_usd: float = 250.0,
    proxy: str | None = None,
) -> dict[str, Any]:
    max_n = max(1, min(100, int(max_results)))
    qs = urllib.parse.urlencode({
        "active": "true",
        "closed": "false",
        "limit": "100",
        "order": "volume24hr",
        "ascending": "false",
    })
    raw_markets = _http_json(f"{GAMMA_BASE}/markets?{qs}", proxy=proxy)
    if not isinstance(raw_markets, list):
        raw_markets = []

    candidates: list[tuple[dict[str, Any], str]] = []
    for m in raw_markets:
        if not isinstance(m, dict):
            continue
        vol24 = _to_float(m.get("volume24hr"))
        if vol24 < min_volume_24h:
            continue
        tids = _parse_json_field(m.get("clobTokenIds"), [])
        yes_tid = str(tids[0]) if (isinstance(tids, list) and tids) else ""
        candidates.append((m, yes_tid))
        if len(candidates) >= max(40, max_n):
            break

    books, clob_err = _fetch_books_batch([tid for _, tid in candidates if tid], proxy=proxy)
    clob_status = "live" if (books and not clob_err) else ("partial" if books else "fallback_gamma")

    rows: list[dict[str, Any]] = []
    for m, yes_tid in candidates[:max_n]:
        book = books.get(yes_tid)
        if book and (book["best_bid"] is not None or book["best_ask"] is not None):
            best_bid = book["best_bid"]
            best_ask = book["best_ask"]
            mid = book["midpoint"]
            spread = book["spread"]
            sim = simulate_buy_fill(book["asks"], orderbook_depth_usd)
            src = "clob_live"
            buy_slip_bps = sim["slippage_bps"]
            depth_2pct = sim["available_depth_2pct_usd"]
        else:
            best_bid, best_ask, mid = _gamma_top_of_book(m)
            spread = round(best_ask - best_bid, 6) if (best_bid is not None and best_ask is not None) else None
            src = "gamma_fallback"
            buy_slip_bps = None
            depth_2pct = None

        fee_bps = _fetch_fee_rate_bps(yes_tid, proxy=proxy) if (yes_tid and clob_status != "fallback_gamma" and len(rows) < 12) else 0
        taker_fee = estimate_taker_fee_per_share(mid or 0.5, fee_bps, fees_enabled=(fee_bps > 0))
        rows.append({
            "question": str(m.get("question") or "")[:180],
            "slug": str(m.get("slug") or ""),
            "yes_token_id": yes_tid,
            "volume_24h_usd": round(_to_float(m.get("volume24hr")), 2),
            "liquidity_usd": round(_to_float(m.get("liquidity")), 2),
            "best_bid": best_bid,
            "best_ask": best_ask,
            "midpoint": mid,
            "spread": spread,
            "buy_slippage_bps": buy_slip_bps,
            "depth_2pct_usd": depth_2pct,
            "base_fee_bps": fee_bps,
            "taker_fee_per_share": taker_fee,
            "rewards_min_size": _to_float(m.get("rewardsMinSize")),
            "rewards_max_spread": _to_float(m.get("rewardsMaxSpread")),
            "end_date": str(m.get("endDate") or "")[:10],
            "book_source": src,
        })

    return {
        "ok": True,
        "ts_utc": datetime.now(timezone.utc).isoformat(),
        "clob_status": clob_status,
        "clob_error": clob_err,
        "matched_count": len(rows),
        "markets": rows,
    }


def analyze_market_edge(
    *,
    market_query: str = "",
    token_id: str = "",
    notional_usd: float = 100.0,
    fair_prob: float | None = None,
    proxy: str | None = None,
) -> dict[str, Any]:
    if notional_usd <= 0:
        raise ValueError("notionalUsd must be positive")
    if fair_prob is not None and not (0.001 <= float(fair_prob) <= 0.999):
        raise ValueError("fairProb must be in [0.001, 0.999]")

    m_obj: dict[str, Any] | None = None
    tid = str(token_id or "").strip()
    q = str(market_query or "").strip()

    if not tid and q:
        try:
            by_slug = _http_json(
                f"{GAMMA_BASE}/markets?{urllib.parse.urlencode({'slug': q, 'limit': '5'})}",
                proxy=proxy,
            )
            if isinstance(by_slug, list) and by_slug:
                m_obj = by_slug[0]
        except Exception:
            pass
        if m_obj is None:
            active = _http_json(
                f"{GAMMA_BASE}/markets?active=true&closed=false&limit=100&order=volume24hr&ascending=false",
                proxy=proxy,
            )
            ql = q.lower()
            for row in (active if isinstance(active, list) else []):
                if ql in str(row.get("slug") or "").lower() or ql in str(row.get("question") or "").lower():
                    m_obj = row
                    break
        if m_obj:
            tids = _parse_json_field(m_obj.get("clobTokenIds"), [])
            if isinstance(tids, list) and tids:
                tid = str(tids[0])

    if not tid and m_obj is None:
        raise ValueError("Provide a valid tokenId or a matching marketQuery/slug")

    book_src = "gamma_fallback"
    clob_err: str | None = None
    sim: dict[str, Any]
    best_bid: float | None = None
    best_ask: float | None = None
    mid: float | None = None
    spread: float | None = None
    fee_bps = 0

    if tid:
        try:
            raw_b = _http_json(f"{CLOB_BASE}/book?{urllib.parse.urlencode({'token_id': tid})}", proxy=proxy, timeout=10.0)
            norm = normalize_book(raw_b if isinstance(raw_b, dict) else {})
            best_bid = norm["best_bid"]
            best_ask = norm["best_ask"]
            mid = norm["midpoint"]
            spread = norm["spread"]
            sim = simulate_buy_fill(norm["asks"], notional_usd)
            book_src = "clob_live"
            fee_bps = _fetch_fee_rate_bps(tid, proxy=proxy)
        except Exception as exc:
            clob_err = f"{type(exc).__name__}: {str(exc)[:120]}"
            sim = simulate_buy_fill([], notional_usd)
    else:
        sim = simulate_buy_fill([], notional_usd)

    if book_src != "clob_live" and m_obj is not None:
        best_bid, best_ask, mid = _gamma_top_of_book(m_obj)
        spread = round(best_ask - best_bid, 6) if (best_bid is not None and best_ask is not None) else None
        if best_ask and best_ask > 0:
            sim = {
                "best_ask": best_ask,
                "vwap_price": best_ask,
                "filled_shares": round(notional_usd / best_ask, 6),
                "filled_usd": round(notional_usd, 4),
                "fully_filled": True,
                "slippage_bps": 0.0,
                "available_depth_2pct_usd": None,
                "levels_used": 1,
            }

    entry_px = sim["vwap_price"] or best_ask or mid or 0.5
    taker_fee = estimate_taker_fee_per_share(entry_px, fee_bps, fees_enabled=(fee_bps > 0))
    all_in_px = min(0.9999, entry_px + taker_fee)

    edge_analysis: dict[str, Any] = {"fair_prob_supplied": fair_prob is not None}
    if fair_prob is not None:
        fp = float(fair_prob)
        net_ev = fp - all_in_px
        raw_kelly = (net_ev / max(1e-6, 1.0 - all_in_px)) if net_ev > 0 else 0.0
        edge_analysis.update({
            "fair_prob": round(fp, 4),
            "all_in_entry_price": round(all_in_px, 6),
            "edge_vs_mid_bps": round((fp - (mid or entry_px)) * 10000.0, 2),
            "net_ev_per_share": round(net_ev, 6),
            "expected_pnl_usd": round(net_ev * (notional_usd / max(all_in_px, 1e-6)), 2),
            "kelly_fraction_full": round(max(0.0, min(1.0, raw_kelly)), 4),
            "kelly_fraction_quarter": round(max(0.0, min(0.25, 0.25 * raw_kelly)), 4),
        })

    return {
        "ok": True,
        "ts_utc": datetime.now(timezone.utc).isoformat(),
        "question": str((m_obj or {}).get("question") or "")[:180],
        "slug": str((m_obj or {}).get("slug") or ""),
        "token_id": tid,
        "book_source": book_src,
        "clob_error": clob_err,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "midpoint": mid,
        "spread": spread,
        "base_fee_bps": fee_bps,
        "taker_fee_per_share": taker_fee,
        "fill_simulation": sim,
        "edge": edge_analysis,
    }


def scan_rewards_safety(
    *,
    min_daily_rate: float = 0.0,
    max_results: int = 20,
    min_spread: float = 0.01,
    proxy: str | None = None,
) -> dict[str, Any]:
    max_n = max(1, min(100, int(max_results)))
    source = "clob_sampling"
    clob_err: str | None = None
    rows: list[dict[str, Any]] = []

    try:
        d = _http_json(f"{CLOB_BASE}/sampling-markets?next_cursor=", proxy=proxy, timeout=12.0)
        items = (d.get("data") if isinstance(d, dict) else []) or []
        for m in items:
            if not isinstance(m, dict):
                continue
            rew = m.get("rewards") or {}
            rates = rew.get("rates") or []
            daily_rate = sum(_to_float(r.get("rewards_daily_rate")) for r in rates if isinstance(r, dict))
            max_sp = _to_float(rew.get("max_spread"))
            min_sz = _to_float(rew.get("min_size"))
            if daily_rate < min_daily_rate:
                continue
            if max_sp > 0 and max_sp < min_spread:
                continue
            toks = m.get("tokens") or []
            yes_px = _to_float(toks[0].get("price"), 0.5) if (toks and isinstance(toks[0], dict)) else 0.5
            mid_balance = 1.0 - abs(yes_px - 0.5) * 1.6  # higher near 0.5, lower near 0/1 tails
            spread_score = min(1.0, max_sp / 0.05) if max_sp > 0 else 0.4
            size_penalty = max(0.2, 1.0 - min(0.8, min_sz / 1000.0))
            safety_score = round(100.0 * max(0.05, min(1.0, mid_balance * 0.45 + spread_score * 0.35 + size_penalty * 0.20)), 1)
            passive_offset_bps = round(max(10.0, (max_sp * 0.40) * 10000.0), 1) if max_sp > 0 else 40.0
            rows.append({
                "question": str(m.get("question") or "")[:180],
                "slug": str(m.get("market_slug") or ""),
                "yes_price": round(yes_px, 4),
                "daily_rate_usd": round(daily_rate, 2),
                "max_spread": round(max_sp, 4),
                "min_size": round(min_sz, 2),
                "neg_risk": bool(m.get("neg_risk", False)),
                "safety_score": safety_score,
                "recommended_passive_offset_bps": passive_offset_bps,
                "source": "clob_sampling",
            })
    except Exception as exc:
        clob_err = f"{type(exc).__name__}: {str(exc)[:120]}"
        source = "gamma_fallback"
        gm = _http_json(
            f"{GAMMA_BASE}/markets?active=true&closed=false&limit=100&order=volume24hr&ascending=false",
            proxy=proxy,
        )
        for m in (gm if isinstance(gm, list) else []):
            min_sz = _to_float(m.get("rewardsMinSize"))
            max_sp = _to_float(m.get("rewardsMaxSpread"))
            if min_sz <= 0 and max_sp <= 0:
                continue
            if max_sp > 0 and max_sp < min_spread:
                continue
            prices = _parse_json_field(m.get("outcomePrices"), [])
            yes_px = _to_float(prices[0], 0.5) if (isinstance(prices, list) and prices) else 0.5
            mid_balance = 1.0 - abs(yes_px - 0.5) * 1.6
            spread_score = min(1.0, max_sp / 0.05) if max_sp > 0 else 0.4
            size_penalty = max(0.2, 1.0 - min(0.8, min_sz / 1000.0))
            safety_score = round(100.0 * max(0.05, min(1.0, mid_balance * 0.45 + spread_score * 0.35 + size_penalty * 0.20)), 1)
            rows.append({
                "question": str(m.get("question") or "")[:180],
                "slug": str(m.get("slug") or ""),
                "yes_price": round(yes_px, 4),
                "daily_rate_usd": 0.0,
                "max_spread": round(max_sp, 4),
                "min_size": round(min_sz, 2),
                "neg_risk": bool(m.get("negRisk", False)),
                "safety_score": safety_score,
                "recommended_passive_offset_bps": round(max(10.0, (max_sp * 0.40) * 10000.0), 1) if max_sp > 0 else 40.0,
                "source": "gamma_fallback",
            })

    rows.sort(key=lambda r: (-(r["safety_score"] * (1.0 + min(5.0, r["daily_rate_usd"] / 20.0))), -r["daily_rate_usd"]))
    return {
        "ok": True,
        "ts_utc": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "clob_error": clob_err,
        "matched_count": len(rows),
        "markets": rows[:max_n],
    }


def scan_negrisk_arb(
    *,
    min_edge_bps: float = 25.0,
    max_results: int = 20,
    min_volume_24h: float = 1_000.0,
    proxy: str | None = None,
) -> dict[str, Any]:
    max_n = max(1, min(50, int(max_results)))
    qs = urllib.parse.urlencode({
        "active": "true",
        "closed": "false",
        "limit": "50",
        "order": "volume24hr",
        "ascending": "false",
    })
    events = _http_json(f"{GAMMA_BASE}/events?{qs}", proxy=proxy)
    if not isinstance(events, list):
        events = []

    eligible: list[dict[str, Any]] = []
    all_yes_tids: list[str] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        mkts = [m for m in (ev.get("markets") or []) if isinstance(m, dict) and not m.get("closed")]
        if len(mkts) < 2:
            continue
        is_nr = bool(ev.get("negRisk") or any(m.get("negRisk") for m in mkts))
        if not is_nr and len(mkts) < 3:
            continue
        if _to_float(ev.get("volume24hr")) < min_volume_24h:
            continue
        eligible.append(ev)
        for m in mkts[:12]:
            tids = _parse_json_field(m.get("clobTokenIds"), [])
            if isinstance(tids, list) and tids:
                all_yes_tids.append(str(tids[0]))
        if len(eligible) >= 20:
            break

    books, clob_err = _fetch_books_batch(all_yes_tids[:40], proxy=proxy)
    opportunities: list[dict[str, Any]] = []
    for ev in eligible:
        mkts = [m for m in (ev.get("markets") or []) if isinstance(m, dict) and not m.get("closed")]
        asks: list[float] = []
        bids: list[float] = []
        live_legs = 0
        for m in mkts:
            tids = _parse_json_field(m.get("clobTokenIds"), [])
            ytid = str(tids[0]) if (isinstance(tids, list) and tids) else ""
            bk = books.get(ytid)
            if bk and bk["best_ask"] is not None and bk["best_bid"] is not None:
                asks.append(bk["best_ask"])
                bids.append(bk["best_bid"])
                live_legs += 1
            else:
                bb, ba, mid = _gamma_top_of_book(m)
                if ba is not None and bb is not None:
                    asks.append(ba)
                    bids.append(bb)
                elif mid is not None:
                    asks.append(mid)
                    bids.append(mid)
        if len(asks) != len(mkts) or len(asks) < 2:
            continue
        sum_asks = sum(asks)
        sum_bids = sum(bids)
        fees_est_bps = round(10.0 * len(mkts), 1)
        long_gross = (1.0 - sum_asks) * 10000.0
        short_gross = (sum_bids - 1.0) * 10000.0
        if long_gross >= short_gross:
            side = "BUY_ALL_YES"
            gross_bps = round(long_gross, 1)
        else:
            side = "SELL_OR_SPLIT_ALL_YES"
            gross_bps = round(short_gross, 1)
        net_bps = round(gross_bps - fees_est_bps, 1)
        if net_bps < min_edge_bps:
            continue
        opportunities.append({
            "event_title": str(ev.get("title") or "")[:180],
            "event_slug": str(ev.get("slug") or ""),
            "outcomes_count": len(mkts),
            "neg_risk": bool(ev.get("negRisk", False)),
            "direction": side,
            "sum_yes_asks": round(sum_asks, 4),
            "sum_yes_bids": round(sum_bids, 4),
            "gross_edge_bps": gross_bps,
            "est_fees_bps": fees_est_bps,
            "net_edge_bps": net_bps,
            "volume_24h_usd": round(_to_float(ev.get("volume24hr")), 2),
            "source": "clob_live" if live_legs == len(mkts) else ("mixed" if live_legs > 0 else "gamma_indicative"),
        })

    opportunities.sort(key=lambda x: -x["net_edge_bps"])
    return {
        "ok": True,
        "ts_utc": datetime.now(timezone.utc).isoformat(),
        "events_checked": len(eligible),
        "clob_error": clob_err,
        "matched_count": len(opportunities),
        "opportunities": opportunities[:max_n],
    }
