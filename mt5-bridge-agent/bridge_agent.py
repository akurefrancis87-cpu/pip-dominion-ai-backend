"""Pip Dominion MT5 bridge agent.

Runs on a Windows VPS beside the official MetaTrader 5 terminal.
Trading is disabled by default. Never expose this service without HTTPS
and a strong PIPDOMINION_BRIDGE_API_KEY.
"""
import os
from contextlib import asynccontextmanager
from typing import Optional

import MetaTrader5 as mt5
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

API_KEY = os.getenv("PIPDOMINION_BRIDGE_API_KEY", "")
MT5_PATH = os.getenv("MT5_TERMINAL_PATH", "")
MT5_LOGIN = int(os.getenv("MT5_LOGIN", "0"))
MT5_PASSWORD = os.getenv("MT5_PASSWORD", "")
MT5_SERVER = os.getenv("MT5_SERVER", "PUPrime-Demo")
EXPECTED_SERVER = os.getenv("EXPECTED_MT5_SERVER", "PUPrime-Demo")
EXPECTED_SYMBOL = "XAUUSD"
ENABLE_TRADING = os.getenv("ENABLE_TRADING", "false").lower() == "true"
MAX_POSITIONS = 5

def connect_terminal():
    if not API_KEY:
        raise RuntimeError("PIPDOMINION_BRIDGE_API_KEY is not configured")
    kwargs = {}
    if MT5_PATH:
        kwargs["path"] = MT5_PATH
    if MT5_LOGIN and MT5_PASSWORD:
        kwargs.update(login=MT5_LOGIN, password=MT5_PASSWORD, server=MT5_SERVER)
    if not mt5.initialize(**kwargs):
        raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
    info = mt5.account_info()
    if info is None:
        raise RuntimeError(f"MT5 account unavailable: {mt5.last_error()}")
    if info.server != EXPECTED_SERVER or "demo" not in info.server.lower():
        mt5.shutdown()
        raise RuntimeError("Safety check failed: only the configured demo server is allowed")
    return info

@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        connect_terminal()
        app.state.terminal_ready = True
    except Exception as exc:
        app.state.terminal_ready = False
        app.state.startup_error = str(exc)
    yield
    mt5.shutdown()

app = FastAPI(title="Pip Dominion MT5 Bridge", version="0.1.0", lifespan=lifespan)

def authorize(authorization: Optional[str]):
    if not API_KEY or authorization != f"Bearer {API_KEY}":
        raise HTTPException(status_code=401, detail="Unauthorized bridge request")

def ensure_terminal():
    if not getattr(app.state, "terminal_ready", False):
        try:
            connect_terminal()
            app.state.terminal_ready = True
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"MT5 terminal unavailable: {exc}")

@app.get("/health")
def health(authorization: Optional[str] = Header(default=None)):
    authorize(authorization)
    ready = bool(getattr(app.state, "terminal_ready", False))
    return {"service": "pip-dominion-mt5-bridge", "ready": ready,
            "trading_enabled": ENABLE_TRADING, "mode": "demo-only",
            "startup_error": getattr(app.state, "startup_error", None)}

@app.get("/api/account")
def account(authorization: Optional[str] = Header(default=None)):
    authorize(authorization); ensure_terminal()
    a = mt5.account_info()
    if a is None:
        raise HTTPException(503, detail="MT5 account information unavailable")
    return {"login": str(a.login), "server": a.server, "currency": a.currency,
            "balance": a.balance, "equity": a.equity, "margin": a.margin,
            "free_margin": a.margin_free, "leverage": a.leverage,
            "trade_allowed": bool(a.trade_allowed), "demo": "demo" in a.server.lower()}

@app.get("/api/quote/{symbol}")
def quote(symbol: str, authorization: Optional[str] = Header(default=None)):
    authorize(authorization); ensure_terminal()
    if symbol.upper() != EXPECTED_SYMBOL:
        raise HTTPException(400, detail="This bridge is restricted to XAUUSD")
    tick = mt5.symbol_info_tick(EXPECTED_SYMBOL)
    if tick is None:
        if not mt5.symbol_select(EXPECTED_SYMBOL, True):
            raise HTTPException(503, detail="XAUUSD is unavailable on this terminal")
        tick = mt5.symbol_info_tick(EXPECTED_SYMBOL)
    if tick is None:
        raise HTTPException(503, detail="No live XAUUSD tick received")
    return {"symbol": EXPECTED_SYMBOL, "bid": tick.bid, "ask": tick.ask,
            "time_msc": tick.time_msc}

@app.get("/api/positions")
def positions(authorization: Optional[str] = Header(default=None)):
    authorize(authorization); ensure_terminal()
    rows = mt5.positions_get(symbol=EXPECTED_SYMBOL) or []
    return [{"ticket": p.ticket, "symbol": p.symbol, "type": p.type,
             "volume": p.volume, "price_open": p.price_open,
             "price_current": p.price_current, "sl": p.sl, "tp": p.tp,
             "profit": p.profit} for p in rows]

class MarketOrder(BaseModel):
    side: str = Field(pattern="^(BUY|SELL)$")
    volume: float = Field(gt=0, le=0.05)
    stop_loss: float = Field(gt=0)
    take_profit: float = Field(gt=0)
    comment: str = Field(default="Pip Dominion demo", max_length=24)

@app.post("/api/demo/order")
def demo_order(order: MarketOrder, authorization: Optional[str] = Header(default=None)):
    authorize(authorization); ensure_terminal()
    if not ENABLE_TRADING:
        raise HTTPException(423, detail="Order execution is locked; ENABLE_TRADING is false")
    a = mt5.account_info()
    if a is None or "demo" not in a.server.lower() or a.server != EXPECTED_SERVER:
        raise HTTPException(403, detail="Demo-account safety check failed")
    current = mt5.positions_get(symbol=EXPECTED_SYMBOL) or []
    if len(current) >= MAX_POSITIONS:
        raise HTTPException(409, detail="Maximum of five XAUUSD positions reached")
    if not mt5.symbol_select(EXPECTED_SYMBOL, True):
        raise HTTPException(503, detail="XAUUSD symbol selection failed")
    tick = mt5.symbol_info_tick(EXPECTED_SYMBOL)
    info = mt5.symbol_info(EXPECTED_SYMBOL)
    if tick is None or info is None:
        raise HTTPException(503, detail="XAUUSD quote unavailable")
    price = tick.ask if order.side == "BUY" else tick.bid
    if order.side == "BUY" and not (order.stop_loss < price < order.take_profit):
        raise HTTPException(400, detail="BUY requires SL below and TP above entry")
    if order.side == "SELL" and not (order.take_profit < price < order.stop_loss):
        raise HTTPException(400, detail="SELL requires TP below and SL above entry")
    request = {"action": mt5.TRADE_ACTION_DEAL, "symbol": EXPECTED_SYMBOL,
               "volume": order.volume, "type": mt5.ORDER_TYPE_BUY if order.side == "BUY" else mt5.ORDER_TYPE_SELL,
               "price": price, "sl": order.stop_loss, "tp": order.take_profit,
               "deviation": 20, "magic": 261230, "comment": order.comment,
               "type_time": mt5.ORDER_TIME_GTC, "type_filling": info.filling_mode}
    result = mt5.order_send(request)
    if result is None:
        raise HTTPException(502, detail=f"MT5 order_send failed: {mt5.last_error()}")
    if result.retcode != mt5.TRADE_RETCODE_DONE:
        raise HTTPException(502, detail=f"Broker rejected order: {result.retcode}")
    return {"accepted": True, "ticket": result.order, "deal": result.deal,
            "symbol": EXPECTED_SYMBOL, "side": order.side, "volume": order.volume,
            "price": result.price, "mode": "demo"}
