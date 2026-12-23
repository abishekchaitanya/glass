# Glass Shield — Physical-Token UPI Payment Attribution

> **"UPI Soundboxes announce that money arrived. Glass Shield proves which customer paid—blocking fake screenshots, reused UTRs, and short-pays in real time without slowing down the counter."**

## Problem Solved
**FinTech F-I: The Screenshot Customer** — In high-rush counters (tea stalls, college canteens, bakeries, pharmacies), merchants rely on UPI soundboxes or quick glances at customer phone screens. Fraudsters exploit this with fake screenshot apps, replayed UTRs from earlier payments, and short-pays. Glass Shield binds each physical serving token (Cup / Tray / Token / Slip 1–6) to a live bank-feed order without requiring customer logins or slowing down counter throughput.

## Architecture & Key Capabilities
- **11 Deterministic Matching Rules (`matching.py`):** Pure Python, zero-AI-hallucination state machine handling exact-amount auto-matching, Stall QR fallback with `-60s` grace, UTR replay rejection (`ALREADY_USED` / `OTHER_ORDER`), short-pay protection (`WRONG_AMOUNT`), strict expiry boundaries, one-active-order-per-token enforcement, and outage recovery.
- **FastAPI + SQLite WAL + SSE (`app.py`):** Real-time Server-Sent Events push to the counter UI, atomic SQLite transactions, and automatic LAN IP detection (`/network-info`) for zero-friction phone QR scanning over Wi-Fi/hotspot.
- **Live Fraud Shield & HMAC Security:** Tracks `Scams Blocked`, `Money Protected (₹)`, and `HMAC-SHA256` webhook integrity (`X-Feed-Signature`), immediately flagging fake claims (`flagged=true`) and rejecting tampered webhooks with HTTP `403`.
- **4 Business Verticals:** Instant switching between **Chai Stall** (`Cup`), **College Canteen** (`Tray`), **Bakery** (`Token`), and **Pharmacy** (`Slip`).
- **Outage-Safe Mode:** When the bank feed goes down, timers pause and the UI switches to grey outage mode—eliminating false accusations while queuing incoming credits for automatic recovery when the feed returns.
- **Day-End Reconciliation:** Live forensic audit tables (`/audit`) and 1-click CSV export (`/export.csv`).
- **Verified Test Suite:** **23 passing pytest tests** across `test_matching.py` (13 unit & API tests) and `test_e2e.py` (10 end-to-end demo checklist tests).

## Quick Start
1. Double-click **`START_DEMO.bat`** (or run manually):
   ```powershell
   .\.venv\Scripts\uvicorn.exe app:app --host 0.0.0.0 --port 8000 --timeout-graceful-shutdown 1
   ```
2. Open **`http://localhost:8000/demo.html`** for the 3-surface Mission Control Cockpit (Counter + Phone Simulator + Cheat Arena & Token QRs).
3. Click **📱 Judge Phone QR** in the header to scan and join from any phone on the same Wi-Fi/hotspot.

## Honest Limit
Customers can still walk away before the 5-minute payment window expires; takeaway orders should wait for the green **RECEIVED** confirmation on the counter before handing over goods.
