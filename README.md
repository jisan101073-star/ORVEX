# ORVEX — Bot Hosting Platform

**Current release: v0.1.0 (foundation)**

ORVEX is a new project. This source does not reuse the paused ALIEN website-hosting code.

## What is included now

- Responsive ORVEX dashboard with dark/light theme and mobile layout.
- Supabase email/password login integration (requires your own project settings).
- FastAPI backend with a health endpoint.
- Per-account bot project listing and deletion.
- ZIP upload with size, path, symlink, nested-file, compression-ratio, and Python-entrypoint validation.
- Uploaded ZIPs are stored without extraction or execution.
- Clear runtime status: bot execution is not enabled in this foundation release.

## Important runtime boundary

This release intentionally does **not** run uploaded Python code. A bot-hosting service executes code supplied by users, so the next phase must add a separately isolated container runtime, resource quotas, network restrictions, log streaming, and secret handling. Do not connect the Docker socket to the public API or run uploaded code directly inside the API process.

## Project structure

```text
ORVEX/
  frontend/
    index.html
    styles.css
    app.js
    config.js
  backend/
    app/
      auth.py
      config.py
      firebase_db.py
      main.py
      models.py
    requirements.txt
    Dockerfile
    .env.example
```

## Services used in the planned deployment

- **Cloudflare Pages:** static frontend.
- **Supabase Auth:** email/password accounts.
- **Firebase Realtime Database:** stores ORVEX metadata under the isolated `/ORVEX/` root.
- **Python API service:** ORVEX control-plane API.
- **Dedicated container host:** isolated bot runtime, added in a later phase.

Cloudflare Pages can host the dashboard, but it cannot keep arbitrary Python Telegram bots running as long-lived processes. A separate server/container host is required for that feature. A free tier should not be assumed to provide reliable 24/7 bot execution.

## Setup — backend

1. Install Python 3.11 or newer on a development machine/server.
2. Open the `backend` folder and install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env` and fill in your Supabase project URL and public anon/publishable key.
4. Set `ALLOWED_ORIGINS` to the exact deployed frontend URL. Do not use `*` in production.
5. Start the API:

   ```bash
   uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```

6. Check `https://YOUR-API-DOMAIN/api/health`.

Set `FIREBASE_DATABASE_URL` and `FIREBASE_SERVICE_ACCOUNT_JSON` on the backend. ORVEX reads and writes only under `/ORVEX/` in the shared Firebase Realtime Database. Keep service-account credentials out of the frontend. Supabase Auth and private Supabase Storage remain separate services.

## Setup — frontend

1. Create a Supabase project and enable Email authentication.
2. In Supabase Authentication settings, configure the site URL and allowed redirect URLs for your deployed frontend.
3. Edit `frontend/config.js`:

   ```js
   window.ORVEX_CONFIG = {
     SUPABASE_URL: "https://YOUR-PROJECT.supabase.co",
     SUPABASE_ANON_KEY: "YOUR_PUBLIC_ANON_OR_PUBLISHABLE_KEY",
     API_BASE_URL: "https://YOUR-API-DOMAIN"
   };
   ```

4. Deploy the contents of the `frontend` folder to Cloudflare Pages. For a Git-connected Pages project, set the project root to `frontend`, leave the build command blank, and use `.` as the output directory.

Only the public Supabase anon/publishable key belongs in `frontend/config.js`. Never put a service-role key, database password, bot token, or other secret there.

## Upload format

The ZIP must contain one of these files at the archive root: `main.py`, `bot.py`, or `app.py`. It may also contain `requirements.txt`. Do not include `.env` files; secrets should be added through a future protected environment-variable interface.

## Current API routes

- `GET /api/health` — public health check.
- `GET /api/me` — authenticated account details.
- `GET /api/bots` — authenticated user's bot projects.
- `POST /api/bots/upload` — authenticated ZIP upload and validation.
- `DELETE /api/bots/{bot_id}` — delete one of the authenticated user's projects.

Interactive API documentation is available at `/docs` when the backend is running.
