# v10 freeze record

The official Aether Quant record runs the code in this folder, unchanged, from its first run until the end of the test (planned: 6 months).

- Profile: `AQ_PROFILE=v10`, set in `.github/workflows/v10.yml`. Engines: CORE and COMMODITIES only. Capital caps and risk per trade are the v9 defaults.
- Why these two: they were the only engines profitable in both backtests (5 years without news, 1 year with news), December 2026.
- Frozen on: 2026-12-17.

SHA-256 of the frozen files:

- bot.py: 67770e91d3d4e69929c7f4a98e0c1fd30dc28626324864ad754e24830fcbe4cb
- requirements-bot.txt: 1fa2364afe26080d47565515a5b2a067a5e6f4c3401175974a1a73694b003411

The test `tests/test_v10.py` checks these values on every change to the repository. If a file here is edited, that test fails until this record is updated, and that update is a visible commit. A change during the test is allowed only to fix a bug that stops the bot from running or makes it break its own rules; each one is listed below with its date and reason.

## Changes during the test

| Date | File | Reason |
| --- | --- | --- |
| 2026-12-20 | bot.py (old SHA-256 283d6009f0240164b8faa71fbe1abc4da1b5cd59cbb46ed6d2a166f7ff8cfecb) | Google Sheets answered "503 The service is currently unavailable" on 20 December (v9 at 19:06 and v10 at 22:36 Budapest time), and the run stopped. The setup now retries a temporary Google outage (HTTP 429/5xx or a network drop) twice, after 20 and 60 seconds. Trading rules, engines, caps and risk are unchanged. Made before v10's first trading session (Monday 21 December). |
