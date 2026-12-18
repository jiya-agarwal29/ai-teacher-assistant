import io
import json
import logging
import mimetypes
import os
import re
import threading
import time
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
from fastapi import FastAPI, Request, UploadFile, File, Form, HTTPException, Depends
from fastapi.security import OAuth2PasswordRequestForm
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, field_validator
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

import bloom
import document_parsers
import paper
import paper_export
import embeddings
import jobs
import llm
import ocr
import storage
from rag import (
    generate_quiz,
    format_quiz_text,
    check_context_relevance,
    summarize_text_in_bullets,
    extract_definitions_and_statements,
    clean_pdf_text_for_quiz,
    clean_extracted_text
)
from retrieval import (
    retrieve, invalidate_cache, user_has_documents, user_has_any_books,
    needs_reembedding, expand_with_neighbor_chunks
)
from chat_utils import split_question_parts

import database
from database import ENV, get_db
from env_utils import get_env
from models import (
    Base, Book, DocumentPage, Page, Question, Paper, PaperQuestion, User,
    ActivityEvent, QuizAttempt, QuizAnswer, Conversation, ChatMessage
)

from auth import (
    create_access_token,
    verify_password,
    hash_password,
    get_current_user,
    verify_token,
    ACCESS_TOKEN_EXPIRE_MINUTES
)

LOG_LEVEL = (get_env("LOG_LEVEL", "INFO") or "INFO").upper()
_log_level_value = getattr(logging, LOG_LEVEL, logging.INFO)
if ENV == "production" and _log_level_value < logging.INFO:
    # Production never logs below INFO, regardless of what LOG_LEVEL was
    # set to -- DEBUG-level logging in some modules includes a snippet of
    # a generated question's text, which must never land in production logs.
    _log_level_value = logging.INFO
logging.basicConfig(
    level=_log_level_value,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logger = logging.getLogger(__name__)

# Readiness flags exposed via /health — set once the FastAPI lifespan below
# has warmed the AI models and prepared the database.
app_state = {"models_ready": False, "database_ready": False}


def _fail_interrupted_books(db: Session) -> int:
    """
    We don't resume jobs across a restart -- any book still "processing"
    belonged to a worker thread that no longer exists, so it can never reach
    "ready" on its own. Fail it now with a clear, re-uploadable error instead
    of leaving it stuck "processing" forever. Returns the number marked
    failed (also directly unit-testable without a real server restart).
    """
    interrupted = db.query(Book).filter(Book.status == "processing").all()
    for book in interrupted:
        book.status = "failed"
        book.error = "Processing was interrupted. Please re-upload."
    if interrupted:
        db.commit()
    return len(interrupted)


def _fail_interrupted_papers(db: Session) -> int:
    """
    Same reasoning as _fail_interrupted_books: a Paper stuck "generating"
    belonged to a worker thread that no longer exists after a restart.
    POST /papers/{id}/generate can simply be called again -- it only ever
    fills still-empty slots.
    """
    interrupted = db.query(Paper).filter(Paper.status == "generating").all()
    for paper_row in interrupted:
        paper_row.status = "failed"
        paper_row.error = "Generation was interrupted, click Generate to continue."
    if interrupted:
        db.commit()
    return len(interrupted)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting up: loading AI models and preparing database")

    # Each init() loads the local model only when its provider env var is
    # "local"; otherwise it eagerly builds the hosted client so a missing
    # API key fails startup here rather than on first request.
    embeddings.init()
    llm.init()
    app_state["models_ready"] = True

    # Production schema changes go through Alembic migrations (see
    # backend/alembic/), applied as their own deploy step -- create_all()
    # here would race a real migration, and can silently paper over a
    # migration that never got run. Local SQLite dev keeps the old
    # create-on-startup convenience (ENV defaults to "development").
    # `database.engine`, not `engine` imported by name, so tests (and
    # Postgres's own real-check run) that redirect it still reach this.
    if ENV != "production":
        Base.metadata.create_all(bind=database.engine)
    app_state["database_ready"] = True

    # Looked up on the database module at call time (not imported by name)
    # so tests can redirect it to an isolated test database.
    db = database.SessionLocal()
    try:
        failed_count = _fail_interrupted_books(db)
        if failed_count:
            logger.warning("Marked %d interrupted upload(s) as failed on startup", failed_count)
        failed_paper_count = _fail_interrupted_papers(db)
        if failed_paper_count:
            logger.warning("Marked %d interrupted paper generation(s) as failed on startup", failed_paper_count)
    finally:
        db.close()

    logger.info("Upload limit: %g MB, OCR page limit: %d", MAX_UPLOAD_MB, MAX_OCR_PAGES)
    logger.info("Session length: %d minutes", ACCESS_TOKEN_EXPIRE_MINUTES)
    logger.info("Startup complete")
    yield
    logger.info("Shutting down")


AI_RATE_LIMIT_DETAIL = "Too many requests. Please wait a minute."


def _client_ip(request: Request) -> str:
    """
    The real visitor IP, trusting X-Forwarded-For when present. Render
    (like most PaaS reverse proxies) terminates TLS and forwards every
    request through its own edge proxy, so request.client.host (what
    slowapi's own get_remote_address reads) would otherwise always be
    that proxy's address -- every visitor sharing one IP, and one
    visitor's /login attempts able to exhaust everyone else's rate-limit
    budget. Takes the first address in X-Forwarded-For (the original
    client -- Render's edge is the only hop appending to it, trusted via
    uvicorn's own --forwarded-allow-ips=* in production; see render.yaml),
    falling back to get_remote_address when there's no such header (local
    dev, or a test not setting it).
    """
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    return get_remote_address(request)


def _user_rate_limit_key(request: Request) -> str:
    """
    Rate-limits AI routes per logged-in user instead of per IP, so one
    user can't exhaust another's budget (or a shared/NATed IP's budget)
    and vice versa. Decodes the username straight out of the bearer token;
    falls back to the client IP if there's no usable token -- the route's
    own get_current_user dependency rejects those requests anyway.
    """
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        username = verify_token(auth_header[7:])
        if username:
            return f"user:{username}"
    return _client_ip(request)


limiter = Limiter(key_func=_client_ip)

app = FastAPI(
    lifespan=lifespan,
    # /docs, /redoc, and the raw schema are a reconnaissance aid for
    # nobody but this project's own developers -- off in production.
    docs_url=None if ENV == "production" else "/docs",
    redoc_url=None if ENV == "production" else "/redoc",
    openapi_url=None if ENV == "production" else "/openapi.json",
)
app.state.limiter = limiter


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    # /login and /register keep slowapi's own default {"error": "..."}
    # response shape (already documented in the README); the per-user AI
    # route limits below use a plainer, friendlier message instead.
    if request.url.path in ("/login", "/register"):
        return _rate_limit_exceeded_handler(request, exc)
    return JSONResponse(status_code=429, content={"detail": AI_RATE_LIMIT_DETAIL})


@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception):
    # Catches anything not already handled as an HTTPException elsewhere.
    # Never send exception text to the client — only the stack trace goes
    # to the log.
    logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


DEFAULT_CORS_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
    "http://localhost:5175",
    "http://127.0.0.1:5175",
    "http://localhost:3000",
    "http://127.0.0.1:3000"
]
cors_origins_env = get_env("CORS_ORIGINS")
allow_origins = (
    [origin.strip() for origin in cors_origins_env.split(",") if origin.strip()]
    if cors_origins_env
    else DEFAULT_CORS_ORIGINS
)


def _is_valid_production_cors_origin(value: str) -> bool:
    """An https origin with no path and no trailing slash -- "https://app.example.com", not "https://app.example.com/" or ".../some/path"."""
    parsed = urlparse(value)
    return parsed.scheme == "https" and bool(parsed.netloc) and parsed.path == ""

app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # Content-Disposition isn't one of the CORS-safelisted response headers,
    # so without this, frontend fetch() calls across origins (the dev
    # server on :5173 talking to the API on :8000) can't read the
    # server-chosen filename off a download response (api.papers.download)
    # -- it silently comes back null and falls back to a generic name.
    expose_headers=["Content-Disposition"],
)


def _validate_production_settings():
    """
    ENV=production gets stricter validation than local dev -- fails fast
    with a clear message at import time (same "refuse to start" pattern
    auth.py's own SECRET_KEY check already uses) rather than letting a
    misconfigured production deployment silently run with a weak secret,
    a local-only database/storage backend, or permissive CORS. Everything
    checked here already has its own *presence* check elsewhere (SECRET_KEY
    in auth.py, GEMINI_API_KEY in llm.py) -- this adds the production-only
    *strength*/*kind* requirements on top of those.
    """
    if ENV != "production":
        return

    secret_key = get_env("SECRET_KEY") or ""
    if len(secret_key) < 32:
        raise RuntimeError(
            "ENV=production requires SECRET_KEY to be at least 32 characters long. "
            "Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\""
        )

    # DATABASE_URL's own production-only format check lives in database.py
    # instead, not here -- `import database` (via `import jobs` above)
    # already calls create_engine() on it long before this function ever
    # runs, so checking it here would be too late to beat SQLAlchemy's own
    # far more cryptic parse error. See database.py.

    if (get_env("STORAGE_BACKEND", "local") or "local").lower() != "s3":
        raise RuntimeError(
            "ENV=production requires STORAGE_BACKEND=s3 -- local disk storage doesn't "
            "survive a redeploy/restart on a host like Render (see README's File storage section)."
        )

    if not cors_origins_env or "*" in allow_origins:
        raise RuntimeError(
            "ENV=production requires CORS_ORIGINS to be set explicitly to your real "
            "frontend origin(s) -- leaving it unset (which falls back to the local dev "
            "ports) or including \"*\" is not allowed."
        )

    bad_origins = [origin for origin in allow_origins if not _is_valid_production_cors_origin(origin)]
    if bad_origins:
        raise RuntimeError(
            "ENV=production requires every CORS_ORIGINS entry to be an https origin "
            "with no path and no trailing slash, e.g. https://app.example.com -- "
            f"found {len(bad_origins)} entry/entries that aren't (never printed here; "
            "double-check for a stray \"/\" at the end, a path, or a non-https scheme)."
        )


_validate_production_settings()

# Fix item 6: tightened from the old 3-32 chars incl. dots/hyphens to match
# the frontend's Zod schema exactly -- login (OAuth2PasswordRequestForm,
# no format checks at all) is unaffected, so an existing account created
# under the old, looser rule still logs in fine.
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{3,30}$")
PASSWORD_SPECIAL_CHAR_PATTERN = re.compile(r"[^A-Za-z0-9]")

ALLOWED_UPLOAD_EXTENSIONS = {".pdf", ".docx", ".pptx", ".doc", ".ppt", ".txt", ".md"}
MAX_UPLOAD_MB = float(get_env("MAX_UPLOAD_MB", "100"))
MAX_UPLOAD_BYTES = int(MAX_UPLOAD_MB * 1024 * 1024)

# Scanned/photographed pages (jobs.py OCRs these with Gemini vision -- see
# ocr.py). Sent via the separate "files" field, one or more at a time, never
# mixed with the single-document "file" field above.
ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
MAX_IMAGE_MB = 15.0
MAX_IMAGE_BYTES = int(MAX_IMAGE_MB * 1024 * 1024)

def _book_key_prefix(user_id: int, book_id: int) -> str:
    return f"users/{user_id}/books/{book_id}/"


def _original_document_key(user_id: int, book_id: int, ext: str) -> str:
    return f"{_book_key_prefix(user_id, book_id)}original{ext}"


def _original_image_key(user_id: int, book_id: int, index: int, ext: str) -> str:
    return f"{_book_key_prefix(user_id, book_id)}original_images/{index:04d}{ext}"


def _page_image_key(user_id: int, book_id: int, page_number: int) -> str:
    return f"{_book_key_prefix(user_id, book_id)}pages/{page_number:04d}.jpg"


def _find_original_sources(user_id: int, book_id: int):
    """
    Locates whatever was saved for /books/{id}/retry to re-process: either
    a single "original.<ext>" document, or one or more images under
    "original_images/" (in upload order). Returns (kind, storage_keys) or
    None if nothing is saved (e.g. the storage backend lost the file(s)).
    """
    base = _book_key_prefix(user_id, book_id)

    doc_keys = storage.storage.list_prefix(base + "original.")
    if doc_keys:
        return "document", doc_keys

    image_keys = storage.storage.list_prefix(base + "original_images/")
    if image_keys:
        return "images", image_keys

    return None


MAX_OCR_PAGES = int(get_env("MAX_OCR_PAGES", "50"))

MAX_SUMMARIZE_CHARS = 20000

# Fix round 3, item 4: under this many words, pasted text is too short to
# meaningfully summarize -- rejected before any AI call, not after a
# wasted (and often useless) one.
MIN_SUMMARIZE_WORDS = 40

# Fix round 3, item 3: a selected document longer than this (in
# characters) is summarized in parts, then combined, rather than risking
# one oversized prompt. A document that fits in one part costs exactly one
# AI call, same as pasting text directly -- see _summarize_in_parts.
DOCUMENT_SUMMARIZE_PART_CHARS = 12000

# How many of a document's own chunks are kept when a topic/unit narrows
# it (Fix round 3, item 3) -- generous enough to cover a real unit/chapter
# without pulling in the whole book when only part of it was asked for.
DOCUMENT_SUMMARIZE_TOPIC_TOP_K = 15

AI_BUSY_DETAIL = "AI service is busy. Please try again in a minute."

# Fix round 5, item 10: a single-slot regenerate used to make exactly ONE
# generate -> validate attempt, so an unlucky sample (a near-duplicate, a
# verb-guard rejection, a grounding miss) gave up immediately with a generic
# 422 -- even though an identical manual retry right after routinely
# succeeded, since it was just a fresh independent attempt. Two attempts
# here closes that gap without turning this into an unbounded retry loop.
REGENERATE_SLOT_MAX_ATTEMPTS = 2

PENDING_DOCUMENTS_MESSAGE = "Your documents are still being processed or waiting for review."

# Fix round 2, item 10: friendlier than the old flat refusal -- tells the
# teacher what to actually do about it. The model is still instructed (see
# CHAT_SYSTEM_INSTRUCTION) to reply with the OLD exact phrase when it can't
# answer -- that string is only ever used internally, to detect the
# model's own refusal (see "do not contain enough information" check
# below); this is the message a user actually sees.
NOT_ENOUGH_INFO_ANSWER = "I couldn't find this in your documents. Try uploading notes that cover it."

# Fix round 2, item 4: told to every prompt that generates text a student
# will read, so maths comes out as plain characters a markdown renderer
# won't mangle, instead of LaTeX-style "$...$" the frontend would otherwise
# have to strip back out (see frontend's stripMathDelimiters fallback).
MATH_PLAIN_TEXT_RULE = (
    "Write any maths in plain text using ordinary characters (e.g. n, "
    "x + 1, 2^6) -- never use LaTeX or '$...$' delimiters."
)

# Fix round 9, item 3: a live re-test found a C++ answer losing the
# quotes around a string literal (cout << "Playing video" << endl; came
# back without them) and a numbered-list answer losing its numbering --
# both are markdown the frontend renders properly (MarkdownRenderer), but
# only if the model actually writes real markdown (a fenced ```code```
# block, a genuine "1. "/"2. " list) and keeps code character-for-
# character exact rather than retyping or paraphrasing it.
CODE_AND_LIST_FORMATTING_RULE = (
    "If an answer or explanation includes code, write it inside a "
    "fenced code block (```language ... ```) and copy it EXACTLY -- "
    "every quote mark, operator, and character -- never retype, "
    "reformat, or paraphrase code. Write a numbered list as real "
    "markdown list items (\"1. \", \"2. \", ...), one per line."
)


def _pending_documents_message_or_none(db: Session, user_id: int):
    """
    None if the user has no documents at all (each AI route keeps its own
    existing wording for that case); PENDING_DOCUMENTS_MESSAGE if they have
    at least one book that just isn't "ready" yet (still processing,
    awaiting OCR review, or failed) -- so those routes don't claim "no
    documents uploaded" when the user has, in fact, uploaded some.
    """
    if user_has_any_books(db, user_id):
        return PENDING_DOCUMENTS_MESSAGE
    return None

CHAT_SYSTEM_INSTRUCTION = (
    "You are a helpful teaching assistant. Answer ONLY from the provided sources. "
    "Cite sources inline like [1]. If the sources do not contain the answer, reply "
    "exactly: 'The uploaded documents do not contain enough information for this "
    "question.' Use short headings and bullet points where helpful. Explain simply "
    f"for students. {MATH_PLAIN_TEXT_RULE}"
)

# Fix round 3, item 1 (option B, decided by the teacher): unlike /chat and
# /tools/quiz -- which stay strict, notes-only, via CHAT_SYSTEM_INSTRUCTION
# and QUIZ_PROMPT_RULES, both unchanged -- the Tutor answers from the
# student's notes first, but never flatly refuses just because the notes
# don't cover the question. It always returns two clearly separate parts
# instead (see TUTOR_RESPONSE_SCHEMA): grounded notes, and an optional,
# visibly-labelled "general knowledge" addition.
TUTOR_LEVEL_WORDING = {
    "beginner": (
        "Explain in simple, beginner-friendly terms. Avoid jargon, and "
        "define any technical word you must use."
    ),
    "intermediate": (
        "Explain at an intermediate level, assuming the student already "
        "knows the basics of this subject."
    ),
    "advanced": (
        "Explain at an advanced level, with full technical depth, precise "
        "terminology, and step-by-step derivations or proofs where relevant."
    ),
}


def _tutor_system_instruction(level: str) -> str:
    depth = TUTOR_LEVEL_WORDING.get(level, TUTOR_LEVEL_WORDING[DEFAULT_TUTOR_LEVEL])
    return (
        "You are a patient AI tutor helping a student understand a topic. "
        f"{depth} Respond with two separate parts. For 'from_notes': answer "
        "using ONLY the numbered sources below (the student's own notes), "
        "citing them inline like [1]. If the sources do not cover this "
        "question at all, set 'from_notes' to exactly \"Your notes don't "
        "cover this.\" and nothing else. For 'general_knowledge': you may "
        "go beyond the notes with your own knowledge of the subject -- "
        "extra depth, context, or whatever the notes don't cover. Leave it "
        "as an empty string only if you truly have nothing useful to add "
        "beyond 'from_notes'. Keep the two parts separate -- never put "
        f"general knowledge into 'from_notes'. {MATH_PLAIN_TEXT_RULE}"
    )


TUTOR_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "from_notes": {"type": "string"},
        "general_knowledge": {"type": "string"}
    },
    "required": ["from_notes", "general_knowledge"]
}

SUMMARIZE_SCHEMA = {
    "type": "object",
    "properties": {
        "bullets": {
            "type": "array",
            "items": {"type": "string"}
        }
    },
    "required": ["bullets"]
}

FLASHCARDS_SCHEMA = {
    "type": "object",
    "properties": {
        "cards": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "term": {"type": "string"},
                    "definition": {"type": "string"},
                    "source_index": {"type": "integer"}
                },
                "required": ["term", "definition", "source_index"]
            }
        }
    },
    "required": ["cards"]
}

QUIZ_QUESTION_TYPES = [
    "mcq", "true_false", "fill_blank", "short_answer",
    "long_answer", "scenario", "viva", "interview"
]

QUIZ_SCHEMA = {
    "type": "object",
    "properties": {
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "type": {"type": "string", "enum": QUIZ_QUESTION_TYPES},
                    "bloom_level": {"type": "string", "enum": bloom.level_keys()},
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
                    "correctAnswer": {"type": "string"},
                    "explanation": {"type": "string"},
                    "source_index": {"type": "integer"}
                },
                "required": [
                    "id", "type", "bloom_level", "question",
                    "correctAnswer", "explanation", "source_index"
                ]
            }
        }
    },
    "required": ["questions"]
}

# Same shape as QUIZ_SCHEMA, but marks/marking_scheme are REQUIRED -- used
# only for exam-paper generation (Phase 5B), where every question must
# carry both. A separate schema object (not QUIZ_SCHEMA with an extra
# optional field) so the plain quiz path never has to think about marks
# at all, and Gemini's structured-output mode reliably returns these
# fields only when they're actually required.
PAPER_QUIZ_SCHEMA = {
    "type": "object",
    "properties": {
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "type": {"type": "string", "enum": QUIZ_QUESTION_TYPES},
                    "bloom_level": {"type": "string", "enum": bloom.level_keys()},
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
                    "correctAnswer": {"type": "string"},
                    "explanation": {"type": "string"},
                    "source_index": {"type": "integer"},
                    "marks": {"type": "integer"},
                    "marking_scheme": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "point": {"type": "string"},
                                "marks": {"type": "integer"}
                            },
                            "required": ["point", "marks"]
                        }
                    }
                },
                "required": [
                    "id", "type", "bloom_level", "question", "correctAnswer",
                    "explanation", "source_index", "marks", "marking_scheme"
                ]
            }
        }
    },
    "required": ["questions"]
}

# The per-type/option-format rules shared by every question regardless of
# Bloom level; the level-specific breakdown (which levels, how many of each,
# their prompt_rules) is built separately per call by _bloom_level_prompt_block
# since it depends on what the caller asked for.
QUIZ_PROMPT_RULES = (
    "Use ONLY the provided numbered sources -- never invent facts. No question's "
    "text may reveal or hint at its own correct answer. For type mcq, provide "
    "exactly 4 distinct, plausible options and set correctAnswer to the letter "
    "(A, B, C, or D) of the correct one. Avoid a stem phrased as \"which of the "
    "following is NOT ...\" or \"which is NOT a feature/part of ...\" unless "
    "every wrong option is wrong for a clear factual reason -- not merely "
    "because the sources happen not to mention it, which would make a real, "
    "correct term look like the answer just for being absent from the notes' "
    "own list. Prefer a positive stem (\"which of the following IS ...\") "
    "instead. For type true_false, set options to "
    "[\"True\", \"False\"] and correctAnswer to \"A\" or \"B\" -- mix true and false "
    "answers across the quiz rather than always picking the same one. For every "
    "other type, correctAnswer is the actual answer text (not a letter) and "
    "options is omitted. For long_answer, scenario, viva and interview questions, "
    "the explanation must list the KEY POINTS a good answer should include (a "
    "short marking guide), not just a single correct sentence. Every question "
    "must test a different idea, concept, or scenario from every other question "
    "in this quiz and from the sources -- no two questions may share the same "
    "underlying concept or scenario setup, even if worded differently. This "
    "applies even to two questions offered as EITHER/OR alternatives for the "
    "same slot (the student answers only ONE) -- they must still be genuinely "
    "different tasks, not the same question in different words. When the "
    "sources keep illustrating the same concept with one example (e.g. a "
    "Shape/Circle/Rectangle class hierarchy), invent a DIFFERENT concrete "
    "example or scenario for each question that needs one, rather than reusing "
    "that same example across multiple questions. Every "
    "question needs a source_index (the number of the source chunk it's "
    "grounded in) and a bloom_level matching exactly the level it was written "
    "for below. Keep each question's own text short -- about 2-3 lines: a "
    "brief scenario (if one is needed) plus one clear task, not a long "
    "multi-paragraph setup. Never write phrases like \"based on the source "
    "text\", \"according to the document/notes\", \"as per the above\", or "
    "\"from the given source\" into the question's own text -- the student "
    "never sees which source chunk a question came from, so these phrases "
    "are meaningless to them; just ask the question directly. Every fact "
    "or technical claim stated as PART OF the question's own premise "
    f"(not just its answer) must itself be technically correct. {MATH_PLAIN_TEXT_RULE} "
    f"{CODE_AND_LIST_FORMATTING_RULE}"
)

# A question's Bloom level is chosen when it's written (here, by the prompt
# below) and only ever checked afterward -- never derived from its "type".
# See bloom.py's module docstring.
#
# Fix round 4, item 4: 'reused_example' rides along in the SAME classifier
# call/schema (no extra AI call) -- see REUSED_EXAMPLE_RULE and
# _classify_questions_with_gemini.
CLASSIFIER_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "level": {"type": "string", "enum": bloom.level_keys()},
                    "reused_example": {"type": "boolean"}
                },
                "required": ["id", "level", "reused_example"]
            }
        }
    },
    "required": ["items"]
}

# Fix round 4, item 4: an Apply/Analyze question is only genuinely testing
# application if its situation is NEW -- bloom.py's own prompt_rules
# already tell the WRITER this ("Put the concept into a NEW situation not
# described in the sources"); this is the matching CHECKER-side rule, so a
# question that quietly reused the sources' own example anyway (e.g. the
# sources illustrate inheritance with "Camera, Phone -> SmartPhone" and
# the question reuses that exact example) gets caught and regenerated,
# the same way a wrong Bloom level does.
APPLY_OR_ANALYZE_LEVELS = frozenset({"apply", "analyze"})

REUSED_EXAMPLE_RULE = (
    "Also set 'reused_example' to true ONLY for a question at Apply or "
    "Analyze level whose situation/scenario reuses the sources' own "
    "specific example names, entities, or scenario instead of inventing a "
    "new one (e.g. the sources illustrate a concept with 'Camera, Phone "
    "-> SmartPhone' and the question reuses that same example) -- that "
    "makes it really just recall, not genuine application/analysis. "
    "Otherwise (every Remember/Understand question, every Evaluate/Create "
    "question, and any Apply/Analyze question that invents its own new "
    "situation) set it to false."
)


# Phase 5E: POST /papers/import-pattern's structured-output schema -- reads
# an old exam paper's layout (sections + the individual questions printed
# in them) back out of Gemini.
PATTERN_IMPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "duration_minutes": {"type": "integer"},
        "total_marks": {"type": "integer"},
        "sections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "instructions": {"type": "string"},
                    "marks_each": {"type": "integer"},
                    "num_questions": {"type": "integer"},
                    "choice": {"type": "string", "enum": list(paper.CHOICE_KINDS)},
                    "attempt": {"type": "integer"}
                },
                "required": ["title", "instructions", "marks_each", "num_questions", "choice"]
            }
        },
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "section": {"type": "string"},
                    "number": {"type": "string"},
                    "option": {"type": "string"},
                    "text": {"type": "string"},
                    "marks": {"type": "integer"},
                    # Fix round 6, item 7: a printed "BT"/"Bloom's Level"
                    # column, read directly instead of re-classified.
                    "bloom_level_hint": {"type": "string", "enum": bloom.level_keys()},
                    # Fix round 6, item 9: a printed "Unit"/"CO" column,
                    # kept as-is (never guessed) for the custom layout
                    # editor and the eventual paper's unit balancing.
                    "unit_hint": {"type": "string"},
                    "co_hint": {"type": "string"}
                },
                "required": ["section", "number", "text", "marks"]
            }
        }
    },
    "required": ["sections", "questions"]
}


# Fix round 8, item 11: the live re-test found 5- and 10-mark questions
# with a one-line correctAnswer -- technically listing the right marking
# points in `marking_scheme` but never actually writing them out as the
# answer text itself, which is what a student/teacher actually reads.
# Scales the minimum expected shape to the marks on offer rather than one
# generic "be thorough" line, which evidently wasn't concrete enough.
def _answer_length_rule(marks: int) -> str:
    if marks <= 2:
        return (
            "The answer can be a short phrase or one sentence -- don't pad it."
        )
    if marks <= 4:
        return (
            f"The answer must be written out in full (not just listed in marking_scheme) "
            f"as {marks // 2 or 1}-{marks} complete sentences, one per marking-scheme point."
        )
    return (
        f"CRITICAL: the answer must be written out in full as a structured, multi-point "
        f"response (not just listed in marking_scheme) that explicitly covers EVERY point "
        f"in the marking scheme as its own sentence or short paragraph -- a one-line or "
        f"single-sentence answer is WRONG for a {marks}-mark question and must never happen. "
        "Use short paragraphs or a numbered/bulleted structure matching the marking scheme's "
        "own points."
    )


def _bloom_level_prompt_block(
    level_counts: dict, marks_by_level: dict = None, paper_kind: str = "written", avoid_verbs: dict = None
) -> str:
    """
    One bullet per requested level with a non-zero count: its label,
    description, prompt_rules, allowed question types and how many to
    write. `marks_by_level` (Phase 5B exam papers only -- a question at
    this level must be worth exactly this many marks) swaps in
    paper.allowed_types_for_slot's marks-aware type list instead of the
    level's full type list, and adds the marks/marking_scheme instruction.

    `avoid_verbs` (Phase 5 fixes from browser testing, item 5 -- exam
    papers only, {level: [verb, ...]}): appends a line telling the model
    not to open a question at that level with one of these verbs, because
    an earlier attempt at this exact slot used one and read as a
    different Bloom level (see _apply_verb_guard). Omitted entirely,
    nothing changes here.
    """
    lines = []
    for key, count in level_counts.items():
        if count <= 0:
            continue
        level = bloom.get_level(key)
        marks = (marks_by_level or {}).get(key)
        if marks is not None:
            allowed = ", ".join(paper.allowed_types_for_slot(key, marks, paper_kind))
            lines.append(
                f"- {level.label} -- write exactly {count} question(s) at this level, "
                f"each worth EXACTLY {marks} marks (a {marks}-mark question needs about a "
                f"{marks}-mark answer -- longer/deeper for more marks). {level.description} "
                f"{level.prompt_rules} Allowed question types: {allowed}. Also return "
                f"marking_scheme: a list of {{point, marks}} key points a full answer needs, "
                f"whose marks add up to EXACTLY {marks} (e.g. a 2-mark question needs 2 points "
                "worth 1 each, or 1 point worth 2; an mcq always has exactly one point worth "
                "all the marks). "
                f"{_answer_length_rule(marks)}"
            )
        else:
            allowed = ", ".join(level.question_types)
            lines.append(
                f"- {level.label} -- write exactly {count} question(s) at this level. "
                f"{level.description} {level.prompt_rules} Allowed question types: {allowed}."
            )
        avoid = (avoid_verbs or {}).get(key)
        if avoid:
            verb_list = ", ".join(f"'{v}'" for v in avoid)
            lines[-1] += (
                f" Avoid opening this question with {verb_list} -- a previous attempt at this "
                f"slot used that wording and read as a different Bloom level, not {level.label}."
            )
    return "\n".join(lines)


def _build_quiz_prompt(
    topic: str, top_pages, level_counts: dict, recent_questions: list = None,
    marks_by_level: dict = None, paper_kind: str = "written", avoid_verbs: dict = None
) -> str:
    """
    `recent_questions` (up to 15 of the user's own previously-saved question
    *texts* for this topic, newest first -- never another user's, and never
    answers/explanations) is handed to the model as extra context on what
    not to repeat; omitted entirely when there's no history yet.
    `marks_by_level`/`paper_kind`/`avoid_verbs` -- see _bloom_level_prompt_block.
    """
    numbered_sources = "\n\n".join(
        f"[{idx}] {page.content}" for idx, (_, page) in enumerate(top_pages, start=1)
    )
    recent_block = ""
    if recent_questions:
        recent_list = "\n".join(f"- {text}" for text in recent_questions)
        recent_block = (
            "\n\nThe following questions were already asked on this topic -- this "
            "list is NOT a source, and none of its facts may be used in your "
            "questions, answers, or marking scheme. Do not repeat or closely "
            f"paraphrase any of these questions already asked on this topic:\n{recent_list}"
        )
    return (
        f"Create a quiz about '{topic}' based on the numbered sources below.\n\n"
        f"{QUIZ_PROMPT_RULES}\n\n"
        f"Bloom's taxonomy levels to write:"
        f"\n{_bloom_level_prompt_block(level_counts, marks_by_level, paper_kind, avoid_verbs)}"
        f"{recent_block}\n\n"
        f"Sources:\n{numbered_sources}"
    )


def _bloom_level_descriptions_block() -> str:
    return "\n".join(f"- {level.key}: {level.description}" for level in bloom.LEVELS)


# Mirrors bloom.py's NO_DIRECT_ANSWER_CONSTRAINT (asked of the writer for
# Apply and above) from the checker's side: even a question phrased with an
# "Apply"/"Analyze"/etc. verb is really no harder than Understand if the
# sources just hand over the answer.
#
# Fix round 5, item 8: the "ready-made plan" clause used to fire whenever
# the sources contained ANY list/checklist touching the question's topic,
# even when the student's actual design task was a different setting/goal
# from that list -- every real document has SOME list near most topics, so
# this reliably downgraded genuine Create questions to Understand (0% of
# two whole papers' Create questions survived the check). It must now only
# fire when the sources hand over the EXACT thing being asked for, not
# merely something related.
CHECKER_DIRECT_ANSWER_RULE = (
    "If the answer is stated directly (or almost word for word) in the "
    "sources, the question is at most Understand, whatever verbs it uses. "
    "For a question that asks the student to design/propose/create "
    "something: downgrade to Understand ONLY if the sources already give "
    "that EXACT same design/plan, ready to copy out as the answer. A "
    "source that merely lists related concepts, steps, or components the "
    "student must creatively combine, reorder, or adapt into a DIFFERENT "
    "design/scenario is NOT a direct answer -- that is still genuine "
    "Create, not Understand."
)


# Fix round 7b, item 1: a thread-local counter (FastAPI runs each sync
# request on its own worker thread) so /generate-quiz can report exactly
# how many times its own pipeline asked Gemini for something in that one
# request -- used only for the timing/diagnostic log at the end of
# generate_ai_quiz, never returned to the client or used for any decision.
_ai_call_counter = threading.local()


def _reset_ai_call_counter() -> None:
    _ai_call_counter.value = 0


def _ai_call_count() -> int:
    return getattr(_ai_call_counter, "value", 0)


def _counted_generate_json(prompt: str, schema: dict) -> dict:
    """
    Thin wrapper around llm.generate_json that also bumps _ai_call_counter --
    counted on every attempt, success or failure, since a call that raised
    llm.LLMUnavailableError still spent a real round trip's worth of time.
    """
    try:
        return llm.generate_json(prompt, schema=schema)
    finally:
        _ai_call_counter.value = _ai_call_count() + 1


def _classify_questions_with_gemini(question_texts: list, top_pages=None):
    """
    Asks Gemini to classify each question's Bloom level independently, from
    the question text alone -- it is never told which level the question was
    written for, since this is a check on that choice, not a source of it.
    `top_pages` (the same numbered sources the questions were generated
    from) lets the checker apply CHECKER_DIRECT_ANSWER_RULE and (Fix round
    4, item 4) REUSED_EXAMPLE_RULE -- whether an Apply/Analyze question
    reused the sources' own example instead of inventing a new situation.
    Both ride along in this ONE call/schema, never a separate AI call.
    Omitted entirely, both rules are simply skipped for that call (there's
    nothing to compare a question's situation against without sources).

    Returns (detected_levels, reused_flags) -- each a list aligned by
    position with `question_texts` (detected_levels entries may be None;
    reused_flags entries are always bool). (None, None) if the whole
    response wasn't shaped as expected (treated the same as
    llm.LLMUnavailableError by the caller: leave the affected questions
    unchecked rather than fail the quiz).
    """
    numbered = "\n".join(f"{i}. {text}" for i, text in enumerate(question_texts, start=1))
    sources_block = ""
    reused_example_instruction = (
        "Every item also needs 'reused_example': false -- no sources were "
        "given to compare a question's situation against."
    )
    if top_pages:
        numbered_sources = "\n\n".join(
            f"[{idx}] {page.content}" for idx, (_, page) in enumerate(top_pages, start=1)
        )
        sources_block = f"\n\n{CHECKER_DIRECT_ANSWER_RULE}\n\nSources:\n{numbered_sources}"
        reused_example_instruction = REUSED_EXAMPLE_RULE
    prompt = (
        "Classify each numbered question below into exactly one Bloom's "
        "taxonomy level, based only on what it asks the student to do. "
        f"The six levels are:\n{_bloom_level_descriptions_block()}\n\n"
        f"{reused_example_instruction}"
        f"{sources_block}\n\n"
        f"Questions:\n{numbered}"
    )
    result = _counted_generate_json(prompt, schema=CLASSIFIER_SCHEMA)

    if not isinstance(result, dict):
        return None, None
    raw_items = result.get("items")
    if not isinstance(raw_items, list):
        return None, None

    detected_by_position = {}
    reused_by_position = {}
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        position, level = entry.get("id"), entry.get("level")
        if isinstance(position, int) and bloom.is_valid_level(level):
            detected_by_position[position] = level
            reused_by_position[position] = bool(entry.get("reused_example"))

    detected_levels = [detected_by_position.get(i) for i in range(1, len(question_texts) + 1)]
    reused_flags = [reused_by_position.get(i, False) for i in range(1, len(question_texts) + 1)]
    return detected_levels, reused_flags


def _generate_and_validate_questions(
    topic: str, top_pages, level_counts: dict, drop_log: list = None, recent_questions: list = None,
    marks_by_level: dict = None, paper_kind: str = "written", avoid_verbs: dict = None
) -> list:
    """
    ONE generate_json call for exactly the levels/counts in `level_counts`
    (the same per-level prompt rules and anti-repeat context as a full
    quiz), validated and cleaned via _validate_quiz_questions. No retry
    loop and no minimum-count threshold -- those belong to "generate a
    whole quiz" (_generate_quiz_with_gemini) alone. Every other caller --
    the mismatch-regeneration and missing-level top-up below, and the
    single-question regenerate endpoint -- wants exactly one shot at
    exactly the slots it asked for, so they all share this instead of
    duplicating the prompt-build-validate sequence. Propagates
    llm.LLMUnavailableError; callers decide how to handle it.

    `marks_by_level`/`paper_kind` (Phase 5B exam papers only): forwarded to
    _build_quiz_prompt/_validate_quiz_questions, and switch the structured-
    output schema to PAPER_QUIZ_SCHEMA (marks/marking_scheme required)
    instead of QUIZ_SCHEMA. Omitted entirely, this behaves exactly as before.
    `avoid_verbs` -- see _bloom_level_prompt_block; forwarded as-is.
    """
    prompt = _build_quiz_prompt(
        topic, top_pages, level_counts, recent_questions, marks_by_level, paper_kind, avoid_verbs
    )
    schema = PAPER_QUIZ_SCHEMA if marks_by_level else QUIZ_SCHEMA
    result = _counted_generate_json(prompt, schema=schema)
    raw_questions = result.get("questions", []) if isinstance(result, dict) else []
    return _validate_quiz_questions(
        raw_questions, len(top_pages), list(level_counts.keys()), drop_log, marks_by_level, paper_kind
    )


def _check_and_fix_bloom_levels(
    questions: list, topic: str, top_pages, drop_log: list = None, recent_questions: list = None,
    marks_by_level: dict = None, paper_kind: str = "written"
) -> list:
    """
    Runs the Bloom level check on `questions` (each already carrying the
    bloom_level it was generated for) and fixes up any disagreement by
    regenerating just those slots once. Mutates and returns `questions`
    with bloom_check/detected_level set on every item. Never raises -- an
    unavailable or malformed checker call just leaves the affected
    questions bloom_check="unchecked" instead of failing the whole quiz.

    `marks_by_level`/`paper_kind` (Phase 5B exam papers only): forwarded to
    the regeneration call so replacements still carry marks/marking_scheme.

    Fix round 4, item 4: a question flagged `reused_example` (Apply/Analyze
    only -- see REUSED_EXAMPLE_RULE) is regenerated through this exact same
    mismatch-and-replace path as a wrong Bloom level, even when its level
    itself was correct -- `q["reused_example"]` records which reason(s)
    applied, but bloom_check/detected_level stay strictly about the level
    check, unchanged from before.
    """
    for q in questions:
        verb_level = bloom.classify_by_verbs(q["question"])["level"]
        if verb_level and verb_level != q["bloom_level"]:
            logger.debug(
                "classify_by_verbs disagrees with intended level (intended=%s, verb=%s): %r",
                q["bloom_level"], verb_level, q["question"][:80]
            )

    try:
        detected_levels, reused_flags = _classify_questions_with_gemini(
            [q["question"] for q in questions], top_pages
        )
    except llm.LLMUnavailableError:
        detected_levels, reused_flags = None, None

    if detected_levels is None:
        for q in questions:
            q["bloom_check"] = "unchecked"
            q["detected_level"] = None
            q["reused_example"] = False
        return questions

    mismatched_indices = []
    for i, q in enumerate(questions):
        detected = detected_levels[i]
        reused = bool(reused_flags[i]) if reused_flags else False
        needs_new_scenario = reused and q["bloom_level"] in APPLY_OR_ANALYZE_LEVELS
        q["reused_example"] = needs_new_scenario

        if detected == q["bloom_level"]:
            q["bloom_check"] = "verified"
            q["detected_level"] = None
        else:
            q["bloom_check"] = "flagged"
            q["detected_level"] = detected

        if detected != q["bloom_level"] or needs_new_scenario:
            mismatched_indices.append(i)

    if not mismatched_indices:
        return questions

    regen_counts = {}
    for i in mismatched_indices:
        level = questions[i]["bloom_level"]
        regen_counts[level] = regen_counts.get(level, 0) + 1

    try:
        regenerated = _generate_and_validate_questions(
            topic, top_pages, regen_counts, drop_log, recent_questions, marks_by_level, paper_kind
        )
    except llm.LLMUnavailableError:
        regenerated = []

    pool_by_level = {}
    for q in regenerated:
        pool_by_level.setdefault(q["bloom_level"], []).append(q)

    replaced_indices = []
    for i in mismatched_indices:
        pool = pool_by_level.get(questions[i]["bloom_level"]) or []
        if pool:
            replacement = pool.pop(0)
            replacement["id"] = questions[i]["id"]
            questions[i] = replacement
            replaced_indices.append(i)
        # else: no usable replacement came back -- keep the original, already flagged.

    if replaced_indices:
        try:
            recheck_levels, recheck_reused = _classify_questions_with_gemini(
                [questions[i]["question"] for i in replaced_indices], top_pages
            )
        except llm.LLMUnavailableError:
            recheck_levels, recheck_reused = None, None

        for position, i in enumerate(replaced_indices):
            if recheck_levels is None:
                questions[i]["bloom_check"] = "unchecked"
                questions[i]["detected_level"] = None
                questions[i]["reused_example"] = False
                continue
            detected = recheck_levels[position]
            reused = bool(recheck_reused[position]) if recheck_reused else False
            questions[i]["reused_example"] = reused and questions[i]["bloom_level"] in APPLY_OR_ANALYZE_LEVELS
            if detected == questions[i]["bloom_level"]:
                questions[i]["bloom_check"] = "verified"
                questions[i]["detected_level"] = None
            else:
                questions[i]["bloom_check"] = "flagged"
                questions[i]["detected_level"] = detected

    return questions


def _apply_verb_guard(
    questions: list, topic: str, top_pages, drop_log: list = None, recent_questions: list = None,
    marks_by_level: dict = None, paper_kind: str = "written"
) -> list:
    """
    Exam papers only (Phase 5 fixes from browser testing, item 5): a cheap
    lexical sanity check run on every freshly-written paper question,
    BEFORE the slower Gemini-based checker in _check_and_fix_bloom_levels
    gets a turn. bloom.classify_by_verbs() catches the writer having
    opened a question with a verb that unambiguously belongs to a
    different level than the slot it was written for -- e.g. "Propose a
    new scheme..." (a Create verb) landing in an Apply slot. A caught
    question is regenerated ONCE, with an extra prompt instruction naming
    the exact verb to avoid (see _bloom_level_prompt_block's avoid_verbs);
    if nothing usable comes back (busy AI, or the replacement doesn't
    survive validation), the original question is kept as-is -- the
    Gemini-based checker downstream still gets a chance to catch/flag it.
    Mutates and returns `questions`.
    """
    mismatches = {}
    for i, q in enumerate(questions):
        verb_hit = bloom.classify_by_verbs(q["question"])
        if verb_hit["level"] and verb_hit["level"] != q["bloom_level"]:
            mismatches.setdefault(q["bloom_level"], []).append((i, verb_hit["matched"]))

    if not mismatches:
        return questions

    for level_key, entries in mismatches.items():
        verbs_to_avoid = sorted({verb for _, verb in entries})
        logger.info(
            "Paper question verb guard: %d question(s) at level '%s' opened with verb(s) %s "
            "typical of a different level -- regenerating once.",
            len(entries), level_key, verbs_to_avoid
        )
        try:
            replacements = _generate_and_validate_questions(
                topic, top_pages, {level_key: len(entries)}, drop_log, recent_questions,
                marks_by_level, paper_kind, avoid_verbs={level_key: verbs_to_avoid}
            )
        except llm.LLMUnavailableError:
            replacements = []

        for (i, _verb), replacement in zip(entries, replacements):
            replacement["id"] = questions[i]["id"]
            questions[i] = replacement

    return questions


NEAR_DUPLICATE_JACCARD_THRESHOLD = 0.5
_WORD_PATTERN = re.compile(r"[a-z0-9]+")


def _normalized_words(text: str) -> set:
    return set(_WORD_PATTERN.findall(text.lower()))


def _jaccard_similarity(text_a: str, text_b: str) -> float:
    words_a = _normalized_words(text_a)
    words_b = _normalized_words(text_b)
    if not words_a or not words_b:
        return 0.0
    return len(words_a & words_b) / len(words_a | words_b)


# Fix round 4, item 3: once a pair's word overlap suggests they MIGHT be
# about the same thing (share at least one real, non-generic term -- see
# _shares_grounding_terms) but weren't already caught by the pure-Jaccard
# check above, their embeddings are compared too -- catches a pair worded
# completely differently but testing the exact same fact (e.g. a
# true/false and an explain-in-your-own-words question both just
# restating "inheritance models an is-a relationship"). Gated behind the
# shared-term check so two genuinely unrelated questions (no shared
# vocabulary at all) never pay for an embedding call or risk a false match.
#
# Fix round 8, item 9: lowered from 0.92 -- real duplicates from the live
# re-test (quiz "why did AI calls drop" Q3/Q6, paper "pure virtual draw/
# render" Q7/Q8) were worded differently enough that their embedding
# similarity never reached the old bar even though they asked the exact
# same thing. 0.92 was effectively "almost the same sentence"; this is
# "same underlying question", which is what this check is actually for.
NEAR_DUPLICATE_EMBEDDING_THRESHOLD = 0.85


def _shares_grounding_terms(text_a: str, text_b: str, min_shared: int = 2) -> bool:
    """
    True if `text_a`/`text_b` share at least `min_shared` real, non-generic
    terms (reusing _grounding_terms' >=4-letter/stopword-filtered
    definition below) -- the gate for the embedding escalation in
    _drop_near_duplicates and the Question Bank save-time check (Fix round
    4, items 3/6). Needs more than just one incidental shared word (e.g.
    two different "water cycle" questions both mentioning "water") --
    that alone is normal for several genuinely different questions on one
    topic, not a sign of duplication; `min_shared` defaults to the same
    bar _is_grounded already uses (GROUNDING_MIN_SHARED_TERMS) for the
    same reason. Two texts under that bar never pay for an embedding
    call, which also means they can never be misjudged a duplicate by one.
    """
    return len(_grounding_terms(text_a) & _grounding_terms(text_b)) >= min_shared


def _drop_near_duplicates(
    questions: list, drop_log: list = None, already_used_texts: list = None, force_pairs=None
) -> list:
    """
    _validate_quiz_questions already drops *exact*-text duplicates; this
    catches near-identical rewordings it wouldn't. Two checks, either one
    enough to drop the LATER of a pair -- the caller's existing top-up
    mechanism (_top_up_missing_levels) naturally refills whichever level
    that leaves short:

      1. Word-overlap (Jaccard similarity on normalized text) at or above
         NEAR_DUPLICATE_JACCARD_THRESHOLD -- catches near-identical wording.
      2. Embedding similarity at or above NEAR_DUPLICATE_EMBEDDING_THRESHOLD
         (Fix round 4, item 3), for a pair that shares at least one real
         term but didn't already trip check 1 -- catches two completely
         differently-worded questions that are nonetheless asking the
         exact same thing. Computed from ONE batch embed call for the
         whole quiz (never one call per pair), and only made at all if at
         least one pair actually needs it; a busy embedding service just
         means that escalation is skipped, same as the Jaccard-only
         behaviour before this fix existed.

    `already_used_texts` (Fix round 5, item 5): question texts already
    placed elsewhere in the SAME paper (earlier generation groups/slots) --
    checked the exact same two-stage way, so a near-duplicate of an
    earlier group's question is caught here too, not just within this one
    batch. These texts are never themselves dropped (they're already
    committed); they only ever block a question in `questions`.

    `force_pairs` (Fix round 8, item 9): a set of 0-based (i, j) index
    pairs into `questions` that always get the embedding check, even
    without shared vocabulary -- used for a paper's EITHER/OR alternative
    slots (generate_paper_body's _either_or_force_pairs), since the
    teacher only ever uses ONE of the two, so they need to be genuinely
    different questions even when worded with no overlapping terms at all
    (e.g. one phrased as a diagram task, the other as a design-choice
    question, both really asking about the same override).
    """
    texts = [q["question"] for q in questions]
    extra_texts = already_used_texts or []
    n = len(questions)
    m = len(extra_texts)
    all_texts = texts + extra_texts
    force_pairs = force_pairs or ()

    jaccard_by_pair = {}
    candidate_pairs = []
    for i in range(n):
        for j in range(i + 1, n + m):
            jaccard = _jaccard_similarity(all_texts[i], all_texts[j])
            jaccard_by_pair[(i, j)] = jaccard
            if jaccard < NEAR_DUPLICATE_JACCARD_THRESHOLD and (
                _shares_grounding_terms(all_texts[i], all_texts[j]) or (i, j) in force_pairs
            ):
                candidate_pairs.append((i, j))

    embedding_similarity = {}
    if candidate_pairs:
        try:
            vectors = embeddings.embed_documents(all_texts)
            for i, j in candidate_pairs:
                embedding_similarity[(i, j)] = float(vectors[i] @ vectors[j])
        except embeddings.EmbeddingServiceBusyError:
            pass

    def _is_duplicate_pair(i, j):
        if jaccard_by_pair[(i, j)] >= NEAR_DUPLICATE_JACCARD_THRESHOLD:
            return True
        return embedding_similarity.get((i, j), 0.0) >= NEAR_DUPLICATE_EMBEDDING_THRESHOLD

    dropped_indices = set()
    for i in range(n):
        if i in dropped_indices:
            continue

        for k in range(m):
            if _is_duplicate_pair(i, n + k):
                dropped_indices.add(i)
                if drop_log is not None:
                    drop_log.append("too similar to a question already used elsewhere in this paper")
                break
        if i in dropped_indices:
            continue

        for j in range(i + 1, n):
            if j in dropped_indices:
                continue
            if _is_duplicate_pair(i, j):
                dropped_indices.add(j)
                if drop_log is not None:
                    drop_log.append("too similar to another question in this quiz")

    return [q for idx, q in enumerate(questions) if idx not in dropped_indices]


def _either_or_force_pairs(questions: list, slot_windows: list) -> set:
    """
    Fix round 8, item 9: 0-based (i, j) index pairs into `questions` whose
    questions were written for the two alternative slots of the same
    EITHER/OR pair (paper.py's "Answer EITHER (a) OR (b)" convention --
    same slot.number, options "a" and "b") -- passed as _drop_near_duplicates'
    `force_pairs` so these are always compared for a near-duplicate, even
    when worded differently enough to dodge the normal shared-vocabulary
    gate. A real re-test failure (paper 12(a) vs 12(b), both a Shape-
    hierarchy abstraction/inheritance/polymorphism design question) was
    exactly this: two alternatives a student picks only ONE of ended up
    being the same task in different words.

    `slot_windows` is the SAME (slot, window) list _build_quiz_prompt's
    numbered sources were built from, so a question's 1-based
    source_index maps straight back to the slot it was written for.
    """
    slot_by_source_index = {
        idx: slot for idx, (slot, _window) in enumerate(slot_windows, start=1)
    }
    option_index_by_number = {"a": {}, "b": {}}
    for q_idx, q in enumerate(questions):
        slot = slot_by_source_index.get(q.get("source_index"))
        if slot is None or slot.option not in ("a", "b"):
            continue
        option_index_by_number[slot.option][slot.number] = q_idx

    return {
        (min(a_idx, b_idx), max(a_idx, b_idx))
        for number, a_idx in option_index_by_number["a"].items()
        if (b_idx := option_index_by_number["b"].get(number)) is not None
    }


# Phase 5B quality fix: a paper question must actually be grounded in the
# ONE source window it was written for -- caught a real failure where a
# slot labelled against one document ended up asking about a completely
# different topic (symmetric/asymmetric encryption on a CRC/Hamming-only
# document). Simple lexical overlap, not a semantic check: deliberately
# cheap and deterministic, no extra embedding/LLM call per question.
GROUNDING_MIN_SHARED_TERMS = 2
# Common words long enough to survive the >=4-letter filter below but
# useless as grounding evidence (generic instruction/question vocabulary
# rather than source-specific facts).
_GROUNDING_STOPWORDS = frozenset({
    "what", "which", "that", "this", "these", "those", "with", "from",
    "into", "about", "over", "after", "before", "between", "during",
    "each", "some", "any", "all", "most", "more", "other", "same", "such",
    "also", "using", "used", "according", "based", "explain", "explains",
    "describe", "describes", "define", "defines", "identify", "identifies",
    "discuss", "discusses", "compare", "compares", "contrast", "contrasts",
    "evaluate", "evaluates", "analyze", "analyzes", "design", "designs",
    "propose", "proposes", "student", "students", "question", "answer",
    "source", "sources", "text", "following", "above", "below", "exam",
    "marks", "point", "points", "scheme",
})


def _grounding_terms(text: str) -> set:
    return {
        w for w in _normalized_words(text)
        if len(w) >= 4 and w not in _GROUNDING_STOPWORDS
    }


def _is_grounded(question: dict, window) -> bool:
    """
    True if `question`'s own text + correct answer share at least
    GROUNDING_MIN_SHARED_TERMS non-generic terms (4+ letters) with the
    specific source window it was written for. Never raises -- an empty/
    missing window or question text just fails the check (not grounded).
    """
    combined = f"{question.get('question', '')} {question.get('correctAnswer', '')}"
    question_terms = _grounding_terms(combined)
    source_terms = _grounding_terms(getattr(window, "content", "") or "")
    return len(question_terms & source_terms) >= GROUNDING_MIN_SHARED_TERMS


def _filter_grounded(questions: list, slot_windows: list, drop_log: list = None) -> list:
    """
    Drops any question whose self-reported source_index points at a window
    (within `slot_windows`, the SAME list _build_quiz_prompt's numbered
    sources were built from) it isn't actually grounded in -- see
    _is_grounded. _validate_quiz_questions already guarantees source_index
    is a valid 1-based index into that same list, so every question here
    has a real window to check against. Dropped questions are logged as
    "not grounded in the slot's document" so the caller's existing top-up
    mechanism naturally refills whichever slot that leaves empty.
    """
    kept = []
    for q in questions:
        window = slot_windows[q["source_index"] - 1][1]
        if _is_grounded(q, window):
            kept.append(q)
        elif drop_log is not None:
            drop_log.append("not grounded in the slot's document")
    return kept


def _filter_grounded_in_any(questions: list, top_pages, drop_log: list = None) -> list:
    """
    Fix round 8, item 10: the Quiz Builder's own, more lenient grounding
    check. A paper's _filter_grounded above checks a question against the
    ONE window it was deliberately written for (paper generation assigns
    each slot its own non-overlapping source window); a quiz question is
    instead written from a topic's several retrieved chunks at once, and
    source_index is just the model's own best guess at which one it
    mainly used -- not a precise assignment worth dropping a question over
    if it's slightly off. So this checks a question's answer against the
    COMBINED vocabulary of every chunk retrieved for the quiz's topic,
    catching the case the live re-test actually hit (an answer giving a
    specific reason/mechanism none of the retrieved sources state at all --
    e.g. "why did AI calls drop from 9 to 5?" when the slides only give
    the two numbers) without being so strict it drops a fine question over
    a merely-approximate source_index.
    """
    combined_terms = set()
    for _, page in top_pages:
        combined_terms |= _grounding_terms(getattr(page, "content", "") or "")

    kept = []
    for q in questions:
        combined = f"{q.get('question', '')} {q.get('correctAnswer', '')}"
        if len(_grounding_terms(combined) & combined_terms) >= GROUNDING_MIN_SHARED_TERMS:
            kept.append(q)
        elif drop_log is not None:
            drop_log.append("not grounded in the retrieved sources")
    return kept


# Fix round 5 follow-up, item 1: the Bloom-level classifier check and the
# answer-key/quality check used to be two separate AI calls per pass (a
# mid_sem_50 paper, 14 questions, made ~18 classifier calls plus ~9
# answer-key calls on top of ~18 question-writing calls -- 45 total).
# Asking Gemini to do BOTH jobs in the SAME response, on the SAME
# question list, cuts that to one combined call per pass -- see
# _check_quality_and_bloom_levels, the merged replacement for the old,
# separate _check_and_fix_bloom_levels/_check_answer_keys pair (paper
# generation only; the plain Quiz Builder still uses the classifier-only
# check alone, unchanged, since it never had an answer-key check to begin
# with).
QUALITY_CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "level": {"type": "string", "enum": bloom.level_keys()},
                    "reused_example": {"type": "boolean"},
                    "verdict": {
                        "type": "string",
                        "enum": ["ok", "wrong_answer", "circular", "unsupported", "mismatched"]
                    },
                    "reason": {"type": "string"},
                    "corrected_answer": {"type": "string"},
                    "corrected_marking_scheme": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "point": {"type": "string"},
                                "marks": {"type": "integer"}
                            },
                            "required": ["point", "marks"]
                        }
                    }
                },
                "required": ["id", "level", "reused_example", "verdict", "reason"]
            }
        }
    },
    "required": ["items"]
}

ANSWER_KEY_CHECK_INSTRUCTIONS = (
    "CHECK 2 -- answer key and quality: also check its answer/marking "
    "scheme against the numbered source it names, and check the "
    "question's own quality. Report exactly one verdict per question:\n"
    "- \"ok\": the answer and marking scheme are correct, complete, and "
    "technically accurate against that source (exact terms, correct code/"
    "syntax, matches the source's own examples); the question is not "
    "circular; the stem matches what the answer actually answers; and "
    "every option/fact it relies on is actually covered in that source.\n"
    "- \"wrong_answer\": the answer or marking scheme is incomplete or "
    "technically wrong -- this INCLUDES an answer too short to actually "
    "cover every point in its own marking_scheme (e.g. a single line or "
    "sentence for a 5+ mark question, when the marking scheme lists "
    "several points) even if every point it DOES mention is correct -- "
    "also return corrected_answer (and corrected_marking_scheme if marks "
    "were given) with the fix, writing the fix out in full, covering "
    "every marking-scheme point as its own sentence, never just a list. "
    "If the ORIGINAL answer already contains code, keep that code exactly "
    "as written (every quote mark, operator, and character) in "
    "corrected_answer -- never retype, reformat, or paraphrase it.\n"
    "- \"circular\": the answer just repeats/rephrases the question's own "
    "stem instead of actually answering it.\n"
    "- \"unsupported\": the question asks about a fact, term, or option "
    "the named source never actually covers -- this INCLUDES asking for a "
    "reason, cause, or mechanism (e.g. 'what optimization caused this "
    "number to change?') when the source only states the outcome/numbers "
    "themselves and never actually explains why/how, AND a question stem "
    "that states a technically WRONG premise as if it were true (e.g. "
    "'the compiler resolves the call at execution time' -- backwards for "
    "a virtual/dynamic call) even if the actual answer/options are "
    "otherwise fine -- a wrong premise can't be fixed with just a "
    "corrected_answer, so drop it instead.\n"
    "- \"mismatched\": the stem asks one thing but the answer/options "
    "address something else.\n"
    "Only \"wrong_answer\" needs corrected_answer/corrected_marking_scheme -- "
    "leave them out for every other verdict."
)


def _build_quality_check_prompt(questions: list, top_pages) -> str:
    numbered_sources = "\n\n".join(
        f"[{idx}] {page.content}" for idx, (_, page) in enumerate(top_pages, start=1)
    )
    entries = []
    for i, q in enumerate(questions, start=1):
        lines = [f"{i}. (grounded in source [{q.get('source_index', '?')}]) {q['question']}"]
        lines.append(f"Answer: {q.get('correctAnswer', '')}")
        if q.get("options"):
            lines.append(f"Options: {', '.join(q['options'])}")
        if q.get("marking_scheme"):
            scheme_text = "; ".join(
                f"{p.get('point', '')} ({p.get('marks', 0)} marks)" for p in q["marking_scheme"]
            )
            lines.append(f"Marking scheme: {scheme_text}")
        entries.append("\n".join(lines))
    return (
        "For each numbered question below, do TWO independent checks.\n\n"
        "CHECK 1 -- Bloom's taxonomy level: classify what the question "
        "actually asks the student to do into exactly one of these six "
        f"levels, based only on the question's own text (never the level "
        f"it was supposedly written for):\n{_bloom_level_descriptions_block()}\n\n"
        f"{REUSED_EXAMPLE_RULE}\n\n{CHECKER_DIRECT_ANSWER_RULE}\n\n"
        f"{ANSWER_KEY_CHECK_INSTRUCTIONS}\n\n"
        f"Sources:\n{numbered_sources}\n\n"
        "Questions:\n\n" + "\n\n".join(entries)
    )


def _run_quality_check(questions: list, top_pages):
    """
    ONE batched call -- see QUALITY_CHECK_SCHEMA. Returns {position
    (1-based): entry} on a well-shaped response, or None if the response
    wasn't shaped as expected. Propagates llm.LLMUnavailableError;
    callers decide how to handle it (same contract the old classifier/
    answer-key checks had separately).
    """
    result = _counted_generate_json(_build_quality_check_prompt(questions, top_pages), schema=QUALITY_CHECK_SCHEMA)
    if not isinstance(result, dict):
        return None
    raw_items = result.get("items")
    if not isinstance(raw_items, list):
        return None
    return {
        entry["id"]: entry for entry in raw_items
        if isinstance(entry, dict) and isinstance(entry.get("id"), int)
    }


def _apply_answer_key_fix(q: dict, entry: dict) -> None:
    corrected_answer = entry.get("corrected_answer")
    if isinstance(corrected_answer, str) and corrected_answer.strip():
        q["correctAnswer"] = corrected_answer
    corrected_scheme = entry.get("corrected_marking_scheme")
    if isinstance(corrected_scheme, list) and corrected_scheme:
        cleaned = [
            {"point": p.get("point", ""), "marks": p.get("marks", 0)}
            for p in corrected_scheme if isinstance(p, dict)
        ]
        if cleaned and (q.get("marks") is None or sum(p["marks"] for p in cleaned) == q["marks"]):
            q["marking_scheme"] = cleaned


def _apply_quality_verdict(q: dict, entry: dict, drop_log: list = None) -> tuple:
    """
    Applies ONE _run_quality_check result entry to `q` in place -- the
    answer-key verdict (fixing a wrong answer, or logging why a circular/
    unsupported/mismatched question should be dropped) and, for anything
    not dropped, the Bloom-level fields (bloom_check/detected_level/
    reused_example). Returns (keep, mismatched): `keep` is False if `q`
    should be dropped (the caller excludes it, same as the old
    _check_answer_keys did); `mismatched` is True if the detected level
    disagrees with the intended one, or a flagged reused_example applies
    (the caller's regenerate-once logic, same as the old
    _check_and_fix_bloom_levels).
    """
    verdict = entry.get("verdict") if entry else None
    if verdict == "wrong_answer":
        _apply_answer_key_fix(q, entry)
    elif verdict in ("circular", "unsupported", "mismatched"):
        if drop_log is not None:
            drop_log.append(f"answer-key check ({verdict}): {entry.get('reason') or verdict}")
        return False, False

    detected = entry.get("level") if entry else None
    if not (detected and bloom.is_valid_level(detected)):
        detected = None
    reused = bool(entry.get("reused_example")) if entry else False
    q["reused_example"] = reused and q["bloom_level"] in APPLY_OR_ANALYZE_LEVELS

    if detected is None:
        q["bloom_check"] = "unchecked"
        q["detected_level"] = None
    elif detected == q["bloom_level"]:
        q["bloom_check"] = "verified"
        q["detected_level"] = None
    else:
        q["bloom_check"] = "flagged"
        q["detected_level"] = detected

    mismatched = (detected is not None and detected != q["bloom_level"]) or q["reused_example"]
    return True, mismatched


def _check_quality_and_bloom_levels(
    questions: list, topic: str, top_pages, drop_log: list = None, recent_questions: list = None,
    marks_by_level: dict = None, paper_kind: str = "written"
) -> list:
    """
    Paper-generation's merged replacement for the old _check_and_fix_
    bloom_levels + _check_answer_keys pair (Fix round 5 follow-up, item
    1): ONE call checks both the Bloom level and the answer key/quality
    of every question in `questions`, drops whatever the answer-key half
    says to drop, and regenerates-once-then-flags whatever the Bloom-
    level half disagrees with (recheck included) -- exactly the same
    behaviour as before, just issued as one call per pass instead of two.
    Never raises -- a busy/malformed response just leaves every question
    unchecked/unverified rather than failing the batch.
    """
    if not questions:
        return questions

    try:
        checked = _run_quality_check(questions, top_pages)
    except llm.LLMUnavailableError:
        checked = None

    if checked is None:
        for q in questions:
            q["bloom_check"] = "unchecked"
            q["detected_level"] = None
            q["reused_example"] = False
        return questions

    kept = []
    mismatched_indices = []
    for position, q in enumerate(questions, start=1):
        keep, mismatched = _apply_quality_verdict(q, checked.get(position), drop_log)
        if not keep:
            continue
        kept.append(q)
        if mismatched:
            mismatched_indices.append(len(kept) - 1)

    if not mismatched_indices:
        return kept

    regen_counts = {}
    for i in mismatched_indices:
        level = kept[i]["bloom_level"]
        regen_counts[level] = regen_counts.get(level, 0) + 1

    try:
        regenerated = _generate_and_validate_questions(
            topic, top_pages, regen_counts, drop_log, recent_questions, marks_by_level, paper_kind
        )
    except llm.LLMUnavailableError:
        regenerated = []

    pool_by_level = {}
    for q in regenerated:
        pool_by_level.setdefault(q["bloom_level"], []).append(q)

    replaced_indices = []
    for i in mismatched_indices:
        pool = pool_by_level.get(kept[i]["bloom_level"]) or []
        if pool:
            replacement = pool.pop(0)
            replacement["id"] = kept[i]["id"]
            kept[i] = replacement
            replaced_indices.append(i)
        # else: no usable replacement came back -- keep the original, already flagged.

    if not replaced_indices:
        return kept

    try:
        recheck = _run_quality_check([kept[i] for i in replaced_indices], top_pages)
    except llm.LLMUnavailableError:
        recheck = None

    drop_set = set()
    for position, i in enumerate(replaced_indices, start=1):
        entry = recheck.get(position) if recheck else None
        keep, _ = _apply_quality_verdict(kept[i], entry, drop_log)
        if not keep:
            drop_set.add(i)

    if drop_set:
        kept = [q for i, q in enumerate(kept) if i not in drop_set]

    return kept


class RegisterRequest(BaseModel):
    username: str
    password: str

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str) -> str:
        if not USERNAME_PATTERN.fullmatch(value):
            raise ValueError(
                "Username must be 3-30 characters and contain only letters, numbers, or underscores."
            )
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        if len(value) < 8:
            raise ValueError("Password must be at least 8 characters long.")
        if not re.search(r"[A-Z]", value):
            raise ValueError("Password must contain at least one uppercase letter.")
        if not re.search(r"[a-z]", value):
            raise ValueError("Password must contain at least one lowercase letter.")
        if not re.search(r"[0-9]", value):
            raise ValueError("Password must contain at least one number.")
        if not PASSWORD_SPECIAL_CHAR_PATTERN.search(value):
            raise ValueError("Password must contain at least one special character.")
        return value


class SummarizeRequest(BaseModel):
    # Fix round 3, item 3: exactly one of these two modes is used --
    # `book_id` set means "Choose a document" (optional `topic` narrows it
    # to a unit/topic within that document); otherwise `text` is the
    # "Paste text" mode. Both optional at the model level so a request
    # missing one isn't rejected before the handler can give the right
    # "please paste/choose" message instead of a generic 422.
    text: str | None = None
    book_id: int | None = None
    topic: str | None = None


class FlashcardsRequest(BaseModel):
    topic: str


# Fix round 3, item 2: Beginner / Intermediate / Advanced, default
# Intermediate -- changes the depth and wording of the Tutor's
# explanation (see _tutor_system_instruction). Nothing else reads this.
TUTOR_LEVELS = ["beginner", "intermediate", "advanced"]
DEFAULT_TUTOR_LEVEL = "intermediate"


class TutorRequest(BaseModel):
    question: str
    level: str = DEFAULT_TUTOR_LEVEL


# -----------------------------
# ROOT ROUTE
# -----------------------------
@app.api_route("/", methods=["GET", "HEAD"])
def read_root(request: Request):
    # Render's own probe (and some uptime monitors) send HEAD / -- a plain
    # @app.get only registers GET, so HEAD got a 405 and was misread as
    # "down". HEAD never has a body by definition; the content below is
    # only ever sent for a real GET.
    if request.method == "HEAD":
        return Response(status_code=200)

    return {
        "message": "AI Teacher Assistant Backend Running"
    }


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """
    Fix round 7, item 5: a browser visiting this API's own bare URL (e.g.
    while checking it's up) automatically requests this regardless of any
    HTML -- there is none here, this is a JSON API -- which otherwise
    just 404s on every single visit. A real icon would be pointless (no
    browser chrome ever shows it for a JSON response); 204 No Content
    just stops the 404 noise.
    """
    return Response(status_code=204)


# -----------------------------
# PING (uptime monitor)
# -----------------------------
@app.api_route("/ping", methods=["GET", "HEAD"])
def ping(request: Request):
    """
    For an external uptime monitor -- deliberately makes no database or
    storage call, so pinging it on a schedule never keeps a paused-when-
    idle Neon branch (or Supabase project) awake the way hitting /health
    on a schedule would. Not rate-limited (see /health, same reasoning).
    Use /health instead when you actually need to know the database/
    storage/AI-provider state.

    Answers HEAD as well as GET -- UptimeRobot's free monitor (and
    others) default to HEAD, which a plain @app.get route doesn't accept
    (405), misreading a perfectly healthy backend as down.
    """
    if request.method == "HEAD":
        return Response(status_code=200)
    return {"ok": True}


# -----------------------------
# HEALTH CHECK
# -----------------------------
@app.get("/health")
def health_check(db: Session = Depends(get_db)):
    # A cheap SELECT 1 on every call (not just the startup flags below) --
    # catches a database that was reachable at startup but has since gone
    # away (a dropped connection, a Neon branch's compute suspended again),
    # which is exactly the kind of thing a load balancer's health check
    # exists to notice. Never raises: a failed query just reports itself
    # as unreachable rather than 500ing the health check.
    database_reachable = False
    try:
        db.execute(text("SELECT 1"))
        database_reachable = True
    except Exception:
        logger.exception("Health check: database SELECT 1 failed")

    ready = app_state["models_ready"] and app_state["database_ready"] and database_reachable

    return {
        "status": "Server is healthy" if ready else "Server is starting up",
        "models_ready": app_state["models_ready"],
        "database_ready": app_state["database_ready"],
        "database_reachable": database_reachable,
        # Which backend/provider, never a key or connection string.
        "storage_backend": (get_env("STORAGE_BACKEND", "local") or "local").lower(),
        "llm": llm.provider_status(),
        "embedding_provider": embeddings._provider(),
    }


# -----------------------------
# REGISTER
# -----------------------------
@app.post("/register")
@limiter.limit("10/minute")
def register(request: Request, payload: RegisterRequest, db: Session = Depends(get_db)):
    # Username/password format is validated by RegisterRequest's own field
    # validators (422 on a bad username or weak password, Fix item 6) --
    # what's left here is the one check that needs the database.
    existing_user = db.query(User).filter(
        User.username == payload.username
    ).first()

    if existing_user:

        raise HTTPException(
            status_code=400,
            detail="Username already exists"
        )

    hashed_password = hash_password(payload.password)

    new_user = User(
        username=payload.username,
        password=hashed_password
    )

    db.add(new_user)
    db.commit()

    return {
        "message": "User registered successfully"
    }


# -----------------------------
# LOGIN
# -----------------------------
@app.post("/login")
@limiter.limit("10/minute")
def login(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db)
):

    user = db.query(User).filter(
        User.username == form_data.username
    ).first()

    if not user or not verify_password(form_data.password, user.password):

        raise HTTPException(
            status_code=401,
            detail="Invalid username or password"
        )

    token = create_access_token(
        data={"sub": user.username}
    )

    return {
        "access_token": token,
        "token_type": "bearer"
    }


# -----------------------------
# REFRESH TOKEN
# -----------------------------
@app.post("/refresh-token")
@limiter.limit("10/minute", key_func=_user_rate_limit_key)
def refresh_token(
    request: Request,
    current_user: User = Depends(get_current_user)
):
    # get_current_user already rejects a missing/invalid/expired token with
    # a 401 before this body ever runs -- "Stay logged in" simply can't
    # extend a session that's already gone.
    token = create_access_token(
        data={"sub": current_user.username}
    )

    return {
        "access_token": token,
        "token_type": "bearer"
    }


# -----------------------------
# DOCUMENT UPLOAD (+ OCR)
# -----------------------------
def _validate_document_upload(file: UploadFile) -> str:
    """Returns the validated extension, or raises an HTTPException."""
    ext = os.path.splitext(file.filename or "")[1].lower()

    if ext not in ALLOWED_UPLOAD_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file extension '{ext}'. Allowed: {', '.join(sorted(ALLOWED_UPLOAD_EXTENSIONS))}"
        )

    file.file.seek(0, os.SEEK_END)
    file_size = file.file.tell()
    file.file.seek(0)

    if file_size > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds maximum allowed size of {MAX_UPLOAD_MB:g} MB"
        )

    return ext


def _validate_image_uploads(image_files: list) -> None:
    if len(image_files) > MAX_OCR_PAGES:
        raise HTTPException(
            status_code=400,
            detail=f"Too many images ({len(image_files)}); the limit is {MAX_OCR_PAGES} per document."
        )

    for f in image_files:
        ext = os.path.splitext(f.filename or "")[1].lower()
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported image extension '{ext}'. Allowed: {', '.join(sorted(ALLOWED_IMAGE_EXTENSIONS))}"
            )

        f.file.seek(0, os.SEEK_END)
        size = f.file.tell()
        f.file.seek(0)
        if size > MAX_IMAGE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Image '{f.filename}' exceeds the maximum allowed size of {MAX_IMAGE_MB:g} MB"
            )


@app.post("/upload-book", status_code=202)
def upload_book(
    file: UploadFile = File(None),
    files: list[UploadFile] = File(None),
    review_ocr: bool = Form(True),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    # A single traditional document goes in "file"; one or more page images
    # (a scan, phone photos of handwritten notes, etc. -- OCR'd as one
    # document, in the order sent) go in "files". Exactly one of the two.
    image_files = [f for f in (files or []) if f and f.filename]
    has_document = bool(file and file.filename)

    if has_document and image_files:
        raise HTTPException(status_code=400, detail="Send either 'file' or 'files', not both.")

    if image_files:
        kind = "images"
        _validate_image_uploads(image_files)
        book_name = image_files[0].filename
    elif has_document:
        kind = "document"
        book_name = file.filename
        ext = _validate_document_upload(file)
    else:
        raise HTTPException(
            status_code=400,
            detail="No file provided. Send a document as 'file' or one or more images as 'files'."
        )

    new_book = Book(name=book_name, user_id=current_user.id, status="processing", review_ocr=review_ocr)
    db.add(new_book)
    db.flush()  # assigns new_book.id, needed for the storage keys below

    try:
        if kind == "images":
            saved_keys = []
            for index, f in enumerate(image_files, start=1):
                image_ext = os.path.splitext(f.filename or "")[1].lower()
                key = _original_image_key(current_user.id, new_book.id, index, image_ext)
                f.file.seek(0)
                storage.storage.save(key, f.file, content_type=mimetypes.guess_type(f.filename or "")[0])
                saved_keys.append(key)
        else:
            key = _original_document_key(current_user.id, new_book.id, ext)
            file.file.seek(0)
            storage.storage.save(key, file.file, content_type=_DOCUMENT_CONTENT_TYPES.get(ext))
            saved_keys = [key]
    except Exception:
        db.rollback()
        logger.exception("Failed to save uploaded file(s) for '%s' to storage", book_name)
        raise HTTPException(status_code=500, detail="Failed to save the uploaded document.")

    db.commit()
    db.refresh(new_book)

    jobs.submit_processing_job(new_book.id, kind, saved_keys, book_name, review_ocr)

    # In production this job runs on a worker thread and is still
    # "processing" by the time we get here. In tests (jobs.JOBS_SYNC=True)
    # it just ran inline on a separate session -- refresh so the response
    # (and tests asserting against it) reflect the real outcome either way.
    db.refresh(new_book)

    return {"book_id": new_book.id, "status": new_book.status}


# -----------------------------
# GET ALL BOOKS
# -----------------------------
def _book_summary(book: Book) -> dict:
    return {
        "id": book.id,
        "name": book.name,
        "status": book.status,
        "error": book.error,
        "source_type": book.source_type,
        "pages_total": book.pages_total,
        "pages_done": book.pages_done,
        "created_at": book.created_at.isoformat() if book.created_at else None
    }


@app.get("/books")
def get_books(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):

    books = db.query(Book).filter(Book.user_id == current_user.id).all()

    return [_book_summary(book) for book in books]


def _get_owned_book_or_404(db: Session, book_id: int, user_id: int) -> Book:
    book = db.query(Book).filter(
        Book.id == book_id,
        Book.user_id == user_id
    ).first()

    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    return book


# -----------------------------
# BOOK PROCESSING STATUS
# -----------------------------
@app.get("/books/{book_id}/status")
def get_book_status(
    book_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    book = _get_owned_book_or_404(db, book_id, current_user.id)

    return {
        "id": book.id,
        "name": book.name,
        "status": book.status,
        "error": book.error,
        "pages_total": book.pages_total,
        "pages_done": book.pages_done,
        "source_type": book.source_type
    }


# -----------------------------
# RETRY FAILED PROCESSING
# -----------------------------
@app.post("/books/{book_id}/retry", status_code=202)
def retry_book(
    book_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    book = _get_owned_book_or_404(db, book_id, current_user.id)

    if book.status != "failed":
        raise HTTPException(status_code=400, detail="Only a failed document can be retried.")

    sources = _find_original_sources(current_user.id, book_id)
    if not sources:
        raise HTTPException(
            status_code=400,
            detail="The original uploaded file is no longer available. Please upload it again."
        )
    kind, storage_keys = sources

    book.status = "processing"
    book.error = None
    book.pages_total = 0
    book.pages_done = 0
    # Reset so the frontend's "reading pages" vs "processing chunks" phase
    # detection (source_type is still null while OCR/extraction runs) isn't
    # confused by a stale value left over from the failed attempt.
    book.source_type = None
    db.commit()

    jobs.submit_processing_job(book.id, kind, storage_keys, book.name, book.review_ocr)
    db.refresh(book)

    return {"book_id": book.id, "status": book.status}


# -----------------------------
# ORIGINAL FILE DOWNLOAD/VIEW
# -----------------------------
_DOCUMENT_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".ppt": "application/vnd.ms-powerpoint",
    ".txt": "text/plain",
    ".md": "text/markdown",
}
# Browsers can render these inline (PDF in an <iframe>/<object>, images
# directly); everything else (docx/pptx/doc/ppt/txt/md) can't be displayed
# in-browser, so it's served as an attachment for a "Download original" button.
_INLINE_FILE_EXTENSIONS = {".pdf"} | ALLOWED_IMAGE_EXTENSIONS


def _resolve_original_file_key(user_id: int, book_id: int) -> str:
    """
    Locates the single original file's storage key to stream for GET
    /books/{id}/file, 404ing if it isn't actually there -- _find_original_
    sources only ever returns keys under this exact book's own prefix
    (storage.list_prefix can't return anything else), so there's no
    separate path-containment check needed here the way there was when
    this read straight off disk. A book uploaded as several page images
    (a multi-photo scan) has no single "original file" to serve, so that
    case 404s too -- its pages/text are still reachable via GET
    /books/{id}/pages and /books/{id}/pages/{n}/image.
    """
    sources = _find_original_sources(user_id, book_id)
    if not sources:
        raise HTTPException(status_code=404, detail="The original file is no longer available.")

    kind, keys = sources
    if kind == "images" and len(keys) != 1:
        raise HTTPException(status_code=404, detail="This document has no single original file to open.")

    key = keys[0]
    if not storage.storage.exists(key):
        raise HTTPException(status_code=404, detail="File not found")

    return key


@app.get("/books/{book_id}/file")
def get_book_file(
    book_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    book = _get_owned_book_or_404(db, book_id, current_user.id)
    key = _resolve_original_file_key(current_user.id, book_id)

    ext = os.path.splitext(key)[1].lower()
    content_type = (
        _DOCUMENT_CONTENT_TYPES.get(ext)
        or mimetypes.guess_type(key)[0]
        or "application/octet-stream"
    )
    disposition = "inline" if ext in _INLINE_FILE_EXTENSIONS else "attachment"
    default_name = os.path.basename(key)
    safe_name = re.sub(r"[^A-Za-z0-9 ._-]", "", book.name or default_name).strip() or default_name
    headers = {"Content-Disposition": f'{disposition}; filename="{safe_name}"'}

    # Local: a real path, so FileResponse (Range requests, conditional
    # caching) -- same as before this moved behind the storage interface.
    # S3: no such path, so stream the object body straight through.
    local_path = storage.storage.local_path(key)
    if local_path is not None:
        return FileResponse(local_path, media_type=content_type, headers=headers)
    return StreamingResponse(storage.storage.open(key), media_type=content_type, headers=headers)


MAX_PAGE_TEXT_CHARS = 20000
# review_status values that don't block indexing -- a page needing a human
# look is "needs_review"; everything else (never needed OCR, or a human
# already signed off on it) is fine to chunk/embed as-is.
_APPROVED_REVIEW_STATUSES = ("auto_approved", "approved")


class PageTextUpdateRequest(BaseModel):
    extracted_text: str


ROTATE_DIRECTIONS = ("left", "right")


class RotatePageRequest(BaseModel):
    direction: str


def _get_document_page_or_404(db: Session, book_id: int, page_number: int) -> DocumentPage:
    page = db.query(DocumentPage).filter(
        DocumentPage.book_id == book_id,
        DocumentPage.page_number == page_number
    ).first()

    if not page:
        raise HTTPException(status_code=404, detail="Page not found")

    return page


def _reopen_book_if_ready(book: Book):
    """A previously-finished book whose text just changed needs a fresh look before it's trusted again."""
    if book.status == "ready":
        book.status = "needs_review"


def _finalize_if_fully_approved(db: Session, book: Book) -> dict:
    """
    Call after any action that approves a page. If no page is left
    "needs_review", kicks off the background chunk+embed job (status
    "processing" -> "ready") -- this both builds the index for the first
    time and rebuilds it (replacing old Page rows) after a post-ready edit
    reopened the book for review. Returns the response body for the caller.
    """
    remaining = db.query(DocumentPage).filter(
        DocumentPage.book_id == book.id,
        DocumentPage.review_status == "needs_review"
    ).count()

    if remaining == 0:
        book.status = "processing"
        book.pages_total = 0
        book.pages_done = 0
        db.commit()
        jobs.submit_indexing_job(book.id)
        db.refresh(book)

    return {"book_id": book.id, "status": book.status, "pages_remaining": remaining}


# -----------------------------
# OCR REVIEW
# -----------------------------
@app.get("/books/{book_id}/pages")
def get_book_pages(
    book_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    _get_owned_book_or_404(db, book_id, current_user.id)

    pages = db.query(DocumentPage).filter(
        DocumentPage.book_id == book_id
    ).order_by(DocumentPage.page_number).all()

    return [
        {
            "page_number": p.page_number,
            "method": p.method,
            "review_status": p.review_status,
            "extracted_text": p.extracted_text,
            "has_image": bool(p.image_path)
        }
        for p in pages
    ]


def _resolve_page_image_key(user_id: int, book_id: int, page: DocumentPage) -> str:
    """
    Validates and returns the storage key of a page's saved image, raising
    a 404 for anything that isn't actually there, or that doesn't actually
    belong to this book -- defense in depth against a corrupted/tampered
    image_path, regardless of what's stored in the database. Used by both
    the image-serving route and the rotate route, the only two things that
    ever touch a page image. A row saved before storage.py existed has a
    full absolute filesystem path here instead of a key (same backward-
    compat case storage.LocalStorage itself handles) -- checked against
    the local upload root directly, the same way this check always worked.
    """
    if not page.image_path:
        raise HTTPException(status_code=404, detail="This page has no saved image.")

    key = page.image_path

    if os.path.isabs(key):
        book_dir = (storage.default_local_root() / str(user_id) / str(book_id)).resolve()
        try:
            Path(key).resolve().relative_to(book_dir)
        except ValueError:
            logger.error(
                "Refusing to touch a page image outside its book's upload folder (book_id=%d, page=%d)",
                book_id, page.page_number
            )
            raise HTTPException(status_code=404, detail="Image not found")
    elif not key.startswith(_book_key_prefix(user_id, book_id)):
        logger.error(
            "Refusing to touch a page image outside its book's own key prefix (book_id=%d, page=%d)",
            book_id, page.page_number
        )
        raise HTTPException(status_code=404, detail="Image not found")

    if not storage.storage.exists(key):
        raise HTTPException(status_code=404, detail="Image not found")

    return key


@app.get("/books/{book_id}/pages/{page_number}/image")
def get_page_image(
    book_id: int,
    page_number: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    _get_owned_book_or_404(db, book_id, current_user.id)
    page = _get_document_page_or_404(db, book_id, page_number)
    key = _resolve_page_image_key(current_user.id, book_id, page)

    local_path = storage.storage.local_path(key)
    if local_path is not None:
        return FileResponse(local_path, media_type="image/jpeg")
    return StreamingResponse(storage.storage.open(key), media_type="image/jpeg")


@app.put("/books/{book_id}/pages/{page_number}")
def update_page_text(
    book_id: int,
    page_number: int,
    payload: PageTextUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    book = _get_owned_book_or_404(db, book_id, current_user.id)
    page = _get_document_page_or_404(db, book_id, page_number)

    if len(payload.extracted_text) > MAX_PAGE_TEXT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"Text is too long ({len(payload.extracted_text)} characters). Maximum is {MAX_PAGE_TEXT_CHARS} characters."
        )

    page.extracted_text = payload.extracted_text

    # A page that was already signed off on needs a fresh look since its
    # text just changed; one still mid-review just keeps its status as is.
    if page.review_status in _APPROVED_REVIEW_STATUSES:
        page.review_status = "needs_review"
        _reopen_book_if_ready(book)

    db.commit()

    return {"page_number": page.page_number, "review_status": page.review_status, "status": book.status}


@app.post("/books/{book_id}/pages/{page_number}/approve")
def approve_page(
    book_id: int,
    page_number: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    book = _get_owned_book_or_404(db, book_id, current_user.id)
    page = _get_document_page_or_404(db, book_id, page_number)

    page.review_status = "approved"
    db.commit()

    return _finalize_if_fully_approved(db, book)


@app.post("/books/{book_id}/approve-all")
def approve_all_pages(
    book_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    book = _get_owned_book_or_404(db, book_id, current_user.id)

    db.query(DocumentPage).filter(
        DocumentPage.book_id == book_id,
        DocumentPage.review_status == "needs_review"
    ).update({"review_status": "approved"})
    db.commit()

    return _finalize_if_fully_approved(db, book)


@app.post("/books/{book_id}/pages/{page_number}/reread", status_code=202)
def reread_page(
    book_id: int,
    page_number: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    book = _get_owned_book_or_404(db, book_id, current_user.id)
    page = _get_document_page_or_404(db, book_id, page_number)

    if not page.image_path:
        raise HTTPException(status_code=400, detail="This page has no saved image to re-read.")

    page.review_status = "needs_review"
    _reopen_book_if_ready(book)
    db.commit()

    jobs.submit_reread_job(book_id, page_number)

    return {"book_id": book_id, "page_number": page_number, "review_status": page.review_status, "status": book.status}


@app.post("/books/{book_id}/pages/{page_number}/rotate")
def rotate_page_image(
    book_id: int,
    page_number: int,
    payload: RotatePageRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    _get_owned_book_or_404(db, book_id, current_user.id)
    page = _get_document_page_or_404(db, book_id, page_number)

    if payload.direction not in ROTATE_DIRECTIONS:
        raise HTTPException(status_code=400, detail="direction must be 'left' or 'right'.")

    key = _resolve_page_image_key(current_user.id, book_id, page)

    try:
        rotated_bytes = ocr.rotate_image(storage.storage.read(key), payload.direction)
        storage.storage.save(key, rotated_bytes, content_type="image/jpeg")
    except Exception:
        logger.exception("Failed to rotate page image for book_id=%d page=%d", book_id, page_number)
        raise HTTPException(status_code=500, detail="Failed to rotate this page's image.")

    return {"book_id": book_id, "page_number": page_number, "direction": payload.direction}


# -----------------------------
# DELETE BOOK
# -----------------------------
@app.delete("/books/{book_id}")
def delete_book(
    book_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):

    book = _get_owned_book_or_404(db, book_id, current_user.id)

    # Questions aren't a cascade relationship on Book (a separate concern
    # from its pages/chunks) -- delete them explicitly. Any paper slot that
    # pointed at one of these questions becomes empty (not deleted) --
    # the paper's status is untouched, the slot just shows as unfilled.
    doomed_question_ids = [
        qid for (qid,) in db.query(Question.id).filter(Question.book_id == book_id).all()
    ]
    if doomed_question_ids:
        db.query(PaperQuestion).filter(PaperQuestion.question_id.in_(doomed_question_ids)).update(
            {PaperQuestion.question_id: None}, synchronize_session=False
        )
    db.query(Question).filter(Question.book_id == book_id).delete()

    # A slot's own book_id (which unit it's planned against, independent of
    # whether a question was ever generated for it) also has to be cleared
    # here -- it's a separate FK to books.id, left pointing at this book by
    # the nulling above. Harmless on SQLite (no FK enforcement by default),
    # but Postgres enforces it and the DELETE below would 500 on it
    # otherwise (Fix Phase 7A check item 1).
    db.query(PaperQuestion).filter(PaperQuestion.book_id == book_id).update(
        {PaperQuestion.book_id: None}, synchronize_session=False
    )

    # Cascades to the book's pages via the Book.pages relationship
    db.delete(book)
    db.commit()
    invalidate_cache(current_user.id)

    storage.storage.delete_prefix(_book_key_prefix(current_user.id, book_id))

    return {
        "status": "Book and associated chunks deleted successfully"
    }


# -----------------------------
# NORMAL SEARCH
# -----------------------------
def _escape_like(value: str) -> str:
    """
    Escapes LIKE/ILIKE wildcard characters in user-supplied search text, so
    a literal "%" or "_" in the query matches itself instead of acting as a
    wildcard. Must be paired with escape="\\" on the ilike() call.
    """
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@app.get("/search")
def search_content(
    query: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):

    results = db.query(Page).join(
        Book, Page.book_id == Book.id
    ).filter(
        Book.user_id == current_user.id,
        Book.status == "ready",
        Page.content.ilike(f"%{_escape_like(query)}%", escape="\\")
    ).all()

    if not results:

        return {
            "message": "No matching content found"
        }

    return [
        {
            "book_id": page.book_id,
            "page_number": page.page_number,
            "chunk_number": page.chunk_number,
            "content": page.content[:500]
        }

        for page in results
    ]


def _retrieve_or_503(db: Session, user_id: int, query: str, top_k: int, apply_threshold: bool, book_ids=None):
    """
    Wraps retrieve() so a Gemini embed_query() rate limit that's still busy
    after EMBED_QUERY_MAX_WAIT_SECONDS surfaces as a 503 to the client,
    instead of a generic 500 or an unhandled exception. `book_ids` -- see
    retrieve()'s own docstring (Fix round 4, item 1).
    """
    try:
        return retrieve(db, user_id, query, top_k=top_k, apply_threshold=apply_threshold, book_ids=book_ids)
    except embeddings.EmbeddingServiceBusyError:
        raise HTTPException(status_code=503, detail=AI_BUSY_DETAIL)


# -----------------------------
# SEMANTIC SEARCH
# -----------------------------
@app.get("/semantic-search")
def semantic_search(
    query: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    query = query.strip()
    if not query:
        # Fix round 3, item 5: empty/space-only input is rejected with a
        # friendly message before any retrieval -- matching every other
        # AI tool, instead of silently returning nothing.
        raise HTTPException(status_code=422, detail="Please enter a search term.")

    if not user_has_documents(db, current_user.id):

        return {
            "message": _pending_documents_message_or_none(db, current_user.id) or "No documents available"
        }

    if needs_reembedding(db, current_user.id):

        return {
            "message": "Your documents need re-indexing"
        }

    top_pages = _retrieve_or_503(db, current_user.id, query, top_k=3, apply_threshold=False)

    _log_activity(db, current_user.id, "tool", meta={"tool": "semantic_search"})

    return [
        {
            "book_id": page.book_id,
            "page_number": page.page_number,
            "chunk_number": page.chunk_number,
            "content": page.content[:500],
            "similarity_score": round(float(score), 4)
        }

        for score, page in top_pages
    ]


# -----------------------------
# AI CHAT
# -----------------------------
# Fix round 2, item 7: a multi-part question is retrieved in smaller
# per-part batches (rather than top_k=5 for the whole thing at once) so
# the merged total stays within the context limit even with several parts.
_PART_TOP_K = 3
_MAX_MERGED_SOURCES = 10

_CITATION_PATTERN = re.compile(r'\[(\d+)\]')


def _retrieve_relevant_pages(db: Session, user_id: int, text: str, top_k: int, book_ids=None):
    """
    Shared per-question(-part) retrieval step used by both the single- and
    multi-part paths below: get the top_k best matches above the relevance
    threshold, then expand the single best one with its immediate
    neighbor chunks (Fix round 2, item 8). Returns (pages, is_relevant) --
    pages may be non-empty even when is_relevant is False (a weak,
    irrelevant match), so callers must check is_relevant, not just pages.

    `book_ids` (Fix round 8, item 5): scopes retrieval to just those
    books, same as quiz/paper generation's "Choose document(s)" -- see
    retrieve()'s own docstring. None (the default) searches every document.
    """
    pages = _retrieve_or_503(db, user_id, text, top_k=top_k, apply_threshold=True, book_ids=book_ids)
    pages = expand_with_neighbor_chunks(db, pages)
    context = " ".join(page.content for _, page in pages)
    is_relevant = bool(pages) and check_context_relevance(text, context, pages[0][0])
    return pages, is_relevant


def _retrieve_sources_for_question(db: Session, user_id: int, question: str, book_ids=None):
    """
    Shared by /chat and /tools/tutor: splits a long, multi-part question
    (split_question_parts, Fix round 2, item 7) and retrieves each part
    separately, merging the unique chunks found -- rather than embedding
    the whole question as a single query, which tends to match nothing
    well enough to pass the relevance check even when every individual
    part has an answer in the notes.

    `book_ids` (Fix round 8, item 5): the chat page's per-document filter
    -- None (default, every existing caller before this round) searches
    every document; a one-element list scopes retrieval (and so every
    source shown/cited) to just that document.

    Returns (top_pages, parts, uncovered_parts, retrieval_seconds).
    top_pages is empty when nothing relevant was found for ANY part.
    Callers decide what that means for them: /chat refuses outright
    (_answer_question); /tools/tutor instead says so and still offers a
    general-knowledge answer (_answer_tutor_question, Fix round 3, item 1).

    Timed (Fix round 2, item 13) -- never logs the question/part text
    itself, or anything from the documents -- just how long retrieval
    took and how many parts/sources were involved, so a slow answer can
    be explained from Render logs afterward instead of guessed at.
    """
    parts = split_question_parts(question)
    uncovered_parts = []
    retrieval_started_at = time.perf_counter()

    if len(parts) == 1:
        top_pages, is_relevant = _retrieve_relevant_pages(db, user_id, question, top_k=5, book_ids=book_ids)
        if not is_relevant:
            top_pages = []
    else:
        merged_pages = []
        merged_ids = set()
        for part in parts:
            part_pages, part_is_relevant = _retrieve_relevant_pages(db, user_id, part, top_k=_PART_TOP_K, book_ids=book_ids)
            if not part_is_relevant:
                uncovered_parts.append(part)
                continue
            for score, page in part_pages:
                if page.id in merged_ids:
                    continue
                merged_pages.append((score, page))
                merged_ids.add(page.id)

        merged_pages.sort(key=lambda scored_page: scored_page[0], reverse=True)
        top_pages = merged_pages[:_MAX_MERGED_SOURCES]

    retrieval_seconds = time.perf_counter() - retrieval_started_at
    return top_pages, parts, uncovered_parts, retrieval_seconds


def _build_numbered_sources(db: Session, top_pages):
    """
    Shared by /chat and /tools/tutor: turns retrieved (score, Page) pairs
    into the `sources` array the frontend renders and the "[1] (book,
    page N): ..." numbered list the LLM is given to cite from -- same
    top_pages, so citation numbers line up with their position in
    `sources`.
    """
    sources = []
    numbered_sources = []

    # Defensive: a page can be None here if it was deleted after being
    # retrieved -- dropped rather than crashing the whole request.
    top_pages = [(score, page) for score, page in top_pages if page is not None]

    for idx, (score, page) in enumerate(top_pages, start=1):
        book = db.query(Book).filter(Book.id == page.book_id).first()
        if not book:
            continue

        sources.append({
            "book_name": book.name,
            "page_number": page.page_number,
            "chunk_number": page.chunk_number,
            "similarity_score": round(float(score), 4),
            "page_id": page.id,
            "content": page.content
        })
        numbered_sources.append(f"[{idx}] ({book.name}, page {page.page_number}): {page.content}")

    return sources, numbered_sources


def _answer_question(question: str, current_user: User, db: Session, conversation_id: int = None, book_ids=None):
    """
    Shared retrieval + grounded-answer pipeline for /chat -- strictly
    notes-only (Fix round 3, item 1: /tools/tutor no longer shares this
    function; see _answer_tutor_question for its own, more generous
    pipeline).

    `conversation_id` (Phase 6C) saves this question and the answer into
    that conversation -- including on every "couldn't answer" bounce-back
    (no documents, still processing, or not enough information), not just
    a real answer, so a conversation's history always shows what the user
    actually saw. Every outcome also logs a "query" ActivityEvent with
    meta {"answered": bool, "reason": ...} on a bounce-back, {"answered":
    true} on a real answer -- Fix item 5 -- so /analytics/summary's
    queries/queries_answered totals agree with what was actually shown,
    and never on a 503 (no outcome to record yet).

    `book_ids` (Fix round 8, item 5): the chat page's per-document filter
    dropdown -- None (default) searches every document the user has.
    """
    pending_message = _pending_documents_message_or_none(db, current_user.id)
    if not user_has_documents(db, current_user.id):
        reason = "processing" if pending_message else "no_documents"
        answer = pending_message or "No documents uploaded"
        _log_activity(db, current_user.id, "query", meta={"answered": False, "reason": reason})
        _save_chat_turn(db, current_user.id, conversation_id, question, answer, [])
        return {"message": answer}

    if needs_reembedding(db, current_user.id):
        answer = "Your documents need re-indexing"
        _log_activity(db, current_user.id, "query", meta={"answered": False, "reason": "processing"})
        _save_chat_turn(db, current_user.id, conversation_id, question, answer, [])
        return {"message": answer}

    top_pages, parts, uncovered_parts, retrieval_seconds = _retrieve_sources_for_question(
        db, current_user.id, question, book_ids=book_ids
    )

    if not top_pages:
        # Nothing relevant for the question (single-part) or for ANY of
        # its parts (multi-part) -- refuse completely, same as before.
        logger.info(
            "Chat answer refused: parts=%d retrieval=%.2fs reason=not_enough_info",
            len(parts), retrieval_seconds
        )
        _log_activity(db, current_user.id, "query", meta={"answered": False, "reason": "not_enough_info"})
        _save_chat_turn(db, current_user.id, conversation_id, question, NOT_ENOUGH_INFO_ANSWER, [])
        return {
            "question": question,
            "answer": NOT_ENOUGH_INFO_ANSWER,
            "sources": []
        }

    sources, numbered_sources = _build_numbered_sources(db, top_pages)

    if len(parts) == 1:
        prompt = f"Question: {question}\n\nSources:\n" + "\n\n".join(numbered_sources)
    else:
        prompt = (
            f"Question (has multiple parts):\n{question}\n\n"
            "This question has multiple distinct parts. Answer EVERY part "
            "for which sources are given below, each under its own short "
            "heading. If a part has no matching sources, say plainly that "
            "specific part is not covered in the uploaded documents -- do "
            "not refuse to answer the other parts just because of that.\n\n"
        )
        if uncovered_parts:
            prompt += (
                "These parts had no matching sources (say plainly that "
                "each one is not covered):\n"
                + "\n".join(f"- {part}" for part in uncovered_parts) + "\n\n"
            )
        prompt += "Sources:\n" + "\n\n".join(numbered_sources)

    generate_started_at = time.perf_counter()
    try:
        answer = llm.generate(prompt, system=CHAT_SYSTEM_INSTRUCTION)
    except llm.LLMUnavailableError:
        logger.warning(
            "Chat answer failed: parts=%d sources=%d retrieval=%.2fs generate=%.2fs (LLM unavailable/rate-limited)",
            len(parts), len(sources), retrieval_seconds, time.perf_counter() - generate_started_at
        )
        raise HTTPException(status_code=503, detail=AI_BUSY_DETAIL)
    generate_seconds = time.perf_counter() - generate_started_at

    if not answer or "do not contain enough information" in answer.lower():
        logger.info(
            "Chat answer refused: parts=%d sources=%d retrieval=%.2fs generate=%.2fs reason=not_enough_info",
            len(parts), len(sources), retrieval_seconds, generate_seconds
        )
        _log_activity(db, current_user.id, "query", meta={"answered": False, "reason": "not_enough_info"})
        _save_chat_turn(db, current_user.id, conversation_id, question, NOT_ENOUGH_INFO_ANSWER, [])
        return {
            "question": question,
            "answer": NOT_ENOUGH_INFO_ANSWER,
            "sources": []
        }

    # Fix round 2, item 9: only show sources the answer actually cites --
    # a weak match that passed the retrieval threshold (e.g. 56-60%, from
    # an unrelated subject) but that the model never cited is dropped from
    # what's shown, instead of listing every retrieved chunk regardless of
    # whether the answer used it. Falls back to showing everything that
    # passed the threshold if the model didn't cite anything recognizable
    # (rather than showing nothing for a real answer).
    cited_indices = {int(n) for n in _CITATION_PATTERN.findall(answer)}
    if cited_indices:
        sources = [source for idx, source in enumerate(sources, start=1) if idx in cited_indices]

    logger.info(
        "Chat answer: parts=%d sources=%d retrieval=%.2fs generate=%.2fs total=%.2fs",
        len(parts), len(sources), retrieval_seconds, generate_seconds, retrieval_seconds + generate_seconds
    )
    _log_activity(db, current_user.id, "query", meta={"answered": True})
    _save_chat_turn(db, current_user.id, conversation_id, question, answer, sources)
    return {
        "question": question,
        "answer": answer,
        "sources": sources
    }


def _answer_tutor_question(question: str, level: str, current_user: User, db: Session):
    """
    Fix round 3, item 1 (option B, decided by the teacher): /tools/tutor's
    own pipeline -- /chat, /tools/quiz and question papers are untouched
    and stay strict, notes-only (see _answer_question/CHAT_SYSTEM_INSTRUCTION
    and QUIZ_PROMPT_RULES, neither of which this function touches or calls).

    Reuses /chat's retrieval (_retrieve_sources_for_question, including
    the multi-part split and neighbor-chunk expansion), but never refuses
    outright just because the notes don't cover the question: the model
    is asked for two separate parts every time (TUTOR_RESPONSE_SCHEMA) --
    "from_notes" (grounded in the sources, or "Your notes don't cover
    this." if there's nothing relevant) and an optional, separately
    labelled "general_knowledge" addition. Still only one AI call either
    way -- same cost as /chat's single generate() call.
    """
    pending_message = _pending_documents_message_or_none(db, current_user.id)
    if not user_has_documents(db, current_user.id):
        return {"message": pending_message or "No documents uploaded"}

    if needs_reembedding(db, current_user.id):
        return {"message": "Your documents need re-indexing"}

    top_pages, _parts, _uncovered_parts, _retrieval_seconds = _retrieve_sources_for_question(
        db, current_user.id, question
    )
    sources, numbered_sources = _build_numbered_sources(db, top_pages)

    if numbered_sources:
        prompt = f"Question: {question}\n\nSources:\n" + "\n\n".join(numbered_sources)
    else:
        prompt = f"Question: {question}\n\n(No matching sources were found in the student's notes.)"

    try:
        result = llm.generate_json(
            prompt, schema=TUTOR_RESPONSE_SCHEMA, system=_tutor_system_instruction(level)
        )
    except NotImplementedError:
        # LLM_PROVIDER=local has no structured JSON output -- fall back to
        # the plain strict pipeline rather than fail outright.
        return _answer_question(question, current_user, db)
    except llm.LLMUnavailableError:
        raise HTTPException(status_code=503, detail=AI_BUSY_DETAIL)

    raw_from_notes = ((result.get("from_notes") if isinstance(result, dict) else None) or "").strip()
    from_notes = raw_from_notes or "Your notes don't cover this."
    general_knowledge = result.get("general_knowledge") if isinstance(result, dict) else None
    general_knowledge = (general_knowledge or "").strip()

    # Fix round 2, item 9's same reasoning applied here: only show sources
    # the "from_notes" part actually cites. Nothing to show when there
    # were no sources to begin with, or the model left "from_notes" empty
    # (i.e. it's the "Your notes don't cover this." fallback) -- showing
    # sources next to that would be incoherent.
    if numbered_sources and raw_from_notes:
        cited_indices = {int(n) for n in _CITATION_PATTERN.findall(from_notes)}
        if cited_indices:
            sources = [source for idx, source in enumerate(sources, start=1) if idx in cited_indices]
    else:
        sources = []

    _log_activity(db, current_user.id, "query", meta={"answered": True})
    return {
        "question": question,
        "answer": from_notes,
        "general_knowledge": general_knowledge or None,
        "sources": sources
    }


class ChatRequest(BaseModel):
    question: str
    conversation_id: int | None = None
    # Fix round 8, item 5: the chat page's per-document filter dropdown --
    # None (default) is "All documents" and searches everything the user
    # has, same as every chat question before this round.
    book_id: int | None = None


@app.post("/chat")
@limiter.limit("20/minute", key_func=_user_rate_limit_key)
def chat_with_pdf_post(
    request: Request,
    payload: ChatRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Same question+answer pipeline as GET /chat below, just with the
    question (and conversation_id) in a JSON body instead of the query
    string, so a long or sensitive question never ends up sitting in a
    URL -- server access logs, browser history, and any intermediate
    proxy all see request bodies far less readily than URLs. This is the
    one the frontend actually calls now; prefer it for anything new.
    """
    try:
        book_ids = _parse_book_ids(
            str(payload.book_id) if payload.book_id is not None else None, db, current_user.id
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return _answer_question(payload.question, current_user, db, payload.conversation_id, book_ids=book_ids)


@app.get("/chat")
@limiter.limit("20/minute", key_func=_user_rate_limit_key)
def chat_with_pdf(
    request: Request,
    question: str,
    conversation_id: int | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Deprecated (Phase 6D) -- prefer POST /chat, which keeps the question
    out of the URL/query string entirely. Kept only for backward
    compatibility with anything still calling it this way; behaves
    identically to the POST version otherwise.
    """
    return _answer_question(question, current_user, db, conversation_id)


# -----------------------------
# AI TOOLS: SUMMARIZER, FLASHCARDS, TUTOR
# -----------------------------
def _summarize_bullets(text: str) -> list:
    """
    One already-small-enough piece of text -> a 5-to-10-bullet summary,
    via Gemini JSON mode, with the existing local-model fallback. Shared
    by the "paste text" path and each map step of a document's
    map-reduce summarization (Fix round 3, item 3).
    """
    try:
        result = llm.generate_json(
            "Summarize the following text in 5 to 10 clear, concise bullet points. "
            "Use ONLY information from this text -- do not add anything that isn't "
            f"there. {MATH_PLAIN_TEXT_RULE}\n\nText:\n{text}",
            schema=SUMMARIZE_SCHEMA
        )
        return result.get("bullets", []) if isinstance(result, dict) else []
    except NotImplementedError:
        # LLM_PROVIDER=local has no structured JSON output -- fall back to
        # the local Flan-T5 bullet-by-bullet summarizer.
        return summarize_text_in_bullets(text)


def _summarize_in_parts(full_text: str) -> list:
    """
    Splits `full_text` into ~DOCUMENT_SUMMARIZE_PART_CHARS-sized parts,
    never mid-word, for map-reduce summarization of a long document (Fix
    round 3, item 3). A short document that already fits in one part
    returns a single-element list, so the caller makes exactly one AI
    call instead of an unnecessary map-then-combine round trip.
    """
    words = full_text.split()
    parts = []
    current_words = []
    current_len = 0
    for word in words:
        current_words.append(word)
        current_len += len(word) + 1
        if current_len >= DOCUMENT_SUMMARIZE_PART_CHARS:
            parts.append(" ".join(current_words))
            current_words = []
            current_len = 0
    if current_words:
        parts.append(" ".join(current_words))
    return parts or [full_text]


def _summarize_document_text(full_text: str) -> tuple:
    """
    Map-reduce summary of a whole document's worth of text (Fix round 3,
    item 3). A document short enough to fit in one part costs exactly one
    AI call (same as pasting text directly); a longer one costs
    len(parts) "map" calls plus exactly one final "reduce" call that
    merges every part's bullets into one combined summary -- never one
    call per bullet, and never a single oversized prompt. Returns
    (bullets, parts_used) so the caller can tell the student how it was
    summarized.
    """
    parts = _summarize_in_parts(full_text)
    if len(parts) == 1:
        return _summarize_bullets(parts[0]), 1

    partial_bullets = []
    for part in parts:
        partial_bullets.extend(_summarize_bullets(part))

    if not partial_bullets:
        return [], len(parts)

    combined_input = "\n".join(f"- {b}" for b in partial_bullets)
    try:
        result = llm.generate_json(
            "The bullet points below were each summarized from a different "
            "part of the same document, in order. Merge them into ONE "
            "combined summary of 5 to 10 clear, concise bullet points -- "
            "remove duplicates, keep the most important points, and "
            f"preserve their meaning. Do not add anything new. {MATH_PLAIN_TEXT_RULE}"
            f"\n\nPart summaries:\n{combined_input}",
            schema=SUMMARIZE_SCHEMA
        )
        bullets = result.get("bullets", []) if isinstance(result, dict) else []
    except NotImplementedError:
        bullets = partial_bullets[:10]

    return bullets, len(parts)


def _summarize_document(book_id: int, topic: str | None, current_user: User, db: Session):
    """
    Fix round 3, item 3: "Choose a document" mode -- summarizes one of
    the user's own Ready documents (optionally narrowed to a topic/unit
    within it) instead of pasted text.
    """
    book = _get_owned_book_or_404(db, book_id, current_user.id)
    if book.status != "ready":
        raise HTTPException(status_code=400, detail="This document isn't ready yet.")

    pages = db.query(Page).filter(Page.book_id == book_id).order_by(Page.chunk_number).all()
    if not pages:
        raise HTTPException(status_code=422, detail="This document has no indexed content to summarize.")

    if topic:
        query_vector = embeddings.embed_query(topic)
        active_model = embeddings.active_model_name()
        scored = []
        for page in pages:
            if page.embedding_model != active_model or not page.embedding:
                continue
            try:
                vector = np.array(json.loads(page.embedding))
            except (TypeError, ValueError):
                continue
            scored.append((float(vector @ query_vector), page))
        scored.sort(key=lambda scored_page: scored_page[0], reverse=True)
        selected_pages = [page for _, page in scored[:DOCUMENT_SUMMARIZE_TOPIC_TOP_K]] or pages
        selected_pages.sort(key=lambda page: page.chunk_number)
    else:
        selected_pages = pages

    full_text = "\n\n".join(page.content for page in selected_pages)

    try:
        bullets, parts_used = _summarize_document_text(full_text)
    except llm.LLMUnavailableError:
        raise HTTPException(status_code=503, detail=AI_BUSY_DETAIL)

    _log_activity(db, current_user.id, "tool", meta={"tool": "summarize"})
    return {"bullets": bullets, "parts": parts_used}


@app.post("/tools/summarize")
@limiter.limit("10/minute", key_func=_user_rate_limit_key)
def summarize_notes(
    request: Request,
    payload: SummarizeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if payload.book_id is not None:
        topic = (payload.topic or "").strip() or None
        return _summarize_document(payload.book_id, topic, current_user, db)

    text = (payload.text or "").strip()

    if not text:
        raise HTTPException(status_code=422, detail="Please paste some text first.")

    # Fix round 3, item 4: too short to meaningfully summarize -- rejected
    # before any AI call, not after a wasted (and often useless) one.
    if len(text.split()) < MIN_SUMMARIZE_WORDS:
        raise HTTPException(status_code=422, detail="Please paste at least a paragraph to summarize.")

    if len(text) > MAX_SUMMARIZE_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"Text is too long ({len(text)} characters). Maximum is {MAX_SUMMARIZE_CHARS} characters."
        )

    try:
        bullets = _summarize_bullets(text)
    except llm.LLMUnavailableError:
        raise HTTPException(status_code=503, detail=AI_BUSY_DETAIL)

    _log_activity(db, current_user.id, "tool", meta={"tool": "summarize"})
    return {"bullets": bullets}


@app.post("/tools/flashcards")
@limiter.limit("10/minute", key_func=_user_rate_limit_key)
def generate_flashcards(
    request: Request,
    payload: FlashcardsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    topic = payload.topic.strip()

    if not topic:
        raise HTTPException(status_code=422, detail="Please provide a topic.")

    if not user_has_documents(db, current_user.id):
        return {"cards": [], "message": _pending_documents_message_or_none(db, current_user.id) or "No documents uploaded yet."}

    if needs_reembedding(db, current_user.id):
        return {"cards": [], "message": "Your documents need re-indexing"}

    top_pages = _retrieve_or_503(db, current_user.id, topic, top_k=5, apply_threshold=True)

    if not top_pages:
        return {"cards": [], "message": "No relevant content found in your documents for this topic."}

    try:
        numbered_sources = "\n\n".join(
            f"[{idx}] {page.content}" for idx, (_, page) in enumerate(top_pages, start=1)
        )
        result = llm.generate_json(
            f"Based ONLY on the numbered source chunks below about '{topic}', create up "
            "to 10 flashcards. Each flashcard needs a short 'term', a 'definition' "
            "grounded only in the sources, and a 'source_index' -- the number of the "
            f"chunk the definition came from. {MATH_PLAIN_TEXT_RULE}\n\nSources:\n{numbered_sources}",
            schema=FLASHCARDS_SCHEMA
        )
        raw_cards = result.get("cards", []) if isinstance(result, dict) else []

        cards = []
        for card in raw_cards[:10]:
            source_index = card.get("source_index")
            if not isinstance(source_index, int) or not (1 <= source_index <= len(top_pages)):
                continue  # drop cards with an invalid source_index

            _, page = top_pages[source_index - 1]
            book = db.query(Book).filter(Book.id == page.book_id).first()
            source_label = f"{book.name}, page {page.page_number}" if book else f"page {page.page_number}"

            cards.append({
                "term": card.get("term", ""),
                "definition": card.get("definition", ""),
                "source": source_label
            })

    except NotImplementedError:
        # LLM_PROVIDER=local has no structured JSON output -- fall back to
        # the extraction-based flashcard generation.
        combined_text = "\n".join(page.content for _, page in top_pages)
        cleaned = clean_pdf_text_for_quiz(combined_text)
        definitions, statements = extract_definitions_and_statements(cleaned)

        cards = []
        seen_terms = set()

        for d in definitions:
            term = clean_extracted_text(d["term"])
            key = term.lower()
            if key in seen_terms:
                continue
            cards.append({
                "term": term,
                "definition": clean_extracted_text(d["explanation"]),
                "source": clean_extracted_text(d["raw"])
            })
            seen_terms.add(key)
            if len(cards) >= 10:
                break

        if len(cards) < 10:
            for s in statements:
                if len(cards) >= 10:
                    break
                words = s.split()
                term = " ".join(words[:3]) if len(words) > 3 else s
                key = term.lower()
                if key in seen_terms:
                    continue
                cards.append({
                    "term": term,
                    "definition": clean_extracted_text(s),
                    "source": clean_extracted_text(s)
                })
                seen_terms.add(key)

    except llm.LLMUnavailableError:
        raise HTTPException(status_code=503, detail=AI_BUSY_DETAIL)

    _log_activity(db, current_user.id, "tool", meta={"tool": "flashcards"})

    if not cards:
        return {"cards": [], "message": "No relevant content found in your documents for this topic."}

    return {"cards": cards}


@app.post("/tools/tutor")
@limiter.limit("20/minute", key_func=_user_rate_limit_key)
def ai_tutor(
    request: Request,
    payload: TutorRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    question = payload.question.strip()
    if not question:
        raise HTTPException(status_code=422, detail="Please enter a question.")

    level = (payload.level or DEFAULT_TUTOR_LEVEL).strip().lower()
    if level not in TUTOR_LEVELS:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown level '{payload.level}'. Use one of: {', '.join(TUTOR_LEVELS)}."
        )

    return _answer_tutor_question(question, level, current_user, db)


def _validate_quiz_questions(
    raw_questions, num_sources: int, requested_levels: list, drop_log: list = None,
    marks_by_level: dict = None, paper_kind: str = "written"
):
    """
    Validates and cleans Gemini's raw quiz question list: correct option
    counts, a valid correctAnswer, no question leaking its own answer (for
    types where correctAnswer is real answer text rather than a letter),
    a bloom_level that's both one of `requested_levels` and a level this
    question's type is actually allowed at, and no duplicate questions.
    Invalid questions are dropped rather than failing the whole quiz.
    Returns cleaned question dicts -- id/type/bloom_level/question/options?/
    correctAnswer/explanation/source_index, matching the existing response
    shape plus the two Phase 4B fields the caller needs (bloom_level,
    source_index) before building the final API response.

    `marks_by_level` (Phase 5B exam papers only -- {level: exact marks}):
    when a question's bloom_level is a key in this dict, its type is
    checked against paper.allowed_types_for_slot (marks-aware) instead of
    the level's full type list, and it must additionally carry `marks`
    equal to that exact value and a `marking_scheme` (list of {point,
    marks}) whose marks sum to exactly that value. Omitted entirely
    (marks_by_level=None, the plain-quiz-question default) skips all of
    this and behaves exactly as before.

    If `drop_log` is given, one short reason string (never the question's
    own text, or anything from the source documents) is appended to it for
    every dropped question, for the caller to log in aggregate.
    """
    if not isinstance(raw_questions, list):
        return []

    valid = []
    seen_question_text = set()

    def _drop(reason: str):
        if drop_log is not None:
            drop_log.append(reason)

    for q in raw_questions:
        if not isinstance(q, dict):
            _drop("entry is not an object")
            continue

        q_type = q.get("type")
        bloom_level = q.get("bloom_level")
        question_text = q.get("question")
        correct_answer = q.get("correctAnswer")
        explanation = q.get("explanation")
        source_index = q.get("source_index")
        options = q.get("options")

        if q_type not in QUIZ_QUESTION_TYPES:
            _drop(f"type '{q_type}' is not a recognized question type")
            continue
        if not bloom.is_valid_level(bloom_level) or bloom_level not in requested_levels:
            _drop(f"bloom_level '{bloom_level}' is not one of the requested levels")
            continue
        slot_marks = (marks_by_level or {}).get(bloom_level)
        if slot_marks is not None:
            if q_type not in paper.allowed_types_for_slot(bloom_level, slot_marks, paper_kind):
                _drop(f"type '{q_type}' not allowed for '{bloom_level}' at {slot_marks} marks")
                continue
        elif q_type not in bloom.get_level(bloom_level).question_types:
            _drop(f"type '{q_type}' not allowed for '{bloom_level}'")
            continue

        marking_scheme = None
        if slot_marks is not None:
            marks_value = q.get("marks")
            if marks_value != slot_marks:
                _drop(f"marks {marks_value!r} does not match the required {slot_marks}")
                continue
            raw_scheme = q.get("marking_scheme")
            if not isinstance(raw_scheme, list) or not raw_scheme:
                _drop("missing or empty marking_scheme")
                continue
            cleaned_scheme = []
            scheme_total = 0
            scheme_ok = True
            for point in raw_scheme:
                if (
                    not isinstance(point, dict)
                    or not isinstance(point.get("point"), str) or not point["point"].strip()
                    or not isinstance(point.get("marks"), int)
                ):
                    scheme_ok = False
                    break
                cleaned_scheme.append({"point": point["point"].strip(), "marks": point["marks"]})
                scheme_total += point["marks"]
            if not scheme_ok:
                _drop("marking_scheme entries are malformed")
                continue
            if scheme_total != slot_marks:
                _drop(f"marking_scheme marks sum to {scheme_total}, not {slot_marks}")
                continue
            marking_scheme = cleaned_scheme

        if not isinstance(question_text, str) or not question_text.strip():
            _drop("missing or empty question text")
            continue
        if not isinstance(correct_answer, str) or not correct_answer.strip():
            _drop("missing or empty correct answer")
            continue
        if not isinstance(explanation, str) or not explanation.strip():
            _drop("missing or empty explanation")
            continue
        if not isinstance(source_index, int) or not (1 <= source_index <= num_sources):
            _drop("missing or out-of-range source_index")
            continue

        cleaned_options = None

        if q_type == "mcq":
            if not isinstance(options, list) or len(options) != 4:
                _drop("mcq does not have exactly 4 options")
                continue
            # Gemini sometimes prefixes its own option text with a letter
            # (e.g. "A) The atmospheric cycle") even though it also
            # returns a separate lettered correctAnswer -- strip a leading
            # "A) "/"A. "/"A: " style prefix so the option isn't rendered
            # double-lettered (e.g. "A. A) ...").
            option_texts = [
                re.sub(r'^[A-Da-d][\.\):-]\s*', '', o.strip())
                for o in options if isinstance(o, str) and o.strip()
            ]
            if len(option_texts) != 4:
                _drop("mcq options are empty or invalid after cleanup")
                continue
            if len({o.lower() for o in option_texts}) != 4:
                _drop("mcq options are not all distinct")
                continue
            if correct_answer not in ("A", "B", "C", "D"):
                _drop("mcq correctAnswer is not A-D")
                continue
            cleaned_options = option_texts

        elif q_type == "true_false":
            if not isinstance(options, list) or [str(o).strip() for o in options] != ["True", "False"]:
                _drop("true_false options are not ['True', 'False']")
                continue
            if correct_answer not in ("A", "B"):
                _drop("true_false correctAnswer is not A/B")
                continue
            cleaned_options = ["True", "False"]

        else:
            # correctAnswer is real answer text here, not a letter -- the
            # question text must not give it away.
            if correct_answer.strip().lower() in question_text.lower():
                _drop(f"question text leaks its own answer ({q_type})")
                continue

        normalized = re.sub(r'\s+', ' ', question_text.strip().lower())
        if normalized in seen_question_text:
            _drop("duplicate question text")
            continue
        seen_question_text.add(normalized)

        cleaned = {
            "id": len(valid) + 1,
            "type": q_type,
            "bloom_level": bloom_level,
            "question": question_text.strip(),
            "correctAnswer": correct_answer.strip(),
            "explanation": explanation.strip(),
            "source_index": source_index
        }
        if cleaned_options is not None:
            cleaned["options"] = cleaned_options
        if slot_marks is not None:
            cleaned["marks"] = slot_marks
            cleaned["marking_scheme"] = marking_scheme
        valid.append(cleaned)

    return valid


def _generate_quiz_with_gemini(
    topic: str, top_pages, level_counts: dict, drop_log: list = None, recent_questions: list = None
):
    """
    Asks Gemini for a full quiz as JSON (via _generate_and_validate_questions)
    and returns the cleaned question list on success, or None if fewer than
    3 valid questions remain even after one retry -- the caller falls back
    to generate_quiz() (the local hybrid generator) in that case. Raises
    NotImplementedError for LLM_PROVIDER=local and llm.LLMUnavailableError
    on a persistently unavailable provider, same as llm.generate_json()
    itself. Does not run the Bloom level check or the missing-level top-up
    -- those are the caller's job (_check_and_fix_bloom_levels,
    _top_up_missing_levels), since they need the final assembled list, not
    whatever a single attempt happens to be.
    """
    for _attempt in range(2):  # one retry if the first pass yields too few valid questions
        questions = _generate_and_validate_questions(topic, top_pages, level_counts, drop_log, recent_questions)
        if len(questions) >= 3:
            return questions

    return None


def _top_up_missing_levels(
    questions: list, topic: str, top_pages, level_counts: dict, drop_log: list = None, recent_questions: list = None,
    marks_by_level: dict = None, paper_kind: str = "written", skip_check: bool = False
) -> tuple:
    """
    Compares what actually survived validation/checking against what was
    asked for (bloom.distribute's level_counts) and, for every level that's
    short, makes ONE extra generate_json call for just those missing slots
    (reusing the same per-level prompt rules), then validates and
    Bloom-checks the result exactly like any other batch. A level still
    short after that is left as-is -- the caller gets a plain-English
    warning for it instead of a silently smaller quiz. Returns
    (questions, warnings); never raises (an unavailable top-up call just
    means that level stays short and gets a warning).

    `marks_by_level`/`paper_kind` (Phase 5B exam papers only): forwarded to
    both the top-up generation and its own Bloom check, so topped-up
    questions still carry marks/marking_scheme.

    `skip_check` (Fix round 7b, item 2 -- the plain Quiz Builder only):
    skips this function's own check-regen-recheck cascade on the topped-up
    slots entirely, leaving them bloom_check="unchecked"/detected_level=
    None instead (the same status the local hybrid fallback already uses
    for "no independent check ran") -- a top-up is already a second
    attempt at slots the first attempt couldn't fill; this caps the whole
    quiz to at most one check-and-regenerate cascade (the one the caller
    already ran on the main batch, before top-up) instead of a second,
    separate cascade just for a handful of top-up slots.
    """
    actual_counts = Counter(q["bloom_level"] for q in questions)
    missing_counts = {
        level: needed - actual_counts.get(level, 0)
        for level, needed in level_counts.items()
        if needed > actual_counts.get(level, 0)
    }

    if not missing_counts:
        return questions, []

    try:
        topped_up = _generate_and_validate_questions(
            topic, top_pages, missing_counts, drop_log, recent_questions, marks_by_level, paper_kind
        )
    except llm.LLMUnavailableError:
        topped_up = []

    # Fix round 5 follow-up, item 1: a paper top-up (marks_by_level given)
    # uses the merged quality+level check, so its own freshly regenerated
    # candidates get an answer-key check too. Fix round 7b, item 2: the
    # plain Quiz Builder's top-up (marks_by_level is None, skip_check=True)
    # skips checking here entirely -- see this function's own docstring.
    if skip_check:
        for q in topped_up:
            q["bloom_check"] = "unchecked"
            q["detected_level"] = None
            q["reused_example"] = False
    elif marks_by_level:
        topped_up = _check_quality_and_bloom_levels(
            topped_up, topic, top_pages, drop_log, recent_questions, marks_by_level, paper_kind
        )
    else:
        topped_up = _check_and_fix_bloom_levels(
            topped_up, topic, top_pages, drop_log, recent_questions, marks_by_level, paper_kind
        )

    next_id = max((q["id"] for q in questions), default=0) + 1
    for q in topped_up:
        q["id"] = next_id
        next_id += 1

    combined = questions + topped_up
    final_counts = Counter(q["bloom_level"] for q in combined)

    warnings = []
    for level, needed in level_counts.items():
        if final_counts.get(level, 0) < needed:
            label = bloom.get_level(level).label
            warnings.append(f"Could not create enough {label} questions -- try again or pick other levels")

    return combined, warnings


QUESTION_CHECK_STATUSES = ("verified", "flagged", "unchecked", "teacher_set")
MIN_QUIZ_QUESTION_COUNT = 1
MAX_QUIZ_QUESTION_COUNT = 12
RECENT_QUESTIONS_LIMIT = 15


def _recent_question_texts(db: Session, user_id: int, topic: str, limit: int = RECENT_QUESTIONS_LIMIT) -> list:
    """
    This user's own up-to-`limit` most recently saved question *texts* for
    `topic` (case-insensitive match), newest first -- handed to the
    generation prompt as "don't repeat these". Scoped to user_id, so
    another user's questions for the same topic never appear here. Only
    the question text is read, never the answer/explanation.
    """
    rows = (
        db.query(Question.question)
        .filter(Question.user_id == user_id, Question.topic.ilike(_escape_like(topic), escape="\\"))
        .order_by(Question.created_at.desc())
        .limit(limit)
        .all()
    )
    return [row[0] for row in rows]


def _resolve_question_source(db: Session, top_pages, source_index):
    """
    Maps a validated question's source_index back to the actual Page/Book it
    was grounded in -- never trusting an id the model might have invented,
    only the position within the same top_pages list the prompt was built
    from. Returns (source_dict_or_None, book_id_or_None, page_id_or_None).
    """
    if not isinstance(source_index, int) or not (1 <= source_index <= len(top_pages)):
        return None, None, None

    _, page = top_pages[source_index - 1]
    book = db.query(Book).filter(Book.id == page.book_id).first()
    if not book:
        return None, page.book_id, page.id

    return {"book_name": book.name, "page_number": page.page_number}, page.book_id, page.id


def _mark_bank_duplicates(db: Session, user_id: int, questions: list) -> dict:
    """
    Fix round 4, item 6: compares each of `questions` (about to be saved)
    against this user's existing Bank questions -- same similarity rule
    as _drop_near_duplicates (items 3/6 share one check) -- so a
    near-duplicate is MARKED, not silently skipped (the AI call that
    wrote it already happened; it's kept and flagged for the teacher to
    review, via Question.duplicate_of_id) rather than a paper ever
    picking two versions of the same question.

    Returns {question_text: existing_question_id} for whichever of
    `questions` turned out to be a near-duplicate of something already in
    the bank. At most ONE extra embed_documents() call for this whole
    batch, regardless of how many questions need the escalation.
    """
    existing = db.query(Question.id, Question.question).filter(Question.user_id == user_id).all()
    if not existing:
        return {}

    duplicate_of = {}
    embedding_candidates = []  # (new_text, existing_id, existing_text)

    for q in questions:
        text = q["question"]
        for existing_id, existing_text in existing:
            if _jaccard_similarity(text, existing_text) >= NEAR_DUPLICATE_JACCARD_THRESHOLD:
                duplicate_of[text] = existing_id
                break
        if text in duplicate_of:
            continue
        for existing_id, existing_text in existing:
            if _shares_grounding_terms(text, existing_text):
                embedding_candidates.append((text, existing_id, existing_text))

    if not embedding_candidates:
        return duplicate_of

    texts_to_embed = []
    text_index = {}
    for new_text, _existing_id, existing_text in embedding_candidates:
        for t in (new_text, existing_text):
            if t not in text_index:
                text_index[t] = len(texts_to_embed)
                texts_to_embed.append(t)

    try:
        vectors = embeddings.embed_documents(texts_to_embed)
    except embeddings.EmbeddingServiceBusyError:
        return duplicate_of

    for new_text, existing_id, existing_text in embedding_candidates:
        if new_text in duplicate_of:
            continue
        similarity = float(vectors[text_index[new_text]] @ vectors[text_index[existing_text]])
        if similarity >= NEAR_DUPLICATE_EMBEDDING_THRESHOLD:
            duplicate_of[new_text] = existing_id

    return duplicate_of


def _save_generated_questions(db: Session, user_id: int, topic: str, questions: list, top_pages) -> list:
    """
    Persists every question in `questions` as its own Question row and
    returns the API response list for them -- the existing fields plus
    question_id, bloom_level/bloom_label/bloom_check/detected_level,
    source, and duplicate_of_id (Fix round 4, item 6). `top_pages`
    resolves each question's source_index (absent entirely for local
    hybrid-fallback questions, which get a null source).
    """
    duplicate_of_by_text = _mark_bank_duplicates(db, user_id, questions)

    pending = []
    for q in questions:
        source, book_id, page_id = _resolve_question_source(db, top_pages, q.get("source_index"))
        db_question = Question(
            user_id=user_id,
            book_id=book_id,
            page_id=page_id,
            topic=topic,
            type=q["type"],
            bloom_level=q["bloom_level"],
            bloom_check=q["bloom_check"],
            detected_level=q.get("detected_level"),
            question=q["question"],
            options=json.dumps(q["options"]) if q.get("options") else None,
            correct_answer=q["correctAnswer"],
            explanation=q["explanation"],
            duplicate_of_id=duplicate_of_by_text.get(q["question"]),
        )
        db.add(db_question)
        pending.append((q, db_question, source))

    db.flush()

    response_questions = []
    for q, db_question, source in pending:
        level = bloom.get_level(q["bloom_level"])
        item = {
            "id": q["id"],
            "type": q["type"],
            "question": q["question"],
            "correctAnswer": q["correctAnswer"],
            "explanation": q["explanation"],
            "question_id": db_question.id,
            "bloom_level": q["bloom_level"],
            "bloom_label": level.label,
            "bloom_check": q["bloom_check"],
            "detected_level": q.get("detected_level"),
            "source": source,
            "duplicate_of_id": db_question.duplicate_of_id,
        }
        if "options" in q:
            item["options"] = q["options"]
        response_questions.append(item)

    db.commit()
    return response_questions


# Fix round 4, item 5: a topic typed/pasted with surrounding quotes (the
# UI showed '"CPU scheduling and deadlock"' as the quiz heading, and the
# same stray quotes in every Bank label for it) is cleaned once here, at
# the point a topic first enters the pipeline -- everything downstream
# (the heading, Question.topic, recent_questions matching, Bank labels)
# already gets the clean version, since it's never saved with quotes in
# the first place.
_SURROUNDING_QUOTE_PATTERN = re.compile(r'^[\'"‘’“”]+|[\'"‘’“”]+$')


def _clean_topic(topic: str) -> str:
    return _SURROUNDING_QUOTE_PATTERN.sub('', topic.strip()).strip()


def _parse_book_ids(raw: str | None, db: Session, user_id: int) -> list | None:
    """
    Parses a comma-separated list of book ids (Fix round 4, item 1's
    "Choose document(s)" -- mirrors `levels`' own comma-separated style).
    None/empty means "all of this user's ready documents" (the default),
    returned as None so retrieve() uses its normal whole-user cache
    instead of a scoped lookup. Raises ValueError (caller turns this into
    a 422) naming the id(s) that aren't a real, ready document owned by
    this user.
    """
    if raw is None or not str(raw).strip():
        return None

    try:
        ids = [int(part.strip()) for part in str(raw).split(",") if part.strip()]
    except ValueError:
        raise ValueError(f"book_ids must be a comma-separated list of numbers, got '{raw}'") from None

    if not ids:
        return None

    owned_ready_ids = {
        row[0] for row in db.query(Book.id).filter(
            Book.id.in_(ids), Book.user_id == user_id, Book.status == "ready"
        ).all()
    }
    unknown = [str(i) for i in ids if i not in owned_ready_ids]
    if unknown:
        raise ValueError(f"Unknown or not-ready document id(s): {', '.join(unknown)}")

    return ids


@app.get("/generate-quiz")
@limiter.limit("5/minute", key_func=_user_rate_limit_key)
def generate_ai_quiz(
    request: Request,
    topic: str,
    levels: str | None = None,
    count: int = 6,
    book_ids: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    topic = _clean_topic(topic)

    try:
        requested_levels = bloom.parse_levels(levels)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    try:
        requested_book_ids = _parse_book_ids(book_ids, db, current_user.id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    if not (MIN_QUIZ_QUESTION_COUNT <= count <= MAX_QUIZ_QUESTION_COUNT):
        raise HTTPException(
            status_code=422,
            detail=f"count must be between {MIN_QUIZ_QUESTION_COUNT} and {MAX_QUIZ_QUESTION_COUNT}."
        )

    if not user_has_documents(db, current_user.id):
        return {
            "topic": topic,
            "quiz": _pending_documents_message_or_none(db, current_user.id) or "Not enough information found in uploaded documents.",
            "questions": [],
            "levels": requested_levels,
            "level_counts": {},
            "warnings": []
        }

    if needs_reembedding(db, current_user.id):
        return {
            "topic": topic,
            "quiz": "Your documents need re-indexing",
            "questions": [],
            "levels": requested_levels,
            "level_counts": {},
            "warnings": []
        }

    # Fix round 7b, item 1: step timing + AI call count, logged once at the
    # end -- topic only (never question/answer text, never a secret), same
    # spirit as /chat's own retrieval=/generate= timing log.
    _reset_ai_call_counter()
    quiz_started_at = time.perf_counter()

    retrieval_started_at = time.perf_counter()
    top_pages = _retrieve_or_503(
        db, current_user.id, topic, top_k=5, apply_threshold=True, book_ids=requested_book_ids
    )
    retrieval_seconds = time.perf_counter() - retrieval_started_at

    # Relevance checking using both cosine similarity and lexical overlap
    relevance_started_at = time.perf_counter()
    temp_context = " ".join([page.content for _, page in top_pages])
    is_relevant = top_pages and check_context_relevance(topic, temp_context, top_pages[0][0])
    relevance_seconds = time.perf_counter() - relevance_started_at
    if not is_relevant:
        return {
            "topic": topic,
            "quiz": "Not enough information found in uploaded documents.",
            "questions": [],
            "levels": requested_levels,
            "level_counts": {},
            "warnings": []
        }

    level_counts = bloom.distribute(count, requested_levels)
    drop_log = []
    warnings = []
    recent_questions = _recent_question_texts(db, current_user.id, topic)

    generation_started_at = time.perf_counter()
    try:
        questions = _generate_quiz_with_gemini(topic, top_pages, level_counts, drop_log, recent_questions)
    except NotImplementedError:
        # LLM_PROVIDER=local has no structured JSON output -- go straight
        # to the local hybrid quiz generator below.
        questions = None
    except llm.LLMUnavailableError:
        raise HTTPException(status_code=503, detail=AI_BUSY_DETAIL)
    generation_seconds = time.perf_counter() - generation_started_at

    dedup_seconds = 0.0
    topup_seconds = 0.0
    check_seconds = 0.0

    if questions is None:
        # Fewer than 3 valid AI questions (or LLM_PROVIDER=local): fall back
        # to the local hybrid generator, which knows nothing about Bloom
        # levels -- label each question after the fact with the verb
        # classifier instead (None -> remember, the safest default) and
        # leave bloom_check "unchecked" since no independent check ran.
        # No top-up here -- the fallback generator ignores levels/count
        # entirely, so there's nothing level-shaped to compare against.
        context = "\n\n".join(page.content for _, page in top_pages)
        quiz_text, questions = generate_quiz(context, topic)
        for q in questions:
            q["bloom_level"] = bloom.classify_by_verbs(q["question"])["level"] or "remember"
            q["bloom_check"] = "unchecked"
            q["detected_level"] = None
    else:
        check_started_at = time.perf_counter()
        questions = _check_and_fix_bloom_levels(questions, topic, top_pages, drop_log, recent_questions)
        check_seconds = time.perf_counter() - check_started_at

        dedup_started_at = time.perf_counter()
        questions = _drop_near_duplicates(questions, drop_log)
        dedup_seconds = time.perf_counter() - dedup_started_at

        # Fix round 8, item 10: the Quiz Builder never checked grounding
        # at all -- a question could ask for a reason/mechanism/term the
        # retrieved sources never actually give (e.g. the live re-test's
        # "why did AI calls drop from 9 to 5?" when the slide only states
        # the two numbers, not a cause), and nothing caught it.
        questions = _filter_grounded_in_any(questions, top_pages, drop_log)

        # Fix round 7b, item 2: skip_check=True -- a missing level's top-up
        # batch used to go through this exact same check-regenerate-recheck
        # cascade AGAIN, just for those slots (up to 3 more AI calls on top
        # of the check above). A top-up is already the SECOND attempt at
        # those slots (the first attempt's questions were dropped/missing
        # for a reason); regenerating indefinitely to chase a perfect Bloom
        # match on top of that isn't worth another whole cascade of calls
        # for a handful of slots -- so topped-up questions are now left
        # bloom_check="unchecked" (same status the local hybrid fallback
        # above already uses for "no independent check ran") instead.
        topup_started_at = time.perf_counter()
        questions, warnings = _top_up_missing_levels(
            questions, topic, top_pages, level_counts, drop_log, recent_questions, skip_check=True
        )
        topup_seconds = time.perf_counter() - topup_started_at

        # Top-up's own fresh candidates need the same grounding check --
        # same reasoning as the near-duplicate re-check already applied to
        # a paper's own top-up (Fix round 5 follow-up, item 2).
        questions = _filter_grounded_in_any(questions, top_pages, drop_log)

        quiz_text = format_quiz_text(questions)

    if drop_log:
        reason_counts = Counter(drop_log)
        logger.info(
            "Quiz generation for topic '%s': %s",
            topic, "; ".join(f"dropped {count}: {reason}" for reason, count in reason_counts.items())
        )

    save_started_at = time.perf_counter()
    response_questions = _save_generated_questions(db, current_user.id, topic, questions, top_pages)
    save_seconds = time.perf_counter() - save_started_at

    actual_level_counts = {}
    for q in questions:
        actual_level_counts[q["bloom_level"]] = actual_level_counts.get(q["bloom_level"], 0) + 1

    _log_activity(db, current_user.id, "quiz_generated")

    total_seconds = time.perf_counter() - quiz_started_at
    logger.info(
        "Quiz generation for topic '%s': questions=%d retrieval=%.2fs relevance=%.2fs generate=%.2fs "
        "check=%.2fs dedup=%.2fs topup=%.2fs save=%.2fs total=%.2fs ai_calls=%d",
        topic, len(questions), retrieval_seconds, relevance_seconds, generation_seconds,
        check_seconds, dedup_seconds, topup_seconds, save_seconds, total_seconds, _ai_call_count()
    )

    return {
        "topic": topic,
        "quiz": quiz_text,
        "questions": response_questions,
        "levels": requested_levels,
        "level_counts": actual_level_counts,
        "warnings": warnings
    }


# -----------------------------
# PHASE 4B: BLOOM'S TAXONOMY LEVELS + SAVED QUESTIONS
# -----------------------------
@app.get("/bloom/levels")
def get_bloom_levels(current_user: User = Depends(get_current_user)):
    return [
        {
            "key": level.key,
            "label": level.label,
            "order": level.order,
            "description": level.description,
            "question_types": list(level.question_types)
        }
        for level in bloom.LEVELS
    ]


def _question_source(db: Session, question: Question):
    if not question.book_id:
        return None

    book = db.query(Book).filter(Book.id == question.book_id).first()
    if not book:
        return None

    page_number = None
    if question.page_id:
        page = db.query(Page).filter(Page.id == question.page_id).first()
        if page:
            page_number = page.page_number

    return {"book_name": book.name, "page_number": page_number}


def _question_papers_using(db: Session, question_id: int) -> list:
    """
    Papers that currently have a slot pointing at this question (Phase 5
    fixes from browser testing, item 9a/9c) -- a question swapped or
    regenerated out of every paper slot that once held it just comes back
    empty here, it's never deleted or specially marked; a question used in
    several papers at once (the same bank question swapped into more than
    one) lists every one of them.
    """
    rows = (
        db.query(Paper.id, Paper.title)
        .join(PaperQuestion, PaperQuestion.paper_id == Paper.id)
        .filter(PaperQuestion.question_id == question_id)
        .distinct()
        .all()
    )
    return [{"paper_id": pid, "title": title} for pid, title in rows]


def _question_summary(db: Session, question: Question) -> dict:
    level = bloom.get_level(question.bloom_level)
    # origin: a question written for a paper slot always carries `marks`
    # (Phase 5B); a plain quiz question never does -- see Question's
    # docstring in models.py. used_in_papers is about CURRENT usage, which
    # can differ from origin (a paper-origin question swapped/regenerated
    # out of every slot that held it is "paper"-origin but used nowhere).
    return {
        "question_id": question.id,
        "topic": question.topic,
        "type": question.type,
        "bloom_level": question.bloom_level,
        "bloom_label": level.label,
        "bloom_check": question.bloom_check,
        "detected_level": question.detected_level,
        "question": question.question,
        "options": json.loads(question.options) if question.options else None,
        "correct_answer": question.correct_answer,
        "explanation": question.explanation,
        "marks": question.marks,
        "marking_scheme": json.loads(question.marking_scheme) if question.marking_scheme else None,
        "created_at": question.created_at.isoformat(),
        "source": _question_source(db, question),
        "origin": "paper" if question.marks is not None else "quiz",
        "used_in_papers": _question_papers_using(db, question.id),
        "duplicate_of_id": question.duplicate_of_id,
    }


def _get_owned_question_or_404(db: Session, question_id: int, user_id: int) -> Question:
    question = db.query(Question).filter(
        Question.id == question_id,
        Question.user_id == user_id
    ).first()

    if not question:
        raise HTTPException(status_code=404, detail="Question not found")

    return question


QUESTION_SOURCE_FILTERS = ("quiz", "paper", "unused")


@app.get("/questions")
def list_questions(
    level: str | None = None,
    topic: str | None = None,
    check: str | None = None,
    source: str | None = None,
    book_id: int | None = None,
    type: str | None = None,
    limit: int = 50,
    offset: int = 0,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    level_keys = None
    if level is not None and level.strip():
        level_keys = [key.strip() for key in level.split(",") if key.strip()]
        for key in level_keys:
            if not bloom.is_valid_level(key):
                raise HTTPException(status_code=422, detail=f"Unknown Bloom's level: '{key}'")
    # Fix round 4, item 7: type chips (mcq/true_false/fill_blank/short_answer/
    # long_answer/scenario/viva/interview) -- combinable with every other
    # filter here, same comma-separated style as `level`.
    type_keys = None
    if type is not None and type.strip():
        type_keys = [key.strip() for key in type.split(",") if key.strip()]
        for key in type_keys:
            if key not in QUIZ_QUESTION_TYPES:
                raise HTTPException(status_code=422, detail=f"Unknown question type: '{key}'")
    if check is not None and check not in QUESTION_CHECK_STATUSES:
        raise HTTPException(status_code=422, detail=f"Unknown check status: '{check}'")
    if source is not None and source not in QUESTION_SOURCE_FILTERS:
        raise HTTPException(status_code=422, detail=f"Unknown source filter: '{source}'")
    if not (1 <= limit <= 200):
        raise HTTPException(status_code=422, detail="limit must be between 1 and 200.")
    if offset < 0:
        raise HTTPException(status_code=422, detail="offset must be >= 0.")

    query = db.query(Question).filter(Question.user_id == current_user.id)
    if level_keys:
        query = query.filter(Question.bloom_level.in_(level_keys))
    if type_keys:
        query = query.filter(Question.type.in_(type_keys))
    if check is not None:
        query = query.filter(Question.bloom_check == check)
    if topic is not None and topic.strip():
        query = query.filter(Question.topic.ilike(f"%{_escape_like(topic)}%", escape="\\"))
    # Fix round 4, item 7: a document dropdown -- only this user's own
    # questions can match anyway (the base filter above), so no ownership
    # check is needed beyond that; a book_id that isn't (or never was)
    # this user's own book just matches nothing, same as any other filter
    # with no results.
    if book_id is not None:
        query = query.filter(Question.book_id == book_id)
    # source: "quiz"/"paper" is ORIGIN (whether this question was ever written
    # for a paper slot, via the `marks` column -- see models.Question's
    # docstring); "unused" is CURRENT usage (no paper_questions row points at
    # it right now), which applies to quiz-origin questions too (never used
    # in a paper to begin with) as well as a paper-origin one swapped out of
    # every slot that held it (Phase 5 fixes from browser testing, item 9a).
    if source == "quiz":
        query = query.filter(Question.marks.is_(None))
    elif source == "paper":
        query = query.filter(Question.marks.isnot(None))
    elif source == "unused":
        used_subquery = db.query(PaperQuestion.question_id).filter(PaperQuestion.question_id.isnot(None))
        query = query.filter(~Question.id.in_(used_subquery))

    total = query.count()
    rows = query.order_by(Question.created_at.desc()).offset(offset).limit(limit).all()

    return {"total": total, "items": [_question_summary(db, row) for row in rows]}


@app.get("/questions/summary")
def get_questions_summary(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    base_query = db.query(Question).filter(Question.user_id == current_user.id)

    total = base_query.count()
    flagged = base_query.filter(Question.bloom_check == "flagged").count()

    by_level = {
        level_key: count
        for level_key, count in db.query(Question.bloom_level, func.count(Question.id))
        .filter(Question.user_id == current_user.id)
        .group_by(Question.bloom_level)
        .all()
    }

    return {"total": total, "by_level": by_level, "flagged": flagged}


class QuestionUpdateRequest(BaseModel):
    question: str | None = None
    options: list | None = None
    correct_answer: str | None = None
    explanation: str | None = None
    bloom_level: str | None = None
    marking_scheme: list | None = None


@app.patch("/questions/{question_id}")
def update_question(
    question_id: int,
    payload: QuestionUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    question = _get_owned_question_or_404(db, question_id, current_user.id)

    new_question_text = payload.question if payload.question is not None else question.question
    new_options = payload.options if payload.options is not None else (
        json.loads(question.options) if question.options else None
    )
    new_correct_answer = payload.correct_answer if payload.correct_answer is not None else question.correct_answer
    new_explanation = payload.explanation if payload.explanation is not None else question.explanation

    if not isinstance(new_question_text, str) or not new_question_text.strip():
        raise HTTPException(status_code=400, detail="question cannot be empty.")
    if not isinstance(new_correct_answer, str) or not new_correct_answer.strip():
        raise HTTPException(status_code=400, detail="correct_answer cannot be empty.")
    if not isinstance(new_explanation, str) or not new_explanation.strip():
        raise HTTPException(status_code=400, detail="explanation cannot be empty.")

    if question.type == "mcq":
        option_texts = [str(o).strip() for o in (new_options or []) if str(o).strip()]
        if len(option_texts) != 4:
            raise HTTPException(status_code=400, detail="mcq questions need exactly 4 options.")
        if len({o.lower() for o in option_texts}) != 4:
            raise HTTPException(status_code=400, detail="mcq options must be 4 distinct values.")
        if new_correct_answer not in ("A", "B", "C", "D"):
            raise HTTPException(status_code=400, detail="mcq correct_answer must be A, B, C, or D.")
        new_options = option_texts
    elif question.type == "true_false":
        if [str(o).strip() for o in (new_options or [])] != ["True", "False"]:
            raise HTTPException(status_code=400, detail='true_false options must be ["True", "False"].')
        if new_correct_answer not in ("A", "B"):
            raise HTTPException(status_code=400, detail="true_false correct_answer must be A or B.")
        new_options = ["True", "False"]
    else:
        new_options = None  # other types never carry options

    question.question = new_question_text.strip()
    question.options = json.dumps(new_options) if new_options is not None else None
    question.correct_answer = new_correct_answer.strip()
    question.explanation = new_explanation.strip()

    if payload.bloom_level is not None:
        if not bloom.is_valid_level(payload.bloom_level):
            raise HTTPException(status_code=422, detail=f"Unknown Bloom's level: '{payload.bloom_level}'")
        if question.type not in bloom.get_level(payload.bloom_level).question_types:
            raise HTTPException(
                status_code=400,
                detail=f"Question type '{question.type}' is not valid for Bloom level '{payload.bloom_level}'."
            )
        question.bloom_level = payload.bloom_level
        question.bloom_check = "teacher_set"
        question.detected_level = None

    if payload.marking_scheme is not None:
        if question.marks is None:
            raise HTTPException(
                status_code=400, detail="This question has no marks to check a marking scheme against."
            )
        if not isinstance(payload.marking_scheme, list) or not payload.marking_scheme:
            raise HTTPException(status_code=400, detail="marking_scheme must be a non-empty list.")
        cleaned_scheme = []
        scheme_total = 0
        for point in payload.marking_scheme:
            if (
                not isinstance(point, dict)
                or not isinstance(point.get("point"), str) or not point["point"].strip()
                or not isinstance(point.get("marks"), int)
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Each marking_scheme point needs a 'point' string and an integer 'marks'."
                )
            cleaned_scheme.append({"point": point["point"].strip(), "marks": point["marks"]})
            scheme_total += point["marks"]
        if scheme_total != question.marks:
            raise HTTPException(
                status_code=400,
                detail=f"marking_scheme marks must sum to {question.marks} (got {scheme_total})."
            )
        question.marking_scheme = json.dumps(cleaned_scheme)

    db.commit()
    return _question_summary(db, question)


# Fix round 5, item 2 (PART A): when a teacher edits an answer, the
# marking scheme needs to change to match it too -- rather than making
# them rewrite every point by hand, one explicit, teacher-initiated AI
# call drafts a new scheme for the edited answer, which the teacher still
# reviews/adjusts before saving (via the PATCH above). This is a one-off
# user action, not an automatic per-question check, so it doesn't count
# against the "no AI call per question" batching rule elsewhere.
MARKING_SCHEME_SYNC_SCHEMA = {
    "type": "object",
    "properties": {
        "marking_scheme": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "point": {"type": "string"},
                    "marks": {"type": "integer"}
                },
                "required": ["point", "marks"]
            }
        }
    },
    "required": ["marking_scheme"]
}


def _build_marking_scheme_sync_prompt(question: "Question", correct_answer: str, explanation: str | None) -> str:
    explanation_block = f"\nExplanation/notes: {explanation}\n" if explanation else ""
    return (
        f"Write a marking scheme for this exam question's answer, worth EXACTLY "
        f"{question.marks} marks in total.\n\n"
        f"Question: {question.question}\n\nAnswer: {correct_answer}\n{explanation_block}\n"
        "Return marking_scheme: a list of {point, marks} key points this exact "
        f"answer covers, whose marks sum to EXACTLY {question.marks} (e.g. a 2-mark "
        "answer needs 2 points worth 1 each, or 1 point worth 2)."
    )


def _clean_marking_scheme_sync_result(result, marks: int):
    if not isinstance(result, dict):
        return None
    raw_scheme = result.get("marking_scheme")
    if not isinstance(raw_scheme, list) or not raw_scheme:
        return None
    cleaned = []
    for point in raw_scheme:
        if not isinstance(point, dict):
            continue
        text, pts = point.get("point"), point.get("marks")
        if isinstance(text, str) and text.strip() and isinstance(pts, int):
            cleaned.append({"point": text.strip(), "marks": pts})
    if not cleaned or sum(p["marks"] for p in cleaned) != marks:
        return None
    return cleaned


class MarkingSchemeSyncRequest(BaseModel):
    correct_answer: str
    explanation: str | None = None


@app.post("/questions/{question_id}/sync-marking-scheme")
@limiter.limit("10/minute", key_func=_user_rate_limit_key)
def sync_question_marking_scheme(
    request: Request,
    question_id: int,
    payload: MarkingSchemeSyncRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Drafts a marking scheme matching `payload.correct_answer` -- never saved here; the teacher reviews/adjusts it and saves via PATCH /questions/{id} like any other edit."""
    question = _get_owned_question_or_404(db, question_id, current_user.id)
    if question.marks is None:
        raise HTTPException(status_code=400, detail="This question has no marks to build a marking scheme for.")
    if not payload.correct_answer.strip():
        raise HTTPException(status_code=400, detail="correct_answer cannot be empty.")

    prompt = _build_marking_scheme_sync_prompt(question, payload.correct_answer.strip(), payload.explanation)
    try:
        result = llm.generate_json(prompt, schema=MARKING_SCHEME_SYNC_SCHEMA)
    except llm.LLMUnavailableError:
        raise HTTPException(status_code=503, detail=AI_BUSY_DETAIL)

    marking_scheme = _clean_marking_scheme_sync_result(result, question.marks)
    if marking_scheme is None:
        raise HTTPException(
            status_code=422, detail="Couldn't build a marking scheme matching this answer. Try again."
        )
    return {"marking_scheme": marking_scheme}


@app.delete("/questions/unused")
def delete_unused_questions(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Deletes every one of the caller's bank questions not currently
    referenced by any paper slot (Phase 5 fixes from browser testing, item
    9b) -- the Question Bank's "Delete unused questions" cleanup button.
    Quiz questions (never used in a paper to begin with) and a paper
    question swapped/regenerated out of every slot that held it are both
    "unused" by this definition; a question still used in even one paper
    (including an old draft) is left untouched. Declared before
    DELETE /questions/{question_id} so "unused" is never parsed as an id.
    """
    used_subquery = db.query(PaperQuestion.question_id).filter(PaperQuestion.question_id.isnot(None))
    unused = db.query(Question).filter(
        Question.user_id == current_user.id, ~Question.id.in_(used_subquery)
    ).all()
    deleted = len(unused)
    for question in unused:
        db.delete(question)
    db.commit()
    return {"deleted": deleted}


@app.delete("/questions/{question_id}")
def delete_question(
    question_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    question = _get_owned_question_or_404(db, question_id, current_user.id)
    db.delete(question)
    db.commit()
    return {"status": "Question deleted successfully"}


class RegenerateQuestionRequest(BaseModel):
    type: str | None = None


@app.post("/questions/{question_id}/regenerate")
@limiter.limit("10/minute", key_func=_user_rate_limit_key)
def regenerate_question(
    request: Request,
    question_id: int,
    payload: RegenerateQuestionRequest | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Writes ONE new question for the same topic and the same bloom_level as
    `question_id` (optionally a different type, still allowed at that
    level), reusing the exact same sources-based generation and Bloom
    level check as /generate-quiz (Phase 4B), and replaces the row's
    content in place -- same id, same topic, same bloom_level.
    """
    question = _get_owned_question_or_404(db, question_id, current_user.id)
    level = bloom.get_level(question.bloom_level)

    new_type = payload.type if payload and payload.type else question.type
    if new_type not in level.question_types:
        raise HTTPException(
            status_code=400,
            detail=f"Question type '{new_type}' is not valid for Bloom level '{question.bloom_level}'."
        )

    top_pages = _retrieve_or_503(db, current_user.id, question.topic, top_k=5, apply_threshold=True)
    if not top_pages:
        raise HTTPException(
            status_code=400,
            detail="Not enough information found in uploaded documents to regenerate this question."
        )

    recent_questions = _recent_question_texts(db, current_user.id, question.topic)
    drop_log = []
    level_counts = {question.bloom_level: 1}

    # First attempt asks for `new_type`; if that comes up empty, one retry
    # tries a *different* allowed type for this level (if the level has
    # one) rather than just asking the same question again and hoping.
    fallback_types = [t for t in level.question_types if t != new_type]
    types_to_try = [new_type] + fallback_types[:1]

    try:
        candidates = []
        for candidate_type in types_to_try:
            batch = _generate_and_validate_questions(
                question.topic, top_pages, level_counts, drop_log, recent_questions
            )
            candidates = [q for q in batch if q["type"] == candidate_type]
            if candidates:
                new_type = candidate_type
                break
    except llm.LLMUnavailableError:
        raise HTTPException(status_code=503, detail=AI_BUSY_DETAIL)

    if drop_log:
        reason_counts = Counter(drop_log)
        logger.info(
            "Question regeneration for topic '%s': %s",
            question.topic, "; ".join(f"dropped {count}: {reason}" for reason, count in reason_counts.items())
        )

    if not candidates:
        raise HTTPException(
            status_code=422,
            detail="Couldn't write a different question on this topic. Try another question type, or edit this one yourself."
        )

    new_question = candidates[0]
    new_question["id"] = 1
    [new_question] = _check_and_fix_bloom_levels(
        [new_question], question.topic, top_pages, drop_log, recent_questions
    )

    _, book_id, page_id = _resolve_question_source(db, top_pages, new_question.get("source_index"))

    question.type = new_question["type"]
    question.bloom_check = new_question["bloom_check"]
    question.detected_level = new_question.get("detected_level")
    question.question = new_question["question"]
    question.options = json.dumps(new_question["options"]) if new_question.get("options") else None
    question.correct_answer = new_question["correctAnswer"]
    question.explanation = new_question["explanation"]
    question.book_id = book_id
    question.page_id = page_id

    db.commit()
    return _question_summary(db, question)


# -----------------------------
# PHASE 5B: EXAM PAPER GENERATION
# -----------------------------
class _SourceWindow:
    """
    Adapts a contiguous block of a book's Page rows into the single-object
    shape _build_quiz_prompt/_resolve_question_source/_classify_questions_
    with_gemini already expect from a (score, page) tuple's page half --
    this lets paper generation reuse every one of those functions
    completely unmodified. `.content` joins the block's chunks so the
    model sees them as one numbered source; `.book_id`/`.id`/`.page_number`
    all come from the block's first page (good enough for "where did this
    come from" attribution -- paper slots don't need per-paragraph
    precision).
    """
    def __init__(self, pages: list):
        self.pages = pages
        self.content = "\n\n".join(p.content for p in pages)
        self.book_id = pages[0].book_id
        self.id = pages[0].id
        self.page_number = pages[0].page_number


def _windows_from_pages(pages: list, num_slots: int, window_size: int) -> list:
    """
    Splits one already-ordered list of Page rows into `num_slots` non-
    overlapping contiguous blocks spread evenly through it, each wrapped
    in a _SourceWindow of up to `window_size` pages. Shrinks each window
    automatically when a block has fewer than `window_size` pages, and
    reuses pages (a 1-page window) rather than returning fewer than
    `num_slots` windows when `pages` is shorter than `num_slots`.
    """
    if not pages or num_slots <= 0:
        return []

    total = len(pages)
    boundaries = [round(i * total / num_slots) for i in range(num_slots + 1)]

    windows = []
    for i in range(num_slots):
        start, end = boundaries[i], boundaries[i + 1]
        if end <= start:
            start = min(start, total - 1)
            end = start + 1
        end = min(end, total)
        block = pages[start:end]

        if len(block) > window_size:
            center = len(block) // 2
            offset = max(0, center - window_size // 2)
            block = block[offset:offset + window_size]

        windows.append(_SourceWindow(block))

    return windows


def _group_pages_by_unit(pages: list) -> dict:
    """
    Groups already-ordered pages by their detected `unit_label` (e.g.
    "unit 2"), preserving the order each label first appears in. Pages
    with no detected unit (unit_label is None -- a document with no
    "Unit N"/"Chapter N"/"Module N" headings at all, or a book's very
    first pages before its first heading) share the `None` key.
    """
    groups = {}
    for p in pages:
        groups.setdefault(p.unit_label, []).append(p)
    return groups


def _assign_source_windows(db: Session, book_id: int, num_slots: int, window_size: int = 3) -> list:
    """
    Picks `num_slots` _SourceWindow's worth of a book's Page rows (ordered
    by page_number, chunk_number) -- so a paper's questions are grounded
    across the WHOLE document instead of just the most topically-relevant
    chunks (unlike plain quiz generation's retrieve()), and no chunk is
    used twice within one call. Returns exactly `num_slots` windows (empty
    list if the book has no indexed pages at all). Front-matter chunks
    (title/agenda/contents pages) are excluded, so a paper question is
    never written about the document itself (Fix round 5, item 3).

    Fix round 6, item 9: when the book has more than one detected
    syllabus unit (Page.unit_label), slots are spread ROUND-ROBIN across
    those units instead of purely by page position -- a position-only
    split gives whichever unit happens to have more raw pages more
    windows (and so, more questions) even when every unit should count
    equally in a "balanced" paper. A book with no detected units at all
    (or only one) falls back to the plain position-based split exactly as
    before.
    """
    pages = (
        db.query(Page)
        .filter(Page.book_id == book_id, Page.is_front_matter.is_(False))
        .order_by(Page.page_number, Page.chunk_number)
        .all()
    )
    if not pages or num_slots <= 0:
        return []

    units = _group_pages_by_unit(pages)
    if len(units) <= 1:
        return _windows_from_pages(pages, num_slots, window_size)

    unit_page_lists = list(units.values())
    slot_counts = [0] * len(unit_page_lists)
    for i in range(num_slots):
        slot_counts[i % len(unit_page_lists)] += 1

    windows = []
    for unit_pages, count in zip(unit_page_lists, slot_counts):
        windows.extend(_windows_from_pages(unit_pages, count, window_size))
    return windows


def _unit_label_for_window(window) -> str:
    """
    The syllabus unit (document_parsers.detect_unit_label) most of this
    window's pages share, or None if none of them have one -- a document
    with no detected "Unit N"/"Chapter N"/"Module N" headings just
    returns None for every one of its windows (Fix round 5 follow-up,
    item 3).
    """
    labels = [p.unit_label for p in window.pages if p.unit_label]
    if not labels:
        return None
    return Counter(labels).most_common(1)[0][0]


def _pattern_to_dict(pattern: paper.Pattern) -> dict:
    return {
        "key": pattern.key,
        "name": pattern.name,
        "duration_minutes": pattern.duration_minutes,
        "paper_kind": pattern.paper_kind,
        "sections": [
            {
                "key": s.key, "title": s.title, "instructions": s.instructions,
                "marks_each": s.marks_each, "num_questions": s.num_questions,
                "choice": s.choice, "attempt": s.attempt,
                "unit_hint": s.unit_hint, "co_hint": s.co_hint,
            }
            for s in pattern.sections
        ],
    }


def _pattern_from_dict(d: dict) -> paper.Pattern:
    sections = tuple(
        paper.Section(
            key=s["key"],
            title=s.get("title", s["key"]),
            instructions=s.get("instructions", ""),
            marks_each=s["marks_each"],
            num_questions=s["num_questions"],
            choice=s.get("choice", "none"),
            attempt=s.get("attempt"),
            unit_hint=(s.get("unit_hint") or "").strip() or None,
            co_hint=(s.get("co_hint") or "").strip() or None,
        )
        for s in d.get("sections", [])
    )
    return paper.Pattern(
        key=d.get("key", "custom"),
        name=d.get("name", "Custom Pattern"),
        duration_minutes=d.get("duration_minutes", 60),
        sections=sections,
        paper_kind=d.get("paper_kind", "written"),
    )


def _book_weight(db: Session, book_id: int) -> int:
    return db.query(Page).filter(Page.book_id == book_id).count()


UNIT_WEIGHTING_MODES = ("equal", "by_size", "custom")


def _resolve_unit_weights(db: Session, books: list, unit_weighting: str, custom_weights: dict | None) -> dict:
    """
    Maps each selected book to the weight its unit gets in paper.plan_paper,
    per `unit_weighting`:
      - "equal" (default): every unit weighted 1 -- the plan spreads marks
        evenly across documents regardless of how much either one has.
      - "by_size": weighted by chunk count (what Phase 5B originally always
        did) -- a bigger document earns a bigger share of the paper.
      - "custom": the teacher's own `custom_weights` ({book_id: weight},
        JSON string keys), which must cover every selected book with a
        positive number.
    Returns {book_id: weight}. Raises HTTPException(422) for a bad/missing
    custom weight.
    """
    if unit_weighting == "custom":
        weights = {}
        for book in books:
            raw = (custom_weights or {}).get(str(book.id))
            if not isinstance(raw, (int, float)) or raw <= 0:
                raise HTTPException(
                    status_code=422,
                    detail=[f"unit_weights is missing a positive weight for book '{book.name}' (id {book.id})."]
                )
            weights[book.id] = float(raw)
        return weights

    if unit_weighting == "by_size":
        return {book.id: (_book_weight(db, book.id) or 1) for book in books}

    return {book.id: 1 for book in books}  # "equal"


# Fix round 9, item 2: a rough, deliberately conservative estimate of how
# many genuinely distinct questions the chosen documents can support --
# surfaced as a paper-creation warning so a teacher sees it BEFORE
# spending minutes generating a paper whose pattern needs more than the
# content can give (a live re-test: a 3-page/9-chunk document only
# managed 19 distinct questions for a 28-slot paper once near-duplicate
# dedup kicked in). ~2 distinct questions per chunk matches that same
# re-test's own ratio (19 / 9 ~= 2.1) -- not exact, just enough to flag a
# mismatch too big to be a fluke; the teacher can still continue anyway.
QUESTIONS_PER_CHUNK_CAPACITY_ESTIMATE = 2


def _estimate_question_capacity(db: Session, book_ids: list) -> int:
    chunk_count = (
        db.query(Page)
        .filter(Page.book_id.in_(book_ids), Page.is_front_matter.is_(False))
        .count()
    )
    return chunk_count * QUESTIONS_PER_CHUNK_CAPACITY_ESTIMATE


def _capacity_warning(capacity: int, slots_needed: int) -> str | None:
    if slots_needed <= capacity:
        return None
    return (
        f"These documents can support about {capacity} distinct questions, but this "
        f"paper's pattern needs {slots_needed}. Add more documents or reduce the "
        "number of questions, or continue anyway and some slots may stay empty."
    )


def _slot_label(slot: "PaperQuestion") -> str:
    option_suffix = f" ({slot.option})" if slot.option else ""
    return f"Section '{slot.section}' question {slot.number}{option_suffix}"


class PaperCreateRequest(BaseModel):
    title: str
    subject: str | None = None
    # Fix round 6, item 4: all optional, printed in the Word header only
    # when filled in -- see models.Paper's own docstring.
    subject_code: str | None = None
    exam_date: str | None = None
    class_division: str | None = None
    institution: str | None = None
    pattern_key: str | None = None
    pattern: dict | None = None
    bloom_preset: str | None = None
    bloom_targets: dict | None = None
    book_ids: list[int]
    duration_minutes: int | None = None
    unit_weighting: str | None = None  # "equal" (default) | "by_size" | "custom"
    unit_weights: dict[str, float] | None = None  # required when unit_weighting == "custom"


class PaperUpdateRequest(BaseModel):
    title: str | None = None
    subject: str | None = None
    subject_code: str | None = None
    exam_date: str | None = None
    class_division: str | None = None
    institution: str | None = None
    duration_minutes: int | None = None


class SlotSwapRequest(BaseModel):
    question_id: int


def _get_owned_paper_or_404(db: Session, paper_id: int, user_id: int) -> Paper:
    paper_row = db.query(Paper).filter(Paper.id == paper_id, Paper.user_id == user_id).first()
    if not paper_row:
        raise HTTPException(status_code=404, detail="Paper not found")
    return paper_row


def _get_paper_slot_or_404(db: Session, paper_id: int, slot_id: int) -> PaperQuestion:
    slot = db.query(PaperQuestion).filter(
        PaperQuestion.id == slot_id, PaperQuestion.paper_id == paper_id
    ).first()
    if not slot:
        raise HTTPException(status_code=404, detail="Slot not found")
    return slot


def _paper_summary(paper_row: Paper) -> dict:
    # total_marks is what a student actually answers (paper.total_marks()
    # -- e.g. 50 for mid_sem_50's "any 4 of 5" section), not marks_on_paper
    # (55, every printed question). Phase 5E EXTRA fix: this used to sum
    # marks_on_paper and call it total_marks.
    pattern_obj = _pattern_from_dict(json.loads(paper_row.pattern))
    return {
        "id": paper_row.id,
        "title": paper_row.title,
        "status": paper_row.status,
        "total_marks": paper.total_marks(pattern_obj),
        "created_at": paper_row.created_at.isoformat() if paper_row.created_at else None,
    }


def _compute_blueprint_actual(db: Session, paper_row: Paper) -> dict:
    """
    Marks per level and per unit from the questions actually saved into
    this paper's slots so far. A flagged question (the independent
    checker disagreed with its intended level) counts at its DETECTED
    level here, not the intended one it was planned/written for -- unlike
    blueprint_target/blueprint_planned, which both describe the PLAN and
    so always use the intended level, "actual" is meant to show the real
    mix of what's really on the paper right now (Phase 5 fixes from
    browser testing, item 3); the mismatch itself is still listed in
    `warnings` separately. `by_level` and `by_unit` count only one option
    of an either_or pair (marks_on_paper convention -- what a student
    actually scores), same as blueprint_target/blueprint_planned.

    Fix round 6, item 5: `by_unit_options_only` additionally counts ONLY
    the option "b" slots, per unit -- marks a document was ALSO drawn on
    for an either_or question's unanswered alternative, which by_unit
    alone hides entirely (a document used only as either_or options
    could show 0 marks in by_unit even though two whole questions were
    written from it). The export route shows both, e.g. "21 + 20 in
    options", so a paper that looks unbalanced by by_unit alone can still
    be seen as fairly drawing on every document once both are shown.
    """
    all_slots = (
        db.query(PaperQuestion)
        .filter(PaperQuestion.paper_id == paper_row.id, PaperQuestion.question_id.isnot(None))
        .all()
    )
    main_slots = [s for s in all_slots if s.option in (None, "a")]
    option_b_slots = [s for s in all_slots if s.option == "b"]

    by_level = {level: 0 for level in bloom.level_keys()}
    by_unit = {}
    by_unit_options_only = {}

    if all_slots:
        question_ids = [s.question_id for s in all_slots]
        questions_by_id = {
            q.id: q for q in db.query(Question).filter(Question.id.in_(question_ids)).all()
        }
        for slot in main_slots:
            question = questions_by_id.get(slot.question_id)
            if not question:
                continue
            effective_level = (
                question.detected_level
                if question.bloom_check == "flagged" and question.detected_level
                else question.bloom_level
            )
            by_level[effective_level] = by_level.get(effective_level, 0) + slot.marks
            if slot.book_id is not None:
                by_unit[slot.book_id] = by_unit.get(slot.book_id, 0) + slot.marks
        for slot in option_b_slots:
            if slot.book_id is not None and questions_by_id.get(slot.question_id):
                by_unit_options_only[slot.book_id] = by_unit_options_only.get(slot.book_id, 0) + slot.marks

    return {"by_level": by_level, "by_unit": by_unit, "by_unit_options_only": by_unit_options_only}


def _paper_detail(db: Session, paper_row: Paper) -> dict:
    slots = (
        db.query(PaperQuestion)
        .filter(PaperQuestion.paper_id == paper_row.id)
        .order_by(PaperQuestion.position)
        .all()
    )
    question_ids = [s.question_id for s in slots if s.question_id]
    questions_by_id = {
        q.id: q for q in db.query(Question).filter(Question.id.in_(question_ids)).all()
    } if question_ids else {}

    slot_items = [
        {
            "id": slot.id,
            "section": slot.section,
            "number": slot.number,
            "option": slot.option,
            "marks": slot.marks,
            "bloom_level": slot.bloom_level or None,
            "book_id": slot.book_id,
            "question": _question_summary(db, questions_by_id[slot.question_id])
            if slot.question_id in questions_by_id else None,
        }
        for slot in slots
    ]

    plan = json.loads(paper_row.plan)
    pattern_dict = json.loads(paper_row.pattern)
    # marks_on_paper (marks_on_paper convention): the basis plan_paper()
    # itself used for blueprint_target's percentages -- kept as-is here.
    # total_marks (what a student actually answers, e.g. 50 not 55 for
    # mid_sem_50) is exposed separately below for display (Phase 5E EXTRA).
    paper_total = sum(s["marks"] for s in plan if s.get("option") in (None, "a"))
    bloom_targets = json.loads(paper_row.bloom_targets)

    blueprint_target = {
        level: round((bloom_targets.get(level, 0) / 100.0) * paper_total, 2)
        for level in bloom.level_keys()
    }
    blueprint_planned_by_level = {level: 0 for level in bloom.level_keys()}
    blueprint_planned_by_unit = {}
    # Fix round 6, item 5: see _compute_blueprint_actual's by_unit_options_only.
    blueprint_planned_by_unit_options_only = {}
    for s in plan:
        if s.get("option") == "b":
            if s.get("unit_id") is not None:
                blueprint_planned_by_unit_options_only[s["unit_id"]] = (
                    blueprint_planned_by_unit_options_only.get(s["unit_id"], 0) + s["marks"]
                )
            continue
        if s.get("bloom_level"):
            blueprint_planned_by_level[s["bloom_level"]] = (
                blueprint_planned_by_level.get(s["bloom_level"], 0) + s["marks"]
            )
        if s.get("unit_id") is not None:
            blueprint_planned_by_unit[s["unit_id"]] = blueprint_planned_by_unit.get(s["unit_id"], 0) + s["marks"]

    return {
        "id": paper_row.id,
        "title": paper_row.title,
        "subject": paper_row.subject,
        "subject_code": paper_row.subject_code,
        "exam_date": paper_row.exam_date,
        "class_division": paper_row.class_division,
        "institution": paper_row.institution,
        "pattern": pattern_dict,
        "total_marks": paper.total_marks(_pattern_from_dict(pattern_dict)),
        "bloom_targets": bloom_targets,
        "book_ids": json.loads(paper_row.book_ids),
        "unit_weights": json.loads(paper_row.unit_weights) if paper_row.unit_weights else {},
        "status": paper_row.status,
        "error": paper_row.error,
        "waiting_for_ai": paper_row.waiting_for_ai,
        "wait_resume_at": paper_row.wait_resume_at.isoformat() if paper_row.wait_resume_at else None,
        "generation_started_at": (
            paper_row.generation_started_at.isoformat() if paper_row.generation_started_at else None
        ),
        "progress_done": paper_row.progress_done,
        "progress_total": paper_row.progress_total,
        "warnings": json.loads(paper_row.warnings) if paper_row.warnings else [],
        "plan": plan,
        "slots": slot_items,
        "blueprint_target": blueprint_target,
        "blueprint_planned": {
            "by_level": blueprint_planned_by_level,
            "by_unit": blueprint_planned_by_unit,
            "by_unit_options_only": blueprint_planned_by_unit_options_only,
        },
        "blueprint_actual": _compute_blueprint_actual(db, paper_row),
        "created_at": paper_row.created_at.isoformat() if paper_row.created_at else None,
        "updated_at": paper_row.updated_at.isoformat() if paper_row.updated_at else None,
    }


def _extract_text_for_pattern_import(file_bytes: bytes, filename: str) -> str:
    """
    Extracts plain text from an uploaded file for POST /papers/import-
    pattern -- never creates a Book/DocumentPage/Page row (this file is
    never added to the user's documents or search index) and never
    touches the storage layer at all, since nothing here ever needs to be
    read again after this one request -- just works directly off the
    upload's own bytes in memory (document_parsers' parsers all take a
    file-like object, and pypdfium2 accepts raw bytes directly, so no temp
    file is needed either). Reuses document_parsers.py for text extraction
    and the same Gemini-vision OCR fallback jobs.py's background pipeline
    uses for a low-text PDF page or a bare photo/scan -- run synchronously
    here (no Book to track progress against, and the whole import has to
    finish within one request) rather than as a background job.
    """
    ext = os.path.splitext(filename)[1].lower()

    if ext in ALLOWED_IMAGE_EXTENSIONS:
        prepared = ocr.prepare_image_for_ocr(file_bytes)
        return llm.clean_ocr_text(llm.read_image(prepared, mime_type="image/jpeg"))

    if ext == ".pdf":
        pages_data = document_parsers.parse_pdf(io.BytesIO(file_bytes))

        low_text_pages = [p for p in pages_data if len(p["content"].strip()) < jobs.OCR_MIN_CHARS]
        if len(low_text_pages) > MAX_OCR_PAGES:
            raise ValueError(
                f"This document has {len(low_text_pages)} scanned or low-text pages, "
                f"over the {MAX_OCR_PAGES}-page OCR limit."
            )

        texts = []
        for page in pages_data:
            content = page["content"]
            if len(content.strip()) >= jobs.OCR_MIN_CHARS:
                texts.append(content)
                continue
            rendered = ocr.render_pdf_page_to_png(file_bytes, page_index=page["page_number"] - 1)
            prepared = ocr.prepare_image_for_ocr(rendered)
            texts.append(llm.clean_ocr_text(llm.read_image(prepared, mime_type="image/jpeg")))
        return "\n\n".join(texts)

    pages_data = document_parsers.parse_document(io.BytesIO(file_bytes), filename)
    return "\n\n".join(p["content"] for p in pages_data)


def _build_pattern_import_prompt(text: str) -> str:
    return (
        "The following is the text of an old/existing exam question paper "
        "(it may have been OCR'd from a scan or photo, so formatting can be "
        "rough). Identify its structure and transcribe its questions exactly "
        "as written -- do not invent or rephrase anything. If a question is "
        "obviously an unfilled template placeholder (e.g. 'Question on Unit "
        "2', 'TBD', or simply blank), transcribe that placeholder text "
        "exactly as printed -- never invent real question content to fill "
        "the gap.\n\n"
        "Return:\n"
        "- sections: one entry per printed section (e.g. 'Section A'), each "
        "with title, instructions (its printed instruction line, if any), "
        "marks_each (every question in that section is worth the same marks), "
        "num_questions (how many questions are printed in that section), "
        "choice, and attempt (only when choice is 'any_n': how many of "
        "num_questions the student actually answers). For choice, read the "
        "section's own instruction line carefully -- these three are easy "
        "to confuse:\n"
        "  * 'none': every printed question must be answered. This INCLUDES "
        "a numbered question with sub-parts the student must ALL answer "
        "(e.g. 'Solve BOTH (a) and (b)', 'Attempt ALL parts', 'Answer the "
        "following' with no alternative offered) -- every part is "
        "mandatory, so this is 'none', NOT 'either_or', even though the "
        "paper labels the parts (a)/(b).\n"
        "  * 'any_n': the student only attempts SOME of the printed "
        "questions (e.g. 'Attempt any 2 of the following 3 questions', "
        "'Answer any THREE').\n"
        "  * 'either_or': the paper explicitly offers a CHOICE between two "
        "ALTERNATIVE questions worth the same marks, and the student "
        "answers only ONE of them (e.g. 'Answer EITHER (a) OR (b)', "
        "'Answer (a) or (b)'). Never use 'either_or' just because a "
        "question happens to have parts labelled (a)/(b) -- only when the "
        "wording itself is a genuine either/or choice.\n"
        "- duration_minutes and total_marks for the whole paper, if stated "
        "anywhere on it (total_marks is whatever number the paper itself "
        "prints, e.g. 'Max Marks: 30' -- transcribe it as printed even if "
        "it doesn't match what the section layout above adds up to).\n"
        "- questions: every individual question found, each with section "
        "(matching one of the section titles above exactly), number (its "
        "printed question number), option ('a' or 'b' ONLY for a genuine "
        "either/or CHOICE as defined above -- for a mandatory 'solve both "
        "(a) and (b)' sub-question, leave option out entirely and give "
        "each part its own number instead, e.g. '5(a)' and '5(b)'), text "
        "(the question exactly as written), and marks.\n"
        "- For each question, ALSO return (omit entirely if the paper "
        "doesn't print the corresponding column -- never guess a value "
        "for any of these):\n"
        "  * bloom_level_hint: only if the paper itself prints a Bloom's "
        "Taxonomy/BT level column for that question (e.g. 'L1', 'K3', "
        "'Remember') -- map it to one of remember/understand/apply/"
        "analyze/evaluate/create.\n"
        "  * unit_hint: only if the paper prints a Unit/Module column for "
        "that question -- copy its value exactly as printed (e.g. 'Unit 2').\n"
        "  * co_hint: only if the paper prints a Course Outcome (CO) column "
        "for that question -- copy its value exactly as printed (e.g. 'CO3').\n\n"
        f"Paper text:\n{text}"
    )


def _most_common_hint(values: list) -> str | None:
    """
    The single hint value (e.g. a unit/CO label) shared by MOST of a
    section's questions, or None if none of them printed one at all --
    used to roll each QUESTION's unit_hint/co_hint (Fix round 6, item 9)
    up into one per-SECTION hint, same as a teacher would set by hand in
    the custom layout editor. A section with a genuine mix of units just
    takes the most frequent one rather than guessing further.
    """
    present = [v.strip() for v in values if v and str(v).strip()]
    if not present:
        return None
    return Counter(present).most_common(1)[0][0]


def _pattern_from_import_result(result: dict) -> paper.Pattern:
    raw_sections = result.get("sections") or []
    if not raw_sections:
        raise ValueError("no sections found")

    raw_questions = result.get("questions") or []

    def _questions_for_section(title: str) -> list:
        return [q for q in raw_questions if (q.get("section") or "").strip() == title]

    sections = tuple(
        paper.Section(
            key=_section_key_for_index(idx),
            title=(s.get("title") or f"Section {_section_key_for_index(idx)}").strip(),
            instructions=(s.get("instructions") or "").strip(),
            marks_each=int(s["marks_each"]),
            num_questions=int(s["num_questions"]),
            choice=s.get("choice") if s.get("choice") in paper.CHOICE_KINDS else "none",
            attempt=int(s["attempt"]) if s.get("choice") == "any_n" and s.get("attempt") else None,
            unit_hint=_most_common_hint([
                q.get("unit_hint") for q in _questions_for_section(
                    (s.get("title") or f"Section {_section_key_for_index(idx)}").strip()
                )
            ]),
            co_hint=_most_common_hint([
                q.get("co_hint") for q in _questions_for_section(
                    (s.get("title") or f"Section {_section_key_for_index(idx)}").strip()
                )
            ]),
        )
        for idx, s in enumerate(raw_sections)
    )

    return paper.Pattern(
        key="imported",
        name="Imported Pattern",
        duration_minutes=int(result.get("duration_minutes") or 60),
        sections=sections,
        paper_kind="written",
    )


def _section_key_for_index(idx: int) -> str:
    return chr(65 + idx) if idx < 26 else str(idx + 1)


# Fix round 6, item 7: a template's own unfilled placeholder text ("Question
# on Unit 2", "Question on unit 1/2/3", "TBD", "Question on Unit 3 - to be
# added") was previously sent straight to the Bloom-level checker like any
# real question -- which has no real content to classify, so it just
# guessed something essentially at random (and that guess could come back
# DIFFERENT for the exact same placeholder text on a different call).
# Narrow and deliberately conservative: only "question"/"q" directly
# followed by on/from/about/regarding a Unit/Chapter/Module and a number
# matches -- a genuine real question that happens to mention a unit in
# passing (e.g. "Explain the data structure covered in Unit 2.") does not.
_PLACEHOLDER_QUESTION_PATTERN = re.compile(
    r'^q(?:uestion)?\.?\s*(?:on|from|about|regarding)\s*(?:unit|chapter|module)s?'
    r'\s*[\divxlcdmIVXLCDM]+(?:\s*[/,&]\s*[\divxlcdmIVXLCDM]+)*\.?$',
    re.IGNORECASE
)


def _is_placeholder_question_text(text: str) -> bool:
    text = (text or "").strip()
    if not text:
        return True
    return bool(_PLACEHOLDER_QUESTION_PATTERN.match(text))


def _estimate_bloom_mix(raw_questions: list):
    """
    Classifies an imported paper's questions with the existing (Phase 4B)
    level checker, and returns marks + percentage per level -- always
    clearly an ESTIMATE (the checker is independently guessing a level
    from question text alone, same as it does for a freshly-generated
    question, just with no "intended" level to compare against here).
    None if there are no real questions to classify, or the checker is
    unavailable -- never blocks the import itself.

    Fix round 6, item 7, three fixes in one pass:
      1. A placeholder question (_is_placeholder_question_text) is never
         sent to the classifier at all -- it's excluded and counted
         separately in the returned "placeholder_count" instead of
         polluting the Bloom mix with a meaningless guess.
      2. Classifies each UNIQUE remaining question text only ONCE (not
         once per occurrence) -- the SAME text on this paper always gets
         the SAME level, and it's also the batching this whole pipeline
         asks for everywhere else (never one AI call's worth of work
         scaling with a repeated question instead of a distinct one).
      3. A question whose bloom_level_hint came from the paper's own
         printed BT/Bloom's column (see _build_pattern_import_prompt)
         uses that directly and skips the classifier for it entirely.
    """
    if not raw_questions:
        return None

    placeholder_count = 0
    real_questions = []
    for q in raw_questions:
        if _is_placeholder_question_text(q.get("text")):
            placeholder_count += 1
        else:
            real_questions.append(q)

    hinted_ids = {id(q) for q in real_questions if bloom.is_valid_level(q.get("bloom_level_hint"))}
    hinted = [q for q in real_questions if id(q) in hinted_ids]
    unhinted = [q for q in real_questions if id(q) not in hinted_ids]

    level_by_text = {str(q.get("text") or ""): q["bloom_level_hint"] for q in hinted}
    unique_unhinted_texts = list(dict.fromkeys(
        str(q.get("text") or "") for q in unhinted if str(q.get("text") or "") not in level_by_text
    ))

    if unique_unhinted_texts:
        try:
            detected_levels, _reused_flags = _classify_questions_with_gemini(unique_unhinted_texts)
        except llm.LLMUnavailableError:
            detected_levels = None
        if detected_levels:
            for text, level in zip(unique_unhinted_texts, detected_levels):
                level_by_text.setdefault(text, level)
        elif not hinted:
            # Nothing hinted, and the checker is unavailable/unusable for
            # everything else -- there's no level info at all.
            return None

    marks_by_level = {level: 0 for level in bloom.level_keys()}
    for q in real_questions:
        level = level_by_text.get(str(q.get("text") or ""))
        if level and bloom.is_valid_level(level):
            marks_by_level[level] += int(q.get("marks") or 0)

    total = sum(marks_by_level.values())
    result = {
        "estimated": True,
        "marks": marks_by_level,
        "percent": {
            level: (round((marks / total) * 100, 1) if total else 0)
            for level, marks in marks_by_level.items()
        },
    }
    if placeholder_count:
        result["placeholder_count"] = placeholder_count
    return result


@app.post("/papers/import-pattern")
@limiter.limit("5/minute", key_func=_user_rate_limit_key)
def import_paper_pattern(
    request: Request,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user)
):
    """
    Reads an old/existing question paper (a document, or a single photo/
    scan) and extracts its section layout + questions with Gemini, for the
    "New paper" builder's custom pattern editor to start from. Never saved
    as a Book or added to the user's documents/search index, and never
    written to storage at all -- read straight off the upload's own bytes
    in memory and discarded once this request returns, whether it
    succeeds or fails.
    """
    filename = file.filename or ""
    ext = os.path.splitext(filename)[1].lower()
    is_image = ext in ALLOWED_IMAGE_EXTENSIONS

    if is_image:
        file.file.seek(0, os.SEEK_END)
        size = file.file.tell()
        file.file.seek(0)
        if size > MAX_IMAGE_BYTES:
            raise HTTPException(
                status_code=413, detail=f"Image exceeds the maximum allowed size of {MAX_IMAGE_MB:g} MB"
            )
    elif ext in ALLOWED_UPLOAD_EXTENSIONS:
        _validate_document_upload(file)
    else:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported file extension '{ext}'. "
                f"Allowed: {', '.join(sorted(ALLOWED_UPLOAD_EXTENSIONS | ALLOWED_IMAGE_EXTENSIONS))}"
            )
        )

    file.file.seek(0)
    file_bytes = file.file.read()

    try:
        text = _extract_text_for_pattern_import(file_bytes, filename)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except llm.LLMUnavailableError:
        raise HTTPException(status_code=503, detail=AI_BUSY_DETAIL)

    if not text or not text.strip():
        raise HTTPException(status_code=422, detail="Could not read any text from this file.")

    try:
        result = llm.generate_json(_build_pattern_import_prompt(text), schema=PATTERN_IMPORT_SCHEMA)
    except llm.LLMUnavailableError:
        raise HTTPException(status_code=503, detail=AI_BUSY_DETAIL)

    if not isinstance(result, dict) or not result.get("sections"):
        raise HTTPException(
            status_code=422,
            detail="Couldn't find a question paper layout in this file. Try a clearer scan or a different file."
        )

    try:
        pattern = _pattern_from_import_result(result)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"Couldn't understand this paper's layout ({exc}).")

    pattern_errors = paper.validate_pattern(pattern)
    if pattern_errors:
        raise HTTPException(status_code=422, detail=pattern_errors)

    raw_questions = result.get("questions") or []

    # Fix round 6, item 8: the layout the app actually BUILT from the
    # detected sections (paper.total_marks) can legitimately differ from
    # whatever total the original paper itself printed (e.g. a mis-read
    # section, or the old paper itself being inconsistent) -- surfacing
    # both lets the teacher see a mismatch (template says 30, we built
    # 25) instead of silently trusting the computed one.
    return {
        "pattern": _pattern_to_dict(pattern),
        "questions": raw_questions,
        "bloom_mix": _estimate_bloom_mix(raw_questions),
        "detected_total_marks": result.get("total_marks"),
        "built_total_marks": paper.total_marks(pattern),
    }


@app.get("/paper-patterns")
def get_paper_patterns(current_user: User = Depends(get_current_user)):
    return {
        "patterns": [_pattern_to_dict(p) for p in paper.PRESET_PATTERNS.values()],
        "bloom_presets": paper.BLOOM_PRESETS,
    }


@app.post("/papers")
def create_paper(
    payload: PaperCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if payload.pattern_key:
        preset = paper.PRESET_PATTERNS.get(payload.pattern_key)
        if not preset:
            raise HTTPException(status_code=422, detail=[f"Unknown pattern_key '{payload.pattern_key}'."])
        pattern = preset
    elif payload.pattern:
        try:
            pattern = _pattern_from_dict(payload.pattern)
        except (KeyError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=[f"Invalid pattern: {exc}"])
    else:
        raise HTTPException(status_code=422, detail=["pattern_key or pattern is required."])

    if payload.duration_minutes:
        pattern = replace(pattern, duration_minutes=payload.duration_minutes)

    pattern_errors = paper.validate_pattern(pattern)
    if pattern_errors:
        raise HTTPException(status_code=422, detail=pattern_errors)

    if payload.bloom_preset:
        bloom_targets = paper.BLOOM_PRESETS.get(payload.bloom_preset)
        if not bloom_targets:
            raise HTTPException(status_code=422, detail=[f"Unknown bloom_preset '{payload.bloom_preset}'."])
    elif payload.bloom_targets:
        bloom_targets = payload.bloom_targets
    else:
        raise HTTPException(status_code=422, detail=["bloom_preset or bloom_targets is required."])

    bloom_errors = paper.validate_bloom_targets(bloom_targets)
    if bloom_errors:
        raise HTTPException(status_code=422, detail=bloom_errors)

    if not payload.book_ids:
        raise HTTPException(status_code=422, detail=["At least one book is required."])

    unit_weighting = payload.unit_weighting or "equal"
    if unit_weighting not in UNIT_WEIGHTING_MODES:
        raise HTTPException(status_code=422, detail=[f"Unknown unit_weighting '{unit_weighting}'."])
    if unit_weighting == "custom" and not payload.unit_weights:
        raise HTTPException(status_code=422, detail=["unit_weights is required when unit_weighting is 'custom'."])

    books = []
    for book_id in payload.book_ids:
        book = _get_owned_book_or_404(db, book_id, current_user.id)
        if book.status != "ready":
            raise HTTPException(status_code=422, detail=[f"Book '{book.name}' is not ready yet."])
        books.append(book)

    weights_by_book = _resolve_unit_weights(db, books, unit_weighting, payload.unit_weights)
    units = [{"id": book.id, "name": book.name, "weight": weights_by_book[book.id]} for book in books]

    result = paper.plan_paper(pattern, bloom_targets, units)

    capacity_warning = _capacity_warning(
        _estimate_question_capacity(db, [book.id for book in books]), len(result["plan"])
    )
    if capacity_warning:
        result["warnings"].append(capacity_warning)

    paper_row = Paper(
        user_id=current_user.id,
        title=payload.title,
        subject=payload.subject,
        subject_code=payload.subject_code,
        exam_date=payload.exam_date,
        class_division=payload.class_division,
        institution=payload.institution,
        pattern=json.dumps(_pattern_to_dict(pattern)),
        bloom_targets=json.dumps(bloom_targets),
        book_ids=json.dumps(payload.book_ids),
        unit_weights=json.dumps({str(bid): w for bid, w in weights_by_book.items()}),
        plan=json.dumps(result["plan"]),
        status="draft",
        progress_done=0,
        progress_total=len(result["plan"]),
        warnings=json.dumps(result["warnings"]),
    )
    db.add(paper_row)
    db.flush()

    for position, slot in enumerate(result["plan"]):
        db.add(PaperQuestion(
            paper_id=paper_row.id,
            section=slot["section"],
            number=slot["number"],
            option=slot["option"],
            marks=slot["marks"],
            bloom_level=slot["bloom_level"] or "",
            book_id=slot["unit_id"],
            question_id=None,
            position=position,
        ))
    db.commit()
    db.refresh(paper_row)

    return _paper_detail(db, paper_row)


@app.get("/papers")
def list_papers(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    papers = db.query(Paper).filter(Paper.user_id == current_user.id).order_by(Paper.created_at.desc()).all()
    return [_paper_summary(p) for p in papers]


@app.get("/papers/{paper_id}")
def get_paper(paper_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    paper_row = _get_owned_paper_or_404(db, paper_id, current_user.id)
    return _paper_detail(db, paper_row)


@app.get("/papers/{paper_id}/status")
def get_paper_status(paper_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    paper_row = _get_owned_paper_or_404(db, paper_id, current_user.id)
    return {
        "id": paper_row.id,
        "status": paper_row.status,
        "error": paper_row.error,
        "waiting_for_ai": paper_row.waiting_for_ai,
        "wait_resume_at": paper_row.wait_resume_at.isoformat() if paper_row.wait_resume_at else None,
        "generation_started_at": (
            paper_row.generation_started_at.isoformat() if paper_row.generation_started_at else None
        ),
        "progress_done": paper_row.progress_done,
        "progress_total": paper_row.progress_total,
    }


@app.patch("/papers/{paper_id}")
def update_paper(
    paper_id: int,
    payload: PaperUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    paper_row = _get_owned_paper_or_404(db, paper_id, current_user.id)

    if payload.title is not None:
        if not payload.title.strip():
            raise HTTPException(status_code=400, detail="title cannot be empty.")
        paper_row.title = payload.title.strip()

    if payload.subject is not None:
        paper_row.subject = payload.subject.strip() or None

    if payload.subject_code is not None:
        paper_row.subject_code = payload.subject_code.strip() or None

    if payload.exam_date is not None:
        paper_row.exam_date = payload.exam_date.strip() or None

    if payload.class_division is not None:
        paper_row.class_division = payload.class_division.strip() or None

    if payload.institution is not None:
        paper_row.institution = payload.institution.strip() or None

    if payload.duration_minutes is not None:
        if payload.duration_minutes <= 0:
            raise HTTPException(status_code=400, detail="duration_minutes must be positive.")
        pattern_dict = json.loads(paper_row.pattern)
        pattern_dict["duration_minutes"] = payload.duration_minutes
        paper_row.pattern = json.dumps(pattern_dict)

    db.commit()
    return _paper_detail(db, paper_row)


@app.delete("/papers/{paper_id}")
def delete_paper(paper_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    paper_row = _get_owned_paper_or_404(db, paper_id, current_user.id)
    # PaperQuestions are deleted (this paper's slots), but the underlying
    # Questions stay in the user's bank -- a paper is just one arrangement
    # of bank questions, not their owner.
    db.query(PaperQuestion).filter(PaperQuestion.paper_id == paper_id).delete()
    db.delete(paper_row)
    db.commit()
    return {"status": "Paper deleted successfully"}


@app.post("/papers/{paper_id}/generate", status_code=202)
@limiter.limit("3/minute", key_func=_user_rate_limit_key)
def generate_paper_route(
    request: Request,
    paper_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    paper_row = _get_owned_paper_or_404(db, paper_id, current_user.id)

    if paper_row.status == "generating":
        raise HTTPException(status_code=400, detail="This paper is already generating.")

    paper_row.status = "generating"
    paper_row.error = None
    paper_row.waiting_for_ai = False
    paper_row.wait_resume_at = None
    # Fix round 5, item 11: reset on every call (including a retry) so the
    # UI's "about N min left" estimate paces itself from THIS run, not a
    # stale run from minutes/hours ago.
    paper_row.generation_started_at = datetime.now(dt_timezone.utc)
    db.commit()

    jobs.submit_paper_generation_job(paper_row.id)
    db.refresh(paper_row)

    return {"paper_id": paper_row.id, "status": paper_row.status}


PAPER_JOB_MAX_WAIT_SECONDS = float(get_env("PAPER_JOB_MAX_WAIT_SECONDS", "1800"))
_PAPER_BUSY_BASE_WAIT_SECONDS = 60.0
_PAPER_BUSY_MAX_WAIT_SECONDS = 300.0


def _make_patient_caller(db: Session, paper_row: Paper):
    """
    Returns a `call_patiently(call_fn)` closure for generate_paper: calls
    `call_fn()`, and on llm.LLMUnavailableError waits out the busy period
    instead of giving up immediately -- honouring a Retry-After header
    when the provider gave one, else a 60s wait that doubles on each
    further busy response (capped at 5 minutes), continuing until either
    `call_fn()` succeeds or the shared wait budget (PAPER_JOB_MAX_WAIT_
    SECONDS total, across every call this job makes, not reset per call)
    runs out, at which point it re-raises. While actually waiting,
    paper_row.waiting_for_ai is set True (and committed, so a concurrent
    GET /papers/{id}/status sees it) and cleared again once the wait ends.
    """
    state = {"remaining": PAPER_JOB_MAX_WAIT_SECONDS, "wait_seconds": _PAPER_BUSY_BASE_WAIT_SECONDS}

    def call_patiently(call_fn):
        while True:
            try:
                return call_fn()
            except llm.LLMUnavailableError as exc:
                this_wait = llm.get_retry_after_seconds(exc) or state["wait_seconds"]
                if this_wait > state["remaining"]:
                    raise
                state["remaining"] -= this_wait

                paper_row.waiting_for_ai = True
                paper_row.wait_resume_at = datetime.now(dt_timezone.utc) + timedelta(seconds=this_wait)
                db.commit()
                logger.info(
                    "Paper %d generation: AI busy, waiting %.0fs (%.0fs of budget left)",
                    paper_row.id, this_wait, state["remaining"]
                )
                time.sleep(this_wait)
                paper_row.waiting_for_ai = False
                paper_row.wait_resume_at = None
                db.commit()

                state["wait_seconds"] = min(state["wait_seconds"] * 2, _PAPER_BUSY_MAX_WAIT_SECONDS)

    return call_patiently


def _clear_slot_warnings(warnings: list, slot: PaperQuestion) -> list:
    """Drops any existing warning for `slot` -- its label prefix is stable regardless of content."""
    prefix = f"{_slot_label(slot)}:"
    return [w for w in warnings if not w.startswith(prefix)]


def _sync_slot_warning(warnings: list, slot: PaperQuestion, q: dict, intended_level: str) -> list:
    """
    The one place a slot's warning is kept in sync with its current
    question: drops any stale warning this slot already had (a previous
    "couldn't generate"/"classified as X"/"swapped in a Y question"), then
    adds a fresh "classified as X, not Y" warning if `q` came back
    flagged. Shared by generate_paper's bulk pass and the slot-level
    regenerate/swap routes so a warning never outlives the problem it
    described, and a newly-introduced one is reported the same way
    everywhere (Phase 5C EXTRA B).
    """
    warnings = _clear_slot_warnings(warnings, slot)
    if q.get("bloom_check") == "flagged":
        detected = q.get("detected_level")
        detected_label = bloom.get_level(detected).label if detected else "a different level"
        warnings.append(
            f"{_slot_label(slot)}: classified as {detected_label}, "
            f"not the intended {bloom.get_level(intended_level).label}."
        )
    return warnings


def _take_question_matching_slot(initial: dict | None, leftovers: list, slot: PaperQuestion, drop_log: list = None):
    """
    Fix round 9, item 1: the hard check before a question is saved into
    `slot` -- `initial` (or, failing that, the next candidate popped off
    `leftovers`) must actually belong to `slot`: the same bloom_level AND
    marks, AND a marking_scheme that itself sums to exactly `slot.marks`.
    A merged multi-(level, marks) batch (Fix round 8, item 13) is already
    expected to only ever offer candidates matching `slot`'s own key here
    (the caller groups both sides by (bloom_level, marks) first), so this
    is a belt-and-suspenders catch for a self-inconsistent marking_scheme
    slipping through some other path -- never silently saves a mismatched
    question just because it was next in line. Returns the first
    candidate that passes, or None if nothing does (the slot is left
    empty with a warning, same as a candidate never existing at all).
    """
    candidate = initial
    while candidate is not None:
        scheme_total = sum(p.get("marks", 0) for p in (candidate.get("marking_scheme") or []))
        if (
            candidate.get("bloom_level") == slot.bloom_level
            and candidate.get("marks") == slot.marks
            and scheme_total == slot.marks
        ):
            return candidate
        if drop_log is not None:
            drop_log.append("question's level/marks didn't match its slot -- skipped")
        candidate = leftovers.pop(0) if leftovers else None
    return candidate


def _generate_one_question_for_slot(
    topic: str, slot: PaperQuestion, window: "_SourceWindow", pattern: paper.Pattern,
    recent_questions: list, drop_log: list, already_used_texts: list = None
):
    """
    Writes ONE question for `slot`, grounded in `window` alone -- shared
    by generate_paper's widened-window retry pass (Phase 5C EXTRA A) and
    POST /papers/{id}/slots/{id}/regenerate, so both go through the exact
    same generate -> check -> ground pipeline instead of duplicating it.
    Returns the cleaned question dict, or None if nothing usable survived
    (dropped reasons land in `drop_log` either way). Propagates
    llm.LLMUnavailableError; callers decide how to handle it.

    `already_used_texts` (Fix round 5, item 5): other questions' texts
    already placed elsewhere in the same paper -- dropped via the same
    check _drop_near_duplicates uses for a whole generation batch, just
    applied to this one candidate.
    """
    top_pages = [(1.0, window)]
    level_counts = {slot.bloom_level: 1}
    marks_by_level = {slot.bloom_level: slot.marks}

    questions = _generate_and_validate_questions(
        topic, top_pages, level_counts, drop_log, recent_questions, marks_by_level, pattern.paper_kind
    )
    questions = _apply_verb_guard(
        questions, topic, top_pages, drop_log, recent_questions, marks_by_level, pattern.paper_kind
    )
    questions = _check_quality_and_bloom_levels(
        questions, topic, top_pages, drop_log, recent_questions, marks_by_level, pattern.paper_kind
    )
    questions = _filter_grounded(questions, [(slot, window)], drop_log)
    if already_used_texts and questions:
        questions = _drop_near_duplicates(questions, drop_log, already_used_texts=already_used_texts)
    return questions[0] if questions else None


def generate_paper(db: Session, paper_row: Paper) -> None:
    """
    Fills every still-empty slot of `paper_row` (status is already
    "generating", set by the route above before this runs). Reuses the
    exact same Phase 4B pipeline /generate-quiz uses --
    _generate_and_validate_questions, _check_and_fix_bloom_levels,
    _drop_near_duplicates, _top_up_missing_levels -- once per (bloom_level,
    marks) group of slots, grounding each slot in its own non-overlapping
    source window (_assign_source_windows) instead of topic-based
    retrieval. Called from jobs.py's background job, which owns `db`'s
    commit/close lifecycle and translates any exception into a "failed"
    paper with a friendly error.

    The main per-group generation call is wrapped in call_patiently (see
    _make_patient_caller) so a busy AI service pauses and resumes the job
    instead of failing it outright -- only once the whole job's wait
    budget (PAPER_JOB_MAX_WAIT_SECONDS) is used up does
    llm.LLMUnavailableError finally propagate out of this function
    uncaught, for jobs.py to turn into a "failed" paper.
    """
    call_patiently = _make_patient_caller(db, paper_row)
    pattern = _pattern_from_dict(json.loads(paper_row.pattern))
    slots = (
        db.query(PaperQuestion)
        .filter(PaperQuestion.paper_id == paper_row.id)
        .order_by(PaperQuestion.position)
        .all()
    )
    empty_slots = [s for s in slots if s.question_id is None and s.bloom_level]
    warnings = json.loads(paper_row.warnings) if paper_row.warnings else []

    # Fix round 6, item 9: a section's own optional unit_hint (teacher-set
    # in the custom layout editor, or rolled up from an imported old
    # paper's per-question unit column) pins that section's slots to one
    # detected syllabus unit of its book. Those slots draw from their OWN
    # per-(book, unit) pool -- sized exactly to how many hinted slots asked
    # for it -- instead of the book's general pool, which (especially when
    # that book only has a couple of slots overall) might never itself
    # contain a window from the requested unit at all.
    section_by_key = {s.key: s for s in pattern.sections}

    def _slot_unit_hint(slot) -> str | None:
        section = section_by_key.get(slot.section)
        return (section.unit_hint or "").strip().lower() if section and section.unit_hint else None

    hinted_slots = [s for s in empty_slots if _slot_unit_hint(s)]
    unhinted_slots = [s for s in empty_slots if s not in hinted_slots]

    # One set of non-overlapping source windows per book, sized to exactly
    # how many of ITS still-empty, UNHINTED slots need filling -- a retry
    # after a partial failure only consumes windows for the slots still
    # empty.
    book_ids = sorted({s.book_id for s in unhinted_slots if s.book_id})
    windows_by_book = {
        book_id: _assign_source_windows(db, book_id, sum(1 for s in unhinted_slots if s.book_id == book_id))
        for book_id in book_ids
    }
    next_window_index = {book_id: 0 for book_id in book_ids}

    hint_counts = Counter((s.book_id, _slot_unit_hint(s)) for s in hinted_slots)
    windows_by_hint = {}
    for (book_id, unit_hint), count in hint_counts.items():
        pages = (
            db.query(Page)
            .filter(Page.book_id == book_id, Page.is_front_matter.is_(False))
            .order_by(Page.page_number, Page.chunk_number)
            .all()
        )
        matching_pages = [p for p in pages if (p.unit_label or "").strip().lower() == unit_hint]
        windows_by_hint[(book_id, unit_hint)] = _windows_from_pages(matching_pages or pages, count, 3)
    next_window_index_by_hint = {key: 0 for key in windows_by_hint}

    # Fix round 5 follow-up, item 3: remembers which window option "a" of
    # an either_or pair landed on, so option "b" (always assigned right
    # after, below) can try to land on a DIFFERENT unit of the SAME book
    # instead of just whatever's next in line.
    window_by_pair_option = {}

    groups = {}
    for slot in empty_slots:
        unit_hint = _slot_unit_hint(slot)
        if unit_hint:
            hint_key = (slot.book_id, unit_hint)
            pool = windows_by_hint.get(hint_key) or []
            idx = next_window_index_by_hint.get(hint_key, 0)
            if idx >= len(pool):
                continue
            window = pool[idx]
            next_window_index_by_hint[hint_key] = idx + 1
            groups.setdefault((slot.bloom_level, slot.marks, slot.book_id), []).append((slot, window))
            continue

        pool = windows_by_book.get(slot.book_id) or []
        idx = next_window_index.get(slot.book_id, 0)
        if idx >= len(pool):
            continue

        if slot.option == "b":
            partner_window = window_by_pair_option.get((slot.number, "a"))
            partner_unit = _unit_label_for_window(partner_window) if partner_window else None
            if partner_unit is not None:
                swap_idx = next(
                    (j for j in range(idx, len(pool)) if _unit_label_for_window(pool[j]) not in (None, partner_unit)),
                    None
                )
                if swap_idx is not None:
                    pool[idx], pool[swap_idx] = pool[swap_idx], pool[idx]
        window = pool[idx]
        if slot.option in ("a", "b"):
            window_by_pair_option[(slot.number, slot.option)] = window
        next_window_index[slot.book_id] = idx + 1
        # Grouping key includes book_id (not just level/marks) so a single
        # generate_json call's numbered sources are ALWAYS all from one
        # document -- batching slots from different books into one call let
        # the model answer a CN-labelled slot with NS-document content in
        # practice (Phase 5B quality fix); grounding is only guaranteed by
        # construction when every source in the prompt is from the slot's
        # own book to begin with.
        groups.setdefault((slot.bloom_level, slot.marks, slot.book_id), []).append((slot, window))

    topic = paper_row.subject or paper_row.title

    # Fix round 5, item 5: a running list of every question already
    # placed in THIS paper (seeded with slots a previous partial run
    # already filled), so _drop_near_duplicates can catch a duplicate
    # across groups, not just within the one group being generated right
    # now -- extended as each group/slot below actually commits a question.
    already_filled_ids = [s.question_id for s in slots if s.question_id is not None]
    paper_question_texts = [
        text for (text,) in (
            db.query(Question.question).filter(Question.id.in_(already_filled_ids)).all()
            if already_filled_ids else []
        )
    ]
    # Fix round 5, item 5: counts, per book, how many slots stayed empty
    # specifically because every candidate collided with a question
    # already used elsewhere in the paper -- written to from BOTH the
    # main per-group pass below and the widened-window retry pass further
    # down, feeding the "only N distinct questions possible" warning at
    # the very end instead of a generic per-slot one.
    duplicate_drops_by_book = {}

    # Fix round 8, item 13: groups above are naturally one call per
    # (level, marks, book) combination -- several such groups for the SAME
    # book get merged into one shared generate_json call below (a
    # multi-level level_counts/marks_by_level, exactly like Quiz Builder
    # already sends), as long as no two merged groups share a Bloom level
    # (marks_by_level only holds one marks value per level, so two
    # different marks at the same level could never both fit in it).
    # Never merges across books -- see the comment above where `groups` is
    # built for why that boundary has to stay put. Every downstream step
    # (quality/Bloom check, dedup, grounding, top-up) already operates
    # generically over whatever level_counts/slot_windows it's given --
    # Quiz Builder already exercises the multi-level case -- so merging
    # here needs no changes to any of those functions, only to how the
    # groups are batched up and to the per-slot bits below that used to
    # assume one (level, marks) pair per batch.
    batches_by_book = {}
    for (level, marks, book_id), slot_windows in groups.items():
        book_batches = batches_by_book.setdefault(book_id, [])
        batch = next((b for b in book_batches if level not in b["level_counts"]), None)
        if batch is None:
            batch = {"level_counts": {}, "marks_by_level": {}, "slot_windows": []}
            book_batches.append(batch)
        batch["level_counts"][level] = len(slot_windows)
        batch["marks_by_level"][level] = marks
        batch["slot_windows"].extend(slot_windows)

    for book_id, book_batches in batches_by_book.items():
      for batch in book_batches:
        slot_windows = batch["slot_windows"]
        level_counts = batch["level_counts"]
        marks_by_level = batch["marks_by_level"]
        top_pages = [(1.0, window) for _, window in slot_windows]
        drop_log = []
        recent_questions = _recent_question_texts(db, paper_row.user_id, topic)

        questions = call_patiently(lambda: _generate_and_validate_questions(
            topic, top_pages, level_counts, drop_log, recent_questions, marks_by_level, pattern.paper_kind
        ))
        questions = _apply_verb_guard(
            questions, topic, top_pages, drop_log, recent_questions, marks_by_level, pattern.paper_kind
        )
        # Fix round 5 follow-up, item 1: ONE merged call does the Bloom-
        # level check AND the answer-key/quality check together (see
        # _check_quality_and_bloom_levels) -- the group's own top-up pass
        # below runs this same merged check on whatever IT regenerates,
        # so there's no separate answer-key call needed at the end of
        # this group anymore.
        questions = _check_quality_and_bloom_levels(
            questions, topic, top_pages, drop_log, recent_questions, marks_by_level, pattern.paper_kind
        )
        questions = _drop_near_duplicates(
            questions, drop_log, already_used_texts=paper_question_texts,
            force_pairs=_either_or_force_pairs(questions, slot_windows)
        )
        questions = _filter_grounded(questions, slot_windows, drop_log)
        questions, _ = _top_up_missing_levels(
            questions, topic, top_pages, level_counts, drop_log, recent_questions, marks_by_level, pattern.paper_kind
        )
        questions = _filter_grounded(questions, slot_windows, drop_log)
        # Fix round 5 follow-up, item 2: top-up's own fresh candidates
        # were never re-checked against the rest of the paper -- a
        # duplicate introduced specifically during top-up could slip
        # through uncaught. Re-running the SAME cheap check again here
        # (Jaccard first, embeddings only if something actually shares
        # vocabulary) catches that without adding any AI call.
        questions = _drop_near_duplicates(
            questions, drop_log, already_used_texts=paper_question_texts,
            force_pairs=_either_or_force_pairs(questions, slot_windows)
        )
        # Fix round 5, item 5: extends the Round 4 Bank near-duplicate
        # check (previously quiz-only) to paper-origin questions too.
        duplicate_of_by_text = _mark_bank_duplicates(db, paper_row.user_id, questions)
        paper_question_texts.extend(q["question"] for q in questions)

        if drop_log:
            reason_counts = Counter(drop_log)
            levels_desc = ", ".join(f"{lvl} ({m} marks)" for lvl, m in marks_by_level.items())
            logger.info(
                "Paper %d generation for levels %s: %s",
                paper_row.id, levels_desc,
                "; ".join(f"dropped {c}: {r}" for r, c in reason_counts.items())
            )

        # Fix round 9, item 1: a merged batch (Fix round 8, item 13) can
        # hold several (bloom_level, marks) pairs at once -- matching
        # purely by source_index/leftover-fill across the WHOLE batch (the
        # old logic, still correct for a single-pair batch) could hand a
        # 5- or 10-mark question to a slot whose own marks is 2, exactly
        # the live re-test's Q5/Q7/Q8/Q14/Q16/Q17/Q19/Q20 mix-up. Grouping
        # both `slot_windows` and `questions` by their own (bloom_level,
        # marks) BEFORE matching keeps every question in its own lane --
        # the same guarantee a single (level, marks) group gave "for
        # free" before merging existed -- while still matching each
        # lane's slots to their own window via source_index/leftover-fill
        # exactly as before. `global_idx` keeps each slot_windows entry's
        # position in the ORIGINAL list (source_index is 1-based into the
        # whole merged batch's numbered sources, not into one lane).
        slot_windows_by_key = {}
        for global_idx, (slot, window) in enumerate(slot_windows, start=1):
            key = (slot.bloom_level, slot.marks)
            slot_windows_by_key.setdefault(key, []).append((global_idx, slot, window))

        questions_by_key = {}
        for q in questions:
            key = (q.get("bloom_level"), q.get("marks"))
            questions_by_key.setdefault(key, []).append(q)

        group_had_duplicate_drop = any("too similar" in reason for reason in drop_log)
        for key, entries in slot_windows_by_key.items():
            by_source_index = {}
            leftovers = []
            for q in questions_by_key.get(key, []):
                idx = q.get("source_index")
                if isinstance(idx, int) and any(idx == g for g, _, _ in entries) and idx not in by_source_index:
                    by_source_index[idx] = q
                else:
                    leftovers.append(q)

            for global_idx, slot, window in entries:
                initial = by_source_index.pop(global_idx, None)
                q = _take_question_matching_slot(initial, leftovers, slot, drop_log)
                if q is None:
                    warnings = _clear_slot_warnings(warnings, slot)
                    warnings.append(f"{_slot_label(slot)}: couldn't generate a question for this slot.")
                    if group_had_duplicate_drop:
                        duplicate_drops_by_book[book_id] = duplicate_drops_by_book.get(book_id, 0) + 1
                    continue

                db_question = Question(
                    user_id=paper_row.user_id,
                    book_id=window.book_id,
                    page_id=window.id,
                    topic=topic,
                    type=q["type"],
                    bloom_level=q["bloom_level"],
                    bloom_check=q["bloom_check"],
                    detected_level=q.get("detected_level"),
                    question=q["question"],
                    options=json.dumps(q["options"]) if q.get("options") else None,
                    correct_answer=q["correctAnswer"],
                    explanation=q["explanation"],
                    marks=q["marks"],
                    marking_scheme=json.dumps(q["marking_scheme"]),
                    duplicate_of_id=duplicate_of_by_text.get(q["question"]),
                )
                db.add(db_question)
                db.flush()
                slot.question_id = db_question.id
                warnings = _sync_slot_warning(warnings, slot, q, slot.bloom_level)

        paper_row.progress_done = sum(1 for s in slots if s.question_id is not None)
        paper_row.warnings = json.dumps(warnings)
        db.commit()

    # EXTRA (Phase 5C review): any slot still empty after the main pass
    # gets ONE more attempt with a wider source window (5 chunks instead
    # of the usual <=3) from the SAME document before it's given up on --
    # a bigger window sometimes lands on content that's actually
    # answerable/grounded when the original narrower one wasn't.
    still_empty = [s for s in slots if s.question_id is None and s.bloom_level and s.book_id]
    for slot in still_empty:
        windows = _assign_source_windows(db, slot.book_id, 1, window_size=5)
        if not windows:
            continue
        window = windows[0]
        drop_log = []
        recent_questions = _recent_question_texts(db, paper_row.user_id, topic)

        q = call_patiently(lambda: _generate_one_question_for_slot(
            topic, slot, window, pattern, recent_questions, drop_log,
            already_used_texts=paper_question_texts
        ))

        if drop_log:
            reason_counts = Counter(drop_log)
            logger.info(
                "Paper %d widened-window retry for %s: %s",
                paper_row.id, _slot_label(slot),
                "; ".join(f"dropped {c}: {r}" for r, c in reason_counts.items())
            )

        if q is None:
            if any("too similar" in reason for reason in drop_log):
                duplicate_drops_by_book[slot.book_id] = duplicate_drops_by_book.get(slot.book_id, 0) + 1
            continue

        duplicate_of_by_text = _mark_bank_duplicates(db, paper_row.user_id, [q])
        db_question = Question(
            user_id=paper_row.user_id,
            book_id=window.book_id,
            page_id=window.id,
            topic=topic,
            type=q["type"],
            bloom_level=q["bloom_level"],
            bloom_check=q["bloom_check"],
            detected_level=q.get("detected_level"),
            question=q["question"],
            options=json.dumps(q["options"]) if q.get("options") else None,
            correct_answer=q["correctAnswer"],
            explanation=q["explanation"],
            marks=q["marks"],
            marking_scheme=json.dumps(q["marking_scheme"]),
            duplicate_of_id=duplicate_of_by_text.get(q["question"]),
        )
        db.add(db_question)
        db.flush()
        slot.question_id = db_question.id
        paper_question_texts.append(q["question"])
        warnings = _sync_slot_warning(warnings, slot, q, slot.bloom_level)

        paper_row.progress_done = sum(1 for s in slots if s.question_id is not None)
        paper_row.warnings = json.dumps(warnings)
        db.commit()

    # Fix round 5, item 5: a book that ran out of genuinely distinct
    # content gets one clear, paper-level explanation instead of leaving
    # the teacher to guess from several generic per-slot warnings.
    if duplicate_drops_by_book:
        book_names = {
            book.id: book.name
            for book in db.query(Book).filter(Book.id.in_(duplicate_drops_by_book.keys())).all()
        }
        for book_id, _dropped in duplicate_drops_by_book.items():
            still_empty_for_book = sum(
                1 for s in slots if s.book_id == book_id and s.question_id is None
            )
            if still_empty_for_book == 0:
                continue
            distinct_placed = sum(1 for s in slots if s.book_id == book_id and s.question_id is not None)
            name = book_names.get(book_id, f"book {book_id}")
            warnings.append(
                f"'{name}': only {distinct_placed} distinct question(s) could be generated from this "
                f"document -- {still_empty_for_book} slot(s) using it are still unfilled rather than "
                "repeat a question already used elsewhere in this paper."
            )

    paper_row.status = "ready"
    paper_row.warnings = json.dumps(warnings)
    db.commit()
    _log_activity(db, paper_row.user_id, "paper_generated")


@app.patch("/papers/{paper_id}/slots/{slot_id}")
def swap_paper_slot(
    paper_id: int,
    slot_id: int,
    payload: SlotSwapRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    paper_row = _get_owned_paper_or_404(db, paper_id, current_user.id)
    slot = _get_paper_slot_or_404(db, paper_row.id, slot_id)
    question = _get_owned_question_or_404(db, payload.question_id, current_user.id)

    if question.marks is not None and question.marks != slot.marks:
        raise HTTPException(
            status_code=400,
            detail=f"This question is worth {question.marks} marks, but the slot needs {slot.marks}."
        )

    pattern = _pattern_from_dict(json.loads(paper_row.pattern))
    allowed_levels = paper.levels_allowed_for_marks(slot.marks, pattern.paper_kind)
    if question.bloom_level not in allowed_levels:
        raise HTTPException(
            status_code=400,
            detail=f"'{question.bloom_level}' is not an allowed level for a {slot.marks}-mark slot."
        )

    if question.type not in paper.allowed_types_for_slot(question.bloom_level, slot.marks, pattern.paper_kind):
        raise HTTPException(
            status_code=400,
            detail=f"Question type '{question.type}' doesn't fit this slot."
        )

    if question.marks is None:
        question.marks = slot.marks

    slot.question_id = question.id

    warnings = json.loads(paper_row.warnings) if paper_row.warnings else []
    warnings = _sync_slot_warning(
        warnings, slot, {"bloom_check": question.bloom_check, "detected_level": question.detected_level},
        question.bloom_level
    )
    if question.bloom_level != slot.bloom_level:
        warnings.append(
            f"{_slot_label(slot)}: swapped in a {bloom.get_level(question.bloom_level).label} question "
            f"(planned {bloom.get_level(slot.bloom_level).label if slot.bloom_level else 'none'})."
        )
    paper_row.warnings = json.dumps(warnings)

    db.commit()
    return _paper_detail(db, paper_row)


def _slot_failure_detail(drop_log: list) -> str:
    """
    Fix round 5, item 10: turns _generate_one_question_for_slot's drop_log
    into the actual reason a slot's regenerate attempt(s) failed, instead
    of the old one-size-fits-all "Try again." -- so "Fix all problems" can
    report WHY each still-flagged slot wasn't fixed (AI busy is already a
    separate 503 before this is ever reached).
    """
    if not drop_log:
        return "Couldn't write a question for this slot: no usable content was found in this part of the document."
    reason, _ = Counter(drop_log).most_common(1)[0]
    return f"Couldn't write a question for this slot: {reason}."


@app.post("/papers/{paper_id}/slots/{slot_id}/regenerate")
@limiter.limit("10/minute", key_func=_user_rate_limit_key)
def regenerate_paper_slot(
    request: Request,
    paper_id: int,
    slot_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    paper_row = _get_owned_paper_or_404(db, paper_id, current_user.id)
    slot = _get_paper_slot_or_404(db, paper_row.id, slot_id)

    if not slot.bloom_level:
        raise HTTPException(status_code=400, detail="This slot has no Bloom level assigned and can't be filled.")
    if not slot.book_id:
        raise HTTPException(status_code=400, detail="This slot has no book assigned.")

    pattern = _pattern_from_dict(json.loads(paper_row.pattern))
    # Widened to match generate_paper's own widened-window retry pass
    # (main.py's "still_empty" loop) instead of the narrower default --
    # a slot that reaches this endpoint already has nothing to lose from a
    # bigger window, and a slot that was empty going in already failed once
    # at the default size during the paper's own generation.
    windows = _assign_source_windows(db, slot.book_id, 1, window_size=5)
    if not windows:
        raise HTTPException(status_code=400, detail="This slot's book has no indexed content to generate from.")
    window = windows[0]

    topic = paper_row.subject or paper_row.title
    recent_questions = _recent_question_texts(db, current_user.id, topic)
    # Fix round 5, item 5: every OTHER slot's question in this paper blocks
    # a near-duplicate replacement here too, the same way generate_paper's
    # own pipeline checks across groups -- excludes this slot's own
    # (about to be replaced) question.
    other_slot_question_ids = [
        s.question_id for s in
        db.query(PaperQuestion).filter(PaperQuestion.paper_id == paper_row.id).all()
        if s.question_id is not None and s.id != slot.id
    ]
    already_used_texts = [
        text for (text,) in (
            db.query(Question.question).filter(Question.id.in_(other_slot_question_ids)).all()
            if other_slot_question_ids else []
        )
    ]

    # Up to REGENERATE_SLOT_MAX_ATTEMPTS tries: the window is fixed, but
    # Gemini's own sampling is not, so a dropped/invalid question on one
    # attempt frequently passes on the very next -- exactly what a manual
    # second click on the same slot was doing anyway.
    q = None
    drop_log = []
    for _attempt in range(REGENERATE_SLOT_MAX_ATTEMPTS):
        attempt_drop_log = []
        try:
            q = _generate_one_question_for_slot(
                topic, slot, window, pattern, recent_questions, attempt_drop_log,
                already_used_texts=already_used_texts
            )
        except llm.LLMUnavailableError:
            raise HTTPException(status_code=503, detail=AI_BUSY_DETAIL)
        drop_log.extend(attempt_drop_log)
        if q is not None:
            break

    if q is None:
        raise HTTPException(status_code=422, detail=_slot_failure_detail(drop_log))

    duplicate_of_by_text = _mark_bank_duplicates(db, current_user.id, [q])
    db_question = Question(
        user_id=current_user.id,
        book_id=window.book_id,
        page_id=window.id,
        topic=topic,
        type=q["type"],
        bloom_level=q["bloom_level"],
        bloom_check=q["bloom_check"],
        detected_level=q.get("detected_level"),
        question=q["question"],
        options=json.dumps(q["options"]) if q.get("options") else None,
        correct_answer=q["correctAnswer"],
        explanation=q["explanation"],
        marks=q["marks"],
        marking_scheme=json.dumps(q["marking_scheme"]),
        duplicate_of_id=duplicate_of_by_text.get(q["question"]),
    )
    db.add(db_question)
    db.flush()
    slot.question_id = db_question.id

    warnings = json.loads(paper_row.warnings) if paper_row.warnings else []
    warnings = _sync_slot_warning(warnings, slot, q, slot.bloom_level)
    paper_row.warnings = json.dumps(warnings)

    db.commit()

    return _paper_detail(db, paper_row)


@app.get("/papers/{paper_id}/slots/{slot_id}/candidates")
def get_paper_slot_candidates(
    paper_id: int,
    slot_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    paper_row = _get_owned_paper_or_404(db, paper_id, current_user.id)
    slot = _get_paper_slot_or_404(db, paper_row.id, slot_id)

    pattern = _pattern_from_dict(json.loads(paper_row.pattern))
    allowed_levels = paper.levels_allowed_for_marks(slot.marks, pattern.paper_kind)
    if not allowed_levels:
        return []

    candidates = (
        db.query(Question)
        .filter(
            Question.user_id == current_user.id,
            Question.bloom_level.in_(allowed_levels),
            (Question.marks == slot.marks) | (Question.marks.is_(None))
        )
        .order_by(Question.created_at.desc())
        .limit(100)
        .all()
    )

    fitting = [
        q for q in candidates
        if q.type in paper.allowed_types_for_slot(q.bloom_level, slot.marks, pattern.paper_kind)
    ]
    # Same book as the slot first; stable sort keeps created_at-desc order within each group.
    fitting.sort(key=lambda q: q.book_id != slot.book_id)

    return [_question_summary(db, q) for q in fitting[:20]]


@app.get("/papers/{paper_id}/export")
def export_paper(
    paper_id: int,
    kind: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Downloads `paper_id` as a .docx -- see paper_export.py for what each
    `kind` ("student" | "teacher" | "answer_key") actually contains. Built
    straight from _paper_detail()'s own dict shape, so the export can
    never drift from what GET /papers/{id} already shows the frontend.
    """
    paper_row = _get_owned_paper_or_404(db, paper_id, current_user.id)

    if kind not in paper_export.EXPORT_KINDS:
        raise HTTPException(
            status_code=422, detail=f"Unknown export kind '{kind}'. Use one of: {', '.join(paper_export.EXPORT_KINDS)}."
        )

    if paper_row.status != "ready":
        raise HTTPException(status_code=409, detail="This paper isn't ready yet.")

    detail = _paper_detail(db, paper_row)

    if kind == "student" and any(slot["question"] is None for slot in detail["slots"]):
        raise HTTPException(status_code=409, detail="Fill all questions first.")

    buffer = paper_export.build_docx(detail, kind)

    safe_title = re.sub(r"[^A-Za-z0-9 _-]", "", paper_row.title).strip() or "paper"
    filename = f"{safe_title}-{kind}.docx"

    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


# -----------------------------
# PHASE 6A: ANALYTICS
# -----------------------------
def _log_activity(db: Session, user_id: int, kind: str, value: int = 1, meta: dict = None) -> None:
    """
    Records one ActivityEvent -- called only after the real work of a
    request has already succeeded (see each call site below), so these
    numbers reflect genuine usage and can't be inflated from the browser.
    A logging failure must never take the response down with it: caught
    here and logged as a warning instead of propagating, per the Phase 6A
    spec ("Logging must never break the request").
    """
    try:
        db.add(ActivityEvent(
            user_id=user_id, kind=kind, value=value,
            meta=json.dumps(meta) if meta else None,
        ))
        db.commit()
    except Exception:
        logger.warning("Failed to log activity event (kind=%s, user_id=%s)", kind, user_id, exc_info=True)


DEFAULT_ANALYTICS_TZ = "Asia/Kolkata"
ANALYTICS_SUMMARY_DAY_CHOICES = (7, 30, 90)
ACTIVE_TIME_MIN_SECONDS = 1
ACTIVE_TIME_MAX_SECONDS = 120
MIN_QUIZ_ATTEMPT_ANSWERS = 1
MAX_QUIZ_ATTEMPT_ANSWERS = 50
MAX_IMPORT_DAYS = 400
MAX_IMPORT_QUIZ_ENTRIES = 1000
MAX_IMPORT_QUERIES_PER_DAY = 2000
MAX_IMPORT_SECONDS_PER_DAY = 86400


# A few legacy IANA zone names that some OS/browser Intl implementations
# still hand back (Windows' own "Asia/Calcutta" among them) even though
# the modern tzdata release they'd resolve to via its own "backward"
# compatibility links uses the newer name -- normalized here first so
# ZoneInfo (which also tries those backward links itself once tzdata is
# actually installed) gets the best possible shot at either spelling.
_LEGACY_TZ_ALIASES = {
    "Asia/Calcutta": "Asia/Kolkata",
    "Asia/Saigon": "Asia/Ho_Chi_Minh",
    "Asia/Katmandu": "Asia/Kathmandu",
}


def _try_resolve_timezone(tz_name: str) -> ZoneInfo | None:
    """Returns a ZoneInfo for `tz_name` (after normalizing a known legacy alias), or None if nothing resolves it at all."""
    normalized = _LEGACY_TZ_ALIASES.get(tz_name, tz_name)
    try:
        return ZoneInfo(normalized)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return None


def _resolve_timezone(tz_name: str) -> ZoneInfo:
    """
    Strict resolution -- used only by the one-time import, where silently
    substituting a different timezone could put old history on the wrong
    day. 422s on a name nothing can resolve, same as before.
    """
    resolved = _try_resolve_timezone(tz_name)
    if resolved is None:
        raise HTTPException(status_code=422, detail=f"Unknown timezone: '{tz_name}'")
    return resolved


def _resolve_timezone_with_fallback(tz_name: str) -> tuple:
    """
    Lenient resolution for GET /analytics/summary -- a timezone problem
    must never fail the whole page (e.g. Windows with the `tzdata` pip
    package missing, or a browser/OS Intl name tzdata's backward-
    compatibility links don't cover). Returns (zone, used_fallback); on a
    name nothing can resolve, logs a warning and falls back to
    DEFAULT_ANALYTICS_TZ rather than raising.
    """
    resolved = _try_resolve_timezone(tz_name)
    if resolved is not None:
        return resolved, False
    logger.warning(
        "Unknown timezone '%s' in GET /analytics/summary -- falling back to %s. "
        "If this keeps happening, confirm `tzdata` is installed (pip install -r requirements.txt).",
        tz_name, DEFAULT_ANALYTICS_TZ
    )
    return ZoneInfo(DEFAULT_ANALYTICS_TZ), True


def _as_utc(dt: datetime) -> datetime:
    """
    A datetime read back from SQLite always comes back naive (tzinfo
    stripped by the round-trip) even though every created_at default
    saved it as datetime.now(timezone.utc) -- so "naive" here always
    means "UTC wall-clock time", and this just reattaches that tzinfo so
    it can be converted to a user's real timezone.
    """
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=dt_timezone.utc)


def _local_date_key(dt: datetime, tz: ZoneInfo) -> str:
    return _as_utc(dt).astimezone(tz).date().isoformat()


def _today_local(tz: ZoneInfo):
    return datetime.now(dt_timezone.utc).astimezone(tz).date()


def _day_keys(days: int, tz: ZoneInfo) -> list:
    """Oldest-first list of local 'YYYY-MM-DD' date keys for the last `days` days, ending today."""
    today = _today_local(tz)
    return [(today - timedelta(days=offset)).isoformat() for offset in range(days - 1, -1, -1)]


def _window_start_utc(days: int, tz: ZoneInfo) -> datetime:
    """The UTC instant of local midnight, `days - 1` days before today, in `tz` -- the inclusive start of the summary window."""
    start_date = _today_local(tz) - timedelta(days=days - 1)
    start_local = datetime(start_date.year, start_date.month, start_date.day, tzinfo=tz)
    return start_local.astimezone(dt_timezone.utc)


def _noon_utc(local_day, tz: ZoneInfo) -> datetime:
    """
    Noon local time on `local_day`, converted to UTC for storage -- used
    only by POST /analytics/import, which has no real time-of-day for an
    old day-bucketed count, just a date. Noon (rather than midnight) keeps
    it safely inside the same UTC calendar day across any realistic
    timezone offset, so _local_date_key() always buckets it back onto the
    same local day it was imported for. Kept timezone-aware (not stripped
    to naive) since created_at columns are DateTime(timezone=True) --
    Postgres would otherwise interpret a naive value in the session's own
    timezone, not necessarily UTC.
    """
    local_noon = datetime(local_day.year, local_day.month, local_day.day, 12, 0, tzinfo=tz)
    return local_noon.astimezone(dt_timezone.utc)


def _compute_paper_coverage(db: Session, user_id: int) -> dict:
    """
    Marks per Bloom level across every one of this user's READY papers
    (not time-windowed -- a paper's coverage is a structural property of
    the paper, not a recent-activity metric). A flagged question counts
    at its detected level, not its intended one, matching main.
    _compute_blueprint_actual's same "show the real mix" rule -- just
    aggregated across every ready paper instead of just one. Only one
    option of an either_or pair is counted (marks_on_paper convention).
    """
    ready_paper_ids = [
        pid for (pid,) in
        db.query(Paper.id).filter(Paper.user_id == user_id, Paper.status == "ready").all()
    ]

    by_level = {level: 0 for level in bloom.level_keys()}
    if ready_paper_ids:
        slots = (
            db.query(PaperQuestion)
            .filter(
                PaperQuestion.paper_id.in_(ready_paper_ids),
                PaperQuestion.question_id.isnot(None),
                or_(PaperQuestion.option.is_(None), PaperQuestion.option == "a")
            )
            .all()
        )
        question_ids = [s.question_id for s in slots]
        questions_by_id = {
            q.id: q for q in db.query(Question).filter(Question.id.in_(question_ids)).all()
        } if question_ids else {}
        for slot in slots:
            question = questions_by_id.get(slot.question_id)
            if not question:
                continue
            effective_level = (
                question.detected_level
                if question.bloom_check == "flagged" and question.detected_level
                else question.bloom_level
            )
            by_level[effective_level] = by_level.get(effective_level, 0) + slot.marks

    return {"by_level": by_level, "papers": len(ready_paper_ids)}


class ActiveTimeRequest(BaseModel):
    seconds: int


class QuizAnswerPayload(BaseModel):
    question_id: int | None = None
    bloom_level: str | None = None
    question_type: str
    is_correct: bool
    self_graded: bool


class QuizAttemptRequest(BaseModel):
    topic: str
    answers: list[QuizAnswerPayload]


class ImportQuizHistoryEntry(BaseModel):
    topic: str = "General"
    correct: int
    total: int
    timestamp: float  # ms since epoch (JS Date.now()), per the old localStorage shape
    byLevel: dict[str, dict] | None = None


class AnalyticsImportRequest(BaseModel):
    queries_by_day: dict[str, int] = {}
    active_seconds_by_day: dict[str, int] = {}
    quiz_history: list[ImportQuizHistoryEntry] = []


@app.post("/analytics/active-time")
@limiter.limit("4/minute", key_func=_user_rate_limit_key)
def record_active_time(
    request: Request,
    payload: ActiveTimeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not (ACTIVE_TIME_MIN_SECONDS <= payload.seconds <= ACTIVE_TIME_MAX_SECONDS):
        raise HTTPException(
            status_code=422,
            detail=f"seconds must be between {ACTIVE_TIME_MIN_SECONDS} and {ACTIVE_TIME_MAX_SECONDS}."
        )
    db.add(ActivityEvent(user_id=current_user.id, kind="active_seconds", value=payload.seconds))
    db.commit()
    return {"status": "recorded"}


@app.post("/analytics/quiz-attempts")
@limiter.limit("10/minute", key_func=_user_rate_limit_key)
def record_quiz_attempt(
    request: Request,
    payload: QuizAttemptRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not (MIN_QUIZ_ATTEMPT_ANSWERS <= len(payload.answers) <= MAX_QUIZ_ATTEMPT_ANSWERS):
        raise HTTPException(
            status_code=422,
            detail=f"answers must have between {MIN_QUIZ_ATTEMPT_ANSWERS} and {MAX_QUIZ_ATTEMPT_ANSWERS} entries."
        )
    for ans in payload.answers:
        if ans.bloom_level is not None and not bloom.is_valid_level(ans.bloom_level):
            raise HTTPException(status_code=422, detail=f"Unknown Bloom's level: '{ans.bloom_level}'")
        if not ans.question_type or not ans.question_type.strip():
            raise HTTPException(status_code=422, detail="question_type cannot be empty.")

    topic = (payload.topic or "General").strip() or "General"
    correct = sum(1 for ans in payload.answers if ans.is_correct)
    total = len(payload.answers)

    attempt = QuizAttempt(user_id=current_user.id, topic=topic, correct=correct, total=total)
    db.add(attempt)
    db.flush()

    for ans in payload.answers:
        question_id = ans.question_id
        if question_id is not None:
            owned = db.query(Question.id).filter(
                Question.id == question_id, Question.user_id == current_user.id
            ).first()
            if not owned:
                question_id = None  # not this user's question -- ignore it rather than 404
        db.add(QuizAnswer(
            attempt_id=attempt.id, question_id=question_id, bloom_level=ans.bloom_level,
            question_type=ans.question_type.strip(), is_correct=ans.is_correct, self_graded=ans.self_graded,
        ))

    db.commit()
    return {"attempt_id": attempt.id, "topic": topic, "correct": correct, "total": total}


class QuizAnswerRegradeRequest(BaseModel):
    question_id: int
    is_correct: bool


@app.patch("/analytics/quiz-attempts/{attempt_id}/answers")
@limiter.limit("30/minute", key_func=_user_rate_limit_key)
def regrade_quiz_answer(
    request: Request,
    attempt_id: int,
    payload: QuizAnswerRegradeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Fix round 4, item 8: a self-graded answer (short_answer/long_answer/
    scenario/viva/interview -- there's no single correct letter/text to
    compare against, so the teacher marks it themselves) is graded by
    clicking "Mark Correct"/"Mark Incorrect" AFTER Submit already recorded
    the attempt with it counted wrong (nothing to grade yet at that
    point). This updates that already-saved result in place -- the
    QuizAnswer row, and the parent QuizAttempt's `correct` total
    recomputed from every one of its answers -- so /analytics/summary's
    score and accuracy-by-level (both read straight from these rows)
    reflect the real grade on their very next call, not just the
    in-browser display.
    """
    attempt = db.query(QuizAttempt).filter(
        QuizAttempt.id == attempt_id, QuizAttempt.user_id == current_user.id
    ).first()
    if not attempt:
        raise HTTPException(status_code=404, detail="Quiz attempt not found.")

    answer = db.query(QuizAnswer).filter(
        QuizAnswer.attempt_id == attempt_id, QuizAnswer.question_id == payload.question_id
    ).first()
    if not answer:
        raise HTTPException(status_code=404, detail="No answer for that question in this attempt.")
    if not answer.self_graded:
        raise HTTPException(status_code=400, detail="Only self-graded answers can be updated after submitting.")

    answer.is_correct = payload.is_correct
    db.flush()

    attempt.correct = db.query(QuizAnswer).filter(
        QuizAnswer.attempt_id == attempt_id, QuizAnswer.is_correct.is_(True)
    ).count()
    db.commit()

    return {"attempt_id": attempt.id, "correct": attempt.correct, "total": attempt.total}


@app.get("/analytics/summary")
def get_analytics_summary(
    days: int = 30,
    tz: str = DEFAULT_ANALYTICS_TZ,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if days not in ANALYTICS_SUMMARY_DAY_CHOICES:
        raise HTTPException(
            status_code=422,
            detail=f"days must be one of {ANALYTICS_SUMMARY_DAY_CHOICES} (got {days})."
        )
    user_tz, tz_fallback = _resolve_timezone_with_fallback(tz)

    window_start = _window_start_utc(days, user_tz)
    day_keys = _day_keys(days, user_tz)

    events = (
        db.query(ActivityEvent)
        .filter(ActivityEvent.user_id == current_user.id, ActivityEvent.created_at >= window_start)
        .all()
    )

    queries_by_day = {key: 0 for key in day_keys}
    active_seconds_by_day = {key: 0 for key in day_keys}
    totals_queries = 0
    totals_queries_answered = 0
    totals_tools = 0
    totals_quiz_generated = 0
    totals_active_seconds = 0

    for event in events:
        if event.kind == "query":
            totals_queries += event.value
            day_key = _local_date_key(event.created_at, user_tz)
            if day_key in queries_by_day:
                queries_by_day[day_key] += event.value
            # Events logged before this field existed (Fix item 5) have no
            # meta at all -- those were always real answers (the old code
            # had no "couldn't answer" bounce-back that logged), so an
            # absent/unparseable meta defaults to answered=true.
            answered = True
            if event.meta:
                try:
                    answered = bool(json.loads(event.meta).get("answered", True))
                except (ValueError, AttributeError):
                    pass
            if answered:
                totals_queries_answered += event.value
        elif event.kind == "tool":
            totals_tools += event.value
        elif event.kind == "quiz_generated":
            totals_quiz_generated += event.value
        elif event.kind == "active_seconds":
            totals_active_seconds += event.value
            day_key = _local_date_key(event.created_at, user_tz)
            if day_key in active_seconds_by_day:
                active_seconds_by_day[day_key] += event.value
        # "paper_generated" isn't surfaced as its own total here -- it's
        # recorded (item 4) for completeness/future use; paper_coverage
        # below already reports on the user's ready papers directly.

    # --- Quiz attempts in this window ---
    attempts = (
        db.query(QuizAttempt)
        .filter(QuizAttempt.user_id == current_user.id, QuizAttempt.created_at >= window_start)
        .all()
    )
    quizzes_taken = len(attempts)
    average_score_pct = (
        round(
            sum((a.correct / a.total) * 100 for a in attempts if a.total > 0) / quizzes_taken, 1
        ) if quizzes_taken > 0 else None
    )

    accuracy_by_level = {level: {"correct": 0, "total": 0, "pct": None} for level in bloom.level_keys()}
    topics_map = {}
    if attempts:
        attempt_ids = [a.id for a in attempts]
        answers = db.query(QuizAnswer).filter(QuizAnswer.attempt_id.in_(attempt_ids)).all()
        for ans in answers:
            if not ans.bloom_level or ans.bloom_level not in accuracy_by_level:
                continue
            accuracy_by_level[ans.bloom_level]["total"] += 1
            if ans.is_correct:
                accuracy_by_level[ans.bloom_level]["correct"] += 1
        for level_stats in accuracy_by_level.values():
            if level_stats["total"] > 0:
                level_stats["pct"] = round(level_stats["correct"] / level_stats["total"] * 100, 1)

        for a in attempts:
            key = a.topic.strip().lower() or "general"
            entry = topics_map.setdefault(
                key, {"topic": a.topic, "attempts": 0, "_pct_sum": 0.0, "last_attempt_at": None}
            )
            entry["attempts"] += 1
            # Mean of each attempt's own percentage (not a totals-weighted
            # average), matching totals.average_score_pct's same "mean of
            # attempt %" rule -- a 2-question quiz and a 20-question quiz
            # count equally toward a topic's average either way.
            entry["_pct_sum"] += (a.correct / a.total * 100) if a.total > 0 else 0.0
            if entry["last_attempt_at"] is None or a.created_at > entry["last_attempt_at"]:
                entry["last_attempt_at"] = a.created_at
                entry["topic"] = a.topic  # keep the most recently-used casing/spelling

    topics = []
    for entry in topics_map.values():
        average_pct = round(entry["_pct_sum"] / entry["attempts"], 1) if entry["attempts"] > 0 else 0.0
        topics.append({
            "topic": entry["topic"],
            "attempts": entry["attempts"],
            "average_pct": average_pct,
            "last_attempt_at": _as_utc(entry["last_attempt_at"]).isoformat(),
        })

    weak_topics = sorted(
        (t for t in topics if t["attempts"] >= 2 and t["average_pct"] < 60),
        key=lambda t: t["average_pct"]
    )[:5]

    recent_rows = (
        db.query(QuizAttempt)
        .filter(QuizAttempt.user_id == current_user.id)
        .order_by(QuizAttempt.created_at.desc())
        .limit(10)
        .all()
    )
    recent_attempts = [
        {
            "topic": a.topic, "correct": a.correct, "total": a.total,
            "pct": round(a.correct / a.total * 100, 1) if a.total > 0 else 0.0,
            "created_at": _as_utc(a.created_at).isoformat(),
        }
        for a in recent_rows
    ]

    documents_ready = db.query(Book).filter(Book.user_id == current_user.id, Book.status == "ready").count()
    questions_in_bank = db.query(Question).filter(Question.user_id == current_user.id).count()
    papers_ready = db.query(Paper).filter(Paper.user_id == current_user.id, Paper.status == "ready").count()

    return {
        "days": days,
        "tz": user_tz.key,
        "tz_fallback": tz_fallback,
        "totals": {
            "queries": totals_queries,
            "queries_answered": totals_queries_answered,
            "tools_used": totals_tools,
            "quizzes_generated": totals_quiz_generated,
            "quizzes_taken": quizzes_taken,
            "average_score_pct": average_score_pct,
            "active_seconds": totals_active_seconds,
            "documents_ready": documents_ready,
            "questions_in_bank": questions_in_bank,
            "papers_ready": papers_ready,
        },
        "queries_by_day": [{"date": k, "count": queries_by_day[k]} for k in day_keys],
        "active_seconds_by_day": [{"date": k, "seconds": active_seconds_by_day[k]} for k in day_keys],
        "accuracy_by_level": accuracy_by_level,
        "topics": topics,
        "weak_topics": weak_topics,
        "recent_attempts": recent_attempts,
        "paper_coverage": _compute_paper_coverage(db, current_user.id),
    }


@app.get("/analytics/import-status")
def get_analytics_import_status(current_user: User = Depends(get_current_user)):
    return {"imported": current_user.analytics_imported_at is not None}


@app.post("/analytics/import")
def import_analytics(
    payload: AnalyticsImportRequest,
    tz: str = DEFAULT_ANALYTICS_TZ,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    One-time import of a user's pre-Phase-6A, browser-only (localStorage)
    analytics history -- see hooks/useQueryHistory.js, useActiveTime.js,
    and useQuizHistory.js on the frontend for the exact shape this mirrors.
    Day-bucketed counts (no real time-of-day) are stored as one
    ActivityEvent dated at local noon on that day, so _local_date_key()
    always buckets them back onto the same day; quiz_history entries
    already carry a real timestamp and keep it. 409s on a second attempt
    -- analytics_imported_at is set here and never cleared by DELETE
    /analytics, so the same old browser data can't be imported twice.
    """
    if current_user.analytics_imported_at is not None:
        raise HTTPException(status_code=409, detail="Already imported")

    user_tz = _resolve_timezone(tz)

    if len(payload.queries_by_day) > MAX_IMPORT_DAYS:
        raise HTTPException(status_code=422, detail=f"queries_by_day can have at most {MAX_IMPORT_DAYS} days.")
    if len(payload.active_seconds_by_day) > MAX_IMPORT_DAYS:
        raise HTTPException(
            status_code=422, detail=f"active_seconds_by_day can have at most {MAX_IMPORT_DAYS} days."
        )
    if len(payload.quiz_history) > MAX_IMPORT_QUIZ_ENTRIES:
        raise HTTPException(
            status_code=422, detail=f"quiz_history can have at most {MAX_IMPORT_QUIZ_ENTRIES} entries."
        )

    today_local = _today_local(user_tz)
    now_utc = datetime.now(dt_timezone.utc)

    def _parse_day(date_str: str):
        try:
            parsed = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=422, detail=f"Invalid date '{date_str}' -- expected YYYY-MM-DD.")
        if parsed > today_local:
            raise HTTPException(status_code=422, detail=f"Date '{date_str}' is in the future.")
        return parsed

    events_to_add = []

    for date_str, count in payload.queries_by_day.items():
        if not isinstance(count, int) or not (0 <= count <= MAX_IMPORT_QUERIES_PER_DAY):
            raise HTTPException(
                status_code=422,
                detail=f"queries_by_day['{date_str}'] must be between 0 and {MAX_IMPORT_QUERIES_PER_DAY}."
            )
        local_day = _parse_day(date_str)
        if count > 0:
            events_to_add.append(ActivityEvent(
                user_id=current_user.id, kind="query", value=count,
                created_at=_noon_utc(local_day, user_tz),
            ))

    for date_str, seconds in payload.active_seconds_by_day.items():
        if not isinstance(seconds, int) or not (0 <= seconds <= MAX_IMPORT_SECONDS_PER_DAY):
            raise HTTPException(
                status_code=422,
                detail=f"active_seconds_by_day['{date_str}'] must be between 0 and {MAX_IMPORT_SECONDS_PER_DAY}."
            )
        local_day = _parse_day(date_str)
        if seconds > 0:
            events_to_add.append(ActivityEvent(
                user_id=current_user.id, kind="active_seconds", value=seconds,
                created_at=_noon_utc(local_day, user_tz),
            ))

    attempts_to_add = []
    for entry in payload.quiz_history:
        if entry.total <= 0 or entry.correct < 0 or entry.correct > entry.total:
            raise HTTPException(
                status_code=422, detail="Each quiz_history entry needs total > 0 and 0 <= correct <= total."
            )
        try:
            created_at_utc = datetime.fromtimestamp(entry.timestamp / 1000, tz=dt_timezone.utc)
        except (OverflowError, OSError, ValueError):
            raise HTTPException(status_code=422, detail=f"Invalid timestamp {entry.timestamp!r}.")
        if created_at_utc > now_utc:
            raise HTTPException(status_code=422, detail="A quiz_history entry is dated in the future.")

        attempt = QuizAttempt(
            user_id=current_user.id, topic=(entry.topic or "General").strip() or "General",
            correct=entry.correct, total=entry.total, created_at=created_at_utc,
        )
        answers = []
        if entry.byLevel:
            for level, counts in entry.byLevel.items():
                if not bloom.is_valid_level(level) or not isinstance(counts, dict):
                    continue
                level_correct = int(counts.get("correct") or 0)
                level_total = int(counts.get("total") or 0)
                # Only the aggregate (correct, total) survived in the old
                # localStorage shape -- individual answers are
                # reconstructed as `level_total` rows, the first
                # `level_correct` of them marked correct. question_type
                # is unknown for imported history, so it's recorded as
                # "imported" rather than guessed.
                for i in range(level_total):
                    answers.append(QuizAnswer(
                        bloom_level=level, question_type="imported",
                        is_correct=(i < level_correct), self_graded=True,
                    ))
        attempts_to_add.append((attempt, answers))

    for event in events_to_add:
        db.add(event)
    for attempt, answers in attempts_to_add:
        attempt.answers = answers
        db.add(attempt)

    current_user.analytics_imported_at = datetime.now(dt_timezone.utc)
    db.commit()

    return {
        "imported_days": len(set(payload.queries_by_day) | set(payload.active_seconds_by_day)),
        "imported_quiz_attempts": len(attempts_to_add),
    }


@app.delete("/analytics")
def delete_analytics(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Deletes this user's ActivityEvents and QuizAttempts (QuizAnswers
    cascade with their attempt) -- documents, bank questions, and papers
    are all left untouched. Deliberately does NOT clear
    analytics_imported_at: that flag means "the one-time import already
    happened", which stays true even after the imported data is wiped, so
    the same old browser data can't be re-imported and double-counted.
    Confirming with the user before calling this is the frontend's job.
    """
    db.query(ActivityEvent).filter(ActivityEvent.user_id == current_user.id).delete(synchronize_session=False)

    attempt_ids = [
        aid for (aid,) in
        db.query(QuizAttempt.id).filter(QuizAttempt.user_id == current_user.id).all()
    ]
    if attempt_ids:
        db.query(QuizAnswer).filter(QuizAnswer.attempt_id.in_(attempt_ids)).delete(synchronize_session=False)
    db.query(QuizAttempt).filter(QuizAttempt.user_id == current_user.id).delete(synchronize_session=False)

    db.commit()
    return {"status": "Analytics data deleted successfully"}


# -----------------------------
# PHASE 6C: CHAT CONVERSATIONS
# -----------------------------
DEFAULT_CONVERSATION_TITLE = "New chat"
MAX_CONVERSATION_TITLE_CHARS = 40
MAX_IMPORT_CONVERSATIONS = 200
MAX_IMPORT_MESSAGES_PER_CONVERSATION = 500
MAX_IMPORT_MESSAGE_CONTENT_CHARS = 20000


def _auto_title_from_question(question: str) -> str:
    text = question.strip()
    if not text:
        return DEFAULT_CONVERSATION_TITLE
    if len(text) <= MAX_CONVERSATION_TITLE_CHARS:
        return text
    return text[:MAX_CONVERSATION_TITLE_CHARS - 1].rstrip() + "…"


def _save_chat_turn(
    db: Session, user_id: int, conversation_id, question: str, answer: str, sources: list
) -> None:
    """
    Persists one question+answer exchange into `conversation_id` (Phase
    6C) -- does nothing if conversation_id is None (the caller didn't ask
    for this question to be saved anywhere -- /tools/tutor never passes
    one) or if it doesn't exist or belong to `user_id` (a stale tab, or a
    race with a delete -- never worth failing the chat response over).
    Auto-renames a still-default "New chat" from this question (the first
    one saved into it) and always bumps updated_at. Wrapped so a
    logging-adjacent DB hiccup here can never break the chat response
    itself, the same guarantee _log_activity makes.
    """
    if conversation_id is None:
        return
    try:
        conversation = db.query(Conversation).filter(
            Conversation.id == conversation_id, Conversation.user_id == user_id
        ).first()
        if not conversation:
            return

        db.add(ChatMessage(conversation_id=conversation.id, role="user", content=question))
        db.add(ChatMessage(
            conversation_id=conversation.id, role="assistant", content=answer,
            sources=json.dumps(sources) if sources else None,
        ))
        if conversation.title == DEFAULT_CONVERSATION_TITLE:
            conversation.title = _auto_title_from_question(question)
        conversation.updated_at = datetime.now(dt_timezone.utc)
        db.commit()
    except Exception:
        logger.warning(
            "Failed to save chat turn (conversation_id=%s, user_id=%s)", conversation_id, user_id, exc_info=True
        )


class ConversationCreateRequest(BaseModel):
    title: str | None = None


class ConversationUpdateRequest(BaseModel):
    title: str


class ImportChatMessageEntry(BaseModel):
    role: str
    content: str
    sources: list | None = None


class ImportConversationEntry(BaseModel):
    title: str | None = None
    messages: list[ImportChatMessageEntry] = []


def _get_owned_conversation_or_404(db: Session, conversation_id: int, user_id: int) -> Conversation:
    conversation = db.query(Conversation).filter(
        Conversation.id == conversation_id, Conversation.user_id == user_id
    ).first()
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conversation


def _conversation_summary(db: Session, conversation: Conversation) -> dict:
    message_count = db.query(ChatMessage).filter(ChatMessage.conversation_id == conversation.id).count()
    return {
        "id": conversation.id,
        "title": conversation.title,
        "updated_at": conversation.updated_at.isoformat(),
        "message_count": message_count,
    }


def _chat_message_dict(message: ChatMessage) -> dict:
    return {
        "id": message.id,
        "role": message.role,
        "content": message.content,
        "sources": json.loads(message.sources) if message.sources else None,
        "created_at": message.created_at.isoformat(),
    }


def _conversation_detail(db: Session, conversation: Conversation) -> dict:
    messages = (
        db.query(ChatMessage)
        .filter(ChatMessage.conversation_id == conversation.id)
        .order_by(ChatMessage.id)
        .all()
    )
    return {
        "id": conversation.id,
        "title": conversation.title,
        "created_at": conversation.created_at.isoformat(),
        "updated_at": conversation.updated_at.isoformat(),
        "messages": [_chat_message_dict(m) for m in messages],
    }


@app.get("/conversations")
def list_conversations(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    conversations = (
        db.query(Conversation)
        .filter(Conversation.user_id == current_user.id)
        .order_by(Conversation.updated_at.desc())
        .all()
    )
    return [_conversation_summary(db, c) for c in conversations]


@app.post("/conversations")
def create_conversation(
    payload: ConversationCreateRequest | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    title = (payload.title if payload else None) or DEFAULT_CONVERSATION_TITLE
    title = title.strip() or DEFAULT_CONVERSATION_TITLE
    conversation = Conversation(user_id=current_user.id, title=title)
    db.add(conversation)
    db.commit()
    db.refresh(conversation)
    return _conversation_detail(db, conversation)


@app.get("/conversations/import-status")
def get_chat_import_status(current_user: User = Depends(get_current_user)):
    return {"imported": current_user.chats_imported_at is not None}


@app.post("/conversations/import")
def import_conversations(
    payload: list[ImportConversationEntry],
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    One-time import of a user's pre-Phase-6C, browser-only (localStorage)
    chat history -- see Chat.jsx's old `chat_conversations` shape, which
    this mirrors exactly: a plain list of {title, messages: [{role,
    content, sources?}]}. 409s on a second attempt -- chats_imported_at
    is set here and never cleared, so the same old browser data can't be
    imported twice. Validates everything before writing anything, so a
    rejected import never leaves a partial one behind. Declared before
    GET/PATCH/DELETE /conversations/{conversation_id} so "import-status"
    and "import" are never parsed as an id.
    """
    if current_user.chats_imported_at is not None:
        raise HTTPException(status_code=409, detail="Already imported")

    if len(payload) > MAX_IMPORT_CONVERSATIONS:
        raise HTTPException(
            status_code=422, detail=f"Can import at most {MAX_IMPORT_CONVERSATIONS} conversations."
        )

    conversations_to_add = []
    for conv in payload:
        if len(conv.messages) > MAX_IMPORT_MESSAGES_PER_CONVERSATION:
            raise HTTPException(
                status_code=422,
                detail=f"Each conversation can have at most {MAX_IMPORT_MESSAGES_PER_CONVERSATION} messages."
            )

        messages_to_add = []
        for msg in conv.messages:
            if msg.role not in ("user", "assistant"):
                raise HTTPException(status_code=422, detail=f"Unknown message role: '{msg.role}'")
            content = (msg.content or "").strip()
            if not content:
                raise HTTPException(status_code=422, detail="Message content cannot be empty.")
            if len(content) > MAX_IMPORT_MESSAGE_CONTENT_CHARS:
                raise HTTPException(
                    status_code=422,
                    detail=f"Message content exceeds {MAX_IMPORT_MESSAGE_CONTENT_CHARS} characters."
                )
            messages_to_add.append(ChatMessage(
                role=msg.role, content=content,
                sources=json.dumps(msg.sources) if msg.sources else None,
            ))

        title = (conv.title or "").strip() or DEFAULT_CONVERSATION_TITLE
        conversations_to_add.append((title, messages_to_add))

    for title, messages_to_add in conversations_to_add:
        conversation = Conversation(user_id=current_user.id, title=title)
        conversation.messages = messages_to_add
        db.add(conversation)

    current_user.chats_imported_at = datetime.now(dt_timezone.utc)
    db.commit()

    return {
        "imported_conversations": len(conversations_to_add),
        "imported_messages": sum(len(m) for _, m in conversations_to_add),
    }


@app.get("/conversations/{conversation_id}")
def get_conversation(
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    conversation = _get_owned_conversation_or_404(db, conversation_id, current_user.id)
    return _conversation_detail(db, conversation)


@app.patch("/conversations/{conversation_id}")
def update_conversation(
    conversation_id: int,
    payload: ConversationUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    conversation = _get_owned_conversation_or_404(db, conversation_id, current_user.id)
    title = payload.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="title cannot be empty.")
    conversation.title = title
    db.commit()
    return _conversation_detail(db, conversation)


@app.delete("/conversations/{conversation_id}")
def delete_conversation(
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    conversation = _get_owned_conversation_or_404(db, conversation_id, current_user.id)
    db.delete(conversation)
    db.commit()
    return {"status": "Conversation deleted successfully"}

