# OneHope Resource Centre

AI-powered resource assistant for OneHope Uganda. Staff ask questions in a chat; the
assistant answers from the documents in the OneHope Google Drive folder and links to them.

Built with FastAPI (Python), Google Drive, Postgres, and AI models hosted by Groq (GPT-OSS 120B by default).

**Adding a resource = putting the file in the OneHope Drive folder.** Within about ten
to fifteen minutes the assistant can answer questions from it. Edits and deletions are
picked up the same way. Nobody runs an indexer or commits anything.

---

## How it works

```
Google Drive folder ──► Drive sync ──► Postgres (Neon) ◄── Web API (Render) ◄── Chat page
   (+ subfolders)      new/changed     documents, passages,     │   ▲
                       files only      embeddings, chats        ▼   │
                                                              Groq AI models
```

1. **Sync** lists the Drive folder, downloads only new or changed files, extracts their
   text page by page (or slide by slide) and stores it, cut into ~300-word **passages**
   that remember which pages they came from. Deleted files are removed. Videos, audio
   and images are stored by title so they can still be found.
2. **Search** finds the passages that best match a question:
   - **keyword search** inside Postgres, where rare words ("Spark") count for more than
     common ones ("training"), and title words count for more than body words;
   - **typo correction** ("sparck" → "spark");
   - optionally **search by meaning** (`EMBEDDINGS=local`), which finds passages that
     say the same thing in different words ("disciple teenagers" → "youth mentorship");
   - a **catalogue** of every file by title, so "what films do we have in Luganda?" lists
     the films even though no text mentions them.
3. **Answering**: the best passages go to the AI model with strict rules to answer only
   from them and cite the documents. The answer streams onto the screen as it is written,
   with the source documents (and their page numbers) as buttons underneath.
4. **History and feedback**: conversations are saved on the server (so they follow you
   between devices) and every answer has 👍 / 👎 buttons, so you can see what works.

Who runs the sync is a setting (`SYNC_MODE`):

| `SYNC_MODE` | Who syncs Drive | When to use |
|---|---|---|
| `inline` (default) | The web server itself, every `SYNC_INTERVAL_MINUTES` | Simple; works with or without Postgres |
| `external` | A scheduled GitHub Actions workflow (`.github/workflows/sync.yml`) | Recommended once Postgres is set up: reading big PDFs never competes with people asking questions for the server's 512 MB of memory |

With SQLite (no `DATABASE_URL`) search runs in memory, exactly as before; with Postgres it
runs inside the database, so the web server is ready seconds after a restart.

---

## Code map

```
onehope-backend/
  main.py                 entry point for Render (uvicorn main:app) — imports app/main.py
  app/
    main.py               builds the app; start-up schedules the sync (inline mode)
    config.py             every setting, read from environment variables
    services.py           everything one running server needs, built once at start-up
    chat.py               question → search → sources → messages for the model
    library.py            search + catalogue, reloaded after each sync
    api/                  the HTTP endpoints (status, chat, conversations)
    llm/                  the prompt, Groq calls with model fallback, the stream parser
    search/               in-memory index (SQLite), Postgres search, embeddings, ranking
    drive/                Drive listing and sync, text extraction, the resource sheet
    db/                   tables, migrations runner, document store, saved chats
    sync/                 inline runner, the external worker (python -m app.sync)
  migrations/versions/    database changes, applied automatically
  scripts/evaluate_search.py   measures search quality on your own questions
  tests/                  pytest — no keys or network needed
onehope-frontend/         the chat page (plain HTML, CSS and JavaScript)
.github/workflows/        tests on every pull request; the scheduled Drive sync
```

---

## One-time setup

### 1. Share the Drive folder with the service account
Open `GOOGLE_SERVICE_ACCOUNT_JSON` and copy the `client_email`
(…@….iam.gserviceaccount.com). In Google Drive, **Share** the resources folder with that
address as **Viewer**. Everything inside it — including subfolders — is then included.

### 2. Copy the folder ID
Open the folder in the browser. The ID is the last part of the URL:
`https://drive.google.com/drive/folders/`**`1AbCdEfGhIjK…`** → set `DRIVE_FOLDER_ID` to it.

### 3. Create a free Postgres database
**[Neon](https://neon.com)** (recommended): sign up → create a project → copy the
connection string (`postgresql://…neon.tech/neondb?sslmode=require`) → set it as
`DATABASE_URL`. The app creates and upgrades its tables itself.

> Neon's free plan includes a monthly allowance of database "awake time" (it sleeps after
> 5 idle minutes). The app is careful not to wake it needlessly: the public health check
> never touches the database, and a sync where nothing changed in Drive doesn't connect
> to it at all. If the allowance ran out, Neon would pause the database until the next
> month — check the usage page in Neon's dashboard occasionally.

Without `DATABASE_URL` the app uses a local SQLite file. That's fine on your laptop,
but on Render's free tier the disk is wiped on every restart, so all documents would be
re-read from Drive each time.

### 4. Keep the server awake (Render free tier)
Render's free tier puts the server to sleep after 15 minutes without visitors. Create a
free job at **[cron-job.org](https://cron-job.org)** that requests
`https://<your-app>.onrender.com/` every 10 minutes. (With `SYNC_MODE=external` this is
optional — the sync no longer depends on the server being awake — but it avoids a slow
first answer after the server has slept.)

### 5. Set the environment variables on Render
See the table below, then deploy. With `SYNC_MODE=inline` the first sync starts
immediately; documents become searchable in batches as they're read.

---

## Switching on the newer features

Each one is off (or harmless) until you set it, so do them one at a time and check the
site after each. [DEPLOYMENT.md](DEPLOYMENT.md) has the step-by-step version.

**A. Postgres** — set `DATABASE_URL` (step 3). After the next deploy the server logs
`Document store: Postgres` and `/index-status` shows `"search": "postgres"`.

**B. The separate sync worker** — in GitHub → **Settings → Secrets and variables →
Actions**:
- add **secrets** `DATABASE_URL`, `GOOGLE_SERVICE_ACCOUNT_JSON`, `DRIVE_FOLDER_ID`
  (and `SHEET_CSV_URL` if you use it) — the same values Render has;
- add the **variable** `SYNC_MODE` = `external`.

Run the **Sync Google Drive** workflow once by hand (Actions tab → Run workflow) and
check it succeeds. Then set `SYNC_MODE=external` on Render too. The workflow runs every
15 minutes; runs where nothing changed finish in seconds without touching the database.

**Website information:** documents in the Drive folder **Website Information** (one per official
website) are looked at first for things that change: figures, leaders, countries, contacts. Correct them
in Drive like any file. To refresh them all, run the **Read websites** workflow and replace the documents
with the ones it makes. The websites it reads are listed in `onehope-backend/websites.txt`.

**Recommended — pick up new files within minutes:** GitHub often delays or skips scheduled
runs, so let the server start the sync itself. Create a GitHub fine-grained token for this
repository with **Actions: Read and write**, and set `SYNC_GITHUB_TOKEN` and `SYNC_GITHUB_REPO`
(`allanvictor20/onehope_resource_center`) on Render. Then, whenever someone opens the app or asks
a question, the server lists the Drive folder (at most every 2 minutes, `DRIVE_WATCH_SECONDS`),
compares it with the files it already has in memory — no database involved — and starts the sync
as soon as a file was added, edited, renamed or removed. The admin **Sync from Drive** button
appears too.

**C. Search by meaning** — needs A. Set the GitHub **variable** `EMBEDDINGS` = `local`
and run the workflow once (the first run downloads the ~70 MB model and creates an
embedding for every passage — a few minutes). Then set `EMBEDDINGS=local` on Render.
`/index-status` should show `"meaning_search": true`. The model runs inside the app: no
API key, no account, no card. It adds roughly 150 MB of memory on Render, which fits
because the in-memory search index is gone once Postgres is in use — check `memory_mb`
in `/index-status` after switching it on.

**D. Measure search quality** — `onehope-backend/eval/questions.csv` lists staff
questions and part of the file name each should find (`note` column: anything you like).
Add real questions over time — 30–50 gives a reliable score. Then in GitHub go to
**Actions → Evaluate search → Run workflow**: it scores every question with keyword
search only and with search by meaning, side by side, and lists questions whose expected
file doesn't exist in the library. (The repository is public, so the log is too.) To run
it privately instead: `python -m scripts.evaluate_search eval/questions.csv --compare`
with `DATABASE_URL` and `EMBEDDINGS=local` set.

**Saved conversations and feedback** are on by default (`STORE_CONVERSATIONS=true`).
Chats a person already had in their browser are copied to the server the first time they
sign in. Let staff know that questions are stored so answers can be improved; set
`STORE_CONVERSATIONS=false` to keep history in each browser only, as before.

---

## Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `GROQ_API_KEY` | ✅ | Groq API key |
| `DRIVE_FOLDER_ID` | ✅ | The Drive folder holding the resources (shared with the service account) |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | ✅ | Service-account key, as one line of JSON |
| `DATABASE_URL` | ✅ in production | Postgres connection string (Neon / Supabase) |
| `GOOGLE_CLIENT_ID` | ✅ in production | OAuth client ID for Google Sign-In. If missing, the API refuses requests |
| `ADMIN_EMAILS` | recommended | Comma-separated emails that see the **Sync from Drive** button |
| `ALLOWED_ORIGINS` | recommended | Comma-separated frontend URLs allowed by CORS (cross-origin resource sharing) |
| `ALLOWED_DOMAIN` | optional | Only allow accounts from this domain, e.g. `onehope.net` |
| `SYNC_MODE` | optional | `inline` (default) or `external` — see above |
| `EMBEDDINGS` | optional | `off` (default) or `local` — search by meaning (needs Postgres) |
| `STORE_CONVERSATIONS` | optional | `true` (default) saves chats and feedback on the server |
| `RERANK_MODEL` | optional | A Groq model, e.g. `openai/gpt-oss-20b`, that re-orders search results by how well they answer the question. Empty = off. Uses one extra Groq request per question; if Groq is busy the ordinary order is kept |
| `SYNC_GITHUB_TOKEN`, `SYNC_GITHUB_REPO` | recommended with `SYNC_MODE=external` | Let the server start the GitHub sync as soon as Drive changes, and enable the admin sync button |
| `DRIVE_WATCH_SECONDS` | optional | How often (at most) the server lists Drive while the app is in use (default `120`; `0` = off) |
| `SHEET_CSV_URL` | optional | Resource sheet CSV, for extra search details (or as the file list if `DRIVE_FOLDER_ID` is unset) |
| `SYNC_INTERVAL_MINUTES` | optional | How often the server checks Drive in inline mode (default 10) |
| `MAX_FILE_MB` | optional | Skip files larger than this (default 60) |
| `RATE_LIMIT_PER_MINUTE` | optional | Messages per user per minute (default 10, `0` disables) |
| `GROQ_MODELS` | optional | Comma-separated model fallback order |
| `QUERY_REWRITE_MODEL` | optional | Small model that turns short follow-ups into full questions (default `openai/gpt-oss-20b`; empty turns it off) |
| `AUTH_DISABLED` | local dev only | `true` skips sign-in entirely |

---

## Local development

```bash
cd onehope-backend
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env              # fill in the values; AUTH_DISABLED=true locally
uvicorn main:app --reload         # http://localhost:8000 — syncs on startup
pytest                            # tests: no keys or network needed
```

To also run the tests against Postgres (as GitHub does), point `TEST_DATABASE_URL` at an
empty database you don't mind being wiped:
`TEST_DATABASE_URL=postgresql://user:pass@localhost/onehope_test pytest`.

`python -m app.sync` runs a single sync from the command line (add `--full` to re-read
every file). `python indexer.py` still works and does the same.

**To get `GOOGLE_SERVICE_ACCOUNT_JSON` as one line:**
```bash
python3 -c "import json; print(json.dumps(json.load(open('service_account.json'))))"
```

---

## What gets read

| Type | Result |
|---|---|
| PDF, .docx, .pptx, .xlsx, Google Docs / Slides / Sheets | Full text searchable; PDF pages and slides are numbered in the source links |
| Video, audio, images | Found by title and folder. Questions naming a type ("what movies do we have?", "films in Luganda", "any trailers?") get the complete list of that type, each as a link |
| `.DS_Store`, `Thumbs.db`, `._` copies | Ignored |
| Scanned PDFs (no text layer) | Found by title only |
| Old .doc / .ppt, other formats | Found by title only |
| Files over `MAX_FILE_MB` | Found by title only |
| A file that made the server run out of memory | Skipped after the restart, found by title only, retried when edited |

Files that fail to read are retried every 6 hours, and immediately when they're edited.

---

## API endpoints

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/` | public | Health check (also the keep-awake URL); never touches the database |
| GET | `/me` | signed in | Email, whether they are an admin, whether history is kept on the server |
| GET | `/index-status` | signed in | Library size, files by status, search mode, last sync, feedback counts |
| POST | `/chat` | signed in | The whole answer as one JSON object |
| POST | `/chat/stream` | signed in | The same answer as Server-Sent Events (text arriving piece by piece) |
| GET | `/conversations` | signed in | Your saved conversations |
| GET / DELETE | `/conversations/{id}` | signed in | One conversation's messages / delete it |
| POST | `/conversations/import` | signed in | Copy chats saved in the browser to the server |
| POST | `/messages/{id}/feedback` | signed in | `{"rating": 1}` helpful, `{"rating": -1}` not helpful |
| POST | `/reindex` | admin | Sync with Drive now; `?full=true` re-reads every file |

### POST /chat

Request (`conversation_id` is optional: leave it out and nothing is saved; `"new"`
starts a saved conversation; an id continues one, using the server's copy of it):
```json
{
  "message": "Where can I find the Africa Manual?",
  "conversation_history": [
    {"role": "user", "content": "Hello"},
    {"role": "model", "content": "Hi! How can I help?"}
  ],
  "conversation_id": "new"
}
```

Response:
```json
{
  "answer": "The OneHope Africa Manual v2.1 covers...",
  "sources": [{"file_name": "OneHope Africa Manual v2.1.pdf", "drive_url": "https://drive.google.com/...",
               "folder": "Manuals", "location": "Pages 12–13"}],
  "suggestions": ["...", "...", "..."],
  "needs_clarification": false,
  "conversation_id": "3f0c…",
  "message_id": 42
}
```

### POST /chat/stream

Same request. The response is a stream of events:
`meta` (`{"sources": [...]}`), then several `delta` (`{"text": "…"}`), then `done` (the
same fields as `/chat`) — or `error` (`{"detail": "…"}`) if something went wrong.

---

## Troubleshooting

Check `GET /index-status` (signed in) — `last_sync.error` says what went wrong.

**"The Drive listing came back empty"** → the folder isn't shared with the service account, or `DRIVE_FOLDER_ID` is wrong. Nothing is deleted when this happens.

**"Not configured: GOOGLE_SERVICE_ACCOUNT_JSON…"** → set the service-account key on the server (and as a GitHub secret if `SYNC_MODE=external`).

**A new file isn't showing up** → wait for the next sync (or click **Sync from Drive** as an admin), then check `files_by_status`: it may be a scanned PDF (`empty`) or too large (`too_large`). With `SYNC_MODE=external`, check the latest run in GitHub's Actions tab.

**The scheduled sync stopped** → GitHub pauses scheduled workflows in public repositories after 60 days without a commit. It emails you; re-enable the workflow in the Actions tab.

**Render emails "exceeded its memory limit"** → the free server has 512 MB. Check `memory_mb` in `/index-status`. Moving the sync to GitHub (`SYNC_MODE=external`) removes the biggest memory user from the server.

**`"meaning_search": false` although `EMBEDDINGS=local`** → it needs Postgres with the pgvector extension (Neon has it); the server log says why it couldn't start.

**`Sign-in is not configured on the server` (503)** → set `GOOGLE_CLIENT_ID` (or `AUTH_DISABLED=true` locally).

**`The AI service is busy`** → every Groq model failed; check the server logs and your Groq quota.
