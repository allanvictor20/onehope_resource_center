"""
app/config.py
─────────────
Every setting the backend reads, in one place.

Values come from environment variables (or a .env file next to main.py when
running locally). The variable names are the same ones the app has always
used — GROQ_API_KEY, DRIVE_FOLDER_ID, DATABASE_URL and so on — so an existing
Render configuration keeps working unchanged. An empty variable counts as
"not set" and falls back to the default.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent

# Groq shut down the Llama 3.3 and 3.1 models; these are its recommended
# replacements. The first that answers is used. Override with GROQ_MODELS=a,b,c
DEFAULT_GROQ_MODELS = (
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
)


def _split(value: str) -> list:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        env_ignore_empty=True,      # FOO= in .env means "use the default"
        extra="ignore",
    )

    # ── AI model (Groq) ───────────────────────────────────────────────────────
    groq_api_key: str = ""
    # GROQ_MODELS=a,b,c overrides the default list of models.
    groq_models_raw: str = Field("", validation_alias=AliasChoices("groq_models", "groq_models_raw"))
    groq_timeout: int = 30
    temperature: float = 0.3
    # Small, fast model used to turn short follow-ups ("tell me more") into
    # full questions before searching. Empty string turns rewriting off.
    query_rewrite_model: str = "openai/gpt-oss-20b"

    # ── Google sign-in ───────────────────────────────────────────────────────
    google_client_id: str = ""
    allowed_domain: str = ""
    admin_emails_raw: str = Field("", validation_alias=AliasChoices("admin_emails", "admin_emails_raw"))
    auth_disabled: bool = False         # local development only

    # ── Web server ───────────────────────────────────────────────────────────
    allowed_origins_raw: str = Field("", validation_alias=AliasChoices("allowed_origins", "allowed_origins_raw"))
    rate_limit_per_minute: int = 10

    # ── Storage ──────────────────────────────────────────────────────────────
    database_url: str = ""              # empty → local SQLite file
    store_conversations: bool = True    # keep chat history on the server

    # ── Drive sync ───────────────────────────────────────────────────────────
    drive_folder_id: str = ""
    sheet_csv_url: str = ""
    google_service_account_json: str = ""
    sync_interval_minutes: int = 10
    # inline   → this server syncs Drive itself on a schedule (the original setup)
    # external → a separate worker (the GitHub Actions workflow) does the syncing
    sync_mode: Literal["inline", "external"] = "inline"
    # Where the sync worker remembers the last Drive listing between runs
    # (set by the GitHub workflow), so an unchanged folder never wakes the
    # database. Empty → always compare against the database.
    sync_state_file: str = ""
    max_file_mb: float = 60
    max_chars_per_doc: int = 400_000
    max_chars_per_sheet: int = 50_000

    # ── Websites ─────────────────────────────────────────────────────────────
    # The list of websites to read (see app/web/). Read by the sync worker only.
    websites_file: str = str(BACKEND_DIR / "websites.txt")

    # ── Manual sync button when SYNC_MODE=external ───────────────────────────
    # Named SYNC_GITHUB_* because GitHub Actions sets its own GITHUB_WORKFLOW,
    # GITHUB_REF, … variables, which must never be mistaken for these.
    sync_github_token: str = ""         # fine-grained token with "Actions: Read and write"
    sync_github_repo: str = ""          # e.g. allanvictor20/onehope_resource_center
    sync_github_workflow: str = "sync.yml"
    sync_github_ref: str = "main"
    # With the token set, the server also lists Drive (at most this often, and
    # only while someone is using the app) and starts the sync as soon as a
    # file is added, edited, renamed or removed. 0 turns this off.
    drive_watch_seconds: int = 120

    # ── Search by meaning ────────────────────────────────────────────────────
    # off   → keyword search only
    # local → a small open embedding model runs inside the app (no API key)
    embeddings: Literal["off", "local"] = "off"
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_cache_dir: str = str(BACKEND_DIR / ".model_cache")

    @field_validator("allowed_domain")
    @classmethod
    def _clean_domain(cls, v: str) -> str:
        return (v or "").strip().lstrip("@").lower()

    @field_validator("sync_interval_minutes")
    @classmethod
    def _at_least_one_minute(cls, v: int) -> int:
        return max(1, v)

    @field_validator("drive_folder_id", "sheet_csv_url", "database_url")
    @classmethod
    def _strip(cls, v: str) -> str:
        return (v or "").strip()

    # ── derived values ───────────────────────────────────────────────────────
    @property
    def groq_models(self) -> list:
        return _split(self.groq_models_raw) or list(DEFAULT_GROQ_MODELS)

    @property
    def admin_emails(self) -> set:
        return {e.lower() for e in _split(self.admin_emails_raw)}

    @property
    def allowed_origins(self) -> list:
        return _split(self.allowed_origins_raw)

    @property
    def sync_source(self):
        """'folder', 'sheet' or None — which Drive source is configured."""
        if self.drive_folder_id:
            return "folder"
        if self.sheet_csv_url:
            return "sheet"
        return None

    @property
    def github_dispatch_configured(self) -> bool:
        return bool(self.sync_github_token and self.sync_github_repo and self.sync_github_workflow)


@lru_cache
def get_settings() -> Settings:
    return Settings()
