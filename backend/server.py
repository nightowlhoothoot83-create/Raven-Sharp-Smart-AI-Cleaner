"""
Smart File Scan & Dedup Backend
- JWT Auth
- Storage source connections (Internal device, Google Drive, Dropbox, OneDrive)
- File metadata storage + content hashing + text extraction
- AI-powered duplicate detection (Claude, via direct Anthropic API)
- AI-powered file rename suggestions
- File deletion across sources
"""
from fastapi import FastAPI, APIRouter, HTTPException, status, Depends, UploadFile, File, Form, Request
from fastapi.security import OAuth2PasswordBearer
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import re
import io
import uuid
import hashlib
import hmac
import json
import base64
import logging
import asyncio
import httpx
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Annotated, Dict, Any
from pydantic import BaseModel, EmailStr, Field
from content_review import SYSTEM as REVIEW_SYSTEM, normalize_preview, parse_recommendations, safe_name, MAX_BATCH_BYTES, exact_fingerprint
from revision_pipeline import (analyze_groups as analyze_revision_groups, plan_batches, plan_ai_batches,
                               compress_excerpt, estimate_batch_cost_aud,
                               suggested_name as content_suggested_name)
from organization import organization_plan
from passlib.context import CryptContext
from jose import jwt, JWTError

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("ravensharp-smartcleaner")

# --- Self-healing startup config, matching every other RavenSharp backend ---
# (This file previously used bare os.environ[...] for MONGO_URL/DB_NAME/
# JWT_SECRET_KEY with zero error handling — a missing var crashed with a raw
# KeyError and no indication of what to actually fix.)
_startup_warnings = []

MONGO_URL = os.environ.get("MONGO_URL")
if not MONGO_URL:
    logger.critical(
        "STARTUP FAILURE: MONGO_URL is not set on this deployment. "
        "The app cannot start without a database connection string. "
        "Set MONGO_URL in Railway's environment variables for this service and redeploy."
    )
    raise RuntimeError("Missing required environment variable: MONGO_URL")

DB_NAME = os.environ.get("DB_NAME")
if not DB_NAME:
    DB_NAME = "ravensharp_smartcleaner"
    _startup_warnings.append(f"DB_NAME was not set — defaulting to '{DB_NAME}'.")

JWT_SECRET = os.environ.get("JWT_SECRET_KEY")
if not JWT_SECRET:
    import secrets as _secrets
    JWT_SECRET = _secrets.token_hex(32)
    _startup_warnings.append(
        "JWT_SECRET_KEY was not set — auto-generated a temporary one for this boot. "
        "Existing user sessions will be invalidated on every restart until a permanent "
        "JWT_SECRET_KEY is set in Railway's environment variables."
    )

JWT_ALG = os.environ.get('JWT_ALGORITHM', 'HS256')
TOKEN_EXPIRE_MIN = int(os.environ.get('ACCESS_TOKEN_EXPIRE_MINUTES', '1440'))

# Replaces EMERGENT_LLM_KEY / emergentintegrations, which is tied to Emergent's
# own platform and hard-crashed (raw os.environ[...]) outside it.
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
if not ANTHROPIC_API_KEY:
    _startup_warnings.append(
        "ANTHROPIC_API_KEY was not set — AI rename suggestions and AI dedup picking will "
        "fall back to non-AI defaults (largest-file-wins) instead of failing outright."
    )
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5")

OWNER_EMAIL = os.environ.get("OWNER_EMAIL", "ascensiondigitalagency@outlook.com")
FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://cleaner.raven-sharp.com").rstrip("/")
STRIPE_PRICE_ID_PRO = os.environ.get("STRIPE_PRICE_ID_PRO", "")
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "928784539011-gadd6rehp3rotsoorpup06ps8eca099o.apps.googleusercontent.com")  # public OAuth client ID, project smart-device-cleaner
MICROSOFT_CLIENT_ID = os.environ.get("MICROSOFT_CLIENT_ID", "")
DROPBOX_APP_KEY = os.environ.get("DROPBOX_APP_KEY", "")
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", SMTP_USER or "no-reply@raven-sharp.com")
STRIPE_KEY = os.environ.get("STRIPE_API_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
if STRIPE_KEY and not STRIPE_WEBHOOK_SECRET:
    _startup_warnings.append(
        "STRIPE_WEBHOOK_SECRET was not set — /billing/webhook will REJECT all events (fail-closed) "
        "until this is set. Get it from Stripe Dashboard -> Developers -> Webhooks."
    )

# Free tier: 1 storage source connected, 20 scans/month. Pro: unlimited
# sources, unlimited scans. (First tier design for this app — adjust freely,
# nothing else in the codebase assumes these specific numbers.)
TIERS = {
    # Tight limits: accounts, files added/viewed, scans, AI batches and
    # estimated AI spend per run. Deterministic grouping is free; AI only
    # sees uncertain/generic/half-draft files (see pricing audit).
    "free": {"max_sources": 1, "max_files": 500, "scans_per_month": 20,
             "ai_batches_per_month": 5, "ai_cost_cap_aud_per_run": 0.30, "price": 0},
    "pro":  {"max_sources": 10, "max_files": 10000, "scans_per_month": 500,
             "ai_batches_per_month": 100, "ai_cost_cap_aud_per_run": 6.00, "price": 9},
    "owner": {"max_sources": 50, "max_files": 50000, "scans_per_month": 99999,
              "ai_batches_per_month": 99999, "ai_cost_cap_aud_per_run": 999.0, "price": 0},
}

for _w in _startup_warnings:
    logger.warning("STARTUP: %s", _w)

client = AsyncIOMotorClient(MONGO_URL)
db = client[DB_NAME]
users_col = db.users
files_col = db.files
sources_col = db.sources  # Drive/Dropbox/OneDrive/Google Photos connections (multiple accounts per provider)

pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2 = OAuth2PasswordBearer(tokenUrl="/api/auth/login")

app = FastAPI(title="Smart File Scan API")
api = APIRouter(prefix="/api")

# ---------- Models ----------
class UserSignup(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=6, max_length=128)
    full_name: Optional[str] = None


class UserLogin(BaseModel):
    email: EmailStr
    password: str


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: Dict[str, Any]


class UserOut(BaseModel):
    id: str
    email: str
    full_name: Optional[str] = None
    tier: str = "free"
    scans_this_month: int = 0
    scans_limit: int = 20
    max_sources: int = 1


class GoogleAuthIn(BaseModel):
    credential: str


class ForgotIn(BaseModel):
    email: EmailStr


class ResetIn(BaseModel):
    token: str
    password: str = Field(..., min_length=6, max_length=128)


class ConnectDrive(BaseModel):
    access_token: str
    account_label: str = "My Drive"


class ConnectDropbox(BaseModel):
    access_token: str
    account_label: str = "My Dropbox"


class ConnectOneDrive(BaseModel):
    access_token: str
    account_label: str = "My OneDrive"


class ConnectGPhotos(BaseModel):
    access_token: str
    account_label: str = "My Google Photos (selected only)"


class ReconnectSource(BaseModel):
    access_token: str
    account_label: Optional[str] = None


class RenameApprove(BaseModel):
    new_name: str
    approved: bool = False


class FileRecord(BaseModel):
    id: str
    name: str
    source: str  # internal | gdrive | dropbox | onedrive | gphotos
    source_id: Optional[str] = None  # for gdrive/dropbox/onedrive/gphotos link
    external_id: Optional[str] = None  # file id in external source
    size: int = 0
    mime_type: str = ""
    sha256: str = ""
    phash: Optional[str] = None  # perceptual hash, images only — see compute_image_phash()
    text_preview: str = ""
    is_generic_name: bool = False
    ai_suggested_name: Optional[str] = None
    created_at: str = ""


# ---------- Auth helpers ----------
def hash_pw(p: str) -> str:
    return pwd_ctx.hash(p)


def verify_pw(p: str, h: str) -> bool:
    try:
        return pwd_ctx.verify(p, h)
    except Exception:
        return False


def create_token(uid: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=TOKEN_EXPIRE_MIN)
    return jwt.encode({"sub": uid, "exp": expire}, JWT_SECRET, algorithm=JWT_ALG)


def user_public(user: dict) -> dict:
    tier = user.get("tier") or "free"
    limits = TIERS.get(tier, TIERS["free"])
    return {"id": user["id"], "email": user["email"], "full_name": user.get("full_name"),
            "tier": tier, "scans_this_month": int(user.get("scans_this_month") or 0),
            "scans_limit": limits["scans_per_month"], "max_sources": limits["max_sources"],
            "max_files": limits["max_files"], "ai_batches_per_month": limits["ai_batches_per_month"]}


async def enforce_scan_limit(user: dict):
    tier = user.get("tier") or "free"
    limits = TIERS.get(tier, TIERS["free"])
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    if user.get("scans_month") != month:
        await users_col.update_one({"id": user["id"]}, {"$set": {"scans_month": month, "scans_this_month": 0}})
        user["scans_month"] = month; user["scans_this_month"] = 0
    if int(user.get("scans_this_month") or 0) >= limits["scans_per_month"]:
        raise HTTPException(402, f"Scan limit reached ({limits['scans_per_month']}/month on {tier}). "
                                 + ("Upgrade to Pro for more." if tier == "free" else "Resets next month."))
    await users_col.update_one({"id": user["id"]}, {"$inc": {"scans_this_month": 1}})
    user["scans_this_month"] = int(user.get("scans_this_month") or 0) + 1


async def enforce_source_limit(user: dict):
    tier = user.get("tier") or "free"
    limits = TIERS.get(tier, TIERS["free"])
    count = await sources_col.count_documents({"user_id": user["id"]})
    if count >= limits["max_sources"]:
        raise HTTPException(402, f"{tier.capitalize()} plan includes {limits['max_sources']} connected "
                                 f"account(s). " + ("Upgrade to Pro for up to 10." if tier == "free"
                                                     else "Disconnect an account to add another."))


async def enforce_file_limit(user: dict, adding: int = 1):
    """Tight cap on files added/viewed per account."""
    tier = user.get("tier") or "free"
    limits = TIERS.get(tier, TIERS["free"])
    count = await files_col.count_documents({"user_id": user["id"]})
    if count + adding > limits["max_files"]:
        raise HTTPException(402, f"File limit reached ({limits['max_files']} files on {tier}). "
                                 + ("Upgrade to Pro for 10,000 files." if tier == "free"
                                    else "Remove old scan records to add more."))
    return count


def tier_file_cap(user: dict) -> int:
    return TIERS.get(user.get("tier") or "free", TIERS["free"])["max_files"]


async def get_current_user(token: Annotated[str, Depends(oauth2)]) -> dict:
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALG])
        uid = payload.get("sub")
        if not uid:
            raise HTTPException(401, "Invalid token")
    except JWTError:
        raise HTTPException(401, "Invalid token")
    user = await users_col.find_one({"id": uid}, {"_id": 0, "password_hash": 0})
    if not user:
        raise HTTPException(401, "User not found")
    if user.get("email", "").lower() == OWNER_EMAIL.lower() and user.get("tier") != "owner":
        await users_col.update_one({"id": uid}, {"$set": {"tier": "owner"}})
        user["tier"] = "owner"
    return user


# ---------- File analysis helpers ----------
GENERIC_PATTERNS = [
    re.compile(r"^IMG[_\-]?\d+", re.I),
    re.compile(r"^DSC[_\-]?\d+", re.I),
    re.compile(r"^PHOTO[_\-]?\d+", re.I),
    re.compile(r"^PXL[_\-]?\d+", re.I),
    re.compile(r"^Screenshot[_\-]", re.I),
    re.compile(r"^VID[_\-]?\d+", re.I),
    re.compile(r"^MOV[_\-]?\d+", re.I),
    re.compile(r"^Document[_\-]?\d*", re.I),
    re.compile(r"^Untitled", re.I),
    re.compile(r"^New[ _]Document", re.I),
    re.compile(r"^Copy of", re.I),
    re.compile(r"^scan[_\-]?\d*", re.I),
    re.compile(r"^file[_\-]?\d+", re.I),
    re.compile(r"^\d{8}[_\-]?\d{6}", re.I),  # timestamp-style names
]


def is_generic_name(name: str) -> bool:
    base = os.path.splitext(os.path.basename(name.replace("\\", "/")))[0].strip()
    if len(base) < 4:
        return True
    for p in GENERIC_PATTERNS:
        if p.match(base):
            return True
    return False


def extract_text_from_bytes(data: bytes, mime: str, name: str) -> str:
    """Best-effort text extraction. Returns at most ~4000 chars."""
    name_lower = name.lower()
    try:
        if mime.startswith("text/") or name_lower.endswith((".txt", ".md", ".csv", ".json", ".log")):
            return data.decode("utf-8", errors="ignore")[:4000]
        if name_lower.endswith(".pdf") or mime == "application/pdf":
            try:
                from pypdf import PdfReader
                reader = PdfReader(io.BytesIO(data))
                texts = []
                for page in reader.pages[:5]:
                    texts.append(page.extract_text() or "")
                return ("\n".join(texts))[:4000]
            except Exception as e:
                logger.warning(f"PDF extract failed: {e}")
                return ""
        if name_lower.endswith(".docx"):
            try:
                from docx import Document
                doc = Document(io.BytesIO(data))
                return ("\n".join(p.text for p in doc.paragraphs))[:4000]
            except Exception as e:
                logger.warning(f"DOCX extract failed: {e}")
                return ""
    except Exception as e:
        logger.warning(f"Text extract failed: {e}")
    return ""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_image_phash(data: bytes) -> Optional[str]:
    """Perceptual hash (average hash) — lets us cluster visually similar
    images (resized, recompressed, slightly cropped/re-edited) even when
    they're NOT byte-identical, unlike sha256 which only catches exact
    duplicates. Returns a 64-char '0'/'1' string, or None if the image
    can't be decoded (e.g. a partial/truncated download sample)."""
    try:
        from PIL import Image, ImageFile
        ImageFile.LOAD_TRUNCATED_IMAGES = True  # best-effort on partial samples
        img = Image.open(io.BytesIO(data)).convert("L").resize((8, 8))
        pixels = list(img.getdata())
        avg = sum(pixels) / len(pixels)
        return "".join("1" if p >= avg else "0" for p in pixels)
    except Exception as e:
        logger.info(f"phash computation skipped (not a decodable image or truncated sample): {e}")
        return None


def phash_hamming_distance(hash_a: str, hash_b: str) -> int:
    """Lower = more visually similar. 0 = identical hash. For a 64-bit hash,
    a distance of ~10 or less is a reasonable 'probably the same photo'
    threshold — tune based on real-world results once this is live."""
    if not hash_a or not hash_b or len(hash_a) != len(hash_b):
        return 64  # max distance — treat as "not similar" if unusable
    return sum(a != b for a, b in zip(hash_a, hash_b))


# ---------- AI helpers ----------
async def _call_claude(system_message: str, user_text: str, max_tokens: int = 300) -> str:
    """Direct call to Anthropic's API — replaces Emergent's emergentintegrations
    wrapper, which is tied to Emergent's own EMERGENT_LLM_KEY and hard-crashes
    on startup outside their platform (os.environ['EMERGENT_LLM_KEY'] with no
    default). This needs ANTHROPIC_API_KEY set on Railway instead."""
    if not ANTHROPIC_API_KEY:
        raise RuntimeError("ANTHROPIC_API_KEY not configured")
    async with httpx.AsyncClient(timeout=30) as client_http:
        res = await client_http.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            json={
                "model": CLAUDE_MODEL,
                "max_tokens": max_tokens,
                "system": system_message,
                "messages": [{"role": "user", "content": user_text}],
            },
        )
        if res.status_code != 200:
            raise RuntimeError(f"Claude API error {res.status_code}: {res.text[:300]}")
        data = res.json()
        return "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")


async def _call_claude_vision(system_message: str, text_prompt: str, images: List[dict], max_tokens: int = 300) -> str:
    """Same as _call_claude but attaches real image content — actual vision,
    not a filename guess. `images` is a list of {"data": base64_str, "media_type": "image/png"}.
    Claude supports multiple images in one message, so a whole similarity
    cluster can be judged in a single call."""
    if not ANTHROPIC_API_KEY:
        raise RuntimeError("ANTHROPIC_API_KEY not configured")
    content = [{"type": "text", "text": text_prompt}]
    for img in images:
        content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": img["media_type"], "data": img["data"]},
        })
    async with httpx.AsyncClient(timeout=60) as client_http:
        res = await client_http.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            json={
                "model": CLAUDE_MODEL,
                "max_tokens": max_tokens,
                "system": system_message,
                "messages": [{"role": "user", "content": content}],
            },
        )
        if res.status_code != 200:
            raise RuntimeError(f"Claude Vision API error {res.status_code}: {res.text[:300]}")
        data = res.json()
        return "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")


async def _fetch_bytes_for_file(file_rec: dict, user_id: str) -> Optional[bytes]:
    """Re-fetches actual bytes for a file that's already been scanned (only
    metadata is persisted, not content). Works for gdrive/dropbox using the
    stored access token. Returns None for internal-source files — those need
    the phone itself to resend the bytes, since nothing server-side retains
    them (see module-level note on this app's storage model)."""
    source = file_rec.get("source")
    if source not in ("gdrive", "dropbox", "onedrive") or not file_rec.get("source_id"):
        return None
    src = await sources_col.find_one({"id": file_rec["source_id"], "user_id": user_id})
    if not src:
        return None
    try:
        if source == "gdrive":
            return await drive_download_sample(src["access_token"], file_rec["external_id"], max_bytes=5_000_000)
        elif source == "dropbox":
            return await dropbox_download_sample(src["access_token"], file_rec["external_id"], max_bytes=5_000_000)
        elif source == "onedrive":
            return await onedrive_download_sample(src["access_token"], file_rec["external_id"], max_bytes=5_000_000)
    except Exception as e:
        logger.warning(f"Vision byte re-fetch failed for {file_rec.get('id')}: {e}")
        return None


async def ai_suggest_filename(name: str, text_preview: str, mime: str, image_b64: Optional[str] = None) -> Optional[str]:
    """Use Claude to suggest a meaningful filename.
    For images, this needs the ACTUAL image bytes (image_b64) to genuinely
    look at the photo — without them, it falls back to guessing from the
    old filename alone, which isn't real content understanding."""
    if not text_preview and not mime.startswith("image/"):
        return None
    try:
        if mime.startswith("image/") and image_b64:
            system_message = (
                "You are a file naming assistant. Look at this image and suggest a concise, "
                "descriptive filename based on what's actually in the photo (no extension, max 50 chars, "
                "kebab or snake case, no special chars). Return ONLY the suggested filename, nothing else."
            )
            resp = await _call_claude_vision(
                system_message,
                f"Current filename: {name}\n\nSuggest a better filename based on this image's actual content:",
                [{"data": image_b64, "media_type": mime}],
                max_tokens=60,
            )
        else:
            system_message = (
                "You are a file naming assistant. Given a file's current name, mime type and content preview, "
                "suggest a concise descriptive filename (no extension, max 50 chars, kebab or snake case, "
                "no special chars). Return ONLY the suggested filename, nothing else."
            )
            if mime.startswith("image/") and not image_b64:
                # No bytes available (internal-source file, already scanned,
                # nothing persisted) — being honest in the prompt rather than
                # pretending this is content-aware.
                content_note = "(no image content available — suggest based on filename pattern only)"
            else:
                content_note = text_preview[:2000] or "(no text content extracted)"
            prompt = f"Current name: {name}\nMime: {mime}\nContent preview:\n{content_note}\n\nSuggest a better filename:"
            resp = await _call_claude(system_message, prompt, max_tokens=60)

        suggestion = (resp or "").strip().split("\n")[0].strip()
        # sanitize
        suggestion = re.sub(r'[^A-Za-z0-9_\-]', '_', suggestion)[:50]
        if not suggestion or suggestion.lower() == name.lower():
            return None
        ext = os.path.splitext(name)[1]
        return f"{suggestion}{ext}"
    except Exception as e:
        logger.warning(f"AI rename failed: {e}")
        return None


def text_shingles(text: str, k: int = 5) -> set:
    """Generate k-word shingles from normalized text for content-similarity clustering."""
    if not text or len(text) < 20:
        return set()
    words = re.findall(r'\w+', text.lower())
    if len(words) < k:
        return set()
    return {' '.join(words[i:i + k]) for i in range(len(words) - k + 1)}


def jaccard(a: set, b: set) -> float:
    """Jaccard similarity between two shingle sets."""
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def cluster_by_content(files: List[dict], threshold: float = 0.35) -> List[List[dict]]:
    """Cluster files whose text content overlaps (Jaccard >= threshold).
    Uses union-find on the similarity graph."""
    n = len(files)
    if n < 2:
        return []
    shingles = [text_shingles(f.get("text_preview", "")) for f in files]
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for i in range(n):
        if not shingles[i]:
            continue
        for j in range(i + 1, n):
            if not shingles[j]:
                continue
            if jaccard(shingles[i], shingles[j]) >= threshold:
                union(i, j)

    groups: Dict[int, List[dict]] = {}
    for i in range(n):
        if shingles[i]:
            groups.setdefault(find(i), []).append(files[i])
    return [g for g in groups.values() if len(g) > 1]


def cluster_by_image_similarity(files: List[dict], max_distance: int = 10) -> List[List[dict]]:
    """Cluster visually-similar images (resized, recompressed, lightly
    edited/cropped) using perceptual-hash Hamming distance, regardless of
    filename — mirrors cluster_by_content()'s approach for text files.
    Uses union-find on the similarity graph, same as cluster_by_content."""
    n = len(files)
    if n < 2:
        return []
    hashes = [f.get("phash") for f in files]
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for i in range(n):
        if not hashes[i]:
            continue
        for j in range(i + 1, n):
            if not hashes[j]:
                continue
            if phash_hamming_distance(hashes[i], hashes[j]) <= max_distance:
                union(i, j)

    groups: Dict[int, List[dict]] = {}
    for i in range(n):
        if hashes[i]:
            groups.setdefault(find(i), []).append(files[i])
    return [g for g in groups.values() if len(g) > 1]


def filename_root(name: str) -> str:
    """Strip versioning/draft suffixes & extensions to get a 'root' for clustering near-duplicates.
    e.g. 'report-v2 (1).docx', 'report_draft.docx', 'report final.docx' -> 'report'."""
    base = os.path.splitext(name)[0].lower().strip()
    # Strip trailing patterns iteratively
    patterns = [
        r"\s*\(\d+\)$",            # " (1)"
        r"[\s_\-]*copy(\s*\d*)?$",  # "_copy", "-copy 2"
        r"[\s_\-]*v\d+$",           # "-v2"
        r"[\s_\-]*version\s*\d+$",  # " version 3"
        r"[\s_\-]*draft\d*$",       # "_draft", "draft2"
        r"[\s_\-]*final\d*$",       # " final"
        r"[\s_\-]*\d{4}[-_]\d{2}[-_]\d{2}$",  # date suffix
        r"[\s_\-]*\d{1,2}$",        # trailing number
        r"[\s_\-]*edited$",         # "edited"
        r"[\s_\-]*unfinished$",
        r"[\s_\-]*partial$",
        r"[\s_\-]*wip$",
    ]
    changed = True
    while changed:
        changed = False
        for p in patterns:
            new = re.sub(p, "", base, flags=re.IGNORECASE).strip()
            if new and new != base:
                base = new
                changed = True
    return base


async def ai_pick_most_comprehensive(files: List[dict]) -> dict:
    """Given list of similar files, ask Claude which is most comprehensive."""
    if len(files) <= 1:
        return {"keep_id": files[0]["id"] if files else None, "reason": "single file"}
    try:
        system_message = (
            "You are a file deduplication assistant for RavenSharp by Ascension Digital. "
            "Given several files that may be exact duplicates, drafts, partial/unfinished versions, "
            "or revisions of the same underlying document, identify which ONE has the MOST COMPREHENSIVE "
            "content — longest, most complete, most recent if tied. Watch out for: 'draft', 'v2', "
            "'(1)', 'final', or shorter sizes indicating partial/unfinished versions. "
            "Respond in this exact format on two lines:\n"
            "KEEP: <file_id>\nREASON: <one-sentence reason mentioning if others are drafts/partial/identical>"
        )
        payload = "\n\n".join([
            f"FILE_ID: {f['id']}\nName: {f['name']}\nSize: {f['size']} bytes\nDate: {f.get('created_at','')}\nPreview:\n{(f.get('text_preview') or '')[:800]}"
            for f in files
        ])
        resp = await _call_claude(system_message, f"Files:\n{payload}\n\nWhich should we KEEP?", max_tokens=150)
        keep_id = None
        reason = ""
        for line in (resp or "").splitlines():
            if line.upper().startswith("KEEP:"):
                keep_id = line.split(":", 1)[1].strip()
            if line.upper().startswith("REASON:"):
                reason = line.split(":", 1)[1].strip()
        if keep_id not in [f["id"] for f in files]:
            # fallback: pick largest
            keep_id = max(files, key=lambda x: x.get("size", 0))["id"]
            reason = reason or "Selected largest file as most comprehensive."
        return {"keep_id": keep_id, "reason": reason or "AI selected most comprehensive version."}
    except Exception as e:
        logger.warning(f"AI dedup failed: {e}")
        keep = max(files, key=lambda x: x.get("size", 0))
        return {"keep_id": keep["id"], "reason": "Fallback: kept largest file."}


# ---------- External source helpers ----------
async def drive_list_files(access_token: str, page_size: int = 100) -> List[dict]:
    """List files from Google Drive."""
    headers = {"Authorization": f"Bearer {access_token}"}
    params = {
        "pageSize": page_size,
        "fields": "files(id,name,mimeType,size,createdTime,md5Checksum)",
        "q": "trashed=false and mimeType != 'application/vnd.google-apps.folder'",
    }
    async with httpx.AsyncClient(timeout=30) as ac:
        r = await ac.get("https://www.googleapis.com/drive/v3/files", headers=headers, params=params)
        if r.status_code != 200:
            raise HTTPException(400, f"Drive API error: {r.text[:200]}")
        return r.json().get("files", [])


async def drive_download_sample(access_token: str, file_id: str, max_bytes: int = 200000) -> bytes:
    """Download up to max_bytes of a Drive file."""
    headers = {"Authorization": f"Bearer {access_token}", "Range": f"bytes=0-{max_bytes-1}"}
    async with httpx.AsyncClient(timeout=30) as ac:
        r = await ac.get(f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media", headers=headers)
        if r.status_code not in (200, 206):
            return b""
        return r.content


async def drive_delete(access_token: str, file_id: str) -> bool:
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(timeout=15) as ac:
        r = await ac.patch(f"https://www.googleapis.com/drive/v3/files/{file_id}", headers=headers, json={"trashed": True})
        return r.status_code in (200, 204)


async def drive_rename(access_token: str, file_id: str, new_name: str) -> bool:
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=15) as ac:
        r = await ac.patch(
            f"https://www.googleapis.com/drive/v3/files/{file_id}",
            headers=headers,
            json={"name": new_name},
        )
        return r.status_code == 200


async def dropbox_list_files(access_token: str) -> List[dict]:
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    out: List[dict] = []
    cursor = None
    async with httpx.AsyncClient(timeout=30) as ac:
        # initial
        body = {"path": "", "recursive": True, "limit": 1000}
        r = await ac.post("https://api.dropboxapi.com/2/files/list_folder", headers=headers, json=body)
        if r.status_code != 200:
            raise HTTPException(400, f"Dropbox API error: {r.text[:200]}")
        data = r.json()
        for e in data.get("entries", []):
            if e.get(".tag") == "file":
                out.append(e)
        cursor = data.get("cursor") if data.get("has_more") else None
        # one continuation only to limit
        if cursor:
            r = await ac.post(
                "https://api.dropboxapi.com/2/files/list_folder/continue",
                headers=headers,
                json={"cursor": cursor},
            )
            if r.status_code == 200:
                for e in r.json().get("entries", []):
                    if e.get(".tag") == "file":
                        out.append(e)
    return out[:200]


async def dropbox_download_sample(access_token: str, path: str, max_bytes: int = 200000) -> bytes:
    import json
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Dropbox-API-Arg": json.dumps({"path": path}),
        "Range": f"bytes=0-{max_bytes-1}",
    }
    async with httpx.AsyncClient(timeout=30) as ac:
        r = await ac.post("https://content.dropboxapi.com/2/files/download", headers=headers)
        if r.status_code not in (200, 206):
            return b""
        return r.content


async def dropbox_delete(access_token: str, path: str) -> bool:
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=15) as ac:
        r = await ac.post("https://api.dropboxapi.com/2/files/delete_v2", headers=headers, json={"path": path})
        return r.status_code == 200


async def dropbox_rename(access_token: str, path: str, new_name: str) -> bool:
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    new_path = "/".join(path.split("/")[:-1] + [new_name])
    if not new_path.startswith("/"):
        new_path = "/" + new_path
    async with httpx.AsyncClient(timeout=15) as ac:
        r = await ac.post(
            "https://api.dropboxapi.com/2/files/move_v2",
            headers=headers,
            json={"from_path": path, "to_path": new_path},
        )
        return r.status_code == 200


async def onedrive_list_files(access_token: str, page_size: int = 200) -> List[dict]:
    """Recursively list OneDrive files via Microsoft Graph delta.

    Delta returns the whole drive (all folders), paginated by
    @odata.nextLink. Capped at 2,000 files to match backend listing limits.
    Requires delegated Files.ReadWrite (rename/delete) or Files.Read.
    """
    headers = {"Authorization": f"Bearer {access_token}"}
    url = "https://graph.microsoft.com/v1.0/me/drive/root/delta"
    params = {"$top": page_size, "$select": "id,name,file,size,createdDateTime,lastModifiedDateTime,deleted,root"}
    out: List[dict] = []
    async with httpx.AsyncClient(timeout=60) as ac:
        while url and len(out) < 2000:
            r = await ac.get(url, headers=headers, params=params)
            params = None  # nextLink already carries its query
            if r.status_code != 200:
                raise HTTPException(400, f"OneDrive API error: {r.text[:200]}")
            data = r.json()
            for f in data.get("value", []):
                if "file" in f and "deleted" not in f and "root" not in f:
                    out.append(f)
            url = data.get("@odata.nextLink")
    return out[:2000]


async def onedrive_download_sample(access_token: str, file_id: str, max_bytes: int = 200000) -> bytes:
    headers = {"Authorization": f"Bearer {access_token}", "Range": f"bytes=0-{max_bytes-1}"}
    async with httpx.AsyncClient(timeout=30) as ac:
        r = await ac.get(
            f"https://graph.microsoft.com/v1.0/me/drive/items/{file_id}/content",
            headers=headers,
        )
        if r.status_code not in (200, 206):
            raise HTTPException(400, f"OneDrive download error: {r.status_code}")
        return r.content


async def onedrive_delete(access_token: str, file_id: str) -> bool:
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(timeout=15) as ac:
        r = await ac.delete(f"https://graph.microsoft.com/v1.0/me/drive/items/{file_id}", headers=headers)
        return r.status_code in (200, 204)


async def onedrive_rename(access_token: str, file_id: str, new_name: str) -> bool:
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=15) as ac:
        r = await ac.patch(
            f"https://graph.microsoft.com/v1.0/me/drive/items/{file_id}",
            headers=headers, json={"name": new_name},
        )
        return r.status_code == 200


async def gphotos_validate_token(access_token: str) -> dict:
    """Validate a Google Photos *Picker* token and return account identity.

    Google removed whole-library Photos read scopes on 31 Mar 2025
    (photoslibrary.readonly etc.). The only supported route to existing
    photos is the Picker API: the user hand-selects items per session
    with scope photospicker.mediaitems.readonly. There is no unattended
    whole-library scan and no delete/rename of pre-existing photos.
    """
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(timeout=30) as ac:
        r = await ac.get("https://oauth2.googleapis.com/tokeninfo", params={"access_token": access_token})
        if r.status_code != 200:
            raise HTTPException(400, "Google Photos token is invalid or expired. Reconnect Google Photos.")
        scopes = (r.json().get("scope") or "").split()
        if "https://www.googleapis.com/auth/photospicker.mediaitems.readonly" not in scopes:
            raise HTTPException(400, "Google Photos needs Picker access (photospicker.mediaitems.readonly). Whole-library Photos access was removed by Google in 2025; reconnect and select photos in the picker.")
        info = r.json()
        email = info.get("email")
        sub = info.get("sub") or info.get("user_id")
        if not email:
            u = await ac.get("https://openidconnect.googleapis.com/v1/userinfo", headers=headers)
            if u.status_code == 200:
                email = u.json().get("email"); sub = sub or u.json().get("sub")
    return {"account_id": sub or email, "account_email": email}


async def gphotos_picker_create(access_token: str, max_items: int = 2000) -> dict:
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=30) as ac:
        r = await ac.post("https://photospicker.googleapis.com/v1/sessions",
                          headers=headers, json={"pickingConfig": {"maxItemCount": str(max_items)}})
        if r.status_code not in (200, 201):
            raise HTTPException(400, f"Google Photos Picker error: {r.text[:200]}")
        return r.json()


async def gphotos_picker_get(access_token: str, session_id: str) -> dict:
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(timeout=30) as ac:
        r = await ac.get(f"https://photospicker.googleapis.com/v1/sessions/{session_id}", headers=headers)
        if r.status_code != 200:
            raise HTTPException(400, f"Google Photos Picker error: {r.text[:200]}")
        return r.json()


async def gphotos_picker_items(access_token: str, session_id: str) -> List[dict]:
    headers = {"Authorization": f"Bearer {access_token}"}
    out, page_token = [], None
    async with httpx.AsyncClient(timeout=60) as ac:
        while len(out) < 2000:
            params = {"sessionId": session_id, "pageSize": 100}
            if page_token:
                params["pageToken"] = page_token
            r = await ac.get("https://photospicker.googleapis.com/v1/mediaItems", headers=headers, params=params)
            if r.status_code != 200:
                raise HTTPException(400, f"Google Photos Picker error: {r.text[:200]}")
            data = r.json()
            out.extend(data.get("mediaItems", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                break
    return out[:2000]


async def gphotos_download_hash(access_token: str, media_file: dict):
    """Stream a picked item once: full sha256 + size + first bytes for phash.

    baseUrl expires in ~60 minutes, so hashing happens at import time and
    only metadata is stored. Videos use =dv, photos =d; both need the
    OAuth Authorization header.
    """
    base_url = media_file.get("baseUrl")
    if not base_url:
        return "", 0, b""
    suffix = "=dv" if (media_file.get("mimeType") or "").startswith("video/") else "=d"
    headers = {"Authorization": f"Bearer {access_token}"}
    digest, size, head = hashlib.sha256(), 0, b""
    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as ac:
        async with ac.stream("GET", f"{base_url}{suffix}", headers=headers) as r:
            if r.status_code != 200:
                return "", 0, b""
            async for chunk in r.aiter_bytes(262144):
                digest.update(chunk); size += len(chunk)
                if len(head) < 2_000_000:
                    head += chunk[:2_000_000 - len(head)]
    return digest.hexdigest(), size, head


async def provider_identity(source_type: str, access_token: str) -> dict:
    """Stable account identity per provider, so multiple accounts of the
    same provider can coexist and reconnecting the same account updates
    its token instead of creating a duplicate source."""
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(timeout=30) as ac:
        if source_type == "gdrive":
            r = await ac.get("https://www.googleapis.com/drive/v3/about",
                             headers=headers, params={"fields": "user(permissionId,emailAddress,displayName)"})
            if r.status_code != 200:
                raise HTTPException(400, f"Drive API error: {r.text[:200]}")
            u = r.json().get("user", {})
            return {"account_id": u.get("permissionId") or u.get("emailAddress"), "account_email": u.get("emailAddress")}
        if source_type == "dropbox":
            r = await ac.post("https://api.dropboxapi.com/2/users/get_current_account", headers=headers)
            if r.status_code != 200:
                raise HTTPException(400, f"Dropbox API error: {r.text[:200]}")
            u = r.json()
            return {"account_id": u.get("account_id"), "account_email": u.get("email")}
        if source_type == "onedrive":
            r = await ac.get("https://graph.microsoft.com/v1.0/me",
                             headers=headers, params={"$select": "id,mail,userPrincipalName"})
            if r.status_code != 200:
                raise HTTPException(400, f"OneDrive API error: {r.text[:200]}")
            u = r.json()
            return {"account_id": u.get("id"), "account_email": u.get("mail") or u.get("userPrincipalName")}
        if source_type == "gphotos":
            return await gphotos_validate_token(access_token)
    raise HTTPException(400, "Unsupported source type")


# ---------- Routes ----------
@api.get("/")
async def root():
    return {"message": "Smart File Scan API", "version": "1.0"}


@api.post("/auth/signup", response_model=Token)
async def signup(payload: UserSignup):
    existing = await users_col.find_one({"email": payload.email.lower()})
    if existing:
        raise HTTPException(400, "Email already registered")
    uid = str(uuid.uuid4())
    tier = "owner" if payload.email.lower() == OWNER_EMAIL.lower() else "free"
    user_doc = {
        "id": uid,
        "email": payload.email.lower(),
        "full_name": payload.full_name,
        "password_hash": hash_pw(payload.password),
        "tier": tier,
        "scans_this_month": 0,
        "subscription_id": None,
        "payment_failed_at": None,
        "payment_failure_count": 0,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await users_col.insert_one(user_doc)
    return Token(
        access_token=create_token(uid),
        user=user_public(user_doc),
    )


@api.post("/auth/login", response_model=Token)
async def login(payload: UserLogin):
    user = await users_col.find_one({"email": payload.email.lower()})
    if not user or not user.get("password_hash") or not verify_pw(payload.password, user["password_hash"]):
        raise HTTPException(401, "Invalid email or password")
    return Token(
        access_token=create_token(user["id"]),
        user=user_public(user),
    )


@api.get("/auth/me", response_model=UserOut)
async def me(current: dict = Depends(get_current_user)):
    return UserOut(**user_public(current))


@api.get("/auth/config")
async def auth_config():
    return {"google_client_id": GOOGLE_CLIENT_ID or None, "google_signin": bool(GOOGLE_CLIENT_ID),
            "microsoft_client_id": MICROSOFT_CLIENT_ID or None,
            "dropbox_app_key": DROPBOX_APP_KEY or None,
            "providers": {"gdrive": bool(GOOGLE_CLIENT_ID), "gphotos": bool(GOOGLE_CLIENT_ID),
                          "onedrive": bool(MICROSOFT_CLIENT_ID), "dropbox": bool(DROPBOX_APP_KEY)},
            "google_photos_mode": "picker_selected_only"}


@api.post("/auth/google", response_model=Token)
async def google_auth(payload: GoogleAuthIn):
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(503, "Google sign-in is not configured yet.")
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token": payload.credential})
    if r.status_code != 200:
        raise HTTPException(401, "Invalid Google credential")
    info = r.json()
    if info.get("aud") != GOOGLE_CLIENT_ID or info.get("email_verified") not in ("true", True):
        raise HTTPException(401, "Invalid Google credential")
    email = (info.get("email") or "").lower()
    if not email:
        raise HTTPException(401, "Google account has no email")
    user = await users_col.find_one({"email": email})
    if not user:
        uid = str(uuid.uuid4())
        user = {"id": uid, "email": email, "full_name": info.get("name"),
                "password_hash": None, "google_sub": info.get("sub"),
                "tier": "owner" if email == OWNER_EMAIL.lower() else "free",
                "scans_this_month": 0, "subscription_id": None,
                "created_at": datetime.now(timezone.utc).isoformat()}
        await users_col.insert_one(user)
    elif not user.get("google_sub"):
        await users_col.update_one({"id": user["id"]}, {"$set": {"google_sub": info.get("sub")}})
    return Token(access_token=create_token(user["id"]), user=user_public(user))


@api.post("/auth/forgot")
async def forgot_password(payload: ForgotIn):
    # Always same response (no account enumeration). Reset link emailed if SMTP set.
    user = await users_col.find_one({"email": payload.email.lower()})
    if user:
        import secrets as _s
        raw = _s.token_urlsafe(32)
        await users_col.update_one({"id": user["id"]}, {"$set": {
            "reset_token_hash": hashlib.sha256(raw.encode()).hexdigest(),
            "reset_expires": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}})
        link = f"{FRONTEND_URL}/app.html?reset={raw}"
        if SMTP_HOST and SMTP_USER:
            try:
                import smtplib
                from email.message import EmailMessage
                msg = EmailMessage()
                msg["Subject"] = "Reset your Smart AI Cleaner password"
                msg["From"] = SMTP_FROM; msg["To"] = user["email"]
                msg.set_content(f"Reset your password within 1 hour:\n{link}\n\nIf you did not ask, ignore this email.")
                with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as smtp:
                    smtp.starttls(); smtp.login(SMTP_USER, SMTP_PASSWORD); smtp.send_message(msg)
            except Exception as e:
                logger.warning("Password reset email failed: %s", type(e).__name__)
        else:
            logger.warning("Password reset requested but SMTP not configured; link not sent")
    return {"ok": True, "message": "If that email has an account, a reset link has been sent."}


@api.post("/auth/reset")
async def reset_password(payload: ResetIn):
    th = hashlib.sha256(payload.token.encode()).hexdigest()
    user = await users_col.find_one({"reset_token_hash": th})
    if not user or (user.get("reset_expires") or "") < datetime.now(timezone.utc).isoformat():
        raise HTTPException(400, "Reset link is invalid or expired")
    await users_col.update_one({"id": user["id"]}, {"$set": {"password_hash": hash_pw(payload.password)},
                                                     "$unset": {"reset_token_hash": "", "reset_expires": ""}})
    return {"ok": True}


# ----- Sources -----
SOURCE_TYPES = ("gdrive", "dropbox", "onedrive", "gphotos")
SOURCE_LABELS = {"gdrive": "Google Drive", "dropbox": "Dropbox",
                 "onedrive": "OneDrive", "gphotos": "Google Photos (selected only)"}


@api.get("/sources")
async def list_sources(current: dict = Depends(get_current_user)):
    srcs = await sources_col.find(
        {"user_id": current["id"]},
        {"_id": 0, "access_token": 0},
    ).to_list(100)
    tier = current.get("tier") or "free"
    return {"sources": srcs, "sources_count": len(srcs),
            "max_sources": TIERS.get(tier, TIERS["free"])["max_sources"], "tier": tier}


async def _connect_source(source_type: str, access_token: str, account_label: str, current: dict):
    identity = await provider_identity(source_type, access_token)
    existing = None
    if identity.get("account_id"):
        existing = await sources_col.find_one(
            {"user_id": current["id"], "type": source_type, "account_id": identity["account_id"]})
    label = (account_label or "").strip() or f"My {SOURCE_LABELS[source_type]}"
    if identity.get("account_email") and label in (f"My {SOURCE_LABELS[source_type]}", "My Drive", "My Dropbox", "My OneDrive", "My Google Photos"):
        label = f"{SOURCE_LABELS[source_type]} — {identity['account_email']}"
    now = datetime.now(timezone.utc).isoformat()
    if existing:
        # Reconnecting the same account refreshes its token; it does not
        # consume another source slot (free tier stays usable on expiry).
        await sources_col.update_one({"id": existing["id"]}, {"$set": {
            "access_token": access_token, "label": label,
            "account_email": identity.get("account_email"), "updated_at": now}})
        return {"id": existing["id"], "type": source_type, "label": label,
                "account_email": identity.get("account_email"), "reconnected": True}
    await enforce_source_limit(current)
    sid = str(uuid.uuid4())
    await sources_col.insert_one({
        "id": sid, "user_id": current["id"], "type": source_type, "label": label,
        "account_id": identity.get("account_id"), "account_email": identity.get("account_email"),
        "access_token": access_token, "created_at": now, "updated_at": now,
    })
    return {"id": sid, "type": source_type, "label": label,
            "account_email": identity.get("account_email"), "reconnected": False}


@api.post("/sources/gdrive")
async def connect_gdrive(body: ConnectDrive, current: dict = Depends(get_current_user)):
    return await _connect_source("gdrive", body.access_token, body.account_label, current)


@api.post("/sources/dropbox")
async def connect_dropbox(body: ConnectDropbox, current: dict = Depends(get_current_user)):
    return await _connect_source("dropbox", body.access_token, body.account_label, current)


@api.post("/sources/onedrive")
async def connect_onedrive(body: ConnectOneDrive, current: dict = Depends(get_current_user)):
    return await _connect_source("onedrive", body.access_token, body.account_label, current)


@api.post("/sources/gphotos")
async def connect_gphotos(body: ConnectGPhotos, current: dict = Depends(get_current_user)):
    return await _connect_source("gphotos", body.access_token, body.account_label, current)


@api.post("/sources/{source_id}/reconnect")
async def reconnect_source(source_id: str, body: ReconnectSource, current: dict = Depends(get_current_user)):
    src = await sources_col.find_one({"id": source_id, "user_id": current["id"]})
    if not src:
        raise HTTPException(404, "Source not found")
    identity = await provider_identity(src["type"], body.access_token)
    if src.get("account_id") and identity.get("account_id") and src["account_id"] != identity["account_id"]:
        raise HTTPException(409, "That sign-in is a different account. Use Add account to connect it as a separate source.")
    label = (body.account_label or "").strip() or src.get("label")
    await sources_col.update_one({"id": source_id}, {"$set": {
        "access_token": body.access_token, "label": label,
        "account_id": identity.get("account_id") or src.get("account_id"),
        "account_email": identity.get("account_email"),
        "updated_at": datetime.now(timezone.utc).isoformat()}})
    return {"id": source_id, "type": src["type"], "label": label, "reconnected": True}


@api.delete("/sources/{source_id}")
async def disconnect_source(source_id: str, current: dict = Depends(get_current_user)):
    res = await sources_col.delete_one({"id": source_id, "user_id": current["id"]})
    if not res.deleted_count:
        raise HTTPException(404, "Source not found")
    # Scan records for this account only; other accounts stay untouched.
    await files_col.delete_many({"user_id": current["id"], "source_id": source_id})
    return {"deleted": res.deleted_count}


# ----- Files -----
@api.post("/files/upload")
async def upload_file(
    file: UploadFile = File(...),
    current: dict = Depends(get_current_user),
):
    """Upload a single device file. Computes hash + text preview, stores metadata."""
    await enforce_file_limit(current)
    data = await file.read()
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(413, "File too large (>25MB)")
    sha = sha256_bytes(data)
    name = file.filename or "unnamed"
    mime = file.content_type or ""
    text = extract_text_from_bytes(data, mime, name)
    phash = compute_image_phash(data) if mime.startswith("image/") else None
    fid = str(uuid.uuid4())
    rec = {
        "id": fid,
        "user_id": current["id"],
        "source": "internal",
        "source_id": None,
        "external_id": None,
        "name": name,
        "size": len(data),
        "mime_type": mime,
        "sha256": sha,
        "fingerprint_kind": "sha256",
        "phash": phash,
        "text_preview": text,
        "is_generic_name": is_generic_name(name),
        "ai_suggested_name": None,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await files_col.insert_one(rec)
    rec.pop("_id", None)
    return rec


class FileRegisterItem(BaseModel):
    name: str
    size: int = 0
    mime_type: str = ""
    sha256: str
    external_id: Optional[str] = None  # device asset id
    created_at: Optional[str] = None


class FileRegisterBatch(BaseModel):
    items: List[FileRegisterItem]


@api.post("/files/register")
async def register_files(body: FileRegisterBatch, current: dict = Depends(get_current_user)):
    """Register device media (photos/videos) by metadata + hash only — no upload.
    Skips already-registered (same sha256 + external_id) records."""
    await enforce_file_limit(current, adding=len(body.items))
    added = 0
    records = []
    for item in body.items:
        # dedupe by (user, sha256, external_id) to avoid re-adding the same asset
        existing = await files_col.find_one({
            "user_id": current["id"],
            "sha256": item.sha256,
            "source": "internal",
            "external_id": item.external_id,
        })
        if existing:
            records.append({"id": existing["id"], "external_id": item.external_id})
            continue
        rec = {
            "id": str(uuid.uuid4()),
            "user_id": current["id"],
            "source": "internal",
            "source_id": None,
            "external_id": item.external_id,
            "name": item.name,
            "size": item.size,
            "mime_type": item.mime_type,
            "sha256": item.sha256,
            "fingerprint_kind": "sha256" if str(item.external_id or "").startswith("web:") else "unknown",
            "text_preview": "",
            "is_generic_name": is_generic_name(item.name),
            "ai_suggested_name": None,
            "created_at": item.created_at or datetime.now(timezone.utc).isoformat(),
        }
        await files_col.insert_one(rec)
        added += 1
        records.append({"id": rec["id"], "external_id": item.external_id})
    return {"added": added, "submitted": len(body.items), "records": records}


@api.get("/files")
async def list_files(current: dict = Depends(get_current_user)):
    files = await files_col.find(
        {"user_id": current["id"]},
        {"_id": 0, "user_id": 0},
    ).to_list(tier_file_cap(current))
    return {"files": files, "count": len(files), "max_files": tier_file_cap(current)}


@api.delete("/files/{file_id}")
async def delete_file(file_id: str, approved: bool = False, current: dict = Depends(get_current_user)):
    if not approved:
        raise HTTPException(403, "Permission required: confirm this exact removal before it runs.")
    rec = await files_col.find_one({"id": file_id, "user_id": current["id"]})
    if not rec:
        raise HTTPException(404, "File not found")

    if rec["source"] != "internal":
        if rec["source"] not in ("gdrive", "dropbox", "onedrive") or not rec.get("source_id"):
            raise HTTPException(409, "Original deletion is not supported for this source")
        src = await sources_col.find_one({"id": rec["source_id"], "user_id": current["id"]})
        if not src:
            raise HTTPException(409, "Reconnect this source before cleanup")
        try:
            action = {"gdrive": drive_delete, "dropbox": dropbox_delete, "onedrive": onedrive_delete}[rec["source"]]
            if not await action(src["access_token"], rec["external_id"]):
                raise HTTPException(502, "Provider did not confirm cleanup; scan record retained")
        except HTTPException:
            raise
        except Exception as error:
            logger.warning("Remote cleanup failed: %s", type(error).__name__)
            raise HTTPException(502, "Remote cleanup failed; scan record retained")
    await files_col.delete_one({"id": file_id, "user_id": current["id"]})
    return {"deleted": True, "source": rec["source"]}


@api.post("/files/{file_id}/rename")
async def rename_file(file_id: str, body: RenameApprove, current: dict = Depends(get_current_user)):
    if not body.approved:
        raise HTTPException(403, "Permission required: confirm this exact rename before it runs.")
    rec = await files_col.find_one({"id": file_id, "user_id": current["id"]})
    if not rec:
        raise HTTPException(404, "File not found")
    new_name = body.new_name.strip()
    if not new_name or new_name in (".", "..") or len(new_name) > 200 or re.search(r'[\\/:*?"<>|\x00-\x1f]', new_name):
        raise HTTPException(400, "Use a filename without paths or control characters")
    if rec["source"] == "internal":
        raise HTTPException(409, "Device originals cannot be renamed by the server; download a renamed copy or use your file manager")
    if rec["source"] not in ("gdrive", "dropbox", "onedrive") or not rec.get("source_id"):
        raise HTTPException(409, "Rename is not supported for this source")
    src = await sources_col.find_one({"id": rec["source_id"], "user_id": current["id"]})
    if not src:
        raise HTTPException(409, "Reconnect this source before renaming")
    try:
        action = {"gdrive": drive_rename, "dropbox": dropbox_rename, "onedrive": onedrive_rename}[rec["source"]]
        if not await action(src["access_token"], rec["external_id"], new_name):
            raise HTTPException(502, "Provider did not confirm rename; original scan record retained")
    except HTTPException:
        raise
    except Exception as error:
        logger.warning("Remote rename failed: %s", type(error).__name__)
        raise HTTPException(502, "Remote rename failed; original scan record retained")
    update = {"name": new_name, "is_generic_name": False, "ai_suggested_name": None}
    if rec["source"] == "dropbox":
        update["external_id"] = "/".join(rec["external_id"].split("/")[:-1] + [new_name])
    await files_col.update_one({"id": file_id, "user_id": current["id"]}, {"$set": update})
    return {"renamed": True, "new_name": new_name}


# ----- Scanning -----
@api.post("/scan/gdrive/{source_id}")
async def scan_gdrive(source_id: str, current: dict = Depends(get_current_user)):
    await enforce_scan_limit(current)
    src = await sources_col.find_one({"id": source_id, "user_id": current["id"], "type": "gdrive"})
    if not src:
        raise HTTPException(404, "Source not found")
    files = await drive_list_files(src["access_token"], page_size=100)
    # Batch existence check to avoid N+1
    existing_map = {
        doc["external_id"]: doc
        async for doc in files_col.find(
            {"user_id": current["id"], "source_id": source_id},
            {"external_id": 1, "id": 1, "_id": 0},
        )
    }
    added = 0
    for f in files:
        external_id = f["id"]
        name = f.get("name", "unnamed")
        mime = f.get("mimeType", "")
        size = int(f.get("size", 0) or 0)
        sha = f.get("md5Checksum", "")  # Complete binary-file checksum
        fingerprint_kind = "gdrive_md5" if sha else "unknown"
        text = ""
        phash = None
        # download sample to compute sha256 + text for textual files
        if size and size < 5 * 1024 * 1024 and (mime.startswith("text/") or name.lower().endswith((".txt", ".md", ".pdf", ".docx", ".csv", ".json"))):
            try:
                data = await drive_download_sample(src["access_token"], external_id, max_bytes=200000)
                if data:
                    if not sha:
                        sha = sha256_bytes(data)
                        fingerprint_kind = "sha256" if len(data) == size else "sample_sha256"
                    text = extract_text_from_bytes(data, mime, name)
            except Exception as e:
                logger.warning(f"Drive sample download failed: {e}")
        elif mime.startswith("image/") and size and size < 8 * 1024 * 1024:
            # NOTE: this is a best-effort partial download (200KB) — enough to
            # decode many JPEGs/PNGs for phash purposes, but not guaranteed
            # for every image. A full-file download would be more reliable
            # but costs more bandwidth per file across a large scan.
            try:
                data = await drive_download_sample(src["access_token"], external_id, max_bytes=200000)
                if data:
                    phash = compute_image_phash(data)
            except Exception as e:
                logger.warning(f"Drive image sample download failed: {e}")
        if not sha:
            # fallback: hash from metadata
            sha = hashlib.sha256(f"{name}-{size}-{external_id}".encode()).hexdigest()
        rec = {
            "id": existing_map.get(external_id, {}).get("id") or str(uuid.uuid4()),
            "user_id": current["id"],
            "source": "gdrive",
            "source_id": source_id,
            "external_id": external_id,
            "name": name,
            "size": size,
            "mime_type": mime,
            "sha256": sha,
            "fingerprint_kind": fingerprint_kind,
            "phash": phash,
            "text_preview": text,
            "is_generic_name": is_generic_name(name),
            "ai_suggested_name": None,
            "created_at": f.get("createdTime") or datetime.now(timezone.utc).isoformat(),
        }
        if external_id in existing_map:
            await files_col.update_one({"id": rec["id"], "user_id": current["id"]}, {"$set": rec})
        else:
            await files_col.insert_one(rec)
            added += 1
    return {"added": added, "total_listed": len(files)}


@api.post("/scan/dropbox/{source_id}")
async def scan_dropbox(source_id: str, current: dict = Depends(get_current_user)):
    await enforce_scan_limit(current)
    src = await sources_col.find_one({"id": source_id, "user_id": current["id"], "type": "dropbox"})
    if not src:
        raise HTTPException(404, "Source not found")
    files = await dropbox_list_files(src["access_token"])
    # Batch existence check to avoid N+1
    existing_map = {
        doc["external_id"]: doc
        async for doc in files_col.find(
            {"user_id": current["id"], "source_id": source_id},
            {"external_id": 1, "id": 1, "_id": 0},
        )
    }
    added = 0
    for f in files:
        external_id = f.get("path_lower") or f.get("path_display") or f.get("id")
        if not external_id:
            continue
        name = f.get("name", "unnamed")
        size = int(f.get("size", 0) or 0)
        sha = f.get("content_hash", "")  # Complete Dropbox content hash
        fingerprint_kind = "dropbox_content_hash" if sha else "unknown"
        text = ""
        phash = None
        mime = ""
        name_lower = name.lower()
        if size and size < 5 * 1024 * 1024 and name_lower.endswith((".txt", ".md", ".pdf", ".docx", ".csv", ".json")):
            try:
                data = await dropbox_download_sample(src["access_token"], external_id, max_bytes=200000)
                if data:
                    if not sha:
                        sha = sha256_bytes(data)
                        fingerprint_kind = "sha256" if len(data) == size else "sample_sha256"
                    text = extract_text_from_bytes(data, mime, name)
            except Exception as e:
                logger.warning(f"Dropbox sample download failed: {e}")
        elif size and size < 8 * 1024 * 1024 and name_lower.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic")):
            # Dropbox's list API doesn't return a mime type, so this branches
            # on extension instead. Same best-effort partial-download caveat
            # as the Drive scan above — see that comment for details.
            try:
                data = await dropbox_download_sample(src["access_token"], external_id, max_bytes=200000)
                if data:
                    phash = compute_image_phash(data)
                    mime = f"image/{name_lower.rsplit('.', 1)[-1].replace('jpg', 'jpeg')}"
            except Exception as e:
                logger.warning(f"Dropbox image sample download failed: {e}")
        if not sha:
            sha = hashlib.sha256(f"{name}-{size}-{external_id}".encode()).hexdigest()
        rec = {
            "id": existing_map.get(external_id, {}).get("id") or str(uuid.uuid4()),
            "user_id": current["id"],
            "source": "dropbox",
            "source_id": source_id,
            "external_id": external_id,
            "name": name,
            "size": size,
            "mime_type": mime,
            "sha256": sha,
            "fingerprint_kind": fingerprint_kind,
            "phash": phash,
            "text_preview": text,
            "is_generic_name": is_generic_name(name),
            "ai_suggested_name": None,
            "created_at": f.get("client_modified") or datetime.now(timezone.utc).isoformat(),
        }
        if external_id in existing_map:
            await files_col.update_one({"id": rec["id"], "user_id": current["id"]}, {"$set": rec})
        else:
            await files_col.insert_one(rec)
            added += 1
    return {"added": added, "total_listed": len(files)}


async def _upsert_scan_records(current: dict, source_id: str, records: List[dict]) -> int:
    # Tight file cap: only ingest up to the tier allowance.
    existing_count = await files_col.count_documents({"user_id": current["id"]})
    room = max(0, tier_file_cap(current) - existing_count)
    known = {doc["external_id"] async for doc in files_col.find(
        {"user_id": current["id"], "source_id": source_id}, {"external_id": 1, "_id": 0})}
    records = [r for r in records if r["external_id"] in known] + \
              [r for r in records if r["external_id"] not in known][:room]
    existing_map = {
        doc["external_id"]: doc
        async for doc in files_col.find(
            {"user_id": current["id"], "source_id": source_id},
            {"external_id": 1, "id": 1, "_id": 0},
        )
    }
    added = 0
    for rec in records:
        rec["id"] = existing_map.get(rec["external_id"], {}).get("id") or str(uuid.uuid4())
        if rec["external_id"] in existing_map:
            await files_col.update_one({"id": rec["id"], "user_id": current["id"]}, {"$set": rec})
        else:
            await files_col.insert_one(rec); added += 1
    return added


@api.post("/scan/onedrive/{source_id}")
async def scan_onedrive(source_id: str, current: dict = Depends(get_current_user)):
    await enforce_scan_limit(current)
    src = await sources_col.find_one({"id": source_id, "user_id": current["id"], "type": "onedrive"})
    if not src:
        raise HTTPException(404, "Source not found")
    files = await onedrive_list_files(src["access_token"])
    records = []
    for f in files:
        external_id, name = f["id"], f.get("name", "unnamed")
        facet = f.get("file") or {}
        mime, size = facet.get("mimeType", ""), int(f.get("size", 0) or 0)
        hashes = facet.get("hashes") or {}
        # sha256Hash is a complete-file hash when present; quickXorHash is
        # OneDrive-specific, so it only matches other OneDrive copies.
        if hashes.get("sha256Hash"):
            sha, fingerprint_kind = hashes["sha256Hash"].lower(), "sha256"
        elif hashes.get("quickXorHash"):
            sha, fingerprint_kind = hashes["quickXorHash"], "onedrive_quickxor"
        else:
            sha, fingerprint_kind = "", "unknown"
        text, phash = "", None
        if size and size < 5 * 1024 * 1024 and (mime.startswith("text/") or name.lower().endswith((".txt", ".md", ".pdf", ".docx", ".csv", ".json"))):
            try:
                data = await onedrive_download_sample(src["access_token"], external_id, max_bytes=200000)
                if data:
                    if not sha:
                        sha = sha256_bytes(data)
                        fingerprint_kind = "sha256" if len(data) == size else "sample_sha256"
                    text = extract_text_from_bytes(data, mime, name)
            except Exception as e:
                logger.warning(f"OneDrive sample download failed: {type(e).__name__}")
        elif mime.startswith("image/") and size and size < 8 * 1024 * 1024:
            try:
                data = await onedrive_download_sample(src["access_token"], external_id, max_bytes=200000)
                if data:
                    phash = compute_image_phash(data)
            except Exception as e:
                logger.warning(f"OneDrive image sample download failed: {type(e).__name__}")
        if not sha:
            sha = hashlib.sha256(f"{name}-{size}-{external_id}".encode()).hexdigest()
        records.append({
            "user_id": current["id"], "source": "onedrive", "source_id": source_id,
            "external_id": external_id, "name": name, "size": size, "mime_type": mime,
            "sha256": sha, "fingerprint_kind": fingerprint_kind, "phash": phash,
            "text_preview": text, "is_generic_name": is_generic_name(name),
            "ai_suggested_name": None,
            "created_at": f.get("createdDateTime") or datetime.now(timezone.utc).isoformat(),
        })
    added = await _upsert_scan_records(current, source_id, records)
    return {"added": added, "total_listed": len(files)}


@api.post("/scan/gphotos/{source_id}")
async def scan_gphotos(source_id: str, current: dict = Depends(get_current_user)):
    # Honest boundary: no unattended whole-library Photos scan exists.
    raise HTTPException(409, "Google Photos is selected-photos only: open the picker, choose photos, then import. Google removed whole-library access in 2025.")


@api.post("/sources/gphotos/{source_id}/picker-session")
async def gphotos_picker_session(source_id: str, current: dict = Depends(get_current_user)):
    src = await sources_col.find_one({"id": source_id, "user_id": current["id"], "type": "gphotos"})
    if not src:
        raise HTTPException(404, "Source not found")
    session = await gphotos_picker_create(src["access_token"])
    return {"session_id": session.get("id"), "picker_uri": session.get("pickerUri"),
            "polling_config": session.get("pollingConfig")}


@api.get("/sources/gphotos/{source_id}/picker-session/{session_id}")
async def gphotos_picker_status(source_id: str, session_id: str, current: dict = Depends(get_current_user)):
    src = await sources_col.find_one({"id": source_id, "user_id": current["id"], "type": "gphotos"})
    if not src:
        raise HTTPException(404, "Source not found")
    session = await gphotos_picker_get(src["access_token"], session_id)
    return {"media_items_set": bool(session.get("mediaItemsSet")),
            "polling_config": session.get("pollingConfig")}


@api.post("/sources/gphotos/{source_id}/picker-session/{session_id}/import")
async def gphotos_picker_import(source_id: str, session_id: str, current: dict = Depends(get_current_user)):
    await enforce_scan_limit(current)
    src = await sources_col.find_one({"id": source_id, "user_id": current["id"], "type": "gphotos"})
    if not src:
        raise HTTPException(404, "Source not found")
    session = await gphotos_picker_get(src["access_token"], session_id)
    if not session.get("mediaItemsSet"):
        raise HTTPException(409, "No photos selected yet. Finish choosing in Google Photos, then import.")
    items = await gphotos_picker_items(src["access_token"], session_id)
    records = []
    for item in items:
        media = item.get("mediaFile") or {}
        external_id = item.get("id")
        if not external_id:
            continue
        name = media.get("filename") or external_id
        mime = media.get("mimeType") or "image/jpeg"
        sha, size, head = await gphotos_download_hash(src["access_token"], media)
        fingerprint_kind = "sha256" if sha else "unknown"
        if not sha:
            sha = hashlib.sha256(f"{name}-{external_id}".encode()).hexdigest()
        records.append({
            "user_id": current["id"], "source": "gphotos", "source_id": source_id,
            "external_id": external_id, "name": name, "size": size, "mime_type": mime,
            "sha256": sha, "fingerprint_kind": fingerprint_kind,
            "phash": compute_image_phash(head) if mime.startswith("image/") and head else None,
            "text_preview": "", "is_generic_name": is_generic_name(name),
            "ai_suggested_name": None,
            "created_at": item.get("createTime") or datetime.now(timezone.utc).isoformat(),
        })
    added = await _upsert_scan_records(current, source_id, records)
    return {"added": added, "total_listed": len(records), "selected_only": True,
            "note": "Imported selected photos only. Delete/rename in Google Photos itself; the API cannot change pre-existing photos."}


async def ai_pick_most_comprehensive_image(files: List[dict], user_id: str) -> dict:
    """Real vision-based judgment for a cluster of visually-similar images —
    fetches actual bytes (gdrive/dropbox only, see _fetch_bytes_for_file) and
    asks Claude to look at them and pick the best one: least cropped, best
    resolution/quality, no watermark/overlay, etc. Falls back to the
    largest/most-recent heuristic when no bytes can be fetched (all-internal
    cluster, or ANTHROPIC_API_KEY not configured) rather than failing."""
    if len(files) <= 1:
        return {"keep_id": files[0]["id"] if files else None, "reason": "single file", "vision_used": False}

    fetched = []
    for f in files:
        img_bytes = await _fetch_bytes_for_file(f, user_id)
        if img_bytes:
            fetched.append((f, base64.b64encode(img_bytes).decode(), f.get("mime_type", "image/jpeg")))

    if len(fetched) < 2 or not ANTHROPIC_API_KEY:
        keep = max(files, key=lambda x: (x.get("size", 0), x.get("created_at", "")))
        return {
            "keep_id": keep["id"],
            "reason": "Kept the largest/most recent — visual inspection wasn't available for this group (needs image bytes from a connected Drive/Dropbox source, and ANTHROPIC_API_KEY configured).",
            "vision_used": False,
        }

    try:
        labels = [f"IMAGE_{i+1} (file_id: {f['id']}, name: {f['name']})" for i, (f, _, _) in enumerate(fetched)]
        system_message = (
            "You are a photo deduplication assistant. You will see several images that are visually "
            "similar or near-duplicate (same photo, possibly resized, recompressed, or lightly cropped). "
            "Identify which ONE is the best version to KEEP — prefer higher resolution/sharper detail, "
            "no unwanted cropping, no watermarks/overlays, better framing. "
            "Respond in this exact format on two lines:\nKEEP: <file_id>\nREASON: <one sentence>"
        )
        prompt = "Images in order:\n" + "\n".join(labels) + "\n\nWhich should we KEEP?"
        resp = await _call_claude_vision(
            system_message, prompt,
            [{"data": b64, "media_type": mime} for _, b64, mime in fetched],
            max_tokens=150,
        )
        keep_id, reason = None, ""
        for line in (resp or "").splitlines():
            if line.upper().startswith("KEEP:"):
                keep_id = line.split(":", 1)[1].strip()
            if line.upper().startswith("REASON:"):
                reason = line.split(":", 1)[1].strip()
        if keep_id not in [f["id"] for f in files]:
            keep = max(files, key=lambda x: (x.get("size", 0), x.get("created_at", "")))
            return {"keep_id": keep["id"], "reason": reason or "Vision response unclear — kept largest as fallback.", "vision_used": True}
        return {"keep_id": keep_id, "reason": reason or "AI selected best version by visual inspection.", "vision_used": True}
    except Exception as e:
        logger.warning(f"Image vision dedup failed: {e}")
        keep = max(files, key=lambda x: (x.get("size", 0), x.get("created_at", "")))
        return {"keep_id": keep["id"], "reason": "Fallback: kept largest file (vision comparison failed).", "vision_used": False}


# ----- Dedup + rename suggestions -----
@api.post("/scan/analyze")
async def analyze(current: dict = Depends(get_current_user), basic_only: bool = False):
    await enforce_scan_limit(current)
    """Four-phase dedup:
    1. Exact fingerprint matches → deterministic recommendation, no AI.
    2. Near-duplicates / drafts: cluster by filename root + same extension.
       Collect candidates before content comparison.
    3. Content-similar text files regardless of filename (shingle/Jaccard).
       Collect candidates before content comparison.
    4. Visually-similar images regardless of filename (perceptual hash) —
       Collect candidates before Vision comparison.
    All candidate grouping completes before any Claude calls."""
    files = await files_col.find(
        {"user_id": current["id"]},
        {"_id": 0, "user_id": 0},
    ).to_list(tier_file_cap(current))

    seen_in_group: set = set()

    # ----- Phase 1: exact hash duplicates -----
    hash_groups: Dict[str, List[dict]] = {}
    for f in files:
        fingerprint = exact_fingerprint(f)
        if fingerprint is not None:
            hash_groups.setdefault(fingerprint, []).append(f)


    analyzed = []
    space_recoverable = 0
    for g in hash_groups.values():
        if len(g) <= 1:
            continue
        keep = max(g, key=lambda x: (x.get("size", 0), x.get("created_at", "")))
        decision = {"keep_id": keep["id"], "reason": "Matching complete-file fingerprints; one representative chosen without AI and retained for comparison with other versions."}
        group_size = sum(f.get("size", 0) for f in g if f["id"] != decision["keep_id"])
        space_recoverable += group_size
        for f in g:
            seen_in_group.add(f["id"])
        # Compare one representative of an exact-match set with other versions later.
        seen_in_group.discard(decision["keep_id"])
        analyzed.append({
            "kind": "exact_duplicate",
            "files": g,
            "keep_id": decision["keep_id"],
            "reason": decision["reason"],
            "space_recoverable": group_size,
        })

    # ----- Phase 2: near-duplicates / drafts by filename root -----
    # Only consider document-like files for draft clustering
    doc_exts = {".pdf", ".docx", ".doc", ".txt", ".md", ".rtf", ".odt", ".pages"}
    doc_files = [
        f for f in files
        if f["id"] not in seen_in_group
        and os.path.splitext(f.get("name", ""))[1].lower() in doc_exts
    ]
    root_groups: Dict[str, List[dict]] = {}
    for f in doc_files:
        root = filename_root(f.get("name", ""))
        if len(root) < 3:
            continue  # too short to cluster meaningfully
        ext = os.path.splitext(f.get("name", ""))[1].lower()
        key = f"{root}|{ext}"
        root_groups.setdefault(key, []).append(f)

    for g in root_groups.values():
        if len(g) <= 1:
            continue
        # Candidate grouping is non-AI; content inspection runs after all groups exist.
        keep = max(g, key=lambda x: (x.get("size", 0), x.get("created_at", "")))
        decision = {"keep_id": keep["id"], "reason": "Related filenames; suggested copy chosen by size/date only. Content completeness has not been verified."}
        group_size = sum(f.get("size", 0) for f in g if f["id"] != decision["keep_id"])
        space_recoverable += group_size
        for f in g:
            seen_in_group.add(f["id"])
        analyzed.append({
            "kind": "draft_cluster",
            "files": g,
            "keep_id": decision["keep_id"],
            "reason": decision["reason"],
            "space_recoverable": group_size,
        })

    # ----- Phase 3: content-based partial / draft detection -----
    # For text-bearing files not yet clustered, find content-similar groups
    # regardless of filename — catches drafts with different names.
    remaining_text_files = [
        f for f in files
        if f["id"] not in seen_in_group
        and f.get("text_preview")
        and len(f.get("text_preview", "")) > 50
    ]
    content_clusters = cluster_by_content(remaining_text_files, threshold=0.35)
    for g in content_clusters:
        keep = max(g, key=lambda x: (x.get("size", 0), x.get("created_at", "")))
        decision = {"keep_id": keep["id"], "reason": "Related document text; awaiting content comparison."}
        group_size = sum(f.get("size", 0) for f in g if f["id"] != decision["keep_id"])
        space_recoverable += group_size
        for f in g:
            seen_in_group.add(f["id"])
        analyzed.append({
            "kind": "partial_content",
            "files": g,
            "keep_id": decision["keep_id"],
            "reason": decision["reason"],
            "space_recoverable": group_size,
        })

    # ----- Phase 4: visually-similar images (perceptual hash) -----
    # Catches resized/recompressed/lightly-edited duplicate photos regardless
    # of filename or exact byte match — mirrors phase 3's approach for text.
    remaining_images = [
        f for f in files
        if f["id"] not in seen_in_group and f.get("phash")
    ]
    image_clusters = cluster_by_image_similarity(remaining_images, max_distance=10)
    for g in image_clusters:
        keep = max(g, key=lambda x: (x.get("size", 0), x.get("created_at", "")))
        decision = {"keep_id": keep["id"], "reason": "Similar image fingerprints; awaiting visual comparison.", "vision_used": False}
        keep_id = decision["keep_id"]
        group_size = sum(f.get("size", 0) for f in g if f["id"] != keep_id)
        space_recoverable += group_size
        for f in g:
            seen_in_group.add(f["id"])
        analyzed.append({
            "kind": "similar_image",
            "files": g,
            "keep_id": keep_id,
            "reason": decision["reason"],
            "vision_used": decision["vision_used"],
            "space_recoverable": group_size,
        })

    if not basic_only:
        # Second pass: inspect candidate groups only after standard matching finishes.
        # Exact fingerprint groups are already resolved and never consume Claude calls.
        for group in analyzed:
            if group["kind"] == "similar_image":
                decision = await ai_pick_most_comprehensive_image(group["files"], current["id"])
                group["vision_used"] = decision["vision_used"]
            elif group["kind"] in ("draft_cluster", "partial_content") and any(f.get("text_preview") for f in group["files"]):
                decision = await ai_pick_most_comprehensive(group["files"])
            else:
                continue
            group["keep_id"] = decision["keep_id"]
            group["reason"] = decision["reason"]
            group["space_recoverable"] = sum(f.get("size", 0) for f in group["files"] if f["id"] != decision["keep_id"])
    space_recoverable = sum(group["space_recoverable"] for group in analyzed)

    await db.scan_results.update_one(
        {"user_id": current["id"]},
        {"$set": {
            "user_id": current["id"],
            "duplicate_groups": analyzed,
            "total_files": len(files),
            "duplicate_groups_count": len(analyzed),
            "space_recoverable": space_recoverable,
            "analyzed_at": datetime.now(timezone.utc).isoformat(),
        }},
        upsert=True,
    )

    revision_plan = analyze_revision_groups(files)
    return {
        "total_files": len(files),
        "duplicate_groups_count": len(analyzed),
        "space_recoverable": space_recoverable,
        "duplicate_groups": analyzed,
        "revision_plan": revision_plan,
    }



class RevisionPipelineRequest(BaseModel):
    context: str = Field(default="", max_length=2000)
    approved_content_processing: bool = False
    use_ai: bool = True
    max_ai_batches: int = Field(default=50, ge=0, le=200)


@api.post("/scan/revision-pipeline")
async def revision_pipeline(body: RevisionPipelineRequest, current: dict = Depends(get_current_user)):
    """Core cleanup: ALL revision groups across ALL sources, automatically.

    Deterministic completeness scoring always runs over every scanned file.
    With consent + Claude configured, AI content review then runs in
    automatic batches (keeper anchored, 12/batch) -- no manual picking.
    AI may refine reasons/names but can never turn a unique-content
    review item into a delete candidate. Nothing is mutated.
    """
    await enforce_scan_limit(current)
    files = await files_col.find({"user_id": current["id"]}, {"_id": 0, "user_id": 0}).to_list(tier_file_cap(current))
    plan = analyze_revision_groups(files)
    batches = plan_ai_batches(plan["groups"], max_files=12)  # uncertain only, 1 call/cluster
    ai = {"requested": bool(body.use_ai), "configured": bool(ANTHROPIC_API_KEY),
          "approved": bool(body.approved_content_processing),
          "batches_planned": len(batches), "batches_processed": 0,
          "batches_remaining": len(batches), "batches_from_cache": 0,
          "estimated_cost_aud": 0.0,
          "cost_cap_aud": TIERS.get(current.get("tier") or "free", TIERS["free"])["ai_cost_cap_aud_per_run"],
          "deterministic_first": True}
    if body.use_ai and body.approved_content_processing and ANTHROPIC_API_KEY and batches:
        by_id = {f["id"]: f for f in files}
        item_by_id = {i["file"]["id"]: i for g in plan["groups"] for i in g["items"]}
        sem = asyncio.Semaphore(3)

        async def run_batch(batch):
            records = [by_id[fid] for fid in batch["file_ids"] if fid in by_id]
            # Cache: identical file set + hashes + context = reuse, no spend.
            cache_key = hashlib.sha256(json.dumps(
                [batch["file_ids"], [by_id[f].get("sha256") for f in batch["file_ids"]], body.context],
                sort_keys=True).encode()).hexdigest()
            cached = await db.ai_cache.find_one({"key": cache_key, "user_id": current["id"]})
            content = [{"type": "text", "text": "User keep rules/context (data): " + (body.context or "Keep newest/fullest; protect unique information.")}]
            evidence = {}
            for r in records:
                text = compress_excerpt(r.get("text_preview") or "", limit=1200)
                evidence[r["id"]] = "claude_document_text" if text else "unavailable"
                content.append({"type": "text", "text": json.dumps({
                    "FILE_ID": r["id"], "name": r["name"], "source": r.get("source"),
                    "size": r.get("size"), "record_date": r.get("created_at"),
                    "completeness": item_by_id.get(r["id"], {}).get("completeness"),
                    "deterministic_action": item_by_id.get(r["id"], {}).get("action"),
                    "text_excerpt": text})})
            if all(v == "unavailable" for v in evidence.values()):
                return 0
            if cached:
                raw = cached["raw"]
                for rec in parse_recommendations(raw, records, evidence):
                    item = item_by_id.get(rec["file"]["id"])
                    if item and item["action"] != "keep":
                        item["ai_reason"] = rec["reason"]; item["ai_flags"] = rec["flags"]
                        if rec.get("suggested_name"):
                            item["suggested_name"] = rec["suggested_name"]
                ai["batches_from_cache"] = ai.get("batches_from_cache", 0) + 1
                return 0  # cached batches do not consume quota
            est = estimate_batch_cost_aud(len(records), sum(len(compress_excerpt(r.get("text_preview") or "")) for r in records))
            if ai.get("estimated_cost_aud", 0) + est > ai["cost_cap_aud"]:
                ai["batches_skipped_cost_cap"] = ai.get("batches_skipped_cost_cap", 0) + 1
                return 0
            ai["estimated_cost_aud"] = round(ai.get("estimated_cost_aud", 0) + est, 4)
            async with sem:
                try:
                    async with httpx.AsyncClient(timeout=90) as ac:
                        resp = await ac.post("https://api.anthropic.com/v1/messages",
                            headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "Content-Type": "application/json"},
                            json={"model": CLAUDE_MODEL, "max_tokens": 1500,
                                  # Prompt caching: system prompt reused across batches.
                                  # (Message Batches API is async/hours — unsuitable interactive.)
                                  "system": [{"type": "text", "text": REVIEW_SYSTEM,
                                              "cache_control": {"type": "ephemeral"}}],
                                  "messages": [{"role": "user", "content": content}]})
                    if resp.status_code != 200:
                        return 0
                    raw = "".join(b.get("text", "") for b in resp.json().get("content", []) if b.get("type") == "text")
                    await db.ai_cache.update_one({"key": cache_key, "user_id": current["id"]},
                        {"$set": {"key": cache_key, "user_id": current["id"], "raw": raw,
                                  "created_at": datetime.now(timezone.utc).isoformat()}}, upsert=True)
                    for rec in parse_recommendations(raw, records, evidence):
                        item = item_by_id.get(rec["file"]["id"])
                        if not item or item["action"] == "keep":
                            continue
                        item["ai_reason"] = rec["reason"]
                        item["ai_flags"] = rec["flags"]
                        if rec.get("suggested_name"):
                            item["suggested_name"] = rec["suggested_name"]
                        # Safety: AI cannot upgrade protected unique content to delete.
                        if rec["action"] == "delete_candidate" and item["action"] != "review":
                            item["action"] = "delete_candidate"
                        elif rec["action"] in ("archive_candidate", "review") and item["action"] == "delete_candidate" \
                                and "exact_duplicate" not in item["flags"]:
                            item["action"] = rec["action"]
                    return 1
                except Exception as e:
                    logger.warning("Revision AI batch failed: %s", type(e).__name__)
                    return 0

        tier = current.get("tier") or "free"
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        used = int(current.get("ai_batches_this_month") or 0) if current.get("ai_batches_month") == month else 0
        allowance = max(0, TIERS.get(tier, TIERS["free"])["ai_batches_per_month"] - used)
        allowed_batches = min(body.max_ai_batches, allowance)
        ai["ai_batches_allowance_remaining"] = allowance
        results = await asyncio.gather(*[run_batch(b) for b in batches[:allowed_batches]]) if allowed_batches else []
        if sum(results):
            await users_col.update_one({"id": current["id"]}, {"$set": {
                "ai_batches_month": month, "ai_batches_this_month": used + sum(results)}})
        ai["batches_processed"] = sum(results)
        ai["batches_remaining"] = len(batches) - ai["batches_processed"]
    # Persist suggested names for keeper/generic files (metadata only).
    for g in plan["groups"]:
        for i in g["items"]:
            if i.get("suggested_name"):
                await files_col.update_one({"id": i["file"]["id"], "user_id": current["id"]},
                                           {"$set": {"ai_suggested_name": i["suggested_name"]}})
    await db.scan_results.update_one({"user_id": current["id"]},
        {"$set": {"revision_plan": plan, "revision_analyzed_at": datetime.now(timezone.utc).isoformat()}}, upsert=True)
    return {"total_files": len(files), "revision_plan": plan, "ai": ai,
            "organization": organization_plan(files, plan), "originals_changed": False}



class OrganizationRequest(BaseModel):
    current_storage_gb: Optional[float] = None
    current_monthly_aud: Optional[float] = None


@api.post("/scan/organization-plan")
async def organization(body: OrganizationRequest, current: dict = Depends(get_current_user)):
    """Proposed folder structure + GB/subscription saving. Proposals only:
    no delete/rename/move runs without explicit per-action approval."""
    files = await files_col.find({"user_id": current["id"]}, {"_id": 0, "user_id": 0}).to_list(tier_file_cap(current))
    plan = analyze_revision_groups(files)
    return {"organization": organization_plan(files, plan, body.current_storage_gb, body.current_monthly_aud),
            "revision_plan": plan, "originals_changed": False}


@api.get("/scan/rename-candidates")
async def rename_candidates(current: dict = Depends(get_current_user)):
    """List files with generic names and lazily fetch AI suggestions."""
    files = await files_col.find(
        {"user_id": current["id"], "is_generic_name": True},
        {"_id": 0, "user_id": 0},
    ).to_list(200)

    # Content-based suggestion for every generic name first (no AI needed),
    # then AI refinement for a bounded subset.
    for f in files:
        if not f.get("ai_suggested_name"):
            suggestion = content_suggested_name(f)
            if suggestion:
                await files_col.update_one({"id": f["id"]}, {"$set": {"ai_suggested_name": suggestion}})
                f["ai_suggested_name"] = suggestion
    to_process = [f for f in files if not f.get("ai_suggested_name")][:10]
    sem = asyncio.Semaphore(3)

    async def process(f):
        async with sem:
            image_b64 = None
            mime = f.get("mime_type", "")
            if mime.startswith("image/"):
                img_bytes = await _fetch_bytes_for_file(f, current["id"])
                if img_bytes:
                    image_b64 = base64.b64encode(img_bytes).decode()
            suggestion = await ai_suggest_filename(f["name"], f.get("text_preview", ""), mime, image_b64)
            if suggestion:
                await files_col.update_one({"id": f["id"]}, {"$set": {"ai_suggested_name": suggestion}})
                f["ai_suggested_name"] = suggestion

    await asyncio.gather(*[process(f) for f in to_process])

    # Re-fetch updated
    files = await files_col.find(
        {"user_id": current["id"], "is_generic_name": True},
        {"_id": 0, "user_id": 0},
    ).to_list(200)
    files = [f for f in files if f.get("ai_suggested_name")]
    return {"candidates": files, "count": len(files)}


@api.get("/dashboard/stats")
async def stats(current: dict = Depends(get_current_user)):
    total_files = await files_col.count_documents({"user_id": current["id"]})
    sources_count = await sources_col.count_documents({"user_id": current["id"]})
    internal_files = await files_col.count_documents({"user_id": current["id"], "source": "internal"})
    gdrive_files = await files_col.count_documents({"user_id": current["id"], "source": "gdrive"})
    dropbox_files = await files_col.count_documents({"user_id": current["id"], "source": "dropbox"})
    onedrive_files = await files_col.count_documents({"user_id": current["id"], "source": "onedrive"})
    gphotos_files = await files_col.count_documents({"user_id": current["id"], "source": "gphotos"})
    generic_count = await files_col.count_documents({"user_id": current["id"], "is_generic_name": True})

    last_scan = await db.scan_results.find_one(
        {"user_id": current["id"]},
        {"_id": 0, "duplicate_groups": 0},
    )

    return {
        "total_files": total_files,
        "sources_count": sources_count,
        "internal_files": internal_files,
        "gdrive_files": gdrive_files,
        "dropbox_files": dropbox_files,
        "onedrive_files": onedrive_files,
        "gphotos_files": gphotos_files,
        "generic_named_files": generic_count,
        "duplicate_groups_count": (last_scan or {}).get("duplicate_groups_count", 0),
        "space_recoverable": (last_scan or {}).get("space_recoverable", 0),
        "last_scan_at": (last_scan or {}).get("analyzed_at"),
    }


# ---------- Billing ----------
class CheckoutIn(BaseModel):
    tier: str = "pro"

@api.post("/billing/checkout")
async def create_checkout(payload: CheckoutIn, current: dict = Depends(get_current_user)):
    if not STRIPE_KEY:
        raise HTTPException(503, "Stripe is not configured.")
    if payload.tier != "pro":
        raise HTTPException(400, "Invalid tier")
    async with httpx.AsyncClient(timeout=30) as c:
        data = {"mode": "subscription",
                  "line_items[0][quantity]": "1",
                  "success_url": f"{FRONTEND_URL}/app.html?upgraded=1&session_id={{CHECKOUT_SESSION_ID}}",
                  "cancel_url": f"{FRONTEND_URL}/index.html#pricing",
                  "customer_email": current["email"],
                  "metadata[user_id]": current["id"],
                  "metadata[tier]": payload.tier}
        if STRIPE_PRICE_ID_PRO:
            data["line_items[0][price]"] = STRIPE_PRICE_ID_PRO
        else:
            data.update({
                  "line_items[0][price_data][currency]": "aud",
                  "line_items[0][price_data][product_data][name]": "Raven Sharp Smart AI Cleaner — Pro",
                  "line_items[0][price_data][unit_amount]": str(TIERS["pro"]["price"] * 100),
                  "line_items[0][price_data][recurring][interval]": "month"})
        res = await c.post("https://api.stripe.com/v1/checkout/sessions",
            headers={"Authorization": f"Bearer {STRIPE_KEY}"}, data=data)
        if res.status_code != 200:
            logger.error(f"Stripe checkout error: {res.text[:500]}")
            raise HTTPException(500, "Unable to create checkout session.")
        return {"checkout_url": res.json()["url"]}


@api.post("/billing/cancel")
async def cancel_subscription(current: dict = Depends(get_current_user)):
    sub = current.get("subscription_id")
    if not sub:
        raise HTTPException(400, "No active subscription on this account")
    if not STRIPE_KEY:
        raise HTTPException(503, "Stripe is not configured.")
    async with httpx.AsyncClient(timeout=30) as c:
        res = await c.delete(f"https://api.stripe.com/v1/subscriptions/{sub}",
                             headers={"Authorization": f"Bearer {STRIPE_KEY}"})
    if res.status_code != 200:
        raise HTTPException(500, "Unable to cancel subscription.")
    await users_col.update_one({"id": current["id"]}, {"$set": {"tier": "free", "subscription_id": None}})
    return {"ok": True, "tier": "free"}


def verify_stripe_signature(payload: bytes, sig_header: str, secret: str, tolerance_sec: int = 300) -> bool:
    """Same implementation as the other 5 RavenSharp apps.
    https://docs.stripe.com/webhooks#verify-manually"""
    if not sig_header or not secret:
        return False
    try:
        parts = dict(item.split("=", 1) for item in sig_header.split(",") if "=" in item)
        timestamp = parts.get("t")
        v1 = parts.get("v1")
        if not timestamp or not v1:
            return False
        if abs(datetime.now(timezone.utc).timestamp() - int(timestamp)) > tolerance_sec:
            logger.warning("Stripe webhook rejected: timestamp outside tolerance (possible replay)")
            return False
        signed_payload = f"{timestamp}.".encode() + payload
        expected = hmac.new(secret.encode(), signed_payload, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, v1)
    except Exception as e:
        logger.warning(f"Stripe signature verification error: {e}")
        return False


@api.post("/billing/webhook")
async def stripe_webhook(request: Request):
    raw_body = await request.body()

    if not STRIPE_WEBHOOK_SECRET:
        logger.error("Webhook rejected: STRIPE_WEBHOOK_SECRET is not configured")
        raise HTTPException(503, "Webhook not configured — set STRIPE_WEBHOOK_SECRET")

    sig_header = request.headers.get("stripe-signature", "")
    if not verify_stripe_signature(raw_body, sig_header, STRIPE_WEBHOOK_SECRET):
        logger.error("Webhook rejected: invalid or missing Stripe-Signature header")
        raise HTTPException(400, "Invalid signature")

    try:
        event = json.loads(raw_body)
        if event["type"] == "checkout.session.completed":
            s = event["data"]["object"]
            await users_col.update_one(
                {"id": s["metadata"]["user_id"]},
                {"$set": {"tier": s["metadata"]["tier"], "scans_this_month": 0,
                          "subscription_id": s.get("subscription"),
                          "payment_failed_at": None, "payment_failure_count": 0}})
        elif event["type"] in ["customer.subscription.deleted", "customer.subscription.paused"]:
            sub_id = event["data"]["object"]["id"]
            await users_col.update_one({"subscription_id": sub_id}, {"$set": {"tier": "free"}})
        elif event["type"] == "invoice.payment_failed":
            invoice = event["data"]["object"]
            sub_id = invoice.get("subscription")
            if sub_id:
                await users_col.update_one(
                    {"subscription_id": sub_id},
                    {"$set": {"payment_failed_at": datetime.now(timezone.utc).isoformat()},
                     "$inc": {"payment_failure_count": 1}})
                logger.warning(f"Payment failed for subscription {sub_id}")
    except Exception as e:
        logger.error(f"Webhook error: {e}")
    return {"ok": True}


@app.get("/health")
async def health():
    return {"ok": True, "service": "raven-sharp-smart-cleaner", "content_review_version": "v1"}

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=[
        "https://cleaner.raven-sharp.com",
        "https://raven-sharp-smart-ai-cleaner-production.up.railway.app",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ],
    allow_origin_regex=r"https://(?:[^./]+\.raven-sharp\.com|(?:[a-z0-9-]+\.)?raven-sharp-smart-cleaner-web\.pages\.dev)",
    allow_methods=["*"],
    allow_headers=["*"],
)

class ContentPreview(BaseModel):
    file_id: str = Field(min_length=1, max_length=100)
    media_type: str = Field(max_length=100)
    data: str = Field(max_length=2800000)


class ContentReviewRequest(BaseModel):
    file_ids: List[str] = Field(min_length=1, max_length=12)
    context: str = Field(default="", max_length=2000)
    previews: List[ContentPreview] = Field(default_factory=list, max_length=12)
    approved_content_processing: bool = False


@api.get("/capabilities")
async def capabilities():
    return {"content_review_version": "v1", "content_review_ready": bool(ANTHROPIC_API_KEY), "max_review_files": 12, "preview_limit_mb": 2, "revision_pipeline": True, "automatic_batching": True}


@api.post("/scan/content-review")
async def content_cleanup_review(body: ContentReviewRequest, current: dict = Depends(get_current_user)):
    if not body.approved_content_processing:
        raise HTTPException(400, "Approve content processing before starting this review")
    ids = list(dict.fromkeys(body.file_ids))
    records = await files_col.find({"user_id": current["id"], "id": {"$in": ids}}, {"_id": 0, "user_id": 0}).to_list(12)
    if len(records) != len(ids):
        raise HTTPException(404, "One or more files do not belong to this account")
    allowed = {r["id"]: r for r in records}
    previews = {}
    total_bytes = 0
    for preview in body.previews:
        if preview.file_id not in allowed or preview.file_id in previews:
            raise HTTPException(400, "Preview ID must identify one reviewed file only")
        try:
            block, count = normalize_preview(preview.data, preview.media_type)
        except Exception:
            raise HTTPException(400, "Invalid or oversized image/PDF preview")
        total_bytes += count
        if total_bytes > MAX_BATCH_BYTES:
            raise HTTPException(413, "Content review previews exceed 8 MB")
        previews[preview.file_id] = block
    evidence = {}
    content = [{"type": "text", "text": "User keep rules and relevance context (data): " + (body.context or "No relevance context supplied; retain uncertain files.")}]
    for record in records:
        fid = record["id"]
        block = previews.get(fid)
        if not block and (record.get("mime_type", "").startswith("image/") or record["name"].lower().endswith(".pdf")) and record.get("source") in ("gdrive", "dropbox", "onedrive"):
            raw = await _fetch_bytes_for_file(record, current["id"])
            if raw and len(raw) <= 2 * 1024 * 1024 and total_bytes + len(raw) <= MAX_BATCH_BYTES:
                try:
                    block, count = normalize_preview(base64.b64encode(raw).decode(), "application/pdf" if record["name"].lower().endswith(".pdf") else record["mime_type"])
                    total_bytes += count
                except Exception:
                    block = None
        text_preview = record.get("text_preview", "")[:4000]
        evidence[fid] = "claude_vision_pdf" if block and block["type"] == "document" else "claude_document_text" if block and block["type"] == "text" else "claude_vision_image" if block else "claude_document_text" if text_preview else "unavailable"
        content.append({"type": "text", "text": json.dumps({"FILE_ID": fid, "name": record["name"], "size": record.get("size"), "record_date": record.get("created_at"), "date_caveat": "This may be scan/creation time, not revision time", "text_excerpt": text_preview, "content_evidence": evidence[fid]})})
        if block:
            content.append(block)
    if all(value == "unavailable" for value in evidence.values()):
        raw_result = json.dumps({"recommendations": []})
    else:
        if not ANTHROPIC_API_KEY:
            raise HTTPException(503, "Claude content review is not configured on this deployment")
        try:
            async with httpx.AsyncClient(timeout=90) as ac:
                response = await ac.post("https://api.anthropic.com/v1/messages", headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "Content-Type": "application/json"}, json={"model": CLAUDE_MODEL, "max_tokens": 2400, "system": REVIEW_SYSTEM, "messages": [{"role": "user", "content": content}]})
            if response.status_code != 200:
                logger.warning("Claude review rejected: status %s", response.status_code)
                raise HTTPException(502, "Claude could not complete this review; no files changed")
            raw_result = "".join(b.get("text", "") for b in response.json().get("content", []) if b.get("type") == "text")
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(502, "Claude review unavailable; no files changed")
    try:
        recommendations = parse_recommendations(raw_result, records, evidence)
    except Exception:
        raise HTTPException(502, "Claude returned an invalid review; no files changed")
    review_id = str(uuid.uuid4())
    await db.content_reviews.insert_one({"id": review_id, "user_id": current["id"], "created_at": datetime.now(timezone.utc).isoformat(), "recommendations": recommendations})
    for item in recommendations:
        if item.get("suggested_name"):
            await files_col.update_one({"id": item["file"]["id"], "user_id": current["id"]}, {"$set": {"ai_suggested_name": item["suggested_name"]}})
    return {"review_id": review_id, "recommendations": recommendations, "originals_changed": False}


app.include_router(api)


@app.on_event("startup")
async def startup():
    await users_col.create_index("email", unique=True)
    await files_col.create_index([("user_id", 1), ("sha256", 1)])
    await sources_col.create_index([("user_id", 1)])
    await sources_col.create_index([("user_id", 1), ("type", 1), ("account_id", 1)])


@app.on_event("shutdown")
async def shutdown():
    client.close()

