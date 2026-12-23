 
import os
import json
import re
import urllib.request
import urllib.error
import gzip
import time
import asyncio
import websockets
from urllib.parse import urlencode

from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="PIP DOMINION AI Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

SIFTING_BASE_URL = "https://api.sifting.io"

# Short-lived in-process cache prevents repeated chart requests from refetching
# identical history while users switch between tabs or revisit a timeframe.
BARS_CACHE = {}
BARS_CACHE_TTL_SECONDS = 20

MARKETS = {
    "forex": "forex",
    "crypto": "crypto",
    "commodities": "commodities"
}


@app.get("/")
def home():
    return {
        "service": "PIP DOMINION AI",
        "status": "Backend is running",
        "message": "PIP DOMINION Live Market Analysis API",
        "time": datetime.now(timezone.utc).isoformat()
    }


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/api/market/quote/{market}/{symbol}")
def market_quote(market: str, symbol: str):

    api_key = os.getenv("SIFTING_API_KEY")

    if not api_key:
        raise HTTPException(
            status_code=503,
            detail="SiftingIO API key is not configured"
        )

    market = market.lower()
    symbol = symbol.upper()

    if market not in MARKETS:
        raise HTTPException(
            status_code=400,
            detail="Unsupported market"
        )

    if not re.fullmatch(r"[A-Z0-9]{3,20}", symbol):
        raise HTTPException(
            status_code=400,
            detail="Invalid symbol"
        )

    url = (
        f"{SIFTING_BASE_URL}/v1/last/quote/"
        f"{MARKETS[market]}/{symbol}"
    )

    request = urllib.request.Request(
        url,
        headers={
            "X-API-Key": api_key,
            "Accept": "application/json"
        }
    )

    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8"))

        if not isinstance(result, dict) or not result.get("s"):
            raise HTTPException(
                status_code=502,
                detail="SiftingIO returned an unexpected quote response"
            )

        bid = float(result["b"])
        ask = float(result["a"])

        return {
            "provider": "SiftingIO",
            "status": "connected",
            "market": market,
            "symbol": result["s"],
            "bid": bid,
            "ask": ask,
            "mid": (bid + ask) / 2,
            "spread": ask - bid,
            "timestamp": result.get("t")
        }

    except HTTPException:
        raise

    except urllib.error.HTTPError as error:
        raise HTTPException(
            status_code=502,
            detail=f"SiftingIO request failed with HTTP {error.code}"
        )

    except Exception:
        raise HTTPException(
            status_code=502,
            detail="Unable to retrieve market quote from SiftingIO"
        )


@app.websocket("/ws/market/{market}/{symbol}")
async def market_stream(websocket: WebSocket, market: str, symbol: str):
    """Securely proxy one SiftingIO live tick stream without exposing the API key."""
    await websocket.accept()
    api_key = os.getenv("SIFTING_API_KEY")
    market = market.lower()
    symbol = symbol.upper()
    products = {"forex": "fx", "crypto": "cex", "commodities": "com"}

    if not api_key:
        await websocket.send_json({"f": "error", "message": "Market-data API key is not configured"})
        await websocket.close(code=1011)
        return
    if market not in products or not re.fullmatch(r"[A-Z0-9]{3,20}", symbol):
        await websocket.send_json({"f": "error", "message": "Unsupported market or invalid symbol"})
        await websocket.close(code=1008)
        return

    try:
        async with websockets.connect(
            "wss://stream.sifting.io/ws/v1",
            open_timeout=10,
            close_timeout=5,
            ping_interval=None,
            max_size=1024 * 1024
        ) as upstream:
            await upstream.send(json.dumps({"op": "auth", "key": api_key}))
            auth_frame = json.loads(await asyncio.wait_for(upstream.recv(), timeout=5))
            if auth_frame.get("f") != "ack" or auth_frame.get("op") != "auth":
                await websocket.send_json({
                    "f": "error",
                    "message": auth_frame.get("message", "SiftingIO live-stream authentication failed")
                })
                return

            await upstream.send(json.dumps({
                "op": "subscribe",
                "product": products[market],
                "symbols": [symbol]
            }))
            await websocket.send_json({"f": "status", "status": "connected", "symbol": symbol})

            while True:
                try:
                    raw = await asyncio.wait_for(upstream.recv(), timeout=25)
                    frame = json.loads(raw)
                    if frame.get("f") == "tick" and frame.get("s") == symbol:
                        await websocket.send_json(frame)
                    elif frame.get("f") == "error":
                        await websocket.send_json(frame)
                        break
                except asyncio.TimeoutError:
                    await upstream.send(json.dumps({"op": "ping"}))
                    await websocket.send_json({"f": "status", "status": "connected", "symbol": symbol})

    except WebSocketDisconnect:
        pass
    except Exception as error:
        try:
            await websocket.send_json({
                "f": "error",
                "message": "Live market stream disconnected. Reconnecting is safe."
            })
        except Exception:
            pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


@app.get("/api/market/bars/{market}/{symbol}")
def market_bars(market: str, symbol: str, interval: str = "5m", limit: int = 300):
    api_key = os.getenv("SIFTING_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="SiftingIO API key is not configured")

    market = market.lower()
    symbol = symbol.upper()
    market_paths = {
        "forex": "forex",
        "crypto": "crypto",
        "commodities": "commodities"
    }
    if market not in market_paths:
        raise HTTPException(status_code=400, detail="Unsupported market")
    if not re.fullmatch(r"[A-Z0-9]{3,20}", symbol):
        raise HTTPException(status_code=400, detail="Invalid symbol")
    native_intervals = {"1m", "5m", "15m", "30m", "1h", "1d", "1w", "1mo"}
    synthetic_sources = {
        "2m": "1m", "3m": "1m", "4m": "1m", "10m": "5m",
        "20m": "5m", "45m": "15m", "2h": "1h", "3h": "1h",
        "4h": "1h", "6h": "1h", "8h": "1h", "12h": "1h"
    }
    if interval not in native_intervals | set(synthetic_sources):
        raise HTTPException(status_code=400, detail="Unsupported timeframe. Use 1m to 12h, 1d, 1w or 1mo.")
    source_interval = synthetic_sources.get(interval, interval)
    if limit < 50 or limit > 1000:
        raise HTTPException(status_code=400, detail="Limit must be between 50 and 1000")

    cache_key = (market, symbol, interval, limit)
    cached = BARS_CACHE.get(cache_key)
    now_monotonic = time.monotonic()
    if cached and now_monotonic - cached["stored_at"] < BARS_CACHE_TTL_SECONDS:
        return cached["payload"]

    from datetime import timedelta
    now = datetime.now(timezone.utc)
    duration_minutes = {
        "1m": 1, "2m": 2, "3m": 3, "4m": 4, "5m": 5, "10m": 10,
        "15m": 15, "20m": 20, "30m": 30, "45m": 45, "1h": 60,
        "2h": 120, "3h": 180, "4h": 240, "6h": 360, "8h": 480,
        "12h": 720, "1d": 1440, "1w": 10080, "1mo": 43200
    }[interval]
    source_minutes = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60,
                      "1d": 1440, "1w": 10080, "1mo": 43200}[source_interval]
    source_multiplier = max(1, (duration_minutes + source_minutes - 1) // source_minutes)
    source_limit = limit * source_multiplier + 10
    lookback_minutes = source_minutes * source_limit * 1.5 + 1440
    start = (now - timedelta(minutes=lookback_minutes)).isoformat(timespec="seconds").replace("+00:00", "Z")
    end = now.isoformat(timespec="seconds").replace("+00:00", "Z")

    # SiftingIO historical bars are cursor-paginated. A single response can
    # contain only the first page of the requested window, leaving charts stale.
    page_limit = 1000
    base_params = {
        "start": start,
        "end": end,
        "interval": source_interval,
        "limit": page_limit
    }
    headers = {
        "X-API-Key": api_key,
        "Accept": "application/json",
        "Accept-Encoding": "gzip"
    }
    rows = []
    cursor = None
    seen_cursors = set()
    max_pages = 20

    try:
        for page_number in range(max_pages):
            page_params = dict(base_params)
            if cursor:
                page_params["cursor"] = cursor
            params = urlencode(page_params)
            url = (
                f"{SIFTING_BASE_URL}/v1/hist/{market_paths[market]}/"
                f"{symbol}/bars?{params}"
            )
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=20) as response:
                page_payload = response.read()
                if response.headers.get("Content-Encoding", "").lower() == "gzip":
                    page_payload = gzip.decompress(page_payload)
                page_result = json.loads(page_payload.decode("utf-8"))

            if not isinstance(page_result, dict):
                raise HTTPException(status_code=502, detail="SiftingIO returned an invalid historical-bars response")
            page_rows = page_result.get("data", [])
            if not isinstance(page_rows, list):
                raise HTTPException(status_code=502, detail="SiftingIO returned invalid historical candle data")
            rows.extend(page_rows)

            meta = page_result.get("meta") or {}
            next_cursor = meta.get("next_cursor")
            if not next_cursor:
                break
            if next_cursor in seen_cursors:
                raise HTTPException(status_code=502, detail="SiftingIO repeated a historical-data cursor")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        else:
            raise HTTPException(status_code=502, detail="SiftingIO historical data exceeded the safe pagination limit")

        candles = []
        unique_candles = {}
        for item in rows:
            try:
                candle = {
                    "time": int(item["t"]) // 1000,
                    "open": float(item["o"]),
                    "high": float(item["h"]),
                    "low": float(item["l"]),
                    "close": float(item["c"])
                }
                unique_candles[candle["time"]] = candle
            except (KeyError, TypeError, ValueError):
                continue
        candles = sorted(unique_candles.values(), key=lambda candle: candle["time"])
        candles.sort(key=lambda candle: candle["time"])
        if interval in synthetic_sources:
            bucket_seconds = duration_minutes * 60
            grouped = {}
            for candle in candles:
                bucket = (candle["time"] // bucket_seconds) * bucket_seconds
                if bucket not in grouped:
                    grouped[bucket] = {
                        "time": bucket, "open": candle["open"], "high": candle["high"],
                        "low": candle["low"], "close": candle["close"]
                    }
                else:
                    grouped[bucket]["high"] = max(grouped[bucket]["high"], candle["high"])
                    grouped[bucket]["low"] = min(grouped[bucket]["low"], candle["low"])
                    grouped[bucket]["close"] = candle["close"]
            candles = sorted(grouped.values(), key=lambda candle: candle["time"])
        candles = candles[-limit:]
        payload = {
            "provider": "SiftingIO",
            "status": "connected",
            "market": market,
            "symbol": symbol,
            "interval": interval,
            "source_interval": source_interval,
            "candles": candles
        }
        # Keep cache bounded and cache only valid provider responses.
        if len(BARS_CACHE) > 300:
            expired = [key for key, value in BARS_CACHE.items()
                       if now_monotonic - value["stored_at"] >= BARS_CACHE_TTL_SECONDS]
            for key in expired:
                BARS_CACHE.pop(key, None)
            if len(BARS_CACHE) > 300:
                BARS_CACHE.clear()
        BARS_CACHE[cache_key] = {"stored_at": time.monotonic(), "payload": payload}
        return payload
    except urllib.error.HTTPError as error:
        provider_body = error.read().decode("utf-8", errors="replace")[:500]
        try:
            provider_error = json.loads(provider_body)
            provider_detail = provider_error.get("message") or provider_error.get("error") or provider_body
        except Exception:
            provider_detail = provider_body or "No provider error detail returned"
        status_code = error.code if error.code in (400, 403, 404, 429) else 502
        raise HTTPException(
            status_code=status_code,
            detail=f"SiftingIO historical bars HTTP {error.code}: {provider_detail}"
        )
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=502, detail="Unable to retrieve historical candles from SiftingIO")


@app.get("/api/market/analyze/{market}/{symbol}")
def analyze_market(market: str, symbol: str, interval: str = "15m"):
    data = market_bars(market, symbol, interval=interval, limit=300)
    candles = data.get("candles", [])
    if len(candles) < 30:
        raise HTTPException(status_code=422, detail="Not enough historical candles to analyse this instrument and timeframe.")

    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]
    closes = [c["close"] for c in candles]
    last = candles[-1]
    recent_high = max(highs[-20:-1])
    recent_low = min(lows[-20:-1])
    previous_high = max(highs[-40:-20])
    previous_low = min(lows[-40:-20])
    direction = "Bullish" if closes[-1] > closes[-20] else "Bearish" if closes[-1] < closes[-20] else "Sideways"
    structure = "BOS bullish" if last["close"] > recent_high else "BOS bearish" if last["close"] < recent_low else "No confirmed break of structure"
    if direction == "Bullish" and last["close"] < previous_low:
        structure = "Potential bearish CHOCH"
    elif direction == "Bearish" and last["close"] > previous_high:
        structure = "Potential bullish CHOCH"

    fvg = None
    for i in range(max(2, len(candles)-30), len(candles)):
        left, right = candles[i-2], candles[i]
        if left["high"] < right["low"]:
            fvg = {"type":"Bullish FVG", "low":left["high"], "high":right["low"]}
        elif left["low"] > right["high"]:
            fvg = {"type":"Bearish FVG", "low":right["high"], "high":left["low"]}

    atr = sum(c["high"] - c["low"] for c in candles[-14:]) / 14
    sweep = "Possible buy-side liquidity sweep" if last["high"] > recent_high and last["close"] < recent_high else "Possible sell-side liquidity sweep" if last["low"] < recent_low and last["close"] > recent_low else "No recent liquidity sweep detected"
    bullish = direction == "Bullish"
    order_block = None
    for i in range(len(candles)-2, max(0, len(candles)-25), -1):
        candidate = candles[i]
        following = candles[i+1]
        if bullish and candidate["close"] < candidate["open"] and following["close"] > candidate["high"]:
            order_block = {"type":"Bullish Order Block", "low":candidate["low"], "high":candidate["open"]}
            break
        if direction == "Bearish" and candidate["close"] > candidate["open"] and following["close"] < candidate["low"]:
            order_block = {"type":"Bearish Order Block", "low":candidate["open"], "high":candidate["high"]}
            break

    recent_range_high = max(highs[-30:])
    recent_range_low = min(lows[-30:])
    demand_zone = {"type":"Demand Zone", "low":recent_range_low, "high":recent_range_low + atr * 0.5}
    supply_zone = {"type":"Supply Zone", "low":recent_range_high - atr * 0.5, "high":recent_range_high}
    candidates = []
    if bullish:
        if order_block and order_block["type"].startswith("Bullish"):
            candidates.append(order_block)
        if fvg and fvg["type"].startswith("Bullish"):
            candidates.append(fvg)
        candidates.append(demand_zone)
    elif direction == "Bearish":
        if order_block and order_block["type"].startswith("Bearish"):
            candidates.append(order_block)
        if fvg and fvg["type"].startswith("Bearish"):
            candidates.append(fvg)
        candidates.append(supply_zone)

    setup = None
    for zone in candidates:
        entry = (zone["low"] + zone["high"]) / 2
        if abs(last["close"] - entry) > atr * 3:
            continue
        stop = zone["low"] - atr * 0.25 if bullish else zone["high"] + atr * 0.25
        risk = abs(entry - stop)
        if risk <= 0:
            continue
        setup = {
            "direction": "BUY" if bullish else "SELL",
            "entry_type": zone["type"],
            "zone_low": round(zone["low"], 8),
            "zone_high": round(zone["high"], 8),
            "entry": round(entry, 8),
            "stop_loss": round(stop, 8),
            "take_profit_1": round(entry + (risk*2 if bullish else -risk*2), 8),
            "take_profit_2": round(entry + (risk*3 if bullish else -risk*3), 8),
            "risk_reward": "1:2 / 1:3"
        }
        break

    return {
        "provider": "Pip Dominion rule-based SMC engine",
        "market": market.lower(), "symbol": symbol.upper(), "interval": interval,
        "direction": direction, "structure": structure, "liquidity": sweep,
        "fair_value_gap": fvg, "order_block": order_block,
        "demand_zone": demand_zone, "supply_zone": supply_zone,
        "latest_price": last["close"], "setup": setup,
        "disclaimer": "Rule-based technical output, not a guaranteed signal. Confirm zones and execution conditions before trading."
    }
