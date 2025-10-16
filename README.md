# flowalgo-realtime-test

This project captures realtime option flow from CheddarFlow, fetches qualifying details via API/UI, scores flows, filters high-quality signals, persists results (SQLite by default, optional PostgreSQL), and sends selected signals to a Discord channel. It also includes a minimal FastAPI dashboard for basic stats.

Quick start (local)

1) Create and activate a virtual environment
   python3 -m venv .venv
   source .venv/bin/activate

2) Install dependencies
   pip install -r requirements.txt

3) Copy env example and edit as needed
   cp .env.example .env
   # Fill in CHEDDAR_EMAIL/CHEDDAR_PASS, Discord webhook, etc.

4) Run
   python src/main.py

5) Start the details pipeline (watch + worker)
   python src/pipeline_watch_details.py

6) Run dashboard
   uvicorn src.dashboard:app --host 0.0.0.0 --port 8000

Docker (realtime pipeline with Google Chrome headless)

1) Build and start runtime services
   docker compose -f docker-compose.runtime.yml build
   docker compose -f docker-compose.runtime.yml up -d

2) Observe logs and files
   docker compose -f docker-compose.runtime.yml logs -f --tail=100
   tail -F -n 5 logs/flow.cheddar.realtime.jsonl
   tail -F -n 5 logs/score.cheddar.realtime.all.jsonl

Environment variables (see .env.example for full list)
- CHEDDAR_EMAIL/CHEDDAR_PASS: Login for CheddarFlow
- OUT_WEBHOOK_DISCORD or CHEDDAR_OUT_WEBHOOK_DISCORD: Discord webhook URL for notifications
- SCORE_FILTER_FILE: Path to score filter JSON
- POOL_DB: SQLite db path (default ./logs/pool.db)
- PG_ENABLE=1 with PG_DSN or PG_HOST/PG_DB/PG_USER/PG_PASS: enable PostgreSQL persistence

License
This sample is provided as-is, for educational/testing purposes.
