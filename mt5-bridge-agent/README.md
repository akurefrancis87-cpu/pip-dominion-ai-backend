# Pip Dominion MT5 Bridge Agent (initial scaffold)

This agent is intended to run on a **Windows VPS** beside the official PU Prime MetaTrader 5 terminal. The existing Render backend runs on Linux and cannot host the MT5 desktop terminal itself.

## Current safety state

- Trading is disabled unless `ENABLE_TRADING=true`; keep it `false` during setup and verification.
- The service only accepts the configured `PUPrime-Demo` server and checks that the account server name contains `demo`.
- Only XAUUSD is exposed for quotes, positions, and orders.
- The order endpoint caps volume at 0.05 lots and blocks new entries after five open XAUUSD positions.
- All routes require a bearer API key.
- This is a development scaffold, not production-ready. It has not yet been run against a live MT5 terminal or connected to the Pip Dominion backend.

## Prerequisites

1. Windows 10/11 or Windows Server VPS.
2. Official PU Prime MT5 terminal installed and signed in to the user's **demo** account.
3. Python 3.11 (64-bit).

## Local preparation on the Windows host

Open PowerShell in this folder:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env` on the VPS only. Set a long random API key and the demo account credentials there. Never send the trading password or API key in ChatGPT, commit them to GitHub, or put them in frontend JavaScript. Restrict inbound network access and put HTTPS/TLS in front of the service before connecting the hosted backend.

Run for local testing only:

```powershell
uvicorn bridge_agent:app --host 127.0.0.1 --port 8787
```

The API is intentionally not bound to a public interface by this example command. Do not expose port 8787 directly to the internet.

## Endpoints

- `GET /health`
- `GET /api/account`
- `GET /api/quote/XAUUSD`
- `GET /api/positions`
- `POST /api/demo/order` (locked by default)

Every request must include `Authorization: Bearer <PIPDOMINION_BRIDGE_API_KEY>`.

## Still required before dashboard integration

- Run and test on a Windows VPS with the PU Prime demo terminal.
- Add HTTPS reverse proxy, firewall allow-listing, secret rotation, request logging without credentials, and service supervision.
- Add backend-to-agent authentication and a backend proxy route; do not let the browser call this agent directly.
- Verify account identity, balance/equity, XAUUSD bid/ask freshness, positions, and a deliberately small demo order before enabling bot controls.
- Add idempotency, order reconciliation, risk limits and safe shutdown handling before any automated strategy is enabled.
