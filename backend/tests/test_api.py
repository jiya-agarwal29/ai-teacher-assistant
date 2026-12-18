"""
End-to-end API tests against a real FastAPI app instance (TestClient),
using an isolated database so nothing here touches the real dev database
(teacher_ai.db). Exercises the full auth + upload + per-user isolation
flow described in the deployment checklist.

Runs against an on-disk SQLite file by default; set TEST_DATABASE_URL
(e.g. in backend/.env) to run this exact same suite against a real
Postgres database instead (Phase 7A) -- see README's "Database
migrations" section.
"""
import json
import os
import re
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Dummy SECRET_KEY / GEMINI_API_KEY are set in tests/conftest.py (loaded
# before this module) so this file doesn't need to set them itself.

import pytest
from dotenv import dotenv_values
from sqlalchemy.orm import sessionmaker
from fastapi.testclient import TestClient

import database

TEST_DB_PATH = os.path.join(os.path.dirname(__file__), "test_api.db")
_DEFAULT_TEST_DATABASE_URL = f"sqlite:///{TEST_DB_PATH}"

# A real os.environ var wins (e.g. set by CI); otherwise read backend/.env
# directly with dotenv_values(), which parses the file WITHOUT touching
# os.environ -- the suite deliberately runs with no real backend/.env
# dependency for anything else (see conftest.py's dummy SECRET_KEY/
# GEMINI_API_KEY/JOBS_SYNC, and note nothing here calls load_dotenv()),
# and auth.py's own load_dotenv() call (triggered by `import main` below)
# wouldn't run until after this point anyway.
_env_file_values = dotenv_values(Path(__file__).resolve().parent.parent / ".env")
TEST_DATABASE_URL = database.normalize_database_url(
    os.getenv("TEST_DATABASE_URL") or _env_file_values.get("TEST_DATABASE_URL") or _DEFAULT_TEST_DATABASE_URL
)
IS_SQLITE_TEST_DB = TEST_DATABASE_URL.startswith("sqlite")

# Same engine-construction path (pooling, etc.) the app itself uses for
# Postgres -- see database.make_engine.
test_engine = database.make_engine(TEST_DATABASE_URL)
TestSessionLocal = sessionmaker(bind=test_engine)

import main
import storage
from database import get_db
from models import Base, DocumentPage, Page

# Redirect uploaded-file storage to a test-only folder -- otherwise uploads
# made here would land in the same backend/uploads/ used by a real dev
# server, where book ids from this throwaway test database could collide
# with (and overwrite) a real book's saved file. main.py/jobs.py both look
# this up as `storage.storage` at call time (not imported by name), same
# reasoning as database.SessionLocal/engine below, so reassigning the
# module attribute here reaches them too.
TEST_UPLOAD_DIR = Path(os.path.dirname(__file__)) / "test_uploads"
storage.storage = storage.LocalStorage(TEST_UPLOAD_DIR)

# main.py's lifespan (interrupted-job cleanup) and jobs.py's background
# worker each open their own session via `database.SessionLocal()` looked
# up at call time rather than imported by name, specifically so this
# redirect reaches them too -- otherwise they'd silently operate on the
# real dev database (teacher_ai.db) instead of this test one. The lifespan's
# own create_all() looks up `database.engine` the same way, for the same
# reason (see main.py).
database.SessionLocal = TestSessionLocal
database.engine = test_engine


def _override_get_db():
    db = TestSessionLocal()
    try:
        yield db
    finally:
        db.close()


main.app.dependency_overrides[get_db] = _override_get_db


@pytest.fixture(scope="session", autouse=True)
def test_database():
    if IS_SQLITE_TEST_DB:
        if os.path.exists(TEST_DB_PATH):
            os.remove(TEST_DB_PATH)
    else:
        # A real Postgres database has no file to delete -- drop whatever
        # a previous run left behind instead, so this run starts from a
        # genuinely empty schema either way.
        Base.metadata.drop_all(bind=test_engine)
    shutil.rmtree(TEST_UPLOAD_DIR, ignore_errors=True)
    Base.metadata.create_all(bind=test_engine)
    yield
    test_engine.dispose()
    if IS_SQLITE_TEST_DB and os.path.exists(TEST_DB_PATH):
        os.remove(TEST_DB_PATH)
    shutil.rmtree(TEST_UPLOAD_DIR, ignore_errors=True)


@pytest.fixture(scope="session")
def client(test_database):
    # Using it as a context manager triggers the FastAPI lifespan (loads
    # the AI models once for the whole test session, matching production).
    with TestClient(main.app) as c:
        yield c


def _register(client, username, password):
    return client.post("/register", json={"username": username, "password": password})


def _login(client, username, password):
    return client.post("/login", data={"username": username, "password": password})


def _auth_headers(client, username, password):
    res = _login(client, username, password)
    assert res.status_code == 200, res.text
    token = res.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="session")
def llm_mock_headers(client):
    """
    One shared account, registered and logged in once, for every test below
    that mocks llm.generate()/generate_json() -- /register and /login are
    each rate-limited to 10/minute, so giving each of those tests its own
    account would blow through that budget within one pytest run.
    """
    main.limiter.reset()
    _register(client, "llm_mock_test_user", "Llmmocktestpass1!")
    return _auth_headers(client, "llm_mock_test_user", "Llmmocktestpass1!")


@pytest.fixture(scope="session")
def phase3a_headers(client):
    """Shared account (same rate-limit-budget reasoning as llm_mock_headers above) for the background-processing tests that only need one account."""
    main.limiter.reset()
    _register(client, "phase3a_test_user", "Phase3apass1!")
    return _auth_headers(client, "phase3a_test_user", "Phase3apass1!")


@pytest.fixture(scope="session")
def phase3a_other_headers(client):
    """A second shared account, for the one background-processing test that needs to check cross-user isolation (404 for a non-owner)."""
    main.limiter.reset()
    _register(client, "phase3a_other_user", "Phase3aotherpass1!")
    return _auth_headers(client, "phase3a_other_user", "Phase3aotherpass1!")


def test_register(client):
    res = _register(client, "apitestuser1", "Apitestpass123!")
    assert res.status_code == 200
    assert res.json() == {"message": "User registered successfully"}

    # Duplicate username is rejected
    res = _register(client, "apitestuser1", "Apitestpass123!")
    assert res.status_code == 400


def test_login(client):
    _register(client, "apiloginuser", "Apiloginpass1!")

    res = _login(client, "apiloginuser", "Apiloginpass1!")
    assert res.status_code == 200
    data = res.json()
    assert "access_token" in data
    assert data["token_type"] == "bearer"


def test_bad_login_message(client):
    _register(client, "apibaduser", "Apibadpass123!")

    # Wrong password
    res = _login(client, "apibaduser", "wrongpassword")
    assert res.status_code == 401
    assert res.json()["detail"] == "Invalid username or password"

    # Unknown username — same generic message, doesn't confirm/deny the
    # username exists.
    res = _login(client, "no_such_user_at_all", "whatever123")
    assert res.status_code == 401
    assert res.json()["detail"] == "Invalid username or password"


def test_login_rate_limit_is_separate_per_forwarded_ip(client):
    """
    Phase 7C item 2: behind Render's proxy, every visitor's request.client
    would be Render's own edge address, so the rate limiter must key on
    X-Forwarded-For's first (original-client) address instead (see
    main._client_ip) -- otherwise one visitor exhausting /login's 10/minute
    budget would lock out every other visitor sharing that same edge IP.
    """
    main.limiter.reset()
    _register(client, "fwdiplogintest", "FwdIpLoginTest1!")

    headers_ip_a = {"X-Forwarded-For": "203.0.113.5"}
    for _ in range(10):
        res = client.post(
            "/login",
            data={"username": "fwdiplogintest", "password": "FwdIpLoginTest1!"},
            headers=headers_ip_a,
        )
        assert res.status_code == 200, res.text

    # 11th request from that same forwarded IP is rate-limited.
    res = client.post(
        "/login",
        data={"username": "fwdiplogintest", "password": "FwdIpLoginTest1!"},
        headers=headers_ip_a,
    )
    assert res.status_code == 429, res.text

    # A different forwarded IP still has its own, untouched budget.
    headers_ip_b = {"X-Forwarded-For": "198.51.100.9"}
    res = client.post(
        "/login",
        data={"username": "fwdiplogintest", "password": "FwdIpLoginTest1!"},
        headers=headers_ip_b,
    )
    assert res.status_code == 200, res.text


def test_ping_head_returns_200_with_no_body(client):
    """
    UptimeRobot's free monitor (and Render's own probe on GET /) defaults to
    HEAD, not GET -- a plain @app.get route only registers GET, so HEAD got
    a 405 and a healthy backend was misread as down. HEAD never has a body
    by definition.
    """
    res = client.head("/ping")
    assert res.status_code == 200, res.text
    assert res.content == b""


def test_ping_get_returns_ok_true(client):
    res = client.get("/ping")
    assert res.status_code == 200
    assert res.json() == {"ok": True}


def test_root_head_returns_200_with_no_body(client):
    """Same HEAD-vs-GET gap as /ping above, for the root route Render's own probe hits."""
    res = client.head("/")
    assert res.status_code == 200, res.text
    assert res.content == b""


def test_favicon_is_not_a_404(client):
    """Fix round 7, item 5: a browser visiting this JSON API's bare URL always auto-requests this."""
    res = client.get("/favicon.ico")
    assert res.status_code == 204
    assert res.content == b""


# --- Fix item 6: Zod (frontend) + matching backend password/username rules ---
def test_register_rejects_weak_passwords(client):
    # /register is rate-limited 10/minute per IP across the whole session's
    # accounts -- reset first so this test's own several attempts (each one
    # counts, pass or fail) have the full budget, same reasoning as
    # phase4b_headers and friends below.
    main.limiter.reset()
    cases = [
        ("Ab1!", "at least 8 characters"),
        ("lowercase123!", "uppercase letter"),
        ("UPPERCASE123!", "lowercase letter"),
        ("NoDigitsHere!", "one number"),
        ("NoSpecialChar123", "special character"),
    ]
    for password, expected_fragment in cases:
        res = _register(client, "regpwtest_weak", password)
        assert res.status_code == 422, res.text
        assert expected_fragment in res.text


def test_register_rejects_bad_usernames(client):
    main.limiter.reset()
    cases = ["ab", "x" * 31, "bad-name", "bad.name", "bad name"]
    for username in cases:
        res = _register(client, username, "ValidPass123!")
        assert res.status_code == 422, res.text
        assert "Username must be 3-30 characters" in res.text


def test_register_accepts_a_valid_strong_password(client):
    main.limiter.reset()
    res = _register(client, "regpwtest_valid", "ValidPass123!")
    assert res.status_code == 200, res.text
    assert res.json() == {"message": "User registered successfully"}

    login_res = _login(client, "regpwtest_valid", "ValidPass123!")
    assert login_res.status_code == 200, login_res.text


def test_login_still_works_for_an_existing_user_with_an_old_simple_password(client):
    # The new password-strength rules apply only to NEW registrations -- an
    # account created before this fix (simulated here by inserting the row
    # directly, bypassing RegisterRequest's validators entirely) must still
    # be able to log in with its old, simple password. Login has no
    # password-format checks at all, old rules or new.
    db = TestSessionLocal()
    try:
        db.add(main.User(username="legacy_simple_pw_user", password=main.hash_password("simplepass1")))
        db.commit()
    finally:
        db.close()

    main.limiter.reset()
    res = _login(client, "legacy_simple_pw_user", "simplepass1")
    assert res.status_code == 200, res.text
    assert "access_token" in res.json()


def test_upload_list_isolation_and_delete(client):
    # Two separate accounts
    _register(client, "apiowner", "Apiownerpass1!")
    _register(client, "apiother", "Apiotherpass1!")
    headers_owner = _auth_headers(client, "apiowner", "Apiownerpass1!")
    headers_other = _auth_headers(client, "apiother", "Apiotherpass1!")

    # Owner uploads a small TXT
    file_content = b"Bees pollinate flowering plants and are essential for many food crops around the world."
    res = client.post(
        "/upload-book",
        headers=headers_owner,
        files={"file": ("bees.txt", file_content, "text/plain")}
    )
    assert res.status_code == 202, res.text
    upload_data = res.json()
    # JOBS_SYNC=true in tests (see conftest.py) runs the background
    # processing job inline, so by the time this response is built the
    # book has already reached a terminal status.
    assert upload_data["status"] == "ready"
    book_id = upload_data["book_id"]

    # Owner sees it in their book list
    res = client.get("/books", headers=headers_owner)
    assert res.status_code == 200
    owner_books = res.json()
    assert any(b["id"] == book_id for b in owner_books)

    # The other account does NOT see it — per-user isolation
    res = client.get("/books", headers=headers_other)
    assert res.status_code == 200
    other_books = res.json()
    assert all(b["id"] != book_id for b in other_books)

    # The other account cannot delete it either (404 — existence isn't
    # leaked to a non-owner)
    res = client.delete(f"/books/{book_id}", headers=headers_other)
    assert res.status_code == 404

    # It's still there for the owner after the failed delete attempt
    res = client.get("/books", headers=headers_owner)
    assert any(b["id"] == book_id for b in res.json())

    # The owner can delete it
    res = client.delete(f"/books/{book_id}", headers=headers_owner)
    assert res.status_code == 200

    # And it's gone
    res = client.get("/books", headers=headers_owner)
    assert all(b["id"] != book_id for b in res.json())


def test_endpoints_require_auth(client):
    res = client.get("/books")
    assert res.status_code == 401


@pytest.mark.real_embeddings_path
def test_upload_processing_fails_when_embedding_service_stays_rate_limited(client, monkeypatch):
    import embeddings
    import jobs
    import llm as llm_module
    from google.genai import errors as genai_errors

    _register(client, "apibusyuser", "Apibusypass1!")
    headers = _auth_headers(client, "apibusyuser", "Apibusypass1!")

    class _AlwaysRateLimitedModels:
        def embed_content(self, **kwargs):
            raise genai_errors.APIError(code=429, response_json={"message": "rate limited"}, response=None)

    class _AlwaysRateLimitedClient:
        models = _AlwaysRateLimitedModels()

    monkeypatch.setattr(llm_module, "get_client", lambda: _AlwaysRateLimitedClient())
    monkeypatch.setattr(embeddings.time, "sleep", lambda seconds: None)

    # /upload-book itself still succeeds (202) -- the file is saved and the
    # book created immediately, before any embedding is attempted. The
    # rate limit only ever surfaces in the background job's outcome.
    res = client.post(
        "/upload-book",
        headers=headers,
        files={"file": ("busy.txt", b"some content that needs to be embedded", "text/plain")}
    )
    assert res.status_code == 202
    data = res.json()
    assert data["status"] == "failed"  # JOBS_SYNC=true already ran the job inline
    book_id = data["book_id"]

    status_res = client.get(f"/books/{book_id}/status", headers=headers)
    assert status_res.status_code == 200
    assert status_res.json()["status"] == "failed"
    assert status_res.json()["error"] == jobs.EMBEDDING_BUSY_ERROR

    # Unlike the old synchronous 503 behaviour, the book row (and its saved
    # upload) is kept so the user can retry it later.
    books_res = client.get("/books", headers=headers)
    assert any(b["id"] == book_id and b["status"] == "failed" for b in books_res.json())


BEES_CONTENT = b"Bees pollinate flowering plants and are essential for many food crops around the world."

# Fix round 3, item 4: /tools/summarize now rejects pasted text under
# MIN_SUMMARIZE_WORDS (40) words before ever calling the AI -- these two
# paragraphs are deliberately long enough to clear that floor, for tests
# that are about something else (prompt wording, bullet pass-through,
# event logging) and don't want to trip over it.
_LONG_ENOUGH_SUMMARIZE_TEXT = (
    "Photosynthesis is the process by which green plants and some other "
    "organisms use sunlight to synthesize nutrients from carbon dioxide "
    "and water. It occurs in the chloroplasts of plant cells and produces "
    "oxygen as a byproduct. This process is essential for most life on "
    "Earth because it forms the base of almost every food chain."
)
_LONG_ENOUGH_SUMMARIZE_TEXT_2 = (
    "Cellular respiration is the process by which cells break down "
    "glucose molecules in the presence of oxygen to release energy "
    "stored in chemical bonds. This energy is captured in the form of "
    "adenosine triphosphate, which the cell then uses to power nearly "
    "every biological activity it performs each day."
)


def _upload_bees_doc(client, headers, filename="bees.txt"):
    res = client.post(
        "/upload-book",
        headers=headers,
        files={"file": (filename, BEES_CONTENT, "text/plain")}
    )
    assert res.status_code == 202, res.text
    assert res.json()["status"] == "ready"  # JOBS_SYNC=true: already processed
    return res.json()["book_id"]


def test_chat_grounded_answer_includes_citations(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_bees.txt")

    captured = {}

    def fake_generate(prompt, system=None, temperature=0.3, max_tokens=1024):
        captured["prompt"] = prompt
        captured["system"] = system
        return "Bees pollinate plants [1], supporting food crops worldwide."

    monkeypatch.setattr(llm_module, "generate", fake_generate)

    res = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res.status_code == 200
    data = res.json()
    assert "[1]" in data["answer"]
    assert len(data["sources"]) >= 1
    assert data["sources"][0]["book_name"] == "chat_bees.txt"
    # The prompt sent to the LLM includes a numbered, book+page-labelled source.
    assert "[1]" in captured["prompt"]
    assert "chat_bees.txt" in captured["prompt"]
    assert captured["system"] == main.CHAT_SYSTEM_INSTRUCTION

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_llm_reports_not_enough_information(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_bees2.txt")

    monkeypatch.setattr(
        llm_module, "generate",
        lambda *a, **kw: "The uploaded documents do not contain enough information for this question."
    )

    res = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res.status_code == 200
    data = res.json()
    assert data["answer"] == main.NOT_ENOUGH_INFO_ANSWER
    assert data["sources"] == []

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_returns_503_on_llm_unavailable(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_bees3.txt")

    def raise_unavailable(*a, **kw):
        raise llm_module.LLMUnavailableError("boom")

    monkeypatch.setattr(llm_module, "generate", raise_unavailable)

    res = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res.status_code == 503
    assert res.json()["detail"] == "AI service is busy. Please try again in a minute."

    client.delete(f"/books/{book_id}", headers=headers)


# --- Fix round 8, item 5: chat's per-document filter dropdown ---
def test_chat_with_book_id_filter_scopes_retrieval_to_one_document(client, llm_mock_headers, monkeypatch):
    # Same scoping check as test_list_questions_filters_by_document's
    # quiz/book_ids precedent: the suite's embeddings are a deterministic
    # fake, identical for every text (see conftest.py's
    # _deterministic_embeddings), so this can't assert an off-topic
    # question gets refused -- instead it asserts the sources returned for
    # a book_id-scoped question only ever come from that one book, proving
    # the SQL-level book_ids filter (retrieval.py's retrieve()) is what's
    # actually restricting the search, not just the two docs happening to
    # rank differently.
    import llm as llm_module

    headers = llm_mock_headers
    book_a_id = _upload_water_cycle_doc(client, headers, "chat_filter_doc_a.txt")
    book_b_id = _upload_water_cycle_doc(client, headers, "chat_filter_doc_b.txt")

    monkeypatch.setattr(
        llm_module, "generate",
        lambda prompt, **kw: "Water evaporates due to heat from the sun [1]."
    )

    res_a = client.post(
        "/chat", headers=headers,
        json={"question": "What causes evaporation?", "book_id": book_a_id}
    )
    assert res_a.status_code == 200
    data_a = res_a.json()
    assert len(data_a["sources"]) >= 1
    assert all(s["book_name"] == "chat_filter_doc_a.txt" for s in data_a["sources"])

    res_b = client.post(
        "/chat", headers=headers,
        json={"question": "What causes evaporation?", "book_id": book_b_id}
    )
    assert res_b.status_code == 200
    data_b = res_b.json()
    assert len(data_b["sources"]) >= 1
    assert all(s["book_name"] == "chat_filter_doc_b.txt" for s in data_b["sources"])

    client.delete(f"/books/{book_a_id}", headers=headers)
    client.delete(f"/books/{book_b_id}", headers=headers)


def test_chat_with_unknown_book_id_is_rejected(client, llm_mock_headers):
    headers = llm_mock_headers
    res = client.post(
        "/chat", headers=headers,
        json={"question": "What do bees do?", "book_id": 999999999}
    )
    assert res.status_code == 422


# --- Fix round 2, item 10: friendlier refusal wording ---
def test_not_enough_info_answer_is_friendlier_than_old_flat_refusal():
    assert main.NOT_ENOUGH_INFO_ANSWER == "I couldn't find this in your documents. Try uploading notes that cover it."


# --- Fix round 2, item 9: only show sources the answer actually cites ---
def test_chat_only_shows_sources_actually_cited_in_the_answer(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    bees_book_id = _upload_bees_doc(client, headers, "chat_cited_bees.txt")

    other_res = client.post(
        "/upload-book", headers=headers,
        files={"file": (
            "unrelated_subject.txt",
            b"Relational databases use primary and foreign keys for integrity.",
            "text/plain"
        )}
    )
    assert other_res.status_code == 202
    other_book_id = other_res.json()["book_id"]

    db = TestSessionLocal()
    try:
        bees_page = db.query(Page).filter(Page.book_id == bees_book_id).first()
        other_page = db.query(Page).filter(Page.book_id == other_book_id).first()
    finally:
        db.close()

    # Simulates retrieval returning a strong match AND a weak, unrelated
    # match that passed the similarity threshold but isn't really about
    # the question (row 5: "NS pages under a PCB question").
    monkeypatch.setattr(main, "retrieve", lambda *a, **kw: [(0.9, bees_page), (0.58, other_page)])
    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")

    res = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res.status_code == 200, res.text
    data = res.json()

    assert len(data["sources"]) == 1
    assert data["sources"][0]["book_name"] == "chat_cited_bees.txt"

    client.delete(f"/books/{bees_book_id}", headers=headers)
    client.delete(f"/books/{other_book_id}", headers=headers)


def test_chat_falls_back_to_showing_all_sources_when_answer_has_no_citations(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_no_citation_bees.txt")

    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate many flowering plants.")

    res = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["answer"] == "Bees pollinate many flowering plants."
    assert len(data["sources"]) == 1

    client.delete(f"/books/{book_id}", headers=headers)


# --- Fix round 2, item 7: a long, multi-part question is retrieved part by part ---
def test_chat_multi_part_question_merges_sources_and_notes_uncovered_part(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers

    fw_res = client.post(
        "/upload-book", headers=headers,
        files={"file": (
            "firewalls.txt", b"The firewall inspects traffic entering the network perimeter.", "text/plain"
        )}
    )
    assert fw_res.status_code == 202
    fw_book_id = fw_res.json()["book_id"]

    enc_res = client.post(
        "/upload-book", headers=headers,
        files={"file": (
            "encryption.txt", b"Encryption scrambles data using a shared secret key.", "text/plain"
        )}
    )
    assert enc_res.status_code == 202
    enc_book_id = enc_res.json()["book_id"]

    db = TestSessionLocal()
    try:
        fw_page = db.query(Page).filter(Page.book_id == fw_book_id).first()
        enc_page = db.query(Page).filter(Page.book_id == enc_book_id).first()
    finally:
        db.close()

    def fake_retrieve(db_arg, user_id, query, top_k=3, apply_threshold=True, book_ids=None):
        q = query.lower()
        if "firewall" in q:
            return [(0.9, fw_page)]
        if "encryption" in q:
            return [(0.9, enc_page)]
        return []  # the "subnetting" part: nothing relevant found for it

    monkeypatch.setattr(main, "retrieve", fake_retrieve)

    captured = {}

    def fake_generate(prompt, system=None, temperature=0.3, max_tokens=1024):
        captured["prompt"] = prompt
        return (
            "Firewalls filter traffic entering the network [1]. Encryption "
            "scrambles data with a shared key [2]. Subnetting is not "
            "covered in your uploaded documents."
        )

    monkeypatch.setattr(llm_module, "generate", fake_generate)

    question = "1) Explain firewalls. 2) Explain encryption. 3) Explain subnetting."
    res = client.post("/chat", headers=headers, json={"question": question})
    assert res.status_code == 200, res.text
    data = res.json()

    assert "not covered" in data["answer"]
    assert len(data["sources"]) == 2
    assert {s["book_name"] for s in data["sources"]} == {"firewalls.txt", "encryption.txt"}

    # The model was told which part had no matching sources, and to
    # answer the other two parts anyway rather than refuse everything.
    assert "multiple distinct parts" in captured["prompt"]
    assert "subnetting" in captured["prompt"].lower()

    client.delete(f"/books/{fw_book_id}", headers=headers)
    client.delete(f"/books/{enc_book_id}", headers=headers)


def test_chat_multi_part_question_refuses_completely_when_no_part_has_sources(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_multi_none_bees.txt")

    monkeypatch.setattr(main, "retrieve", lambda *a, **kw: [])

    def _forbid_generate(*a, **kw):
        raise AssertionError("llm.generate must not be called when no part found any relevant sources")

    monkeypatch.setattr(llm_module, "generate", _forbid_generate)

    question = "1) Explain quantum computing basics. 2) Explain blockchain consensus."
    res = client.post("/chat", headers=headers, json={"question": question})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["answer"] == main.NOT_ENOUGH_INFO_ANSWER
    assert data["sources"] == []

    client.delete(f"/books/{book_id}", headers=headers)


# --- Fix round 2, item 4 (backend half): tell the AI to write maths as
# plain text (n, x + 1, 2^6), not LaTeX/"$...$" -- the frontend's
# stripMathDelimiters is only a fallback for whatever slips through. ---
def test_math_plain_text_rule_is_in_chat_system_instruction():
    assert main.MATH_PLAIN_TEXT_RULE in main.CHAT_SYSTEM_INSTRUCTION


def test_math_plain_text_rule_is_in_quiz_prompt_rules():
    assert main.MATH_PLAIN_TEXT_RULE in main.QUIZ_PROMPT_RULES


def test_math_plain_text_rule_reaches_summarize_prompt(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    captured = {}

    def fake_generate_json(prompt, schema, system=None):
        captured["prompt"] = prompt
        return {"bullets": ["Point one."]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.post(
        "/tools/summarize", headers=headers,
        json={"text": _LONG_ENOUGH_SUMMARIZE_TEXT}
    )
    assert res.status_code == 200
    assert main.MATH_PLAIN_TEXT_RULE in captured["prompt"]


def test_math_plain_text_rule_reaches_flashcards_prompt(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "flash_math_bees.txt")
    captured = {}

    def fake_generate_json(prompt, schema, system=None):
        captured["prompt"] = prompt
        return {"cards": []}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.post("/tools/flashcards", headers=headers, json={"topic": "bees"})
    assert res.status_code == 200
    assert main.MATH_PLAIN_TEXT_RULE in captured["prompt"]

    client.delete(f"/books/{book_id}", headers=headers)


# --- Fix round 2, item 13 (backend half): time each chat step so a slow
# answer can be explained from Render logs, without logging the question
# itself or anything from the documents. ---
def test_chat_logs_retrieval_and_generate_timing_without_leaking_question_text(
    client, llm_mock_headers, monkeypatch, caplog
):
    import llm as llm_module
    import logging as logging_module

    headers = llm_mock_headers
    secret_marker = "SuperSecretQuestionMarkerXYZ"
    book_id = _upload_bees_doc(client, headers, "chat_timing_bees.txt")

    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")

    with caplog.at_level(logging_module.INFO, logger="main"):
        res = client.get(
            "/chat", headers=headers,
            params={"question": f"What do bees do? {secret_marker}"}
        )
    assert res.status_code == 200, res.text

    timing_logs = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Chat answer")]
    assert any("retrieval=" in msg and "generate=" in msg for msg in timing_logs)
    assert all(secret_marker not in r.getMessage() for r in caplog.records)

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_logs_timing_on_refusal_too(client, llm_mock_headers, monkeypatch, caplog):
    import logging as logging_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_timing_refusal_bees.txt")

    monkeypatch.setattr(main, "retrieve", lambda *a, **kw: [])

    with caplog.at_level(logging_module.INFO, logger="main"):
        res = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res.status_code == 200, res.text

    timing_logs = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Chat answer refused")]
    assert any("retrieval=" in msg for msg in timing_logs)

    client.delete(f"/books/{book_id}", headers=headers)


def test_summarize_returns_bullets(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers

    monkeypatch.setattr(
        llm_module, "generate_json",
        lambda prompt, schema, system=None: {"bullets": ["Point one.", "Point two.", "Point three."]}
    )

    res = client.post(
        "/tools/summarize",
        headers=headers,
        json={"text": _LONG_ENOUGH_SUMMARIZE_TEXT}
    )
    assert res.status_code == 200
    assert res.json()["bullets"] == ["Point one.", "Point two.", "Point three."]


def test_flashcards_drops_cards_with_invalid_source_index(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "flash_bees.txt")

    monkeypatch.setattr(
        llm_module, "generate_json",
        lambda prompt, schema, system=None: {
            "cards": [
                {"term": "Pollination", "definition": "The process bees help with.", "source_index": 1},
                {"term": "Bad card", "definition": "Should be dropped.", "source_index": 99},
                {"term": "Also bad", "definition": "Should be dropped too.", "source_index": 0},
            ]
        }
    )

    res = client.post("/tools/flashcards", headers=headers, json={"topic": "bees"})
    assert res.status_code == 200
    data = res.json()
    assert len(data["cards"]) == 1
    assert data["cards"][0]["term"] == "Pollination"
    assert "flash_bees.txt" in data["cards"][0]["source"]

    client.delete(f"/books/{book_id}", headers=headers)


def test_semantic_search_returns_503_when_query_embedding_stays_rate_limited(client, llm_mock_headers, monkeypatch, real_embed_query):
    import embeddings
    import llm as llm_module
    from google.genai import errors as genai_errors

    headers = llm_mock_headers
    # Uses the autouse fake embed_documents for a fast, network-free upload;
    # embed_query is restored to the real implementation below, just for
    # the search call, so the rate-limit/retry logic actually runs.
    book_id = _upload_bees_doc(client, headers, "querybusy_bees.txt")

    class _AlwaysRateLimitedModels:
        def embed_content(self, **kwargs):
            raise genai_errors.APIError(code=429, response_json={"message": "rate limited"}, response=None)

    class _AlwaysRateLimitedClient:
        models = _AlwaysRateLimitedModels()

    monkeypatch.setattr(llm_module, "get_client", lambda: _AlwaysRateLimitedClient())
    monkeypatch.setattr(embeddings, "embed_query", real_embed_query)
    monkeypatch.setattr(embeddings.time, "sleep", lambda seconds: None)

    res = client.get("/semantic-search", headers=headers, params={"query": "bees"})
    assert res.status_code == 503
    assert res.json()["detail"] == "AI service is busy. Please try again in a minute."


# --- Fix round 3, item 5: Summarizer, Flashcards, AI Tutor and Semantic
# search all reject empty/space-only input with a friendly 422, no AI
# call -- matching Quiz Builder's existing behaviour. ---
def test_semantic_search_rejects_empty_query(client, llm_mock_headers):
    res = client.get("/semantic-search", headers=llm_mock_headers, params={"query": ""})
    assert res.status_code == 422
    assert "search term" in res.json()["detail"].lower()


def test_semantic_search_rejects_whitespace_only_query(client, llm_mock_headers):
    res = client.get("/semantic-search", headers=llm_mock_headers, params={"query": "   "})
    assert res.status_code == 422


def test_flashcards_rejects_whitespace_only_topic(client, llm_mock_headers):
    res = client.post("/tools/flashcards", headers=llm_mock_headers, json={"topic": "   "})
    assert res.status_code == 422
    assert "topic" in res.json()["detail"].lower()


def test_tutor_rejects_empty_question(client, llm_mock_headers):
    res = client.post("/tools/tutor", headers=llm_mock_headers, json={"question": ""})
    assert res.status_code == 422
    assert "question" in res.json()["detail"].lower()


def test_tutor_rejects_whitespace_only_question(client, llm_mock_headers):
    res = client.post("/tools/tutor", headers=llm_mock_headers, json={"question": "   "})
    assert res.status_code == 422


def test_tutor_rejects_unknown_level(client, llm_mock_headers):
    res = client.post(
        "/tools/tutor", headers=llm_mock_headers,
        json={"question": "Explain RSA.", "level": "expert"}
    )
    assert res.status_code == 422
    assert "level" in res.json()["detail"].lower()


# --- Fix round 3, item 4: pasted text under MIN_SUMMARIZE_WORDS is
# rejected before any AI call. ---
def test_summarize_rejects_empty_text(client, llm_mock_headers):
    res = client.post("/tools/summarize", headers=llm_mock_headers, json={"text": ""})
    assert res.status_code == 422
    assert res.json()["detail"] == "Please paste some text first."


def test_summarize_rejects_whitespace_only_text(client, llm_mock_headers):
    res = client.post("/tools/summarize", headers=llm_mock_headers, json={"text": "    "})
    assert res.status_code == 422
    assert res.json()["detail"] == "Please paste some text first."


def test_summarize_rejects_text_under_the_word_floor(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    def _forbid_generate_json(*a, **kw):
        raise AssertionError("the AI must not be called for text under the word floor")
    monkeypatch.setattr(llm_module, "generate_json", _forbid_generate_json)

    res = client.post(
        "/tools/summarize", headers=llm_mock_headers,
        json={"text": "Too short to summarize meaningfully."}
    )
    assert res.status_code == 422
    assert res.json()["detail"] == "Please paste at least a paragraph to summarize."


def test_summarize_accepts_text_right_at_the_word_floor(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    text = " ".join(["word"] * main.MIN_SUMMARIZE_WORDS)
    monkeypatch.setattr(llm_module, "generate_json", lambda prompt, schema, system=None: {"bullets": ["A point."]})

    res = client.post("/tools/summarize", headers=llm_mock_headers, json={"text": text})
    assert res.status_code == 200, res.text


# --- Fix round 3, item 3: Summarizer "Choose a document" mode. ---
def test_summarize_document_mode_rejects_someone_elses_book(client, llm_mock_headers):
    headers = llm_mock_headers
    _, other_headers = _fresh_phase6c_user(client)
    other_book_id = _upload_bees_doc(client, other_headers, "other_user_summarize_doc.txt")

    res = client.post("/tools/summarize", headers=headers, json={"book_id": other_book_id})
    assert res.status_code == 404

    client.delete(f"/books/{other_book_id}", headers=other_headers)


def test_summarize_document_mode_rejects_a_book_that_isnt_ready(client, llm_mock_headers):
    headers = llm_mock_headers
    user_id = _user_id("llm_mock_test_user")

    db = TestSessionLocal()
    try:
        book = main.Book(name="not_ready_for_summary.txt", user_id=user_id, status="needs_review")
        db.add(book)
        db.commit()
        book_id = book.id
    finally:
        db.close()

    res = client.post("/tools/summarize", headers=headers, json={"book_id": book_id})
    assert res.status_code == 400

    db = TestSessionLocal()
    try:
        db.query(main.Book).filter(main.Book.id == book_id).delete()
        db.commit()
    finally:
        db.close()


def test_summarize_document_mode_short_document_uses_exactly_one_ai_call(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    user_id = _user_id("llm_mock_test_user")

    db = TestSessionLocal()
    try:
        book = main.Book(name="short_summary_doc.txt", user_id=user_id, status="ready")
        db.add(book)
        db.commit()
        db.add(Page(book_id=book.id, page_number=1, chunk_number=1, content="A short document about bees."))
        db.commit()
        book_id = book.id
    finally:
        db.close()

    call_count = {"n": 0}

    def fake_generate_json(prompt, schema, system=None):
        call_count["n"] += 1
        return {"bullets": ["Bees are pollinators."]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.post("/tools/summarize", headers=headers, json={"book_id": book_id})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["parts"] == 1
    assert call_count["n"] == 1
    assert data["bullets"] == ["Bees are pollinators."]

    client.delete(f"/books/{book_id}", headers=headers)


def test_summarize_document_mode_long_document_uses_map_reduce_with_few_ai_calls(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    user_id = _user_id("llm_mock_test_user")

    # Comfortably over DOCUMENT_SUMMARIZE_PART_CHARS (12000) so this is
    # split into more than one part.
    chunk_text = ("lorem ipsum dolor sit amet " * 50).strip()

    db = TestSessionLocal()
    try:
        book = main.Book(name="long_summary_doc.txt", user_id=user_id, status="ready")
        db.add(book)
        db.commit()
        for i in range(10):
            db.add(Page(book_id=book.id, page_number=1, chunk_number=i + 1, content=chunk_text))
        db.commit()
        book_id = book.id
    finally:
        db.close()

    call_count = {"n": 0}

    def fake_generate_json(prompt, schema, system=None):
        call_count["n"] += 1
        return {"bullets": [f"Summary bullet {call_count['n']}."]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.post("/tools/summarize", headers=headers, json={"book_id": book_id})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["parts"] > 1
    # One AI call per part ("map"), plus exactly one final call that
    # combines them ("reduce") -- never one call per bullet, and never
    # unbounded as the document grows.
    assert call_count["n"] == data["parts"] + 1
    assert len(data["bullets"]) > 0

    client.delete(f"/books/{book_id}", headers=headers)


def test_summarize_document_mode_with_topic_narrows_to_relevant_chunks(client, llm_mock_headers, monkeypatch):
    import numpy as np
    import embeddings
    import llm as llm_module

    headers = llm_mock_headers
    user_id = _user_id("llm_mock_test_user")
    active_model = embeddings.active_model_name()

    db = TestSessionLocal()
    try:
        book = main.Book(name="mixed_topics_doc.txt", user_id=user_id, status="ready")
        db.add(book)
        db.commit()
        num_fillers = main.DOCUMENT_SUMMARIZE_TOPIC_TOP_K + 5
        for i in range(num_fillers):
            db.add(Page(
                book_id=book.id, page_number=1, chunk_number=i + 1,
                content=f"Irrelevant filler chunk number {i}.",
                embedding=json.dumps([0.0, 1.0]), embedding_model=active_model
            ))
        db.add(Page(
            book_id=book.id, page_number=2, chunk_number=num_fillers + 1,
            content="The only chunk about databases and relational tables.",
            embedding=json.dumps([1.0, 0.0]), embedding_model=active_model
        ))
        db.commit()
        book_id = book.id
    finally:
        db.close()

    monkeypatch.setattr(embeddings, "embed_query", lambda text: np.array([1.0, 0.0]))

    captured = {}

    def fake_generate_json(prompt, schema, system=None):
        captured["prompt"] = prompt
        return {"bullets": ["A summary point."]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.post("/tools/summarize", headers=headers, json={"book_id": book_id, "topic": "databases"})
    assert res.status_code == 200, res.text

    assert "databases and relational tables" in captured["prompt"]
    filler_mentions = captured["prompt"].count("Irrelevant filler chunk")
    assert filler_mentions < num_fillers  # the topic ranking excluded some fillers

    client.delete(f"/books/{book_id}", headers=headers)


# --- Fix round 3, item 1 (option B) + item 2 (level selector): the Tutor
# answers from notes first, but adds a separately-labelled general
# knowledge section instead of flatly refusing. ---
def test_tutor_returns_from_notes_and_general_knowledge_as_separate_fields(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "tutor_two_part_bees.txt")

    monkeypatch.setattr(
        llm_module, "generate_json",
        lambda prompt, schema, system=None: {
            "from_notes": "Bees pollinate plants [1].",
            "general_knowledge": "Bees also communicate via a 'waggle dance'."
        }
    )

    res = client.post("/tools/tutor", headers=headers, json={"question": "What do bees do?"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["answer"] == "Bees pollinate plants [1]."
    assert data["general_knowledge"] == "Bees also communicate via a 'waggle dance'."
    assert len(data["sources"]) == 1

    client.delete(f"/books/{book_id}", headers=headers)


def test_tutor_says_notes_dont_cover_this_when_nothing_relevant_found(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "tutor_rsa_bees.txt")

    monkeypatch.setattr(main, "retrieve", lambda *a, **kw: [])

    captured = {}

    def fake_generate_json(prompt, schema, system=None):
        captured["prompt"] = prompt
        # No sources were given -- the model has nothing to ground
        # "from_notes" in, so it leaves it empty and explains generally.
        return {
            "from_notes": "",
            "general_knowledge": "RSA relies on the difficulty of factoring large primes..."
        }

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.post(
        "/tools/tutor", headers=headers,
        json={"question": "Explain RSA at an advanced level with the mathematical steps.", "level": "advanced"}
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["answer"] == "Your notes don't cover this."
    assert data["general_knowledge"] == "RSA relies on the difficulty of factoring large primes..."
    assert data["sources"] == []
    # No sources were ever offered to the model for this question.
    assert "No matching sources" in captured["prompt"]

    client.delete(f"/books/{book_id}", headers=headers)


def test_tutor_defaults_to_intermediate_level(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "tutor_default_level_bees.txt")
    captured = {}

    def fake_generate_json(prompt, schema, system=None):
        captured["system"] = system
        return {"from_notes": "Bees pollinate plants [1].", "general_knowledge": ""}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.post("/tools/tutor", headers=headers, json={"question": "What do bees do?"})
    assert res.status_code == 200, res.text
    assert captured["system"] == main._tutor_system_instruction("intermediate")

    client.delete(f"/books/{book_id}", headers=headers)


def test_tutor_level_changes_the_system_instruction_wording(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "tutor_level_wording_bees.txt")
    captured = {}

    def fake_generate_json(prompt, schema, system=None):
        captured["system"] = system
        return {"from_notes": "Bees pollinate plants [1].", "general_knowledge": ""}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.post("/tools/tutor", headers=headers, json={"question": "What do bees do?", "level": "beginner"})
    assert res.status_code == 200, res.text
    assert captured["system"] == main._tutor_system_instruction("beginner")
    assert captured["system"] != main._tutor_system_instruction("advanced")
    assert "beginner-friendly" in captured["system"]

    client.delete(f"/books/{book_id}", headers=headers)


def test_tutor_only_shows_sources_the_from_notes_part_actually_cites(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    bees_book_id = _upload_bees_doc(client, headers, "tutor_cited_bees.txt")
    other_res = client.post(
        "/upload-book", headers=headers,
        files={"file": (
            "tutor_unrelated_subject.txt",
            b"Relational databases use primary and foreign keys for integrity.",
            "text/plain"
        )}
    )
    assert other_res.status_code == 202
    other_book_id = other_res.json()["book_id"]

    db = TestSessionLocal()
    try:
        bees_page = db.query(Page).filter(Page.book_id == bees_book_id).first()
        other_page = db.query(Page).filter(Page.book_id == other_book_id).first()
    finally:
        db.close()

    monkeypatch.setattr(main, "retrieve", lambda *a, **kw: [(0.9, bees_page), (0.58, other_page)])
    monkeypatch.setattr(
        llm_module, "generate_json",
        lambda prompt, schema, system=None: {"from_notes": "Bees pollinate plants [1].", "general_knowledge": ""}
    )

    res = client.post("/tools/tutor", headers=headers, json={"question": "What do bees do?"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert len(data["sources"]) == 1
    assert data["sources"][0]["book_name"] == "tutor_cited_bees.txt"

    client.delete(f"/books/{bees_book_id}", headers=headers)
    client.delete(f"/books/{other_book_id}", headers=headers)


# --- Resume round 3, item 2: a chunk whose Page row was deleted (e.g. by
# a re-index) between being looked up and being used must never 500 the
# whole chat/tutor request -- it's just dropped. ---
def test_chat_does_not_500_when_a_retrieved_page_was_deleted(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_deleted_page_bees.txt")

    db = TestSessionLocal()
    try:
        real_page = db.query(Page).filter(Page.book_id == book_id).first()
    finally:
        db.close()

    monkeypatch.setattr(main, "retrieve", lambda *a, **kw: [(0.9, real_page), (0.8, None)])
    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")

    res = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res.status_code == 200, res.text
    assert len(res.json()["sources"]) == 1

    client.delete(f"/books/{book_id}", headers=headers)


def test_tutor_does_not_500_when_a_retrieved_page_was_deleted(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "tutor_deleted_page_bees.txt")

    db = TestSessionLocal()
    try:
        real_page = db.query(Page).filter(Page.book_id == book_id).first()
    finally:
        db.close()

    monkeypatch.setattr(main, "retrieve", lambda *a, **kw: [(0.9, real_page), (0.8, None)])
    monkeypatch.setattr(
        llm_module, "generate_json",
        lambda prompt, schema, system=None: {"from_notes": "Bees pollinate plants [1].", "general_knowledge": ""}
    )

    res = client.post("/tools/tutor", headers=headers, json={"question": "What do bees do?"})
    assert res.status_code == 200, res.text
    assert len(res.json()["sources"]) == 1

    client.delete(f"/books/{book_id}", headers=headers)


# --- Fix round 3, item 1: Chat, quizzes and question papers must stay
# strict/notes-only -- unaffected by the Tutor's option-B changes. ---
def test_chat_and_quiz_prompts_are_unchanged_by_the_tutor_changes():
    assert main.CHAT_SYSTEM_INSTRUCTION == (
        "You are a helpful teaching assistant. Answer ONLY from the provided sources. "
        "Cite sources inline like [1]. If the sources do not contain the answer, reply "
        "exactly: 'The uploaded documents do not contain enough information for this "
        "question.' Use short headings and bullet points where helpful. Explain simply "
        f"for students. {main.MATH_PLAIN_TEXT_RULE}"
    )
    assert "general knowledge" not in main.CHAT_SYSTEM_INSTRUCTION.lower()
    assert "general knowledge" not in main.QUIZ_PROMPT_RULES.lower()
    # The Tutor's own system instruction is a genuinely different prompt --
    # proves /chat and /tools/tutor no longer share one instruction.
    assert main._tutor_system_instruction("intermediate") != main.CHAT_SYSTEM_INSTRUCTION


def test_chat_still_uses_its_own_unchanged_system_instruction(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_unchanged_prompt_bees.txt")
    captured = {}

    def fake_generate(prompt, system=None, temperature=0.3, max_tokens=1024):
        captured["system"] = system
        return "Bees pollinate plants [1]."

    monkeypatch.setattr(llm_module, "generate", fake_generate)

    res = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res.status_code == 200, res.text
    assert captured["system"] == main.CHAT_SYSTEM_INSTRUCTION

    client.delete(f"/books/{book_id}", headers=headers)


WATER_CYCLE_CONTENT = b"""The Water Cycle

The water cycle describes the continuous movement of water on, above, and below the surface of the Earth. Water evaporates from oceans, lakes, and rivers due to heat from the sun, turning into water vapor.

Condensation is the process by which water vapor cools and turns into tiny droplets, forming clouds. When enough droplets gather, precipitation falls back to Earth as rain, snow, sleet, or hail.

Plants release water vapor into the air through a process called transpiration, where water absorbed by roots evaporates from leaves. Groundwater is water stored underground in aquifers after infiltrating the soil."""


def _upload_water_cycle_doc(client, headers, filename="water_cycle.txt"):
    res = client.post(
        "/upload-book",
        headers=headers,
        files={"file": (filename, WATER_CYCLE_CONTENT, "text/plain")}
    )
    assert res.status_code == 202, res.text
    assert res.json()["status"] == "ready"  # JOBS_SYNC=true: already processed
    return res.json()["book_id"]


def test_quiz_retries_once_before_falling_back(client, llm_mock_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = llm_mock_headers
    book_id = _upload_water_cycle_doc(client, headers, "quiz_retry.txt")

    quiz_questions = [
        {
            "id": 1, "type": "short_answer", "bloom_level": "understand",
            "question": "What causes water to evaporate?",
            "correctAnswer": "Heat from the sun.",
            "explanation": "Explained in source 1.", "source_index": 1
        },
        {
            "id": 2, "type": "long_answer", "bloom_level": "analyze",
            "question": "Describe condensation.",
            "correctAnswer": "Water vapor cools into droplets.",
            "explanation": "Explained in source 1.", "source_index": 1
        },
        {
            "id": 3, "type": "scenario", "bloom_level": "apply",
            "question": "A hiker sees clouds forming overhead. What process is at work?",
            "correctAnswer": "Condensation.",
            "explanation": "Explained in source 1.", "source_index": 1
        },
    ]

    quiz_call_count = {"n": 0}
    classifier_call_count = {"n": 0}

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            classifier_call_count["n"] += 1
            # The checker agrees with every intended level -- no mismatch,
            # no regeneration, so the retry-count assertion below stays clean.
            return {
                "items": [
                    {"id": i, "level": q["bloom_level"]}
                    for i, q in enumerate(quiz_questions, start=1)
                ]
            }

        quiz_call_count["n"] += 1
        if quiz_call_count["n"] == 1:
            return {"questions": []}  # first attempt: nothing usable
        return {"questions": quiz_questions}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    # Request exactly the 3 levels fake_generate_json fills (one each) --
    # otherwise the Phase 4B top-up step would (correctly) make an extra
    # call for the other three default levels, which isn't what this test
    # is about.
    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "water cycle", "levels": "understand,apply,analyze", "count": 3}
    )
    assert res.status_code == 200
    data = res.json()
    assert len(data["questions"]) == 3
    assert quiz_call_count["n"] == 2  # exactly one retry happened
    assert classifier_call_count["n"] == 1
    assert all(q["bloom_check"] == "verified" for q in data["questions"])

    client.delete(f"/books/{book_id}", headers=headers)


def test_quiz_falls_back_to_hybrid_generator_when_gemini_yields_too_few(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_water_cycle_doc(client, headers, "quiz_fallback.txt")

    # Gemini returns no usable questions on both the initial attempt and
    # the retry -- the route must fall back to the local hybrid generator
    # rather than returning an empty or broken quiz.
    monkeypatch.setattr(
        llm_module, "generate_json",
        lambda prompt, schema, system=None: {"questions": []}
    )

    res = client.get("/generate-quiz", headers=headers, params={"topic": "water cycle"})
    assert res.status_code == 200
    data = res.json()
    assert len(data["questions"]) >= 3
    assert data["quiz"]  # non-empty legacy text format too

    client.delete(f"/books/{book_id}", headers=headers)


def test_quiz_returns_503_on_llm_unavailable(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_water_cycle_doc(client, headers, "quiz_busy.txt")

    def raise_unavailable(*a, **kw):
        raise llm_module.LLMUnavailableError("boom")

    monkeypatch.setattr(llm_module, "generate_json", raise_unavailable)

    res = client.get("/generate-quiz", headers=headers, params={"topic": "water cycle"})
    assert res.status_code == 503
    assert res.json()["detail"] == "AI service is busy. Please try again in a minute."

    client.delete(f"/books/{book_id}", headers=headers)


# -----------------------------
# PHASE 3A: BACKGROUND PROCESSING
# -----------------------------
def test_upload_with_no_extractable_text_ends_failed(client, phase3a_headers):
    import jobs

    headers = phase3a_headers

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"file": ("blank.txt", b"   ", "text/plain")}
    )
    assert res.status_code == 202
    data = res.json()
    assert data["status"] == "failed"  # JOBS_SYNC=true: already processed
    book_id = data["book_id"]

    status_res = client.get(f"/books/{book_id}/status", headers=headers)
    assert status_res.status_code == 200
    assert status_res.json()["status"] == "failed"
    assert status_res.json()["error"] == jobs.NO_READABLE_TEXT_ERROR


def test_book_status_and_retry_require_ownership(client, phase3a_headers, phase3a_other_headers):
    headers_owner = phase3a_headers
    headers_other = phase3a_other_headers

    book_id = _upload_bees_doc(client, headers_owner, "status_bees.txt")

    res = client.get(f"/books/{book_id}/status", headers=headers_other)
    assert res.status_code == 404

    res = client.post(f"/books/{book_id}/retry", headers=headers_other)
    assert res.status_code == 404

    res = client.get(f"/books/{book_id}/status", headers=headers_owner)
    assert res.status_code == 200
    assert res.json()["status"] == "ready"

    client.delete(f"/books/{book_id}", headers=headers_owner)


def test_book_file_streams_original_with_correct_content_type(client, phase3a_headers, phase3a_other_headers):
    headers_owner = phase3a_headers
    headers_other = phase3a_other_headers

    book_id = _upload_bees_doc(client, headers_owner, "original_bees.txt")

    # Owner can download -- correct content type, attachment (txt isn't
    # browser-renderable inline).
    res = client.get(f"/books/{book_id}/file", headers=headers_owner)
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/plain")
    assert "attachment" in res.headers["content-disposition"]
    assert res.content == BEES_CONTENT

    # A non-owner gets 404 -- existence isn't leaked.
    res = client.get(f"/books/{book_id}/file", headers=headers_other)
    assert res.status_code == 404

    client.delete(f"/books/{book_id}", headers=headers_owner)


def test_book_file_inline_for_pdf(client, phase3a_headers, monkeypatch):
    import document_parsers

    headers = phase3a_headers
    monkeypatch.setattr(document_parsers, "parse_pdf", lambda f: [
        {"page_number": 1, "content": "Plenty of real extracted text so no OCR is needed here at all."},
    ])

    pdf_bytes = b"not a real pdf -- parse_pdf is mocked"
    res = client.post(
        "/upload-book",
        headers=headers,
        files={"file": ("notes.pdf", pdf_bytes, "application/pdf")}
    )
    assert res.status_code == 202
    data = res.json()
    assert data["status"] == "ready"
    book_id = data["book_id"]

    res = client.get(f"/books/{book_id}/file", headers=headers)
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    assert "inline" in res.headers["content-disposition"]
    assert res.content == pdf_bytes

    client.delete(f"/books/{book_id}", headers=headers)


def test_book_file_404_when_no_original_saved(client, phase3a_headers):
    headers = phase3a_headers
    book_id = _upload_bees_doc(client, headers, "nofile_bees.txt")

    # Simplest reliable way to simulate "upload folder lost": delete the
    # book's saved original file(s) straight off disk, then ask for /file.
    import glob as glob_module
    from models import Book as BookModel
    db = TestSessionLocal()
    try:
        user_id = db.query(BookModel).filter(BookModel.id == book_id).first().user_id
    finally:
        db.close()

    for path in glob_module.glob(str(TEST_UPLOAD_DIR / str(user_id) / str(book_id) / "original.*")):
        os.remove(path)

    res = client.get(f"/books/{book_id}/file", headers=headers)
    assert res.status_code == 404

    client.delete(f"/books/{book_id}", headers=headers)


def test_book_pages_endpoint_returns_pages_in_order(client, phase3a_headers, monkeypatch):
    import document_parsers

    headers = phase3a_headers
    monkeypatch.setattr(document_parsers, "parse_pdf", lambda f: [
        {"page_number": 1, "content": "First page has plenty of real extracted text, well past the OCR threshold."},
        {"page_number": 2, "content": "Second page also has plenty of real extracted text, past that threshold."},
        {"page_number": 3, "content": "Third page likewise has plenty of real extracted text, past the threshold."},
    ])

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"file": ("ordered.pdf", b"mocked", "application/pdf")}
    )
    assert res.status_code == 202
    book_id = res.json()["book_id"]

    res = client.get(f"/books/{book_id}/pages", headers=headers)
    assert res.status_code == 200
    pages = res.json()
    assert [p["page_number"] for p in pages] == [1, 2, 3]
    assert pages[0]["extracted_text"].startswith("First page")
    assert pages[1]["extracted_text"].startswith("Second page")
    assert pages[2]["extracted_text"].startswith("Third page")

    client.delete(f"/books/{book_id}", headers=headers)


def test_retry_reprocesses_failed_book_to_ready(client, phase3a_headers, monkeypatch):
    import embeddings
    import jobs

    headers = phase3a_headers

    # The autouse fake, captured here so the wrapper below can fall through
    # to it once "should_fail" flips off.
    fake_embed_documents = embeddings.embed_documents
    state = {"should_fail": True}

    def flaky_embed_documents(texts, max_wait_seconds=None, on_batch_done=None):
        if state["should_fail"]:
            raise embeddings.EmbeddingServiceBusyError("busy")
        return fake_embed_documents(texts, max_wait_seconds=max_wait_seconds, on_batch_done=on_batch_done)

    monkeypatch.setattr(embeddings, "embed_documents", flaky_embed_documents)

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"file": ("retry_bees.txt", BEES_CONTENT, "text/plain")}
    )
    assert res.status_code == 202
    data = res.json()
    assert data["status"] == "failed"
    book_id = data["book_id"]

    status_res = client.get(f"/books/{book_id}/status", headers=headers)
    assert status_res.json()["error"] == jobs.EMBEDDING_BUSY_ERROR

    # The original content was always fine -- only the embedding call was
    # failing. Once that clears, retrying should succeed using the same
    # saved file (no new upload).
    state["should_fail"] = False
    retry_res = client.post(f"/books/{book_id}/retry", headers=headers)
    assert retry_res.status_code == 202
    assert retry_res.json()["status"] == "ready"

    status_res2 = client.get(f"/books/{book_id}/status", headers=headers)
    data2 = status_res2.json()
    assert data2["status"] == "ready"
    assert data2["error"] is None
    assert data2["pages_total"] == data2["pages_done"] > 0

    client.delete(f"/books/{book_id}", headers=headers)


def test_retry_rejects_a_book_that_is_not_failed(client, phase3a_headers):
    headers = phase3a_headers

    book_id = _upload_bees_doc(client, headers, "notfailed_bees.txt")

    res = client.post(f"/books/{book_id}/retry", headers=headers)
    assert res.status_code == 400

    client.delete(f"/books/{book_id}", headers=headers)


def test_delete_book_removes_upload_folder(client, phase3a_headers):
    headers = phase3a_headers

    book_id = _upload_bees_doc(client, headers, "folder_bees.txt")

    matching_dirs = list(Path(TEST_UPLOAD_DIR).glob(f"*/{book_id}"))
    assert len(matching_dirs) == 1
    book_dir = matching_dirs[0]
    assert list(book_dir.glob("original.*"))  # the saved original file is there

    res = client.delete(f"/books/{book_id}", headers=headers)
    assert res.status_code == 200
    assert not book_dir.exists()


def test_interrupted_processing_books_become_failed_on_startup():
    # Simulates a server restart finding a book stuck mid-upload from a
    # worker thread that no longer exists -- main._fail_interrupted_books()
    # is the same function the real lifespan calls on startup.
    db = TestSessionLocal()
    try:
        book = main.Book(name="interrupted.txt", user_id=None, status="processing")
        db.add(book)
        db.commit()
        db.refresh(book)
        book_id = book.id

        failed_count = main._fail_interrupted_books(db)
        assert failed_count >= 1

        db.refresh(book)
        assert book.status == "failed"
        assert book.error == "Processing was interrupted. Please re-upload."
    finally:
        db.query(main.Book).filter(main.Book.id == book_id).delete()
        db.commit()
        db.close()


# -----------------------------
# PHASE 3B: OCR
# -----------------------------
def _make_test_image_bytes(color=(200, 40, 40), size=(20, 20), fmt="PNG"):
    from PIL import Image
    import io
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _get_document_pages(book_id):
    db = TestSessionLocal()
    try:
        rows = db.query(DocumentPage).filter(
            DocumentPage.book_id == book_id
        ).order_by(DocumentPage.page_number).all()
        return [
            {"page_number": r.page_number, "extracted_text": r.extracted_text,
             "method": r.method, "review_status": r.review_status}
            for r in rows
        ]
    finally:
        db.close()


def _get_pages(book_id):
    db = TestSessionLocal()
    try:
        return db.query(Page).filter(Page.book_id == book_id).all()
    finally:
        db.close()


def test_pdf_mixed_text_and_scanned_pages(client, phase3a_headers, monkeypatch):
    import document_parsers
    import llm as llm_module
    import ocr as ocr_module

    headers = phase3a_headers

    monkeypatch.setattr(document_parsers, "parse_pdf", lambda f: [
        {"page_number": 1, "content": "A" * 100},  # plenty of real text -> stays "text"
        {"page_number": 2, "content": "hi"},         # far below OCR_MIN_CHARS -> OCR'd
    ])
    monkeypatch.setattr(ocr_module, "render_pdf_page_to_png", lambda path, page_index: _make_test_image_bytes())
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Transcribed handwriting.")

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"file": ("scan.pdf", b"not a real pdf -- parse_pdf is mocked", "application/pdf")}
    )
    assert res.status_code == 202
    data = res.json()
    book_id = data["book_id"]
    # review_ocr defaults to True -- the OCR'd page needs review, so the
    # whole book stops at "needs_review" (JOBS_SYNC=true already ran this).
    assert data["status"] == "needs_review"

    status_res = client.get(f"/books/{book_id}/status", headers=headers)
    status_data = status_res.json()
    assert status_data["status"] == "needs_review"
    assert status_data["source_type"] == "mixed"  # one text page + one OCR'd page

    doc_pages = _get_document_pages(book_id)
    assert len(doc_pages) == 2
    assert doc_pages[0]["method"] == "text"
    assert doc_pages[0]["review_status"] == "auto_approved"
    assert doc_pages[1]["method"] == "ocr"
    assert doc_pages[1]["review_status"] == "needs_review"
    assert doc_pages[1]["extracted_text"] == "Transcribed handwriting."

    # Nothing is chunked/embedded while any page still needs review.
    assert _get_pages(book_id) == []


def test_pdf_ocr_processes_pages_one_by_one_not_all_at_once(client, phase3a_headers, monkeypatch):
    """
    Phase 7C item 6: a scanned PDF's pages must be rendered and OCR'd one
    at a time -- not every page rendered up front and only then OCR'd --
    otherwise memory for a large multi-page scan would scale with page
    count (confirmed empirically while measuring this: an earlier version
    held the whole file in memory twice and reopened/reparsed it once per
    page). Verified by logging each render/save/OCR call in order and
    asserting they strictly interleave render(1), save(1), ocr(1),
    render(2), save(2), ocr(2), ... -- never two renders (or saves) back
    to back, which is what "all pages rendered before any are OCR'd" (or
    saved, or any other batching that holds more than one page's image at
    once) would produce instead.
    """
    import document_parsers
    import llm as llm_module
    import ocr as ocr_module
    import storage as storage_module

    headers = phase3a_headers
    num_pages = 5

    monkeypatch.setattr(document_parsers, "parse_pdf", lambda f: [
        {"page_number": i, "content": "x"} for i in range(1, num_pages + 1)  # all far below OCR_MIN_CHARS
    ])

    call_log = []
    real_render = ocr_module.render_pdf_page_to_png
    real_save = storage_module.storage.save

    def spy_render(pdf_path_or_bytes, page_index, dpi=ocr_module.OCR_RENDER_DPI):
        call_log.append(("render", page_index))
        return _make_test_image_bytes()

    def spy_save(key, data, content_type=None):
        # Only a page image's own save belongs in this sequence -- the
        # original upload is saved once, up front, before any page is
        # even looked at, which isn't part of the one-page-at-a-time
        # question this test is actually asking.
        if "/pages/" in key:
            call_log.append(("save", key))
        return real_save(key, data, content_type=content_type)

    def spy_read_image(image_bytes, mime_type, max_wait_seconds=None):
        call_log.append(("ocr", None))
        return "Some note."

    monkeypatch.setattr(ocr_module, "render_pdf_page_to_png", spy_render)
    monkeypatch.setattr(storage_module.storage, "save", spy_save)
    monkeypatch.setattr(llm_module, "read_image", spy_read_image)

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"file": ("one_by_one.pdf", b"not a real pdf -- parse_pdf is mocked", "application/pdf")}
    )
    assert res.status_code == 202, res.text
    assert res.json()["status"] in ("ready", "needs_review")

    kinds = [kind for kind, _ in call_log]
    assert kinds == ["render", "save", "ocr"] * num_pages, (
        f"expected strictly interleaved render/save/ocr per page, got: {kinds}"
    )

    client.delete(f"/books/{res.json()['book_id']}", headers=headers)


def test_typed_pdf_with_headers_code_and_table_goes_straight_to_ready_no_ocr(client, phase3a_headers, monkeypatch):
    """
    Problem log row 1 (SERIOUS): a typed PDF with a real text layer --
    plus a running header/footer, code blocks, bullets and a table -- was
    going through Gemini vision OCR and landing on "needs_review" instead
    of using its own text layer straight to "ready". Builds a REAL PDF
    with reportlab (not a mocked parse_pdf) so this exercises document_
    parsers.parse_pdf's actual text extraction, not just the orchestration
    around it. llm.read_image/ocr.render_pdf_page_to_png are mocked only
    to fail the test loudly if either is ever called -- neither should be.
    """
    import llm as llm_module
    import ocr as ocr_module
    from test_document_parsers import _build_typed_notes_pdf, HEADER_TEXT

    headers = phase3a_headers

    def fail_if_called(*args, **kwargs):
        pytest.fail("OCR should never run for a fully typed PDF")

    monkeypatch.setattr(llm_module, "read_image", fail_if_called)
    monkeypatch.setattr(ocr_module, "render_pdf_page_to_png", fail_if_called)

    pdf_bytes = _build_typed_notes_pdf()
    res = client.post(
        "/upload-book", headers=headers,
        files={"file": ("typed_notes.pdf", pdf_bytes, "application/pdf")}
    )
    assert res.status_code == 202, res.text
    book_id = res.json()["book_id"]
    assert res.json()["status"] == "ready", res.text

    status_data = client.get(f"/books/{book_id}/status", headers=headers).json()
    assert status_data["status"] == "ready"
    assert status_data["source_type"] == "text"

    doc_pages = _get_document_pages(book_id)
    assert doc_pages, "expected at least one DocumentPage row"
    assert all(p["method"] == "text" for p in doc_pages)
    assert all(p["review_status"] == "auto_approved" for p in doc_pages)
    assert all(HEADER_TEXT not in (p["extracted_text"] or "") for p in doc_pages)

    pages = _get_pages(book_id)
    assert any("Concept | Example | Notes" in p.content for p in pages), (
        "expected the table's pipe-joined rows to be present in the indexed text"
    )

    client.delete(f"/books/{book_id}", headers=headers)


def test_mixed_pdf_image_only_page_triggers_ocr_for_that_page_only(client, phase3a_headers, monkeypatch):
    """A typed page plus one page with no text layer at all: only the text-free page should be sent to OCR."""
    import llm as llm_module
    import ocr as ocr_module
    from test_document_parsers import _build_pdf_with_blank_last_page

    headers = phase3a_headers

    ocr_calls = []

    def spy_render(path, page_index, dpi=ocr_module.OCR_RENDER_DPI):
        ocr_calls.append(page_index)
        return _make_test_image_bytes()

    monkeypatch.setattr(ocr_module, "render_pdf_page_to_png", spy_render)
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "OCR'd text.")

    pdf_bytes = _build_pdf_with_blank_last_page()
    res = client.post(
        "/upload-book", headers=headers,
        files={"file": ("mixed.pdf", pdf_bytes, "application/pdf")}
    )
    assert res.status_code == 202, res.text
    book_id = res.json()["book_id"]

    assert len(ocr_calls) == 1, f"expected OCR for exactly one page, got calls for pages: {ocr_calls}"

    doc_pages = _get_document_pages(book_id)
    assert len(doc_pages) == 2
    assert doc_pages[0]["method"] == "text"
    assert doc_pages[1]["method"] == "ocr"
    assert doc_pages[1]["extracted_text"] == "OCR'd text."

    client.delete(f"/books/{book_id}", headers=headers)


def test_multiple_images_become_one_book_in_order(client, phase3a_headers, monkeypatch):
    import llm as llm_module

    headers = phase3a_headers

    call_order = []

    def fake_read_image(image_bytes, mime_type, max_wait_seconds=None):
        call_order.append(image_bytes)
        return f"Page text #{len(call_order)}"

    monkeypatch.setattr(llm_module, "read_image", fake_read_image)

    images = [
        ("page_a.png", _make_test_image_bytes(color=(10, 10, 10)), "image/png"),
        ("page_b.png", _make_test_image_bytes(color=(20, 20, 20)), "image/png"),
        ("page_c.png", _make_test_image_bytes(color=(30, 30, 30)), "image/png"),
    ]

    res = client.post(
        "/upload-book",
        headers=headers,
        files=[("files", img) for img in images],
        data={"review_ocr": "false"}
    )
    assert res.status_code == 202
    data = res.json()
    book_id = data["book_id"]
    assert data["status"] == "ready"  # review_ocr=false -- no review gate

    doc_pages = _get_document_pages(book_id)
    assert len(doc_pages) == 3
    assert [p["page_number"] for p in doc_pages] == [1, 2, 3]
    assert [p["method"] for p in doc_pages] == ["ocr", "ocr", "ocr"]
    assert [p["review_status"] for p in doc_pages] == ["auto_approved"] * 3
    # The three images were OCR'd in submission order, not some other order.
    assert doc_pages[0]["extracted_text"] == "Page text #1"
    assert doc_pages[1]["extracted_text"] == "Page text #2"
    assert doc_pages[2]["extracted_text"] == "Page text #3"

    assert len(_get_pages(book_id)) >= 1  # chunked + embedded since all pages were auto-approved

    client.delete(f"/books/{book_id}", headers=headers)


def test_heic_image_extension_is_accepted(client, phase3a_headers, monkeypatch):
    import llm as llm_module
    import ocr as ocr_module

    headers = phase3a_headers

    # A real .heic file isn't needed to prove the upload path accepts the
    # extension -- prepare_image_for_ocr (which would otherwise need to
    # actually decode it) is mocked out here too.
    monkeypatch.setattr(ocr_module, "prepare_image_for_ocr", lambda raw_bytes: _make_test_image_bytes())
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Handwritten note.")

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"files": ("photo.heic", b"not real heic bytes -- prepare_image_for_ocr is mocked", "image/heic")},
        data={"review_ocr": "false"}
    )
    assert res.status_code == 202
    assert res.json()["status"] == "ready"

    client.delete(f"/books/{res.json()['book_id']}", headers=headers)


def test_review_ocr_true_leaves_needs_review_with_no_pages(client, phase3a_headers, monkeypatch):
    import llm as llm_module

    headers = phase3a_headers
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Some note.")

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"files": ("note.png", _make_test_image_bytes(), "image/png")},
        data={"review_ocr": "true"}
    )
    assert res.status_code == 202
    book_id = res.json()["book_id"]
    assert res.json()["status"] == "needs_review"
    assert _get_pages(book_id) == []
    assert _get_document_pages(book_id)[0]["review_status"] == "needs_review"


def test_review_ocr_false_processes_straight_to_ready(client, phase3a_headers, monkeypatch):
    import llm as llm_module

    headers = phase3a_headers
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Some note.")

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"files": ("note.png", _make_test_image_bytes(), "image/png")},
        data={"review_ocr": "false"}
    )
    assert res.status_code == 202
    book_id = res.json()["book_id"]
    assert res.json()["status"] == "ready"
    assert len(_get_pages(book_id)) >= 1
    assert _get_document_pages(book_id)[0]["review_status"] == "auto_approved"

    client.delete(f"/books/{book_id}", headers=headers)


def test_illegible_ocr_text_is_kept(client, phase3a_headers, monkeypatch):
    import llm as llm_module

    headers = phase3a_headers
    monkeypatch.setattr(
        llm_module, "read_image",
        lambda image_bytes, mime_type, max_wait_seconds=None: "Dear [illegible], see you soon."
    )

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"files": ("note.png", _make_test_image_bytes(), "image/png")},
        data={"review_ocr": "false"}
    )
    assert res.status_code == 202
    book_id = res.json()["book_id"]

    pages = _get_pages(book_id)
    assert any("[illegible]" in p.content for p in pages)

    client.delete(f"/books/{book_id}", headers=headers)


def test_ocr_fails_with_friendly_message_on_local_provider(client, phase3a_headers, monkeypatch):
    import llm as llm_module

    headers = phase3a_headers
    monkeypatch.setattr(llm_module, "_provider", lambda: "local")

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"files": ("note.png", _make_test_image_bytes(), "image/png")},
        data={"review_ocr": "false"}
    )
    assert res.status_code == 202
    book_id = res.json()["book_id"]
    assert res.json()["status"] == "failed"

    status_res = client.get(f"/books/{book_id}/status", headers=headers)
    assert status_res.json()["error"] == "Reading scanned or handwritten pages needs the Gemini provider."


def test_max_ocr_pages_enforced(client, phase3a_headers, monkeypatch):
    headers = phase3a_headers
    monkeypatch.setattr(main, "MAX_OCR_PAGES", 2)

    images = [
        ("p1.png", _make_test_image_bytes(), "image/png"),
        ("p2.png", _make_test_image_bytes(), "image/png"),
        ("p3.png", _make_test_image_bytes(), "image/png"),
    ]
    res = client.post(
        "/upload-book",
        headers=headers,
        files=[("files", img) for img in images]
    )
    assert res.status_code == 400
    assert "limit is 2" in res.json()["detail"]


# -----------------------------
# PHASE 3C: OCR REVIEW
# -----------------------------
def test_review_endpoints_require_ownership(client, phase3a_headers, phase3a_other_headers, monkeypatch):
    import llm as llm_module

    headers_owner = phase3a_headers
    headers_other = phase3a_other_headers
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Some note.")

    res = client.post(
        "/upload-book",
        headers=headers_owner,
        files={"files": ("ownership_note.png", _make_test_image_bytes(), "image/png")},
        data={"review_ocr": "true"}
    )
    book_id = res.json()["book_id"]
    assert res.json()["status"] == "needs_review"

    assert client.get(f"/books/{book_id}/pages", headers=headers_other).status_code == 404
    assert client.get(f"/books/{book_id}/pages/1/image", headers=headers_other).status_code == 404
    assert client.put(
        f"/books/{book_id}/pages/1", headers=headers_other, json={"extracted_text": "hijacked"}
    ).status_code == 404
    assert client.post(f"/books/{book_id}/pages/1/approve", headers=headers_other).status_code == 404
    assert client.post(f"/books/{book_id}/approve-all", headers=headers_other).status_code == 404
    assert client.post(f"/books/{book_id}/pages/1/reread", headers=headers_other).status_code == 404

    owner_res = client.get(f"/books/{book_id}/pages", headers=headers_owner)
    assert owner_res.status_code == 200
    assert len(owner_res.json()) == 1

    client.delete(f"/books/{book_id}", headers=headers_owner)


def test_page_image_path_traversal_is_blocked(client, phase3a_headers, monkeypatch):
    import llm as llm_module

    headers = phase3a_headers
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Some note.")

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"files": ("traversal_note.png", _make_test_image_bytes(), "image/png")},
        data={"review_ocr": "true"}
    )
    book_id = res.json()["book_id"]

    # Simulate a corrupted/malicious image_path pointing outside this book's
    # own upload folder -- the endpoint must refuse to serve it regardless
    # of what's stored in the database.
    db = TestSessionLocal()
    try:
        outside_path = os.path.abspath(__file__)  # a real file, just not inside any book's upload folder
        db.query(DocumentPage).filter(DocumentPage.book_id == book_id).update({"image_path": outside_path})
        db.commit()
    finally:
        db.close()

    res2 = client.get(f"/books/{book_id}/pages/1/image", headers=headers)
    assert res2.status_code == 404

    client.delete(f"/books/{book_id}", headers=headers)


def test_edit_and_approve_page_ends_ready_with_edited_text(client, phase3a_headers, monkeypatch):
    import llm as llm_module

    headers = phase3a_headers
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Original OCR text.")

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"files": ("edit_approve_note.png", _make_test_image_bytes(), "image/png")},
        data={"review_ocr": "true"}
    )
    book_id = res.json()["book_id"]
    assert res.json()["status"] == "needs_review"

    edit_res = client.put(
        f"/books/{book_id}/pages/1", headers=headers,
        json={"extracted_text": "Corrected handwriting text."}
    )
    assert edit_res.status_code == 200
    assert edit_res.json()["review_status"] == "needs_review"  # editing a still-pending page doesn't change its status

    approve_res = client.post(f"/books/{book_id}/pages/1/approve", headers=headers)
    assert approve_res.status_code == 200
    data = approve_res.json()
    assert data["pages_remaining"] == 0
    assert data["status"] == "ready"  # JOBS_SYNC=true -- the indexing job already ran inline

    pages = _get_pages(book_id)
    assert len(pages) >= 1
    assert any("Corrected handwriting text." in p.content for p in pages)

    client.delete(f"/books/{book_id}", headers=headers)


def test_approve_all_pages(client, phase3a_headers, monkeypatch):
    import llm as llm_module

    headers = phase3a_headers
    call_count = {"n": 0}

    def fake_read_image(image_bytes, mime_type, max_wait_seconds=None):
        call_count["n"] += 1
        return f"Page {call_count['n']} text."

    monkeypatch.setattr(llm_module, "read_image", fake_read_image)

    images = [
        ("approve_all_p1.png", _make_test_image_bytes(color=(1, 1, 1)), "image/png"),
        ("approve_all_p2.png", _make_test_image_bytes(color=(2, 2, 2)), "image/png"),
    ]
    res = client.post(
        "/upload-book",
        headers=headers,
        files=[("files", img) for img in images],
        data={"review_ocr": "true"}
    )
    book_id = res.json()["book_id"]
    assert res.json()["status"] == "needs_review"

    approve_all_res = client.post(f"/books/{book_id}/approve-all", headers=headers)
    assert approve_all_res.status_code == 200
    data = approve_all_res.json()
    assert data["pages_remaining"] == 0
    assert data["status"] == "ready"

    doc_pages = _get_document_pages(book_id)
    assert len(doc_pages) == 2
    assert all(p["review_status"] == "approved" for p in doc_pages)
    assert len(_get_pages(book_id)) >= 1

    client.delete(f"/books/{book_id}", headers=headers)


def test_reread_page_runs_ocr_again_and_reopens_ready_book(client, phase3a_headers, monkeypatch):
    import llm as llm_module

    headers = phase3a_headers
    responses = {"text": "First OCR pass."}
    monkeypatch.setattr(
        llm_module, "read_image",
        lambda image_bytes, mime_type, max_wait_seconds=None: responses["text"]
    )

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"files": ("reread_note.png", _make_test_image_bytes(), "image/png")},
        data={"review_ocr": "false"}  # auto-approved straight to ready, to also exercise the reopen-to-needs_review path
    )
    book_id = res.json()["book_id"]
    assert res.json()["status"] == "ready"

    responses["text"] = "Second OCR pass (re-read)."
    reread_res = client.post(f"/books/{book_id}/pages/1/reread", headers=headers)
    assert reread_res.status_code == 202
    data = reread_res.json()
    assert data["review_status"] == "needs_review"
    assert data["status"] == "needs_review"  # the book was "ready" -- reopened by the reread

    pages_res = client.get(f"/books/{book_id}/pages", headers=headers)
    page1 = next(p for p in pages_res.json() if p["page_number"] == 1)
    assert page1["review_status"] == "needs_review"
    assert page1["extracted_text"] == "Second OCR pass (re-read)."  # JOBS_SYNC=true -- the reread job already ran inline

    client.delete(f"/books/{book_id}", headers=headers)


def test_editing_ready_book_reindexes_only_that_book(client, phase3a_headers, monkeypatch):
    import llm as llm_module

    headers = phase3a_headers
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Initial text about bees.")

    res_a = client.post(
        "/upload-book",
        headers=headers,
        files={"files": ("reindex_note.png", _make_test_image_bytes(color=(5, 5, 5)), "image/png")},
        data={"review_ocr": "false"}
    )
    book_a_id = res_a.json()["book_id"]
    assert res_a.json()["status"] == "ready"

    book_b_id = _upload_bees_doc(client, headers, "reindex_unrelated_bees.txt")
    pages_b_before_ids = {p.id for p in _get_pages(book_b_id)}
    assert pages_b_before_ids

    edit_res = client.put(
        f"/books/{book_a_id}/pages/1", headers=headers,
        json={"extracted_text": "Updated text about wasps."}
    )
    assert edit_res.status_code == 200
    assert edit_res.json()["review_status"] == "needs_review"
    assert edit_res.json()["status"] == "needs_review"

    assert client.get(f"/books/{book_a_id}/status", headers=headers).json()["status"] == "needs_review"
    # Book B is completely untouched by editing book A.
    assert client.get(f"/books/{book_b_id}/status", headers=headers).json()["status"] == "ready"
    assert {p.id for p in _get_pages(book_b_id)} == pages_b_before_ids

    approve_res = client.post(f"/books/{book_a_id}/pages/1/approve", headers=headers)
    assert approve_res.json()["status"] == "ready"

    pages_a_after = _get_pages(book_a_id)
    assert any("Updated text about wasps." in p.content for p in pages_a_after)
    assert not any("Initial text about bees." in p.content for p in pages_a_after)  # old Pages replaced, not appended

    client.delete(f"/books/{book_a_id}", headers=headers)
    client.delete(f"/books/{book_b_id}", headers=headers)


# -----------------------------
# SESSION EXPIRY: /refresh-token
# -----------------------------
def test_refresh_token_returns_new_token_with_later_expiry(client, phase3a_headers):
    import time as time_module
    from jose import jwt as jose_jwt

    headers = phase3a_headers
    old_token = headers["Authorization"].split(" ", 1)[1]
    old_exp = jose_jwt.get_unverified_claims(old_token)["exp"]

    # A real clock tick so the new token's exp (computed from "now" +
    # ACCESS_TOKEN_EXPIRE_MINUTES) lands strictly later than the old one's,
    # not just tied to the same second.
    time_module.sleep(1.1)

    res = client.post("/refresh-token", headers=headers)
    assert res.status_code == 200
    data = res.json()
    assert "access_token" in data
    assert data["token_type"] == "bearer"

    new_exp = jose_jwt.get_unverified_claims(data["access_token"])["exp"]
    assert new_exp > old_exp


def test_refresh_token_rejects_expired_token(client):
    import os
    from datetime import datetime, timedelta, timezone
    from jose import jwt as jose_jwt

    expired_token = jose_jwt.encode(
        {"sub": "nonexistent_refresh_test_user", "exp": datetime.now(timezone.utc) - timedelta(minutes=5)},
        os.environ["SECRET_KEY"],
        algorithm="HS256"
    )

    res = client.post("/refresh-token", headers={"Authorization": f"Bearer {expired_token}"})
    assert res.status_code == 401


# -----------------------------
# PHASE 3 FIX: "DOCUMENTS STILL PENDING" MESSAGE
# -----------------------------
def test_pending_message_shown_when_documents_not_ready(client, phase3a_headers, monkeypatch):
    import llm as llm_module

    headers = phase3a_headers
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Some note.")

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"files": ("pending_message_note.png", _make_test_image_bytes(), "image/png")},
        data={"review_ocr": "true"}
    )
    book_id = res.json()["book_id"]
    assert res.json()["status"] == "needs_review"  # has a document, but it isn't "ready"

    expected = "Your documents are still being processed or waiting for review."

    assert client.get("/chat", headers=headers, params={"question": "anything"}).json()["message"] == expected
    assert client.post("/tools/tutor", headers=headers, json={"question": "anything"}).json()["message"] == expected
    assert client.get("/semantic-search", headers=headers, params={"query": "anything"}).json()["message"] == expected
    assert client.post("/tools/flashcards", headers=headers, json={"topic": "anything"}).json()["message"] == expected
    assert client.get("/generate-quiz", headers=headers, params={"topic": "anything"}).json()["quiz"] == expected

    client.delete(f"/books/{book_id}", headers=headers)


def test_no_documents_message_unchanged_when_user_has_none(client, phase3a_other_headers):
    # phase3a_other_headers is only ever used elsewhere as the "other user"
    # checking a 404 on someone else's book -- it never uploads one of its
    # own, so it reliably has zero books here without needing (and burning
    # the register-rate-limit budget on) yet another throwaway account.
    headers = phase3a_other_headers

    assert client.get("/chat", headers=headers, params={"question": "anything"}).json()["message"] == "No documents uploaded"
    assert client.get("/generate-quiz", headers=headers, params={"topic": "anything"}).json()["quiz"] == \
        "Not enough information found in uploaded documents."


# -----------------------------
# PHASE 3 FIX: ROTATE A REVIEW PAGE IMAGE
# -----------------------------
def test_rotate_page_requires_ownership(client, phase3a_headers, phase3a_other_headers, monkeypatch):
    import llm as llm_module

    headers_owner = phase3a_headers
    headers_other = phase3a_other_headers
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Some note.")

    res = client.post(
        "/upload-book",
        headers=headers_owner,
        files={"files": ("rotate_ownership.png", _make_test_image_bytes(size=(40, 20)), "image/png")},
        data={"review_ocr": "true"}
    )
    book_id = res.json()["book_id"]

    other_res = client.post(
        f"/books/{book_id}/pages/1/rotate", headers=headers_other, json={"direction": "left"}
    )
    assert other_res.status_code == 404

    client.delete(f"/books/{book_id}", headers=headers_owner)


def test_rotate_page_actually_rotates_image(client, phase3a_headers, monkeypatch):
    import io
    import llm as llm_module
    from PIL import Image

    headers = phase3a_headers
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Some note.")

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"files": ("rotate_test.png", _make_test_image_bytes(size=(40, 20)), "image/png")},
        data={"review_ocr": "true"}
    )
    book_id = res.json()["book_id"]

    before_res = client.get(f"/books/{book_id}/pages/1/image", headers=headers)
    assert before_res.status_code == 200
    before_image = Image.open(io.BytesIO(before_res.content))
    assert before_image.size == (40, 20)

    rotate_res = client.post(f"/books/{book_id}/pages/1/rotate", headers=headers, json={"direction": "left"})
    assert rotate_res.status_code == 200
    assert rotate_res.json()["direction"] == "left"

    # A 90-degree rotation swaps width/height -- the clearest proof the
    # saved image file was actually replaced with a rotated version, not
    # just that the endpoint returned 200.
    after_res = client.get(f"/books/{book_id}/pages/1/image", headers=headers)
    assert after_res.status_code == 200
    after_image = Image.open(io.BytesIO(after_res.content))
    assert after_image.size == (20, 40)

    # Rotating the other way should swap the dimensions back.
    rotate_back_res = client.post(f"/books/{book_id}/pages/1/rotate", headers=headers, json={"direction": "right"})
    assert rotate_back_res.status_code == 200
    final_res = client.get(f"/books/{book_id}/pages/1/image", headers=headers)
    final_image = Image.open(io.BytesIO(final_res.content))
    assert final_image.size == (40, 20)

    client.delete(f"/books/{book_id}", headers=headers)


def test_rotate_page_rejects_invalid_direction(client, phase3a_headers, monkeypatch):
    import llm as llm_module

    headers = phase3a_headers
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Some note.")

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"files": ("rotate_invalid.png", _make_test_image_bytes(size=(40, 20)), "image/png")},
        data={"review_ocr": "true"}
    )
    book_id = res.json()["book_id"]

    bad_res = client.post(f"/books/{book_id}/pages/1/rotate", headers=headers, json={"direction": "sideways"})
    assert bad_res.status_code == 400

    client.delete(f"/books/{book_id}", headers=headers)


# -----------------------------
# UPLOAD SIZE LIMIT (MAX_UPLOAD_MB)
# -----------------------------
def test_upload_size_limit_boundary(client, phase3a_headers, monkeypatch):
    # A tiny monkeypatched limit keeps the test files themselves small --
    # no need to actually construct a multi-MB upload to prove the 413/202
    # boundary works.
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 1000)
    monkeypatch.setattr(main, "MAX_UPLOAD_MB", 1000 / (1024 * 1024))

    headers = phase3a_headers

    over_limit_res = client.post(
        "/upload-book",
        headers=headers,
        files={"file": ("too_big.txt", b"x" * 1200, "text/plain")}
    )
    assert over_limit_res.status_code == 413

    under_limit_res = client.post(
        "/upload-book",
        headers=headers,
        files={"file": ("just_right.txt", b"x" * 500, "text/plain")}
    )
    assert under_limit_res.status_code == 202

    client.delete(f"/books/{under_limit_res.json()['book_id']}", headers=headers)


# -----------------------------
# PHASE 7B: STORAGE LAYER -- same flows re-run against a moto-mocked
# S3Storage instead of the default LocalStorage, so upload/retry/rotate/
# delete and the owner checks are confirmed to work identically on both
# backends, not just the one the rest of this file runs against by
# default. See tests/test_storage.py for direct, lower-level
# LocalStorage/S3Storage interface tests (save/read/exists/delete/
# delete_prefix/list_prefix) with no HTTP or database involved at all.
# -----------------------------
@pytest.fixture
def s3_storage_backend(monkeypatch):
    """
    Swaps storage.storage to a moto-mocked S3Storage for the duration of
    one test, restored automatically afterward -- lets the exact same
    upload/retry/rotate/delete flow run against S3Storage instead of
    LocalStorage, without ever touching a real bucket.
    """
    import boto3
    import moto

    with moto.mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="test-bucket")
        fake_s3 = storage.S3Storage(
            endpoint_url=None, region="us-east-1", bucket="test-bucket",
            access_key_id="testing", secret_access_key="testing",
        )
        monkeypatch.setattr(storage, "storage", fake_s3)
        yield fake_s3


_REAL_S3_SETTING_NAMES = [
    "TEST_S3_ENDPOINT_URL", "TEST_S3_REGION", "TEST_S3_BUCKET",
    "TEST_S3_ACCESS_KEY_ID", "TEST_S3_SECRET_ACCESS_KEY",
]


def _real_s3_settings():
    """Same TEST_S3_* lookup as tests/test_storage.py's real_s3_settings() -- duplicated rather than cross-imported so this file has no import-order dependency on that one. Returns None if any of the five settings is missing."""
    values = {name: os.getenv(name) or _env_file_values.get(name) for name in _REAL_S3_SETTING_NAMES}
    return values if all(values.values()) else None


def _real_s3_tests_opted_in() -> bool:
    """
    Fix round 7, item 0: the real-S3 round trip below must never run just
    because TEST_S3_* happens to be configured -- only this EXACT real
    env var (never read from backend/.env, so it can't become a standing
    "on" switch after one edit) opts a given test invocation in.
    """
    return os.getenv("RUN_REAL_S3_TESTS") == "1"


def _make_throwaway_book_key_prefix(token: str, real_book_key_prefix):
    """
    Wraps main._book_key_prefix so every key a real-S3 test touches falls
    under a random "pytest-tmp/<token>/" prefix instead of the real
    "users/<id>/books/<id>/" shape a genuine user's files live at --
    structurally impossible to land on a real user's path even if
    TEST_S3_BUCKET is ever the same bucket as production.
    """
    def wrapped(user_id, book_id):
        return f"pytest-tmp/{token}/{real_book_key_prefix(user_id, book_id)}"
    return wrapped


def test_real_s3_tests_opted_in_is_false_by_default(monkeypatch):
    monkeypatch.delenv("RUN_REAL_S3_TESTS", raising=False)
    assert _real_s3_tests_opted_in() is False


def test_real_s3_tests_opted_in_true_only_for_the_exact_flag_value(monkeypatch):
    monkeypatch.setenv("RUN_REAL_S3_TESTS", "1")
    assert _real_s3_tests_opted_in() is True

    # Any other truthy-looking value does NOT opt in -- deliberately
    # strict so a typo ("true", "yes") can't silently turn this on.
    monkeypatch.setenv("RUN_REAL_S3_TESTS", "true")
    assert _real_s3_tests_opted_in() is False


def test_throwaway_book_key_prefix_never_looks_like_a_real_user_path():
    wrapped = _make_throwaway_book_key_prefix("tok123", main._book_key_prefix)
    assert wrapped(5, 9) == "pytest-tmp/tok123/users/5/books/9/"
    assert wrapped(5, 9).startswith("pytest-tmp/")


@pytest.fixture
def real_s3_storage_backend(monkeypatch):
    """
    Like s3_storage_backend above, but against a real (ideally dedicated
    test-only) S3-compatible bucket via TEST_S3_* in backend/.env, instead
    of the moto fake.

    Fix round 7, item 0: this used to run automatically whenever TEST_S3_*
    happened to be configured, going through the real app's own
    users/<id>/books/<id>/ upload+delete flow -- the test DB's own
    autoincrement ids have no relationship to production's, so a
    collision (test book id 1 landing on the SAME path as a real user's
    book id 1) would read AND DELETE that real file, if TEST_S3_BUCKET
    ever pointed at the same bucket as production. Now:
      1. Skipped by default -- only runs with the explicit opt-in
         RUN_REAL_S3_TESTS=1 (a real env var, deliberately not read from
         backend/.env, so it's a per-invocation choice, not a standing
         setting that quietly keeps running every time after one edit).
      2. main._book_key_prefix is patched so every key the test below
         touches falls under a random throwaway "pytest-tmp/<token>/"
         prefix instead of the real "users/<id>/books/<id>/" shape --
         structurally impossible to land on a real user's path, even if
         the bucket is ever shared with production.
    """
    if not _real_s3_tests_opted_in():
        pytest.skip("RUN_REAL_S3_TESTS=1 not set -- skipping the real S3 round-trip check.")

    settings = _real_s3_settings()
    if settings is None:
        pytest.skip("TEST_S3_* not fully set in backend/.env -- skipping the real S3 round-trip check.")

    real_s3 = storage.S3Storage(
        endpoint_url=settings["TEST_S3_ENDPOINT_URL"],
        region=settings["TEST_S3_REGION"],
        bucket=settings["TEST_S3_BUCKET"],
        access_key_id=settings["TEST_S3_ACCESS_KEY_ID"],
        secret_access_key=settings["TEST_S3_SECRET_ACCESS_KEY"],
    )
    monkeypatch.setattr(storage, "storage", real_s3)

    monkeypatch.setattr(
        main, "_book_key_prefix",
        _make_throwaway_book_key_prefix(uuid.uuid4().hex, main._book_key_prefix)
    )
    yield real_s3


def test_upload_file_pages_retry_delete_round_trip_on_s3_backend(client, s3_storage_backend, monkeypatch):
    import llm as llm_module

    username, headers = _fresh_phase6a_user(client)

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"file": ("s3_bees.txt", BEES_CONTENT, "text/plain")}
    )
    assert res.status_code == 202, res.text
    book_id = res.json()["book_id"]
    assert res.json()["status"] == "ready"

    # Original file streams back correctly from S3, not just local disk.
    file_res = client.get(f"/books/{book_id}/file", headers=headers)
    assert file_res.status_code == 200
    assert file_res.content == BEES_CONTENT

    pages_res = client.get(f"/books/{book_id}/pages", headers=headers)
    assert pages_res.status_code == 200
    assert pages_res.json()[0]["extracted_text"]

    # Retry re-reads the original straight from S3 and reprocesses it.
    import embeddings
    fake_embed_documents = embeddings.embed_documents
    state = {"should_fail": True}

    def flaky_embed_documents(texts, max_wait_seconds=None, on_batch_done=None):
        if state["should_fail"]:
            raise embeddings.EmbeddingServiceBusyError("busy")
        return fake_embed_documents(texts, max_wait_seconds=max_wait_seconds, on_batch_done=on_batch_done)
    monkeypatch.setattr(embeddings, "embed_documents", flaky_embed_documents)

    res2 = client.post(
        "/upload-book",
        headers=headers,
        files={"file": ("s3_bees_retry.txt", BEES_CONTENT, "text/plain")}
    )
    retry_book_id = res2.json()["book_id"]
    assert res2.json()["status"] == "failed"

    state["should_fail"] = False
    retry_res = client.post(f"/books/{retry_book_id}/retry", headers=headers)
    assert retry_res.status_code == 202
    assert retry_res.json()["status"] == "ready"

    # delete_prefix actually removes every object this book saved to S3.
    prefix = f"users/{_user_id(username)}/books/{book_id}/"
    assert s3_storage_backend.list_prefix(prefix)  # something is there before delete

    del_res = client.delete(f"/books/{book_id}", headers=headers)
    assert del_res.status_code == 200
    assert s3_storage_backend.list_prefix(prefix) == []

    client.delete(f"/books/{retry_book_id}", headers=headers)


def test_ocr_page_image_rotate_and_owner_check_on_s3_backend(client, s3_storage_backend, monkeypatch):
    import io
    import llm as llm_module
    from PIL import Image

    _, headers = _fresh_phase6a_user(client)
    _, other_headers = _fresh_phase6a_user(client)
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Some note.")

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"files": ("s3_rotate.png", _make_test_image_bytes(size=(40, 20)), "image/png")},
        data={"review_ocr": "true"}
    )
    assert res.status_code == 202, res.text
    book_id = res.json()["book_id"]

    # Owner can fetch the page image (streamed from S3, no local_path).
    before_res = client.get(f"/books/{book_id}/pages/1/image", headers=headers)
    assert before_res.status_code == 200
    before_image = Image.open(io.BytesIO(before_res.content))
    assert before_image.size == (40, 20)

    # A non-owner still gets 404 -- the owner check is unchanged on S3.
    other_res = client.get(f"/books/{book_id}/pages/1/image", headers=other_headers)
    assert other_res.status_code == 404

    # Rotate reads + rewrites the same S3 object.
    rotate_res = client.post(f"/books/{book_id}/pages/1/rotate", headers=headers, json={"direction": "left"})
    assert rotate_res.status_code == 200

    after_res = client.get(f"/books/{book_id}/pages/1/image", headers=headers)
    after_image = Image.open(io.BytesIO(after_res.content))
    assert after_image.size == (20, 40)  # swapped -- genuinely rotated, not just a 200

    client.delete(f"/books/{book_id}", headers=headers)


def test_upload_file_delete_round_trip_on_real_s3_bucket(client, real_s3_storage_backend):
    """
    Phase 7B item 5: if RUN_REAL_S3_TESTS=1 and TEST_S3_* is fully set in
    backend/.env, run one real upload -> GET /books/{id}/file -> delete
    through the actual API against that bucket (not just moto), and
    confirm delete_prefix really removed everything this test created.
    Skipped (not failed) otherwise -- see real_s3_storage_backend above.
    """
    username, headers = _fresh_phase6a_user(client)

    res = client.post(
        "/upload-book",
        headers=headers,
        files={"file": ("real_s3_bees.txt", BEES_CONTENT, "text/plain")}
    )
    assert res.status_code == 202, res.text
    book_id = res.json()["book_id"]
    assert res.json()["status"] == "ready"
    # Fix round 7, item 0: main._book_key_prefix is patched (see
    # real_s3_storage_backend) to a throwaway "pytest-tmp/<token>/"
    # prefix -- read back through the same (patched) function rather
    # than reconstructed by hand, so this test can never silently drift
    # back to the real users/<id>/books/<id>/ shape.
    prefix = main._book_key_prefix(_user_id(username), book_id)
    assert prefix.startswith("pytest-tmp/")

    try:
        file_res = client.get(f"/books/{book_id}/file", headers=headers)
        assert file_res.status_code == 200
        assert file_res.content == BEES_CONTENT
        assert real_s3_storage_backend.list_prefix(prefix)  # something is really there
    finally:
        del_res = client.delete(f"/books/{book_id}", headers=headers)
        assert del_res.status_code == 200

    assert real_s3_storage_backend.list_prefix(prefix) == []


# -----------------------------
# PHASE 4B: BLOOM-AWARE QUIZ GENERATION + QUESTION TABLE
# -----------------------------
@pytest.fixture(scope="session")
def phase4b_headers(client):
    # /register is rate-limited per IP (10/minute) across the WHOLE test
    # session's accounts -- reset first so this registration doesn't fail
    # just because earlier tests already used up that budget.
    main.limiter.reset()
    _register(client, "phase4b_test_user", "Phase4bpass1!")
    return _auth_headers(client, "phase4b_test_user", "Phase4bpass1!")


@pytest.fixture(scope="session")
def phase4b_other_headers(client):
    """Second account, only for the cross-user question-isolation checks."""
    main.limiter.reset()
    _register(client, "phase4b_other_user", "Phase4bopass1!")
    return _auth_headers(client, "phase4b_other_user", "Phase4bopass1!")


def test_bloom_levels_endpoint_shape(client, phase4b_headers):
    res = client.get("/bloom/levels", headers=phase4b_headers)
    assert res.status_code == 200
    data = res.json()
    assert [lvl["key"] for lvl in data] == [
        "remember", "understand", "apply", "analyze", "evaluate", "create"
    ]
    for lvl in data:
        assert set(lvl.keys()) == {"key", "label", "order", "description", "question_types"}
        assert isinstance(lvl["question_types"], list) and lvl["question_types"]


def test_generate_quiz_rejects_invalid_levels_param(client, phase4b_headers):
    # /generate-quiz is rate-limited per user (5/minute); phase4b_headers is
    # shared across several tests below, so each one resets the limiter's
    # counters first to get its own clean budget rather than exhausting a
    # budget shared with tests that ran earlier in the same minute.
    main.limiter.reset()
    res = client.get(
        "/generate-quiz", headers=phase4b_headers,
        params={"topic": "anything", "levels": "apply,bogus"}
    )
    assert res.status_code == 422
    assert "bogus" in res.json()["detail"]


def test_generate_quiz_rejects_out_of_range_count(client, phase4b_headers):
    main.limiter.reset()
    too_low = client.get("/generate-quiz", headers=phase4b_headers, params={"topic": "x", "count": 0})
    assert too_low.status_code == 422

    too_high = client.get("/generate-quiz", headers=phase4b_headers, params={"topic": "x", "count": 13})
    assert too_high.status_code == 422


# --- Fix round 4, item 1: Quiz Builder's "Choose document(s)" --
# retrieval scoped to only the chosen documents; default (omitted) is all. ---
def test_generate_quiz_book_ids_param_is_forwarded_to_retrieval(client, phase4b_headers, monkeypatch):
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "book_ids_forward.txt")

    captured = {}

    def fake_retrieve(db, user_id, query, top_k=3, apply_threshold=True, book_ids=None):
        captured["book_ids"] = book_ids
        return []

    monkeypatch.setattr(main_module, "retrieve", fake_retrieve)

    client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "water cycle", "book_ids": str(book_id)}
    )

    assert captured["book_ids"] == [book_id]

    client.delete(f"/books/{book_id}", headers=headers)


def test_generate_quiz_book_ids_omitted_means_every_document(client, phase4b_headers, monkeypatch):
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "book_ids_all.txt")

    captured = {}

    def fake_retrieve(db, user_id, query, top_k=3, apply_threshold=True, book_ids=None):
        captured["book_ids"] = book_ids
        return []

    monkeypatch.setattr(main_module, "retrieve", fake_retrieve)

    client.get("/generate-quiz", headers=headers, params={"topic": "water cycle"})

    assert captured["book_ids"] is None

    client.delete(f"/books/{book_id}", headers=headers)


def test_generate_quiz_rejects_unknown_book_id(client, phase4b_headers):
    main.limiter.reset()
    res = client.get(
        "/generate-quiz", headers=phase4b_headers,
        params={"topic": "anything", "book_ids": "999999"}
    )
    assert res.status_code == 422


def test_generate_quiz_rejects_another_users_book_id(client, phase4b_headers):
    main.limiter.reset()
    headers = phase4b_headers
    _, other_headers = _fresh_phase6c_user(client)
    other_book_id = _upload_bees_doc(client, other_headers, "other_user_quiz_doc.txt")

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "anything", "book_ids": str(other_book_id)}
    )
    assert res.status_code == 422

    client.delete(f"/books/{other_book_id}", headers=other_headers)


# --- Fix round 4, item 5: topic quotes/extra spaces stripped once, at the
# point a topic enters the pipeline, so the heading, saved Question.topic,
# and Bank labels are all already clean. ---
def test_clean_topic_strips_various_quote_styles():
    assert main._clean_topic('"CPU scheduling and deadlock"') == "CPU scheduling and deadlock"
    assert main._clean_topic('""CPU scheduling and deadlock""') == "CPU scheduling and deadlock"
    assert main._clean_topic("  'inheritance'  ") == "inheritance"
    assert main._clean_topic("“Unicode quotes”") == "Unicode quotes"
    assert main._clean_topic("no quotes here") == "no quotes here"


def test_generate_quiz_strips_surrounding_quotes_from_topic(client, phase4b_headers, monkeypatch):
    import llm as llm_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "quoted_topic.txt")

    monkeypatch.setattr(llm_module, "generate_json", lambda prompt, schema, system=None: {"questions": []})

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": '""CPU scheduling and deadlock""'}
    )
    assert res.status_code == 200
    data = res.json()
    assert data["topic"] == "CPU scheduling and deadlock"

    if data["questions"]:
        db = TestSessionLocal()
        try:
            saved = db.query(main.Question).filter(
                main.Question.id == data["questions"][0]["question_id"]
            ).first()
            assert saved.topic == "CPU scheduling and deadlock"
        finally:
            db.close()

    client.delete(f"/books/{book_id}", headers=headers)


def test_generate_quiz_distributes_requested_levels_into_the_prompt(client, phase4b_headers, monkeypatch):
    import bloom
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "bloom_distribute.txt")

    captured_prompts = []

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": []}
        captured_prompts.append(prompt)
        return {"questions": []}  # force the fallback -- only the prompt text matters here

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "water cycle", "levels": "apply,analyze", "count": 5}
    )

    assert len(captured_prompts) == 2  # one retry, same breakdown both times
    expected_counts = bloom.distribute(5, ["apply", "analyze"])
    for level_key, count in expected_counts.items():
        level = bloom.get_level(level_key)
        for prompt in captured_prompts:
            assert f"write exactly {count} question(s) at this level" in prompt
            assert level.label in prompt

    client.delete(f"/books/{book_id}", headers=headers)


def test_generate_quiz_fallback_path_labels_levels_with_verb_classifier(client, phase4b_headers, monkeypatch):
    import bloom
    import llm as llm_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "bloom_fallback.txt")

    monkeypatch.setattr(
        llm_module, "generate_json",
        lambda prompt, schema, system=None: {"questions": []}
    )

    res = client.get("/generate-quiz", headers=headers, params={"topic": "water cycle"})
    assert res.status_code == 200
    data = res.json()
    assert len(data["questions"]) >= 3
    for q in data["questions"]:
        assert q["bloom_check"] == "unchecked"
        assert q["detected_level"] is None
        assert q["bloom_level"] in bloom.level_keys()

    client.delete(f"/books/{book_id}", headers=headers)


def test_generate_quiz_checker_unavailable_leaves_questions_unchecked(client, phase4b_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "bloom_checker_down.txt")

    questions = [
        {"id": 1, "type": "true_false", "bloom_level": "remember",
         "question": "True or False: evaporation is caused by heat, the step before condensation.",
         "options": ["True", "False"], "correctAnswer": "A",
         "explanation": "Explained in source 1.", "source_index": 1},
        {"id": 2, "type": "short_answer", "bloom_level": "understand",
         "question": "Explain condensation in your own words.",
         "correctAnswer": "Water vapor cools into droplets.",
         "explanation": "Explained in source 1.", "source_index": 1},
        {"id": 3, "type": "scenario", "bloom_level": "apply",
         "question": "A hiker sees clouds. Apply the water cycle to explain why.",
         "correctAnswer": "Condensation is occurring.",
         "explanation": "Explained in source 1.", "source_index": 1},
    ]

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            raise llm_module.LLMUnavailableError("checker is down")
        return {"questions": questions}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "water cycle", "levels": "remember,understand,apply", "count": 3}
    )
    assert res.status_code == 200
    data = res.json()
    assert len(data["questions"]) == 3
    for q in data["questions"]:
        assert q["bloom_check"] == "unchecked"
        assert q["detected_level"] is None

    client.delete(f"/books/{book_id}", headers=headers)


def test_generate_quiz_mismatch_regenerates_once_then_flags_remaining(client, phase4b_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "bloom_mismatch.txt")

    initial = [
        {"id": 1, "type": "true_false", "bloom_level": "remember",
         "question": "True or False: water evaporates due to heat from the sun.",
         "options": ["True", "False"], "correctAnswer": "A",
         "explanation": "Explained in source 1.", "source_index": 1},
        {"id": 2, "type": "short_answer", "bloom_level": "understand",
         "question": "Explain what causes condensation.",
         "correctAnswer": "Water vapor cooling into droplets.",
         "explanation": "Explained in source 1.", "source_index": 1},
        {"id": 3, "type": "scenario", "bloom_level": "apply",
         "question": "A hiker notices clouds forming. Apply the water cycle to explain why.",
         "correctAnswer": "Condensation is occurring.",
         "explanation": "Explained in source 1.", "source_index": 1},
    ]
    regenerated = [
        {"id": 10, "type": "short_answer", "bloom_level": "understand",
         "question": "Summarize why condensation happens in your own words.",
         "correctAnswer": "Water vapor cools into droplets.",
         "explanation": "Explained in source 1.", "source_index": 1},
        {"id": 11, "type": "scenario", "bloom_level": "apply",
         "question": "A farmer wants to use the water cycle to plan irrigation. How would they apply it?",
         "correctAnswer": "They would track evaporation and precipitation patterns.",
         "explanation": "Explained in source 1.", "source_index": 1},
    ]

    quiz_call = {"n": 0}
    classifier_call = {"n": 0}

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            classifier_call["n"] += 1
            if classifier_call["n"] == 1:
                # Agrees on the "remember" question; disagrees on the other two.
                return {"items": [
                    {"id": 1, "level": "remember"},
                    {"id": 2, "level": "apply"},
                    {"id": 3, "level": "create"},
                ]}
            # Recheck of the two regenerated replacements: agrees on the
            # first, still disagrees on the second.
            return {"items": [
                {"id": 1, "level": "understand"},
                {"id": 2, "level": "create"},
            ]}

        quiz_call["n"] += 1
        if quiz_call["n"] == 1:
            return {"questions": initial}
        return {"questions": regenerated}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "water cycle", "levels": "remember,understand,apply", "count": 3}
    )
    assert res.status_code == 200
    data = res.json()
    assert len(data["questions"]) == 3

    by_level = {q["bloom_level"]: q for q in data["questions"]}
    assert by_level["remember"]["bloom_check"] == "verified"
    assert by_level["remember"]["detected_level"] is None

    assert by_level["understand"]["bloom_check"] == "verified"
    assert by_level["understand"]["question"] == "Summarize why condensation happens in your own words."
    assert by_level["understand"]["detected_level"] is None

    assert by_level["apply"]["bloom_check"] == "flagged"
    assert by_level["apply"]["detected_level"] == "create"
    assert by_level["apply"]["question"] == (
        "A farmer wants to use the water cycle to plan irrigation. How would they apply it?"
    )

    assert quiz_call["n"] == 2  # initial generation + one regeneration
    assert classifier_call["n"] == 2  # initial check + one recheck

    client.delete(f"/books/{book_id}", headers=headers)


def _bloom_fix_question(qid, q_type, level, question, answer, options=None):
    q = {
        "id": qid, "type": q_type, "bloom_level": level,
        "question": question, "correctAnswer": answer,
        "explanation": "Explained in source 1.", "source_index": 1
    }
    if q_type == "true_false":
        q["options"] = ["True", "False"]
    elif q_type == "mcq":
        q["options"] = options or ["Alpha", "Beta", "Gamma", "Delta"]
    return q


# --- Fix round 5, item 8: the checker's "ready-made plan" downgrade used
# to fire on any source list merely touching a Create question's topic,
# reliably misclassifying genuine Create questions as Understand. It must
# now only apply when the sources give the EXACT thing asked for. ---
def test_checker_direct_answer_rule_requires_the_exact_plan_not_a_related_list():
    rule = main.CHECKER_DIRECT_ANSWER_RULE.lower()
    assert "exact" in rule
    assert "related concepts" in rule or "must creatively combine" in rule


# --- Fix round 5, item 4: avoid "NOT part of" MCQ stems whose correctness
# depends on exact wording/absence from the notes rather than a clear
# factual distinction. ---
def test_quiz_prompt_rules_discourage_not_part_of_mcq_stems():
    rules = main.QUIZ_PROMPT_RULES.lower()
    assert "is not" in rules or "not a feature/part of" in rules
    assert "positive stem" in rules


# --- Fix round 5, item 7: questions should be short -- about 2-3 lines. ---
def test_quiz_prompt_rules_ask_for_short_2_to_3_line_questions():
    rules = main.QUIZ_PROMPT_RULES.lower()
    assert "2-3 lines" in rules


# --- Fix round 8, item 12: no "based on the source text"-style phrases in
# student-facing question text, and no factually wrong premise baked into
# a question's own stem. ---
def test_quiz_prompt_rules_ban_based_on_source_phrases_and_wrong_premises():
    rules = main.QUIZ_PROMPT_RULES.lower()
    assert "based on the source" in rules
    assert "technically correct" in rules


def test_answer_key_check_catches_a_wrong_premise_in_the_stem():
    instructions = main.ANSWER_KEY_CHECK_INSTRUCTIONS.lower()
    assert "wrong premise" in instructions
    assert "execution time" in instructions  # the live re-test's own example


# --- Fix round 9, item 3: a code answer must keep its exact quotes/
# characters, and a numbered list must stay a real markdown list. ---
def test_quiz_prompt_rules_ask_for_exact_code_and_real_markdown_lists():
    rules = main.QUIZ_PROMPT_RULES.lower()
    assert "fenced code block" in rules
    assert "exactly" in rules
    assert "1. " in main.QUIZ_PROMPT_RULES


def test_answer_key_check_tells_corrections_to_keep_code_exact():
    instructions = main.ANSWER_KEY_CHECK_INSTRUCTIONS.lower()
    assert "keep that code exactly" in instructions
    assert "never retype" in instructions


# --- Fix round 8, item 11: a 5+ mark answer must actually be written out
# in full, covering every marking-scheme point -- not just a one-liner. ---
def test_answer_length_rule_scales_with_marks():
    assert "pad it" in main._answer_length_rule(1)
    mid = main._answer_length_rule(4).lower()
    assert "complete sentences" in mid
    high = main._answer_length_rule(10).lower()
    assert "critical" in high
    assert "every point" in high
    assert "one-line" in high or "single-sentence" in high


def test_answer_key_check_flags_a_too_short_answer_as_wrong_answer():
    instructions = main.ANSWER_KEY_CHECK_INSTRUCTIONS.lower()
    assert "too short" in instructions
    assert "marking_scheme" in main.ANSWER_KEY_CHECK_INSTRUCTIONS


# --- Fix round 4, item 4: an Apply/Analyze question that quietly reused
# the sources' own example is regenerated through the same mismatch path
# as a wrong Bloom level -- inside the existing classifier call, no extra
# AI call. ---
def test_apply_question_reusing_the_sources_example_is_regenerated(client, phase4b_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "reused_example.txt")

    initial = [
        _bloom_fix_question(1, "true_false", "remember", "True or False: heat causes evaporation, the step before condensation.", "A"),
        _bloom_fix_question(
            2, "short_answer", "understand", "Explain why water evaporates due to heat from the sun.",
            "Heat energy turns liquid water into vapor."
        ),
        _bloom_fix_question(
            3, "scenario", "apply",
            "A hiker notices clouds forming overhead. Apply the water cycle to explain why.",
            "Condensation is occurring."
        ),
    ]
    regenerated_apply = _bloom_fix_question(
        10, "scenario", "apply",
        "A farmer wants to use the water cycle to plan irrigation. How would they apply it?",
        "They would track evaporation and precipitation patterns."
    )

    quiz_call = {"n": 0}
    classifier_call = {"n": 0}

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            classifier_call["n"] += 1
            if classifier_call["n"] == 1:
                # Every level is correct -- but the apply question reused
                # the sources' own example, so it still needs regenerating.
                return {"items": [
                    {"id": 1, "level": "remember", "reused_example": False},
                    {"id": 2, "level": "understand", "reused_example": False},
                    {"id": 3, "level": "apply", "reused_example": True},
                ]}
            # Recheck of the one regenerated replacement: correct level,
            # and this time a genuinely new scenario.
            return {"items": [{"id": 1, "level": "apply", "reused_example": False}]}

        quiz_call["n"] += 1
        if quiz_call["n"] == 1:
            return {"questions": initial}
        return {"questions": [regenerated_apply]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "water cycle", "levels": "remember,understand,apply", "count": 3}
    )
    assert res.status_code == 200
    data = res.json()
    assert len(data["questions"]) == 3

    by_level = {q["bloom_level"]: q for q in data["questions"]}
    assert by_level["remember"]["bloom_check"] == "verified"
    assert by_level["understand"]["bloom_check"] == "verified"
    assert by_level["apply"]["bloom_check"] == "verified"  # the level itself was always correct
    assert by_level["apply"]["question"] == regenerated_apply["question"]

    assert quiz_call["n"] == 2  # initial generation + exactly one regeneration
    assert classifier_call["n"] == 2  # initial check + one recheck, same as a level mismatch

    client.delete(f"/books/{book_id}", headers=headers)


def test_apply_question_with_a_genuinely_new_scenario_is_kept_as_is(client, phase4b_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "new_scenario.txt")

    initial = [
        _bloom_fix_question(1, "true_false", "remember", "True or False: heat causes evaporation, the step before condensation.", "A"),
        _bloom_fix_question(
            2, "short_answer", "understand", "Explain why water evaporates due to heat from the sun.",
            "Heat energy turns liquid water into vapor."
        ),
        _bloom_fix_question(
            3, "scenario", "apply",
            "A farmer wants to use the water cycle to plan irrigation. How would they apply it?",
            "They would track evaporation and precipitation patterns."
        ),
    ]

    classifier_call = {"n": 0}

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            classifier_call["n"] += 1
            return {"items": [
                {"id": 1, "level": "remember", "reused_example": False},
                {"id": 2, "level": "understand", "reused_example": False},
                {"id": 3, "level": "apply", "reused_example": False},
            ]}
        return {"questions": initial}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "water cycle", "levels": "remember,understand,apply", "count": 3}
    )
    assert res.status_code == 200
    data = res.json()
    assert len(data["questions"]) == 3

    by_level = {q["bloom_level"]: q for q in data["questions"]}
    assert by_level["apply"]["question"] == initial[2]["question"]
    assert by_level["apply"]["bloom_check"] == "verified"
    assert classifier_call["n"] == 1  # no regeneration needed

    client.delete(f"/books/{book_id}", headers=headers)


def test_reused_example_flag_is_ignored_outside_apply_and_analyze(client, phase4b_headers, monkeypatch):
    # A model incorrectly setting reused_example=true for Remember/Understand
    # must not trigger a pointless regeneration -- only Apply/Analyze need a
    # NEW situation (bloom.py's own prompt_rules).
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "remember_reused_ignored.txt")

    initial = [
        _bloom_fix_question(1, "true_false", "remember", "True or False: heat causes evaporation, the step before condensation.", "A"),
        _bloom_fix_question(
            2, "short_answer", "understand", "Explain why water evaporates due to heat from the sun.",
            "Heat energy turns liquid water into vapor."
        ),
        _bloom_fix_question(
            3, "scenario", "apply",
            "A farmer wants to use the water cycle to plan irrigation. How would they apply it?",
            "They would track evaporation and precipitation patterns."
        ),
    ]

    classifier_call = {"n": 0}

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            classifier_call["n"] += 1
            return {"items": [
                {"id": 1, "level": "remember", "reused_example": True},
                {"id": 2, "level": "understand", "reused_example": True},
                {"id": 3, "level": "apply", "reused_example": False},
            ]}
        return {"questions": initial}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "water cycle", "levels": "remember,understand,apply", "count": 3}
    )
    assert res.status_code == 200
    data = res.json()
    assert len(data["questions"]) == 3
    for q in data["questions"]:
        assert q["bloom_check"] == "verified"
    assert classifier_call["n"] == 1  # no regeneration triggered

    client.delete(f"/books/{book_id}", headers=headers)


def test_generate_quiz_top_up_fills_a_missing_level(client, phase4b_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "bloom_topup_fills.txt")

    # The initial batch covers remember/understand/apply but leaves analyze
    # completely missing even though it was requested.
    initial = [
        _bloom_fix_question(1, "true_false", "remember", "True or False: heat causes evaporation, the step before condensation.", "A"),
        _bloom_fix_question(2, "short_answer", "understand", "Explain condensation in your own words.", "Water vapor cools into droplets."),
        _bloom_fix_question(3, "scenario", "apply", "A hiker sees clouds. Apply the water cycle to explain why.", "Condensation is occurring."),
    ]
    topped_up = [
        _bloom_fix_question(4, "long_answer", "analyze", "Compare evaporation and condensation as opposing processes.", "They are reverse phase changes of water."),
    ]

    quiz_call = {"n": 0}
    classifier_call = {"n": 0}
    captured_topup_prompt = {"text": None}

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            classifier_call["n"] += 1
            # Whatever batch gets sent, the checker agrees with it -- this
            # test is only about the top-up mechanics, not mismatches.
            return {"items": [{"id": i, "level": q["bloom_level"]} for i, q in enumerate(initial, start=1)]}

        quiz_call["n"] += 1
        if quiz_call["n"] == 1:
            return {"questions": initial}
        captured_topup_prompt["text"] = prompt
        return {"questions": topped_up}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "water cycle", "levels": "remember,understand,apply,analyze", "count": 4}
    )
    assert res.status_code == 200
    data = res.json()
    assert len(data["questions"]) == 4
    assert data["level_counts"] == {"remember": 1, "understand": 1, "apply": 1, "analyze": 1}
    assert data["warnings"] == []
    # Fix round 7b, item 2: the main batch (checked before top-up even
    # happens) is "verified" -- the topped-up "analyze" question itself
    # is left "unchecked" (no second check cascade just for it anymore).
    by_level = {q["bloom_level"]: q for q in data["questions"]}
    assert by_level["remember"]["bloom_check"] == "verified"
    assert by_level["understand"]["bloom_check"] == "verified"
    assert by_level["apply"]["bloom_check"] == "verified"
    assert by_level["analyze"]["bloom_check"] == "unchecked"

    assert quiz_call["n"] == 2  # the main batch + exactly one top-up call
    assert classifier_call["n"] == 1  # the main check only -- top-up is never separately checked
    assert "write exactly 1 question(s) at this level" in captured_topup_prompt["text"]
    assert "Analyze" in captured_topup_prompt["text"]
    assert "Remember" not in captured_topup_prompt["text"]  # only the missing level was asked for

    client.delete(f"/books/{book_id}", headers=headers)


def test_generate_quiz_top_up_still_short_adds_a_warning_without_retrying(client, phase4b_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "bloom_topup_short.txt")

    initial = [
        _bloom_fix_question(1, "true_false", "remember", "True or False: heat causes evaporation, the step before condensation.", "A"),
        _bloom_fix_question(2, "short_answer", "understand", "Explain condensation in your own words.", "Water vapor cools into droplets."),
        _bloom_fix_question(3, "scenario", "apply", "A hiker sees clouds. Apply the water cycle to explain why.", "Condensation is occurring."),
    ]

    quiz_call = {"n": 0}

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": i, "level": q["bloom_level"]} for i, q in enumerate(initial, start=1)]}

        quiz_call["n"] += 1
        if quiz_call["n"] == 1:
            return {"questions": initial}
        return {"questions": []}  # the one top-up attempt also comes up empty

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "water cycle", "levels": "remember,understand,apply,analyze", "count": 4}
    )
    assert res.status_code == 200
    data = res.json()
    assert len(data["questions"]) == 3  # still short the "analyze" question
    assert data["warnings"] == ["Could not create enough Analyze questions -- try again or pick other levels"]
    assert quiz_call["n"] == 2  # main batch + exactly one top-up attempt, no further retry

    client.delete(f"/books/{book_id}", headers=headers)


def test_generate_quiz_no_top_up_call_when_nothing_is_missing(client, phase4b_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "bloom_topup_not_needed.txt")

    full_batch = [
        _bloom_fix_question(1, "true_false", "remember", "True or False: heat causes evaporation, the step before condensation.", "A"),
        _bloom_fix_question(2, "short_answer", "understand", "Explain condensation in your own words.", "Water vapor cools into droplets."),
        _bloom_fix_question(3, "scenario", "apply", "A hiker sees clouds. Apply the water cycle to explain why.", "Condensation is occurring."),
    ]

    quiz_call = {"n": 0}

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": i, "level": q["bloom_level"]} for i, q in enumerate(full_batch, start=1)]}
        quiz_call["n"] += 1
        return {"questions": full_batch}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "water cycle", "levels": "remember,understand,apply", "count": 3}
    )
    assert res.status_code == 200
    data = res.json()
    assert len(data["questions"]) == 3
    assert data["warnings"] == []
    assert quiz_call["n"] == 1  # no top-up call -- every requested level was already filled

    client.delete(f"/books/{book_id}", headers=headers)


# --- Fix round 7b, item 1: step timing + AI call count, logged once per
# quiz generation -- never the question/answer text itself, never a
# secret, just the topic and a handful of durations/counts. ---
def test_generate_quiz_logs_step_timing_and_ai_call_count(client, phase4b_headers, monkeypatch, caplog):
    import logging
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "bloom_timing_log.txt")

    full_batch = [
        _bloom_fix_question(1, "true_false", "remember", "True or False: heat causes evaporation, the step before condensation.", "A"),
        _bloom_fix_question(2, "short_answer", "understand", "Explain condensation in your own words.", "Water vapor cools into droplets."),
        _bloom_fix_question(3, "scenario", "apply", "A hiker sees clouds. Apply the water cycle to explain why.", "Condensation is occurring."),
    ]

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": i, "level": q["bloom_level"]} for i, q in enumerate(full_batch, start=1)]}
        return {"questions": full_batch}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    with caplog.at_level(logging.INFO, logger="main"):
        res = client.get(
            "/generate-quiz", headers=headers,
            params={"topic": "water cycle", "levels": "remember,understand,apply", "count": 3}
        )
    assert res.status_code == 200

    timing_logs = [r.getMessage() for r in caplog.records if "retrieval=" in r.getMessage()]
    assert len(timing_logs) == 1
    message = timing_logs[0]
    assert "water cycle" in message
    assert "questions=3" in message
    for field in ("retrieval=", "relevance=", "generate=", "check=", "dedup=", "topup=", "save=", "total="):
        assert field in message
    # One generation call + one classifier check call -- no question or
    # answer text anywhere in the log line.
    assert "ai_calls=2" in message
    assert "heat causes evaporation" not in message
    assert "Water vapor cools" not in message

    client.delete(f"/books/{book_id}", headers=headers)


def test_generate_quiz_saves_questions_and_question_crud_lifecycle(
    client, phase4b_headers, phase4b_other_headers, monkeypatch
):
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    other_headers = phase4b_other_headers
    main.limiter.reset()
    filename = "bloom_crud.txt"
    book_id = _upload_water_cycle_doc(client, headers, filename)

    questions = [
        {"id": 1, "type": "true_false", "bloom_level": "remember",
         "question": "True or False: evaporation is caused by heat from the sun, the step before condensation.",
         "options": ["True", "False"], "correctAnswer": "A",
         "explanation": "Explained in source 1.", "source_index": 1},
        {"id": 2, "type": "short_answer", "bloom_level": "understand",
         "question": "Explain condensation in your own words.",
         "correctAnswer": "Water vapor cools into droplets.",
         "explanation": "Explained in source 1.", "source_index": 1},
        {"id": 3, "type": "scenario", "bloom_level": "apply",
         "question": "A hiker sees clouds forming overhead. Apply the water cycle to explain why.",
         "correctAnswer": "Condensation is occurring.",
         "explanation": "Explained in source 1.", "source_index": 1},
    ]

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [
                {"id": i, "level": q["bloom_level"]} for i, q in enumerate(questions, start=1)
            ]}
        return {"questions": questions}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "water cycle", "levels": "remember,understand,apply", "count": 3}
    )
    assert res.status_code == 200
    data = res.json()
    assert len(data["questions"]) == 3
    assert all(q["bloom_check"] == "verified" for q in data["questions"])
    assert all(q["source"]["book_name"] == filename for q in data["questions"])

    question_ids = [q["question_id"] for q in data["questions"]]
    editable_id = next(q["question_id"] for q in data["questions"] if q["type"] == "short_answer")

    # GET /questions: the owner sees everything just generated.
    list_res = client.get("/questions", headers=headers, params={"topic": "water cycle"})
    assert list_res.status_code == 200
    list_data = list_res.json()
    listed_ids = {item["question_id"] for item in list_data["items"]}
    assert set(question_ids) <= listed_ids
    sample = next(item for item in list_data["items"] if item["question_id"] == editable_id)
    assert sample["source"]["book_name"] == filename
    assert sample["bloom_check"] == "verified"

    # Cross-user isolation: another user can't see, edit, or delete them.
    assert client.get("/questions", headers=other_headers).json()["total"] == 0
    assert client.patch(
        f"/questions/{editable_id}", headers=other_headers, json={"explanation": "hijack"}
    ).status_code == 404
    assert client.delete(f"/questions/{editable_id}", headers=other_headers).status_code == 404

    # PATCH bloom_level as the owner marks it teacher_set (short_answer is
    # also a valid type at "apply", so this stays a legal level for it).
    patch_res = client.patch(
        f"/questions/{editable_id}", headers=headers, json={"bloom_level": "apply"}
    )
    assert patch_res.status_code == 200
    patched = patch_res.json()
    assert patched["bloom_level"] == "apply"
    assert patched["bloom_check"] == "teacher_set"
    assert patched["detected_level"] is None

    # Deleting the book deletes its questions.
    assert client.delete(f"/books/{book_id}", headers=headers).status_code == 200
    after_delete = client.get("/questions", headers=headers, params={"topic": "water cycle"}).json()
    assert all(item["question_id"] not in question_ids for item in after_delete["items"])


# -----------------------------
# FIX ROUND 5, ITEM 2 (PART A): "update marking scheme from answer" -- a
# teacher-initiated (not automatic/batched) AI call drafts a new marking
# scheme matching an edited answer, which the teacher still reviews
# before saving via the existing PATCH.
# -----------------------------
def test_sync_marking_scheme_drafts_a_scheme_matching_the_new_answer(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "sync_scheme.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Sync Scheme Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    question = next(s["question"] for s in detail["slots"] if s["question"])
    marks = question["marks"]

    def fake(prompt, schema, system=None):
        return {"marking_scheme": [{"point": "Covers the new answer", "marks": marks}]}

    monkeypatch.setattr(llm_module, "generate_json", fake)
    main.limiter.reset()
    res = client.post(
        f"/questions/{question['question_id']}/sync-marking-scheme", headers=headers,
        json={"correct_answer": "A brand new, edited answer."}
    )
    assert res.status_code == 200, res.text
    assert res.json()["marking_scheme"] == [{"point": "Covers the new answer", "marks": marks}]


def test_sync_marking_scheme_rejects_a_scheme_that_doesnt_sum_right(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "sync_scheme_bad.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Sync Scheme Bad Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    question = next(s["question"] for s in detail["slots"] if s["question"])

    def fake(prompt, schema, system=None):
        return {"marking_scheme": [{"point": "x", "marks": question["marks"] + 1}]}

    monkeypatch.setattr(llm_module, "generate_json", fake)
    main.limiter.reset()
    res = client.post(
        f"/questions/{question['question_id']}/sync-marking-scheme", headers=headers,
        json={"correct_answer": "An edited answer."}
    )
    assert res.status_code == 422


def test_sync_marking_scheme_requires_a_paper_question(client, phase4b_headers, monkeypatch):
    import llm as llm_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "sync_scheme_quiz.txt")
    monkeypatch.setattr(llm_module, "generate_json", lambda prompt, schema, system=None: {"questions": []})
    res = client.get("/generate-quiz", headers=headers, params={"topic": "water cycle"})
    question_id = res.json()["questions"][0]["question_id"]

    res2 = client.post(
        f"/questions/{question_id}/sync-marking-scheme", headers=headers,
        json={"correct_answer": "An edited answer."}
    )
    assert res2.status_code == 400
    client.delete(f"/books/{book_id}", headers=headers)


def test_sync_marking_scheme_is_owner_only(client, phase5b_headers, phase5b_other_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "sync_scheme_owner.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Sync Scheme Owner Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    question = next(s["question"] for s in detail["slots"] if s["question"])

    res = client.post(
        f"/questions/{question['question_id']}/sync-marking-scheme", headers=phase5b_other_headers,
        json={"correct_answer": "An edited answer."}
    )
    assert res.status_code == 404


def test_patch_question_mcq_validation_rules(client, phase4b_headers, monkeypatch):
    import llm as llm_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "bloom_patch_mcq.txt")

    monkeypatch.setattr(llm_module, "generate_json", lambda prompt, schema, system=None: {"questions": []})

    res = client.get("/generate-quiz", headers=headers, params={"topic": "water cycle"})
    assert res.status_code == 200
    mcq_question = next(q for q in res.json()["questions"] if q["type"] == "mcq")
    question_id = mcq_question["question_id"]

    bad = client.patch(
        f"/questions/{question_id}", headers=headers,
        json={"options": ["A", "A", "B", "C"]}
    )
    assert bad.status_code == 400

    good = client.patch(
        f"/questions/{question_id}", headers=headers,
        json={"options": ["Alpha", "Beta", "Gamma", "Delta"], "correct_answer": "B"}
    )
    assert good.status_code == 200
    assert good.json()["options"] == ["Alpha", "Beta", "Gamma", "Delta"]
    assert good.json()["correct_answer"] == "B"

    client.delete(f"/books/{book_id}", headers=headers)


def test_generate_quiz_logs_drop_reasons_without_leaking_question_text(client, phase4b_headers, monkeypatch, caplog):
    import logging
    import llm as llm_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "bloom_drop_log.txt")

    secret_marker = "zzz_super_secret_marker_zzz"
    valid_questions = [
        _bloom_fix_question(1, "scenario", "analyze", "Compare the processes of evaporation and condensation.", "They are reverse phase changes of water."),
        _bloom_fix_question(2, "scenario", "analyze", "Examine how temperature differences drive the water cycle.", "Temperature differences drive evaporation and condensation."),
        _bloom_fix_question(3, "scenario", "analyze", "Analyze why groundwater levels change seasonally, long after clouds release precipitation.", "Seasonal infiltration and evaporation change groundwater levels."),
    ]
    # Dropped for a known reason (true_false isn't an allowed type at
    # "analyze") -- its question text carries a marker that must never
    # reach the log, only the drop reason category should.
    dropped_question = {
        "id": 4, "type": "true_false", "bloom_level": "analyze",
        "question": f"True or False: the {secret_marker} affects groundwater.",
        "options": ["True", "False"], "correctAnswer": "A",
        "explanation": "Explained in source 1.", "source_index": 1
    }

    def fake_generate_json(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": [{"id": i, "level": "analyze"} for i in range(1, 4)]}
        return {"questions": valid_questions + [dropped_question]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    with caplog.at_level(logging.INFO, logger="main"):
        res = client.get(
            "/generate-quiz", headers=headers,
            params={"topic": "water cycle", "levels": "analyze", "count": 3}
        )
    assert res.status_code == 200
    assert len(res.json()["questions"]) == 3

    drop_logs = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert any("dropped 1: type 'true_false' not allowed for 'analyze'" in msg for msg in drop_logs)
    assert all(secret_marker not in r.getMessage() for r in caplog.records)

    client.delete(f"/books/{book_id}", headers=headers)


def test_list_questions_rejects_invalid_filters(client, phase4b_headers):
    headers = phase4b_headers
    assert client.get("/questions", headers=headers, params={"level": "bogus"}).status_code == 422
    assert client.get("/questions", headers=headers, params={"level": "apply,bogus"}).status_code == 422
    assert client.get("/questions", headers=headers, params={"check": "bogus"}).status_code == 422
    assert client.get("/questions", headers=headers, params={"limit": 0}).status_code == 422
    assert client.get("/questions", headers=headers, params={"offset": -1}).status_code == 422
    assert client.get("/questions", headers=headers, params={"type": "bogus"}).status_code == 422
    assert client.get("/questions", headers=headers, params={"type": "mcq,bogus"}).status_code == 422


# --- Fix round 4, item 7: Question Bank filters -- a document dropdown
# and type chips, combinable with the level/check/source/topic filters
# already there. ---
def test_list_questions_filters_by_document(client, phase4b_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_a_id = _upload_water_cycle_doc(client, headers, "bank_filter_doc_a.txt")
    book_b_id = _upload_water_cycle_doc(client, headers, "bank_filter_doc_b.txt")

    # Fix round 8: distinct phrasing per question (not a shared "Doc A/B
    # filter question N" template) -- that template's own word overlap
    # alone was enough to trip the near-duplicate Jaccard check between
    # every pair in the same batch, regardless of this test's actual
    # subject. Real water-cycle vocabulary is still included so each
    # question also clears the grounding check.
    seed_a = [
        _bloom_fix_question(1, "true_false", "remember", "True or False: heat from the sun causes water to evaporate from oceans.", "A"),
        _bloom_fix_question(
            2, "short_answer", "understand", "Explain how tiny droplets gather together to form clouds.",
            "Answer."
        ),
        _bloom_fix_question(
            3, "scenario", "apply", "A town's wells draw on groundwater stored underground in aquifers -- how does rain replenish that supply?",
            "Answer."
        ),
    ]
    seed_b = [
        _bloom_fix_question(
            1, "true_false", "remember", "True or False: water vapor cools and turns into droplets during condensation.", "A"
        ),
        _bloom_fix_question(
            2, "short_answer", "understand",
            "Explain why precipitation can fall as rain, snow, sleet, or hail.", "Answer."
        ),
        _bloom_fix_question(
            3, "scenario", "apply",
            "A gardener notices water vapor leaving a plant's leaves and roots on a hot day -- how does transpiration explain this?",
            "Answer."
        ),
    ]
    state = {"seed": seed_a}

    def fake_generate_json(prompt, schema, system=None):
        seed = state["seed"]
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": i, "level": q["bloom_level"]} for i, q in enumerate(seed, start=1)]}
        return {"questions": seed}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res_a = client.get(
        "/generate-quiz", headers=headers,
        params={
            "topic": "doc filter topic a", "levels": "remember,understand,apply", "count": 3,
            "book_ids": str(book_a_id)
        }
    )
    assert res_a.status_code == 200

    state["seed"] = seed_b
    res_b = client.get(
        "/generate-quiz", headers=headers,
        params={
            "topic": "doc filter topic b", "levels": "remember,understand,apply", "count": 3,
            "book_ids": str(book_b_id)
        }
    )
    assert res_b.status_code == 200

    list_a = client.get("/questions", headers=headers, params={"book_id": book_a_id}).json()
    assert list_a["total"] == 3
    assert all(item["source"]["book_name"] == "bank_filter_doc_a.txt" for item in list_a["items"])

    list_b = client.get("/questions", headers=headers, params={"book_id": book_b_id}).json()
    assert list_b["total"] == 3
    assert all(item["source"]["book_name"] == "bank_filter_doc_b.txt" for item in list_b["items"])

    client.delete(f"/books/{book_a_id}", headers=headers)
    client.delete(f"/books/{book_b_id}", headers=headers)


def test_list_questions_filters_by_type_and_combines_with_level(client, phase4b_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "bank_filter_type.txt")

    # Deliberately varied vocabulary across all three -- sharing a common
    # template phrase would give every pair >=2 shared grounding terms and
    # trip item 3's embedding-based near-duplicate escalation under this
    # suite's fake (identical-vector) embeddings, dropping ones this test
    # needs to survive. short_answer is only a valid type at understand/
    # apply (bloom.py), never remember -- an invalid (type, level) pairing
    # is silently dropped by _validate_quiz_questions.
    seed = [
        _bloom_fix_question(1, "true_false", "remember", "True or False: water evaporates due to heat from the sun.", "A"),
        _bloom_fix_question(2, "short_answer", "understand", "Explain why condensation forms clouds in the atmosphere.", "Water vapor cools and clumps into droplets."),
        _bloom_fix_question(
            3, "short_answer", "apply",
            "A farmer wants to plan irrigation around seasonal rainfall. How would understanding the water cycle help?",
            "Tracking evaporation and precipitation patterns guides irrigation timing."
        ),
    ]

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": i, "level": q["bloom_level"]} for i, q in enumerate(seed, start=1)]}
        return {"questions": seed}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "type filter topic", "levels": "remember,understand,apply", "count": 3}
    )
    assert res.status_code == 200

    # type alone
    by_type = client.get(
        "/questions", headers=headers,
        params={"topic": "type filter topic", "type": "short_answer"}
    ).json()
    assert {item["type"] for item in by_type["items"]} == {"short_answer"}
    assert len(by_type["items"]) == 2

    # type combined with level
    combined = client.get(
        "/questions", headers=headers,
        params={"topic": "type filter topic", "type": "short_answer", "level": "understand"}
    ).json()
    assert len(combined["items"]) == 1
    assert combined["items"][0]["type"] == "short_answer"
    assert combined["items"][0]["bloom_level"] == "understand"

    client.delete(f"/books/{book_id}", headers=headers)


def test_list_questions_filters_by_multiple_levels(client, phase4b_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "bloom_multilevel_filter.txt")

    seed = [
        _bloom_fix_question(
            1, "true_false", "remember", "Multilevel filter remember question about heat warming the Earth's surface.",
            "A"
        ),
        _bloom_fix_question(
            2, "short_answer", "understand",
            "Multilevel filter understand question about condensation forming tiny droplets.", "Answer."
        ),
        _bloom_fix_question(
            3, "scenario", "apply",
            "Multilevel filter apply question about groundwater stored in aquifers underground.", "Answer."
        ),
    ]

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": i, "level": q["bloom_level"]} for i, q in enumerate(seed, start=1)]}
        return {"questions": seed}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "multilevel filter topic", "levels": "remember,understand,apply", "count": 3}
    )
    assert res.status_code == 200

    list_res = client.get(
        "/questions", headers=headers,
        params={"topic": "multilevel filter topic", "level": "remember,apply"}
    )
    assert list_res.status_code == 200
    items = list_res.json()["items"]
    levels_seen = {item["bloom_level"] for item in items}
    assert levels_seen == {"remember", "apply"}
    assert all(item["bloom_level"] != "understand" for item in items)

    client.delete(f"/books/{book_id}", headers=headers)


# -----------------------------
# PHASE 4B EXTRA: VARIETY -- RECENT QUESTIONS STAY USER-SCOPED
# -----------------------------
def test_generate_quiz_recent_questions_appear_in_prompt_and_stay_user_scoped(
    client, phase4b_headers, phase4b_other_headers, monkeypatch
):
    import llm as llm_module
    import main as main_module

    headers_a = phase4b_headers
    headers_b = phase4b_other_headers
    main.limiter.reset()

    book_a = _upload_water_cycle_doc(client, headers_a, "bloom_recent_a.txt")

    marker = "zzz_recent_marker_zzz"
    seed_questions = [
        _bloom_fix_question(1, "scenario", "apply", f"Apply the water cycle to explain {marker} in a city.", "Because of evaporation and condensation."),
        _bloom_fix_question(2, "scenario", "apply", f"A farmer asks about {marker} and irrigation timing.", "Irrigation should follow the water cycle stages."),
        _bloom_fix_question(3, "scenario", "apply", f"Explain {marker} for a coastal town's water supply.", "Coastal towns rely on evaporation-driven rainfall."),
    ]
    captured_prompts_a = []

    def fake_generate_json_seed(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": i, "level": "apply"} for i in range(1, 4)]}
        captured_prompts_a.append(prompt)
        return {"questions": seed_questions}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json_seed)

    # First quiz seeds the Question table with the marker-bearing texts.
    res1 = client.get(
        "/generate-quiz", headers=headers_a,
        params={"topic": "water cycle", "levels": "apply", "count": 3}
    )
    assert res1.status_code == 200

    # Second quiz, same topic: this prompt must list those seeded
    # questions as "do not repeat".
    main.limiter.reset()
    second_batch = [
        _bloom_fix_question(10, "scenario", "apply", "A brand new distinct question about the water cycle.", "A fresh distinct answer."),
        _bloom_fix_question(11, "scenario", "apply", "Another brand new distinct question about clouds.", "Another fresh distinct answer."),
        _bloom_fix_question(12, "scenario", "apply", "A third brand new distinct question about rainfall.", "A third fresh distinct answer."),
    ]

    def fake_generate_json_second(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": i, "level": "apply"} for i in range(1, 4)]}
        captured_prompts_a.append(prompt)
        return {"questions": second_batch}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json_second)

    res2 = client.get(
        "/generate-quiz", headers=headers_a,
        params={"topic": "water cycle", "levels": "apply", "count": 3}
    )
    assert res2.status_code == 200

    last_prompt_a = captured_prompts_a[-1]
    assert marker in last_prompt_a
    assert "Do not repeat or closely paraphrase" in last_prompt_a

    # A second user, same topic string, must never see user A's questions
    # (nor even the "do not repeat" block at all, since they have no
    # history of their own yet).
    main.limiter.reset()
    book_b = _upload_water_cycle_doc(client, headers_b, "bloom_recent_b.txt")
    captured_prompts_b = []

    def fake_generate_json_b(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": i, "level": "apply"} for i in range(1, 4)]}
        captured_prompts_b.append(prompt)
        return {"questions": [
            _bloom_fix_question(1, "scenario", "apply", "User B's own distinct water cycle question.", "User B's own answer."),
            _bloom_fix_question(2, "scenario", "apply", "User B's second distinct question.", "User B's second answer."),
            _bloom_fix_question(3, "scenario", "apply", "User B's third distinct question.", "User B's third answer."),
        ]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json_b)

    res3 = client.get(
        "/generate-quiz", headers=headers_b,
        params={"topic": "water cycle", "levels": "apply", "count": 3}
    )
    assert res3.status_code == 200
    assert marker not in captured_prompts_b[0]
    assert "Do not repeat" not in captured_prompts_b[0]

    client.delete(f"/books/{book_a}", headers=headers_a)
    client.delete(f"/books/{book_b}", headers=headers_b)


# -----------------------------
# PHASE 4D: SINGLE-QUESTION REGENERATE + QUESTION BANK SUMMARY
# -----------------------------
@pytest.fixture(scope="session")
def phase4d_headers(client):
    main.limiter.reset()
    _register(client, "phase4d_test_user", "Phase4dpass1!")
    return _auth_headers(client, "phase4d_test_user", "Phase4dpass1!")


@pytest.fixture(scope="session")
def phase4d_other_headers(client):
    main.limiter.reset()
    _register(client, "phase4d_other_user", "Phase4dopass1!")
    return _auth_headers(client, "phase4d_other_user", "Phase4dopass1!")


def _seed_three_questions_and_get_apply_target(client, headers, monkeypatch, filename, topic="water cycle"):
    """
    Generates a 3-question quiz (remember/understand/apply, all agreed by
    the mocked checker) via the real /generate-quiz route, and returns
    (book_id, the_apply_question) -- the question dict the regenerate
    tests below act on.
    """
    import llm as llm_module
    import main as main_module

    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, filename)

    # Fix round 8: real water-cycle vocabulary (for the grounding check)
    # and genuinely distinct phrasing per question (so the shared-
    # template wording itself doesn't trip the near-duplicate Jaccard
    # check between these three).
    seed = [
        _bloom_fix_question(
            1, "true_false", "remember", "True or False: heat from the sun causes water to evaporate from oceans.", "A"
        ),
        _bloom_fix_question(
            2, "short_answer", "understand", "Explain how tiny droplets gather together to form clouds.",
            "Water vapor cools and clumps into droplets."
        ),
        _bloom_fix_question(
            3, "scenario", "apply",
            "A town's wells draw on groundwater stored underground in aquifers -- how does rain replenish that supply?",
            "Rain infiltrates the soil and seeps down into the aquifers."
        ),
    ]

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": i, "level": q["bloom_level"]} for i, q in enumerate(seed, start=1)]}
        return {"questions": seed}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": topic, "levels": "remember,understand,apply", "count": 3}
    )
    assert res.status_code == 200, res.text
    target = next(q for q in res.json()["questions"] if q["bloom_level"] == "apply")
    return book_id, target


def test_regenerate_question_keeps_id_and_level_updates_text(client, phase4d_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4d_headers
    book_id, target = _seed_three_questions_and_get_apply_target(client, headers, monkeypatch, "regen_basic.txt")
    question_id = target["question_id"]

    main.limiter.reset()
    replacement = _bloom_fix_question(1, "scenario", "apply", "A brand new distinct apply-level question.", "A brand new answer.")

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": 1, "level": "apply"}]}
        return {"questions": [replacement]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.post(f"/questions/{question_id}/regenerate", headers=headers)
    assert res.status_code == 200
    data = res.json()
    assert data["question_id"] == question_id
    assert data["bloom_level"] == "apply"
    assert data["bloom_check"] == "verified"
    assert data["question"] == "A brand new distinct apply-level question."
    assert data["question"] != target["question"]

    # Confirm it's the SAME row, updated in place.
    list_res = client.get("/questions", headers=headers, params={"topic": "water cycle"})
    matching = [item for item in list_res.json()["items"] if item["question_id"] == question_id]
    assert len(matching) == 1
    assert matching[0]["question"] == "A brand new distinct apply-level question."

    client.delete(f"/books/{book_id}", headers=headers)


def test_regenerate_question_with_different_allowed_type(client, phase4d_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4d_headers
    book_id, target = _seed_three_questions_and_get_apply_target(client, headers, monkeypatch, "regen_type.txt")
    question_id = target["question_id"]
    assert target["type"] == "scenario"

    main.limiter.reset()
    replacement = _bloom_fix_question(1, "short_answer", "apply", "A short-answer apply-level replacement.", "A replacement answer.")

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": 1, "level": "apply"}]}
        return {"questions": [replacement]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.post(f"/questions/{question_id}/regenerate", headers=headers, json={"type": "short_answer"})
    assert res.status_code == 200
    data = res.json()
    assert data["type"] == "short_answer"
    assert data["bloom_level"] == "apply"
    assert data["question"] == "A short-answer apply-level replacement."

    client.delete(f"/books/{book_id}", headers=headers)


def test_regenerate_question_rejects_type_not_allowed_for_level(client, phase4d_headers, monkeypatch):
    headers = phase4d_headers
    book_id, target = _seed_three_questions_and_get_apply_target(client, headers, monkeypatch, "regen_badtype.txt")
    question_id = target["question_id"]

    main.limiter.reset()
    # "interview" is not one of apply's allowed types (mcq/scenario/short_answer).
    res = client.post(f"/questions/{question_id}/regenerate", headers=headers, json={"type": "interview"})
    assert res.status_code == 400

    client.delete(f"/books/{book_id}", headers=headers)


def test_regenerate_question_other_user_gets_404(client, phase4d_headers, phase4d_other_headers, monkeypatch):
    headers = phase4d_headers
    other_headers = phase4d_other_headers
    book_id, target = _seed_three_questions_and_get_apply_target(client, headers, monkeypatch, "regen_404.txt")
    question_id = target["question_id"]

    main.limiter.reset()
    res = client.post(f"/questions/{question_id}/regenerate", headers=other_headers)
    assert res.status_code == 404

    client.delete(f"/books/{book_id}", headers=headers)


def test_regenerate_question_returns_503_on_llm_unavailable(client, phase4d_headers, monkeypatch):
    import llm as llm_module

    headers = phase4d_headers
    book_id, target = _seed_three_questions_and_get_apply_target(client, headers, monkeypatch, "regen_503.txt")
    question_id = target["question_id"]

    main.limiter.reset()

    def raise_unavailable(*a, **kw):
        raise llm_module.LLMUnavailableError("boom")

    monkeypatch.setattr(llm_module, "generate_json", raise_unavailable)

    res = client.post(f"/questions/{question_id}/regenerate", headers=headers)
    assert res.status_code == 503
    assert res.json()["detail"] == main.AI_BUSY_DETAIL

    client.delete(f"/books/{book_id}", headers=headers)


def test_regenerate_question_retries_with_a_different_type_when_first_fails(client, phase4d_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4d_headers
    book_id, target = _seed_three_questions_and_get_apply_target(client, headers, monkeypatch, "regen_retry_type.txt")
    question_id = target["question_id"]
    assert target["type"] == "scenario"

    main.limiter.reset()

    quiz_call = {"n": 0}
    mcq_replacement = _bloom_fix_question(
        1, "mcq", "apply", "A brand new mcq apply-level question.", "A",
        options=["Alpha", "Beta", "Gamma", "Delta"]
    )

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": 1, "level": "apply"}]}
        quiz_call["n"] += 1
        if quiz_call["n"] == 1:
            return {"questions": []}  # first attempt (type=scenario): nothing usable
        return {"questions": [mcq_replacement]}  # second attempt (a different allowed type): succeeds

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.post(f"/questions/{question_id}/regenerate", headers=headers)
    assert res.status_code == 200
    data = res.json()
    assert data["type"] == "mcq"
    assert data["bloom_level"] == "apply"
    assert quiz_call["n"] == 2

    client.delete(f"/books/{book_id}", headers=headers)


def test_regenerate_question_both_attempts_fail_returns_422(client, phase4d_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4d_headers
    book_id, target = _seed_three_questions_and_get_apply_target(client, headers, monkeypatch, "regen_both_fail.txt")
    question_id = target["question_id"]

    main.limiter.reset()

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": 1, "level": "apply"}]}
        return {"questions": []}  # every attempt comes back empty

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.post(f"/questions/{question_id}/regenerate", headers=headers)
    assert res.status_code == 422
    assert res.json()["detail"] == (
        "Couldn't write a different question on this topic. Try another question type, or edit this one yourself."
    )

    client.delete(f"/books/{book_id}", headers=headers)


def test_regenerate_question_logs_drop_reasons_without_leaking_text(client, phase4d_headers, monkeypatch, caplog):
    import logging
    import llm as llm_module
    import main as main_module

    headers = phase4d_headers
    book_id, target = _seed_three_questions_and_get_apply_target(client, headers, monkeypatch, "regen_drop_log.txt")
    question_id = target["question_id"]

    main.limiter.reset()

    secret_marker = "zzz_regen_secret_zzz"
    # true_false isn't an allowed type at "apply" -- dropped for that reason
    # on every attempt, regardless of which type was being tried.
    bad_question = {
        "id": 1, "type": "true_false", "bloom_level": "apply",
        "question": f"True or False: {secret_marker} is real.",
        "options": ["True", "False"], "correctAnswer": "A",
        "explanation": "Explained in source 1.", "source_index": 1
    }

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": [{"id": 1, "level": "apply"}]}
        return {"questions": [bad_question]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    with caplog.at_level(logging.INFO, logger="main"):
        res = client.post(f"/questions/{question_id}/regenerate", headers=headers)
    assert res.status_code == 422

    drop_logs = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert any("not allowed for 'apply'" in msg for msg in drop_logs)
    assert all(secret_marker not in r.getMessage() for r in caplog.records)

    client.delete(f"/books/{book_id}", headers=headers)


def test_questions_summary_counts(client, phase4d_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase4d_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "regen_summary.txt")

    # Fix round 7b: distinct phrasing per question -- the original seed
    # here ("Summary remember/understand/apply question.") all shared
    # enough words (jaccard=0.5, exactly the near-duplicate threshold) to
    # get dropped by _drop_near_duplicates as a three-way near-duplicate,
    # which only ended up "flagged" (rather than silently dropped and
    # topped up) by coincidence, via the top-up's own separate check
    # cascade -- a cascade round 7b, item 2 deliberately removed (topped-
    # up questions are now left "unchecked" instead). Reusing the same
    # non-colliding wording as test_generate_quiz_mismatch_regenerates_
    # once_then_flags_remaining keeps this test about /questions/summary's
    # own counting, not an accidental near-duplicate interaction.
    initial = [
        _bloom_fix_question(1, "true_false", "remember", "True or False: heat causes evaporation, the step before condensation.", "A"),
        _bloom_fix_question(2, "short_answer", "understand", "Explain condensation in your own words.", "Water vapor cools into droplets."),
        _bloom_fix_question(
            3, "scenario", "apply",
            "A hiker sees clouds. Apply the water cycle to explain why.", "Condensation is occurring."
        ),
    ]
    regenerated_apply = _bloom_fix_question(
        10, "scenario", "apply",
        "A farmer wants to use the water cycle to plan irrigation. How would they apply it?",
        "They would track evaporation and precipitation patterns."
    )

    quiz_call = {"n": 0}

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            # Disagrees on the "apply" one both times -- stays flagged
            # after the one regeneration attempt.
            if quiz_call["n"] == 1:
                return {"items": [
                    {"id": 1, "level": "remember"},
                    {"id": 2, "level": "understand"},
                    {"id": 3, "level": "create"},
                ]}
            return {"items": [{"id": 1, "level": "create"}]}

        quiz_call["n"] += 1
        if quiz_call["n"] == 1:
            return {"questions": initial}
        return {"questions": [regenerated_apply]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    res = client.get(
        "/generate-quiz", headers=headers,
        params={"topic": "summary counts topic", "levels": "remember,understand,apply", "count": 3}
    )
    assert res.status_code == 200
    questions = res.json()["questions"]
    flagged_count = sum(1 for q in questions if q["bloom_check"] == "flagged")
    assert flagged_count >= 1

    summary = client.get("/questions/summary", headers=headers).json()
    assert summary["total"] >= 3
    assert summary["flagged"] >= flagged_count
    assert sum(summary["by_level"].values()) == summary["total"]

    client.delete(f"/books/{book_id}", headers=headers)


# -----------------------------
# PHASE 4 FIXES: NEAR-DUPLICATE QUESTIONS GET DROPPED + TOPPED UP
# -----------------------------
def test_generate_quiz_drops_near_duplicate_and_tops_up(client, phase4b_headers, monkeypatch, caplog):
    import logging
    import llm as llm_module
    import main as main_module

    headers = phase4b_headers
    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "bloom_near_dup.txt")

    # Q2 and Q3 are near-identical rewordings of the same "understand"
    # question ("rivers" vs "lakes" is the only real difference) -- high
    # enough word overlap to trip the Jaccard near-duplicate check.
    initial = [
        _bloom_fix_question(1, "true_false", "remember", "True or False: heat causes evaporation, the step before condensation.", "A"),
        _bloom_fix_question(
            2, "short_answer", "understand",
            "Explain why water evaporates from oceans and rivers due to heat from the sun.",
            "Heat from the sun causes evaporation."
        ),
        _bloom_fix_question(
            3, "short_answer", "understand",
            "Explain why water evaporates from oceans and lakes due to heat from the sun.",
            "Heat from the sun causes evaporation."
        ),
    ]
    topped_up_question = _bloom_fix_question(
        4, "scenario", "apply", "A hiker sees clouds forming overhead. Apply the water cycle to explain why.",
        "Condensation is occurring."
    )

    quiz_call = {"n": 0}
    classifier_call = {"n": 0}

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            classifier_call["n"] += 1
            if classifier_call["n"] == 1:
                return {"items": [{"id": i, "level": q["bloom_level"]} for i, q in enumerate(initial, start=1)]}
            return {"items": [{"id": 1, "level": "apply"}]}  # recheck of the topped-up question

        quiz_call["n"] += 1
        if quiz_call["n"] == 1:
            return {"questions": initial}
        return {"questions": [topped_up_question]}

    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    with caplog.at_level(logging.INFO, logger="main"):
        res = client.get(
            "/generate-quiz", headers=headers,
            params={"topic": "water cycle", "levels": "remember,understand,apply", "count": 3}
        )
    assert res.status_code == 200
    data = res.json()
    questions = data["questions"]
    assert len(questions) == 3

    levels_present = [q["bloom_level"] for q in questions]
    assert levels_present.count("understand") == 1  # the near-duplicate was dropped
    assert "apply" in levels_present  # backfilled by the existing top-up mechanism
    assert quiz_call["n"] == 2  # initial generation + exactly one top-up call

    drop_logs = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert any("too similar to another question in this quiz" in msg for msg in drop_logs)

    client.delete(f"/books/{book_id}", headers=headers)


# --- Fix round 4, item 3: embedding-based escalation catches a pair
# worded completely differently but testing the exact same fact -- the
# kind of duplicate pure word-overlap (Jaccard) alone would miss. Unit
# tests against _drop_near_duplicates directly (no HTTP/book upload
# needed) since it's a pure function of a question list. ---
def test_drop_near_duplicates_catches_semantic_duplicate_via_embeddings(monkeypatch):
    import numpy as np
    import embeddings

    q1 = (
        "True or False: inheritance models an is-a relationship between "
        "a base class and a derived class."
    )
    q2 = (
        "Explain whether inheritance truly captures a parent-child is-a "
        "relationship in object-oriented design."
    )
    q3 = "A hiker notices clouds forming overhead. What process is at work?"
    questions = [{"id": 1, "question": q1}, {"id": 2, "question": q2}, {"id": 3, "question": q3}]

    # q1/q2 share real vocabulary ("inheritance", "relationship") but are
    # worded differently enough that Jaccard alone wouldn't drop either --
    # a real embedding model would still recognize they ask the same
    # thing, simulated here with a high dot product for that pair only.
    vectors_by_text = {
        q1: [1.0, 0.0, 0.0],
        q2: [0.99, 0.14, 0.0],
        q3: [0.0, 0.0, 1.0],
    }
    assert main._jaccard_similarity(q1, q2) < main.NEAR_DUPLICATE_JACCARD_THRESHOLD

    def fake_embed_documents(texts, max_wait_seconds=None, on_batch_done=None):
        return np.array([vectors_by_text[t] for t in texts])

    monkeypatch.setattr(embeddings, "embed_documents", fake_embed_documents)

    drop_log = []
    result = main._drop_near_duplicates(questions, drop_log)

    assert [q["id"] for q in result] == [1, 3]  # question 2 dropped as a duplicate of 1
    assert "too similar to another question in this quiz" in drop_log


def test_drop_near_duplicates_never_escalates_without_shared_vocabulary(monkeypatch):
    # Two questions sharing nothing real never even reach the embedding
    # check -- even a hostile fake that would call every pair a duplicate
    # can't drop either of them, and is never actually called (confirming
    # this isn't just "the threshold happened not to trip").
    import embeddings

    questions = [
        {"id": 1, "question": "Define polymorphism in object-oriented programming."},
        {"id": 2, "question": "A hiker notices clouds forming overhead. What process is at work?"},
    ]

    def fake_embed_documents(texts, max_wait_seconds=None, on_batch_done=None):
        pytest.fail("embed_documents should never be called -- no pair shares enough vocabulary to need it")

    monkeypatch.setattr(embeddings, "embed_documents", fake_embed_documents)

    result = main._drop_near_duplicates(questions, [])
    assert [q["id"] for q in result] == [1, 2]


def test_drop_near_duplicates_falls_back_to_jaccard_only_when_embeddings_are_busy(monkeypatch):
    import embeddings

    q1 = (
        "True or False: inheritance models an is-a relationship between "
        "a base class and a derived class."
    )
    q2 = (
        "Explain whether inheritance truly captures a parent-child is-a "
        "relationship in object-oriented design."
    )
    questions = [{"id": 1, "question": q1}, {"id": 2, "question": q2}]

    def raise_busy(texts, max_wait_seconds=None, on_batch_done=None):
        raise embeddings.EmbeddingServiceBusyError("busy")

    monkeypatch.setattr(embeddings, "embed_documents", raise_busy)

    # Neither question is dropped -- a busy embedding service degrades to
    # the pre-existing Jaccard-only behaviour instead of failing the quiz.
    result = main._drop_near_duplicates(questions, [])
    assert [q["id"] for q in result] == [1, 2]


# --- Fix round 5, item 5: _drop_near_duplicates also checks against
# questions already used elsewhere in the SAME paper, not just within
# the current batch -- extended via `already_used_texts`. ---
def test_drop_near_duplicates_catches_a_duplicate_of_an_already_used_text(monkeypatch):
    import numpy as np
    import embeddings

    new_q = "Explain whether inheritance truly captures a parent-child is-a relationship."
    already_used = "True or False: inheritance models an is-a relationship between a base class and a derived class."
    questions = [{"id": 1, "question": new_q}]

    def fake_embed_documents(texts, max_wait_seconds=None, on_batch_done=None):
        return np.array([[1.0, 0.0] for _ in texts])

    monkeypatch.setattr(embeddings, "embed_documents", fake_embed_documents)
    drop_log = []
    result = main._drop_near_duplicates(questions, drop_log, already_used_texts=[already_used])

    assert result == []
    assert "already used elsewhere in this paper" in drop_log[0]


def test_drop_near_duplicates_never_drops_an_already_used_text_itself(monkeypatch):
    # already_used_texts can only ever block a NEW question -- it's never
    # itself a candidate to drop (it's already committed elsewhere).
    import embeddings

    questions = [{"id": 1, "question": "Define polymorphism in object-oriented programming."}]

    def fail_if_called(texts, max_wait_seconds=None, on_batch_done=None):
        pytest.fail("no shared vocabulary -- embeddings should never be called")

    monkeypatch.setattr(embeddings, "embed_documents", fail_if_called)
    result = main._drop_near_duplicates(
        questions, [], already_used_texts=["A hiker notices clouds forming overhead. What process is at work?"]
    )
    assert [q["id"] for q in result] == [1]


def test_drop_near_duplicates_already_used_texts_defaults_to_no_change(monkeypatch):
    questions = [{"id": 1, "question": "Q1"}, {"id": 2, "question": "Q2 with totally different words"}]
    result = main._drop_near_duplicates(questions, [])
    assert [q["id"] for q in result] == [1, 2]


# --- Fix round 8, item 9: EITHER/OR alternative slots are always
# compared for a near-duplicate, even with zero shared vocabulary. ---
def test_drop_near_duplicates_force_pairs_catches_duplicate_with_no_shared_vocabulary(monkeypatch):
    import numpy as np
    import embeddings

    # Deliberately no shared real vocabulary at all -- on its own this
    # pair would never even reach the embedding check (see
    # test_drop_near_duplicates_never_escalates_without_shared_vocabulary
    # above), but an EITHER/OR pair is forced into it regardless, since
    # two alternatives worded completely differently are still just as
    # much a duplicate if they're really asking the same thing.
    q1 = "Sketch a diagram illustrating how a derived class overrides a base class method."
    q2 = "A student is building a shape library. Explain the design choice they should make."
    assert not main._shares_grounding_terms(q1, q2)
    questions = [{"id": 1, "question": q1}, {"id": 2, "question": q2}]

    def fake_embed_documents(texts, max_wait_seconds=None, on_batch_done=None):
        return np.array([[1.0, 0.0] for _ in texts])

    monkeypatch.setattr(embeddings, "embed_documents", fake_embed_documents)

    drop_log = []
    result = main._drop_near_duplicates(questions, drop_log, force_pairs={(0, 1)})

    assert [q["id"] for q in result] == [1]
    assert "too similar to another question in this quiz" in drop_log


def test_drop_near_duplicates_without_force_pairs_still_skips_unrelated_questions(monkeypatch):
    # Same two questions as above, but without force_pairs -- confirms
    # the new parameter is strictly opt-in and changes nothing for every
    # existing caller (the plain Quiz Builder, which never passes it).
    import embeddings

    q1 = "Sketch a diagram illustrating how a derived class overrides a base class method."
    q2 = "A student is building a shape library. Explain the design choice they should make."
    questions = [{"id": 1, "question": q1}, {"id": 2, "question": q2}]

    def fail_if_called(texts, max_wait_seconds=None, on_batch_done=None):
        pytest.fail("no shared vocabulary and no force_pairs -- embeddings should never be called")

    monkeypatch.setattr(embeddings, "embed_documents", fail_if_called)

    result = main._drop_near_duplicates(questions, [])
    assert [q["id"] for q in result] == [1, 2]


class _FakeEitherOrSlot:
    def __init__(self, number, option):
        self.number = number
        self.option = option


def test_either_or_force_pairs_matches_up_option_a_and_b_by_slot_number():
    slot_12a = _FakeEitherOrSlot("12", "a")
    slot_12b = _FakeEitherOrSlot("12", "b")
    slot_13 = _FakeEitherOrSlot("13", None)  # a plain, non-alternative slot
    slot_windows = [(slot_12a, object()), (slot_12b, object()), (slot_13, object())]

    questions = [
        {"id": 1, "question": "Q for 12(a)", "source_index": 1},
        {"id": 2, "question": "Q for 13", "source_index": 3},
        {"id": 3, "question": "Q for 12(b)", "source_index": 2},
    ]

    assert main._either_or_force_pairs(questions, slot_windows) == {(0, 2)}


def test_either_or_force_pairs_empty_when_no_either_or_slots():
    slot_13 = _FakeEitherOrSlot("13", None)
    slot_14 = _FakeEitherOrSlot("14", None)
    slot_windows = [(slot_13, object()), (slot_14, object())]
    questions = [
        {"id": 1, "question": "Q for 13", "source_index": 1},
        {"id": 2, "question": "Q for 14", "source_index": 2},
    ]

    assert main._either_or_force_pairs(questions, slot_windows) == set()


class _FakePageContent:
    def __init__(self, content):
        self.content = content


# --- Fix round 8, item 10: the Quiz Builder's own grounding check --
# a question's answer must share real vocabulary with SOME retrieved
# chunk, not just whatever source_index it happened to cite. ---
def test_filter_grounded_in_any_drops_a_question_with_no_real_overlap_with_any_source():
    top_pages = [
        (0.9, _FakePageContent("AI calls dropped from 9 to 5 after the change.")),
        (0.5, _FakePageContent("The paper also covers memory usage and latency.")),
    ]
    questions = [
        {
            "id": 1, "question": "Why did the number of AI calls drop from 9 to 5?",
            "correctAnswer": "Because responses were batched across multiple questions per request.",
        },
    ]

    drop_log = []
    result = main._filter_grounded_in_any(questions, top_pages, drop_log)

    assert result == []
    assert "not grounded in the retrieved sources" in drop_log


def test_filter_grounded_in_any_keeps_a_question_grounded_in_any_retrieved_chunk():
    # The question's own source_index-like association is irrelevant here --
    # it only needs to overlap with ANY of the retrieved chunks, not
    # specifically the first one.
    top_pages = [
        (0.9, _FakePageContent("Unrelated chunk about memory usage and latency.")),
        (0.5, _FakePageContent("AI calls dropped from 9 to 5 after the change.")),
    ]
    questions = [
        {"id": 1, "question": "How many AI calls were made?", "correctAnswer": "The number dropped to 5."},
    ]

    result = main._filter_grounded_in_any(questions, top_pages, [])
    assert [q["id"] for q in result] == [1]


# -----------------------------
# FIX ROUND 5 FOLLOW-UP, ITEM 1: the merged quality+bloom-level check
# (_check_quality_and_bloom_levels) replaces the old, separate classifier
# call and answer-key call with ONE combined call per pass -- like
# _drop_near_duplicates, a pure-ish function of a question list + sources
# (plus the few extra params needed for the regenerate-on-mismatch path),
# tested directly (no HTTP/book upload needed). `level` in the fake's
# response always matches each question's own bloom_level here, so these
# tests exercise only the answer-key half; the Bloom-mismatch half (which
# this same merged function also handles) has its own dedicated tests
# elsewhere (regenerate-on-mismatch via the paper endpoints).
# -----------------------------
def _fake_window(content):
    import types
    return types.SimpleNamespace(content=content)


def test_check_quality_and_bloom_levels_fixes_a_wrong_answer_and_marking_scheme(monkeypatch):
    import llm as llm_module

    top_pages = [(1.0, _fake_window("A process control block (PCB) stores process state."))]
    questions = [{
        "id": 1, "question": "What does a PCB store?", "correctAnswer": "Process Control Board details.",
        "source_index": 1, "marks": 2, "marking_scheme": [{"point": "wrong", "marks": 2}],
        "bloom_level": "remember",
    }]

    def fake(prompt, schema, system=None):
        return {"items": [{
            "id": 1, "level": "remember", "reused_example": False,
            "verdict": "wrong_answer", "reason": "PCB stands for Process Control Block.",
            "corrected_answer": "Process Control Block state.",
            "corrected_marking_scheme": [{"point": "Correct term: Process Control Block", "marks": 2}]
        }]}

    monkeypatch.setattr(llm_module, "generate_json", fake)
    result = main._check_quality_and_bloom_levels(questions, "topic", top_pages, [])

    assert len(result) == 1
    assert result[0]["correctAnswer"] == "Process Control Block state."
    assert result[0]["marking_scheme"] == [{"point": "Correct term: Process Control Block", "marks": 2}]
    assert result[0]["bloom_check"] == "verified"


def test_check_quality_and_bloom_levels_drops_circular_and_unsupported_questions(monkeypatch):
    import llm as llm_module

    top_pages = [(1.0, _fake_window("Some real source content about loops."))]
    questions = [
        {"id": 1, "question": "What is a loop?", "correctAnswer": "A loop.", "source_index": 1,
         "bloom_level": "remember"},
        {"id": 2, "question": "What is private inheritance?", "correctAnswer": "x", "source_index": 1,
         "bloom_level": "remember"},
    ]

    def fake(prompt, schema, system=None):
        return {"items": [
            {"id": 1, "level": "remember", "reused_example": False,
             "verdict": "circular", "reason": "the answer just repeats the stem"},
            {"id": 2, "level": "remember", "reused_example": False,
             "verdict": "unsupported", "reason": "private inheritance isn't covered in the source"},
        ]}

    monkeypatch.setattr(llm_module, "generate_json", fake)
    drop_log = []
    result = main._check_quality_and_bloom_levels(questions, "topic", top_pages, drop_log)

    assert result == []
    assert any("circular" in r and "repeats the stem" in r for r in drop_log)
    assert any("unsupported" in r and "private inheritance" in r for r in drop_log)


def test_check_quality_and_bloom_levels_ignores_a_corrected_scheme_that_sums_wrong(monkeypatch):
    import llm as llm_module

    top_pages = [(1.0, _fake_window("Some source content."))]
    original_scheme = [{"point": "original", "marks": 2}]
    questions = [{
        "id": 1, "question": "Q", "correctAnswer": "A", "source_index": 1,
        "marks": 2, "marking_scheme": original_scheme, "bloom_level": "remember",
    }]

    def fake(prompt, schema, system=None):
        return {"items": [{
            "id": 1, "level": "remember", "reused_example": False,
            "verdict": "wrong_answer", "reason": "x", "corrected_answer": "Fixed answer.",
            # Sums to 3, not the question's own 2 marks -- must be rejected.
            "corrected_marking_scheme": [{"point": "a", "marks": 2}, {"point": "b", "marks": 1}]
        }]}

    monkeypatch.setattr(llm_module, "generate_json", fake)
    result = main._check_quality_and_bloom_levels(questions, "topic", top_pages, [])

    assert result[0]["correctAnswer"] == "Fixed answer."
    assert result[0]["marking_scheme"] == original_scheme


def test_check_quality_and_bloom_levels_degrades_gracefully_when_ai_is_busy(monkeypatch):
    import llm as llm_module

    top_pages = [(1.0, _fake_window("content"))]
    questions = [{"id": 1, "question": "Q", "correctAnswer": "A", "source_index": 1, "bloom_level": "remember"}]

    def raise_busy(prompt, schema, system=None):
        raise llm_module.LLMUnavailableError("busy")

    monkeypatch.setattr(llm_module, "generate_json", raise_busy)
    result = main._check_quality_and_bloom_levels(questions, "topic", top_pages, [])

    assert result == questions
    assert result[0]["bloom_check"] == "unchecked"


def test_check_quality_and_bloom_levels_keeps_a_question_with_no_matching_response_item(monkeypatch):
    import llm as llm_module

    top_pages = [(1.0, _fake_window("content"))]
    questions = [{"id": 1, "question": "Q", "correctAnswer": "A", "source_index": 1, "bloom_level": "remember"}]

    monkeypatch.setattr(llm_module, "generate_json", lambda prompt, schema, system=None: {"items": []})
    result = main._check_quality_and_bloom_levels(questions, "topic", top_pages, [])

    assert result == questions
    assert result[0]["bloom_check"] == "unchecked"


def test_check_quality_and_bloom_levels_regenerates_once_on_a_level_mismatch(monkeypatch):
    """
    The merged check still does the old classifier's "regenerate once,
    then flag" dance -- this is the actual call-count win (one combined
    call does both jobs every pass, including the recheck pass).
    """
    import llm as llm_module

    top_pages = [(1.0, _fake_window("Some source content about recursion."))]
    questions = [{
        "id": 1, "question": "Define recursion.", "correctAnswer": "A.",
        "source_index": 1, "bloom_level": "remember", "type": "short_answer",
        "marks": 2, "marking_scheme": [{"point": "x", "marks": 2}],
    }]
    calls = {"quiz": 0, "quality": 0}

    def fake(prompt, schema, system=None):
        if schema is main.QUALITY_CHECK_SCHEMA:
            calls["quality"] += 1
            # First call: disagrees (mismatch -> triggers a regen). Second
            # call (the recheck of the regenerated replacement): agrees.
            level = "understand" if calls["quality"] == 1 else "remember"
            return {"items": [{"id": 1, "level": level, "reused_example": False, "verdict": "ok", "reason": "ok"}]}

        calls["quiz"] += 1
        return {"questions": [{
            "id": 1, "type": "mcq", "bloom_level": "remember",
            "question": "A new question about recursion.", "explanation": "x", "source_index": 1,
            "options": ["Option A", "Option B", "Option C", "Option D"], "correctAnswer": "A",
            "marks": 2, "marking_scheme": [{"point": "x", "marks": 2}],
        }]}

    monkeypatch.setattr(llm_module, "generate_json", fake)
    result = main._check_quality_and_bloom_levels(
        questions, "topic", top_pages, [], marks_by_level={"remember": 2}, paper_kind="written"
    )

    assert calls["quiz"] == 1  # exactly one regeneration attempt
    assert calls["quality"] == 2  # the first check + one recheck of the replacement
    assert result[0]["bloom_check"] == "verified"
    assert result[0]["question"] == "A new question about recursion."


# --- Fix round 4, item 6: a near-duplicate of a question already in the
# user's Bank is MARKED (duplicate_of_id), not silently skipped, at save
# time -- same similarity rule as item 3. ---
def test_save_generated_questions_marks_near_duplicate_already_in_the_bank(client, monkeypatch):
    import numpy as np
    import embeddings

    username, _headers = _fresh_phase6c_user(client)
    user_id = _user_id(username)

    existing_text = (
        "True or False: inheritance models an is-a relationship between "
        "a base class and a derived class."
    )
    new_text = (
        "Explain whether inheritance truly captures a parent-child is-a "
        "relationship in object-oriented design."
    )
    assert main._jaccard_similarity(existing_text, new_text) < main.NEAR_DUPLICATE_JACCARD_THRESHOLD

    db = TestSessionLocal()
    try:
        existing = main.Question(
            user_id=user_id, topic="oop_bank_dedup", type="true_false", bloom_level="remember",
            bloom_check="verified", question=existing_text,
            correct_answer="A", explanation="Already in the bank.",
        )
        db.add(existing)
        db.commit()
        existing_id = existing.id
    finally:
        db.close()

    def fake_embed_documents(texts, max_wait_seconds=None, on_batch_done=None):
        vectors_by_text = {existing_text: np.array([1.0, 0.0]), new_text: np.array([0.99, 0.14])}
        return np.array([vectors_by_text[t] for t in texts])

    monkeypatch.setattr(embeddings, "embed_documents", fake_embed_documents)

    new_question = {
        "id": 1, "type": "short_answer", "bloom_level": "understand", "bloom_check": "verified",
        "question": new_text, "correctAnswer": "Yes, inheritance models an is-a relationship.",
        "explanation": "A fresh explanation.",
    }

    db2 = TestSessionLocal()
    try:
        response = main._save_generated_questions(db2, user_id, "oop_bank_dedup", [new_question], [])
        new_id = response[0]["question_id"]
        assert response[0]["duplicate_of_id"] == existing_id

        saved = db2.query(main.Question).filter(main.Question.id == new_id).first()
        assert saved.duplicate_of_id == existing_id
    finally:
        db2.query(main.Question).filter(main.Question.id.in_([existing_id, new_id])).delete(synchronize_session=False)
        db2.commit()
        db2.close()


def test_save_generated_questions_leaves_duplicate_of_id_null_when_nothing_matches(client, monkeypatch):
    import embeddings

    username, _headers = _fresh_phase6c_user(client)
    user_id = _user_id(username)

    def fail_if_called(*a, **kw):
        pytest.fail("embed_documents should not be called -- no existing bank questions to compare against")

    monkeypatch.setattr(embeddings, "embed_documents", fail_if_called)

    new_question = {
        "id": 1, "type": "mcq", "bloom_level": "remember", "bloom_check": "verified",
        "question": "A brand new question with nothing in the bank yet.",
        "correctAnswer": "A", "options": ["A", "B", "C", "D"],
        "explanation": "x",
    }

    db = TestSessionLocal()
    try:
        response = main._save_generated_questions(db, user_id, "fresh_bank_topic_xyz", [new_question], [])
        new_id = response[0]["question_id"]
        assert response[0]["duplicate_of_id"] is None
    finally:
        db.query(main.Question).filter(main.Question.id == new_id).delete(synchronize_session=False)
        db.commit()
        db.close()


# -----------------------------
# PHASE 5B: EXAM PAPER GENERATION
# -----------------------------
@pytest.fixture(scope="session")
def phase5b_headers(client):
    main.limiter.reset()
    _register(client, "phase5b_test_user", "Phase5bpass1!")
    return _auth_headers(client, "phase5b_test_user", "Phase5bpass1!")


@pytest.fixture(scope="session")
def phase5b_other_headers(client):
    main.limiter.reset()
    _register(client, "phase5b_other_user", "Phase5bopass1!")
    return _auth_headers(client, "phase5b_other_user", "Phase5bopass1!")


PAPER_BOOK_CONTENT = "\n\n".join(
    f"Paragraph {i}: sample study material about computer networking concept number {i}, "
    "covering routing tables, switching hardware, and protocol layering in enough depth "
    "to fill a distinct chunk of text for exam-paper generation testing."
    for i in range(1, 41)
).encode()

# A small, fast pattern for most tests: 2 questions worth 2 marks (Section
# A, "low" marks band) + 2 questions worth 5 marks (Section B, "mid" marks
# band) -- 4 slots total, no either_or pairs to keep assertions simple.
SMALL_PATTERN = {
    "key": "small_test", "name": "Small Test Pattern", "duration_minutes": 30,
    "paper_kind": "written",
    "sections": [
        {
            "key": "A", "title": "Section A", "instructions": "Answer all.",
            "marks_each": 2, "num_questions": 2, "choice": "none"
        },
        {
            "key": "B", "title": "Section B", "instructions": "Answer all.",
            "marks_each": 5, "num_questions": 2, "choice": "none"
        },
    ],
}
SMALL_BLOOM_TARGETS = {
    "remember": 25, "understand": 25, "apply": 25, "analyze": 25, "evaluate": 0, "create": 0
}


def _upload_paper_doc(client, headers, filename="paper_source.txt"):
    res = client.post(
        "/upload-book", headers=headers,
        files={"file": (filename, PAPER_BOOK_CONTENT, "text/plain")}
    )
    assert res.status_code == 202, res.text
    assert res.json()["status"] == "ready"  # JOBS_SYNC=true: already processed
    return res.json()["book_id"]


# Deliberately much shorter than PAPER_BOOK_CONTENT -- chunks into far
# fewer pages, for unit-weighting tests that need two books of visibly
# different size ("by_size" weighting should treat them differently;
# "equal" should not).
SHORT_PAPER_BOOK_CONTENT = "\n\n".join(
    f"Short paragraph {i} with a little bit of sample text for a small test document."
    for i in range(1, 4)
).encode()


def _upload_short_paper_doc(client, headers, filename="short_paper_source.txt"):
    res = client.post(
        "/upload-book", headers=headers,
        files={"file": (filename, SHORT_PAPER_BOOK_CONTENT, "text/plain")}
    )
    assert res.status_code == 202, res.text
    assert res.json()["status"] == "ready"
    return res.json()["book_id"]


def _create_paper(client, headers, book_ids, pattern=None, bloom_targets=None, title="Test Paper"):
    res = client.post(
        "/papers", headers=headers,
        json={
            "title": title,
            "pattern": pattern or SMALL_PATTERN,
            "bloom_targets": bloom_targets or SMALL_BLOOM_TARGETS,
            "book_ids": book_ids,
        }
    )
    assert res.status_code == 200, res.text
    return res.json()


_PAPER_LABEL_TO_LEVEL = {}


def _paper_label_to_level_map():
    if not _PAPER_LABEL_TO_LEVEL:
        import bloom as bloom_module
        for key in bloom_module.level_keys():
            _PAPER_LABEL_TO_LEVEL[bloom_module.get_level(key).label] = key
    return _PAPER_LABEL_TO_LEVEL


def _distinct_fake_embeddings(texts, max_wait_seconds=None, on_batch_done=None):
    """
    Shared fake for paper tests that aren't about near-duplicate detection
    (Fix round 5, item 5 added a cross-paper check -- _drop_near_
    duplicates' `already_used_texts`). embed_documents is also what real
    document ingestion uses to index an uploaded book (so it can't just
    raise busy here -- that would fail the upload itself), but the test
    suite's autouse fake embeddings return an IDENTICAL vector for every
    text, so two fakes' questions that happen to quote overlapping real
    source text (common on a small test document used by several slots)
    would otherwise always score a perfect embedding match and get
    misjudged a duplicate. One deterministic, hash-seeded unit vector per
    DISTINCT text keeps ingestion working normally while making two
    actually-different texts score near zero instead of a guaranteed 1.0.
    """
    import hashlib
    import numpy as np
    vectors = []
    for text in texts:
        seed = int(hashlib.sha256(text.encode()).hexdigest(), 16) % (2**32)
        vector = np.random.default_rng(seed).normal(size=16)
        vectors.append(vector / np.linalg.norm(vector))
    return np.array(vectors)


def _disable_near_duplicate_detection(monkeypatch):
    """
    For paper tests that aren't about near-duplicate detection at all:
    PAPER_BOOK_CONTENT's 40 paragraphs are deliberately near-identical
    templated sentences (only the paragraph/concept number differs), so
    ANY two fake questions that quote a source snippet verbatim -- a
    completely reasonable thing for a test fake to do, just not how a
    real LLM phrases a question -- score a high Jaccard match regardless
    of which words are quoted. Neutralizes both of _drop_near_duplicates'
    checks (Jaccard here, embedding similarity via _distinct_fake_
    embeddings) so these tests exercise only what they're actually about.
    """
    import embeddings
    monkeypatch.setattr(embeddings, "embed_documents", _distinct_fake_embeddings)
    monkeypatch.setattr(main, "_jaccard_similarity", lambda text_a, text_b: 0.0)


def _make_paper_llm_fake(monkeypatch=None):
    """
    A generate_json fake good for the whole Phase 5B flow: for any
    non-classifier/non-quality-check schema, it invents exactly as many
    questions as the prompt's "write exactly N question(s) at this
    level" bullets ask for, each tagged with the requested bloom_level
    (and marks/marking_scheme when the bullet is marks-aware), with
    source_index assigned 1..N in call order so main.generate_paper's
    source_index-based slot matching has something real to match
    against. For CLASSIFIER_SCHEMA (plain Quiz Builder) or QUALITY_CHECK_
    SCHEMA (paper generation's merged check) calls it agrees with
    whatever level each question text was invented at -- and, for the
    merged schema, always reports verdict "ok" too -- so no mismatch/
    regeneration or answer-key-drop branch fires unless a test overrides
    this fake.

    `monkeypatch`, if given, also neutralizes near-duplicate detection
    (see _disable_near_duplicate_detection) -- PAPER_BOOK_CONTENT's 40
    paragraphs share almost all their real vocabulary verbatim, so two
    different questions quoting two different windows of it would
    otherwise often look like a near-duplicate once dedup runs more than
    once per paper. Tests not about generation/duplication at all should
    always pass their own `monkeypatch` fixture through here instead of
    adding that call separately.
    """
    import main as main_module
    import paper as paper_module
    if monkeypatch is not None:
        _disable_near_duplicate_detection(monkeypatch)
    label_to_level = _paper_label_to_level_map()
    counter = {"n": 0}
    level_by_text = {}

    def fake(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA or schema is main_module.QUALITY_CHECK_SCHEMA:
            items = []
            tail = prompt.split("Questions:\n", 1)[1] if "Questions:\n" in prompt else ""
            for line in tail.strip().split("\n"):
                m = re.match(r"(\d+)\.\s*(?:\(grounded in source \[\d+\]\)\s*)?(.*)", line.strip())
                if not m:
                    continue
                entry = {"id": int(m.group(1)), "level": level_by_text.get(m.group(2).strip(), "remember")}
                if schema is main_module.QUALITY_CHECK_SCHEMA:
                    entry["reused_example"] = False
                    entry["verdict"] = "ok"
                    entry["reason"] = "ok"
                items.append(entry)
            return {"items": items}

        # Parse each numbered source's real text out of the prompt, so the
        # fake's generated questions can quote a snippet of it -- Phase 5B's
        # grounding check (main._is_grounded) requires real term overlap
        # with the slot's own source window, so a generic placeholder
        # question text would get dropped as "not grounded".
        sources_text = prompt.split("Sources:\n", 1)[1] if "Sources:\n" in prompt else ""
        source_content_by_index = {
            int(m.group(1)): m.group(2).strip()
            for m in re.finditer(r"\[(\d+)\]\s*(.*?)(?=\n\n\[\d+\]|\Z)", sources_text, re.DOTALL)
        }

        questions = []
        source_index = 0
        for match in re.finditer(
            r"- ([A-Za-z]+) -- write exactly (\d+) question\(s\) at this level"
            r"(?:, each worth EXACTLY (\d+) marks)?",
            prompt
        ):
            label, count, marks = match.group(1), int(match.group(2)), match.group(3)
            level_key = label_to_level[label]
            marks_int = int(marks) if marks is not None else 2
            # Pick a type this (level, marks, "written") slot actually
            # allows -- bloom.py's per-level types and paper.py's marks-band
            # types don't always overlap the way a naive "short vs long"
            # guess would assume (e.g. remember never allows short_answer).
            allowed_types = paper_module.allowed_types_for_slot(level_key, marks_int, "written") or ["short_answer"]
            chosen_type = allowed_types[0]

            for _ in range(count):
                counter["n"] += 1
                source_index += 1
                snippet = " ".join(source_content_by_index.get(source_index, "").split()[:15])
                text = f"Generated paper question #{counter['n']} about {level_key}: {snippet}".strip()
                level_by_text[text] = level_key
                q = {
                    "id": counter["n"], "type": chosen_type, "bloom_level": level_key,
                    "question": text, "explanation": "A sample explanation.", "source_index": source_index,
                }
                if chosen_type == "mcq":
                    q["options"] = ["Option A", "Option B", "Option C", "Option D"]
                    q["correctAnswer"] = "A"
                elif chosen_type == "true_false":
                    q["options"] = ["True", "False"]
                    q["correctAnswer"] = "A"
                else:
                    q["correctAnswer"] = "A sample correct answer."
                if marks is not None:
                    q["marks"] = marks_int
                    q["marking_scheme"] = [{"point": "Correctness", "marks": marks_int}]
                questions.append(q)

        return {"questions": questions}

    return fake


def test_verb_guard_regenerates_a_question_opened_with_the_wrong_levels_verb(monkeypatch):
    # Phase 5 fixes from browser testing, item 5: "Propose a..." is a
    # Create verb (bloom.py), so writing it for an Apply slot should trip
    # the cheap lexical guard and trigger exactly one regeneration call
    # that explicitly asks the model to avoid "propose" this time.
    from types import SimpleNamespace
    import bloom as bloom_module

    window = SimpleNamespace(content="Congestion control adjusts the sender's rate based on feedback from the network.")
    top_pages = [(1.0, window)]
    drop_log = []
    questions = [{
        "id": 1, "type": "short_answer", "bloom_level": "apply",
        "question": "Propose a new congestion-control scheme for this network.",
        "correctAnswer": "A sample answer.", "explanation": "A sample explanation.",
        "marks": 5, "marking_scheme": [{"point": "Correctness", "marks": 5}], "source_index": 1,
    }]

    verb_hit = bloom_module.classify_by_verbs(questions[0]["question"])
    assert verb_hit["level"] == "create" and verb_hit["matched"] == "propose"

    captured_prompts = []

    def fake_generate_json(prompt, schema=None, system=None):
        captured_prompts.append(prompt)
        return {"questions": [{
            "id": 1, "type": "short_answer", "bloom_level": "apply",
            "question": "How would you use the sliding window technique to manage flow on this link?",
            "correctAnswer": "A sample answer.", "explanation": "A sample explanation.",
            "marks": 5, "marking_scheme": [{"point": "Correctness", "marks": 5}], "source_index": 1,
        }]}

    monkeypatch.setattr(main.llm, "generate_json", fake_generate_json)

    result = main._apply_verb_guard(questions, "Networking", top_pages, drop_log, [], {"apply": 5}, "written")

    assert len(captured_prompts) == 1
    assert "propose" in captured_prompts[0].lower()
    assert "avoid" in captured_prompts[0].lower()
    assert result[0]["question"] != "Propose a new congestion-control scheme for this network."
    assert bloom_module.classify_by_verbs(result[0]["question"])["level"] in (None, "apply")


def test_verb_guard_leaves_questions_alone_when_verbs_match_their_level(monkeypatch):
    from types import SimpleNamespace

    window = SimpleNamespace(content="Some source text.")
    top_pages = [(1.0, window)]
    questions = [{
        "id": 1, "type": "short_answer", "bloom_level": "remember",
        "question": "Define the term 'checksum' as used in this chapter.",
        "correctAnswer": "A.", "explanation": "E.", "marks": 2,
        "marking_scheme": [{"point": "x", "marks": 2}], "source_index": 1,
    }]

    def fail_if_called(*args, **kwargs):
        raise AssertionError("verb guard should not regenerate a correctly-leveled question")

    monkeypatch.setattr(main.llm, "generate_json", fail_if_called)

    result = main._apply_verb_guard(questions, "Networking", top_pages, [], [], {"remember": 2}, "written")
    assert result[0]["question"] == "Define the term 'checksum' as used in this chapter."


def test_create_paper_builds_plan_without_any_llm_call(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_create.txt")

    def fail_generate_json(*a, **kw):
        raise AssertionError("generate_json should not be called during paper creation")
    monkeypatch.setattr(llm_module, "generate_json", fail_generate_json)

    data = _create_paper(client, headers, [book_id], title="Unit Test Paper")

    assert data["status"] == "draft"
    assert len(data["plan"]) == 4
    assert len(data["slots"]) == 4
    assert all(slot["question"] is None for slot in data["slots"])
    assert data["warnings"] == []
    assert set(data["blueprint_target"].keys()) == set(data["blueprint_planned"]["by_level"].keys())


# -----------------------------
# FIX ROUND 6, ITEM 4: optional header fields (subject code, exam date,
# class/division, institution) are saved with the paper and round-trip
# through both create and PATCH update.
# -----------------------------
def test_create_paper_accepts_optional_header_fields(client, phase5b_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_header_fields.txt")

    res = client.post(
        "/papers", headers=headers,
        json={
            "title": "Header Fields Paper", "pattern": SMALL_PATTERN, "bloom_targets": SMALL_BLOOM_TARGETS,
            "book_ids": [book_id], "subject": "Networks", "subject_code": "CS301",
            "exam_date": "2026-03-14", "class_division": "III B.Tech CSE - A",
            "institution": "Example Institute of Technology",
        }
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["subject_code"] == "CS301"
    assert data["exam_date"] == "2026-03-14"
    assert data["class_division"] == "III B.Tech CSE - A"
    assert data["institution"] == "Example Institute of Technology"


def test_create_paper_header_fields_default_to_null(client, phase5b_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_header_fields_default.txt")
    data = _create_paper(client, headers, [book_id], title="No Header Fields Paper")
    assert data["subject_code"] is None
    assert data["exam_date"] is None
    assert data["class_division"] is None
    assert data["institution"] is None


def test_update_paper_sets_and_clears_header_fields(client, phase5b_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_header_fields_update.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Update Header Fields Paper")

    res = client.patch(
        f"/papers/{paper_data['id']}", headers=headers,
        json={"subject_code": "CS301", "exam_date": "2026-03-14", "class_division": "III CSE - A",
              "institution": "Example Institute"}
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["subject_code"] == "CS301"
    assert data["exam_date"] == "2026-03-14"
    assert data["class_division"] == "III CSE - A"
    assert data["institution"] == "Example Institute"

    # Blanking a field back out clears it (same convention as subject).
    res2 = client.patch(f"/papers/{paper_data['id']}", headers=headers, json={"subject_code": "  "})
    assert res2.status_code == 200, res2.text
    assert res2.json()["subject_code"] is None
    # Fields not mentioned in this second PATCH are left untouched.
    assert res2.json()["institution"] == "Example Institute"


def test_update_paper_header_fields_are_owner_only(client, phase5b_headers, phase5b_other_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_header_fields_owner.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Owner Only Header Paper")

    res = client.patch(
        f"/papers/{paper_data['id']}", headers=phase5b_other_headers, json={"institution": "Hijacked"}
    )
    assert res.status_code == 404


def test_create_paper_rejects_invalid_pattern(client, phase5b_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_bad_pattern.txt")
    bad_pattern = dict(SMALL_PATTERN, sections=[dict(SMALL_PATTERN["sections"][0], num_questions=0)])

    res = client.post(
        "/papers", headers=headers,
        json={
            "title": "Bad Pattern", "pattern": bad_pattern,
            "bloom_targets": SMALL_BLOOM_TARGETS, "book_ids": [book_id]
        }
    )
    assert res.status_code == 422
    assert isinstance(res.json()["detail"], list) and res.json()["detail"]


def test_create_paper_rejects_attempt_count_exceeding_num_questions(client, phase5b_headers):
    # Phase 5 fixes from browser testing, item 4: "attempt any 6 of 5" is
    # structurally impossible (there aren't 6 questions to pick from) and
    # must 422, matching the frontend's live "attempt > num_questions"
    # validation that disables "Preview plan" for the same input.
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_bad_attempt.txt")
    bad_pattern = dict(
        SMALL_PATTERN,
        sections=[dict(SMALL_PATTERN["sections"][0], choice="any_n", attempt=6, num_questions=5)]
    )

    res = client.post(
        "/papers", headers=headers,
        json={
            "title": "Attempt Exceeds Count", "pattern": bad_pattern,
            "bloom_targets": SMALL_BLOOM_TARGETS, "book_ids": [book_id]
        }
    )
    assert res.status_code == 422
    assert any("exceeds" in detail for detail in res.json()["detail"])


def test_create_paper_rejects_invalid_bloom_targets(client, phase5b_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_bad_targets.txt")
    bad_targets = {"remember": 50, "understand": 10}  # sums to 60, not 100

    res = client.post(
        "/papers", headers=headers,
        json={
            "title": "Bad Targets", "pattern": SMALL_PATTERN,
            "bloom_targets": bad_targets, "book_ids": [book_id]
        }
    )
    assert res.status_code == 422
    assert isinstance(res.json()["detail"], list) and res.json()["detail"]


def test_create_paper_rejects_other_users_book(client, phase5b_headers, phase5b_other_headers):
    other_book_id = _upload_paper_doc(client, phase5b_other_headers, "paper_other_owner.txt")

    res = client.post(
        "/papers", headers=phase5b_headers,
        json={
            "title": "Not Mine", "pattern": SMALL_PATTERN,
            "bloom_targets": SMALL_BLOOM_TARGETS, "book_ids": [other_book_id]
        }
    )
    assert res.status_code == 404


def test_create_paper_warns_when_pattern_needs_more_questions_than_documents_can_support(
    client, phase5b_headers
):
    """
    Fix round 9, item 2: a live re-test found a 3-page/9-chunk document
    could only actually supply 19 distinct questions for a 28-slot
    paper. The teacher should see a capacity warning at creation time
    (before any AI call), not discover empty slots ~10 minutes later.
    """
    headers = phase5b_headers
    book_id = _upload_short_paper_doc(client, headers, "capacity_warning_small.txt")

    db = TestSessionLocal()
    try:
        chunk_count = (
            db.query(main.Page)
            .filter(main.Page.book_id == book_id, main.Page.is_front_matter.is_(False))
            .count()
        )
    finally:
        db.close()
    capacity = chunk_count * main.QUESTIONS_PER_CHUNK_CAPACITY_ESTIMATE
    num_questions = capacity + 5

    pattern = {
        "key": "capacity_test", "name": "Capacity Test Pattern", "duration_minutes": 60, "paper_kind": "written",
        "sections": [{
            "key": "A", "title": "Section A", "instructions": "Answer all.",
            "marks_each": 2, "num_questions": num_questions, "choice": "none",
        }],
    }
    bloom_targets = {"remember": 100, "understand": 0, "apply": 0, "analyze": 0, "evaluate": 0, "create": 0}
    data = _create_paper(
        client, headers, [book_id], pattern=pattern, bloom_targets=bloom_targets, title="Capacity Warning Paper"
    )

    assert any("distinct questions" in w for w in data["warnings"])
    assert any(str(capacity) in w and str(num_questions) in w for w in data["warnings"])


def test_create_paper_no_capacity_warning_when_documents_have_plenty_of_content(client, phase5b_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "capacity_warning_big.txt")

    data = _create_paper(client, headers, [book_id], title="Plenty Of Content Paper")  # SMALL_PATTERN: 4 slots

    assert not any("distinct questions" in w for w in data["warnings"])


def test_create_paper_default_unit_weighting_is_equal_regardless_of_size(client, phase5b_headers):
    headers = phase5b_headers
    big_book = _upload_paper_doc(client, headers, "weights_equal_big.txt")
    small_book = _upload_short_paper_doc(client, headers, "weights_equal_small.txt")

    data = _create_paper(client, headers, [big_book, small_book], title="Equal Weights Paper")
    assert data["unit_weights"] == {str(big_book): 1, str(small_book): 1}


def test_create_paper_by_size_unit_weighting_uses_chunk_counts(client, phase5b_headers):
    headers = phase5b_headers
    big_book = _upload_paper_doc(client, headers, "weights_by_size_big.txt")
    small_book = _upload_short_paper_doc(client, headers, "weights_by_size_small.txt")

    res = client.post(
        "/papers", headers=headers,
        json={
            "title": "By Size Weights Paper", "pattern": SMALL_PATTERN,
            "bloom_targets": SMALL_BLOOM_TARGETS, "book_ids": [big_book, small_book],
            "unit_weighting": "by_size",
        }
    )
    assert res.status_code == 200, res.text
    weights = res.json()["unit_weights"]
    assert weights[str(big_book)] > weights[str(small_book)] > 0


def test_create_paper_custom_unit_weighting_uses_given_weights(client, phase5b_headers):
    headers = phase5b_headers
    book_a = _upload_paper_doc(client, headers, "weights_custom_a.txt")
    book_b = _upload_short_paper_doc(client, headers, "weights_custom_b.txt")

    res = client.post(
        "/papers", headers=headers,
        json={
            "title": "Custom Weights Paper", "pattern": SMALL_PATTERN,
            "bloom_targets": SMALL_BLOOM_TARGETS, "book_ids": [book_a, book_b],
            "unit_weighting": "custom", "unit_weights": {str(book_a): 5, str(book_b): 1},
        }
    )
    assert res.status_code == 200, res.text
    assert res.json()["unit_weights"] == {str(book_a): 5.0, str(book_b): 1.0}


def test_create_paper_custom_unit_weighting_requires_weights_for_every_book(client, phase5b_headers):
    headers = phase5b_headers
    book_a = _upload_paper_doc(client, headers, "weights_missing_a.txt")
    book_b = _upload_short_paper_doc(client, headers, "weights_missing_b.txt")

    res = client.post(
        "/papers", headers=headers,
        json={
            "title": "Missing Weight Paper", "pattern": SMALL_PATTERN,
            "bloom_targets": SMALL_BLOOM_TARGETS, "book_ids": [book_a, book_b],
            "unit_weighting": "custom", "unit_weights": {str(book_a): 5},
        }
    )
    assert res.status_code == 422

    res2 = client.post(
        "/papers", headers=headers,
        json={
            "title": "No Weights At All Paper", "pattern": SMALL_PATTERN,
            "bloom_targets": SMALL_BLOOM_TARGETS, "book_ids": [book_a, book_b],
            "unit_weighting": "custom",
        }
    )
    assert res2.status_code == 422


def test_create_paper_rejects_unknown_unit_weighting(client, phase5b_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "weights_unknown_mode.txt")
    res = client.post(
        "/papers", headers=headers,
        json={
            "title": "Bad Weighting Paper", "pattern": SMALL_PATTERN,
            "bloom_targets": SMALL_BLOOM_TARGETS, "book_ids": [book_id],
            "unit_weighting": "bogus",
        }
    )
    assert res.status_code == 422


def test_generate_fills_all_slots_and_blueprint_actual_matches_plan(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_generate_full.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Full Generate Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))

    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202, res.text
    assert res.json()["status"] == "ready"  # JOBS_SYNC=true: already generated

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    assert detail["status"] == "ready"
    assert all(slot["question"] is not None for slot in detail["slots"])
    assert detail["warnings"] == []

    for slot in detail["slots"]:
        q = slot["question"]
        assert q["marks"] == slot["marks"]
        assert sum(p["marks"] for p in q["marking_scheme"]) == slot["marks"]

    assert detail["blueprint_actual"]["by_level"] == detail["blueprint_planned"]["by_level"]


def test_blueprint_actual_counts_flagged_question_at_detected_level(client, phase5b_headers, monkeypatch):
    # Phase 5 fixes from browser testing, item 3: blueprint_actual must
    # reflect the REAL mix on the paper, so a flagged question's marks
    # move to its detected level, not the intended one it was planned at
    # (blueprint_planned keeps using the intended level, unchanged).
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_blueprint_actual.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Blueprint Actual Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    slot = next(s for s in detail["slots"] if s["marks"] == 2 and s["bloom_level"] == "remember")

    db = TestSessionLocal()
    try:
        question = db.query(main.Question).filter(main.Question.id == slot["question"]["question_id"]).first()
        question.bloom_check = "flagged"
        question.detected_level = "apply"
        db.commit()
    finally:
        db.close()

    detail2 = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    # Planned (the plan's intended level) is untouched by the flag...
    assert detail2["blueprint_planned"]["by_level"]["remember"] == detail["blueprint_planned"]["by_level"]["remember"]
    # ...but actual moves this slot's 2 marks from remember to apply.
    assert detail2["blueprint_actual"]["by_level"]["remember"] == detail["blueprint_actual"]["by_level"]["remember"] - 2
    assert detail2["blueprint_actual"]["by_level"]["apply"] == detail["blueprint_actual"]["by_level"]["apply"] + 2


def test_generate_with_no_usable_questions_leaves_warnings_but_stays_ready(client, phase5b_headers, monkeypatch):
    import llm as llm_module
    import main as main_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_empty_slots.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Empty Slots Paper")

    def fake_generate_json(prompt, schema, system=None):
        if schema is main_module.CLASSIFIER_SCHEMA:
            return {"items": []}
        return {"questions": []}
    monkeypatch.setattr(llm_module, "generate_json", fake_generate_json)

    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202
    assert res.json()["status"] == "ready"

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    assert detail["status"] == "ready"
    assert all(slot["question"] is None for slot in detail["slots"])
    assert len(detail["warnings"]) >= 1
    assert "couldn't generate a question for this slot" in detail["warnings"][0]


def test_generate_only_fills_slots_still_empty(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_partial_fill.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Partial Fill Paper")

    db = TestSessionLocal()
    try:
        user_id = db.query(main.User).filter(main.User.username == "phase5b_test_user").first().id
        slot0_marks = paper_data["slots"][0]["marks"]
        existing = main.Question(
            user_id=user_id, book_id=book_id, topic="pre-existing", type="short_answer",
            bloom_level="remember", bloom_check="unchecked",
            question="A question already sitting in this slot.",
            correct_answer="Pre-existing answer.", explanation="Pre-existing explanation.",
            marks=slot0_marks, marking_scheme=json.dumps([{"point": "x", "marks": slot0_marks}]),
        )
        db.add(existing)
        db.flush()
        slot0 = db.query(main.PaperQuestion).filter(main.PaperQuestion.id == paper_data["slots"][0]["id"]).first()
        slot0.question_id = existing.id
        db.commit()
        existing_id = existing.id
    finally:
        db.close()

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202
    assert res.json()["status"] == "ready"

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    assert detail["slots"][0]["question"]["question_id"] == existing_id  # untouched
    assert all(slot["question"] is not None for slot in detail["slots"])


def test_generate_never_mixes_two_books_sources_in_one_call(client, phase5b_headers, monkeypatch):
    # Phase 5B quality fix: grouping slots purely by (level, marks) let one
    # generate_json call's numbered sources span two different books --
    # the real bug this reproduces is a CN-labelled slot (CRC/Hamming
    # content) coming back answered from the NS document's encryption
    # content instead. Grouping now includes book_id, so this must never
    # happen: no single call's "Sources:" block may contain both books'
    # distinctive marker text.
    import llm as llm_module

    headers = phase5b_headers
    book_a = _upload_paper_doc(client, headers, "grounding_book_a.txt")  # contains "networking"
    book_b = _upload_short_paper_doc(client, headers, "grounding_book_b.txt")  # contains "small test document"
    paper_data = _create_paper(client, headers, [book_a, book_b], title="Grounding Paper")

    # Force two slots (one per book) into the exact same (level, marks)
    # group, regardless of what plan_paper happened to assign naturally.
    db = TestSessionLocal()
    try:
        slots = (
            db.query(main.PaperQuestion)
            .filter(main.PaperQuestion.paper_id == paper_data["id"])
            .order_by(main.PaperQuestion.position)
            .all()
        )
        slot_a, slot_b = slots[0], slots[1]
        slot_a.bloom_level = "remember"
        slot_a.book_id = book_a
        slot_b.bloom_level = "remember"
        slot_b.book_id = book_b
        db.commit()
    finally:
        db.close()

    captured_sources = []

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": []}
        sources_text = prompt.split("Sources:\n", 1)[1] if "Sources:\n" in prompt else ""
        captured_sources.append(sources_text)
        return {"questions": []}
    monkeypatch.setattr(llm_module, "generate_json", fake)

    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)

    assert len(captured_sources) >= 2
    for sources_text in captured_sources:
        has_a = "networking" in sources_text
        has_b = "small test document" in sources_text
        assert not (has_a and has_b), "a single call's sources must never span two different books"
    assert any("networking" in s for s in captured_sources)
    assert any("small test document" in s for s in captured_sources)


def test_generate_exhausts_wait_budget_then_fails_and_retry_fills_empty_slots(
    client, phase5b_headers, monkeypatch
):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_busy.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Busy Paper")

    # Keep the retry/backoff fast and deterministic: no real waiting, and a
    # budget small enough that even the first (60s) wait exceeds it, so the
    # job gives up on its very first busy response.
    monkeypatch.setattr(main.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(main, "PAPER_JOB_MAX_WAIT_SECONDS", 30.0)

    def raise_unavailable(*a, **kw):
        raise llm_module.LLMUnavailableError("boom")
    monkeypatch.setattr(llm_module, "generate_json", raise_unavailable)

    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202
    assert res.json()["status"] == "failed"  # JOBS_SYNC=true: already ran and hit the busy error

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    assert detail["status"] == "failed"
    assert detail["error"] == "AI service is busy, click Generate to continue"
    assert detail["waiting_for_ai"] is False  # cleared, not left stuck mid-wait
    assert all(slot["question"] is None for slot in detail["slots"])

    # Retry with a working mock -- nothing was saved from the failed
    # attempt, so this fills every slot.
    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    res2 = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res2.status_code == 202
    assert res2.json()["status"] == "ready"

    detail2 = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    assert all(slot["question"] is not None for slot in detail2["slots"])


def test_generate_waits_out_two_busy_responses_then_succeeds_with_no_manual_retry(
    client, phase5b_headers, monkeypatch
):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_busy_then_ok.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Busy Then OK Paper")

    paper_id = paper_data["id"]
    waiting_flags_seen = []
    wait_resume_at_seen = []

    def fake_sleep(seconds):
        # Captures whether the DB shows waiting_for_ai=True *while* the
        # job is paused -- a concurrent GET /papers/{id}/status would see
        # exactly this, mid-wait, from a different request/thread.
        db = TestSessionLocal()
        try:
            row = db.query(main.Paper).filter(main.Paper.id == paper_id).first()
            waiting_flags_seen.append(row.waiting_for_ai)
            # Fix round 5, item 11: wait_resume_at is set to a moment in
            # the future (roughly `seconds` away) while paused, so the UI
            # can show "resuming in Ns" instead of a bare "waiting" line.
            wait_resume_at_seen.append(row.wait_resume_at)
        finally:
            db.close()
    monkeypatch.setattr(main.time, "sleep", fake_sleep)

    real_fake = _make_paper_llm_fake(monkeypatch)
    busy_calls_left = [2]  # the very first two generate_json calls are "busy"

    def flaky_then_fake(prompt, schema, system=None):
        if schema is not main.CLASSIFIER_SCHEMA and busy_calls_left[0] > 0:
            busy_calls_left[0] -= 1
            raise llm_module.LLMUnavailableError("boom")
        return real_fake(prompt, schema, system=system)
    monkeypatch.setattr(llm_module, "generate_json", flaky_then_fake)

    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202
    assert res.json()["status"] == "ready"  # no manual retry needed

    assert waiting_flags_seen == [True, True]  # both busy waits were visible mid-wait
    assert all(seen is not None for seen in wait_resume_at_seen)  # a resume time was set during both waits

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    assert detail["status"] == "ready"
    assert detail["waiting_for_ai"] is False
    assert detail["wait_resume_at"] is None  # cleared once the job is no longer waiting
    assert detail["generation_started_at"] is not None
    assert all(slot["question"] is not None for slot in detail["slots"])


# --- Fix round 5, item 11: generation_started_at resets on every /generate
# call (a retry included), and the lightweight /status poll target exposes
# both new fields too, not just the full paper detail. ---
def test_generate_resets_generation_started_at_on_each_call_and_status_exposes_it(
    client, phase5b_headers, monkeypatch
):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_started_at.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Started At Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)

    status = client.get(f"/papers/{paper_data['id']}/status", headers=headers).json()
    assert status["generation_started_at"] is not None
    assert status["wait_resume_at"] is None
    first_started_at = status["generation_started_at"]

    # Blank out one slot to force a real retry (generate only fills empty
    # slots, so this is the only way to trigger a second real run).
    db = TestSessionLocal()
    try:
        slot_row = (
            db.query(main.PaperQuestion)
            .filter(main.PaperQuestion.paper_id == paper_data["id"])
            .first()
        )
        slot_row.question_id = None
        paper_row = db.query(main.Paper).filter(main.Paper.id == paper_data["id"]).first()
        paper_row.status = "failed"
        db.commit()
    finally:
        db.close()

    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    status2 = client.get(f"/papers/{paper_data['id']}/status", headers=headers).json()
    assert status2["generation_started_at"] is not None
    assert status2["generation_started_at"] >= first_started_at


def test_paper_stuck_generating_fails_on_startup_cleanup(client, phase5b_headers):
    db = TestSessionLocal()
    paper_id = None
    try:
        user = db.query(main.User).filter(main.User.username == "phase5b_test_user").first()
        p = main.Paper(
            user_id=user.id, title="Interrupted", pattern="{}", bloom_targets="{}",
            book_ids="[]", plan="[]", status="generating",
        )
        db.add(p)
        db.commit()
        db.refresh(p)
        paper_id = p.id

        failed_count = main._fail_interrupted_papers(db)
        assert failed_count >= 1

        db.refresh(p)
        assert p.status == "failed"
        assert p.error == "Generation was interrupted, click Generate to continue."
    finally:
        if paper_id is not None:
            db.query(main.Paper).filter(main.Paper.id == paper_id).delete()
            db.commit()
        db.close()


def test_swap_slot_accepts_matching_bank_question_and_flags_level_change(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_swap.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Swap Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()

    slot = next(s for s in detail["slots"] if s["marks"] == 2)
    other_level = next(lvl for lvl in ("remember", "understand", "apply") if lvl != slot["bloom_level"])

    db = TestSessionLocal()
    try:
        user_id = db.query(main.User).filter(main.User.username == "phase5b_test_user").first().id
        bank_q = main.Question(
            user_id=user_id, book_id=book_id, topic="bank",
            type="short_answer", bloom_level=other_level, bloom_check="unchecked",
            question="A freshly written bank question for swapping in.",
            correct_answer="Some answer.", explanation="Some explanation.",
            marks=2, marking_scheme=json.dumps([{"point": "x", "marks": 2}]),
        )
        db.add(bank_q)
        db.commit()
        db.refresh(bank_q)
        bank_question_id = bank_q.id
    finally:
        db.close()

    res = client.patch(
        f"/papers/{paper_data['id']}/slots/{slot['id']}", headers=headers,
        json={"question_id": bank_question_id}
    )
    assert res.status_code == 200, res.text
    data = res.json()
    swapped_slot = next(s for s in data["slots"] if s["id"] == slot["id"])
    assert swapped_slot["question"]["question_id"] == bank_question_id
    assert any("swapped in a" in w for w in data["warnings"])


def test_swap_slot_rejects_wrong_marks_and_enforces_ownership(
    client, phase5b_headers, phase5b_other_headers, monkeypatch
):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_swap_reject.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Swap Reject Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    slot_2marks = next(s for s in detail["slots"] if s["marks"] == 2)
    slot_5marks = next(s for s in detail["slots"] if s["marks"] == 5)

    # Wrong marks: a 5-mark slot's question doesn't fit a 2-mark slot.
    res = client.patch(
        f"/papers/{paper_data['id']}/slots/{slot_2marks['id']}", headers=headers,
        json={"question_id": slot_5marks["question"]["question_id"]}
    )
    assert res.status_code == 400

    # Another user's question is 404 -- not theirs to use.
    other_book_id = _upload_paper_doc(client, phase5b_other_headers, "paper_swap_other.txt")
    other_paper = _create_paper(client, phase5b_other_headers, [other_book_id], title="Other User Paper")
    main.limiter.reset()
    client.post(f"/papers/{other_paper['id']}/generate", headers=phase5b_other_headers)
    other_detail = client.get(f"/papers/{other_paper['id']}", headers=phase5b_other_headers).json()
    foreign_question_id = next(s["question"]["question_id"] for s in other_detail["slots"] if s["question"])

    res2 = client.patch(
        f"/papers/{paper_data['id']}/slots/{slot_2marks['id']}", headers=headers,
        json={"question_id": foreign_question_id}
    )
    assert res2.status_code == 404

    # Owner-only on the paper/slot itself too.
    res3 = client.patch(
        f"/papers/{paper_data['id']}/slots/{slot_2marks['id']}", headers=phase5b_other_headers,
        json={"question_id": slot_5marks["question"]["question_id"]}
    )
    assert res3.status_code == 404


def test_regenerate_slot_writes_new_question_and_is_owner_only(
    client, phase5b_headers, phase5b_other_headers, monkeypatch
):
    import llm as llm_module
    _disable_near_duplicate_detection(monkeypatch)

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_regen_slot.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Regen Slot Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    slot = detail["slots"][0]
    old_question_id = slot["question"]["question_id"]

    res_other = client.post(
        f"/papers/{paper_data['id']}/slots/{slot['id']}/regenerate", headers=phase5b_other_headers
    )
    assert res_other.status_code == 404

    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/slots/{slot['id']}/regenerate", headers=headers)
    assert res.status_code == 200, res.text
    new_detail = res.json()
    new_slot = next(s for s in new_detail["slots"] if s["id"] == slot["id"])
    assert new_slot["question"]["question_id"] != old_question_id
    assert new_slot["question"]["marks"] == slot["marks"]


def test_slot_candidates_filters_by_marks_and_level_and_is_owner_only(
    client, phase5b_headers, phase5b_other_headers
):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_candidates.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Candidates Paper")
    slot = paper_data["slots"][0]  # a still-empty 2-mark slot (draft paper)

    db = TestSessionLocal()
    try:
        user_id = db.query(main.User).filter(main.User.username == "phase5b_test_user").first().id
        # "remember" at 2 marks ("low" band) only allows mcq/true_false/
        # fill_blank -- short_answer isn't in the intersection, so these use
        # true_false to actually fit the slot.
        matching = main.Question(
            user_id=user_id, book_id=book_id, topic="bank", type="true_false",
            bloom_level="remember", bloom_check="unchecked",
            question="A matching candidate question.", correct_answer="A",
            explanation="Explanation.", marks=slot["marks"],
            marking_scheme=json.dumps([{"point": "x", "marks": slot["marks"]}]),
        )
        no_marks_yet = main.Question(
            user_id=user_id, book_id=book_id, topic="bank", type="true_false",
            bloom_level="remember", bloom_check="unchecked",
            question="A plain quiz question with no marks assigned yet.",
            correct_answer="A", explanation="Explanation.",
        )
        wrong_marks = main.Question(
            user_id=user_id, book_id=book_id, topic="bank", type="long_answer",
            bloom_level="analyze", bloom_check="unchecked",
            question="A question worth the wrong number of marks.",
            correct_answer="Answer.", explanation="Explanation.",
            marks=10, marking_scheme=json.dumps([{"point": "x", "marks": 10}]),
        )
        db.add_all([matching, no_marks_yet, wrong_marks])
        db.commit()
    finally:
        db.close()

    res = client.get(f"/papers/{paper_data['id']}/slots/{slot['id']}/candidates", headers=headers)
    assert res.status_code == 200
    candidate_texts = [c["question"] for c in res.json()]
    assert "A matching candidate question." in candidate_texts
    assert "A plain quiz question with no marks assigned yet." in candidate_texts
    assert "A question worth the wrong number of marks." not in candidate_texts

    res_other = client.get(
        f"/papers/{paper_data['id']}/slots/{slot['id']}/candidates", headers=phase5b_other_headers
    )
    assert res_other.status_code == 404


# -----------------------------
# PHASE 5C EXTRA: widened-window retry, warning sync on regenerate/swap
# -----------------------------
def _make_single_question_fake(slot, classifier_level, question_suffix=""):
    """
    A generate_json fake for slot-level (regenerate) tests: returns
    exactly ONE question for `slot`'s own level/marks, grounded via a
    snippet of the real source text, with the classifier reporting
    `classifier_level` for it -- lets a test force either a flagged
    (classifier_level != slot's level) or verified result.
    """
    import paper as paper_module

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": [{"id": 1, "level": classifier_level}]}
        if schema is main.QUALITY_CHECK_SCHEMA:
            return {"items": [{
                "id": 1, "level": classifier_level, "reused_example": False, "verdict": "ok", "reason": "ok"
            }]}
        sources_text = prompt.split("Sources:\n", 1)[1] if "Sources:\n" in prompt else ""
        snippet = " ".join(sources_text.split()[:10])
        allowed_types = paper_module.allowed_types_for_slot(
            slot["bloom_level"], slot["marks"], "written"
        ) or ["short_answer"]
        chosen_type = allowed_types[0]
        q = {
            "id": 1, "type": chosen_type, "bloom_level": slot["bloom_level"],
            "question": f"Explain {snippet}{question_suffix}",
            "explanation": "Explanation.", "source_index": 1,
            "marks": slot["marks"], "marking_scheme": [{"point": "x", "marks": slot["marks"]}],
        }
        if chosen_type == "mcq":
            q["options"] = ["Option A", "Option B", "Option C", "Option D"]
            q["correctAnswer"] = "A"
        elif chosen_type == "true_false":
            q["options"] = ["True", "False"]
            q["correctAnswer"] = "A"
        else:
            q["correctAnswer"] = "An answer."
        return {"questions": [q]}

    return fake


# --- Fix round 5, item 3: paper generation must never ground a question
# in a front-matter (title/agenda/contents) chunk. ---
def test_assign_source_windows_never_includes_a_front_matter_chunk(client, phase5b_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "front_matter_windows.txt")

    db = TestSessionLocal()
    try:
        # Make the FIRST chunk (by page/chunk order) front matter, with
        # content that stands out from the real notes -- if it ever leaked
        # into a window, it would show up here.
        first_page = (
            db.query(main.Page)
            .filter(main.Page.book_id == book_id)
            .order_by(main.Page.page_number, main.Page.chunk_number)
            .first()
        )
        first_page.is_front_matter = True
        first_page.content = "## Agenda\n- Topic A\n- Topic B\n- Topic C\n- Topic D"
        db.commit()

        windows = main._assign_source_windows(db, book_id, 3, window_size=3)
        for window in windows:
            assert "Agenda" not in window.content
            assert "Topic A" not in window.content
    finally:
        db.close()


# --- Fix round 5 follow-up, item 3: _unit_label_for_window reads the
# dominant detected unit off a window's own pages. ---
def test_unit_label_for_window_returns_the_shared_label():
    import types
    window = types.SimpleNamespace(pages=[
        types.SimpleNamespace(unit_label="unit 1"),
        types.SimpleNamespace(unit_label="unit 1"),
    ])
    assert main._unit_label_for_window(window) == "unit 1"


def test_unit_label_for_window_returns_none_with_no_detected_units():
    import types
    window = types.SimpleNamespace(pages=[
        types.SimpleNamespace(unit_label=None),
        types.SimpleNamespace(unit_label=None),
    ])
    assert main._unit_label_for_window(window) is None


# --- Fix round 6, item 9: windows are spread ROUND-ROBIN across a book's
# detected units, not purely by raw page position -- otherwise whichever
# unit happens to have more pages gets more windows (and so more
# questions) even when a "balanced" paper should treat every unit
# equally. ---
def test_assign_source_windows_balances_across_units_round_robin(client, phase5b_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "unit_balance_windows.txt")

    db = TestSessionLocal()
    try:
        pages = (
            db.query(main.Page)
            .filter(main.Page.book_id == book_id, main.Page.is_front_matter.is_(False))
            .order_by(main.Page.page_number, main.Page.chunk_number)
            .all()
        )
        assert len(pages) >= 4
        # Unit 1 gets most of the document; unit 2 gets just the tail --
        # a pure position-based split would give unit 1 far more windows.
        split = len(pages) - 2
        for p in pages[:split]:
            p.unit_label = "unit 1"
        for p in pages[split:]:
            p.unit_label = "unit 2"
        db.commit()

        windows = main._assign_source_windows(db, book_id, 4, window_size=1)
        labels = [main._unit_label_for_window(w) for w in windows]
        assert labels.count("unit 1") == 2
        assert labels.count("unit 2") == 2
    finally:
        db.close()


def test_assign_source_windows_falls_back_to_position_split_with_no_units(client, phase5b_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "no_units_windows.txt")

    db = TestSessionLocal()
    try:
        # PAPER_BOOK_CONTENT has no "Unit N" headings, so every page's
        # unit_label is already None -- _assign_source_windows should
        # behave exactly like the plain position-based split.
        direct = main._windows_from_pages(
            db.query(main.Page)
            .filter(main.Page.book_id == book_id, main.Page.is_front_matter.is_(False))
            .order_by(main.Page.page_number, main.Page.chunk_number)
            .all(),
            4, 3,
        )
        via_assign = main._assign_source_windows(db, book_id, 4, window_size=3)
        assert [w.content for w in via_assign] == [w.content for w in direct]
    finally:
        db.close()


def _build_pptx_deck(slides: list) -> bytes:
    """
    `slides` is a list of (title, [body_line, ...]). Mirrors
    test_document_parsers.py's pptx-building conventions -- a real pptx
    deck, not a mocked parser, so this exercises the real parse_pptx ->
    chunk_parsed_document -> looks_like_front_matter pipeline end to end.
    """
    import io as _io
    from pptx import Presentation

    prs = Presentation()
    layout = prs.slide_layouts[1]  # "Title and Content"
    for title, body_lines in slides:
        slide = prs.slides.add_slide(layout)
        slide.shapes.title.text = title
        body = slide.placeholders[1].text_frame
        body.text = body_lines[0]
        for line in body_lines[1:]:
            p = body.add_paragraph()
            p.text = line

    buffer = _io.BytesIO()
    prs.save(buffer)
    return buffer.getvalue()


def test_upload_marks_an_agenda_slide_as_front_matter_but_not_real_content(client, phase5b_headers):
    """
    End-to-end through the real ingestion pipeline (JOBS_SYNC=true runs it
    inline): a bare agenda slide and a slide with real explanatory content
    become separate chunks, and only the agenda one should come back
    is_front_matter.
    """
    headers = phase5b_headers
    pptx_bytes = _build_pptx_deck([
        ("Agenda", ["Pointers", "Arrays", "Structures", "Linked Lists"]),
        ("Pointers", [
            "A pointer is a variable that stores the memory address of "
            "another variable. Pointers are declared using the * operator "
            "and allow programs to directly manipulate memory, build "
            "dynamic data structures, and pass large values efficiently by "
            "reference instead of by copy."
        ]),
    ])

    res = client.post(
        "/upload-book", headers=headers,
        files={"file": (
            "agenda_upload.pptx", pptx_bytes,
            "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        )}
    )
    assert res.status_code == 202, res.text
    assert res.json()["status"] == "ready"
    book_id = res.json()["book_id"]

    db = TestSessionLocal()
    try:
        pages = (
            db.query(main.Page)
            .filter(main.Page.book_id == book_id)
            .order_by(main.Page.page_number, main.Page.chunk_number)
            .all()
        )
        assert any(p.is_front_matter and "Agenda" in p.content for p in pages)
        assert any(not p.is_front_matter and "memory address" in p.content for p in pages)
    finally:
        db.close()


# --- Fix round 5 follow-up, item 3: unit_label forward-fills from
# whichever slide/chunk last carried a "Unit N" heading. ---
def test_upload_forward_fills_unit_label_from_each_unit_heading_slide(client, phase5b_headers):
    headers = phase5b_headers
    pptx_bytes = _build_pptx_deck([
        ("Unit 1", ["Introduction to pointers."]),
        ("Pointers", ["A pointer stores the memory address of another variable in C."]),
        ("Arrays", ["An array is a contiguous block of memory holding same-typed elements."]),
        ("Unit 2", ["Introduction to linked lists."]),
        ("Linked Lists", ["A linked list node stores a value and a pointer to the next node."]),
    ])

    res = client.post(
        "/upload-book", headers=headers,
        files={"file": (
            "units_upload.pptx", pptx_bytes,
            "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        )}
    )
    assert res.status_code == 202, res.text
    assert res.json()["status"] == "ready"
    book_id = res.json()["book_id"]

    db = TestSessionLocal()
    try:
        pages = (
            db.query(main.Page)
            .filter(main.Page.book_id == book_id)
            .order_by(main.Page.page_number, main.Page.chunk_number)
            .all()
        )
        assert any(p.unit_label == "unit 1" and "pointer stores" in p.content for p in pages)
        assert any(p.unit_label == "unit 1" and "array is a contiguous" in p.content for p in pages)
        assert any(p.unit_label == "unit 2" and "linked list node" in p.content for p in pages)
    finally:
        db.close()


def test_generate_paper_either_or_pair_uses_different_units_of_same_book(client, phase5b_headers, monkeypatch):
    """
    Fix round 5 follow-up, item 3: an either_or pair's two options must
    draw from the SAME document but DIFFERENT detected units -- not just
    whichever two windows happen to be next in line, which (as set up
    here) would otherwise both fall inside the very same unit.
    """
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "unit_diversity.txt")

    db = TestSessionLocal()
    try:
        db.query(main.Page).filter(main.Page.book_id == book_id).delete()
        db.commit()
        # 4 pages -> 4 windows (the either_or pair's 2 options + 2 plain
        # slots below all share this one book). Pages 1-2 are "unit 1",
        # pages 3-4 are "unit 2" -- the pair's two NATURAL consecutive
        # windows (1 and 2) would both be "unit 1" without the fix.
        for i in range(1, 5):
            db.add(main.Page(
                book_id=book_id, page_number=i, chunk_number=1,
                content=(
                    f"Explain concept number {i} in enough depth for a "
                    f"ten mark analyze level answer about topic {i}."
                ),
                unit_label="unit 1" if i <= 2 else "unit 2",
            ))
        db.commit()
    finally:
        db.close()

    pattern = {
        "key": "unit_test", "name": "Unit Test", "duration_minutes": 60, "paper_kind": "written",
        "sections": [
            {"key": "X", "title": "Section X", "instructions": "Answer EITHER (a) OR (b).",
             "marks_each": 10, "num_questions": 1, "choice": "either_or"},
            {"key": "Y", "title": "Section Y", "instructions": "Answer all.",
             "marks_each": 10, "num_questions": 2, "choice": "none"},
        ],
    }
    bloom_targets = {"remember": 0, "understand": 0, "apply": 0, "analyze": 100, "evaluate": 0, "create": 0}
    paper_data = _create_paper(
        client, headers, [book_id], pattern=pattern, bloom_targets=bloom_targets, title="Unit Diversity Paper"
    )

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202, res.text

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    pair_slots = [s for s in detail["slots"] if s["option"] is not None]
    assert len(pair_slots) == 2
    assert all(s["question"] is not None for s in pair_slots)

    db = TestSessionLocal()
    try:
        units = []
        for s in pair_slots:
            question = db.query(main.Question).filter(main.Question.id == s["question"]["question_id"]).first()
            page = db.query(main.Page).filter(main.Page.id == question.page_id).first()
            units.append(page.unit_label)
        assert units[0] != units[1]
        assert set(units) == {"unit 1", "unit 2"}
    finally:
        db.close()


def test_generate_paper_merges_same_book_different_levels_into_one_call(client, phase5b_headers, monkeypatch):
    """
    Fix round 8, item 13: two Bloom levels at the same marks value, same
    book, used to be two separate groups -- each its own generate_json
    call -- purely because of how the groups dict was keyed. They should
    now share ONE call (a multi-level prompt), cutting the paper's total
    AI call count without changing which slots get filled.
    """
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers)

    pattern = {
        "key": "merge_test", "name": "Merge Test Pattern", "duration_minutes": 30, "paper_kind": "written",
        "sections": [{
            "key": "A", "title": "Section A", "instructions": "Answer all.",
            "marks_each": 5, "num_questions": 4, "choice": "none",
        }],
    }
    bloom_targets = {"remember": 0, "understand": 50, "apply": 50, "analyze": 0, "evaluate": 0, "create": 0}
    paper_data = _create_paper(
        client, headers, [book_id], pattern=pattern, bloom_targets=bloom_targets, title="Merge Test Paper"
    )

    base_fake = _make_paper_llm_fake(monkeypatch)
    generation_calls = []

    def counting_fake(prompt, schema, system=None):
        if schema is not main.CLASSIFIER_SCHEMA and schema is not main.QUALITY_CHECK_SCHEMA:
            generation_calls.append(prompt)
        return base_fake(prompt, schema, system=system)

    monkeypatch.setattr(llm_module, "generate_json", counting_fake)
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202, res.text

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    assert all(s["question"] is not None for s in detail["slots"])
    levels = {s["bloom_level"] for s in detail["slots"]}
    assert levels == {"understand", "apply"}

    # One merged call instead of one per level -- the two bullets both
    # appear in that single prompt.
    assert len(generation_calls) == 1
    assert "understand" in generation_calls[0].lower() and "apply" in generation_calls[0].lower()


def test_generate_paper_merges_mixed_marks_maps_each_question_to_the_right_slot(
    client, phase5b_headers, monkeypatch
):
    """
    Fix round 9, item 1 (regression from round 8, item 13): a merged
    batch spanning several (level, marks) pairs from the SAME book used
    to match questions back to slots purely by position (source_index/
    leftover-fill across the WHOLE batch), so a 5- or 10-mark question
    could land in a 2-mark slot. Every slot here has a DIFFERENT marks
    value (2, 5, 10) -- after generation, each slot's placed question
    must carry that SAME marks/level, and its marking_scheme must sum
    to it, even though all three were produced by one merged call.
    """
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers)

    pattern = {
        "key": "mixed_marks_merge_test", "name": "Mixed Marks Merge Test", "duration_minutes": 30,
        "paper_kind": "written",
        "sections": [
            {"key": "A", "title": "Section A", "instructions": "Answer all.",
             "marks_each": 2, "num_questions": 1, "choice": "none"},
            {"key": "B", "title": "Section B", "instructions": "Answer all.",
             "marks_each": 5, "num_questions": 1, "choice": "none"},
            {"key": "C", "title": "Section C", "instructions": "Answer all.",
             "marks_each": 10, "num_questions": 1, "choice": "none"},
        ],
    }
    bloom_targets = {"remember": 0, "understand": 0, "apply": 0, "analyze": 100, "evaluate": 0, "create": 0}
    paper_data = _create_paper(
        client, headers, [book_id], pattern=pattern, bloom_targets=bloom_targets, title="Mixed Marks Merge Paper"
    )

    # Force each section's one slot to a DIFFERENT level that's actually
    # allowed at its own marks band (paper.py: low=1-2, mid=3-6, high=7+),
    # all still in the SAME book -- so the merge groups them together.
    db = TestSessionLocal()
    try:
        slots = (
            db.query(main.PaperQuestion)
            .filter(main.PaperQuestion.paper_id == paper_data["id"])
            .order_by(main.PaperQuestion.position)
            .all()
        )
        assert len(slots) == 3
        slot_2, slot_5, slot_10 = slots
        slot_2.bloom_level, slot_2.book_id = "understand", book_id
        slot_5.bloom_level, slot_5.book_id = "apply", book_id
        slot_10.bloom_level, slot_10.book_id = "analyze", book_id
        db.commit()
    finally:
        db.close()

    base_fake = _make_paper_llm_fake(monkeypatch)
    generation_calls = []

    def counting_fake(prompt, schema, system=None):
        if schema is not main.CLASSIFIER_SCHEMA and schema is not main.QUALITY_CHECK_SCHEMA:
            generation_calls.append(prompt)
        return base_fake(prompt, schema, system=system)

    monkeypatch.setattr(llm_module, "generate_json", counting_fake)
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202, res.text

    # All three different (level, marks) pairs were still merged into one call.
    assert len(generation_calls) == 1

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    assert all(s["question"] is not None for s in detail["slots"])

    db = TestSessionLocal()
    try:
        for slot_data in detail["slots"]:
            slot = db.query(main.PaperQuestion).filter(main.PaperQuestion.id == slot_data["id"]).first()
            question = db.query(main.Question).filter(main.Question.id == slot.question_id).first()
            assert question.bloom_level == slot.bloom_level
            assert question.marks == slot.marks
            scheme_total = sum(p["marks"] for p in json.loads(question.marking_scheme))
            assert scheme_total == slot.marks
    finally:
        db.close()


def test_take_question_matching_slot_skips_a_scheme_mismatch_and_falls_back(monkeypatch):
    from types import SimpleNamespace

    slot = SimpleNamespace(bloom_level="apply", marks=5)
    # Right level/marks, but a self-inconsistent marking_scheme (sums to
    # 2, not the 5 it claims) -- must be skipped, not saved into the slot.
    mismatched = {
        "bloom_level": "apply", "marks": 5,
        "marking_scheme": [{"point": "x", "marks": 2}],
    }
    good = {
        "bloom_level": "apply", "marks": 5,
        "marking_scheme": [{"point": "x", "marks": 5}],
    }
    leftovers = [good]
    drop_log = []

    result = main._take_question_matching_slot(mismatched, leftovers, slot, drop_log)

    assert result is good
    assert leftovers == []
    assert any("skipped" in reason for reason in drop_log)


def test_take_question_matching_slot_returns_none_when_nothing_matches():
    from types import SimpleNamespace

    slot = SimpleNamespace(bloom_level="apply", marks=5)
    wrong_level = {
        "bloom_level": "analyze", "marks": 5,
        "marking_scheme": [{"point": "x", "marks": 5}],
    }

    result = main._take_question_matching_slot(wrong_level, [], slot, [])

    assert result is None


# --- Fix round 6, item 9: a section's own unit_hint pins its slots to
# that one detected syllabus unit of its book. ---
def test_generate_paper_section_with_unit_hint_pins_its_slot_to_that_unit(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "unit_hint_pin.txt")

    db = TestSessionLocal()
    try:
        db.query(main.Page).filter(main.Page.book_id == book_id).delete()
        db.commit()
        for i in range(1, 5):
            db.add(main.Page(
                book_id=book_id, page_number=i, chunk_number=1,
                content=(
                    f"Explain concept number {i} in enough depth for a "
                    f"ten mark analyze level answer about topic {i}."
                ),
                unit_label="unit 1" if i <= 2 else "unit 2",
            ))
        db.commit()
    finally:
        db.close()

    pattern = {
        "key": "unit_hint_test", "name": "Unit Hint Test", "duration_minutes": 60, "paper_kind": "written",
        "sections": [
            {"key": "X", "title": "Section X", "instructions": "Answer all.",
             "marks_each": 10, "num_questions": 1, "choice": "none", "unit_hint": "Unit 2"},
        ],
    }
    bloom_targets = {"remember": 0, "understand": 0, "apply": 0, "analyze": 100, "evaluate": 0, "create": 0}
    paper_data = _create_paper(
        client, headers, [book_id], pattern=pattern, bloom_targets=bloom_targets, title="Unit Hint Paper"
    )

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202, res.text

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    slot = detail["slots"][0]
    assert slot["question"] is not None

    db = TestSessionLocal()
    try:
        question = db.query(main.Question).filter(main.Question.id == slot["question"]["question_id"]).first()
        page = db.query(main.Page).filter(main.Page.id == question.page_id).first()
        assert page.unit_label == "unit 2"
    finally:
        db.close()


def test_generate_paper_section_with_unit_hint_falls_back_when_book_has_no_matching_unit(
    client, phase5b_headers, monkeypatch
):
    """Fix round 6, item 9: an unmatched unit_hint never blocks generation -- it just falls back."""
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "unit_hint_no_match.txt")  # no unit_label at all

    pattern = {
        "key": "unit_hint_test2", "name": "Unit Hint Fallback Test", "duration_minutes": 60, "paper_kind": "written",
        "sections": [
            {"key": "X", "title": "Section X", "instructions": "Answer all.",
             "marks_each": 10, "num_questions": 1, "choice": "none", "unit_hint": "unit 9"},
        ],
    }
    bloom_targets = {"remember": 0, "understand": 0, "apply": 0, "analyze": 100, "evaluate": 0, "create": 0}
    paper_data = _create_paper(
        client, headers, [book_id], pattern=pattern, bloom_targets=bloom_targets, title="Unit Hint Fallback Paper"
    )

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202, res.text

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    assert detail["slots"][0]["question"] is not None


# --- Fix round 6, item 5: "Marks by document" counts both either_or
# options fairly, not just option (a). ---
def test_blueprint_counts_either_or_option_b_marks_separately(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "either_or_blueprint.txt")
    pattern = {
        "key": "either_or_test", "name": "Either/Or Test", "duration_minutes": 30, "paper_kind": "written",
        "sections": [
            {"key": "C", "title": "Section C", "instructions": "Answer EITHER (a) OR (b).",
             "marks_each": 10, "num_questions": 1, "choice": "either_or"},
        ],
    }
    bloom_targets = {"remember": 0, "understand": 0, "apply": 0, "analyze": 100, "evaluate": 0, "create": 0}
    paper_data = _create_paper(
        client, headers, [book_id], pattern=pattern, bloom_targets=bloom_targets, title="Either Or Blueprint Paper"
    )

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    assert all(s["question"] is not None for s in detail["slots"])

    actual = detail["blueprint_actual"]
    planned = detail["blueprint_planned"]
    assert sum(actual["by_unit"].values()) == 10  # only option (a) counts toward the main total
    assert sum(actual["by_unit_options_only"].values()) == 10  # option (b)'s marks, shown separately
    assert sum(planned["by_unit"].values()) == 10
    assert sum(planned["by_unit_options_only"].values()) == 10
    # Both figures are for the SAME document -- same book_id key in both.
    assert set(actual["by_unit"].keys()) == set(actual["by_unit_options_only"].keys())


def test_generate_retries_still_empty_slot_with_wider_window(client, phase5b_headers, monkeypatch):
    import llm as llm_module
    _disable_near_duplicate_detection(monkeypatch)

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "widened_retry.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Widened Retry Paper")

    db = TestSessionLocal()
    try:
        narrow = main._assign_source_windows(db, book_id, 1, window_size=3)[0]
        wide = main._assign_source_windows(db, book_id, 1, window_size=5)[0]
    finally:
        db.close()
    assert len(wide.content) > len(narrow.content)
    threshold = (len(narrow.content) + len(wide.content)) // 2

    label_to_level = _paper_label_to_level_map()
    level_by_text = {}
    # _assign_source_windows(db, book_id, 1, ...) is deterministic -- the
    # SAME center window every single call for a given book -- so every
    # widened-retry call for this book would otherwise produce the exact
    # same "Explain {first 10 words}" text every time. A call counter
    # makes each call's text distinguishable (jaccard/embedding equality
    # is neutralized above for near-DUPLICATE purposes, but two calls
    # returning byte-identical text is still correctly treated as the
    # same question by _drop_near_duplicates, same as a real duplicate).
    call_counter = {"n": 0}

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            items = []
            tail = prompt.split("Questions:\n", 1)[1] if "Questions:\n" in prompt else ""
            for line in tail.strip().split("\n"):
                m = re.match(r"(\d+)\.\s*(.*)", line.strip())
                if m:
                    items.append({"id": int(m.group(1)), "level": level_by_text.get(m.group(2).strip(), "remember")})
            return {"items": items}

        call_counter["n"] += 1
        sources_text = prompt.split("Sources:\n", 1)[1] if "Sources:\n" in prompt else ""
        words = sources_text.split()
        questions = []
        source_index = 0
        for m in re.finditer(
            r"- ([A-Za-z]+) -- write exactly (\d+) question\(s\) at this level"
            r"(?:, each worth EXACTLY (\d+) marks)?",
            prompt
        ):
            label, count, marks = m.group(1), int(m.group(2)), m.group(3)
            level_key = label_to_level[label]
            marks_int = int(marks) if marks is not None else 2
            allowed_types = main.paper.allowed_types_for_slot(level_key, marks_int, "written") or ["short_answer"]
            chosen_type = allowed_types[0]
            # Only the widened (5-chunk) window is long enough to clear this
            # threshold -- the narrow (<=3-chunk) window always gets a
            # deliberately unrelated, ungrounded question instead, so every
            # slot can ONLY be filled by the widened-window retry pass.
            grounded = len(sources_text) > threshold
            for _ in range(count):
                source_index += 1
                if grounded:
                    # Two DIFFERENT word spans of the real source -- both
                    # share source terms (grounded), but the answer is
                    # never a literal substring of the question (which
                    # would otherwise trip the "leaks its own answer" check).
                    text = f"Explain {' '.join(words[:10])}"
                    answer = ' '.join(words[10:20]) or ' '.join(words[:10])
                else:
                    text = "Completely unrelated question about something else entirely."
                    answer = "Something not in any source."
                text = f"{text} (#{source_index}, call {call_counter['n']})"
                level_by_text[text] = level_key
                q = {
                    "id": source_index, "type": chosen_type, "bloom_level": level_key,
                    "question": text, "explanation": "Explanation.", "source_index": source_index,
                }
                if chosen_type == "mcq":
                    q["options"] = ["Option A", "Option B", "Option C", "Option D"]
                    q["correctAnswer"] = "A"
                elif chosen_type == "true_false":
                    q["options"] = ["True", "False"]
                    q["correctAnswer"] = "A"
                else:
                    q["correctAnswer"] = answer
                if marks is not None:
                    q["marks"] = marks_int
                    q["marking_scheme"] = [{"point": "Correctness", "marks": marks_int}]
                questions.append(q)
        return {"questions": questions}

    monkeypatch.setattr(llm_module, "generate_json", fake)
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202, res.text
    assert res.json()["status"] == "ready"

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    assert all(slot["question"] is not None for slot in detail["slots"])


def test_regenerate_slot_syncs_flagged_warning_then_clears_it(client, phase5b_headers, monkeypatch):
    import llm as llm_module
    _disable_near_duplicate_detection(monkeypatch)

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "regen_warning.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Regen Warning Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    slot = detail["slots"][0]
    slot_label = f"Section '{slot['section']}' question {slot['number']}"
    disagree_level = "create" if slot["bloom_level"] != "create" else "remember"

    # First regenerate: the classifier disagrees -- a "classified as X, not
    # Y" warning for this slot must appear.
    monkeypatch.setattr(llm_module, "generate_json", _make_single_question_fake(slot, disagree_level, " (v1)"))
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/slots/{slot['id']}/regenerate", headers=headers)
    assert res.status_code == 200, res.text
    data = res.json()
    assert any(slot_label in w and "classified as" in w for w in data["warnings"])

    # Second regenerate: the classifier now agrees -- the old warning for
    # this exact slot must be gone (Phase 5C EXTRA B).
    monkeypatch.setattr(
        llm_module, "generate_json", _make_single_question_fake(slot, slot["bloom_level"], " (v2)")
    )
    main.limiter.reset()
    res2 = client.post(f"/papers/{paper_data['id']}/slots/{slot['id']}/regenerate", headers=headers)
    assert res2.status_code == 200, res2.text
    data2 = res2.json()
    assert not any(slot_label in w for w in data2["warnings"])


# -----------------------------
# FIX ROUND 5, ITEM 10: "Fix all problems" stopping after 0 of N -- the
# single-slot regenerate endpoint only ever made ONE generate -> validate
# attempt with the narrow default window, so an unlucky sample (or a slot
# that was already the hardest in the book to ground) failed immediately
# with a generic message, even though an identical manual retry right
# after routinely succeeded.
# -----------------------------
def test_regenerate_slot_retries_once_before_giving_up(client, phase5b_headers, monkeypatch):
    import llm as llm_module
    _disable_near_duplicate_detection(monkeypatch)

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "regen_retry.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Regen Retry Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    slot = detail["slots"][0]

    calls = {"question": 0}

    def flaky(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": [{"id": 1, "level": slot["bloom_level"]}]}
        calls["question"] += 1
        sources_text = prompt.split("Sources:\n", 1)[1] if "Sources:\n" in prompt else ""
        snippet = " ".join(sources_text.split()[:10])
        allowed_types = main.paper.allowed_types_for_slot(
            slot["bloom_level"], slot["marks"], "written"
        ) or ["short_answer"]
        chosen_type = allowed_types[0]
        q = {
            "id": 1, "type": chosen_type, "bloom_level": slot["bloom_level"],
            "question": f"Explain {snippet} (attempt {calls['question']})",
            "explanation": "Explanation.", "source_index": 1,
            "correctAnswer": "An answer.",
            "marks": slot["marks"],
            # Attempt 1: deliberately wrong marking-scheme sum, dropped by
            # _validate_quiz_questions. Attempt 2: correct, so it survives.
            "marking_scheme": (
                [{"point": "x", "marks": slot["marks"] + 1}] if calls["question"] == 1
                else [{"point": "x", "marks": slot["marks"]}]
            ),
        }
        if chosen_type == "mcq":
            q["options"] = ["Option A", "Option B", "Option C", "Option D"]
            q["correctAnswer"] = "A"
        elif chosen_type == "true_false":
            q["options"] = ["True", "False"]
            q["correctAnswer"] = "A"
        return {"questions": [q]}

    monkeypatch.setattr(llm_module, "generate_json", flaky)
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/slots/{slot['id']}/regenerate", headers=headers)
    assert res.status_code == 200, res.text
    # The first draft's marking scheme is always wrong, so this can only
    # have succeeded via a second attempt -- more than one "question" call
    # happened (exactly how many also depends on the verb-guard/classifier
    # pipeline's own internal calls, which this doesn't need to pin down).
    assert calls["question"] > 1


def test_regenerate_slot_reports_the_real_reason_when_every_attempt_fails(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "regen_always_fails.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Regen Always Fails Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    slot = detail["slots"][0]

    def always_wrong_scheme(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": [{"id": 1, "level": slot["bloom_level"]}]}
        allowed_types = main.paper.allowed_types_for_slot(
            slot["bloom_level"], slot["marks"], "written"
        ) or ["short_answer"]
        chosen_type = allowed_types[0]
        q = {
            "id": 1, "type": chosen_type, "bloom_level": slot["bloom_level"],
            "question": "Explain a concept from the notes.",
            "explanation": "Explanation.", "source_index": 1,
            "correctAnswer": "An answer.", "marks": slot["marks"],
            "marking_scheme": [{"point": "x", "marks": slot["marks"] + 1}],
        }
        if chosen_type == "mcq":
            q["options"] = ["Option A", "Option B", "Option C", "Option D"]
            q["correctAnswer"] = "A"
        elif chosen_type == "true_false":
            q["options"] = ["True", "False"]
            q["correctAnswer"] = "A"
        return {"questions": [q]}

    monkeypatch.setattr(llm_module, "generate_json", always_wrong_scheme)
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/slots/{slot['id']}/regenerate", headers=headers)
    assert res.status_code == 422
    assert "marking_scheme marks sum to" in res.json()["detail"]
    assert res.json()["detail"] != "Couldn't write a question for this slot. Try again."


def test_regenerate_slot_uses_a_wider_window_than_the_default(client, phase5b_headers, monkeypatch):
    """
    generate_paper's own widened-window retry pass already proved a
    size-3 window can be too narrow to ground a question; the single-slot
    regenerate endpoint used that same narrow default, making it weaker
    than the retry pass that already failed for an empty slot. It must
    use the same size-5 window instead.
    """
    import llm as llm_module
    _disable_near_duplicate_detection(monkeypatch)

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "regen_wide_window.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Regen Wide Window Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    slot = detail["slots"][0]

    db = TestSessionLocal()
    try:
        narrow = main._assign_source_windows(db, book_id, 1, window_size=3)[0]
        wide = main._assign_source_windows(db, book_id, 1, window_size=5)[0]
    finally:
        db.close()
    assert len(wide.content) > len(narrow.content)
    threshold = (len(narrow.content) + len(wide.content)) // 2

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": [{"id": 1, "level": slot["bloom_level"]}]}
        sources_text = prompt.split("Sources:\n", 1)[1] if "Sources:\n" in prompt else ""
        allowed_types = main.paper.allowed_types_for_slot(
            slot["bloom_level"], slot["marks"], "written"
        ) or ["short_answer"]
        chosen_type = allowed_types[0]
        # Only a window at least as wide as the size-5 one clears this
        # threshold -- a size-3 window always gets an ungrounded question.
        if len(sources_text) > threshold:
            words = sources_text.split()
            text = f"Explain {' '.join(words[:10])}"
            answer = ' '.join(words[10:20]) or ' '.join(words[:10])
        else:
            text = "Completely unrelated question about something else entirely."
            answer = "Something not in any source."
        q = {
            "id": 1, "type": chosen_type, "bloom_level": slot["bloom_level"],
            "question": text, "explanation": "Explanation.", "source_index": 1,
            "correctAnswer": answer, "marks": slot["marks"],
            "marking_scheme": [{"point": "x", "marks": slot["marks"]}],
        }
        if chosen_type == "mcq":
            q["options"] = ["Option A", "Option B", "Option C", "Option D"]
            q["correctAnswer"] = "A"
        elif chosen_type == "true_false":
            q["options"] = ["True", "False"]
            q["correctAnswer"] = "A"
        return {"questions": [q]}

    monkeypatch.setattr(llm_module, "generate_json", fake)
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/slots/{slot['id']}/regenerate", headers=headers)
    assert res.status_code == 200, res.text


# -----------------------------
# FIX ROUND 5, ITEM 5: paper-wide near-duplicate detection, extended to
# mark paper-saved questions against the Bank (Round 4 only covered quiz
# questions), and an explicit "only N distinct questions possible"
# warning when a book genuinely runs out of distinct content.
# -----------------------------
def test_generate_paper_marks_duplicate_of_an_existing_bank_question(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_bank_dup.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Paper Bank Dup")
    slot = paper_data["slots"][0]

    db = TestSessionLocal()
    try:
        user_id = db.query(main.User).filter(main.User.username == "phase5b_test_user").first().id
        existing = main.Question(
            user_id=user_id, book_id=book_id, topic="bank", type="short_answer",
            bloom_level=slot["bloom_level"], bloom_check="unchecked",
            question="Explain the role of routing tables in packet forwarding.",
            correct_answer="x", explanation="x",
        )
        db.add(existing)
        db.commit()
    finally:
        db.close()

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": [{"id": 1, "level": slot["bloom_level"]}]}
        allowed_types = main.paper.allowed_types_for_slot(
            slot["bloom_level"], slot["marks"], "written"
        ) or ["short_answer"]
        chosen_type = allowed_types[0]
        q = {
            "id": 1, "type": chosen_type, "bloom_level": slot["bloom_level"],
            # Deliberately near-identical to the seeded bank question above.
            "question": "Explain the role of routing tables in packet forwarding systems.",
            "explanation": "Explanation.", "source_index": 1,
            "correctAnswer": "An answer.", "marks": slot["marks"],
            "marking_scheme": [{"point": "x", "marks": slot["marks"]}],
        }
        if chosen_type == "mcq":
            q["options"] = ["Option A", "Option B", "Option C", "Option D"]
            q["correctAnswer"] = "A"
        elif chosen_type == "true_false":
            q["options"] = ["True", "False"]
            q["correctAnswer"] = "A"
        return {"questions": [q]}

    monkeypatch.setattr(llm_module, "generate_json", fake)
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202, res.text

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    new_slot = next(s for s in detail["slots"] if s["id"] == slot["id"])
    assert new_slot["question"] is not None
    assert new_slot["question"]["duplicate_of_id"] is not None


def test_generate_paper_warns_when_a_book_has_no_distinct_content_left(client, phase5b_headers, monkeypatch):
    """
    A fake that always returns the SAME question text for every slot of
    a book (unrealistic for a real LLM, but proves the mechanism): only
    the first slot should actually get filled, and the paper should
    explain why the rest of that book's slots stayed empty instead of
    repeating it, rather than a generic per-slot message.

    Fix round 5 follow-up, item 2: this also covers top-up specifically --
    every group's FIRST attempt is dropped as a duplicate (none of them
    is the very first one ever placed), which forces _top_up_missing_
    levels to fire for every group, and top-up's own blind regeneration
    attempt returns the exact same duplicate text again. The cross-paper
    dedup check now re-runs after top-up too, so even top-up's own
    duplicate gets caught -- this test would fail (more than one slot
    filled) if that second pass were ever removed.
    """
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_no_distinct_content.txt")
    # Every slot targets the SAME single level -- avoids any cross-level
    # classifier noise, keeping this test purely about cross-GROUP
    # (same level, different marks bands) near-duplicate detection.
    single_level_targets = {k: 0 for k in SMALL_BLOOM_TARGETS}
    single_level_targets["understand"] = 100
    paper_data = _create_paper(
        client, headers, [book_id], bloom_targets=single_level_targets, title="No Distinct Content Paper"
    )

    def fake(prompt, schema, system=None):
        if schema is main.QUALITY_CHECK_SCHEMA:
            # Every question here is written for "understand" -- always
            # agree, and always "ok", so no bloom-mismatch regeneration
            # or answer-key drop ever fires; this test is purely about
            # near-duplicate detection.
            tail = prompt.split("Questions:\n", 1)[1] if "Questions:\n" in prompt else ""
            items = [
                {"id": int(m.group(1)), "level": "understand", "reused_example": False,
                 "verdict": "ok", "reason": "ok"}
                for m in (re.match(r"(\d+)\.", line.strip()) for line in tail.strip().split("\n")) if m
            ]
            return {"items": items}

        questions = []
        for m in re.finditer(
            r"- ([A-Za-z]+) -- write exactly (\d+) question\(s\) at this level"
            r"(?:, each worth EXACTLY (\d+) marks)?",
            prompt
        ):
            label, count, marks = m.group(1), int(m.group(2)), m.group(3)
            level_key = _paper_label_to_level_map()[label]
            marks_int = int(marks) if marks is not None else 2
            allowed_types = main.paper.allowed_types_for_slot(level_key, marks_int, "written") or ["short_answer"]
            chosen_type = allowed_types[0]
            for idx in range(count):
                # The exact same text every single time, regardless of
                # slot, group, or whether this is the main pass or
                # top-up's own regeneration attempt.
                text = "Explain routing tables in packet forwarding."
                q = {
                    "id": idx + 1, "type": chosen_type, "bloom_level": level_key,
                    "question": text,
                    "explanation": "Explanation.", "source_index": idx + 1,
                    "correctAnswer": "An answer.", "marks": marks_int,
                    "marking_scheme": [{"point": "x", "marks": marks_int}],
                }
                if chosen_type == "mcq":
                    q["options"] = ["Option A", "Option B", "Option C", "Option D"]
                    q["correctAnswer"] = "A"
                elif chosen_type == "true_false":
                    q["options"] = ["True", "False"]
                    q["correctAnswer"] = "A"
                questions.append(q)
        return {"questions": questions}

    monkeypatch.setattr(llm_module, "generate_json", fake)
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202, res.text

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    filled = [s for s in detail["slots"] if s["question"] is not None]
    empty = [s for s in detail["slots"] if s["question"] is None]
    assert len(filled) == 1  # only the very first one placed; every later one is a duplicate of it
    assert len(empty) > 0
    assert any("distinct question(s) could be generated" in w for w in detail["warnings"])


def test_swap_slot_syncs_flagged_warning_from_bank_question(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "swap_warning.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Swap Warning Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    slot = next(s for s in detail["slots"] if s["marks"] == 2)
    slot_label = f"Section '{slot['section']}' question {slot['number']}"

    db = TestSessionLocal()
    try:
        user_id = db.query(main.User).filter(main.User.username == "phase5b_test_user").first().id
        allowed_types = main.paper.allowed_types_for_slot(slot["bloom_level"], 2, "written") or ["short_answer"]
        flagged_q = main.Question(
            user_id=user_id, book_id=book_id, topic="bank", type=allowed_types[0],
            bloom_level=slot["bloom_level"], bloom_check="flagged", detected_level="create",
            question="A flagged bank question for swapping in.",
            correct_answer="A", explanation="Explanation.",
            marks=2, marking_scheme=json.dumps([{"point": "x", "marks": 2}]),
        )
        db.add(flagged_q)
        db.commit()
        db.refresh(flagged_q)
        flagged_q_id = flagged_q.id
    finally:
        db.close()

    res = client.patch(
        f"/papers/{paper_data['id']}/slots/{slot['id']}", headers=headers,
        json={"question_id": flagged_q_id}
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert any(slot_label in w and "classified as" in w for w in data["warnings"])


def test_delete_paper_keeps_bank_questions(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_delete.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Delete Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    question_ids = [s["question"]["question_id"] for s in detail["slots"]]

    res = client.delete(f"/papers/{paper_data['id']}", headers=headers)
    assert res.status_code == 200
    assert client.get(f"/papers/{paper_data['id']}", headers=headers).status_code == 404

    db = TestSessionLocal()
    try:
        remaining = db.query(main.Question).filter(main.Question.id.in_(question_ids)).count()
        assert remaining == len(question_ids)
        assert db.query(main.PaperQuestion).filter(main.PaperQuestion.paper_id == paper_data["id"]).count() == 0
    finally:
        db.close()


def test_question_bank_origin_usage_filter_and_delete_unused(client, phase5b_headers, monkeypatch):
    # Phase 5 fixes from browser testing, item 9: origin ("quiz" vs
    # "paper"), used_in_papers, the source filter, and the "delete unused
    # questions" cleanup endpoint.
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "qbank_origin.txt")
    paper_data = _create_paper(client, headers, [book_id], title="QBank Origin Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    slot = next(s for s in detail["slots"] if s["marks"] == 2)
    used_paper_question_id = slot["question"]["question_id"]

    db = TestSessionLocal()
    try:
        user_id = db.query(main.User).filter(main.User.username == "phase5b_test_user").first().id
        # A plain quiz-origin question for the same user (never part of any paper).
        quiz_q = main.Question(
            user_id=user_id, topic="quiz bank", type="short_answer", bloom_level="remember",
            bloom_check="unchecked", question="A plain quiz question.",
            correct_answer="A.", explanation="E.",
        )
        db.add(quiz_q)
        db.commit()
        db.refresh(quiz_q)
        quiz_question_id = quiz_q.id
    finally:
        db.close()

    def _list(params=None):
        return client.get("/questions", headers=headers, params={"limit": 200, **(params or {})}).json()

    items_by_id = {item["question_id"]: item for item in _list()["items"]}
    assert items_by_id[used_paper_question_id]["origin"] == "paper"
    assert items_by_id[used_paper_question_id]["used_in_papers"] == [
        {"paper_id": paper_data["id"], "title": "QBank Origin Paper"}
    ]
    assert items_by_id[quiz_question_id]["origin"] == "quiz"
    assert items_by_id[quiz_question_id]["used_in_papers"] == []

    paper_ids = {i["question_id"] for i in _list({"source": "paper"})["items"]}
    assert used_paper_question_id in paper_ids and quiz_question_id not in paper_ids

    quiz_ids = {i["question_id"] for i in _list({"source": "quiz"})["items"]}
    assert quiz_question_id in quiz_ids and used_paper_question_id not in quiz_ids

    unused_before = {i["question_id"] for i in _list({"source": "unused"})["items"]}
    assert quiz_question_id in unused_before
    assert used_paper_question_id not in unused_before  # currently filling a slot

    assert client.get("/questions", headers=headers, params={"source": "bogus"}).status_code == 422

    # Swap in a fresh bank question built to fit the slot -- the old one
    # should stay in the bank but drop out of "used" (item 9b).
    allowed_types = main.paper.allowed_types_for_slot(slot["bloom_level"], 2, "written") or ["short_answer"]
    db = TestSessionLocal()
    try:
        replacement = main.Question(
            user_id=user_id, book_id=book_id, topic="bank", type=allowed_types[0],
            bloom_level=slot["bloom_level"], bloom_check="verified",
            question="A replacement bank question for swapping in.",
            correct_answer="A", explanation="Explanation.",
            marks=2, marking_scheme=json.dumps([{"point": "x", "marks": 2}]),
        )
        db.add(replacement)
        db.commit()
        db.refresh(replacement)
        replacement_id = replacement.id
    finally:
        db.close()

    res = client.patch(
        f"/papers/{paper_data['id']}/slots/{slot['id']}", headers=headers,
        json={"question_id": replacement_id}
    )
    assert res.status_code == 200, res.text

    unused_after = {i["question_id"] for i in _list({"source": "unused"})["items"]}
    assert used_paper_question_id in unused_after  # swapped out -- unused, but still in the bank
    assert used_paper_question_id in {i["question_id"] for i in _list()["items"]}

    # Delete-unused removes the quiz question and the swapped-out paper
    # question, but never the replacement that's now actually in the slot.
    res = client.delete("/questions/unused", headers=headers)
    assert res.status_code == 200
    assert res.json()["deleted"] >= 2

    remaining_ids = {i["question_id"] for i in _list()["items"]}
    assert replacement_id in remaining_ids
    assert quiz_question_id not in remaining_ids
    assert used_paper_question_id not in remaining_ids


def test_delete_book_empties_paper_slots(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "paper_book_delete.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Book Delete Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)

    res = client.delete(f"/books/{book_id}", headers=headers)
    assert res.status_code == 200

    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    assert detail["status"] == "ready"  # untouched
    assert all(slot["question"] is None for slot in detail["slots"])  # all emptied


# -----------------------------
# PHASE 5D: WORD EXPORT
# -----------------------------
DOCX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def test_export_requires_ready_status(client, phase5b_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "export_not_ready.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Export Not Ready Paper")

    res = client.get(f"/papers/{paper_data['id']}/export", headers=headers, params={"kind": "teacher"})
    assert res.status_code == 409


def test_export_rejects_unknown_kind(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "export_bad_kind.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Export Bad Kind Paper")
    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)

    res = client.get(f"/papers/{paper_data['id']}/export", headers=headers, params={"kind": "bogus"})
    assert res.status_code == 422


def test_export_owner_only(client, phase5b_headers, phase5b_other_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "export_owner.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Export Owner Paper")
    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)

    res = client.get(
        f"/papers/{paper_data['id']}/export", headers=phase5b_other_headers, params={"kind": "teacher"}
    )
    assert res.status_code == 404


def test_export_student_blocked_with_empty_slots_but_teacher_and_key_still_work(
    client, phase5b_headers, monkeypatch
):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "export_blocked.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Export Blocked Paper")

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": []}
        return {"questions": []}  # nothing generated -- every slot stays empty
    monkeypatch.setattr(llm_module, "generate_json", fake)
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)

    res = client.get(f"/papers/{paper_data['id']}/export", headers=headers, params={"kind": "student"})
    assert res.status_code == 409
    assert res.json()["detail"] == "Fill all questions first."

    for kind in ("teacher", "answer_key"):
        res2 = client.get(f"/papers/{paper_data['id']}/export", headers=headers, params={"kind": kind})
        assert res2.status_code == 200, res2.text
        assert res2.headers["content-type"] == DOCX_CONTENT_TYPE
        assert len(res2.content) > 0


def test_export_student_succeeds_with_correct_content_type_and_filename(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "export_ok.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Export OK Paper")
    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)

    res = client.get(f"/papers/{paper_data['id']}/export", headers=headers, params={"kind": "student"})
    assert res.status_code == 200
    assert res.headers["content-type"] == DOCX_CONTENT_TYPE
    assert 'filename="Export OK Paper-student.docx"' in res.headers["content-disposition"]
    assert len(res.content) > 0


def test_export_shows_header_fields_when_the_paper_has_them(client, phase5b_headers, monkeypatch):
    from docx import Document as DocxDocument
    import io
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "export_header_fields.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Export Header Fields Paper")
    client.patch(
        f"/papers/{paper_data['id']}", headers=headers,
        json={"subject": "Networks", "subject_code": "CS301", "exam_date": "2026-03-14",
              "class_division": "III CSE - A", "institution": "Example Institute"}
    )
    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)

    res = client.get(f"/papers/{paper_data['id']}/export", headers=headers, params={"kind": "student"})
    assert res.status_code == 200, res.text
    text = "\n".join(p.text for p in DocxDocument(io.BytesIO(res.content)).paragraphs)
    assert "Example Institute" in text
    assert "Networks (CS301)" in text
    assert "Date: 2026-03-14" in text
    assert "Class/Division: III CSE - A" in text


def test_export_filename_strips_unsafe_characters(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "export_unsafe_name.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Mid/Sem: Exam? 2026*")
    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)

    res = client.get(f"/papers/{paper_data['id']}/export", headers=headers, params={"kind": "answer_key"})
    assert res.status_code == 200
    disposition = res.headers["content-disposition"]
    assert "/" not in disposition.split("filename=")[1]
    assert ":" not in disposition.split("filename=")[1]
    assert 'filename="MidSem Exam 2026-answer_key.docx"' in disposition


# -----------------------------
# PHASE 5E EXTRA: total_marks excludes unattempted any_n marks
# -----------------------------
def test_paper_total_marks_excludes_unattempted_any_n_marks(client, phase5b_headers):
    # mid_sem_50: Section A (5x2=10) + Section B ("any 4 of 5" x5m -- a
    # student only ever answers 4*5=20, not the 25 printed) + Section C
    # (2 either_or pairs x10m, marks_on_paper counts each pair once = 20).
    # total_marks = 10+20+20 = 50; marks_on_paper = 10+25+20 = 55.
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "total_marks_check.txt")

    res = client.post(
        "/papers", headers=headers,
        json={
            "title": "Total Marks Check Paper", "pattern_key": "mid_sem_50",
            "bloom_preset": "balanced", "book_ids": [book_id]
        }
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["total_marks"] == 50

    list_res = client.get("/papers", headers=headers)
    assert list_res.status_code == 200
    summary = next(p for p in list_res.json() if p["id"] == data["id"])
    assert summary["total_marks"] == 50


# -----------------------------
# PHASE 5E: IMPORT LAYOUT FROM AN OLD PAPER
# -----------------------------
def _fake_pattern_import_response():
    return {
        "duration_minutes": 120,
        "total_marks": 50,
        "sections": [
            {
                "title": "Section A", "instructions": "Answer all questions.",
                "marks_each": 2, "num_questions": 5, "choice": "none", "attempt": None
            },
            {
                "title": "Section B", "instructions": "Attempt any 4 of the following 5 questions.",
                "marks_each": 5, "num_questions": 5, "choice": "any_n", "attempt": 4
            },
            {
                "title": "Section C", "instructions": "Answer EITHER (a) OR (b) for each question.",
                "marks_each": 10, "num_questions": 2, "choice": "either_or", "attempt": None
            },
        ],
        "questions": [
            {"section": "Section A", "number": "1", "text": "Define a firewall.", "marks": 2},
            {"section": "Section A", "number": "2", "text": "What is a VPN?", "marks": 2},
            {"section": "Section A", "number": "3", "text": "State the CIA triad.", "marks": 2},
            {"section": "Section A", "number": "4", "text": "List two symmetric ciphers.", "marks": 2},
            {"section": "Section A", "number": "5", "text": "Define a digital signature.", "marks": 2},
            {"section": "Section B", "number": "6", "text": "Explain how TLS establishes a secure session.", "marks": 5},
        ],
    }


def test_import_paper_pattern_returns_pattern_and_bloom_mix(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": [{"id": i, "level": "remember"} for i in range(1, 7)]}
        return _fake_pattern_import_response()
    monkeypatch.setattr(llm_module, "generate_json", fake)

    main.limiter.reset()
    res = client.post(
        "/papers/import-pattern", headers=headers,
        files={"file": ("old_paper.txt", b"Some old paper text content.", "text/plain")}
    )
    assert res.status_code == 200, res.text
    data = res.json()

    sections = data["pattern"]["sections"]
    assert len(sections) == 3
    assert sections[0]["key"] == "A"
    assert sections[0]["choice"] == "none"
    assert sections[1]["choice"] == "any_n"
    assert sections[1]["attempt"] == 4
    assert sections[2]["choice"] == "either_or"
    assert data["pattern"]["duration_minutes"] == 120

    assert len(data["questions"]) == 6

    # All 6 questions' marks (2+2+2+2+2+5=15) classified "remember" --
    # clearly labelled an estimate.
    assert data["bloom_mix"]["estimated"] is True
    assert data["bloom_mix"]["marks"]["remember"] == 15
    assert data["bloom_mix"]["percent"]["remember"] == 100.0


def test_import_paper_pattern_invalid_layout_returns_422(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": []}
        return {"sections": [], "questions": []}
    monkeypatch.setattr(llm_module, "generate_json", fake)

    main.limiter.reset()
    res = client.post(
        "/papers/import-pattern", headers=headers,
        files={"file": ("bad_old_paper.txt", b"Not recognizable as a paper.", "text/plain")}
    )
    assert res.status_code == 422
    assert "layout" in res.json()["detail"].lower()


def test_import_paper_pattern_structurally_invalid_section_returns_422(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": []}
        return {
            "duration_minutes": 60, "total_marks": 0,
            "sections": [{
                "title": "Section A", "instructions": "x",
                "marks_each": 0, "num_questions": 0, "choice": "none", "attempt": None
            }],
            "questions": [],
        }
    monkeypatch.setattr(llm_module, "generate_json", fake)

    main.limiter.reset()
    res = client.post(
        "/papers/import-pattern", headers=headers,
        files={"file": ("invalid_section.txt", b"text", "text/plain")}
    )
    assert res.status_code == 422


def test_import_paper_pattern_file_not_added_to_documents_or_storage(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    captured = {}
    real_extract = main._extract_text_for_pattern_import

    def spy_extract(file_bytes, filename):
        captured["bytes"] = file_bytes
        # Works straight off the upload's own bytes in memory -- no temp
        # file, and never written to storage.py's storage backend either
        # (Fix Phase 7B item 2: this content is never read again after
        # this one request, so there's nothing worth persisting anywhere).
        assert isinstance(file_bytes, bytes)
        return real_extract(file_bytes, filename)
    monkeypatch.setattr(main, "_extract_text_for_pattern_import", spy_extract)

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": []}
        return _fake_pattern_import_response()
    monkeypatch.setattr(llm_module, "generate_json", fake)

    books_before = client.get("/books", headers=headers).json()

    main.limiter.reset()
    res = client.post(
        "/papers/import-pattern", headers=headers,
        files={"file": ("old_paper_cleanup.txt", b"Some old paper text content.", "text/plain")}
    )
    assert res.status_code == 200, res.text

    books_after = client.get("/books", headers=headers).json()
    assert len(books_after) == len(books_before)  # never added as a document

    assert captured.get("bytes") == b"Some old paper text content."


def test_create_paper_round_trips_section_unit_and_co_hint(client, phase5b_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "unit_hint_round_trip.txt")
    pattern = {
        "key": "custom", "name": "Custom", "duration_minutes": 60, "paper_kind": "written",
        "sections": [
            {"key": "A", "title": "Section A", "instructions": "Answer all.",
             "marks_each": 5, "num_questions": 2, "choice": "none",
             "unit_hint": "Unit 2", "co_hint": "CO3"},
        ],
    }
    data = _create_paper(client, headers, [book_id], pattern=pattern, title="Unit Hint Round Trip Paper")

    detail = client.get(f"/papers/{data['id']}", headers=headers).json()
    section = detail["pattern"]["sections"][0]
    assert section["unit_hint"] == "Unit 2"
    assert section["co_hint"] == "CO3"


def test_create_paper_section_without_hints_defaults_to_null(client, phase5b_headers):
    headers = phase5b_headers
    book_id = _upload_paper_doc(client, headers, "unit_hint_absent.txt")
    pattern = {
        "key": "custom", "name": "Custom", "duration_minutes": 60, "paper_kind": "written",
        "sections": [
            {"key": "A", "title": "Section A", "instructions": "Answer all.",
             "marks_each": 5, "num_questions": 2, "choice": "none"},
        ],
    }
    data = _create_paper(client, headers, [book_id], pattern=pattern, title="No Hints Paper")

    detail = client.get(f"/papers/{data['id']}", headers=headers).json()
    section = detail["pattern"]["sections"][0]
    assert section["unit_hint"] is None
    assert section["co_hint"] is None


def test_most_common_hint_picks_the_majority_value():
    assert main._most_common_hint(["Unit 2", "Unit 2", "Unit 3"]) == "Unit 2"


def test_most_common_hint_returns_none_when_all_blank():
    assert main._most_common_hint([None, "", "  "]) is None


def test_import_paper_pattern_rolls_up_per_question_unit_hint_to_the_section(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": [{"id": 1, "level": "apply"}, {"id": 2, "level": "apply"}]}
        return {
            "duration_minutes": 60, "total_marks": 10,
            "sections": [{
                "title": "Section A", "instructions": "Answer all.",
                "marks_each": 5, "num_questions": 2, "choice": "none", "attempt": None
            }],
            "questions": [
                {
                    "section": "Section A", "number": "1", "text": "Question one.", "marks": 5,
                    "unit_hint": "Unit 2", "co_hint": "CO1",
                },
                {
                    "section": "Section A", "number": "2", "text": "Question two.", "marks": 5,
                    "unit_hint": "Unit 2", "co_hint": "CO1",
                },
            ],
        }
    monkeypatch.setattr(llm_module, "generate_json", fake)

    main.limiter.reset()
    res = client.post(
        "/papers/import-pattern", headers=headers,
        files={"file": ("unit_hints.txt", b"paper text", "text/plain")}
    )
    assert res.status_code == 200, res.text
    section = res.json()["pattern"]["sections"][0]
    assert section["unit_hint"] == "Unit 2"
    assert section["co_hint"] == "CO1"


def test_import_paper_pattern_prompt_disambiguates_choice_kinds():
    prompt = main._build_pattern_import_prompt("some old paper text")
    assert "Solve BOTH" in prompt
    assert "Attempt any 2 of the following 3 questions" in prompt
    assert "Answer EITHER (a) OR (b)" in prompt
    assert "never guess" in prompt.lower()


def test_import_paper_pattern_solve_both_is_choice_none_with_separate_numbers(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": [{"id": 1, "level": "apply"}, {"id": 2, "level": "apply"}]}
        return {
            "duration_minutes": 60, "total_marks": 10,
            "sections": [{
                "title": "Section A", "instructions": "Solve BOTH (a) and (b).",
                "marks_each": 5, "num_questions": 2, "choice": "none", "attempt": None
            }],
            "questions": [
                {"section": "Section A", "number": "5(a)", "text": "Solve for x in equation 1.", "marks": 5},
                {"section": "Section A", "number": "5(b)", "text": "Solve for y in equation 2.", "marks": 5},
            ],
        }
    monkeypatch.setattr(llm_module, "generate_json", fake)

    main.limiter.reset()
    res = client.post(
        "/papers/import-pattern", headers=headers,
        files={"file": ("solve_both.txt", b"paper text", "text/plain")}
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["pattern"]["sections"][0]["choice"] == "none"
    numbers = {q["number"] for q in data["questions"]}
    assert numbers == {"5(a)", "5(b)"}
    assert all("option" not in q or not q["option"] for q in data["questions"])


def test_import_paper_pattern_attempt_any_n_of_three(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": [{"id": i, "level": "understand"} for i in range(1, 4)]}
        return {
            "duration_minutes": 60, "total_marks": 10,
            "sections": [{
                "title": "Section A", "instructions": "Attempt any two of the following three questions.",
                "marks_each": 5, "num_questions": 3, "choice": "any_n", "attempt": 2
            }],
            "questions": [
                {"section": "Section A", "number": "1", "text": "Question one.", "marks": 5},
                {"section": "Section A", "number": "2", "text": "Question two.", "marks": 5},
                {"section": "Section A", "number": "3", "text": "Question three.", "marks": 5},
            ],
        }
    monkeypatch.setattr(llm_module, "generate_json", fake)

    main.limiter.reset()
    res = client.post(
        "/papers/import-pattern", headers=headers,
        files={"file": ("any_n.txt", b"paper text", "text/plain")}
    )
    assert res.status_code == 200, res.text
    section = res.json()["pattern"]["sections"][0]
    assert section["choice"] == "any_n"
    assert section["attempt"] == 2


def test_import_paper_pattern_either_or_sets_option_on_both_alternatives(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": [{"id": 1, "level": "apply"}, {"id": 2, "level": "apply"}]}
        return {
            "duration_minutes": 60, "total_marks": 10,
            "sections": [{
                "title": "Section A", "instructions": "Answer EITHER (a) OR (b).",
                "marks_each": 10, "num_questions": 1, "choice": "either_or", "attempt": None
            }],
            "questions": [
                {"section": "Section A", "number": "1", "option": "a", "text": "Alternative A.", "marks": 10},
                {"section": "Section A", "number": "1", "option": "b", "text": "Alternative B.", "marks": 10},
            ],
        }
    monkeypatch.setattr(llm_module, "generate_json", fake)

    main.limiter.reset()
    res = client.post(
        "/papers/import-pattern", headers=headers,
        files={"file": ("either_or.txt", b"paper text", "text/plain")}
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["pattern"]["sections"][0]["choice"] == "either_or"
    options = {q["option"] for q in data["questions"]}
    assert options == {"a", "b"}


def test_import_paper_pattern_surfaces_detected_vs_built_total_marks_mismatch(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            return {"items": []}
        return {
            "duration_minutes": 60, "total_marks": 30,  # printed on the old paper
            "sections": [{
                "title": "Section A", "instructions": "Answer all.",
                "marks_each": 5, "num_questions": 5, "choice": "none", "attempt": None
            }],
            "questions": [],
        }
    monkeypatch.setattr(llm_module, "generate_json", fake)

    main.limiter.reset()
    res = client.post(
        "/papers/import-pattern", headers=headers,
        files={"file": ("mismatch.txt", b"paper text", "text/plain")}
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["detected_total_marks"] == 30
    assert data["built_total_marks"] == 25  # 5 questions x 5 marks


def test_import_paper_pattern_excludes_placeholder_questions_from_bloom_mix(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    classify_calls = []

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            classify_calls.append(prompt)
            return {"items": [{"id": 1, "level": "apply"}]}
        return {
            "duration_minutes": 60, "total_marks": 15,
            "sections": [{
                "title": "Section A", "instructions": "Answer all.",
                "marks_each": 5, "num_questions": 3, "choice": "none", "attempt": None
            }],
            "questions": [
                {"section": "Section A", "number": "1", "text": "Question on Unit 2", "marks": 5},
                {"section": "Section A", "number": "2", "text": "Question on unit 3", "marks": 5},
                {"section": "Section A", "number": "3", "text": "Explain how a hash table resolves collisions.", "marks": 5},
            ],
        }
    monkeypatch.setattr(llm_module, "generate_json", fake)

    main.limiter.reset()
    res = client.post(
        "/papers/import-pattern", headers=headers,
        files={"file": ("placeholders.txt", b"paper text", "text/plain")}
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["bloom_mix"]["placeholder_count"] == 2
    # Only the one real question's 5 marks were classified.
    assert sum(data["bloom_mix"]["marks"].values()) == 5
    assert len(classify_calls) == 1
    assert "Unit 2" not in classify_calls[0]


def test_import_paper_pattern_identical_question_text_gets_same_level_from_one_call(
    client, phase5b_headers, monkeypatch
):
    import llm as llm_module

    headers = phase5b_headers
    classify_calls = []

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            classify_calls.append(prompt)
            return {"items": [{"id": 1, "level": "evaluate"}]}
        return {
            "duration_minutes": 60, "total_marks": 10,
            "sections": [{
                "title": "Section A", "instructions": "Answer all.",
                "marks_each": 5, "num_questions": 2, "choice": "none", "attempt": None
            }],
            "questions": [
                {"section": "Section A", "number": "1", "text": "Critique this design decision.", "marks": 5},
                {"section": "Section A", "number": "2", "text": "Critique this design decision.", "marks": 5},
            ],
        }
    monkeypatch.setattr(llm_module, "generate_json", fake)

    main.limiter.reset()
    res = client.post(
        "/papers/import-pattern", headers=headers,
        files={"file": ("dup_text.txt", b"paper text", "text/plain")}
    )
    assert res.status_code == 200, res.text
    data = res.json()
    # One classifier call covering the single unique text, both
    # occurrences (10 marks total) land under the same level.
    assert len(classify_calls) == 1
    assert data["bloom_mix"]["marks"]["evaluate"] == 10


def test_import_paper_pattern_uses_bloom_level_hint_without_reclassifying(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    classify_calls = []

    def fake(prompt, schema, system=None):
        if schema is main.CLASSIFIER_SCHEMA:
            classify_calls.append(prompt)
            return {"items": [{"id": 1, "level": "remember"}]}  # would be wrong if used
        return {
            "duration_minutes": 60, "total_marks": 5,
            "sections": [{
                "title": "Section A", "instructions": "Answer all.",
                "marks_each": 5, "num_questions": 1, "choice": "none", "attempt": None
            }],
            "questions": [
                {
                    "section": "Section A", "number": "1",
                    "text": "Design a caching strategy for this system.", "marks": 5,
                    "bloom_level_hint": "create",
                },
            ],
        }
    monkeypatch.setattr(llm_module, "generate_json", fake)

    main.limiter.reset()
    res = client.post(
        "/papers/import-pattern", headers=headers,
        files={"file": ("hinted.txt", b"paper text", "text/plain")}
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["bloom_mix"]["marks"]["create"] == 5
    assert data["bloom_mix"]["marks"]["remember"] == 0
    assert len(classify_calls) == 0


# =============================
# PHASE 6A: ANALYTICS
# =============================
@pytest.fixture(scope="session")
def phase6a_headers(client):
    main.limiter.reset()
    _register(client, "phase6a_test_user", "Phase6apass1!")
    return _auth_headers(client, "phase6a_test_user", "Phase6apass1!")


@pytest.fixture(scope="session")
def phase6a_other_headers(client):
    main.limiter.reset()
    _register(client, "phase6a_other_user", "Phase6aopass1!")
    return _auth_headers(client, "phase6a_other_user", "Phase6aopass1!")


_phase6a_fresh_user_counter = {"n": 0}


def _fresh_phase6a_user(client):
    """
    A brand-new, never-touched account -- for any analytics test that
    needs an exact/clean starting state (zero-day buckets, import's
    one-time guard, paper_coverage, delete isolation) rather than relying
    on before/after deltas against the shared phase6a_headers account.
    """
    _phase6a_fresh_user_counter["n"] += 1
    username = f"phase6a_fresh_user_{_phase6a_fresh_user_counter['n']}"
    password = "Phase6afreshpass1!"
    main.limiter.reset()
    _register(client, username, password)
    return username, _auth_headers(client, username, password)


def _user_id(username):
    db = TestSessionLocal()
    try:
        return db.query(main.User).filter(main.User.username == username).first().id
    finally:
        db.close()


def _count_events(user_id, kind):
    db = TestSessionLocal()
    try:
        return db.query(main.ActivityEvent).filter(
            main.ActivityEvent.user_id == user_id, main.ActivityEvent.kind == kind
        ).count()
    finally:
        db.close()


def _insert_event(user_id, kind, value=1, created_at=None, meta=None):
    db = TestSessionLocal()
    try:
        db.add(main.ActivityEvent(
            user_id=user_id, kind=kind, value=value,
            meta=json.dumps(meta) if meta else None,
            created_at=(created_at or datetime.now(timezone.utc)),
        ))
        db.commit()
    finally:
        db.close()


def _insert_quiz_attempt(user_id, topic, correct, total, created_at=None, answers=None):
    db = TestSessionLocal()
    try:
        attempt = main.QuizAttempt(
            user_id=user_id, topic=topic, correct=correct, total=total,
            created_at=(created_at or datetime.now(timezone.utc)),
        )
        db.add(attempt)
        db.flush()
        for ans in (answers or []):
            db.add(main.QuizAnswer(attempt_id=attempt.id, **ans))
        db.commit()
        return attempt.id
    finally:
        db.close()


# --- Item 4: automatic server-side logging on success, never on failure ---
def test_chat_logs_query_event_on_success_not_on_failure(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    user_id = _user_id("llm_mock_test_user")
    book_id = _upload_bees_doc(client, headers, "analytics_chat_bees.txt")
    before = _count_events(user_id, "query")

    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")
    res = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res.status_code == 200
    assert _count_events(user_id, "query") == before + 1

    def raise_unavailable(*a, **kw):
        raise llm_module.LLMUnavailableError("boom")
    monkeypatch.setattr(llm_module, "generate", raise_unavailable)
    res2 = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res2.status_code == 503
    assert _count_events(user_id, "query") == before + 1  # unchanged on failure

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_not_enough_information_still_logs_a_query(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    user_id = _user_id("llm_mock_test_user")
    book_id = _upload_bees_doc(client, headers, "analytics_chat_noinfo.txt")
    before = _count_events(user_id, "query")

    monkeypatch.setattr(
        llm_module, "generate",
        lambda *a, **kw: "The uploaded documents do not contain enough information for this question."
    )
    res = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res.status_code == 200
    assert _count_events(user_id, "query") == before + 1

    client.delete(f"/books/{book_id}", headers=headers)


def test_tutor_logs_query_event_on_success(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    user_id = _user_id("llm_mock_test_user")
    book_id = _upload_bees_doc(client, headers, "analytics_tutor_bees.txt")
    before = _count_events(user_id, "query")

    monkeypatch.setattr(
        llm_module, "generate_json",
        lambda prompt, schema, system=None: {"from_notes": "Bees pollinate plants [1].", "general_knowledge": ""}
    )
    res = client.post("/tools/tutor", headers=headers, json={"question": "What do bees do?"})
    assert res.status_code == 200
    assert _count_events(user_id, "query") == before + 1

    client.delete(f"/books/{book_id}", headers=headers)


def _latest_event_meta(user_id, kind):
    db = TestSessionLocal()
    try:
        latest = (
            db.query(main.ActivityEvent)
            .filter(main.ActivityEvent.user_id == user_id, main.ActivityEvent.kind == kind)
            .order_by(main.ActivityEvent.id.desc()).first()
        )
        return json.loads(latest.meta) if latest and latest.meta else None
    finally:
        db.close()


# --- Fix item 5: chat/tutor when the answer can't come from documents ---
def test_chat_no_documents_saves_turn_and_logs_unanswered_query(client):
    # A brand-new account with zero uploads -- the question and the app's
    # "No documents uploaded" reply must still be saved into the given
    # conversation and logged with reason="no_documents", not silently
    # dropped just because there was nothing to answer from.
    username, headers = _fresh_phase6c_user(client)
    user_id = _user_id(username)
    conv = client.post("/conversations", headers=headers).json()

    res = client.post(
        "/chat", headers=headers,
        json={"question": "What is in my notes?", "conversation_id": conv["id"]}
    )
    assert res.status_code == 200, res.text
    assert res.json()["message"] == "No documents uploaded"

    detail = client.get(f"/conversations/{conv['id']}", headers=headers).json()
    assert len(detail["messages"]) == 2
    assert detail["messages"][0]["role"] == "user"
    assert detail["messages"][0]["content"] == "What is in my notes?"
    assert detail["messages"][1]["role"] == "assistant"
    assert detail["messages"][1]["content"] == "No documents uploaded"

    assert _latest_event_meta(user_id, "query") == {"answered": False, "reason": "no_documents"}


def test_chat_processing_documents_saves_turn_and_logs_unanswered_query(client, monkeypatch):
    # A book that exists but isn't "ready" yet (stuck at "needs_review"
    # here) -- the question must still be answered with the pending
    # message, saved into the conversation, and logged as
    # reason="processing" (not "no_documents": the user did upload something).
    import document_parsers
    import ocr as ocr_module
    import llm as llm_module

    username, headers = _fresh_phase6c_user(client)
    user_id = _user_id(username)

    monkeypatch.setattr(document_parsers, "parse_pdf", lambda f: [
        {"page_number": 1, "content": "A" * 100},
        {"page_number": 2, "content": "hi"},
    ])
    monkeypatch.setattr(ocr_module, "render_pdf_page_to_png", lambda path, page_index: _make_test_image_bytes())
    monkeypatch.setattr(llm_module, "read_image", lambda image_bytes, mime_type, max_wait_seconds=None: "Transcribed handwriting.")

    upload_res = client.post(
        "/upload-book", headers=headers,
        files={"file": ("scan.pdf", b"not a real pdf -- parse_pdf is mocked", "application/pdf")}
    )
    assert upload_res.status_code == 202
    assert upload_res.json()["status"] == "needs_review"
    book_id = upload_res.json()["book_id"]

    conv = client.post("/conversations", headers=headers).json()
    res = client.post(
        "/chat", headers=headers,
        json={"question": "What does page 2 say?", "conversation_id": conv["id"]}
    )
    assert res.status_code == 200, res.text
    assert res.json()["message"] == main.PENDING_DOCUMENTS_MESSAGE

    detail = client.get(f"/conversations/{conv['id']}", headers=headers).json()
    assert len(detail["messages"]) == 2
    assert detail["messages"][1]["content"] == main.PENDING_DOCUMENTS_MESSAGE

    assert _latest_event_meta(user_id, "query") == {"answered": False, "reason": "processing"}

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_not_enough_info_saves_turn_and_logs_unanswered_query(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    user_id = _user_id("llm_mock_test_user")
    book_id = _upload_bees_doc(client, headers, "analytics_notenough_conv_bees.txt")
    conv = client.post("/conversations", headers=headers).json()

    monkeypatch.setattr(
        llm_module, "generate",
        lambda *a, **kw: "The uploaded documents do not contain enough information for this question."
    )
    res = client.post(
        "/chat", headers=headers,
        json={"question": "What do bees do?", "conversation_id": conv["id"]}
    )
    assert res.status_code == 200, res.text
    no_info_answer = main.NOT_ENOUGH_INFO_ANSWER
    assert res.json()["answer"] == no_info_answer

    detail = client.get(f"/conversations/{conv['id']}", headers=headers).json()
    assert len(detail["messages"]) == 2
    assert detail["messages"][1]["content"] == no_info_answer

    assert _latest_event_meta(user_id, "query") == {"answered": False, "reason": "not_enough_info"}

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_normal_answer_logs_answered_true_meta(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    user_id = _user_id("llm_mock_test_user")
    book_id = _upload_bees_doc(client, headers, "analytics_answered_true_bees.txt")

    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")
    res = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res.status_code == 200, res.text

    assert _latest_event_meta(user_id, "query") == {"answered": True}

    client.delete(f"/books/{book_id}", headers=headers)


def test_summary_totals_queries_and_queries_answered(client):
    username, headers = _fresh_phase6a_user(client)
    user_id = _user_id(username)

    _insert_event(user_id, "query", meta={"answered": True})
    _insert_event(user_id, "query", meta={"answered": False, "reason": "no_documents"})
    _insert_event(user_id, "query", meta={"answered": False, "reason": "processing"})
    _insert_event(user_id, "query", meta={"answered": False, "reason": "not_enough_info"})
    _insert_event(user_id, "query")  # legacy event logged before this field existed

    res = client.get("/analytics/summary", headers=headers, params={"days": 7})
    assert res.status_code == 200, res.text
    totals = res.json()["totals"]
    assert totals["queries"] == 5
    assert totals["queries_answered"] == 2


def test_summarize_logs_tool_event_on_success_not_on_failure(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    user_id = _user_id("llm_mock_test_user")
    before = _count_events(user_id, "tool")

    monkeypatch.setattr(
        llm_module, "generate_json",
        lambda prompt, schema, system=None: {"bullets": ["Point one.", "Point two."]}
    )
    res = client.post("/tools/summarize", headers=headers, json={"text": _LONG_ENOUGH_SUMMARIZE_TEXT})
    assert res.status_code == 200
    assert _count_events(user_id, "tool") == before + 1

    def raise_unavailable(*a, **kw):
        raise llm_module.LLMUnavailableError("boom")
    monkeypatch.setattr(llm_module, "generate_json", raise_unavailable)
    res2 = client.post("/tools/summarize", headers=headers, json={"text": _LONG_ENOUGH_SUMMARIZE_TEXT_2})
    assert res2.status_code == 503
    assert _count_events(user_id, "tool") == before + 1  # unchanged on failure


def test_flashcards_logs_tool_event_with_meta_on_success_not_on_failure(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    user_id = _user_id("llm_mock_test_user")
    book_id = _upload_bees_doc(client, headers, "analytics_flash_bees.txt")
    before = _count_events(user_id, "tool")

    monkeypatch.setattr(
        llm_module, "generate_json",
        lambda prompt, schema, system=None: {
            "cards": [{"term": "Pollination", "definition": "x", "source_index": 1}]
        }
    )
    res = client.post("/tools/flashcards", headers=headers, json={"topic": "bees"})
    assert res.status_code == 200
    assert _count_events(user_id, "tool") == before + 1

    db = TestSessionLocal()
    try:
        latest = (
            db.query(main.ActivityEvent)
            .filter(main.ActivityEvent.user_id == user_id, main.ActivityEvent.kind == "tool")
            .order_by(main.ActivityEvent.id.desc()).first()
        )
        assert json.loads(latest.meta) == {"tool": "flashcards"}
    finally:
        db.close()

    def raise_unavailable(*a, **kw):
        raise llm_module.LLMUnavailableError("boom")
    monkeypatch.setattr(llm_module, "generate_json", raise_unavailable)
    res2 = client.post("/tools/flashcards", headers=headers, json={"topic": "bees"})
    assert res2.status_code == 503
    assert _count_events(user_id, "tool") == before + 1  # unchanged on failure

    client.delete(f"/books/{book_id}", headers=headers)


def test_semantic_search_logs_tool_event_on_success_not_on_failure(
    client, llm_mock_headers, monkeypatch, real_embed_query
):
    import embeddings
    import llm as llm_module
    from google.genai import errors as genai_errors

    headers = llm_mock_headers
    user_id = _user_id("llm_mock_test_user")
    book_id = _upload_bees_doc(client, headers, "analytics_search_bees.txt")
    before = _count_events(user_id, "tool")

    res = client.get("/semantic-search", headers=headers, params={"query": "bees"})
    assert res.status_code == 200
    assert _count_events(user_id, "tool") == before + 1

    class _AlwaysRateLimitedModels:
        def embed_content(self, **kwargs):
            raise genai_errors.APIError(code=429, response_json={"message": "rate limited"}, response=None)

    class _AlwaysRateLimitedClient:
        models = _AlwaysRateLimitedModels()

    monkeypatch.setattr(llm_module, "get_client", lambda: _AlwaysRateLimitedClient())
    monkeypatch.setattr(embeddings, "embed_query", real_embed_query)
    monkeypatch.setattr(embeddings.time, "sleep", lambda seconds: None)

    res2 = client.get("/semantic-search", headers=headers, params={"query": "bees"})
    assert res2.status_code == 503
    assert _count_events(user_id, "tool") == before + 1  # unchanged on failure

    client.delete(f"/books/{book_id}", headers=headers)


def test_generate_quiz_logs_event_on_success_not_on_failure(client, phase4b_headers, monkeypatch):
    import llm as llm_module

    headers = phase4b_headers
    user_id = _user_id("phase4b_test_user")
    before = _count_events(user_id, "quiz_generated")

    main.limiter.reset()
    book_id = _upload_water_cycle_doc(client, headers, "analytics_quiz_success.txt")
    monkeypatch.setattr(llm_module, "generate_json", lambda prompt, schema, system=None: {"questions": []})
    res = client.get("/generate-quiz", headers=headers, params={"topic": "water cycle"})
    assert res.status_code == 200
    assert len(res.json()["questions"]) > 0  # local hybrid fallback produced real questions
    assert _count_events(user_id, "quiz_generated") == before + 1

    main.limiter.reset()

    def raise_unavailable(prompt, schema, system=None):
        raise llm_module.LLMUnavailableError("boom")
    monkeypatch.setattr(llm_module, "generate_json", raise_unavailable)
    res2 = client.get("/generate-quiz", headers=headers, params={"topic": "water cycle"})
    assert res2.status_code == 503
    assert _count_events(user_id, "quiz_generated") == before + 1  # unchanged on failure

    client.delete(f"/books/{book_id}", headers=headers)


def test_paper_generate_logs_event_only_when_it_reaches_ready(client, phase5b_headers, monkeypatch):
    import llm as llm_module

    headers = phase5b_headers
    user_id = _user_id("phase5b_test_user")
    before = _count_events(user_id, "paper_generated")

    book_id = _upload_paper_doc(client, headers, "analytics_paper_generated.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Analytics Paper Generated")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    res = client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    assert res.status_code == 202
    assert client.get(f"/papers/{paper_data['id']}", headers=headers).json()["status"] == "ready"
    assert _count_events(user_id, "paper_generated") == before + 1


def test_log_activity_failure_does_not_raise_and_logs_warning(monkeypatch, caplog):
    db = TestSessionLocal()
    try:
        def raise_on_add(*a, **kw):
            raise RuntimeError("boom")
        monkeypatch.setattr(db, "add", raise_on_add)
        with caplog.at_level("WARNING"):
            main._log_activity(db, 1, "query")  # must not raise
        assert any("Failed to log activity event" in r.message for r in caplog.records)
    finally:
        db.close()


# --- Item 5: heartbeat validation/rate limit ---
def test_active_time_validates_seconds_and_rate_limits(client, phase6a_headers):
    headers = phase6a_headers
    main.limiter.reset()

    assert client.post("/analytics/active-time", headers=headers, json={"seconds": 0}).status_code == 422
    assert client.post("/analytics/active-time", headers=headers, json={"seconds": 121}).status_code == 422
    assert client.post("/analytics/active-time", headers=headers, json={"seconds": 1}).status_code == 200
    assert client.post("/analytics/active-time", headers=headers, json={"seconds": 120}).status_code == 200
    # 4 requests already made this minute (2 rejected, 2 accepted -- both count) -- the 5th is rate-limited.
    res = client.post("/analytics/active-time", headers=headers, json={"seconds": 30})
    assert res.status_code == 429


# --- Item 6: quiz-attempt totals computed server-side, foreign question_id ignored ---
def test_quiz_attempt_computes_totals_and_ignores_foreign_question_id(
    client, phase6a_headers, phase6a_other_headers
):
    headers = phase6a_headers
    other_user_id = _user_id("phase6a_other_user")

    db = TestSessionLocal()
    try:
        foreign_q = main.Question(
            user_id=other_user_id, topic="x", type="short_answer", bloom_level="remember",
            question="Foreign question?", correct_answer="A", explanation="E",
        )
        db.add(foreign_q)
        db.commit()
        db.refresh(foreign_q)
        foreign_q_id = foreign_q.id
    finally:
        db.close()

    main.limiter.reset()
    res = client.post(
        "/analytics/quiz-attempts", headers=headers,
        json={
            "topic": "Networking",
            "answers": [
                {"question_type": "mcq", "is_correct": True, "self_graded": False},
                {"question_type": "mcq", "is_correct": False, "self_graded": False},
                {
                    "question_id": foreign_q_id, "bloom_level": "remember",
                    "question_type": "short_answer", "is_correct": True, "self_graded": True
                },
            ]
        }
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["correct"] == 2  # server-computed, not trusted from the client
    assert data["total"] == 3

    db = TestSessionLocal()
    try:
        answer = (
            db.query(main.QuizAnswer)
            .filter(main.QuizAnswer.attempt_id == data["attempt_id"], main.QuizAnswer.bloom_level == "remember")
            .first()
        )
        assert answer.question_id is None  # a foreign question_id is ignored, not 404'd
    finally:
        db.close()


# --- Fix round 4, item 8: self-graded answers (no single correct letter/
# text to compare against) are graded by clicking "Mark Correct"/"Mark
# Incorrect" AFTER Submit already recorded them as wrong -- regrading
# must update the saved attempt, not just the in-browser display. ---
def test_quiz_attempt_self_graded_answers_can_be_regraded_after_submit(client, phase6a_headers):
    headers = phase6a_headers
    user_id = _user_id("phase6a_test_user")

    db = TestSessionLocal()
    try:
        q1 = main.Question(
            user_id=user_id, topic="regrade_after_submit", type="short_answer", bloom_level="apply",
            question="Explain how you would apply X.", correct_answer="A reference answer.", explanation="E",
        )
        q2 = main.Question(
            user_id=user_id, topic="regrade_after_submit", type="long_answer", bloom_level="create",
            question="Design a new Y using the concepts.", correct_answer="A reference design.", explanation="E",
        )
        db.add_all([q1, q2])
        db.commit()
        q1_id, q2_id = q1.id, q2.id
    finally:
        db.close()

    main.limiter.reset()
    res = client.post(
        "/analytics/quiz-attempts", headers=headers,
        json={
            "topic": "regrade_after_submit",
            "answers": [
                {"question_type": "mcq", "is_correct": True, "self_graded": False},
                {"question_type": "mcq", "is_correct": True, "self_graded": False},
                {"question_type": "true_false", "is_correct": True, "self_graded": False},
                {"question_type": "true_false", "is_correct": True, "self_graded": False},
                # Both self-graded answers recorded as wrong -- nothing to
                # grade yet at the moment Submit fires, exactly the bug.
                {
                    "question_id": q1_id, "bloom_level": "apply",
                    "question_type": "short_answer", "is_correct": False, "self_graded": True
                },
                {
                    "question_id": q2_id, "bloom_level": "create",
                    "question_type": "long_answer", "is_correct": False, "self_graded": True
                },
            ]
        }
    )
    assert res.status_code == 200, res.text
    attempt_id = res.json()["attempt_id"]
    assert res.json()["correct"] == 4
    assert res.json()["total"] == 6

    r1 = client.patch(
        f"/analytics/quiz-attempts/{attempt_id}/answers", headers=headers,
        json={"question_id": q1_id, "is_correct": True}
    )
    assert r1.status_code == 200, r1.text
    assert r1.json() == {"attempt_id": attempt_id, "correct": 5, "total": 6}

    r2 = client.patch(
        f"/analytics/quiz-attempts/{attempt_id}/answers", headers=headers,
        json={"question_id": q2_id, "is_correct": True}
    )
    assert r2.status_code == 200, r2.text
    assert r2.json() == {"attempt_id": attempt_id, "correct": 6, "total": 6}

    # /analytics/summary (score + accuracy by level, both read straight
    # from these rows) reflects the corrected 6/6 = 100%, not the
    # original 4/6 = 66.7%.
    summary = client.get("/analytics/summary", headers=headers, params={"days": 30}).json()
    this_attempt = next(a for a in summary["recent_attempts"] if a["topic"] == "regrade_after_submit")
    assert this_attempt["correct"] == 6
    assert this_attempt["total"] == 6
    assert this_attempt["pct"] == 100.0
    assert summary["accuracy_by_level"]["apply"]["correct"] >= 1
    assert summary["accuracy_by_level"]["create"]["correct"] >= 1


def test_quiz_attempt_regrade_rejects_invalid_requests(client, phase6a_headers, phase6a_other_headers):
    headers = phase6a_headers
    user_id = _user_id("phase6a_test_user")

    db = TestSessionLocal()
    try:
        auto_graded_q = main.Question(
            user_id=user_id, topic="regrade_invalid", type="mcq", bloom_level="remember",
            question="Pick one.", correct_answer="A", explanation="E",
        )
        db.add(auto_graded_q)
        db.commit()
        auto_graded_q_id = auto_graded_q.id
    finally:
        db.close()

    main.limiter.reset()
    res = client.post(
        "/analytics/quiz-attempts", headers=headers,
        json={
            "topic": "regrade_invalid",
            "answers": [
                {
                    "question_id": auto_graded_q_id, "bloom_level": "remember",
                    "question_type": "mcq", "is_correct": True, "self_graded": False
                },
            ]
        }
    )
    assert res.status_code == 200, res.text
    attempt_id = res.json()["attempt_id"]

    # Not self-graded -- can't be regraded after the fact.
    not_self_graded = client.patch(
        f"/analytics/quiz-attempts/{attempt_id}/answers", headers=headers,
        json={"question_id": auto_graded_q_id, "is_correct": False}
    )
    assert not_self_graded.status_code == 400

    # No answer for that question_id in this attempt.
    no_such_answer = client.patch(
        f"/analytics/quiz-attempts/{attempt_id}/answers", headers=headers,
        json={"question_id": 999999, "is_correct": True}
    )
    assert no_such_answer.status_code == 404

    # No such attempt at all.
    no_such_attempt = client.patch(
        "/analytics/quiz-attempts/999999/answers", headers=headers,
        json={"question_id": auto_graded_q_id, "is_correct": True}
    )
    assert no_such_attempt.status_code == 404

    # Someone else's attempt -- not visible/editable to this user.
    other_users_attempt = client.patch(
        f"/analytics/quiz-attempts/{attempt_id}/answers", headers=phase6a_other_headers,
        json={"question_id": auto_graded_q_id, "is_correct": True}
    )
    assert other_users_attempt.status_code == 404


def test_quiz_attempt_validates_answer_count_and_fields(client, phase6a_headers):
    headers = phase6a_headers
    main.limiter.reset()

    assert client.post(
        "/analytics/quiz-attempts", headers=headers, json={"topic": "x", "answers": []}
    ).status_code == 422

    too_many = [{"question_type": "mcq", "is_correct": True, "self_graded": False} for _ in range(51)]
    assert client.post(
        "/analytics/quiz-attempts", headers=headers, json={"topic": "x", "answers": too_many}
    ).status_code == 422

    bad_level = [{"bloom_level": "not_a_real_level", "question_type": "mcq", "is_correct": True, "self_graded": False}]
    assert client.post(
        "/analytics/quiz-attempts", headers=headers, json={"topic": "x", "answers": bad_level}
    ).status_code == 422


def test_quiz_attempt_accuracy_by_level_totals_include_unanswered_questions(client):
    # Fix item 4 (Phase 6 B3 check): a quiz attempt must include EVERY
    # question of the quiz, with unanswered ones sent as is_correct=false
    # at their own Bloom level -- otherwise accuracy_by_level's totals
    # would undercount against the quiz's real question count.
    _, headers = _fresh_phase6a_user(client)
    main.limiter.reset()

    # 5 questions total: 2 "remember" (1 answered correctly, 1 left
    # unanswered -> is_correct=false), 3 "analyze" (2 correct, 1 unanswered).
    answers = [
        {"bloom_level": "remember", "question_type": "mcq", "is_correct": True, "self_graded": False},
        {"bloom_level": "remember", "question_type": "mcq", "is_correct": False, "self_graded": False},
        {"bloom_level": "analyze", "question_type": "short_answer", "is_correct": True, "self_graded": True},
        {"bloom_level": "analyze", "question_type": "short_answer", "is_correct": True, "self_graded": True},
        {"bloom_level": "analyze", "question_type": "short_answer", "is_correct": False, "self_graded": True},
    ]
    res = client.post(
        "/analytics/quiz-attempts", headers=headers,
        json={"topic": "Full Quiz Totals", "answers": answers}
    )
    assert res.status_code == 200, res.text
    assert res.json()["total"] == len(answers)

    summary_res = client.get("/analytics/summary", headers=headers, params={"days": 7})
    assert summary_res.status_code == 200, summary_res.text
    accuracy_by_level = summary_res.json()["accuracy_by_level"]

    assert accuracy_by_level["remember"]["total"] == 2
    assert accuracy_by_level["remember"]["correct"] == 1
    assert accuracy_by_level["analyze"]["total"] == 3
    assert accuracy_by_level["analyze"]["correct"] == 2

    # Every question submitted lands in some level's total -- none silently
    # dropped for being unanswered.
    total_across_levels = sum(level["total"] for level in accuracy_by_level.values())
    assert total_across_levels == len(answers)


# --- Item 7: summary day-bucketing, timezone boundary, zero-fill ---
def test_summary_includes_every_day_with_zeros_oldest_first_for_a_fresh_user(client):
    _, headers = _fresh_phase6a_user(client)

    res = client.get("/analytics/summary", headers=headers, params={"days": 7})
    assert res.status_code == 200
    data = res.json()

    assert len(data["queries_by_day"]) == 7
    assert all(d["count"] == 0 for d in data["queries_by_day"])
    assert len(data["active_seconds_by_day"]) == 7
    assert all(d["seconds"] == 0 for d in data["active_seconds_by_day"])

    dates = [d["date"] for d in data["queries_by_day"]]
    assert dates == sorted(dates)  # oldest first
    assert dates[-1] == datetime.now(timezone.utc).astimezone(main.ZoneInfo("Asia/Kolkata")).date().isoformat()

    assert data["totals"]["queries"] == 0
    assert data["totals"]["average_score_pct"] is None
    assert data["recent_attempts"] == []


def test_summary_rejects_bad_days(client, phase6a_headers):
    headers = phase6a_headers
    assert client.get("/analytics/summary", headers=headers, params={"days": 10}).status_code == 422


def test_summary_unknown_timezone_falls_back_instead_of_422(client):
    # A timezone problem must never fail the whole page (Fix item 1c) --
    # a garbage tz name gets a 200 with the India-time fallback flagged,
    # not a 422.
    _, headers = _fresh_phase6a_user(client)
    res = client.get("/analytics/summary", headers=headers, params={"tz": "Not/AZone"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["tz_fallback"] is True
    assert data["tz"] == "Asia/Kolkata"


def test_summary_accepts_legacy_timezone_alias_asia_calcutta(client):
    # "Asia/Calcutta" is the old IANA name for "Asia/Kolkata" -- some
    # OS/browser Intl implementations (Windows among them) still report
    # it. Must resolve to the exact same zone, not the fallback, and
    # bucket days identically.
    username, headers = _fresh_phase6a_user(client)
    user_id = _user_id(username)

    now_utc = datetime.now(timezone.utc)
    base_date = (now_utc - timedelta(days=1)).date()
    event_time_utc = datetime(base_date.year, base_date.month, base_date.day, 20, 0, 0, tzinfo=timezone.utc)
    _insert_event(user_id, "query", value=1, created_at=event_time_utc)

    res_calcutta = client.get("/analytics/summary", headers=headers, params={"days": 7, "tz": "Asia/Calcutta"})
    assert res_calcutta.status_code == 200, res_calcutta.text
    data_calcutta = res_calcutta.json()
    assert data_calcutta["tz_fallback"] is False
    assert data_calcutta["tz"] == "Asia/Kolkata"

    res_kolkata = client.get("/analytics/summary", headers=headers, params={"days": 7, "tz": "Asia/Kolkata"})
    data_kolkata = res_kolkata.json()

    assert data_calcutta["queries_by_day"] == data_kolkata["queries_by_day"]
    assert data_calcutta["active_seconds_by_day"] == data_kolkata["active_seconds_by_day"]


def test_summary_buckets_utc_evening_event_into_next_ist_calendar_day(client):
    username, headers = _fresh_phase6a_user(client)
    user_id = _user_id(username)

    now_utc = datetime.now(timezone.utc)
    base_date = (now_utc - timedelta(days=1)).date()
    event_time_utc = datetime(base_date.year, base_date.month, base_date.day, 20, 0, 0, tzinfo=timezone.utc)

    ist = main.ZoneInfo("Asia/Kolkata")
    expected_local_date = event_time_utc.astimezone(ist).date()
    assert expected_local_date == base_date + timedelta(days=1)  # confirms the boundary actually crosses

    _insert_event(user_id, "query", value=1, created_at=event_time_utc)

    res = client.get("/analytics/summary", headers=headers, params={"days": 7, "tz": "Asia/Kolkata"})
    assert res.status_code == 200
    by_day = {d["date"]: d["count"] for d in res.json()["queries_by_day"]}
    assert by_day.get(expected_local_date.isoformat()) == 1


# --- Item 7 (continued): accuracy_by_level / weak_topics maths ---
def test_summary_accuracy_by_level_and_weak_topics_maths(client):
    username, headers = _fresh_phase6a_user(client)
    user_id = _user_id(username)

    _insert_quiz_attempt(
        user_id, "Strong Topic", correct=9, total=10,
        answers=[
            {"bloom_level": "remember", "question_type": "mcq", "is_correct": i < 9, "self_graded": False}
            for i in range(10)
        ]
    )
    # Two attempts, unequal sizes, so "mean of attempt %" (31.25%) differs
    # from a totals-weighted average (20%) -- proves which one is used.
    _insert_quiz_attempt(
        user_id, "Weak Topic", correct=1, total=2,
        answers=[
            {"bloom_level": "apply", "question_type": "scenario", "is_correct": i < 1, "self_graded": True}
            for i in range(2)
        ]
    )
    _insert_quiz_attempt(
        user_id, "Weak Topic", correct=1, total=8,
        answers=[
            {"bloom_level": "apply", "question_type": "scenario", "is_correct": i < 1, "self_graded": True}
            for i in range(8)
        ]
    )

    res = client.get("/analytics/summary", headers=headers, params={"days": 30})
    assert res.status_code == 200
    data = res.json()

    assert data["accuracy_by_level"]["remember"] == {"correct": 9, "total": 10, "pct": 90.0}
    assert data["accuracy_by_level"]["apply"] == {"correct": 2, "total": 10, "pct": 20.0}
    assert data["accuracy_by_level"]["evaluate"] == {"correct": 0, "total": 0, "pct": None}

    weak = next(t for t in data["topics"] if t["topic"] == "Weak Topic")
    assert weak["attempts"] == 2
    assert weak["average_pct"] == 31.2  # mean of 50% and 12.5%, not the 20% totals-weighted figure

    assert any(t["topic"] == "Weak Topic" for t in data["weak_topics"])
    assert not any(t["topic"] == "Strong Topic" for t in data["weak_topics"])  # only 1 attempt and 90%
    assert data["weak_topics"] == sorted(data["weak_topics"], key=lambda t: t["average_pct"])


# --- Item 8: paper_coverage uses detected (not intended) levels ---
def test_summary_paper_coverage_uses_detected_level_for_a_flagged_question(client, monkeypatch):
    import llm as llm_module

    username, headers = _fresh_phase6a_user(client)
    book_id = _upload_paper_doc(client, headers, "analytics_paper_coverage.txt")
    paper_data = _create_paper(client, headers, [book_id], title="Analytics Coverage Paper")

    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers)
    detail = client.get(f"/papers/{paper_data['id']}", headers=headers).json()
    slot = next(s for s in detail["slots"] if s["marks"] == 2 and s["bloom_level"] == "remember")

    db = TestSessionLocal()
    try:
        question = db.query(main.Question).filter(main.Question.id == slot["question"]["question_id"]).first()
        question.bloom_check = "flagged"
        question.detected_level = "apply"
        db.commit()
    finally:
        db.close()

    detail_after = client.get(f"/papers/{paper_data['id']}", headers=headers).json()

    res = client.get("/analytics/summary", headers=headers, params={"days": 30})
    assert res.status_code == 200
    coverage = res.json()["paper_coverage"]
    assert coverage["papers"] == 1
    assert coverage["by_level"] == detail_after["blueprint_actual"]["by_level"]
    assert coverage["by_level"]["apply"] >= 2  # the flagged slot's marks counted here, not under remember


# --- Item 9: import works once then 409, bad sizes/future dates rejected ---
def test_import_analytics_works_once_then_409s(client):
    username, headers = _fresh_phase6a_user(client)

    assert client.get("/analytics/import-status", headers=headers).json() == {"imported": False}

    today = datetime.now(timezone.utc).date()
    yesterday = today - timedelta(days=1)
    old_timestamp_ms = (datetime.now(timezone.utc) - timedelta(days=2)).timestamp() * 1000

    payload = {
        "queries_by_day": {yesterday.isoformat(): 5, today.isoformat(): 3},
        "active_seconds_by_day": {yesterday.isoformat(): 600},
        "quiz_history": [{
            "topic": "Imported Topic", "correct": 7, "total": 10, "timestamp": old_timestamp_ms,
            "byLevel": {"remember": {"correct": 4, "total": 5}, "apply": {"correct": 3, "total": 5}},
        }],
    }
    res = client.post("/analytics/import", headers=headers, json=payload)
    assert res.status_code == 200, res.text
    assert res.json() == {"imported_days": 2, "imported_quiz_attempts": 1}

    assert client.get("/analytics/import-status", headers=headers).json() == {"imported": True}

    res2 = client.post("/analytics/import", headers=headers, json=payload)
    assert res2.status_code == 409

    summary = client.get("/analytics/summary", headers=headers, params={"days": 30}).json()
    assert summary["totals"]["queries"] == 8
    assert summary["totals"]["active_seconds"] == 600
    assert summary["totals"]["quizzes_taken"] == 1
    assert summary["accuracy_by_level"]["remember"]["total"] == 5
    assert summary["accuracy_by_level"]["remember"]["correct"] == 4
    assert summary["accuracy_by_level"]["apply"]["total"] == 5
    assert summary["accuracy_by_level"]["apply"]["correct"] == 3


def test_import_analytics_rejects_bad_sizes_and_future_dates(client):
    username, headers = _fresh_phase6a_user(client)

    future_date = (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()
    res = client.post("/analytics/import", headers=headers, json={"queries_by_day": {future_date: 1}})
    assert res.status_code == 422

    base = datetime(2015, 1, 1).date()
    too_many_days = {(base + timedelta(days=i)).isoformat(): 1 for i in range(401)}
    res2 = client.post("/analytics/import", headers=headers, json={"queries_by_day": too_many_days})
    assert res2.status_code == 422

    too_many_quiz = [
        {"topic": "x", "correct": 1, "total": 1, "timestamp": datetime.now(timezone.utc).timestamp() * 1000}
        for _ in range(1001)
    ]
    res3 = client.post("/analytics/import", headers=headers, json={"quiz_history": too_many_quiz})
    assert res3.status_code == 422

    today_str = datetime.now(timezone.utc).date().isoformat()
    res4 = client.post("/analytics/import", headers=headers, json={"queries_by_day": {today_str: 2001}})
    assert res4.status_code == 422

    # None of the above should have actually imported anything.
    assert client.get("/analytics/import-status", headers=headers).json() == {"imported": False}


# --- Item 10: DELETE clears only analytics; cross-user isolation ---
def test_delete_analytics_clears_only_analytics_and_users_are_isolated(client, monkeypatch):
    import llm as llm_module

    username_a, headers_a = _fresh_phase6a_user(client)
    _, headers_b = _fresh_phase6a_user(client)

    book_id = _upload_paper_doc(client, headers_a, "analytics_delete_doc.txt")
    main.limiter.reset()
    assert client.post("/analytics/active-time", headers=headers_a, json={"seconds": 30}).status_code == 200
    main.limiter.reset()
    assert client.post(
        "/analytics/quiz-attempts", headers=headers_a,
        json={"topic": "Delete Test", "answers": [{"question_type": "mcq", "is_correct": True, "self_graded": False}]}
    ).status_code == 200
    paper_data = _create_paper(client, headers_a, [book_id], title="Delete Test Paper")
    monkeypatch.setattr(llm_module, "generate_json", _make_paper_llm_fake(monkeypatch))
    main.limiter.reset()
    client.post(f"/papers/{paper_data['id']}/generate", headers=headers_a)

    before = client.get("/analytics/summary", headers=headers_a, params={"days": 30}).json()
    assert before["totals"]["active_seconds"] >= 30
    assert before["totals"]["quizzes_taken"] >= 1
    assert before["totals"]["documents_ready"] >= 1
    assert before["totals"]["papers_ready"] >= 1

    res = client.delete("/analytics", headers=headers_a)
    assert res.status_code == 200

    after = client.get("/analytics/summary", headers=headers_a, params={"days": 30}).json()
    assert after["totals"]["active_seconds"] == 0
    assert after["totals"]["quizzes_taken"] == 0
    assert after["recent_attempts"] == []
    # Documents, bank questions, and papers are untouched.
    assert after["totals"]["documents_ready"] == before["totals"]["documents_ready"]
    assert after["totals"]["questions_in_bank"] == before["totals"]["questions_in_bank"]
    assert after["totals"]["papers_ready"] == before["totals"]["papers_ready"]
    assert client.get(f"/papers/{paper_data['id']}", headers=headers_a).status_code == 200

    # User B, who did nothing, sees none of user A's data -- before or after the delete.
    b_summary = client.get("/analytics/summary", headers=headers_b, params={"days": 30}).json()
    assert b_summary["totals"]["active_seconds"] == 0
    assert b_summary["totals"]["quizzes_taken"] == 0
    assert b_summary["totals"]["documents_ready"] == 0
    assert b_summary["totals"]["papers_ready"] == 0

    client.delete(f"/books/{book_id}", headers=headers_a)


# =============================
# PHASE 6C: CHAT CONVERSATIONS
# =============================
_phase6c_fresh_user_counter = {"n": 0}


def _fresh_phase6c_user(client):
    """A brand-new account, for any conversation test that needs a clean, isolated starting state."""
    _phase6c_fresh_user_counter["n"] += 1
    username = f"phase6c_fresh_user_{_phase6c_fresh_user_counter['n']}"
    password = "Phase6cfreshpass1!"
    main.limiter.reset()
    _register(client, username, password)
    return username, _auth_headers(client, username, password)


def test_create_conversation_default_and_custom_title(client):
    _, headers = _fresh_phase6c_user(client)

    res = client.post("/conversations", headers=headers)
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["title"] == "New chat"
    assert data["messages"] == []

    res2 = client.post("/conversations", headers=headers, json={"title": "CN notes"})
    assert res2.status_code == 200
    assert res2.json()["title"] == "CN notes"

    listing = client.get("/conversations", headers=headers).json()
    assert len(listing) == 2
    assert all("message_count" in c and c["message_count"] == 0 for c in listing)


# =============================
# PHASE 6D EXTRA A: POST /chat
# =============================
def test_chat_post_returns_same_answer_shape_as_get(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_post_bees.txt")

    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")
    res = client.post("/chat", headers=headers, json={"question": "What do bees do?"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["answer"] == "Bees pollinate plants [1]."
    assert data["sources"][0]["book_name"] == "chat_post_bees.txt"

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_post_question_is_not_in_the_url(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_post_url_bees.txt")

    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")
    secret_looking_question = "What do bees do for a living and why does it matter"
    res = client.post("/chat", headers=headers, json={"question": secret_looking_question})
    assert res.status_code == 200, res.text

    request_url = str(res.request.url)
    assert request_url.endswith("/chat")  # no query string at all
    assert secret_looking_question not in request_url
    assert "question=" not in request_url

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_post_saves_into_conversation(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_post_conv_bees.txt")
    conv = client.post("/conversations", headers=headers).json()

    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")
    res = client.post(
        "/chat", headers=headers, json={"question": "What do bees do?", "conversation_id": conv["id"]}
    )
    assert res.status_code == 200, res.text

    detail = client.get(f"/conversations/{conv['id']}", headers=headers).json()
    assert detail["title"] == "What do bees do?"
    assert len(detail["messages"]) == 2
    assert detail["messages"][0] == {
        "id": detail["messages"][0]["id"], "role": "user", "content": "What do bees do?",
        "sources": None, "created_at": detail["messages"][0]["created_at"],
    }
    assert detail["messages"][1]["role"] == "assistant"
    assert detail["messages"][1]["content"] == "Bees pollinate plants [1]."

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_get_still_works_identically_backward_compatible(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_get_compat_bees.txt")

    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")
    res = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res.status_code == 200, res.text
    assert res.json()["answer"] == "Bees pollinate plants [1]."

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_with_conversation_id_saves_round_trip_and_auto_titles(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_conv_bees.txt")

    conv = client.post("/conversations", headers=headers).json()
    assert conv["title"] == "New chat"

    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")
    res = client.get(
        "/chat", headers=headers,
        params={"question": "What do bees do for plants?", "conversation_id": conv["id"]}
    )
    assert res.status_code == 200, res.text

    detail = client.get(f"/conversations/{conv['id']}", headers=headers).json()
    assert detail["title"] == "What do bees do for plants?"  # auto-titled from the first question
    assert len(detail["messages"]) == 2
    assert detail["messages"][0]["role"] == "user"
    assert detail["messages"][0]["content"] == "What do bees do for plants?"
    assert detail["messages"][1]["role"] == "assistant"
    assert detail["messages"][1]["content"] == "Bees pollinate plants [1]."
    assert detail["messages"][1]["sources"][0]["book_name"] == "chat_conv_bees.txt"

    # A second question in the same conversation must NOT re-title it.
    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees also make honey [1].")
    client.get("/chat", headers=headers, params={"question": "What else do bees do?", "conversation_id": conv["id"]})
    detail2 = client.get(f"/conversations/{conv['id']}", headers=headers).json()
    assert detail2["title"] == "What do bees do for plants?"  # unchanged
    assert len(detail2["messages"]) == 4

    listing = client.get("/conversations", headers=headers).json()
    this_conv = next(c for c in listing if c["id"] == conv["id"])
    assert this_conv["message_count"] == 4

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_auto_title_truncates_long_question(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_conv_long_title.txt")
    conv = client.post("/conversations", headers=headers).json()

    long_question = "What do bees do for plants and flowers in a typical summer garden season?"
    assert len(long_question) > 40

    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")
    client.get("/chat", headers=headers, params={"question": long_question, "conversation_id": conv["id"]})

    detail = client.get(f"/conversations/{conv['id']}", headers=headers).json()
    assert len(detail["title"]) <= 40
    assert detail["title"].endswith("…")

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_without_conversation_id_is_backward_compatible(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_no_conv_bees.txt")

    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")
    res = client.get("/chat", headers=headers, params={"question": "What do bees do?"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["answer"] == "Bees pollinate plants [1]."
    assert "sources" in data

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_with_foreign_conversation_id_still_answers_but_does_not_save(
    client, llm_mock_headers, monkeypatch
):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_foreign_conv_bees.txt")

    _, other_headers = _fresh_phase6c_user(client)
    foreign_conv = client.post("/conversations", headers=other_headers).json()

    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")
    res = client.get(
        "/chat", headers=headers,
        params={"question": "What do bees do?", "conversation_id": foreign_conv["id"]}
    )
    assert res.status_code == 200, res.text  # answers normally, not a 404

    # Nothing was saved into the other user's conversation.
    foreign_detail = client.get(f"/conversations/{foreign_conv['id']}", headers=other_headers).json()
    assert foreign_detail["messages"] == []

    client.delete(f"/books/{book_id}", headers=headers)


def test_chat_llm_error_saves_nothing(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_error_bees.txt")
    conv = client.post("/conversations", headers=headers).json()

    def raise_unavailable(*a, **kw):
        raise llm_module.LLMUnavailableError("boom")
    monkeypatch.setattr(llm_module, "generate", raise_unavailable)

    res = client.get(
        "/chat", headers=headers, params={"question": "What do bees do?", "conversation_id": conv["id"]}
    )
    assert res.status_code == 503

    detail = client.get(f"/conversations/{conv['id']}", headers=headers).json()
    assert detail["messages"] == []
    assert detail["title"] == "New chat"

    client.delete(f"/books/{book_id}", headers=headers)


def test_conversation_owner_isolation(client):
    _, headers_a = _fresh_phase6c_user(client)
    _, headers_b = _fresh_phase6c_user(client)

    conv = client.post("/conversations", headers=headers_a, json={"title": "User A's chat"}).json()

    assert client.get(f"/conversations/{conv['id']}", headers=headers_b).status_code == 404
    assert client.patch(
        f"/conversations/{conv['id']}", headers=headers_b, json={"title": "Hijacked"}
    ).status_code == 404
    assert client.delete(f"/conversations/{conv['id']}", headers=headers_b).status_code == 404

    b_listing = client.get("/conversations", headers=headers_b).json()
    assert all(c["id"] != conv["id"] for c in b_listing)

    # User A still has it, untouched.
    assert client.get(f"/conversations/{conv['id']}", headers=headers_a).json()["title"] == "User A's chat"


def test_rename_conversation(client):
    _, headers = _fresh_phase6c_user(client)
    conv = client.post("/conversations", headers=headers).json()

    res = client.patch(f"/conversations/{conv['id']}", headers=headers, json={"title": "Renamed chat"})
    assert res.status_code == 200
    assert res.json()["title"] == "Renamed chat"

    assert client.patch(f"/conversations/{conv['id']}", headers=headers, json={"title": "   "}).status_code == 400


def test_delete_conversation_cascades_messages(client, llm_mock_headers, monkeypatch):
    import llm as llm_module

    headers = llm_mock_headers
    book_id = _upload_bees_doc(client, headers, "chat_cascade_bees.txt")
    conv = client.post("/conversations", headers=headers).json()

    monkeypatch.setattr(llm_module, "generate", lambda *a, **kw: "Bees pollinate plants [1].")
    client.get("/chat", headers=headers, params={"question": "What do bees do?", "conversation_id": conv["id"]})

    db = TestSessionLocal()
    try:
        message_count_before = db.query(main.ChatMessage).filter(
            main.ChatMessage.conversation_id == conv["id"]
        ).count()
    finally:
        db.close()
    assert message_count_before == 2

    res = client.delete(f"/conversations/{conv['id']}", headers=headers)
    assert res.status_code == 200

    db = TestSessionLocal()
    try:
        remaining = db.query(main.ChatMessage).filter(main.ChatMessage.conversation_id == conv["id"]).count()
        assert remaining == 0
    finally:
        db.close()

    client.delete(f"/books/{book_id}", headers=headers)


def test_import_conversations_works_once_then_409s(client):
    username, headers = _fresh_phase6c_user(client)

    assert client.get("/conversations/import-status", headers=headers).json() == {"imported": False}

    payload = [
        {
            "title": "Imported DBMS Chat",
            "messages": [
                {"role": "user", "content": "What is normalization?"},
                {
                    "role": "assistant", "content": "It reduces redundancy.",
                    "sources": [{"book_name": "DBMS Notes.pdf", "page_number": 3}]
                },
            ],
        },
        {"title": None, "messages": [{"role": "user", "content": "Hello?"}]},
    ]
    res = client.post("/conversations/import", headers=headers, json=payload)
    assert res.status_code == 200, res.text
    assert res.json() == {"imported_conversations": 2, "imported_messages": 3}

    assert client.get("/conversations/import-status", headers=headers).json() == {"imported": True}

    res2 = client.post("/conversations/import", headers=headers, json=payload)
    assert res2.status_code == 409

    listing = client.get("/conversations", headers=headers).json()
    titles = {c["title"] for c in listing}
    assert "Imported DBMS Chat" in titles
    assert "New chat" in titles  # the entry with title=None defaulted

    imported_conv = next(c for c in listing if c["title"] == "Imported DBMS Chat")
    detail = client.get(f"/conversations/{imported_conv['id']}", headers=headers).json()
    assert detail["messages"][1]["sources"][0]["book_name"] == "DBMS Notes.pdf"


def test_import_conversations_rejects_bad_sizes_and_roles(client):
    _, headers = _fresh_phase6c_user(client)

    too_many_conversations = [{"title": "x", "messages": []} for _ in range(201)]
    res = client.post("/conversations/import", headers=headers, json=too_many_conversations)
    assert res.status_code == 422

    too_many_messages = [{
        "title": "x",
        "messages": [{"role": "user", "content": "hi"} for _ in range(501)],
    }]
    res2 = client.post("/conversations/import", headers=headers, json=too_many_messages)
    assert res2.status_code == 422

    bad_role = [{"title": "x", "messages": [{"role": "system", "content": "hi"}]}]
    res3 = client.post("/conversations/import", headers=headers, json=bad_role)
    assert res3.status_code == 422

    too_long_content = [{"title": "x", "messages": [{"role": "user", "content": "a" * 20001}]}]
    res4 = client.post("/conversations/import", headers=headers, json=too_long_content)
    assert res4.status_code == 422

    # None of the above should have actually imported anything.
    assert client.get("/conversations/import-status", headers=headers).json() == {"imported": False}
    assert client.get("/conversations", headers=headers).json() == []
