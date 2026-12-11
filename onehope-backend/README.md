# OneHope Resource Centre — backend

Setup, settings and the API are described in the [main README](../README.md). This page is
a guide to the code, in the order a question travels through it.

## A question, step by step

1. **`app/api/chat.py`** receives `POST /chat` or `POST /chat/stream`. The checks in
   `app/api/deps.py` run first: Google sign-in, the allowed domain, the rate limit.
2. **`app/chat.py`** prepares the turn:
   - short follow-ups ("tell me more") are rewritten into full questions by a small model
     (`app/llm/groq.py → rewrite`), falling back to joining them with the previous question;
   - **`app/library.py`** searches the passages and the catalogue;
   - the source links are chosen and the messages for the model are built
     (`app/llm/prompt.py`).
3. **`app/llm/groq.py`** calls Groq, trying each model in `GROQ_MODELS` in turn.
   For streaming, **`app/llm/streaming.py`** decides which text can be shown as it arrives
   (the follow-up suggestions after the `FOLLOW-UPS:` marker never are).
4. If the client asked for it, the question and answer are saved by **`app/db/chats.py`**.

## Search

| File | What it does |
|---|---|
| `app/search/index.py` | In-memory TF-IDF (term frequency–inverse document frequency) search, used with SQLite. Also the typo corrector |
| `app/search/postgres.py` | The same job inside Postgres: full-text search with rarity weighting |
| `app/search/embeddings.py` | The local embedding model (search by meaning) |
| `app/search/vectors.py` | Stores embeddings in Postgres (pgvector) and finds the closest |
| `app/search/ranking.py` | Rules every search shares (no duplicate passages, no two formats of one lesson, at most two passages per document) and reciprocal rank fusion, which merges keyword and meaning results |
| `app/search/catalog.py` | Title search over every file, including videos and images |
| `app/search/context.py` | Packs passages into the text the model is given |

## Sync

| File | What it does |
|---|---|
| `app/drive/sync.py` | Lists Drive, compares with the store, reads only what changed |
| `app/drive/reader.py` | Downloads a file and extracts its text, page by page / slide by slide |
| `app/drive/sheet.py` | Reads the optional resource sheet |
| `app/sync/steps.py` | After a sync: passages for old documents, vocabulary, embeddings, version bump |
| `app/sync/runner.py` | Runs syncs inside the web server (`SYNC_MODE=inline`) |
| `app/sync/worker.py` | The separate worker (`python -m app.sync`), run by GitHub Actions |
| `app/sync/dispatch.py` | Lets the admin button start the GitHub workflow |

## Storage

| File | What it does |
|---|---|
| `app/db/schema.py` | The tables |
| `migrations/versions/` | Changes to the tables. Applied automatically by `app/db/migrate.py` whenever the store is opened, so nobody runs anything by hand |
| `app/db/store.py` | Documents, their passages and small sync settings |
| `app/db/chats.py` | Saved conversations and feedback, always limited to their owner |

**Changing the tables:** add a new file in `migrations/versions/` (copy the newest one,
set `down_revision` to its `revision`), describe the change with Alembic's `op.*`
functions, and update `app/db/schema.py` to match. Never edit a migration that has
already run on the live database.

## Tests

```bash
pip install -r requirements-dev.txt
pytest                                                  # SQLite
TEST_DATABASE_URL=postgresql://…/onehope_test pytest    # also Postgres (the database is wiped!)
```

Tests that take the `services` fixture (`tests/conftest.py`) run once per database. The AI
model and Google Drive are replaced by fakes, so no keys or network are needed.
`tests/test_embeddings.py` uses the real embedding model and runs on GitHub, where the
model can be downloaded and Postgres has pgvector.
