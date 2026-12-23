 
import os
import json
import re
import urllib.request
import urllib.error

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
