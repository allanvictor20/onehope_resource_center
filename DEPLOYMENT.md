# OneHope Resource Centre — Deployment Guide

## What changed in v4

| Area | What changed |
|---|---|
| Backend structure | `main.py`'s global variables replaced by an `app/` package (settings, routes, services, Drive, database, search, sync). `main.py` and `indexer.py` still work, so Render's start command is unchanged |
| Settings | One `app/config.py`; every existing environment variable keeps its name |
| Database | Alembic migrations run automatically. The first one adopts the tables an existing database already has — nothing is recreated or lost |
| Search | Text is stored as ~300-word passages that remember their pages/slides. With Postgres, search runs inside the database (rarity-weighted keyword search + typo correction), so the server no longer rebuilds an index in memory |
| Search by meaning | Optional (`EMBEDDINGS=local`): a small open model runs inside the app — no API key or card |
| Sync | Optional separate worker on GitHub Actions (`SYNC_MODE=external`). A run where nothing changed in Drive doesn't touch the database |
| Answers | Stream onto the screen as they're written (`/chat/stream`); `/chat` unchanged. Short follow-ups are rewritten into full questions before searching. Sources show page numbers |
| History | Saved on the server per user (follows you between devices), with 👍/👎 feedback. Browser-saved chats are copied over once |
| Sign-in | An expired session shows the sign-in card again and re-sends the question, instead of asking for a page refresh |
| Frontend | OneHope logo throughout; works with old and new backends |
| Quality | GitHub runs the tests on every pull request (SQLite and Postgres, Python 3.12); `scripts/evaluate_search.py` measures search quality |

---

## Upgrading the live site safely

Do these in order and check the site after each. Every step can be undone by reverting
the setting you just changed.

### Step 1 — deploy the new code (no setting changes)
Merge the pull request. Render redeploys. Nothing else needs to change: with the same
settings the app behaves as before (sync inside the server, same search on SQLite).

Check: the site answers questions; answers now appear word by word.

### Step 2 — connect Postgres
1. Create a free project at [neon.com](https://neon.com) and copy its connection string.
2. On Render → your service → **Environment**, add `DATABASE_URL` with that string. Render redeploys.
3. The first start creates the tables and the server re-reads Drive once into Postgres
   (a few minutes). After that, restarts take seconds.

Check: signed in as an admin, open `https://<your-app>.onrender.com/index-status` —
`"storage": "postgres"`, `"search": "postgres"`, and `files_in_library` matches Drive.

### Step 3 — move the sync to GitHub (recommended)
1. GitHub → repository → **Settings → Secrets and variables → Actions**.
2. **Secrets** tab → New repository secret, for each of: `DATABASE_URL`,
   `GOOGLE_SERVICE_ACCOUNT_JSON`, `DRIVE_FOLDER_ID` (and `SHEET_CSV_URL` if you use it).
   Use exactly the values Render has.
3. **Variables** tab → New repository variable: `SYNC_MODE` = `external`.
4. **Actions** tab → **Sync Google Drive** → **Run workflow**. Wait for a green tick and
   read the log: it ends with a summary of files.
5. On Render, set `SYNC_MODE` = `external`.

Check: add a test file to the Drive folder; within ~15 minutes it is answerable.

*Recommended — new files within minutes (GitHub often delays its schedule):* GitHub → your profile → **Settings →
Developer settings → Fine-grained tokens** → Generate. Repository access: only this
repository. Permissions: **Actions: Read and write**. On Render set `SYNC_GITHUB_TOKEN` to the
token and `SYNC_GITHUB_REPO` to `allanvictor20/onehope_resource_center`. The server then starts the
sync itself as soon as it sees a Drive change, and the admin "Sync from Drive" button appears.

### Step 4 — search by meaning (optional)
1. GitHub → Actions variables: add `EMBEDDINGS` = `local`. Run the **Sync Google Drive**
   workflow; the first run downloads the model and creates embeddings for every passage.
2. On Render, set `EMBEDDINGS` = `local`.

Check: `/index-status` shows `"meaning_search": true` and `embedded_passages` close to
`total_chunks`; `memory_mb` stays comfortably under 512. If memory is ever too high, set
`EMBEDDINGS=off` on Render — keyword search carries on.

### Step 5 — measure
Fill `onehope-backend/eval/questions.csv` with real staff questions (see
`eval/questions.example.csv`) and run, with `DATABASE_URL` set locally:

```bash
cd onehope-backend
python -m scripts.evaluate_search eval/questions.csv
EMBEDDINGS=local python -m scripts.evaluate_search eval/questions.csv
```

---

## Hosting — Backend on Render (free)

1. Push this folder to a GitHub repo.
2. Go to [render.com](https://render.com) → New → Web Service → connect your repo.
3. Set Root Directory to `onehope-backend`.
4. Build command: `pip install -r requirements.txt`
5. Start command: `uvicorn main:app --host 0.0.0.0 --port $PORT`
6. Add the environment variables listed in the [README](README.md#environment-variables).
7. Deploy. Copy the URL (e.g. `https://onehope-xxx.onrender.com`).
8. At [cron-job.org](https://cron-job.org), create a free job that requests that URL every
   10 minutes, so Render's free tier doesn't put the server to sleep. (The health check it
   calls never touches the database, so this doesn't use up Neon's free allowance.)

## Hosting — Frontend

The frontend is three static files plus the logo (`onehope-frontend/`). Any static host
works (Netlify, GitHub Pages, Render static sites…).

1. In `onehope-frontend/app.js`, set `BACKEND_URL` to your Render URL.
2. Upload the `onehope-frontend` folder to your host.
3. Add the site's address to `ALLOWED_ORIGINS` on Render.

---

## Setting Up Google Sign-In

1. Go to [Google Cloud Console](https://console.cloud.google.com).
2. Create a project (or use your existing one).
3. APIs & Services → Credentials → Create Credentials → OAuth 2.0 Client ID.
4. Application type: **Web application**.
5. Authorised JavaScript origins:
   - `http://localhost` (for local dev)
   - your deployed frontend's address
6. Copy the Client ID.
7. In `onehope-frontend/index.html`: put it in the `google-signin-client_id` meta tag.
8. In `onehope-frontend/app.js`: put it in the `GOOGLE_CLIENT_ID` constant.
9. In Render: set `GOOGLE_CLIENT_ID` to the same value.
10. Optionally set `ALLOWED_DOMAIN=onehope.net` to restrict sign-in to your organisation.

> 💡 For local development without sign-in, leave `GOOGLE_CLIENT_ID` blank in the frontend and set `AUTH_DISABLED=true` in the backend `.env`. A blank `GOOGLE_CLIENT_ID` on its own does not disable auth — the server refuses requests instead, so a missing setting in production can't open the API to the public.

---

## Keeping documents up to date

| Method | How |
|---|---|
| Automatic (normal) | Add, edit or delete files in the Drive folder — synced every 10 minutes (inline) or 15 minutes (external) |
| UI button (admins only) | Click **Sync from Drive** in the sidebar |
| GitHub | Actions tab → **Sync Google Drive** → Run workflow (tick "re-read every file" for a full sync) |
| Command line | `cd onehope-backend && python -m app.sync` (`--full` re-reads every file) |

Check progress: `GET /index-status` → `in_progress`, `files_by_status`, `last_sync`
