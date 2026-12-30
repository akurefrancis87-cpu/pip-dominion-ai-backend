# Pip Dominion AI — MT5 desktop connector

This folder contains the **read-only MQL5 Expert Advisor** used to report the user's PU Prime demo account to the Pip Dominion AI dashboard.

## Current capability and safety

- Sends account login identifier, server, balance, equity, margin and leverage.
- Sends the broker's live XAUUSD bid/ask quote and open XAUUSD positions.
- Posts snapshots every 5 seconds to the Pip Dominion backend over HTTPS.
- Accepts only the exact `PUPrime-Demo` server and a demo account.
- Rejects non-XAUUSD positions and more than five open positions.
- Contains **no order submission, modification or close functions**. Automated trading remains disabled.
- Dashboard API access is restricted to the email configured in backend environment variable `MT5_OWNER_EMAIL`.
- The connector token is checked by the backend and must never be committed to GitHub or shared in chat.

This is a single-owner demo integration scaffold. It is not a production multi-customer execution system and has not yet been compiled or tested against the user's installed PU Prime terminal. Do not enable automated trading on the basis of this connector.

## One-time setup

1. Open the official PU Prime MT5 desktop application and sign in to the `PUPrime-Demo` account.
2. In MT5, open **File → Open Data Folder**.
3. Open `MQL5\Experts` inside that folder.
4. Copy `PipDominionConnector.mq5` there.
5. Open MetaEditor from MT5, open the copied file, and compile it. The file should appear under Expert Advisors.
6. In MT5, open **Tools → Options → Expert Advisors** and allow WebRequest for:
   `https://pip-dominion-ai-backend.onrender.com`
7. Attach the connector to an XAUUSD chart. Enable Algo Trading only if required for the EA to run; this connector has no trade execution code.
8. In the EA input settings, enter the private token configured in Render. Do not send that token to ChatGPT or commit it to GitHub.

After the one-time setup, keep the desktop terminal running and connected. The user can monitor account data from Pip Dominion AI and independently view trades on the PU Prime phone app.

## Required Render environment variables

Configure these privately in the Render backend service:

- `MT5_AGENT_TOKEN`: a long random secret. Use the exact same value in the EA input `InpAgentToken`.
- `MT5_OWNER_EMAIL`: the email address used to sign in to the Pip Dominion AI dashboard.

The old `MT5_BRIDGE_URL` and `MT5_BRIDGE_API_KEY` Python-agent variables are not used by this MQL5 connector path.

## Verification sequence

1. Backend deploys with the two environment variables.
2. EA compiles without errors.
3. MT5 accepts the backend URL in its WebRequest allow-list.
4. EA logs a successful HTTP 200 snapshot delivery.
5. Pip Dominion dashboard reports a connected demo terminal and shows the account balance, equity, broker XAUUSD bid/ask and open positions.
6. Compare the figures with the PU Prime account. Keep all trading controls locked.

A successful source commit is not proof of a live connection. Verify each stage before considering the integration operational.
