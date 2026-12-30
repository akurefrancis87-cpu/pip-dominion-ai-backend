# Pip Dominion AI — MT5 Bridge Plan

## Goal

Let the Pip Dominion dashboard display and control the user's PU Prime MT5 demo account without requiring the user to open MT5 on their personal computer. The MT5 terminal will run on a Windows VPS; the dashboard remains the user's control panel.

## Current confirmed demo profile

- Broker: PU Prime
- MT5 server: PUPrime-Demo
- Account type: Prime Demo
- Instrument scope: XAUUSD only
- Virtual starting balance: USD 1,000
- Leverage: 1:100
- Maximum concurrent bot positions: 5

These are configuration details only. They do not mean the terminal is connected.

## Architecture

1. **Windows VPS** — hosts the official PU Prime MT5 terminal and the Pip Dominion bridge agent.
2. **MT5 terminal** — logs into the demo account and supplies broker-side prices, account state, positions and order execution.
3. **Bridge agent** — runs on the same Windows VPS as MT5. It communicates with the terminal through MetaTrader 5's supported Python integration.
4. **Secure outbound connection** — the bridge agent initiates an authenticated HTTPS connection to the Pip Dominion backend. Do not expose the MT5 terminal or an unauthenticated bridge port directly to the public internet.
5. **Pip Dominion backend** — authenticates the user, validates commands and risk limits, and records bridge health.
6. **Dashboard** — displays connection state, broker account data and execution controls. Controls remain locked until the backend verifies the bridge and account.

## Security requirements

- Never ask the user to paste an MT5 trading or investor password into ChatGPT.
- Credentials must be entered only into the secured Windows-hosted setup flow, never placed in source code, GitHub, browser storage, URLs or logs.
- Use TLS for all network traffic and a unique, revocable bridge identity/API secret.
- Keep credentials and bridge secrets server-side, encrypted at rest, and isolated per customer.
- Validate the authenticated account, broker server, demo/live mode, symbol allowlist and risk limits before accepting any trade command.
- Default to demo-only and XAUUSD-only. Reject live accounts and all other symbols until explicitly designed and approved.
- Do not enable order placement until connection checks, quote comparison, position reconciliation and demo execution tests pass.
- Log command IDs and outcomes without logging passwords or secrets.

## Phased implementation

### Phase 1 — preparation (no VPS required)
- Document architecture and security requirements.
- Keep the dashboard execution controls locked.
- Confirm that the backend bridge status endpoint reports bridge pending.

### Phase 2 — Windows host
- Provision a Windows VPS only when the user is ready to pay for hosting.
- Install the official PU Prime MT5 terminal.
- Install the bridge agent and configure it as a Windows service.
- Enter MT5 credentials directly into the secured host setup; do not send them through chat.
- Confirm the terminal is connected to `PUPrime-Demo` and the account is a demo account.

### Phase 3 — read-only verification
- Verify account login, balance/equity, open positions and live XAUUSD bid/ask from the broker terminal.
- Show heartbeat age and terminal status in the dashboard.
- Reconcile broker positions with Pip Dominion's own trade records.
- Keep all order controls disabled.

### Phase 4 — controlled demo execution
- Add a separately authenticated command channel with unique command IDs, expiry, duplicate protection and strict server-side risk checks.
- Test one small demo order, stop-loss/take-profit placement, modification and closure.
- Verify that the broker's resulting position and execution price are reflected in the dashboard.
- Only after these tests pass may demo trading controls be unlocked.

### Phase 5 — live trading
- Not included in this initial build. Requires a separate explicit decision, additional security review and live-risk controls.

## Important constraints

- The current Render backend runs on Linux and cannot host the Windows MT5 terminal itself.
- A browser-only dashboard cannot log into MT5 directly.
- A Windows VPS has a recurring cost. No VPS has been purchased or configured yet.
- PU Prime demo account creation is confirmed by the user, but bridge connectivity and trading execution are not yet verified.
- SiftingIO is a separate confluence data source, not an execution-price source. Broker bid/ask from MT5 remains the execution truth. If SiftingIO is unavailable or stale, new entries that require SiftingIO confirmation must pause; never substitute Twelve Data.

## Current status

**Bridge: NOT CONNECTED.** This document is an implementation plan, not a deployed bridge. Dashboard execution controls must remain locked until the full verification process is complete.
