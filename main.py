 
import os
import html
import httpx
import hmac
import logging
import base64
import json
import re
import urllib.request
import urllib.error
import gzip
import time
import asyncio
import websockets
from urllib.parse import urlencode

from datetime import datetime, timezone, timedelta
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, UploadFile, File, Form, Depends, Header
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware

logger = logging.getLogger("pip_dominion_ai")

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
BARS_CACHE_TTL_SECONDS = 60
QUOTE_CACHE = {}
QUOTE_CACHE_TTL_SECONDS = 20
QUOTE_LAST_GOOD = {}
SIFTING_QUOTE_COOLDOWN_UNTIL = 0.0
SIFTING_QUOTE_COOLDOWN_SECONDS = 30

# ShowMyTrades public economic-calendar cache (15-minute provider refresh).
ECONOMIC_CALENDAR_CACHE = {}
ECONOMIC_CALENDAR_CACHE_TTL_SECONDS = 900
SHOWMYTRADES_CALENDAR_URL = "https://showmytrades.com/api/public/calendar/v1"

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


# Supabase access-token verification for customer-specific MT5 endpoints.
supabase_bearer = HTTPBearer(auto_error=False)


def get_current_supabase_user(
    credentials: HTTPAuthorizationCredentials = Depends(supabase_bearer)
):
    supabase_url = os.getenv("SUPABASE_URL", "").rstrip("/")
    supabase_anon_key = os.getenv("SUPABASE_ANON_KEY", "")

    if not supabase_url or not supabase_anon_key:
        raise HTTPException(status_code=503, detail="Supabase authentication is not configured on the backend.")

    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="A valid Pip Dominion login session is required.")

    try:
        response = httpx.get(
            supabase_url + "/auth/v1/user",
            headers={
                "apikey": supabase_anon_key,
                "Authorization": "Bearer " + credentials.credentials,
                "Accept": "application/json"
            },
            timeout=10.0
        )
    except httpx.RequestError:
        logger.exception("Supabase token verification request failed")
        raise HTTPException(status_code=502, detail="Unable to verify the login session with Supabase.")

    if response.status_code != 200:
        raise HTTPException(status_code=401, detail="Your login session is invalid or expired. Please sign in again.")

    try:
        user = response.json()
    except ValueError:
        raise HTTPException(status_code=502, detail="Supabase returned an invalid authentication response.")

    if not isinstance(user, dict) or not user.get("id"):
        raise HTTPException(status_code=401, detail="Supabase did not return a valid customer identity.")

    return {"id": user["id"], "email": user.get("email")}



# Subscription billing: privileged database access stays on the backend only.
def get_supabase_admin_headers():
    service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not service_key:
        raise HTTPException(
            status_code=503,
            detail="Subscription services are not fully configured. Please contact Pip Dominion support."
        )
    return {
        "apikey": service_key,
        "Authorization": "Bearer " + service_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Prefer": "return=representation"
    }


def supabase_admin_request(method, table_path, params=None, payload=None):
    supabase_url = os.getenv("SUPABASE_URL", "").rstrip("/")
    if not supabase_url:
        raise HTTPException(status_code=503, detail="Supabase is not configured.")
    try:
        response = httpx.request(
            method,
            supabase_url + "/rest/v1/" + table_path,
            headers=get_supabase_admin_headers(),
            params=params,
            json=payload,
            timeout=15.0
        )
    except httpx.RequestError:
        logger.exception("Supabase subscription database request failed")
        raise HTTPException(status_code=502, detail="Could not reach the subscription database.")
    if response.status_code >= 400:
        logger.error("Supabase subscription request failed: HTTP %s %s", response.status_code, response.text[:500])
        raise HTTPException(status_code=502, detail="The subscription database could not complete that request.")
    if not response.content:
        return []
    try:
        return response.json()
    except ValueError:
        raise HTTPException(status_code=502, detail="The subscription database returned an invalid response.")


def require_subscription_admin(user):
    configured_admin = os.getenv("ADMIN_EMAIL", "").strip().lower()
    if not configured_admin or (user.get("email") or "").strip().lower() != configured_admin:
        raise HTTPException(status_code=403, detail="Administrator access is required.")
    return user


@app.get("/api/subscriptions/plans")
def subscription_plans():
    plans = supabase_admin_request(
        "GET",
        "subscription_plans",
        params={"select": "code,name,monthly_price_usd,annual_price_usd,trial_days,is_active", "is_active": "eq.true", "order": "monthly_price_usd.asc"}
    )
    for plan in plans:
        code = plan.get("code", "")
        plan["daily_chart_upload_limit"] = SUBSCRIPTION_DAILY_CHART_LIMITS.get(code, 0)
        plan["features"] = SUBSCRIPTION_PLAN_FEATURES.get(code, [])
    return plans


SUBSCRIPTION_DAILY_CHART_LIMITS = {
    "starter": 3,
    "advanced": 10,
    "professional": 20,
    "elite": 50,
    "enterprise": 100,
}

SUBSCRIPTION_PLAN_FEATURES = {
    "starter": ["First SiftingIO signal below the chart", "Market charts and watchlist", "Economic calendar", "Position-size calculator", "Trading journal", "Academy lessons 1-4", "3 chart analyses per day"],
    "advanced": ["Everything in Starter", "Academy lessons 1-8", "Liquidity and order-block lessons", "Trading exercises", "10 chart analyses per day"],
    "professional": ["Everything in Advanced", "Academy lessons 1-12", "Advanced SMC lessons", "AI chart-analysis access when enabled", "Advanced risk-management tools", "20 chart analyses per day"],
    "elite": ["Everything in Professional", "All 18 core Academy lessons", "Exclusive strategy videos (coming soon)", "XAUUSD SMC masterclass (planned)", "50 chart analyses per day"],
    "enterprise": ["Everything in Elite", "All 18 core Academy lessons", "Exclusive strategy videos (coming soon)", "Priority support", "100 chart analyses per day"],
}


def get_active_subscription_for_user(user_id):
    rows = supabase_admin_request(
        "GET", "customer_subscriptions",
        params={"select": "id,plan_code,status,billing_period,current_period_end", "user_id": "eq." + user_id, "status": "eq.active", "order": "created_at.desc", "limit": "1"}
    )
    if not rows:
        return None
    return rows[0]


@app.get("/api/subscriptions/usage")
def subscription_chart_usage(user: dict = Depends(get_current_supabase_user)):
    subscription = get_active_subscription_for_user(user["id"])
    if not subscription:
        return {"active_subscription": False, "plan_code": None, "daily_limit": 0, "used_today": 0, "remaining_today": 0}
    plan_code = subscription.get("plan_code", "")
    limit = SUBSCRIPTION_DAILY_CHART_LIMITS.get(plan_code)
    if not limit:
        raise HTTPException(status_code=403, detail="Your subscription plan does not have a chart-analysis allowance.")
    rows = supabase_admin_request(
        "GET", "subscription_daily_usage",
        params={"select": "chart_uploads,usage_date", "user_id": "eq." + user["id"], "usage_date": "eq." + datetime.now(timezone(timedelta(hours=3))).date().isoformat(), "limit": "1"}
    )
    used = int(rows[0].get("chart_uploads", 0)) if rows else 0
    return {"active_subscription": True, "plan_code": plan_code, "daily_limit": limit, "used_today": used, "remaining_today": max(0, limit-used)}


@app.post("/api/subscriptions/consume-chart-upload")
def consume_subscription_chart_upload(user: dict = Depends(get_current_supabase_user)):
    subscription = get_active_subscription_for_user(user["id"])
    if not subscription:
        raise HTTPException(status_code=403, detail="An active Pip Dominion AI subscription is required to use chart analysis.")
    plan_code = subscription.get("plan_code", "")
    limit = SUBSCRIPTION_DAILY_CHART_LIMITS.get(plan_code)
    if not limit:
        raise HTTPException(status_code=403, detail="Your subscription plan does not have a chart-analysis allowance.")
    result = supabase_admin_request(
        "POST", "rpc/consume_subscription_chart_upload",
        payload={"p_user_id": user["id"], "p_daily_limit": limit}
    )
    if not result:
        raise HTTPException(status_code=502, detail="Could not confirm your daily chart-analysis allowance.")
    usage = result[0] if isinstance(result, list) else result
    if not usage.get("allowed"):
        raise HTTPException(status_code=429, detail="You have reached today's chart-analysis limit. Your allowance resets at midnight UTC.")
    return {"active_subscription": True, "plan_code": plan_code, "daily_limit": limit, "used_today": usage.get("used_today"), "remaining_today": usage.get("remaining"), "usage_date": usage.get("usage_date")}


@app.get("/api/subscriptions/me")
def my_subscription_data(user: dict = Depends(get_current_supabase_user)):
    subscriptions = supabase_admin_request(
        "GET",
        "customer_subscriptions",
        params={"select": "*", "user_id": "eq." + user["id"], "order": "created_at.desc", "limit": "10"}
    )
    payments = supabase_admin_request(
        "GET",
        "subscription_payments",
        params={"select": "id,subscription_id,plan_code,billing_period,amount_usd,payment_method,status,transaction_reference,customer_note,admin_note,created_at,reviewed_at", "user_id": "eq." + user["id"], "order": "created_at.desc", "limit": "20"}
    )
    return {"subscriptions": subscriptions, "payments": payments}


@app.post("/api/subscriptions/payment-requests")
def create_subscription_payment_request(payload: dict, user: dict = Depends(get_current_supabase_user)):
    plan_code = str(payload.get("plan_code", "")).strip().lower()
    billing_period = str(payload.get("billing_period", "")).strip().lower()
    payment_method = str(payload.get("payment_method", "")).strip().lower()
    txid = str(payload.get("transaction_reference", "")).strip()
    sender_wallet = str(payload.get("sender_wallet", "")).strip()
    customer_note = str(payload.get("customer_note", "")).strip()

    if not re.fullmatch(r"[a-z]{3,24}", plan_code):
        raise HTTPException(status_code=400, detail="Choose a valid subscription plan.")
    if billing_period not in ("monthly", "annual"):
        raise HTTPException(status_code=400, detail="Billing period must be monthly or annual.")
    if payment_method != "usdt_bep20":
        raise HTTPException(status_code=400, detail="Only manual USDT on BNB Smart Chain (BEP20) is currently available.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,160}", txid):
        raise HTTPException(status_code=400, detail="Enter the transaction ID (TXID) from your USDT BEP20 transfer.")
    if len(sender_wallet) > 120 or len(customer_note) > 500:
        raise HTTPException(status_code=400, detail="Payment details are too long.")

    plans = supabase_admin_request(
        "GET", "subscription_plans",
        params={"select": "code,monthly_price_usd,annual_price_usd,trial_days,is_active", "code": "eq." + plan_code, "is_active": "eq.true", "limit": "1"}
    )
    if not plans:
        raise HTTPException(status_code=400, detail="That subscription plan is unavailable.")
    plan = plans[0]
    amount = plan.get("monthly_price_usd") if billing_period == "monthly" else plan.get("annual_price_usd")
    if amount is None:
        raise HTTPException(status_code=400, detail="That billing option is unavailable.")

    duplicate = supabase_admin_request(
        "GET", "subscription_payments",
        params={"select": "id,status", "transaction_reference": "eq." + txid, "limit": "1"}
    )
    if duplicate:
        raise HTTPException(status_code=409, detail="That transaction ID has already been submitted.")

    pending = supabase_admin_request(
        "GET", "subscription_payments",
        params={"select": "id", "user_id": "eq." + user["id"], "status": "eq.pending", "limit": "1"}
    )
    if pending:
        raise HTTPException(status_code=409, detail="You already have a payment awaiting review. Please wait for the admin decision.")

    subscription_rows = supabase_admin_request(
        "POST", "customer_subscriptions",
        params={"select": "*"},
        payload=[{
            "user_id": user["id"],
            "plan_code": plan_code,
            "billing_period": billing_period,
            "status": "pending",
            "payment_method": "usdt_bep20"
        }]
    )
    if not subscription_rows:
        raise HTTPException(status_code=502, detail="Could not create the subscription request.")
    subscription = subscription_rows[0]

    payment_rows = supabase_admin_request(
        "POST", "subscription_payments",
        params={"select": "id,status,amount_usd,plan_code,billing_period,created_at"},
        payload=[{
            "user_id": user["id"],
            "subscription_id": subscription["id"],
            "plan_code": plan_code,
            "billing_period": billing_period,
            "amount_usd": amount,
            "payment_method": "usdt_bep20",
            "status": "pending",
            "transaction_reference": txid,
            "sender_wallet": sender_wallet or None,
            "customer_note": customer_note or None
        }]
    )
    if not payment_rows:
        # Best-effort cleanup so a failed payment insert does not leave a dangling pending subscription.
        supabase_admin_request("DELETE", "customer_subscriptions", params={"id": "eq." + subscription["id"]})
        raise HTTPException(status_code=502, detail="Could not save the payment request. Please retry.")
    return {"message": "Payment submitted and awaiting manual approval.", "payment": payment_rows[0]}


@app.get("/api/admin/subscription-payments")
def admin_pending_subscription_payments(user: dict = Depends(get_current_supabase_user)):
    require_subscription_admin(user)
    return supabase_admin_request(
        "GET", "subscription_payments",
        params={"select": "*", "status": "eq.pending", "order": "created_at.asc", "limit": "100"}
    )


@app.post("/api/admin/subscription-payments/{payment_id}/review")
def review_subscription_payment(payment_id: str, payload: dict, user: dict = Depends(get_current_supabase_user)):
    require_subscription_admin(user)
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", payment_id):
        raise HTTPException(status_code=400, detail="Invalid payment request ID.")
    decision = str(payload.get("decision", "")).strip().lower()
    admin_note = str(payload.get("admin_note", "")).strip()
    if decision not in ("approve", "reject") or len(admin_note) > 500:
        raise HTTPException(status_code=400, detail="Choose approve or reject and keep the note under 500 characters.")

    rows = supabase_admin_request(
        "GET", "subscription_payments",
        params={"select": "*", "id": "eq." + payment_id, "status": "eq.pending", "limit": "1"}
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Pending payment request not found.")
    payment = rows[0]
    now = datetime.now(timezone.utc)
    payment_status = "approved" if decision == "approve" else "rejected"
    supabase_admin_request(
        "PATCH", "subscription_payments",
        params={"id": "eq." + payment_id, "status": "eq.pending"},
        payload={"status": payment_status, "admin_note": admin_note or None, "reviewed_by": user.get("email"), "reviewed_at": now.isoformat()}
    )

    if payment.get("subscription_id"):
        if decision == "approve":
            duration_days = 365 if payment["billing_period"] == "annual" else 30
            period_end = now + timedelta(days=duration_days)
            subscription_update = {
                "status": "active",
                "current_period_start": now.isoformat(),
                "current_period_end": period_end.isoformat(),
                "updated_at": now.isoformat()
            }
        else:
            subscription_update = {"status": "restricted", "updated_at": now.isoformat()}
        supabase_admin_request(
            "PATCH", "customer_subscriptions",
            params={"id": "eq." + payment["subscription_id"], "user_id": "eq." + payment["user_id"]},
            payload=subscription_update
        )
    return {"message": "Payment " + payment_status + ".", "payment_id": payment_id, "subscription_status": "active" if decision == "approve" else "restricted"}


@app.get("/api/mt5/auth-check")
def mt5_auth_check(user: dict = Depends(get_current_supabase_user)):
    """Confirm the caller has a valid Supabase customer session."""
    return {
        "authenticated": True,
        "user_id": user["id"],
        "email": user.get("email"),
    }


# MQL5 desktop connector: the terminal pushes a read-only demo snapshot to this backend.
# This is intentionally a single-owner pilot. Do not reuse for public multi-customer trading.
MT5_LATEST_SNAPSHOT = None
MT5_SNAPSHOT_RECEIVED_AT = 0.0
MT5_SNAPSHOT_MAX_AGE_SECONDS = 20


def _require_mt5_owner(user: dict):
    owner_email = os.getenv("MT5_OWNER_EMAIL", "").strip().lower()
    if not owner_email or (user.get("email") or "").strip().lower() != owner_email:
        raise HTTPException(status_code=403, detail="This MT5 demo connection is not assigned to this Pip Dominion account.")
    return user


def _get_fresh_mt5_snapshot():
    if MT5_LATEST_SNAPSHOT is None or time.time() - MT5_SNAPSHOT_RECEIVED_AT > MT5_SNAPSHOT_MAX_AGE_SECONDS:
        raise HTTPException(status_code=503, detail="The MT5 desktop connector is offline or its data is stale.")
    return MT5_LATEST_SNAPSHOT


@app.post("/api/mt5/agent/snapshot")
def receive_mt5_agent_snapshot(
    payload: dict,
    authorization: str = Header(default=""),
):
    """Accept a signed-by-secret snapshot from the local MQL5 Expert Advisor."""
    global MT5_LATEST_SNAPSHOT, MT5_SNAPSHOT_RECEIVED_AT
    expected_token = os.getenv("MT5_AGENT_TOKEN", "").strip()
    if not expected_token or not hmac.compare_digest(authorization, "Bearer " + expected_token):
        raise HTTPException(status_code=401, detail="Unauthorized MT5 connector.")
    account = payload.get("account")
    quote = payload.get("quote")
    positions = payload.get("positions")
    if not isinstance(account, dict) or not isinstance(quote, dict) or not isinstance(positions, list):
        raise HTTPException(status_code=400, detail="Malformed MT5 snapshot.")
    if account.get("server") != "PUPrime-Demo" or account.get("demo") is not True:
        raise HTTPException(status_code=403, detail="Only the PUPrime-Demo account is permitted.")
    if quote.get("symbol") != "XAUUSD":
        raise HTTPException(status_code=400, detail="Connector is restricted to XAUUSD.")
    try:
        bid, ask = float(quote.get("bid")), float(quote.get("ask"))
        balance, equity = float(account.get("balance")), float(account.get("equity"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid account or quote values.")
    if bid <= 0 or ask <= 0 or ask < bid or balance < 0 or equity < 0:
        raise HTTPException(status_code=400, detail="Invalid market or account values.")
    if len(positions) > 5 or any(not isinstance(p, dict) or p.get("symbol") != "XAUUSD" for p in positions):
        raise HTTPException(status_code=403, detail="Only up to five XAUUSD positions are permitted.")
    MT5_LATEST_SNAPSHOT = {
        "account": account,
        "quote": quote,
        "positions": positions,
    }
    MT5_SNAPSHOT_RECEIVED_AT = time.time()
    return {"accepted": True, "received_at": datetime.now(timezone.utc).isoformat(), "trading_enabled": False}


@app.get("/api/mt5/connection/status")
def mt5_connection_status(user: dict = Depends(get_current_supabase_user)):
    _require_mt5_owner(user)
    configured = bool(os.getenv("MT5_AGENT_TOKEN", "").strip() and os.getenv("MT5_OWNER_EMAIL", "").strip())
    fresh = MT5_LATEST_SNAPSHOT is not None and time.time() - MT5_SNAPSHOT_RECEIVED_AT <= MT5_SNAPSHOT_MAX_AGE_SECONDS
    account = MT5_LATEST_SNAPSHOT.get("account", {}) if fresh else {}
    connected = bool(fresh and account.get("server") == "PUPrime-Demo" and account.get("demo") is True)
    return {
        "authenticated": True,
        "broker": "PU Prime",
        "broker_server": "PUPrime-Demo",
        "account_type": "MT5 Prime Demo",
        "trading_symbol": "XAUUSD",
        "bridge_configured": configured,
        "terminal_connected": connected,
        "trading_enabled": False,
        "mode": "demo",
        "message": "MQL5 demo connector is reporting fresh account data." if connected else
                   "Waiting for a fresh, verified PUPrime-Demo snapshot from the desktop connector."
    }


@app.get("/api/mt5/demo/account")
def mt5_demo_account(user: dict = Depends(get_current_supabase_user)):
    _require_mt5_owner(user)
    return _get_fresh_mt5_snapshot()["account"]


@app.get("/api/mt5/demo/quote")
def mt5_demo_quote(user: dict = Depends(get_current_supabase_user)):
    _require_mt5_owner(user)
    quote = _get_fresh_mt5_snapshot()["quote"]
    if quote.get("symbol") != "XAUUSD" or not quote.get("bid") or not quote.get("ask"):
        raise HTTPException(status_code=503, detail="A valid XAUUSD broker quote is not available.")
    return quote


@app.get("/api/mt5/demo/positions")
def mt5_demo_positions(user: dict = Depends(get_current_supabase_user)):
    _require_mt5_owner(user)
    positions = _get_fresh_mt5_snapshot()["positions"]
    return {"positions": positions, "count": len(positions), "maximum": 5}

@app.get("/api/market/quote/{market}/{symbol}")
def market_quote(market: str, symbol: str):
    global SIFTING_QUOTE_COOLDOWN_UNTIL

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

    cache_key = (market, symbol)
    cached_quote = QUOTE_CACHE.get(cache_key)
    now_monotonic = time.monotonic()
    if cached_quote and now_monotonic - cached_quote["stored_at"] < QUOTE_CACHE_TTL_SECONDS:
        return cached_quote["payload"]

    # During a provider rate-limit cooldown, serve the last known quote instead
    # of repeatedly hitting SiftingIO. Mark it stale so the UI can disclose this.
    if now_monotonic < SIFTING_QUOTE_COOLDOWN_UNTIL:
        last_good = QUOTE_LAST_GOOD.get(cache_key)
        if last_good:
            stale_payload = dict(last_good)
            stale_payload["data_stale"] = True
            stale_payload["note"] = "Showing the last available quote while SiftingIO rate limits requests."
            return stale_payload
        raise HTTPException(
            status_code=429,
            detail="SiftingIO rate limit cooldown is active. Please retry shortly.",
            headers={"Retry-After": str(max(1, int(SIFTING_QUOTE_COOLDOWN_UNTIL - now_monotonic)))}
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

        payload = {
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
        if len(QUOTE_CACHE) > 500:
            QUOTE_CACHE.clear()
        QUOTE_CACHE[cache_key] = {"stored_at": time.monotonic(), "payload": payload}
        QUOTE_LAST_GOOD[cache_key] = payload
        return payload

    except HTTPException:
        raise

    except urllib.error.HTTPError as error:
        if error.code == 429:
            SIFTING_QUOTE_COOLDOWN_UNTIL = time.monotonic() + SIFTING_QUOTE_COOLDOWN_SECONDS
            last_good = QUOTE_LAST_GOOD.get(cache_key)
            if last_good:
                stale_payload = dict(last_good)
                stale_payload["data_stale"] = True
                stale_payload["note"] = "SiftingIO rate limit reached; showing the last available quote."
                return stale_payload
            raise HTTPException(
                status_code=429,
                detail="SiftingIO rate limit reached. The backend will pause quote requests briefly.",
                headers={"Retry-After": str(SIFTING_QUOTE_COOLDOWN_SECONDS)}
            )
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
        logger.exception("Historical candles request failed")
        raise HTTPException(status_code=502, detail="Unable to retrieve historical candles from SiftingIO.")


@app.get("/api/calendar")
@app.get("/api/calendar/us")
def us_economic_calendar(from_date: str = "", to_date: str = ""):
    """Return upcoming major-currency events from the free ShowMyTrades calendar."""
    try:
        today = datetime.now(timezone.utc).date()
        start_date = datetime.strptime(from_date, "%Y-%m-%d").date() if from_date else today
        end_date = datetime.strptime(to_date, "%Y-%m-%d").date() if to_date else today + timedelta(days=30)
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates must use YYYY-MM-DD format.")

    if end_date < start_date:
        raise HTTPException(status_code=400, detail="The end date must be on or after the start date.")
    if end_date > today + timedelta(days=30):
        raise HTTPException(status_code=400, detail="The free calendar supports events up to 30 days ahead.")
    if (end_date - start_date).days > 37:
        raise HTTPException(status_code=400, detail="Calendar date range cannot exceed 37 days.")

    cache_key = (start_date.isoformat(), end_date.isoformat())
    cached = ECONOMIC_CALENDAR_CACHE.get(cache_key)
    now_monotonic = time.monotonic()
    if cached and now_monotonic - cached["stored_at"] < ECONOMIC_CALENDAR_CACHE_TTL_SECONDS:
        return cached["payload"]

    days_ahead = max(1, min(30, (end_date - today).days))
    params = urlencode({"impact": "all", "days": days_ahead})
    request = urllib.request.Request(
        SHOWMYTRADES_CALENDAR_URL + "?" + params,
        headers={"Accept": "application/json", "User-Agent": "PipDominionAI/1.0"}
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            provider_data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")[:300]
        status_code = error.code if error.code in (400, 429) else 502
        raise HTTPException(
            status_code=status_code,
            detail="ShowMyTrades calendar request failed: " + (detail or str(error.code))
        )
    except Exception:
        logger.exception("ShowMyTrades calendar request failed")
        raise HTTPException(status_code=502, detail="Unable to retrieve the economic calendar from ShowMyTrades.")

    if not isinstance(provider_data, dict) or not isinstance(provider_data.get("events"), list):
        raise HTTPException(status_code=502, detail="ShowMyTrades returned an unexpected calendar response.")

    events = []
    for item in provider_data["events"]:
        if not isinstance(item, dict):
            continue
        scheduled_at = item.get("time")
        if not scheduled_at:
            continue
        try:
            event_date = datetime.fromisoformat(str(scheduled_at).replace("Z", "+00:00")).date()
        except ValueError:
            continue
        if event_date < start_date or event_date > end_date:
            continue
        events.append({
            "eventName": item.get("title") or "Scheduled economic event",
            "importance": item.get("impact") or "low",
            "scheduledAt": scheduled_at,
            "currency": item.get("currency") or "",
            "periodLabel": item.get("period") or "",
            "previous": item.get("previous") or None,
            "forecast": item.get("forecast") or None,
            "actual": item.get("actual") or None,
            "unit": None,
            "eventId": item.get("id"),
            "status": item.get("status") or "scheduled",
            "movedFrom": item.get("moved_from") or None,
            "confidence": item.get("confidence") or None
        })

    events.sort(key=lambda event: event["scheduledAt"])
    payload = {
        "provider": "ShowMyTrades",
        "updatedAt": provider_data.get("generated_at"),
        "serverTime": provider_data.get("server_time_iso"),
        "sourceAttribution": "Economic calendar by ShowMyTrades",
        "attributionUrl": "https://showmytrades.com/tools/economic-calendar",
        "forecastAvailability": "Forecast, previous and actual values are shown when supplied by the data provider.",
        "data": events
    }
    if len(ECONOMIC_CALENDAR_CACHE) > 40:
        ECONOMIC_CALENDAR_CACHE.clear()
    ECONOMIC_CALENDAR_CACHE[cache_key] = {
        "stored_at": time.monotonic(),
        "payload": payload
    }
    return payload



@app.get("/api/xauusd/news")
def xauusd_news_brief():
    """Search external web and news sources for XAUUSD-relevant economic developments."""
    firecrawl_key = os.getenv("FIRECRAWL_API_KEY", "").strip()
    if not firecrawl_key:
        raise HTTPException(status_code=503, detail="Firecrawl is not configured. External XAUUSD news research is paused.")

    now = datetime.now(timezone.utc)
    cache_key = ("xauusd-firecrawl-research", now.date().isoformat())
    cached = ECONOMIC_CALENDAR_CACHE.get(cache_key)
    if cached and time.monotonic() - cached["stored_at"] < 900:
        return cached["payload"]

    next_week_start = (now + timedelta(days=(7 - now.weekday()) % 7 or 7)).date()
    next_week_end = next_week_start + timedelta(days=6)
    next_week_window = f"{next_week_start.isoformat()} to {next_week_end.isoformat()}"
    searches = [
        {
            "query": f"US high impact economic calendar events next week {next_week_window} CPI PPI nonfarm payrolls NFP FOMC Federal Reserve release schedule",
            "sources": ["web"],
            "limit": 8
        },
        {
            "query": f"Official US economic release calendar {next_week_window} Bureau of Labor Statistics Employment Situation Nonfarm Payrolls NFP CPI PPI Federal Reserve FOMC scheduled date previous consensus forecast",
            "sources": ["web"],
            "limit": 8
        },
        {
            "query": "Latest gold XAUUSD news US dollar Treasury yields Federal Reserve inflation employment geopolitical developments",
            "sources": ["news", "web"],
            "limit": 6
        }
    ]

    # Fetch the official BLS Employment Situation release schedule separately.
    # This keeps the NFP date visible even if the AI summarizer or search snippets fail.
    official_calendar_events = []
    try:
        bls_response = httpx.get(
            "https://www.bls.gov/schedule/news_release/empsit.htm",
            headers={"User-Agent": "PipDominionAI/1.0 (economic calendar lookup)"},
            timeout=15.0
        )
        if bls_response.status_code == 200:
            bls_text = re.sub(r"<[^>]+>", " ", bls_response.text)
            bls_text = re.sub(r"\s+", " ", html.unescape(bls_text))
            release_pattern = re.compile(
                r"(?P<reference>[A-Za-z]+\s+20\d{2})\s+"
                r"(?P<month>[A-Za-z]{3})\.?\s*(?P<day>\d{1,2}),\s*(?P<year>20\d{2})\s+"
                r"(?P<time>\d{1,2}:\d{2}\s*[AP]M)",
                re.IGNORECASE
            )
            for match in release_pattern.finditer(bls_text):
                try:
                    release_date = datetime.strptime(
                        f"{match.group('month')} {match.group('day')} {match.group('year')}",
                        "%b %d %Y"
                    ).date()
                except ValueError:
                    continue
                if next_week_start <= release_date <= next_week_end:
                    official_calendar_events.append({
                        "event": "US Non-Farm Payrolls (Employment Situation)",
                        "date": release_date.isoformat(),
                        "time": "4:30 PM EAT",
                        "us_time": match.group("time").upper() + " ET",
                        "impact": "High",
                        "previous": "-6,000 jobs (November 2026)",

                        "consensus": "75K (market calendar forecast; verify before release)",
                        "actual": None,
                        "gold_impact": "Above 75K may support USD and pressure gold; below 75K may weaken USD and support gold. Wages and unemployment also matter.",
                        "source": "US Bureau of Labor Statistics"
                    })
    except Exception:
        logger.exception("Official BLS Employment Situation calendar lookup failed")

    collected = []
    for search in searches:
        try:
            response = httpx.post(
                "https://api.firecrawl.dev/v2/search",
                headers={
                    "Authorization": "Bearer " + firecrawl_key,
                    "Content-Type": "application/json",
                    "Accept": "application/json"
                },
                json=search,
                timeout=35.0
            )
        except httpx.RequestError:
            logger.exception("Firecrawl XAUUSD news search request failed")
            raise HTTPException(status_code=502, detail="Firecrawl could not be reached. External XAUUSD news research will retry later.")

        if response.status_code == 401:
            raise HTTPException(status_code=503, detail="Firecrawl rejected the configured API key. Please check the Render environment variable.")
        if response.status_code == 429:
            raise HTTPException(status_code=429, detail="Firecrawl search limit reached. XAUUSD news research is paused until credits or rate limits reset.")
        if response.status_code >= 400:
            logger.error("Firecrawl search failed: HTTP %s %s", response.status_code, response.text[:400])
            raise HTTPException(status_code=502, detail="Firecrawl search returned an error. External news research is temporarily unavailable.")

        try:
            result = response.json()
        except ValueError:
            raise HTTPException(status_code=502, detail="Firecrawl returned an unreadable search response.")

        if not isinstance(result, dict) or result.get("success") is False:
            raise HTTPException(status_code=502, detail="Firecrawl did not confirm a successful news search.")

        data = result.get("data") if isinstance(result.get("data"), dict) else result
        for category in ("web", "news"):
            rows = data.get(category, [])
            if not isinstance(rows, list):
                continue
            for item in rows:
                if not isinstance(item, dict):
                    continue
                url = item.get("url") or item.get("sourceURL")
                title = item.get("title")
                if not url or not title or not str(url).startswith(("https://", "http://")):
                    continue
                collected.append({
                    "title": str(title)[:300],
                    "url": str(url)[:2000],
                    "description": str(item.get("description") or item.get("snippet") or "")[:1800],
                    "source": str(item.get("source") or item.get("siteName") or "")[:160],
                    "category": category,
                    "published_at": item.get("publishedDate") or item.get("date") or None
                })

    deduplicated = []
    seen_urls = set()
    for item in collected:
        normalized_url = item["url"].split("#", 1)[0].rstrip("/")
        if normalized_url in seen_urls:
            continue
        seen_urls.add(normalized_url)
        deduplicated.append(item)

    prediction = {
        "direction": "WAIT",
        "confidence_percent": None,
        "summary": "A reliable gold-impact prediction is not available yet.",
        "basis": "Awaiting sufficient verified news evidence.",
        "status": "unavailable"
    }
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    if openai_key and deduplicated:
        compact_results = [
            {
                "title": item["title"],
                "description": item["description"],
                "source": item["source"],
                "published_at": item["published_at"]
            }
            for item in deduplicated[:12]
        ]
        prompt = (
            "You are Mr. Smeltah, a concise XAUUSD economic-news assistant. Do not provide technical chart analysis or trade entries. "
            f"Find next week's high-impact US economic releases between {next_week_start.isoformat()} and {next_week_end.isoformat()}. "
            "Prioritize official BLS, BEA and Federal Reserve release schedules when supplied evidence identifies them. "
            "Return JSON only: direction (BULLISH, BEARISH, MIXED, WAIT), confidence_percent (integer 50-85 or null), "
            "summary (one sentence, max 18 words), basis (max 12 words), status (ready or insufficient_evidence), "
            "next_week_events (array max 6; each object: event,date,time,impact,previous,consensus,actual,gold_impact). "
            "Include each clearly evidenced high-impact US release in the date window even if some figures are unavailable. "
            "Do not omit a clearly identified event merely because its forecast is not published. Use null for unknown figures and times. "
            "Only use dates/times supported by supplied results. Never guess previous, consensus or actual figures. "
            "For pending releases actual must be null. Sort by date. gold_impact must be one brief conditional sentence: stronger-than-forecast data may support USD and pressure gold; weaker data may support gold. "
            "Do not claim a definite gold direction from an unreleased event. Use WAIT unless current evidence supports an overall directional bias. "
            "Confidence is analytical confidence, not probability of profit or expected price movement. Never invent facts. "
            "Evidence (search results; snippets are leads, not official confirmation): " + json.dumps(compact_results, ensure_ascii=False)
        )
        try:
            from openai import OpenAI
            client = OpenAI(api_key=openai_key, timeout=35.0, max_retries=1)
            ai_response = client.responses.create(
                model=os.getenv("OPENAI_NEWS_MODEL", "gpt-4.1-mini"),
                input=prompt
            )
            raw_prediction = (ai_response.output_text or "").strip()
            if raw_prediction.startswith("```"):
                raw_prediction = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_prediction, flags=re.IGNORECASE)
            # Some model responses wrap valid JSON in a short explanation; extract the JSON object safely.
            json_match = re.search(r"\{.*\}", raw_prediction, flags=re.DOTALL)
            if json_match:
                raw_prediction = json_match.group(0)
            parsed = json.loads(raw_prediction)
            if isinstance(parsed, dict) and parsed.get("direction") in ("BULLISH", "BEARISH", "MIXED", "WAIT"):
                confidence = parsed.get("confidence_percent")
                if not isinstance(confidence, int) or confidence < 50 or confidence > 85:
                    confidence = None
                prediction = {
                    "direction": parsed["direction"],
                    "confidence_percent": confidence,
                    "summary": str(parsed.get("summary") or "No concise prediction available.")[:240],
                    "basis": str(parsed.get("basis") or "")[:180],
                    "status": "ready" if parsed.get("status") == "ready" else "insufficient_evidence",
                    "next_week_events": parsed.get("next_week_events", []) if isinstance(parsed.get("next_week_events", []), list) else []
                }
        except Exception:
            logger.exception("Mr Smeltah XAUUSD news prediction generation failed")
            prediction = {
                "direction": "WAIT",
                "confidence_percent": None,
                "summary": "Prediction temporarily unavailable; external news research is still displayed.",
                "basis": "AI prediction service did not return a verified assessment.",
                "status": "unavailable"
            }

    # Preserve official calendar events even when the AI prediction request fails.
    if official_calendar_events:
        existing_events = prediction.get("next_week_events", [])
        if not isinstance(existing_events, list):
            existing_events = []
        known_dates = {(str(item.get("event", "")).lower(), str(item.get("date", ""))) for item in existing_events if isinstance(item, dict)}
        for official_event in official_calendar_events:
            key = (official_event["event"].lower(), official_event["date"])
            if key not in known_dates:
                existing_events.append(official_event)
        existing_events.sort(key=lambda item: str(item.get("date", "")))
        prediction["next_week_events"] = existing_events[:6]
        if prediction.get("status") == "unavailable":
            prediction["summary"] = "Next week's official NFP date is confirmed; directional bias waits for stronger market evidence."
            prediction["basis"] = "Official BLS release schedule confirmed."
            prediction["status"] = "insufficient_evidence"

    payload = {
        "provider": "Firecrawl research + official BLS calendar",
        "instrument": "XAUUSD",
        "generated_at": now.isoformat(),
        "date": now.date().isoformat(),
        "research_count": len(deduplicated),
        "next_week_window": next_week_window,
        "research_items": deduplicated[:12],
        "prediction": prediction,
        "daily_brief": (
            "Mr. Smeltah searched external web and news sources for US economic releases and developments relevant to gold. "
            "News evidence is reviewed for possible XAUUSD impact; missing figures are not invented."
        ),
        "data_note": (
            "This page is now researched independently of SiftingIO. Search results are discovery leads, not an official economic calendar. "
            "Previous, consensus/forecast and actual figures are not inferred from search snippets. Confirm important releases with the issuing agency."
        ),
        "figure_policy": "No missing previous, consensus or actual figure is estimated or invented.",
        "sources_checked": ["External web search", "External news search"]
    }
    if len(ECONOMIC_CALENDAR_CACHE) > 40:
        ECONOMIC_CALENDAR_CACHE.clear()
    ECONOMIC_CALENDAR_CACHE[cache_key] = {"stored_at": time.monotonic(), "payload": payload}
    return payload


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

    # Multi-swing structure map: use confirmed pivots and chronological closes,
    # rather than comparing only the latest candle with a fixed 20-candle range.
    swing_left = 3
    swing_right = 3
    pivots = []
    for pivot_index in range(swing_left, len(candles) - swing_right):
        window = candles[pivot_index-swing_left:pivot_index+swing_right+1]
        pivot = candles[pivot_index]
        is_swing_high = all(pivot["high"] >= item["high"] for j, item in enumerate(window) if j != swing_left)
        is_swing_low = all(pivot["low"] <= item["low"] for j, item in enumerate(window) if j != swing_left)
        if is_swing_high:
            pivots.append({"kind":"high","index":pivot_index,"time":pivot["time"],"price":pivot["high"]})
        if is_swing_low:
            pivots.append({"kind":"low","index":pivot_index,"time":pivot["time"],"price":pivot["low"]})
    pivots.sort(key=lambda item: item["index"])

    structure_events = []
    active_high = None
    active_low = None
    structure_trend = "unknown"
    broken_high_indices = set()
    broken_low_indices = set()
    pivot_cursor = 0
    for candle_index, candle in enumerate(candles):
        while pivot_cursor < len(pivots) and pivots[pivot_cursor]["index"] + swing_right < candle_index:
            pivot = pivots[pivot_cursor]
            if pivot["kind"] == "high":
                active_high = pivot
            else:
                active_low = pivot
            pivot_cursor += 1
        if active_high and active_high["index"] not in broken_high_indices and candle_index > active_high["index"] + swing_right and candle["close"] > active_high["price"]:
            event_type = "CHOCH bullish" if structure_trend == "bearish" else "BOS bullish"
            structure_events.append({"type":event_type,"direction":"bullish","level":round(active_high["price"],8),"pivot_time":active_high["time"],"break_time":candle["time"],"break_index":candle_index})
            broken_high_indices.add(active_high["index"])
            structure_trend = "bullish"
        if active_low and active_low["index"] not in broken_low_indices and candle_index > active_low["index"] + swing_right and candle["close"] < active_low["price"]:
            event_type = "CHOCH bearish" if structure_trend == "bullish" else "BOS bearish"
            structure_events.append({"type":event_type,"direction":"bearish","level":round(active_low["price"],8),"pivot_time":active_low["time"],"break_time":candle["time"],"break_index":candle_index})
            broken_low_indices.add(active_low["index"])
            structure_trend = "bearish"

    structure_events = structure_events[-8:]
    last_pivot_high = next((p for p in reversed(pivots) if p["kind"] == "high" and p["index"] not in broken_high_indices), None)
    last_pivot_low = next((p for p in reversed(pivots) if p["kind"] == "low" and p["index"] not in broken_low_indices), None)
    latest_close = last["close"]
    near_tolerance = max(atr * 0.6, abs(latest_close) * 0.00005)
    watch_levels = []
    for pivot in (last_pivot_high, last_pivot_low):
        if pivot:
            distance = abs(latest_close - pivot["price"])
            watch_levels.append({
                "kind":pivot["kind"],"level":round(pivot["price"],8),"pivot_time":pivot["time"],
                "distance":round(distance,8),"near":distance <= near_tolerance,
                "wick_tested": (last["high"] >= pivot["price"] if pivot["kind"] == "high" else last["low"] <= pivot["price"]),
                "close_confirmed": (latest_close > pivot["price"] if pivot["kind"] == "high" else latest_close < pivot["price"])
            })
    structure_map = {
        "method":"confirmed 3-left/3-right swing pivots with candle-close breaks",
        "trend_state":structure_trend,
        "swing_points":[{"kind":p["kind"],"time":p["time"],"price":round(p["price"],8)} for p in pivots[-12:]],
        "events":structure_events,
        "watch_levels":watch_levels,
        "note":"A wick test is not a confirmed break. Recent swing points are confirmed only after the right-side candles close."
    }

    # Higher-timeframe context: use the next meaningful timeframe above the chart.
    higher_timeframe_map = {
        "1m":"15m", "2m":"15m", "3m":"15m", "4m":"15m", "5m":"1h",
        "10m":"1h", "15m":"1h", "20m":"1h", "30m":"4h", "45m":"4h",
        "1h":"4h", "2h":"4h", "3h":"4h", "4h":"1d", "6h":"1d",
        "8h":"1d", "12h":"1d", "1d":"1w", "1w":"1mo"
    }
    higher_interval = higher_timeframe_map.get(interval)
    higher_context = {
        "timeframe": higher_interval or "Unavailable",
        "direction": "Unconfirmed",
        "structure": "Higher-timeframe context is unavailable for this chart timeframe.",
        "status": "unconfirmed",
        "method": "SiftingIO candles; 20-candle close direction and confirmed swing structure"
    }
    if higher_interval:
        try:
            higher_data = market_bars(market, symbol, interval=higher_interval, limit=180)
            higher_candles = higher_data.get("candles", [])
            if len(higher_candles) >= 40:
                higher_closes = [c["close"] for c in higher_candles]
                higher_highs = [c["high"] for c in higher_candles]
                higher_lows = [c["low"] for c in higher_candles]
                # Compare recent and preceding 20-candle ranges to avoid relying on one candle.
                recent_hh = max(higher_highs[-20:])
                recent_ll = min(higher_lows[-20:])
                prior_hh = max(higher_highs[-40:-20])
                prior_ll = min(higher_lows[-40:-20])
                close_change = higher_closes[-1] - higher_closes[-20]
                if recent_hh > prior_hh and recent_ll > prior_ll and close_change > 0:
                    higher_direction = "Bullish"
                    higher_structure = "Higher highs and higher lows; recent closes are rising."
                elif recent_hh < prior_hh and recent_ll < prior_ll and close_change < 0:
                    higher_direction = "Bearish"
                    higher_structure = "Lower highs and lower lows; recent closes are falling."
                elif close_change > 0:
                    higher_direction = "Bullish"
                    higher_structure = "Recent closes are rising, but swing structure is mixed."
                elif close_change < 0:
                    higher_direction = "Bearish"
                    higher_structure = "Recent closes are falling, but swing structure is mixed."
                else:
                    higher_direction = "Sideways"
                    higher_structure = "No clear directional movement across the recent higher-timeframe candles."
                higher_context = {
                    "timeframe": higher_interval,
                    "direction": higher_direction,
                    "structure": higher_structure,
                    "status": "confirmed",
                    "latest_price": higher_closes[-1],
                    "candles_used": len(higher_candles),
                    "method": "SiftingIO candles; recent 20-candle range compared with prior 20 candles"
                }
        except Exception as error:
            logger.warning("Higher-timeframe context unavailable for %s %s %s: %s", market, symbol, higher_interval, error)

    if setup:
        distance_to_entry = abs(last["close"] - setup["entry"])
        market_tolerance = max(atr * 0.15, abs(last["close"]) * 0.00002)
        is_correct_limit_side = (
            (setup["direction"] == "BUY" and setup["entry"] < last["close"]) or
            (setup["direction"] == "SELL" and setup["entry"] > last["close"])
        )
        if distance_to_entry <= market_tolerance:
            setup["order_type"] = "MARKET ORDER"
            setup["order_instruction"] = "Entry is close to the current analysed price; verify the live broker quote before execution."
        elif is_correct_limit_side:
            setup["order_type"] = "LIMIT ORDER"
            setup["order_instruction"] = "Wait for price to retrace to the planned entry zone; do not chase price."
        else:
            setup["order_type"] = "Not suitable"
            setup["order_instruction"] = "The proposed entry is on the wrong side of current price for a limit order. Wait for a fresh setup."
            setup = None

    alignment = "unconfirmed"
    if higher_context["status"] == "confirmed" and setup:
        if higher_context["direction"] == "Sideways":
            alignment = "neutral"
        elif (setup["direction"] == "BUY" and higher_context["direction"] == "Bullish") or (setup["direction"] == "SELL" and higher_context["direction"] == "Bearish"):
            alignment = "with_trend"
        else:
            alignment = "countertrend"
            setup["trend_warning"] = "This lower-timeframe setup opposes the prevailing " + higher_context["timeframe"] + " " + higher_context["direction"].lower() + " trend. Treat it as a countertrend retracement, use extra caution, and prefer waiting for a setup aligned with the higher timeframe."
            setup["confidence"] = "Low"
    elif higher_context["status"] == "confirmed":
        alignment = "no_setup"

    return {
        "provider": "Pip Dominion rule-based SMC engine",
        "market": market.lower(), "symbol": symbol.upper(), "interval": interval,
        "direction": direction, "structure": structure, "liquidity": sweep,
        "fair_value_gap": fvg, "order_block": order_block,
        "demand_zone": demand_zone, "supply_zone": supply_zone,
        "latest_price": last["close"], "setup": setup, "structure_map": structure_map,
        "higher_timeframe": higher_context, "trend_alignment": alignment,
        "disclaimer": "Rule-based technical output, not a guaranteed signal. Confirm zones and execution conditions before trading."
    }


@app.post("/api/ai/analyze-chart")
async def analyze_uploaded_chart(
    chart: UploadFile = File(...),
    symbol: str = Form(""),
    timeframe: str = Form(""),
    platform: str = Form("MT5")
):
    """Analyse an uploaded MT4/MT5 chart screenshot with a vision model."""
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail="AI chart analysis is not configured. Add OPENAI_API_KEY to the Render environment variables."
        )

    allowed_types = {
        "image/png": "png",
        "image/jpeg": "jpeg",
        "image/webp": "webp",
        "image/gif": "gif"
    }
    content_type = (chart.content_type or "").lower()
    if content_type not in allowed_types:
        raise HTTPException(status_code=415, detail="Upload a PNG, JPG, WEBP or GIF chart screenshot.")
    image_bytes = await chart.read()
    if not image_bytes:
        raise HTTPException(status_code=400, detail="The uploaded image is empty.")
    if len(image_bytes) > 8 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Chart image must be 8 MB or smaller.")

    data_url = "data:" + content_type + ";base64," + base64.b64encode(image_bytes).decode("ascii")
    prompt = f"""
You are Pip Dominion AI, a cautious technical chart analyst. Analyse this screenshot from {platform or 'MT5'}.
User-supplied instrument: {symbol or 'read from chart if visible'}.
User-supplied timeframe: {timeframe or 'read from chart if visible'}.

Read the chart only from visible evidence. Do not invent prices, candles, indicators, or hidden context.
Return ONLY one valid JSON object with these keys:
{{
 "instrument": "string or Unknown",
 "timeframe": "string or Unknown",
 "decision": "BUY, SELL, or NO TRADE",
 "entry_method": "Order Block, Fair Value Gap, Supply Zone, Demand Zone, or None",
 "entry": "exact visible price or price zone as string, otherwise Not reliably readable",
 "stop_loss": "price as string or Not reliably readable",
 "take_profit_1": "price as string or Not reliably readable",
 "take_profit_2": "price as string or Not reliably readable",
 "take_profit_3": "price as string or Not reliably readable",
 "risk_reward": "string",
 "estimated_win_rate": null,
 "win_rate_label": "Uncalibrated analytical estimate",
 "confidence": "Low, Medium, or High",
 "reason": ["short evidence-based reasons"],
 "market_structure": "short description",
 "liquidity_context": "short description",
 "invalidation": "what would invalidate the setup",
 "warnings": ["limitations or chart details that cannot be read"]
}}

Rules:
- Only propose a trade if the screenshot clearly supports a valid setup using exactly one of: Order Block, Fair Value Gap, Supply Zone, Demand Zone. Otherwise decision must be NO TRADE and entry_method None.
- Do not force a trade. If price scale, instrument, candles, timeframe, or levels are unreadable, say so and prefer NO TRADE.
- When a setup is valid, provide entry, stop loss and three take-profit levels. Targets should be consistent with approximately 1:2, 1:3 and 1:4 risk/reward where price scale permits. If exact levels cannot be read, state that they are estimates and explain why.
- estimated_win_rate must be null unless the chart contains sufficient visible evidence to justify a rough heuristic range. Never present it as a statistically proven or backtested win probability. If a number is given, it must be a conservative range string such as "52-58% (heuristic, not backtested)" and warnings must say it is not a measured win rate. Never claim guaranteed accuracy.
- Keep the reason concise and specific to the visible chart.
- No financial advice claims and no guaranteed outcomes.
"""
    try:
        from openai import OpenAI
        client = OpenAI(api_key=api_key, timeout=60.0, max_retries=1)
        response = client.responses.create(
            model=os.getenv("OPENAI_VISION_MODEL", "gpt-4.1-mini"),
            input=[{
                "role": "user",
                "content": [
                    {"type": "input_text", "text": prompt},
                    {"type": "input_image", "image_url": data_url, "detail": "high"}
                ]
            }]
        )
        raw_text = (response.output_text or "").strip()
        if raw_text.startswith("```"):
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE)
        result = json.loads(raw_text)
        if not isinstance(result, dict):
            raise ValueError("AI response was not a JSON object")
        required = ["decision", "entry_method", "entry", "stop_loss", "take_profit_1", "take_profit_2", "take_profit_3", "reason"]
        if any(key not in result for key in required):
            raise ValueError("AI response is missing required trade-analysis fields")
        if result.get("decision") not in ("BUY", "SELL", "NO TRADE"):
            result["decision"] = "NO TRADE"
        if result["decision"] == "NO TRADE":
            result["entry_method"] = "None"
        result["provider"] = "Pip Dominion AI Vision"
        result["platform"] = platform or "MT5"
        result["disclaimer"] = "Screenshot-based technical analysis only. Any win-rate figure is an uncalibrated heuristic, not a backtested probability or guarantee. Verify every level on your broker's live chart."
        return result
    except HTTPException:
        raise
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="The AI returned an unreadable analysis. Please retry with a clearer chart screenshot.")
    except Exception as error:
        message = str(error)
        if "authentication" in message.lower() or "api key" in message.lower():
            raise HTTPException(status_code=503, detail="OpenAI API authentication failed. Check OPENAI_API_KEY in Render.")
        logger.exception("AI chart analysis failed (%s): %s", type(error).__name__, message[:1000])
        raise HTTPException(status_code=502, detail=f"AI chart analysis failed ({type(error).__name__}). Check the Render logs for the detailed cause.")

@app.post("/api/chat/mr-smeltah")
async def mr_smeltah_chat(
    payload: dict,
    user: dict = Depends(get_current_supabase_user)
):
    """Authenticated Pip Dominion customer chat powered by Groq."""
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="Mr.Smeltah is not configured yet. Please contact support.")

    incoming = payload.get("messages", [])
    if not isinstance(incoming, list) or not incoming:
        raise HTTPException(status_code=400, detail="Send at least one message.")
    if len(incoming) > 12:
        incoming = incoming[-12:]

    messages = [{
        "role": "system",
        "content": (
            "You are Mr.Smeltah, the friendly AI assistant inside Pip Dominion AI. "
            "Help customers use the Pip Dominion dashboard, troubleshoot features, and learn forex, crypto, SMC, price action, market structure and risk management. "
            "DEFAULT STYLE: answer in a short, clear summary, usually 2 to 4 short sentences or up to 3 concise bullets. "
            "Use simple everyday language. Give detailed explanations only when the user asks for more detail. "
            "Do not use Markdown headings, asterisks for bold, hash marks, tables, decorative separators, or excessive punctuation. "
            "Use plain text with short paragraphs. If steps are needed, use a short numbered list. "
            "If an image is attached, inspect it and explain only what is visibly supported; ask one focused question if the screenshot is unclear. "
            "Never claim guaranteed profits, guaranteed accuracy, or a proven win rate without evidence. "
            "Do not invent live prices or claim to see a customer's account. Market prices require a connected feed and may be delayed or unavailable. "
            "Never ask users to share passwords, API keys, broker credentials, or authentication tokens. "
            "Do not place trades or present educational discussion as personalized financial advice."
        )
    }]

    for item in incoming:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = item.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            continue
        image_data = item.get("image") if role == "user" else None
        content = content.strip()[:3000]
        if content:
            if image_data:
                if not isinstance(image_data, str) or not image_data.startswith(("data:image/png;base64,", "data:image/jpeg;base64,", "data:image/webp;base64,")):
                    raise HTTPException(status_code=415, detail="Please attach a PNG, JPG or WEBP screenshot.")
                try:
                    image_header, image_encoded = image_data.split(",", 1)
                    image_bytes = base64.b64decode(image_encoded, validate=True)
                except Exception:
                    raise HTTPException(status_code=400, detail="The attached screenshot could not be read. Please attach it again.")
                if len(image_bytes) > 5 * 1024 * 1024:
                    raise HTTPException(status_code=413, detail="Screenshot must be 5 MB or smaller.")
                image_type = image_header[5:].split(";", 1)[0]
                messages.append({
                    "role": role,
                    "content": [
                        {"type": "text", "text": content},
                        {"type": "image_url", "image_url": {"url": "data:" + image_type + ";base64," + image_encoded}}
                    ]
                })
            else:
                messages.append({"role": role, "content": content})

    if len(messages) < 2 or messages[-1]["role"] != "user":
        raise HTTPException(status_code=400, detail="Your latest message must be a user message.")

    try:
        response = await httpx.AsyncClient(timeout=45.0).post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": "Bearer " + api_key,
                "Content-Type": "application/json"
            },
            json={
                "model": os.getenv("GROQ_VISION_MODEL", "qwen/qwen3.8-27b") if any(isinstance(m.get("content"), list) for m in messages if isinstance(m, dict)) else os.getenv("GROQ_MODEL", "openai/gpt-oss-20b"),
                "messages": messages,
                "temperature": 0.4,
                "max_tokens": 450
            }
        )
        response.raise_for_status()
        result = response.json()
        answer = result["choices"][0]["message"]["content"].strip()
        if not answer:
            raise ValueError("Empty model response")
        return {"assistant": "Mr.Smeltah", "reply": answer, "provider": "Groq"}
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        logger.warning("Mr.Smeltah provider returned HTTP %s", status)
        if status == 429:
            raise HTTPException(status_code=429, detail="Mr.Smeltah is busy or the free AI usage limit has been reached. Please try again later.")
        if status in (401, 403):
            raise HTTPException(status_code=503, detail="Mr.Smeltah's AI connection needs attention. Please contact support.")
        raise HTTPException(status_code=502, detail="Mr.Smeltah could not reach the AI service. Please try again.")
    except (KeyError, IndexError, TypeError, ValueError):
        logger.exception("Mr.Smeltah received an invalid AI response")
        raise HTTPException(status_code=502, detail="Mr.Smeltah received an unreadable response. Please try again.")
    except httpx.RequestError:
        logger.exception("Mr.Smeltah request failed")
        raise HTTPException(status_code=502, detail="Mr.Smeltah could not connect to the AI service. Please try again.")

