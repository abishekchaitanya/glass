# Glass Shield — Physical-Token UPI Payment Attribution

> **"UPI Soundboxes announce that money arrived. Glass Shield proves which customer paid—blocking fake screenshots, reused UTRs, and short-pays in real time without slowing down the counter."**

## Problem Solved
**FinTech F-I: The Screenshot Customer** — High-rush counters (tea stalls, college canteens, bakeries, pharmacies) rely on UPI soundboxes or quick glances at customer phone screens. Fraudsters exploit this with fake screenshot apps, replayed UTRs from earlier payments, and short-pays. Glass Shield binds each physical serving token (`1–6`) to a live bank-feed order without requiring customer logins or slowing down counter throughput.

## Architecture & Key Capabilities
- **11 Deterministic Matching Rules (`matching.py`):** Pure Python, zero-AI-hallucination state machine handling exact-amount auto-matching, Stall QR fallback with `-60s` grace, UTR replay rejection (`ALREADY_USED` / `OTHER_ORDER`), short-pay protection (`WRONG_AMOUNT`), strict expiry boundaries, one-active-order-per-token enforcement, and outage recovery.
- **FastAPI + SQLite WAL + SSE (`app.py`):** Real-time Server-Sent Events push to the counter UI, atomic SQLite transactions, and offline-proof multi-adapter LAN IP detection (`/network-info`) prioritizing Windows Mobile Hotspot (`192.168.137.*`).
- **UPI App Redirection & Razorpay Checkout (`payer.html`):** Dynamic NPCI `upi://` deep links (`tez://` for Google Pay, `phonepe://` for PhonePe, `upi://` for Paytm) with gateway handoff inspection, an offline Razorpay-style Checkout modal, auto-live idle polling (`/cup/{cup}`), and a Fake Screenshot attack simulator.
- **Warm Espresso & Cream "Selvam's Tea Stall" UI:** 100% offline editorial POS aesthetic across `overview.html`, `counter.html`, `payer.html`, `arena.html`, and `demo.html` — featuring 1-tap vertical menu chips, a Dark Espresso **UPI Soundbox** bar with voice/chime alerts, and mobile touch polish.
- **Live Fraud Shield & HMAC Security:** Tracks `Verified Revenue`, `Scams Blocked / Flagged`, `Money Protected (₹)`, and `HMAC-SHA256` webhook integrity (`X-Feed-Signature`), immediately flagging fake claims (`flagged=true`) and rejecting tampered webhooks with HTTP `403`.
- **4 Business Verticals & Day-End CSV:** Instant switching between **Chai Stall** (`Cup`), **College Canteen** (`Tray`), **Bakery** (`Token`), and **Pharmacy** (`Slip`), plus grey outage-safe mode, forensic `/audit` tables, and `/export.csv`.
- **Verified Test Suite:** **23 passing pytest tests** across `test_matching.py` (13 unit & API tests) and `test_e2e.py` (10 end-to-end demo checklist tests).

## Laptop + Mobile Setup
1. *(First time on Windows for phone access)* Double-click **`ALLOW_PHONE_ACCESS.bat`** and click **Yes** to open TCP port `8000` in Windows Firewall.
2. Double-click **`START_DEMO.bat`** — prints your LAN phone URLs in the terminal, starts the server on `0.0.0.0:8000`, and opens **`http://localhost:8000/demo.html`** (the 3-screen Mission Control Cockpit).
3. Click **📱 Judge Phone QR** in the header (switch adapter IP if needed) and scan from any phone on the same Wi-Fi or mobile hotspot.
   - Editorial Landing Page: `http://localhost:8000/overview.html`
   - Counter Display: `http://localhost:8000/counter.html`
   - Cheat Arena & Token QRs: `http://localhost:8000/arena.html`

## Honest Limit
Customers can still walk away before the 5-minute payment window expires; takeaway orders should wait for the green **VERIFIED & PAID** confirmation on the counter before handing over goods.
