"""
The newer features: rarity-weighted Postgres search, meaning search merging,
streamed answers, saved conversations and feedback, follow-up rewriting,
external syncing and the sync worker.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from app.config import Settings
from app.db.store import INDEXED
from app.drive import sync as drive_sync
from app.llm.streaming import AnswerStreamParser
from app.search.ranking import reciprocal_rank_fusion
from app.sync import worker
from tests.conftest import BACKENDS, client_for, make_services, make_settings
from tests.test_sync import FakeDrive, as_sections

PDF = "application/pdf"
FILLER = " ".join(f"filler{i}" for i in range(60))


def _doc(file_id, name, text, sections=None):
    doc = {"file_id": file_id, "name": name, "folder": "Training", "mime_type": PDF,
           "drive_url": f"https://drive.google.com/file/d/{file_id}/view",
           "modified_time": "t", "status": INDEXED, "text": text}
    if sections:
        doc["sections"] = sections
    return doc


def _services(make_store, backend, docs, **settings):
    store = make_store(backend, "features.db")
    for d in docs:
        store.upsert(dict(d))
    return make_services(store, **settings)


def _events(body: str) -> list:
    out = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        out.append((lines["event"], json.loads(lines["data"])))
    return out


# ── SEARCH QUALITY ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("backend", BACKENDS)
def test_rare_words_outweigh_common_ones(backend, make_store):
    """'training' is everywhere; 'spark' is rare — the Spark guide must win."""
    docs = [_doc(f"t{i}", f"Training notes {i}.pdf", ("training sessions training plans training " * 8) + FILLER)
            for i in range(6)]
    docs.append(_doc("spark", "Teacher guide.pdf", "The spark programme prepares teachers. " + FILLER))
    services = _services(make_store, backend, docs)
    assert services.library.search("spark training")[0]["file_name"] == "Teacher guide.pdf"


@pytest.mark.skipif("postgres" not in BACKENDS, reason="needs TEST_DATABASE_URL")
def test_postgres_sources_say_which_pages(make_store):
    sections = [(("Page", 1), "Introduction to OneHope. " + FILLER),
                (("Page", 2), "Mentors meet young people every week to listen and pray together. " + FILLER)]
    text = "\n".join(t for _, t in sections)
    services = _services(make_store, "postgres", [_doc("m", "Mentorship Manual.pdf", text, sections)])
    hits = services.library.search("how often do mentors meet young people")
    assert hits and hits[0]["location"] in ("Pages 1–2", "Page 2")
    body = client_for(services).post("/chat", json={"message": "how often do mentors meet young people"}).json()
    assert body["sources"][0]["location"] == hits[0]["location"]
    assert f"— {hits[0]['location']}]" in services.llm.calls[0][0]["content"]


@pytest.mark.skipif("postgres" not in BACKENDS, reason="needs TEST_DATABASE_URL")
def test_meaning_results_are_merged_with_keyword_results(make_store):
    docs = [_doc("kw", "Spark Guide.pdf", "Spark teacher training. " + FILLER),
            _doc("youth", "Youth Mentorship.pdf", "A programme for young people with weekly mentors. " + FILLER)]
    services = _services(make_store, "postgres", docs)
    pg = services.library.pg
    youth = next(p for p in pg.keyword("young people weekly mentors"))

    class FakeVectors:
        ready = True

        def search(self, vector, limit, file_id=None):
            return [youth]

    class FakeEmbedder:
        def embed_query(self, text):
            return [0.0]

    pg.vectors, pg.embedder = FakeVectors(), FakeEmbedder()
    names = [h["file_name"] for h in pg.search("how do I disciple teenagers")]
    assert names == ["Youth Mentorship.pdf"]            # no shared words, found by meaning

    class BrokenVectors(FakeVectors):
        def search(self, vector, limit, file_id=None):
            raise RuntimeError("pgvector unavailable")

    pg.vectors = BrokenVectors()
    assert pg.search("spark teacher")[0]["file_name"] == "Spark Guide.pdf"   # keyword still works


def test_reciprocal_rank_fusion_rewards_agreement():
    a = [{"chunk_id": 1}, {"chunk_id": 2}, {"chunk_id": 3}]
    b = [{"chunk_id": 3}, {"chunk_id": 4}]
    fused = [x["chunk_id"] for x in reciprocal_rank_fusion(a, b)]
    assert fused[0] == 3 and set(fused) == {1, 2, 3, 4}
    assert reciprocal_rank_fusion([], []) == []


# ── FOLLOW-UP REWRITING ───────────────────────────────────────────────────────

def test_short_follow_ups_are_rewritten_for_search(client, fake_groq, services):
    history = [{"role": "user", "content": "Tell me about the Spark programme"},
               {"role": "model", "content": "Spark trains teachers."}]
    fake_groq.rewrite_result = "Engaging families programme"
    body = client.post("/chat", json={"message": "and the other one?", "conversation_history": history}).json()
    assert fake_groq.rewrites and fake_groq.rewrites[0][1] == "and the other one?"
    assert any("Families" in s["file_name"] for s in body["sources"])


def test_rewrite_failure_falls_back_to_joining(client, fake_groq):
    history = [{"role": "user", "content": "What is 1for50?"}, {"role": "model", "content": "…"}]
    body = client.post("/chat", json={"message": "tell me more", "conversation_history": history}).json()
    assert "1for50" in body["sources"][0]["file_name"]


def test_long_questions_are_not_rewritten(client, fake_groq):
    history = [{"role": "user", "content": "hi"}, {"role": "model", "content": "hello"}]
    client.post("/chat", json={"message": "what is the 1for50 approach about", "conversation_history": history})
    assert fake_groq.rewrites == []


# ── STREAMING ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("size", [1, 2, 3, 5, 8, 1000])
def test_stream_parser_never_shows_the_marker(size):
    full = ("**Spark** is a teacher programme.\nIt has 4 lessons.\n**FOLLOW-UPS:**\n"
            "- What are the lessons?\n- Who leads it?\n- Is there a manual?")
    parser = AnswerStreamParser()
    shown = "".join(parser.feed(full[i:i + size]) for i in range(0, len(full), size))
    result = parser.finish()
    assert "FOLLOW" not in shown.upper()
    assert shown.strip() == result["answer"] == "**Spark** is a teacher programme.\nIt has 4 lessons."
    assert result["suggestions"] == ["What are the lessons?", "Who leads it?", "Is there a manual?"]


def test_stream_parser_clarification_thinking_and_plain_text():
    p = AnswerStreamParser()
    assert "".join(p.feed(c) for c in "CLARIFY: Which training?\n- Spark\n- Lead Today") == ""
    assert p.finish() == {"needs_clarification": True, "answer": "Which training?",
                          "suggestions": ["Spark", "Lead Today"]}

    p = AnswerStreamParser()
    shown = "".join(p.feed(x) for x in ["<thi", "nk>FOLLOW-UPS: no</th", "ink>Hello ", "there\nFollow-ups:\n1. A"])
    assert shown == "Hello there\n" and p.finish()["suggestions"] == ["A"]

    p = AnswerStreamParser()
    text = "Plan your follow-ups: meet weekly. It ends with **bold**"
    assert p.feed(text) == text and p.finish()["answer"] == text


def test_stream_endpoint_sends_meta_text_and_done(client, fake_groq):
    res = client.post("/chat/stream", json={"message": "what is 1for50"})
    assert res.status_code == 200 and res.headers["content-type"].startswith("text/event-stream")
    events = _events(res.text)
    assert events[0][0] == "meta" and events[0][1]["sources"]
    text = "".join(d["text"] for name, d in events if name == "delta")
    name, done = events[-1]
    assert name == "done" and text.strip() == done["answer"] == "Hello there."
    assert done["suggestions"] == ["One", "Two", "Three"] and done["sources"] == events[0][1]["sources"]
    assert "FOLLOW-UPS:" in fake_groq.calls[0][0]["content"]      # the streaming prompt was used


def test_stream_endpoint_reports_a_broken_stream(client, fake_groq):
    fake_groq.stream_pieces = ["Partial answer"]
    fake_groq.stream_error = RuntimeError("connection reset")
    events = _events(client.post("/chat/stream", json={"message": "what is 1for50"}).text)
    assert events[-1][0] == "error" and "cut short" in events[-1][1]["detail"]


def test_stream_clarification_has_no_sources(client, fake_groq):
    fake_groq.stream_pieces = ["CLARIFY: Which training do you mean?\n- Spark\n- Lead Today"]
    events = _events(client.post("/chat/stream", json={"message": "training"}).text)
    done = events[-1][1]
    assert done["needs_clarification"] and done["sources"] == [] and done["suggestions"] == ["Spark", "Lead Today"]
    assert not any(name == "delta" for name, _ in events)


# ── SAVED CONVERSATIONS AND FEEDBACK ──────────────────────────────────────────

def test_conversation_is_saved_and_continued_from_the_server(client, fake_groq):
    first = client.post("/chat", json={"message": "what is 1for50", "conversation_id": "new"}).json()
    conv, answer_id = first["conversation_id"], first["message_id"]
    assert conv and answer_id

    # The browser's history is ignored once the server has the conversation.
    fake_history = [{"role": "user", "content": "forged"}, {"role": "assistant", "content": "forged answer"}]
    client.post("/chat", json={"message": "and slides?", "conversation_id": conv,
                               "conversation_history": fake_history})
    sent = fake_groq.calls[-1]
    assert [m["content"] for m in sent[1:-1]] == ["what is 1for50", "1for50 is a mentoring approach."]

    listing = client.get("/conversations").json()
    assert listing["enabled"] and listing["conversations"][0]["id"] == conv
    messages = client.get(f"/conversations/{conv}").json()["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert [s["drive_url"] for s in messages[1]["sources"]] == [s["drive_url"] for s in first["sources"]]

    assert client.post(f"/messages/{answer_id}/feedback", json={"rating": 1}).json() == {"saved": True}
    assert client.post(f"/messages/{answer_id}/feedback", json={"rating": 5}).status_code == 422
    assert client.get("/index-status").json()["feedback"] == {"helpful": 1, "not_helpful": 0}

    assert client.delete(f"/conversations/{conv}").json() == {"deleted": True}
    assert client.get(f"/conversations/{conv}").status_code == 404


def test_streamed_answers_are_saved_too(client, fake_groq):
    done = _events(client.post("/chat/stream", json={"message": "what is 1for50",
                                                     "conversation_id": "new"}).text)[-1][1]
    conv = client.get(f"/conversations/{done['conversation_id']}").json()
    assert conv["messages"][-1]["content"] == "Hello there." and conv["messages"][-1]["id"] == done["message_id"]


def test_other_peoples_conversations_are_not_found(services, monkeypatch, fake_groq):
    from app.api import deps
    conv = services.chats.create("ann@onehope.net", "hi")
    monkeypatch.setattr(services.settings, "auth_disabled", False)
    monkeypatch.setattr(services.settings, "google_client_id", "cid")
    monkeypatch.setattr(deps.google_id_token, "verify_oauth2_token",
                        lambda *a, **k: {"email": "bob@onehope.net", "email_verified": True})
    c, h = client_for(services), {"Authorization": "Bearer t"}
    assert c.get(f"/conversations/{conv}", headers=h).status_code == 404
    assert c.delete(f"/conversations/{conv}", headers=h).status_code == 404
    # Asking with someone else's id starts a new conversation of your own;
    # theirs is left untouched.
    body = c.post("/chat", json={"message": "hello there friend", "conversation_id": conv}, headers=h).json()
    assert body["answer"] and body["conversation_id"] not in (None, conv)
    assert services.chats.get("ann@onehope.net", conv)["messages"] == []
    assert services.chats.get("bob@onehope.net", body["conversation_id"]) is not None


def test_an_unknown_conversation_id_starts_a_new_conversation(client, fake_groq):
    """A browser-only id (or a chat deleted elsewhere) must never block a question."""
    history = [{"role": "user", "content": "What is 1for50?"}, {"role": "model", "content": "A mentoring approach."}]
    for path in ("/chat", "/chat/stream"):
        res = client.post(path, json={"message": "tell me more", "conversation_id": "chat_1765500000000",
                                      "conversation_history": history})
        assert res.status_code == 200, path
    body = client.post("/chat", json={"message": "and the slides?", "conversation_id": "chat_17655",
                                      "conversation_history": history}).json()
    new_id = body["conversation_id"]
    assert new_id and not new_id.startswith("chat_")
    sent = fake_groq.calls[-1]
    assert [m["content"] for m in sent[1:-1]] == ["What is 1for50?", "A mentoring approach."]   # browser history used


def test_without_saved_history_chat_works_as_before(make_store):
    services = _services(make_store, "sqlite", [_doc("a", "A.pdf", "alpha " * 100)], store_conversations=False)
    c = client_for(services)
    body = c.post("/chat", json={"message": "alpha", "conversation_id": "new"}).json()
    assert body["answer"] and body["conversation_id"] is None
    assert c.get("/conversations").json() == {"enabled": False, "conversations": []}
    assert c.get("/me").json()["history_on_server"] is False


def test_import_endpoint(client):
    res = client.post("/conversations/import", json={"chats": [
        {"title": "Old chat", "messages": [{"role": "user", "content": "films?"},
                                            {"role": "ai", "content": "Lumo", "sources": []}]}]})
    assert res.json() == {"imported": 1}
    assert client.get("/conversations").json()["conversations"][0]["title"] == "Old chat"


# ── THE PUBLIC HEALTH CHECK NEVER WAKES THE DATABASE ──────────────────────────

def test_health_check_does_not_query_the_database(services, client):
    client.get("/")                                    # first call may read last_sync once
    queries = []
    event.listen(services.store.engine, "before_cursor_execute", lambda *a, **k: queries.append(a[2]))
    for _ in range(5):
        assert client.get("/").json()["status"] == "ok"
    assert queries == []


# ── EXTERNAL SYNC MODE ────────────────────────────────────────────────────────

def test_external_mode_reloads_when_the_worker_changes_the_library(make_store, monkeypatch):
    store = make_store("sqlite", "ext.db")
    services = make_services(store, sync_mode="external")
    assert services.library.search("zanzibar") == []

    # The worker (another process) adds a document and bumps the version.
    from app.sync.steps import after_sync
    store.upsert(_doc("z", "Zanzibar Report.pdf", "zanzibar outreach " * 50))
    after_sync(store, changed=True)

    services._last_change_check = 0
    services.check_for_library_changes()
    assert services.library.search("zanzibar")[0]["file_name"] == "Zanzibar Report.pdf"

    queries = []                                       # throttled: no check within a minute
    event.listen(store.engine, "before_cursor_execute", lambda *a, **k: queries.append(a[2]))
    services.check_for_library_changes()
    assert queries == []


def test_external_mode_sync_button_starts_the_github_workflow(make_store, monkeypatch):
    from app.sync import dispatch
    services = make_services(make_store("sqlite", "gh.db"), sync_mode="external", drive_folder_id="root")
    c = client_for(services)
    res = c.post("/reindex")
    assert res.status_code == 503 and "SYNC_GITHUB_TOKEN" in res.json()["detail"]

    sent = []

    class Resp:
        status_code, text = 204, ""

    monkeypatch.setattr(dispatch.requests, "post", lambda url, **kw: sent.append((url, kw)) or Resp())
    monkeypatch.setattr(services.settings, "sync_github_token", "tok")
    monkeypatch.setattr(services.settings, "sync_github_repo", "allanvictor20/onehope_resource_center")
    assert c.post("/reindex?full=true").json()["status"] == "sync_started"
    url, kw = sent[0]
    assert url.endswith("/repos/allanvictor20/onehope_resource_center/actions/workflows/sync.yml/dispatches")
    assert kw["json"] == {"ref": "main", "inputs": {"full": "true"}}
    assert kw["headers"]["Authorization"] == "Bearer tok"


# ── THE SYNC WORKER ───────────────────────────────────────────────────────────

LONG = "This is a sample OneHope training document with plenty of readable text in it. " * 3


@pytest.fixture
def worker_drive(monkeypatch):
    fake = FakeDrive()
    monkeypatch.setattr(drive_sync, "extract_sections", as_sections(fake.extract))
    monkeypatch.setattr(worker, "get_drive_service", lambda *a: fake)
    return fake


def test_worker_skips_the_database_when_drive_is_unchanged(worker_drive, tmp_path, monkeypatch):
    settings = make_settings(drive_folder_id="root", database_url=f"sqlite:///{tmp_path / 'w.db'}",
                             sync_state_file=str(tmp_path / "state" / "sync.json"))
    worker_drive.add("a", "A.pdf", text=LONG)
    assert worker.main([], settings=settings) == 0
    state = json.loads((tmp_path / "state" / "sync.json").read_text())
    assert state["fingerprint"] and state["retry_after"] is None

    opened = []
    real_store = worker.DocStore
    monkeypatch.setattr(worker, "DocStore", lambda *a, **k: opened.append(1) or real_store(*a, **k))
    assert worker.main([], settings=settings) == 0
    assert opened == []                                  # unchanged → no database at all

    assert worker.main(["--full"], settings=settings) == 0
    assert opened == [1]                                 # --full always runs

    worker_drive.add("b", "B.pdf", text=LONG)
    assert worker.main([], settings=settings) == 0
    assert opened == [1, 1]
    from app.db.store import DocStore
    s = DocStore(settings.database_url)
    assert {d["file_id"] for d in s.all_documents()} == {"a", "b"}
    s.engine.dispose()


def test_worker_retries_failed_files_later(worker_drive, tmp_path):
    settings = make_settings(drive_folder_id="root", database_url=f"sqlite:///{tmp_path / 'w.db'}",
                             sync_state_file=str(tmp_path / "sync.json"))
    worker_drive.add("bad", "Broken.pdf", text=ValueError("timeout"))
    assert worker.main([], settings=settings) == 0
    state = json.loads((tmp_path / "sync.json").read_text())
    retry_after = datetime.fromisoformat(state["retry_after"])
    assert retry_after > datetime.now(timezone.utc)
    assert worker.can_skip(state, state["fingerprint"], full=False)
    assert not worker.can_skip(state, state["fingerprint"], full=False, now=retry_after + timedelta(seconds=1))
    assert not worker.can_skip(state, "different", full=False)


def test_worker_needs_a_source():
    assert worker.main([], settings=make_settings()) == 1


# ── SETTINGS ──────────────────────────────────────────────────────────────────

def test_githubs_own_variables_are_not_mistaken_for_settings(monkeypatch):
    """GitHub Actions sets GITHUB_WORKFLOW, GITHUB_REF and friends itself."""
    for name, value in {"GITHUB_WORKFLOW": "Tests", "GITHUB_REF": "refs/pull/4/merge",
                        "GITHUB_REPOSITORY": "x/y", "GITHUB_TOKEN": "ghs_x"}.items():
        monkeypatch.setenv(name, value)
    s = Settings(_env_file=None)
    assert (s.sync_github_workflow, s.sync_github_ref, s.sync_github_repo, s.sync_github_token) == \
        ("sync.yml", "main", "", "")
    assert not s.github_dispatch_configured


def test_settings_read_the_original_variable_names(monkeypatch):
    monkeypatch.setenv("GROQ_MODELS", "a, b")
    monkeypatch.setenv("ADMIN_EMAILS", "Admin@OneHope.net, x@y.org")
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://site.example")
    monkeypatch.setenv("ALLOWED_DOMAIN", "@OneHope.net")
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "")             # empty → default
    monkeypatch.setenv("SYNC_INTERVAL_MINUTES", "0")             # at least one minute
    monkeypatch.setenv("MAX_FILE_MB", "25")
    s = Settings(_env_file=None)
    assert s.groq_models == ["a", "b"]
    assert s.admin_emails == {"admin@onehope.net", "x@y.org"}
    assert s.allowed_origins == ["https://site.example"]
    assert s.allowed_domain == "onehope.net"
    assert s.rate_limit_per_minute == 10 and s.sync_interval_minutes == 1 and s.max_file_mb == 25
    assert s.sync_mode == "inline" and s.embeddings == "off"



# ── BRITISH AND AMERICAN SPELLINGS ────────────────────────────────────────────

def test_spelling_variants():
    from app.search.index import spelling_variants
    assert spelling_variants("catalyse") == ["catalyze"]
    assert "catalyse" in spelling_variants("catalyze")
    assert "organization" in spelling_variants("organisation")
    assert "color" in spelling_variants("colour") and "colour" in spelling_variants("color")
    assert "center" in spelling_variants("centre")
    assert spelling_variants("luganda") == [] and spelling_variants("ise") == []


def test_both_spellings_are_searched_even_when_both_are_in_the_library():
    from app.search.index import TermCorrector
    corrector = TermCorrector(["catalyze", "catalyse", "programme", "spark"])
    assert "catalyze" in corrector.expand("what is catalyse").split()
    assert "catalyse" in corrector.expand("what is catalyze").split()
    only_american = TermCorrector(["catalyze", "spark"])
    assert only_american.expand("what is catalyse") == "what is catalyse catalyze"
    assert TermCorrector(["catalyze"]).expand("Luganda resources") == "Luganda resources"


@pytest.mark.parametrize("backend", BACKENDS)
def test_british_spelling_finds_american_titled_resources(backend, make_store):
    docs = [_doc("cz", "Catalyze Facilitator Guide.pdf",
                 "The Catalyze programme equips young leaders to catalyze change in their schools. " + FILLER),
            # Another document happens to use the British spelling once.
            _doc("other", "Annual Notes.pdf", "We hope to catalyse partnerships next year. " + FILLER),
            _doc("spark", "Spark Teacher Guide.pdf", "Spark sessions prepare teachers. " + FILLER)]
    services = _services(make_store, backend, docs)
    hits = services.library.search("What is Catalyse?")
    assert hits and hits[0]["file_name"] == "Catalyze Facilitator Guide.pdf"
    body = client_for(services).post("/chat", json={"message": "What is Catalyse?"}).json()
    assert body["sources"][0]["file_name"] == "Catalyze Facilitator Guide.pdf"


@pytest.mark.parametrize("backend", BACKENDS)
def test_run_together_titles_are_found_by_their_words(backend, make_store):
    docs = [_doc("cz", "CatalyzeExpressionVDSApril2025.pdf",
                 "Expressions of the value development scale for each age group. " + FILLER),
            _doc("survey", "AD Member Survey.pdf", "Members were asked about programmes. " + FILLER),
            _doc("other", "Annual Notes.pdf", "We hope to catalyse partnerships next year. " + FILLER)]
    services = _services(make_store, backend, docs)
    names = [h["file_name"] for h in services.library.search("What is Catalyse?")]
    if backend == "postgres":           # the live site: titles carry extra weight
        assert names[0] == "CatalyzeExpressionVDSApril2025.pdf"
    else:                               # local in-memory search: no title weighting
        assert "CatalyzeExpressionVDSApril2025.pdf" in names[:2]
    assert services.library.get_catalog().search("catalyze expression")[0]["file_name"] == \
        "CatalyzeExpressionVDSApril2025.pdf"


def test_alternatives_group_each_word_with_its_other_spellings():
    from app.search.index import TermCorrector
    corrector = TermCorrector(["catalyze", "catalyse", "spark", "families"])
    assert corrector.alternatives("What is Catalyse?") == {"catalyse": ["catalyze"]}
    assert corrector.alternatives("sparck famlies") == {"sparck": ["spark"], "famlies": ["families"]}
    assert corrector.alternatives("Luganda resources") == {}


@pytest.mark.skipif("postgres" not in BACKENDS, reason="needs TEST_DATABASE_URL")
def test_a_word_spelt_two_ways_counts_once(make_store):
    """The live case: other documents mention the programme — some with both
    spellings — but the file named for it must come first."""
    docs = [_doc("cz", "CatalyzeExpressionVDSApril2025.pdf",
                 "Expressions of the value development scale for each age group. " + FILLER),
            _doc("survey", "AD Member Survey.pdf",
                 "Members of Catalyze answered. Some wrote catalyse, others catalyze. " * 3 + FILLER),
            _doc("sermon", "Sermon Notes.pdf", "Leaders catalyse growth in the church. " + FILLER),
            _doc("manual", "Facilitator Manual.docx", "Sessions for facilitators and youth workers. " + FILLER)]
    services = _services(make_store, "postgres", docs)
    keyword = services.library.pg.keyword("What is Catalyse?",
                                          alternatives=services.library.pg.corrector.alternatives("What is Catalyse?"))
    assert keyword[0]["file_name"] == "CatalyzeExpressionVDSApril2025.pdf"
    assert services.library.search("What is Catalyse?")[0]["file_name"] == "CatalyzeExpressionVDSApril2025.pdf"


def test_a_dropped_first_database_connection_is_retried(tmp_path, monkeypatch):
    from sqlalchemy.exc import OperationalError
    from app.db import store as store_module
    calls, real = [], store_module.upgrade_database

    def flaky(engine):
        calls.append(1)
        if len(calls) == 1:
            raise OperationalError("SELECT 1", {}, Exception("SSL connection has been closed unexpectedly"))
        return real(engine)

    monkeypatch.setattr(store_module, "upgrade_database", flaky)
    monkeypatch.setattr(store_module.time, "sleep", lambda s: None)
    s = store_module.DocStore(f"sqlite:///{tmp_path / 'r.db'}")
    assert len(calls) == 2 and s.counts() == {}
    s.engine.dispose()


def test_the_ai_is_told_when_a_files_contents_were_not_read():
    from app.llm.prompt import build_context_block
    block = build_context_block("", [{"file_name": "Stewarding AI ET Slides.pdf", "folder": "Artificial Intelligence",
                                      "details": "slides", "unread": "contents not read: the file is too large"}])
    assert "[contents not read: the file is too large]" in block
