 
import os
import json
import re
import urllib.request
import urllib.error
import gzip
from urllib.parse import urlencode

from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException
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
    if interval not in {"1m", "5m", "15m"}:
        raise HTTPException(status_code=400, detail="Supported chart intervals are 1m, 5m and 15m")
    if limit < 50 or limit > 1000:
        raise HTTPException(status_code=400, detail="Limit must be between 50 and 1000")

    from datetime import timedelta
    now = datetime.now(timezone.utc)
    minutes = int(interval[:-1])
    start = (now - timedelta(minutes=minutes * limit + minutes * 20)).date().isoformat()
    end = now.date().isoformat()
    params = urlencode({"start": start, "end": end, "interval": interval, "limit": limit})
    url = (
        f"{SIFTING_BASE_URL}/v1/hist/{market_paths[market]}/"
        f"{symbol}/bars?{params}"
    )
    request = urllib.request.Request(
        url,
        headers={
            "X-API-Key": api_key,
            "Accept": "application/json",
            "Accept-Encoding": "gzip"
        }
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            payload = response.read()
            if response.headers.get("Content-Encoding", "").lower() == "gzip":
                payload = gzip.decompress(payload)
            result = json.loads(payload.decode("utf-8"))

        rows = result.get("data", []) if isinstance(result, dict) else []
        candles = []
        for item in rows:
            try:
                candles.append({
                    "time": int(item["t"]) // 1000,
                    "open": float(item["o"]),
                    "high": float(item["h"]),
                    "low": float(item["l"]),
                    "close": float(item["c"])
                })
            except (KeyError, TypeError, ValueError):
                continue
        candles.sort(key=lambda candle: candle["time"])
        return {
            "provider": "SiftingIO",
            "status": "connected",
            "market": market,
            "symbol": symbol,
            "interval": interval,
            "candles": candles
        }
    except urllib.error.HTTPError as error:
        raise HTTPException(status_code=502, detail=f"SiftingIO historical bars request failed with HTTP {error.code}")
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=502, detail="Unable to retrieve historical candles from SiftingIO")
