import asyncio
import hashlib
import html
import logging
import os
import re
import secrets
import string
import time
from contextlib import suppress
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import Any, Dict, List, Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramConflictError
from aiogram.filters import Command, CommandStart
from aiogram.types import BufferedInputFile, CallbackQuery, ChatMemberUpdated, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from bson import ObjectId
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, Field
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from assistant import BarterChecker, is_barter_list_message, parse_barter_sections

# v76: improved logging — hide Telethon/asyncio noise, show real errors clearly.
LOG_LEVEL = os.getenv("LOG_LEVEL", "ERROR").upper()
LOG_LEVEL_VALUE = getattr(logging, LOG_LEVEL, logging.ERROR)
logging.basicConfig(
    level=LOG_LEVEL_VALUE,
    format="%(asctime)s | %(levelname)-5s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# Sembunyikan log rutin dari dependency. Error tetap muncul.
for _logger_name in [
    "aiogram",
    "aiogram.event",
    "aiogram.dispatcher",
]:
    logging.getLogger(_logger_name).setLevel(max(LOG_LEVEL_VALUE, logging.ERROR))

# Telethon: sangat noisy (Task destroyed, Connection recv_loop, MTProtoSender).
# Sembunyikan semua kecuali CRITICAL.
for _logger_name in [
    "telethon",
    "telethon.network",
    "telethon.client",
    "telethon.extensions",
    "telethon.network.mtprotosender",
    "telethon.network.connection",
]:
    logging.getLogger(_logger_name).setLevel(logging.CRITICAL)

# asyncio: "Task was destroyed but it is pending" — tidak berguna di production.
logging.getLogger("asyncio").setLevel(logging.CRITICAL)

# Uvicorn: tampilkan startup/shutdown info kalau LOG_LEVEL <= INFO
for _logger_name in [
    "uvicorn",
    "uvicorn.error",
]:
    logging.getLogger(_logger_name).setLevel(LOG_LEVEL_VALUE)
# Access log (per-request) tetap disembunyikan agar tidak spam
logging.getLogger("uvicorn.access").setLevel(logging.ERROR)

logger = logging.getLogger("fsub")

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "barryarfh")
ADMIN_SESSION_TOKEN = os.getenv("ADMIN_SESSION_TOKEN", "barryarfh")
MONGO_URI = os.getenv("MONGO_URI", "")
MONGO_DB_NAME = os.getenv("MONGO_DB_NAME", "fsub")
# =========================
# FRONTEND / WEBSITE ORIGINS
# =========================
# PUBLIC_API_ORIGIN / PUBLIC_API_ORIGINS isinya domain WEBSITE/FRONTEND yang boleh akses API.
# Contoh:
#   PUBLIC_API_ORIGIN=https://fsubpremium.cloud
#   PUBLIC_API_ORIGINS=https://fsubpremium.cloud,https://www.fsubpremium.cloud
PUBLIC_API_ORIGIN = os.getenv("PUBLIC_API_ORIGIN", "https://fsubpremium.cloud").strip().rstrip("/")
PUBLIC_API_ORIGINS_RAW = os.getenv("PUBLIC_API_ORIGINS", PUBLIC_API_ORIGIN)

def normalize_origin(origin: str) -> str:
    return str(origin or "").strip().rstrip("/")

def build_allowed_origins() -> List[str]:
    raw_items = [PUBLIC_API_ORIGIN, *PUBLIC_API_ORIGINS_RAW.split(",")]
    # Alias opsional agar ENV lebih jelas kalau nanti ingin dipakai.
    raw_items += [
        os.getenv("WEBSITE_URL", ""),
        os.getenv("FRONTEND_URL", ""),
        os.getenv("APP_FRONTEND_URL", ""),
    ]

    origins: List[str] = []
    for item in raw_items:
        item = normalize_origin(item)
        if not item:
            continue
        if item not in origins:
            origins.append(item)

        # Auto tambah www/non-www untuk https domain agar tidak gagal karena beda host.
        if item.startswith("https://www."):
            alt = "https://" + item.removeprefix("https://www.")
            if alt not in origins:
                origins.append(alt)
        elif item.startswith("https://"):
            host = item.removeprefix("https://")
            if not host.startswith("www."):
                alt = "https://www." + host
                if alt not in origins:
                    origins.append(alt)

    # Local dev
    for local in ["http://localhost:3000", "http://localhost:5173", "http://127.0.0.1:5500"]:
        if local not in origins:
            origins.append(local)
    return origins

PUBLIC_API_ORIGINS = build_allowed_origins()
PORT = int(os.getenv("PORT", "8000"))
APP_TIMEZONE = os.getenv("APP_TIMEZONE", "Asia/Jakarta")
DEFAULT_OWNER_ID = int(os.getenv("DEFAULT_OWNER_ID", "0") or "0")
# URL publik backend HTTPS untuk webhook Telegram.
# Set di EasyPanel kalau domain backend berubah.
WEBHOOK_BASE_URL = (
    os.getenv("WEBHOOK_BASE_URL")
    or os.getenv("PUBLIC_WEBHOOK_BASE")
    or os.getenv("BACKEND_PUBLIC_URL")
    or "https://bot-botfsub.1ynxwv.easypanel.host"
).rstrip("/")
WEBHOOK_DROP_PENDING_UPDATES = os.getenv("WEBHOOK_DROP_PENDING_UPDATES", "true").lower() in {"1", "true", "yes", "on"}


if not MONGO_URI:
    logger.warning("MONGO_URI belum diset. Aplikasi tidak akan bisa konek MongoDB sampai ENV diisi.")

mongo_client = AsyncIOMotorClient(MONGO_URI) if MONGO_URI else None
db = mongo_client[MONGO_DB_NAME] if mongo_client is not None else None

# Telegram User API untuk assistant/checker
TELEGRAM_API_ID = int(os.getenv("TELEGRAM_API_ID", "0") or "0")
TELEGRAM_API_HASH = os.getenv("TELEGRAM_API_HASH", "")
BARTER_CHECK_HOUR = int(os.getenv("BARTER_CHECK_HOUR", "23") or "23")  # Jam rekap WIB
BARTER_CHECK_MINUTE = int(os.getenv("BARTER_CHECK_MINUTE", "") or os.getenv("BARTER_CHECK_MINUTES", "") or "0")  # Menit rekap WIB
BARTER_RECHECK_INTERVAL = int(os.getenv("BARTER_RECHECK_INTERVAL", "600") or "600")
# Reminder: jam berapa kirim pengingat kalau admin belum kirim list barter hari ini.
# Bisa diisi beberapa jam dipisah koma, misal "10,14" → reminder jam 10 dan jam 14 WIB.
BARTER_REMINDER_HOURS = [int(h.strip()) for h in (os.getenv("BARTER_REMINDER_HOURS", "10,14") or "10,14").split(",") if h.strip().isdigit()]
barter_checker: Optional[BarterChecker] = None
if TELEGRAM_API_ID and TELEGRAM_API_HASH and db is not None:
    barter_checker = BarterChecker(TELEGRAM_API_ID, TELEGRAM_API_HASH, db)

app = FastAPI(title="BotFsub", version="2.28.0-cors-safe")

# Static files: serve thumbnail uploads untuk Rich Message
UPLOADS_DIR = os.getenv("UPLOADS_DIR", "uploads")
THUMBNAILS_DIR = os.path.join(UPLOADS_DIR, "thumbnails")
os.makedirs(THUMBNAILS_DIR, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=UPLOADS_DIR), name="uploads")

app.add_middleware(
    CORSMiddleware,
    allow_origins=PUBLIC_API_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "Origin", "X-Requested-With"],
    expose_headers=["Content-Type"],
    max_age=86400,
)


@app.middleware("http")
async def cors_safety_headers(request: Request, call_next):
    """CORS guard tambahan untuk custom domain.

    Ini sengaja dibuat eksplisit karena beberapa reverse proxy kadang bermasalah
    pada preflight/browser cache. Header ini tidak mengubah fitur bot; hanya
    memastikan request dari domain website yang diizinkan selalu dapat header CORS.
    """
    origin = request.headers.get("origin")
    if request.method == "OPTIONS":
        response = Response(status_code=204)
    else:
        response = await call_next(request)

    if origin and normalize_origin(origin) in PUBLIC_API_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Methods"] = "GET,POST,PUT,PATCH,DELETE,OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Authorization,Content-Type,Accept,Origin,X-Requested-With"
        response.headers["Access-Control-Max-Age"] = "86400"
        response.headers["Vary"] = "Origin"

    # Header aman untuk menghindari cache login/dashboard lama di browser.
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response

bot_runners: Dict[str, Dict[str, Any]] = {}
runner_lock = asyncio.Lock()
CODE_ALPHABET = string.ascii_letters + string.digits
BOT_DOC_CACHE_TTL = int(os.getenv("BOT_DOC_CACHE_TTL", "60") or "60")
# Mode ini meniru bot lama yang terasa sangat cepat:
# saat /start KODE dan ada channel wajib, bot langsung kirim layar join
# tanpa get_chat_member dulu. Cek join dilakukan saat tombol Saya Sudah Join diklik.
FAST_JOIN_PROMPT = os.getenv("FAST_JOIN_PROMPT", "true").lower() in {"1", "true", "yes", "on"}
SMART_FAST_JOIN_CHECK = os.getenv("SMART_FAST_JOIN_CHECK", "true").lower() in {"1", "true", "yes", "on"}
JOIN_CHECK_TIMEOUT = float(os.getenv("JOIN_CHECK_TIMEOUT", "3.0"))
JOIN_VERIFY_CACHE_TTL = int(os.getenv("JOIN_VERIFY_CACHE_TTL", "1800") or "1800")
# Cache join permanen di MongoDB agar /start berikutnya jauh lebih cepat.
# Jika true: user yang sudah pernah lolos join disimpan permanen per bot + signature channel wajib.
# Kalau daftar force-sub berubah, signature berubah sehingga user otomatis diminta validasi ulang.
PERMANENT_JOIN_CACHE = os.getenv("PERMANENT_JOIN_CACHE", "true").lower() in {"1", "true", "yes", "on"}
# 0 = paling cepat: jangan recheck Telegram selama signature force-sub belum berubah.
# Jika ingin tetap recheck berkala, isi detik, contoh 86400 untuk 1 hari.
JOIN_RECHECK_INTERVAL = int(os.getenv("JOIN_RECHECK_INTERVAL", "0") or "0")
ITEM_CACHE_TTL = int(os.getenv("ITEM_CACHE_TTL", "300") or "300")

# Default performa. ENV hanya menjadi fallback awal; tiap bot bisa override dari website.
DEFAULT_PERFORMANCE_SETTINGS = {
    "fast_join_prompt": FAST_JOIN_PROMPT,
    "smart_fast_join_check": SMART_FAST_JOIN_CHECK,
    "permanent_join_cache": PERMANENT_JOIN_CACHE,
    "join_recheck_interval": JOIN_RECHECK_INTERVAL,
    "join_verify_cache_ttl": JOIN_VERIFY_CACHE_TTL,
    "item_cache_ttl": ITEM_CACHE_TTL,
    "bot_doc_cache_ttl": BOT_DOC_CACHE_TTL,
    "join_check_timeout": JOIN_CHECK_TIMEOUT,
    "disable_link_preview": True,
    "generate_fast_mode": True,
    "instant_link_response": True,
    "skip_storage_validation_each_upload": True,
    "cache_bot_username": True,
    "get_links_command": True,
}

# Jika aktif, owner/admin tidak bisa generate link sebelum Channel Database valid.
# Ini mencegah link dibuat tetapi media tidak tersimpan ke database channel.
REQUIRE_STORAGE_FOR_GENERATE = os.getenv("REQUIRE_STORAGE_FOR_GENERATE", "true").lower() in {"1", "true", "yes", "on"}
CHECK_STORAGE_MEMBER_BEFORE_GENERATE = os.getenv("CHECK_STORAGE_MEMBER_BEFORE_GENERATE", "true").lower() in {"1", "true", "yes", "on"}
# Mode super cepat untuk generate link: balas link dulu, copy ke Channel Database dilakukan background.
# Ini meniru bot lama yang langsung memberikan link setelah owner upload.
INSTANT_LINK_RESPONSE = os.getenv("INSTANT_LINK_RESPONSE", "true").lower() in {"1", "true", "yes", "on"}
# Channel Database direct mode:
# media yang dikirim langsung ke channel storage didaftarkan sebagai antrean link baru.
# Catatan: field internal MongoDB masih memakai nama claim agar kompatibel dengan data v53/v54.
# Saat /get, hanya bot pertama yang mengambil pool tersebut yang akan membuat link.
# Ini mencegah 1 post channel masuk ke 10 bot sekaligus.
DIRECT_CHANNEL_IMPORT = os.getenv("DIRECT_CHANNEL_IMPORT", "true").lower() in {"1", "true", "yes", "on"}
# Command /get mengirim satu file .txt berisi semua link FSub untuk bot tersebut.
GET_LINKS_COMMAND = os.getenv("GET_LINKS_COMMAND", "true").lower() in {"1", "true", "yes", "on"}
DIRECT_CHANNEL_CLAIM_BATCH_LIMIT = int(os.getenv("DIRECT_CHANNEL_CLAIM_BATCH_LIMIT", "1000") or "1000")
# Jika aktif, link yang sudah dikirim lewat /get akan ditandai exported.
# /get berikutnya hanya mengirim link baru, jadi count kembali 0 sampai ada media baru.
GET_RESET_AFTER_SEND = os.getenv("GET_RESET_AFTER_SEND", "true").lower() in {"1", "true", "yes", "on"}
STORAGE_IGNORE_TTL = int(os.getenv("STORAGE_IGNORE_TTL", "300") or "300")
# Broadcast owner/admin konten ke semua user yang pernah interaksi dengan bot.
BCAST_COMMAND = os.getenv("BCAST_COMMAND", "true").lower() in {"1", "true", "yes", "on"}
BCAST_DELAY_SECONDS = float(os.getenv("BCAST_DELAY_SECONDS", "0.04") or "0.04")
BCAST_BATCH_LIMIT = int(os.getenv("BCAST_BATCH_LIMIT", "0") or "0")  # 0 = semua user
BCAST_PROGRESS_EVERY = int(os.getenv("BCAST_PROGRESS_EVERY", "25") or "25")
BCAST_PROGRESS_MIN_SECONDS = float(os.getenv("BCAST_PROGRESS_MIN_SECONDS", "3") or "3")
# Caption custom untuk media tanpa caption. Template bisa berisi baris button: Label | https://url
CUSTOM_MEDIA_CAPTION = os.getenv("CUSTOM_MEDIA_CAPTION", "true").lower() in {"1", "true", "yes", "on"}
CUSTOM_MEDIA_CAPTION_OVERRIDE = os.getenv("CUSTOM_MEDIA_CAPTION_OVERRIDE", "false").lower() in {"1", "true", "yes", "on"}

# Auto Content Generator
# Fitur otomatis: ambil media dari Channel Sumber → buat link FSub → post ke Channel Distribusi.
AUTO_CONTENT_ENABLED = os.getenv("AUTO_CONTENT_ENABLED", "true").lower() in {"1", "true", "yes", "on"}
AUTO_CONTENT_HOUR = int(os.getenv("AUTO_CONTENT_HOUR", "6") or "6")
AUTO_CONTENT_MINUTE = int(os.getenv("AUTO_CONTENT_MINUTE", "0") or "0")
AUTO_CONTENT_BATCH_LIMIT = int(os.getenv("AUTO_CONTENT_BATCH_LIMIT", "50") or "50")
AUTO_CONTENT_DELAY = float(os.getenv("AUTO_CONTENT_DELAY", "1.0") or "1.0")
DEFAULT_AUTO_CONTENT_CAPTION = (
    "{title}\n\n"
    "👉 {link}\n\n"
    "{footer}"
)
DEFAULT_AUTO_CONTENT_FOOTER = ""
DEFAULT_AUTO_CONTENT_TITLE = "🔗 Konten Baru"

# =========================
# AUTO CLEAR CHANNEL POSTS
# =========================
# Fitur auto-delete postingan di channel yang mengandung keyword tertentu (misal "casino").
# Bot harus admin dengan izin Delete Messages di channel target.
# SEMUA KONFIGURASI dilakukan dari WEBSITE (MongoDB) — tidak perlu set ENV apapun.
# ENV di bawah hanya fallback opsional jika ingin hardcode dari server.
AUTO_CLEAR_ENABLED = os.getenv("AUTO_CLEAR_ENABLED", "true").lower() in {"1", "true", "yes", "on"}
AUTO_CLEAR_CHANNEL_IDS = [x.strip() for x in os.getenv("AUTO_CLEAR_CHANNEL_IDS", "").split(",") if x.strip()]
AUTO_CLEAR_KEYWORDS = [x.strip().lower() for x in os.getenv("AUTO_CLEAR_KEYWORDS", "").split(",") if x.strip()]
AUTO_CLEAR_HOUR = int(os.getenv("AUTO_CLEAR_HOUR", "0") or "0")  # Jam clear WIB (default 00:00)
AUTO_CLEAR_MINUTE = int(os.getenv("AUTO_CLEAR_MINUTE", "0") or "0")
AUTO_CLEAR_DELETE_DELAY = float(os.getenv("AUTO_CLEAR_DELETE_DELAY", "0.5") or "0.5")  # Delay antar delete agar tidak flood
# Default keywords gambling jika user belum set custom keywords dari website
DEFAULT_CLEAR_KEYWORDS = ["casino", "mega888", "918kiss", "pragmatic", "slot", "cuci", "deposit"]

# Setting runtime global dari website. ENV tetap menjadi fallback awal saat deploy baru,
# tetapi nilai operasional bisa diubah dari tab Global tanpa edit EasyPanel/VPS.
PERFORMANCE_SETTING_KEYS = {
    "fast_join_prompt",
    "smart_fast_join_check",
    "permanent_join_cache",
    "join_recheck_on_delivery",
    "join_recheck_interval",
    "join_verify_cache_ttl",
    "item_cache_ttl",
    "bot_doc_cache_ttl",
    "join_check_timeout",
    "disable_link_preview",
    "generate_fast_mode",
    "instant_link_response",
    "skip_storage_validation_each_upload",
    "cache_bot_username",
    "get_links_command",
}

DEFAULT_GLOBAL_RUNTIME_SETTINGS = {
    "log_only_errors": LOG_LEVEL in {"WARNING", "ERROR", "CRITICAL"},
    "webhook_drop_pending_updates": WEBHOOK_DROP_PENDING_UPDATES,
    "require_storage_for_generate": REQUIRE_STORAGE_FOR_GENERATE,
    "check_storage_member_before_generate": CHECK_STORAGE_MEMBER_BEFORE_GENERATE,
    "direct_channel_import": DIRECT_CHANNEL_IMPORT,
    "get_links_command": GET_LINKS_COMMAND,
    "get_reset_after_send": GET_RESET_AFTER_SEND,
    "direct_channel_claim_batch_limit": DIRECT_CHANNEL_CLAIM_BATCH_LIMIT,
    "storage_ignore_ttl": STORAGE_IGNORE_TTL,
    "custom_media_caption": CUSTOM_MEDIA_CAPTION,
    "custom_media_caption_override": CUSTOM_MEDIA_CAPTION_OVERRIDE,
    "bcast_command": BCAST_COMMAND,
    "bcast_delay_seconds": BCAST_DELAY_SECONDS,
    "bcast_batch_limit": BCAST_BATCH_LIMIT,
    "bcast_progress_every": BCAST_PROGRESS_EVERY,
    "bcast_progress_min_seconds": BCAST_PROGRESS_MIN_SECONDS,
    "fast_join_prompt": FAST_JOIN_PROMPT,
    "smart_fast_join_check": SMART_FAST_JOIN_CHECK,
    "permanent_join_cache": PERMANENT_JOIN_CACHE,
    "join_recheck_on_delivery": False,
    "join_recheck_interval": JOIN_RECHECK_INTERVAL,
    "join_verify_cache_ttl": JOIN_VERIFY_CACHE_TTL,
    "item_cache_ttl": ITEM_CACHE_TTL,
    "bot_doc_cache_ttl": BOT_DOC_CACHE_TTL,
    "join_check_timeout": JOIN_CHECK_TIMEOUT,
    "disable_link_preview": True,
    "generate_fast_mode": True,
    "instant_link_response": True,
    "skip_storage_validation_each_upload": True,
    "cache_bot_username": True,
    "auto_content_enabled": AUTO_CONTENT_ENABLED,
    "auto_content_hour": AUTO_CONTENT_HOUR,
    "auto_content_minute": AUTO_CONTENT_MINUTE,
    "auto_content_batch_limit": AUTO_CONTENT_BATCH_LIMIT,
    "auto_content_delay": AUTO_CONTENT_DELAY,
    "auto_clear_enabled": AUTO_CLEAR_ENABLED,
    "auto_clear_hour": AUTO_CLEAR_HOUR,
    "auto_clear_minute": AUTO_CLEAR_MINUTE,
}
GLOBAL_RUNTIME_SETTINGS: Dict[str, Any] = dict(DEFAULT_GLOBAL_RUNTIME_SETTINGS)
bot_doc_cache: Dict[str, Dict[str, Any]] = {}
item_cache: Dict[str, Dict[str, Any]] = {}
join_verify_cache: Dict[str, float] = {}
storage_post_ignore_cache: Dict[str, float] = {}
# Batas ukuran cache agar RAM tidak membengkak tanpa batas.
MAX_BOT_DOC_CACHE = int(os.getenv("MAX_BOT_DOC_CACHE", "200") or "200")
MAX_ITEM_CACHE = int(os.getenv("MAX_ITEM_CACHE", "5000") or "5000")
MAX_JOIN_VERIFY_CACHE = int(os.getenv("MAX_JOIN_VERIFY_CACHE", "10000") or "10000")
MAX_STORAGE_POST_IGNORE_CACHE = int(os.getenv("MAX_STORAGE_POST_IGNORE_CACHE", "2000") or "2000")


def _evict_cache(cache: Dict[str, Any], max_size: int) -> None:
    """Hapus entry terlama jika cache melebihi batas. Sederhana: buang 20% tertua."""
    if len(cache) <= max_size:
        return
    to_remove = len(cache) - int(max_size * 0.8)
    if to_remove <= 0:
        return
    keys = list(cache.keys())[:to_remove]
    for key in keys:
        cache.pop(key, None)


active_operation_locks: set[str] = set()
operation_lock = asyncio.Lock()

CUSTOM_TEXT_KEYS = {
    "start_message",
    "help_message",
    "not_allowed_message",
    "join_required_message",
    "invalid_code_message",
    "link_created_message",
    "external_link_blocked_message",
    "storage_not_set_message",
    "storage_inaccessible_message",
    "storage_not_member_message",
    "storage_permission_message",
    "get_empty_message",
    "bcast_no_targets_message",
}

DEFAULT_CUSTOM_TEXTS = {
    "start_message": (
        "👋 <b>Selamat datang di {bot_name}</b>\n\n"
        "Bot ini digunakan untuk membuka konten dari link FSub yang sudah dibagikan.\n\n"
        "Cara pakai:\n"
        "1. Klik link FSub yang kamu dapatkan.\n"
        "2. Join channel wajib jika diminta.\n"
        "3. Tekan <b>Saya Sudah Join</b> untuk menerima konten.{join_note}\n\n"
        "⚠️ User biasa tidak bisa membuat link. Hanya owner/admin konten yang diberi izin."
    ),
    "help_message": (
        "ℹ️ <b>Bantuan FSub</b>\n\n"
        "Buka bot melalui link FSub yang kamu dapatkan.\n"
        "Kalau diminta join channel, join semua channel lalu tekan <b>Saya Sudah Join</b>.\n\n"
        "Kalau hanya mengetik /start tanpa link, konten tidak akan dikirim karena tidak ada akses konten."
    ),
    "not_allowed_message": (
        "❌ Kamu tidak memiliki izin untuk membuat link.\n\n"
        "Silakan gunakan link FSub yang sudah dibagikan. Jika belum punya link, hubungi admin."
    ),
    "join_required_message": "Kamu harus join channel wajib dulu, lalu tekan tombol <b>Saya Sudah Join</b>.",
    "invalid_code_message": "Kode tidak ditemukan atau sudah tidak valid.",
    "link_created_message": "✅ Link FSub berhasil dibuat:\n<code>{link}</code>",
    "external_link_blocked_message": (
        "Konten ditolak.\n\n"
        "Terdeteksi link/username bot Telegram luar.\n\n"
        "Detail:\n{blocked_detail}\n\n"
        "Hanya konten upload langsung atau link dari bot yang terdaftar di panel dengan chain bersih yang diperbolehkan."
    ),
    "storage_not_set_message": (
        "⚠️ <b>Channel Database belum diset.</b>\n\n"
        "Bot belum bisa membuat link FSub sebelum memiliki Channel Database.\n"
        "Silakan buka website panel → menu <b>Channel</b> → isi <b>Channel Database</b>, lalu klik <b>Validasi</b>."
    ),
    "storage_inaccessible_message": (
        "⚠️ <b>Channel Database belum bisa diakses.</b>\n\n"
        "Bot belum bisa membuat link FSub karena belum bisa membaca Channel Database.\n"
        "Pastikan bot sudah dimasukkan ke Channel Database sebagai admin, lalu validasi ulang di website.\n\n"
        "Detail: <code>{detail}</code>"
    ),
    "storage_not_member_message": (
        "⚠️ <b>Bot belum masuk Channel Database.</b>\n\n"
        "Bot belum bisa membuat link FSub. Masukkan bot ke Channel Database sebagai admin, beri izin Post Messages, lalu klik Validasi di website."
    ),
    "storage_permission_message": (
        "⚠️ <b>Izin Channel Database belum cukup.</b>\n\n"
        "Untuk membuat link FSub, bot harus menjadi admin Channel Database dan punya izin <b>Post Messages</b>.\n"
        "Perbaiki izin bot di channel, lalu klik Validasi di website."
    ),
    "get_empty_message": "Belum ada link baru. Kirim media ke Channel Database dulu, lalu coba /get lagi.",
    "bcast_no_targets_message": "Belum ada user yang pernah interaksi dengan bot ini.",
}

DEFAULT_MAINTENANCE_MESSAGE = (
    "⚠️ <b>Bot sedang maintenance.</b>\n\n"
    "Silakan coba lagi beberapa saat lagi."
)


class LoginRequest(BaseModel):
    password: str


class AddBotRequest(BaseModel):
    token: str = Field(..., min_length=20)
    owner_id: Optional[int] = None


class ChannelRequest(BaseModel):
    channel: str = Field(..., min_length=1)


class BotPerformanceSettings(BaseModel):
    # Semua setting ini bisa diatur dari website per bot, jadi ENV tidak perlu panjang.
    fast_join_prompt: Optional[bool] = None
    smart_fast_join_check: Optional[bool] = None
    permanent_join_cache: Optional[bool] = None
    join_recheck_interval: Optional[int] = None
    join_verify_cache_ttl: Optional[int] = None
    item_cache_ttl: Optional[int] = None
    bot_doc_cache_ttl: Optional[int] = None
    join_check_timeout: Optional[float] = None
    disable_link_preview: Optional[bool] = None
    generate_fast_mode: Optional[bool] = None
    instant_link_response: Optional[bool] = None
    skip_storage_validation_each_upload: Optional[bool] = None
    cache_bot_username: Optional[bool] = None
    get_links_command: Optional[bool] = None


class BotSettingRequest(BaseModel):
    protect_content: Optional[bool] = None
    anti_external_telegram_links: Optional[bool] = None
    label: Optional[str] = None  # Label/tag bot, misal "Indonesia", "Malaysia"
    # Legacy: admin konten lama tetap dianggap punya semua izin jika role baru kosong.
    content_admin_ids: Optional[List[int]] = None
    # Role admin lebih rapi. Owner selalu punya semua izin.
    upload_admin_ids: Optional[List[int]] = None
    get_admin_ids: Optional[List[int]] = None
    broadcast_admin_ids: Optional[List[int]] = None
    custom_texts: Optional[Dict[str, str]] = None
    media_caption_template: Optional[str] = None
    maintenance_mode: Optional[bool] = None
    maintenance_message: Optional[str] = None
    performance_settings: Optional[BotPerformanceSettings] = None


class GlobalRuntimeSettingsRequest(BaseModel):
    settings: Dict[str, Any] = Field(default_factory=dict)
    apply_to_existing_bots: bool = True


class DefaultOwnerRequest(BaseModel):
    default_owner_id: int
    apply_to_existing_bots: bool = False


class BotSettingsTransferOptions(BaseModel):
    copy_channels: bool = True
    copy_templates: bool = True
    copy_protection: bool = True
    copy_admin_roles: bool = True
    copy_caption: bool = True
    copy_auto_content: bool = True


class BotCloneSettingsRequest(BotSettingsTransferOptions):
    source_bot_id: str


class BotImportSettingsRequest(BotSettingsTransferOptions):
    backup: Dict[str, Any]


class TemplatePresetRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    settings: Dict[str, Any] = Field(default_factory=dict)


class AutoContentConfig(BaseModel):
    source_channel: str = Field(..., min_length=1)
    distribution_channel: str = Field(..., min_length=1)
    batch_limit: Optional[int] = None
    schedule_hour: Optional[int] = None
    schedule_minute: Optional[int] = None
    caption_template: Optional[str] = None
    footer_text: Optional[str] = None
    enabled: bool = True


class AutoContentTriggerRequest(BaseModel):
    batch_limit: Optional[int] = None


class ContentPlanRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    bot_chain: List[str] = Field(..., min_items=1)  # list bot_object_id, urutan: dalam→luar
    source_channel: str = Field(..., min_length=1)
    distribution_channel: str = Field(..., min_length=1)
    batch_limit: Optional[int] = None
    schedule_hour: Optional[int] = None
    schedule_minute: Optional[int] = None
    # Multi-schedule: list jadwal posting per hari. Format: [{"hour": 6, "minute": 0, "batch": 1}, ...]
    # Kalau diisi, override schedule_hour/schedule_minute/batch_limit tunggal.
    schedules: Optional[List[Dict[str, Any]]] = None
    caption_template: Optional[str] = None
    footer_text: Optional[str] = None
    recycle_thumbnails: Optional[bool] = None  # Kalau True, thumbnail yang habis akan dipakai ulang dari awal
    buttons: Optional[List[Dict[str, str]]] = None  # Colored buttons: [{"text": "Label", "url": "https://...", "style": "success"}]
    use_rich_message: Optional[bool] = None  # Kalau True, post distribusi pakai sendRichMessage (support colored buttons)
    rich_message_template: Optional[str] = None  # HTML template untuk Rich Message body
    # Multi-channel distribusi: setiap channel bisa punya caption/buttons sendiri
    # Format: [{"chat_id": "-100xxx", "rich_message_template": "...", "buttons": [...]}]
    distribution_channels: Optional[List[Dict[str, Any]]] = None
    # Mirror channels: copy konten yang sama ke channel lain dengan caption berbeda
    # Format: [{"chat_id": "-100xxx", "caption_template": "...", "buttons": [...], "use_rich_message": true, "rich_message_template": "..."}]
    mirror_channels: Optional[List[Dict[str, Any]]] = None
    enabled: bool = True


class ContentPlanTriggerRequest(BaseModel):
    batch_limit: Optional[int] = None


class ThumbnailCaptionUploadRequest(BaseModel):
    plan_id: str = Field(..., min_length=1)
    caption: str = Field(..., min_length=1)
    # file_id akan diisi setelah upload foto ke bot


class ThumbnailCaptionBulkRequest(BaseModel):
    plan_id: str = Field(..., min_length=1)
    items: List[Dict[str, str]] = Field(...)  # [{"caption": "...", "file_id": "..."}]


class AssistantSendCodeRequest(BaseModel):
    phone: str = Field(..., min_length=5)


class AssistantVerifyCodeRequest(BaseModel):
    phone: str = Field(..., min_length=5)
    code: str = Field(..., min_length=3)
    password: Optional[str] = None
    phone_code_hash: Optional[str] = None


class AssistantCheckBarterRequest(BaseModel):
    text: str = Field(..., min_length=10)
    only_passed_slots: bool = True


class BotGroupRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)
    # Template setting yang otomatis diterapkan ke bot baru di group ini
    default_settings: Optional[Dict[str, Any]] = None  # protect_content, anti_external_telegram_links, custom_texts, media_caption_template, dll
    default_channels: Optional[Dict[str, Any]] = None  # storage_channel, required_channels
    default_auto_content: Optional[Dict[str, Any]] = None  # auto_content config template


class BotGroupAddBotRequest(BaseModel):
    token: str = Field(..., min_length=20)


async def require_db():
    if db is None:
        raise HTTPException(status_code=500, detail="MONGO_URI belum dikonfigurasi.")
    return db


async def require_admin(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")
    token = auth.removeprefix("Bearer ").strip()
    if token != ADMIN_SESSION_TOKEN:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session tidak valid")
    return True


def get_group_id_from_request(request: Request) -> Optional[str]:
    """Extract group_id (toko aktif) dari request.

    Cek header x-group-id, lalu query param group_id. Return None kalau tidak ada (mode 'Semua').
    Pattern ini mengikuti pola x-store-id dari project multi-toko.
    """
    group_id = request.headers.get("x-group-id", "").strip()
    if not group_id:
        group_id = request.query_params.get("group_id", "").strip()
    return group_id if group_id else None


async def get_app_settings() -> Dict[str, Any]:
    settings = await db.settings.find_one({"_id": "global"}) or {"_id": "global"}
    if not settings.get("default_owner_id") and DEFAULT_OWNER_ID > 0:
        settings["default_owner_id"] = DEFAULT_OWNER_ID
    return settings


async def get_default_owner_id() -> Optional[int]:
    settings = await get_app_settings()
    value = settings.get("default_owner_id")
    try:
        value_int = int(value)
    except Exception:
        return None
    return value_int if value_int > 0 else None


def clean_telegram_id(value: Any) -> Optional[int]:
    try:
        value_int = int(str(value).strip())
    except Exception:
        return None
    return value_int if value_int > 0 else None


def mask_owner_id(value: Any) -> str:
    try:
        text = str(int(value))
    except Exception:
        return "-"
    if len(text) <= 4:
        return text
    return f"••••{text[-4:]}"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_app_tz() -> datetime:
    try:
        return datetime.now(ZoneInfo(APP_TIMEZONE))
    except Exception:
        return datetime.now(ZoneInfo("Asia/Jakarta"))


def app_timezone_label() -> str:
    if APP_TIMEZONE == "Asia/Jakarta":
        return "WIB"
    return APP_TIMEZONE


def backup_serialize(value: Any) -> Any:
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list):
        return [backup_serialize(item) for item in value]
    if isinstance(value, dict):
        return {str(key): backup_serialize(item) for key, item in value.items()}
    return value


def serialize_doc(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not doc:
        return None
    out = backup_serialize(dict(doc))
    if "_id" in out:
        out["id"] = str(out.pop("_id"))
    out.pop("token_hash", None)
    # token sengaja tidak dikirim ke frontend dashboard
    out.pop("token", None)
    return out


BOT_TRANSFER_FIELDS = {
    "channels": ["storage_channel", "required_channels"],
    "templates": ["custom_texts"],
    "protection": ["protect_content", "anti_external_telegram_links", "maintenance_mode", "maintenance_message", "performance_settings"],
    "admin_roles": ["content_admin_ids", "upload_admin_ids", "get_admin_ids", "broadcast_admin_ids"],
    "caption": ["media_caption_template"],
    "auto_content": ["auto_content"],
}


def bot_transfer_field_names(options: Optional[BotSettingsTransferOptions] = None) -> List[str]:
    enabled = {
        "channels": True if options is None else bool(options.copy_channels),
        "templates": True if options is None else bool(options.copy_templates),
        "protection": True if options is None else bool(options.copy_protection),
        "admin_roles": True if options is None else bool(options.copy_admin_roles),
        "caption": True if options is None else bool(options.copy_caption),
        "auto_content": True if options is None else bool(options.copy_auto_content),
    }
    fields: List[str] = []
    for group, names in BOT_TRANSFER_FIELDS.items():
        if enabled.get(group):
            fields.extend(names)
    return fields


def exportable_bot_settings(bot_doc: Dict[str, Any], options: Optional[BotSettingsTransferOptions] = None) -> Dict[str, Any]:
    data: Dict[str, Any] = {}
    for field in bot_transfer_field_names(options):
        data[field] = backup_serialize(bot_doc.get(field))
    return data


def extract_import_settings(backup: Dict[str, Any]) -> Dict[str, Any]:
    # Format utama hasil endpoint export per bot. Tetap menerima object settings langsung agar mudah diedit manual.
    if isinstance(backup.get("settings"), dict):
        return dict(backup["settings"])
    return dict(backup)


def apply_log_runtime_level() -> None:
    """Terapkan mode log bersih dari setting website tanpa restart."""
    only_errors = bool(GLOBAL_RUNTIME_SETTINGS.get("log_only_errors", DEFAULT_GLOBAL_RUNTIME_SETTINGS["log_only_errors"]))
    level = logging.ERROR if only_errors else LOG_LEVEL_VALUE
    logging.getLogger().setLevel(level)
    logger.setLevel(level)
    logging.getLogger("aiogram.event").setLevel(logging.ERROR if only_errors else logging.WARNING)
    logging.getLogger("aiogram.dispatcher").setLevel(logging.ERROR if only_errors else logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.ERROR)
    logging.getLogger("uvicorn.error").setLevel(logging.ERROR if only_errors else LOG_LEVEL_VALUE)


def clean_global_runtime_settings(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    raw = raw or {}
    clean: Dict[str, Any] = {}
    bool_keys = {
        "log_only_errors",
        "webhook_drop_pending_updates",
        "require_storage_for_generate",
        "check_storage_member_before_generate",
        "direct_channel_import",
        "get_links_command",
        "get_reset_after_send",
        "custom_media_caption",
        "custom_media_caption_override",
        "bcast_command",
        "fast_join_prompt",
        "smart_fast_join_check",
        "permanent_join_cache",
        "join_recheck_on_delivery",
        "disable_link_preview",
        "generate_fast_mode",
        "instant_link_response",
        "skip_storage_validation_each_upload",
        "cache_bot_username",
        "auto_content_enabled",
    }
    for key in bool_keys:
        if key in raw:
            clean[key] = bool(raw.get(key))

    int_limits = {
        "direct_channel_claim_batch_limit": (1, 10000),
        "storage_ignore_ttl": (0, 86400),
        "bcast_batch_limit": (0, 1000000),
        "bcast_progress_every": (0, 10000),
        "join_recheck_interval": (0, 2592000),
        "join_verify_cache_ttl": (0, 2592000),
        "item_cache_ttl": (5, 86400),
        "bot_doc_cache_ttl": (5, 3600),
        "auto_content_hour": (0, 23),
        "auto_content_minute": (0, 59),
        "auto_content_batch_limit": (1, 500),
    }
    for key, (min_value, max_value) in int_limits.items():
        if key not in raw:
            continue
        try:
            value = int(raw.get(key))
        except Exception:
            continue
        clean[key] = max(min_value, min(max_value, value))

    float_limits = {
        "bcast_delay_seconds": (0.0, 10.0),
        "bcast_progress_min_seconds": (0.0, 60.0),
        "join_check_timeout": (0.5, 10.0),
        "auto_content_delay": (0.1, 30.0),
    }
    for key, (min_value, max_value) in float_limits.items():
        if key not in raw:
            continue
        try:
            value = float(raw.get(key))
        except Exception:
            continue
        clean[key] = max(min_value, min(max_value, value))
    return clean


def get_global_runtime_settings() -> Dict[str, Any]:
    settings = dict(DEFAULT_GLOBAL_RUNTIME_SETTINGS)
    settings.update(clean_global_runtime_settings(GLOBAL_RUNTIME_SETTINGS))
    return settings


def runtime_setting(key: str, default: Any = None) -> Any:
    settings = get_global_runtime_settings()
    if default is None:
        default = DEFAULT_GLOBAL_RUNTIME_SETTINGS.get(key)
    return settings.get(key, default)


def runtime_bool(key: str) -> bool:
    return bool(runtime_setting(key))


def runtime_int(key: str) -> int:
    try:
        return int(runtime_setting(key))
    except Exception:
        return int(DEFAULT_GLOBAL_RUNTIME_SETTINGS.get(key) or 0)


def runtime_float(key: str) -> float:
    try:
        return float(runtime_setting(key))
    except Exception:
        return float(DEFAULT_GLOBAL_RUNTIME_SETTINGS.get(key) or 0.0)


def get_effective_performance_defaults() -> Dict[str, Any]:
    settings = get_global_runtime_settings()
    perf = dict(DEFAULT_PERFORMANCE_SETTINGS)
    for key in PERFORMANCE_SETTING_KEYS:
        if key in settings:
            perf[key] = settings[key]
    return clean_performance_settings(perf)


async def load_global_runtime_settings() -> Dict[str, Any]:
    if db is None:
        return get_global_runtime_settings()
    doc = await db.settings.find_one({"_id": "global"}) or {}
    saved = doc.get("runtime_settings") if isinstance(doc.get("runtime_settings"), dict) else {}
    GLOBAL_RUNTIME_SETTINGS.clear()
    GLOBAL_RUNTIME_SETTINGS.update(DEFAULT_GLOBAL_RUNTIME_SETTINGS)
    GLOBAL_RUNTIME_SETTINGS.update(clean_global_runtime_settings(saved))
    apply_log_runtime_level()
    return get_global_runtime_settings()


def clean_performance_settings(raw_settings: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Bersihkan setting performa bot dari website.

    Nilai disimpan per bot agar tidak perlu mengubah ENV di EasyPanel.
    """
    raw = raw_settings or {}
    clean: Dict[str, Any] = {}

    for key in [
        "fast_join_prompt",
        "smart_fast_join_check",
        "permanent_join_cache",
        "disable_link_preview",
        "generate_fast_mode",
        "instant_link_response",
        "skip_storage_validation_each_upload",
        "cache_bot_username",
        "get_links_command",
    ]:
        if key in raw:
            clean[key] = bool(raw.get(key))

    int_limits = {
        "join_recheck_interval": (0, 30 * 24 * 60 * 60),
        "join_verify_cache_ttl": (0, 30 * 24 * 60 * 60),
        "item_cache_ttl": (5, 24 * 60 * 60),
        "bot_doc_cache_ttl": (5, 60 * 60),
    }
    for key, (min_value, max_value) in int_limits.items():
        if key not in raw:
            continue
        try:
            value = int(raw.get(key))
        except Exception:
            continue
        clean[key] = max(min_value, min(max_value, value))

    if "join_check_timeout" in raw:
        try:
            value = float(raw.get("join_check_timeout"))
            clean["join_check_timeout"] = max(0.5, min(10.0, value))
        except Exception:
            pass

    return clean


def get_bot_performance_settings(bot_doc: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    # Global dari tab website menjadi default semua bot.
    # performance_settings per bot tetap bisa override jika bot itu pernah disimpan manual.
    perf = get_effective_performance_defaults()
    if bot_doc:
        saved = bot_doc.get("performance_settings") or {}
        if isinstance(saved, dict):
            perf.update(clean_performance_settings(saved))
    return perf


def clean_bot_settings_for_apply(raw_settings: Dict[str, Any], options: BotSettingsTransferOptions) -> Dict[str, Any]:
    allowed = set(bot_transfer_field_names(options))
    clean: Dict[str, Any] = {}
    for field in allowed:
        if field not in raw_settings:
            continue
        value = raw_settings.get(field)
        if field in {"content_admin_ids", "upload_admin_ids", "get_admin_ids", "broadcast_admin_ids"}:
            ids: List[int] = []
            seen = set()
            for raw_id in value or []:
                cleaned = clean_telegram_id(raw_id)
                if cleaned and cleaned not in seen:
                    ids.append(cleaned)
                    seen.add(cleaned)
            clean[field] = ids
        elif field == "required_channels":
            clean[field] = value if isinstance(value, list) else []
        elif field == "storage_channel":
            clean[field] = value if isinstance(value, dict) else None
        elif field == "custom_texts":
            texts: Dict[str, str] = {}
            if isinstance(value, dict):
                for key, text_value in value.items():
                    if key in CUSTOM_TEXT_KEYS:
                        text = str(text_value or "").strip()
                        if len(text) > 3000:
                            text = text[:3000]
                        if text:
                            texts[key] = text
            clean[field] = texts
        elif field == "performance_settings":
            clean[field] = clean_performance_settings(value if isinstance(value, dict) else {})
        elif field == "media_caption_template":
            caption = str(value or "").strip()
            clean[field] = caption[:3000]
        elif field == "maintenance_message":
            msg = str(value or "").strip()
            clean[field] = msg[:3000]
        elif field in {"protect_content", "anti_external_telegram_links", "maintenance_mode"}:
            clean[field] = bool(value)
    return clean


TEMPLATE_PRESET_FIELDS = {"custom_texts", "media_caption_template", "maintenance_message"}


def clean_template_preset_settings(raw_settings: Dict[str, Any]) -> Dict[str, Any]:
    """Bersihkan data preset global. Preset hanya menyimpan template/caption/pesan maintenance."""
    clean: Dict[str, Any] = {}
    custom_texts: Dict[str, str] = {}
    raw_texts = raw_settings.get("custom_texts") or {}
    if isinstance(raw_texts, dict):
        for key, text_value in raw_texts.items():
            if key in CUSTOM_TEXT_KEYS:
                text = str(text_value or "").strip()
                if len(text) > 3000:
                    text = text[:3000]
                if text:
                    custom_texts[key] = text
    clean["custom_texts"] = custom_texts

    caption = str(raw_settings.get("media_caption_template") or "").strip()
    clean["media_caption_template"] = caption[:3000]

    maintenance = str(raw_settings.get("maintenance_message") or "").strip()
    if maintenance:
        clean["maintenance_message"] = maintenance[:3000]
    return clean


def serialize_template_preset(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not doc:
        return None
    out = backup_serialize(dict(doc))
    if "_id" in out:
        out["id"] = str(out.pop("_id"))
    return out


async def apply_bot_settings_transfer(target_bot_id: str, raw_settings: Dict[str, Any], options: BotSettingsTransferOptions) -> Dict[str, Any]:
    target_bot = await get_bot_doc_by_oid(target_bot_id)
    updates = clean_bot_settings_for_apply(raw_settings, options)
    if not updates:
        raise HTTPException(status_code=400, detail="Tidak ada setting yang bisa diterapkan.")
    updates["updated_at"] = now_utc()
    await db.bots.update_one({"_id": target_bot["_id"]}, {"$set": updates})
    invalidate_bot_cache(target_bot["_id"])
    saved = await db.bots.find_one({"_id": target_bot["_id"]})
    return {
        "message": f"Setting diterapkan ke @{saved.get('username') or saved.get('first_name') or 'bot'}.",
        "updated_fields": sorted([k for k in updates.keys() if k != "updated_at"]),
        "bot": serialize_doc(saved),
    }


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def safe_storage_channel(bot_doc: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize storage_channel: pastikan selalu return dict, bukan string."""
    value = bot_doc.get("storage_channel")
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return {}
        try:
            chat_id = int(value)
            return {"chat_id": chat_id, "input": value, "title": "", "ok": False}
        except ValueError:
            return {"input": value, "title": value.lstrip("@"), "ok": False}
    return {}


async def send_rich_message(bot_token: str, chat_id, html: str, buttons: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
    """Kirim Rich Message ke channel via Bot API sendRichMessage.

    Support colored buttons: style bisa "success" (hijau), "danger" (merah), "primary" (biru).
    Fallback ke send_message biasa kalau sendRichMessage gagal.
    """
    import urllib.request
    import urllib.error

    url = f"https://api.telegram.org/bot{bot_token}/sendRichMessage"
    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "rich_message": {"html": html},
    }

    if buttons:
        rows = []
        for i in range(0, len(buttons), 2):
            row = []
            for btn in buttons[i:i + 2]:
                btn_obj: Dict[str, str] = {"text": str(btn.get("text", "")), "url": str(btn.get("url", ""))}
                if btn.get("style"):
                    btn_obj["style"] = str(btn["style"])
                row.append(btn_obj)
            rows.append(row)
        payload["reply_markup"] = {"inline_keyboard": rows}

    import json as _json
    data = _json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})

    loop = asyncio.get_event_loop()
    try:
        resp = await loop.run_in_executor(None, lambda: urllib.request.urlopen(req, timeout=30))
        body = resp.read().decode("utf-8")
        return _json.loads(body)
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8") if e.fp else ""
        logger.warning("sendRichMessage error %s: %s", e.code, error_body[:200])
        return {"ok": False, "error_code": e.code, "description": error_body}
    except Exception as e:
        logger.warning("sendRichMessage exception: %s", e)
        return {"ok": False, "description": str(e)}


async def download_telegram_file_to_local(bot_token: str, file_id: str) -> Optional[str]:
    """Download file dari Telegram via file_id, simpan ke /uploads/thumbnails/.

    Return: path relatif yang bisa diakses via URL publik (misal 'thumbnails/abc123.jpg').
    Return None kalau gagal.
    """
    import urllib.request
    import urllib.error
    import json as _json

    # Step 1: getFile untuk dapat file_path
    url = f"https://api.telegram.org/bot{bot_token}/getFile"
    payload = _json.dumps({"file_id": file_id}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})

    loop = asyncio.get_event_loop()
    try:
        resp = await loop.run_in_executor(None, lambda: urllib.request.urlopen(req, timeout=15))
        result = _json.loads(resp.read().decode("utf-8"))
        if not result.get("ok"):
            return None
        file_path = result["result"]["file_path"]
    except Exception as e:
        logger.warning("getFile failed for %s: %s", file_id, e)
        return None

    # Step 2: Download file content
    download_url = f"https://api.telegram.org/file/bot{bot_token}/{file_path}"
    try:
        resp = await loop.run_in_executor(None, lambda: urllib.request.urlopen(download_url, timeout=30))
        file_data = resp.read()
    except Exception as e:
        logger.warning("Download telegram file failed: %s", e)
        return None

    # Step 3: Simpan lokal
    ext = os.path.splitext(file_path)[-1] or ".jpg"
    local_filename = f"{secrets.token_hex(12)}{ext}"
    local_path = os.path.join(THUMBNAILS_DIR, local_filename)
    with open(local_path, "wb") as f:
        f.write(file_data)

    return f"thumbnails/{local_filename}"


def normalize_channel_input(value: str) -> str:
    raw = value.strip()
    raw = raw.replace("https://", "").replace("http://", "")
    raw = raw.replace("telegram.me/", "t.me/")

    if raw.startswith("t.me/"):
        part = raw.split("t.me/", 1)[1].strip("/")
        if part.startswith("+") or part.startswith("joinchat/"):
            return value.strip()
        if "/" in part:
            part = part.split("/", 1)[0]
        return "@" + part.lstrip("@")

    if raw.startswith("@"): 
        return raw

    if re.fullmatch(r"-?\d+", raw):
        return raw

    return "@" + raw


def public_join_url(chat: Dict[str, Any]) -> Optional[str]:
    username = chat.get("username")
    if username:
        return f"https://t.me/{username}"
    invite_link = chat.get("invite_link")
    if invite_link:
        return invite_link
    return None


def chunk_buttons(buttons: List[InlineKeyboardButton], per_row: int = 2) -> List[List[InlineKeyboardButton]]:
    """Susun inline keyboard maksimal `per_row` tombol per baris."""
    rows: List[List[InlineKeyboardButton]] = []
    for i in range(0, len(buttons), per_row):
        rows.append(buttons[i:i + per_row])
    return rows


def join_button_target_name(ch: Dict[str, Any]) -> str:
    """Label tombol join berdasarkan tipe chat, bukan nama channel/group.

    Tujuan: kalau target wajib join adalah channel, tombol menjadi `Channel`;
    kalau target adalah group/supergroup, tombol menjadi `Group`.
    Data lama yang belum punya `chat_type` akan fallback ke `Channel` agar tetap aman.
    """
    chat_type = str(ch.get("chat_type") or ch.get("type") or "").lower()
    if "group" in chat_type:
        return "Group"
    if "channel" in chat_type:
        return "Channel"
    return "Channel"


def build_join_keyboard(channels: List[Dict[str, Any]], code: str) -> InlineKeyboardMarkup:
    """Keyboard wajib join. Tombol join disusun maksimal 2 tombol per baris."""
    join_buttons: List[InlineKeyboardButton] = []

    for index, ch in enumerate(channels, start=1):
        url = public_join_url(ch)
        if url:
            target_name = join_button_target_name(ch)
            join_buttons.append(InlineKeyboardButton(text=target_name, url=url))

    rows = chunk_buttons(join_buttons, per_row=2)
    rows.append([InlineKeyboardButton(text="Saya Sudah Join", callback_data=f"checkjoin:{code}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_start_menu_keyboard(bot_doc: Dict[str, Any]) -> Optional[InlineKeyboardMarkup]:
    """Keyboard publik untuk /start tanpa kode. Tombol join disusun maksimal 2 tombol per baris."""
    join_buttons: List[InlineKeyboardButton] = []

    for index, ch in enumerate(bot_doc.get("required_channels") or [], start=1):
        url = public_join_url(ch)
        if url:
            target_name = join_button_target_name(ch)
            join_buttons.append(InlineKeyboardButton(text=target_name, url=url))

    rows = chunk_buttons(join_buttons, per_row=2)
    rows.append([InlineKeyboardButton(text="ℹ️ Bantuan", callback_data="fsub_help")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_created_link_keyboard(link: str) -> InlineKeyboardMarkup:
    """Keyboard hasil generate link. Tombol copy memakai fitur CopyTextButton Telegram."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📋 Copy Link", copy_text=CopyTextButton(text=link))],
        ]
    )


def get_custom_text(bot_doc: Dict[str, Any], key: str) -> str:
    custom_texts = bot_doc.get("custom_texts") or {}
    value = str(custom_texts.get(key) or "").strip()
    return value or DEFAULT_CUSTOM_TEXTS.get(key, "")


def user_placeholder_values(user: Optional[Any]) -> Dict[str, str]:
    """Placeholder user untuk custom text. Semua value di-escape karena parse_mode HTML aktif."""
    if not user:
        return {
            "user_name": "User",
            "first_name": "User",
            "username": "",
            "mention": "User",
        }

    first_name = html.escape(str(getattr(user, "first_name", "") or "User"))
    last_name = html.escape(str(getattr(user, "last_name", "") or ""))
    full_name = (first_name + (" " + last_name if last_name else "")).strip() or "User"
    raw_username = str(getattr(user, "username", "") or "")
    username = "@" + html.escape(raw_username) if raw_username else ""
    user_id = getattr(user, "id", None)
    mention = f'<a href="tg://user?id={user_id}">{full_name}</a>' if user_id else full_name

    return {
        "user_name": full_name,
        "first_name": first_name,
        "username": username,
        "mention": mention,
    }


def render_custom_text(
    bot_doc: Dict[str, Any],
    key: str,
    extra: Optional[Dict[str, Any]] = None,
    user: Optional[Any] = None,
) -> str:
    title = html.escape(str(bot_doc.get("first_name") or bot_doc.get("username") or "FSub"))
    username = html.escape(str(bot_doc.get("username") or ""))
    required_count = len(bot_doc.get("required_channels") or [])
    join_note = ""
    if required_count:
        join_note = f"\n\n📢 Bot ini memiliki {required_count} channel wajib join. Tombol channel tersedia di bawah."

    values: Dict[str, Any] = {
        "bot_name": title,
        "bot_username": username,
        "required_count": required_count,
        "join_note": join_note,
    }
    values.update(user_placeholder_values(user))
    if extra:
        values.update(extra)

    text = get_custom_text(bot_doc, key)
    for placeholder, value in values.items():
        text = text.replace("{" + placeholder + "}", str(value))
    return text


def start_menu_text(bot_doc: Dict[str, Any], user: Optional[Any] = None) -> str:
    return render_custom_text(bot_doc, "start_message", user=user)


def build_custom_text_payload(
    bot_doc: Dict[str, Any],
    key: str,
    extra: Optional[Dict[str, Any]] = None,
    user: Optional[Any] = None,
) -> Dict[str, Any]:
    """Render custom text dan ambil baris button:/btn:/tombol: sebagai inline keyboard.

    Format di template website:
    Pesan di sini
    button: Judul | https://example.com

    Tombol disusun maksimal 2 per baris.
    """
    rendered = render_custom_text(bot_doc, key, extra=extra, user=user)
    payload = parse_bcast_text_and_buttons(rendered)
    text = payload.get("text") or rendered.strip()
    return {"text": text, "reply_markup": payload.get("reply_markup")}


async def answer_custom_text(
    message: Message,
    bot_doc: Dict[str, Any],
    key: str,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    payload = build_custom_text_payload(bot_doc, key, extra=extra, user=message.from_user)
    await message.answer(
        payload["text"],
        reply_markup=payload.get("reply_markup"),
        disable_web_page_preview=bool(get_bot_performance_settings(bot_doc).get("disable_link_preview", True)),
    )


async def answer_not_allowed(message: Message, bot_doc: Dict[str, Any]) -> None:
    await answer_custom_text(message, bot_doc, "not_allowed_message")

def get_file_info(message: Message) -> Dict[str, Optional[str]]:
    if message.document:
        return {"content_type": "document", "file_id": message.document.file_id}
    if message.video:
        return {"content_type": "video", "file_id": message.video.file_id}
    if message.photo:
        return {"content_type": "photo", "file_id": message.photo[-1].file_id}
    if message.audio:
        return {"content_type": "audio", "file_id": message.audio.file_id}
    if message.voice:
        return {"content_type": "voice", "file_id": message.voice.file_id}
    if message.animation:
        return {"content_type": "animation", "file_id": message.animation.file_id}
    if message.sticker:
        return {"content_type": "sticker", "file_id": message.sticker.file_id}
    if message.video_note:
        return {"content_type": "video_note", "file_id": message.video_note.file_id}
    if message.text:
        return {"content_type": "text", "file_id": None}
    return {"content_type": "unknown", "file_id": None}



def get_message_text_for_filter(message: Message) -> str:
    parts: List[str] = []
    if message.text:
        parts.append(message.text)
    if message.caption:
        parts.append(message.caption)
    return "\n".join(parts).strip()


def extract_telegram_usernames(text: str) -> List[str]:
    """Ambil kandidat username Telegram dari text/caption.

    Fokus utama filter ini adalah mencegah link bot luar seperti:
    - https://t.me/NamaBot?start=xxx
    - t.me/NamaBot
    - telegram.me/NamaBot
    - tg://resolve?domain=NamaBot
    - @NamaBot

    Channel biasa tidak diblok kecuali namanya berakhiran bot, agar tidak terlalu agresif.
    """
    if not text:
        return []

    found: List[str] = []

    patterns = [
        r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{5,32})",
        r"tg://resolve\?domain=([A-Za-z0-9_]{5,32})",
        r"@([A-Za-z0-9_]{5,32})",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.IGNORECASE):
            username = match.group(1).strip("_ ")
            if username:
                found.append(username.lower())

    # Deduplicate dengan urutan tetap
    out: List[str] = []
    seen = set()
    for item in found:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


_allowed_bot_usernames_cache: Dict[str, Any] = {"data": None, "time": 0.0}
_ALLOWED_USERNAMES_CACHE_TTL = 30  # detik


async def allowed_bot_usernames() -> set[str]:
    now = time.monotonic()
    if _allowed_bot_usernames_cache["data"] is not None and (now - _allowed_bot_usernames_cache["time"]) < _ALLOWED_USERNAMES_CACHE_TTL:
        return _allowed_bot_usernames_cache["data"]

    rows = await db.bots.find({"username": {"$exists": True, "$ne": None}}, {"username": 1}).to_list(length=None)
    allowed = set()
    for row in rows:
        username = str(row.get("username") or "").strip().lstrip("@").lower()
        if username:
            allowed.add(username)

    _allowed_bot_usernames_cache["data"] = allowed
    _allowed_bot_usernames_cache["time"] = now
    return allowed


def extract_telegram_start_links(text: str) -> List[Dict[str, str]]:
    """Ambil link start Telegram: t.me/Bot?start=KODE atau tg://resolve?domain=Bot&start=KODE."""
    if not text:
        return []

    found: List[Dict[str, str]] = []
    patterns = [
        r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{5,32})(?:\?start=|/start=)([A-Za-z0-9_-]{1,128})",
        r"tg://resolve\?domain=([A-Za-z0-9_]{5,32})[^\s]*[?&]start=([A-Za-z0-9_-]{1,128})",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.IGNORECASE):
            found.append({"username": match.group(1).lower(), "code": match.group(2)})

    out: List[Dict[str, str]] = []
    seen = set()
    for item in found:
        key = (item["username"], item["code"])
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def scan_text_for_telegram_bot_links(text: str, allowed: set[str]) -> List[str]:
    """Scan text/caption untuk link atau username bot luar yang terlihat langsung."""
    usernames = extract_telegram_usernames(text)
    blocked: List[str] = []
    for username in usernames:
        if username.endswith("bot") and username not in allowed:
            blocked.append("@" + username)
    return blocked


async def find_item_by_bot_username_and_code(username: str, code: str) -> Optional[Dict[str, Any]]:
    bot_doc = await db.bots.find_one({"username": {"$regex": f"^{re.escape(username)}$", "$options": "i"}})
    if not bot_doc:
        return None
    return await find_item_for_bot(code, bot_doc)


async def verify_internal_item_chain(
    username: str,
    code: str,
    allowed: set[str],
    depth: int = 0,
    visited: Optional[set[str]] = None,
) -> Dict[str, Any]:
    """Cek link internal sampai chain terdalam.

    Tujuannya mencegah skenario:
    Bot luar -> masuk Bot 1 -> link Bot 1 dipaste ke Bot 2.

    Kalau item internal lama pernah berisi link bot luar di text/caption, atau metadata
    origin_external sudah true, chain dianggap kotor dan harus ditolak.
    """
    if visited is None:
        visited = set()

    key = f"{username.lower()}:{code}"
    if key in visited:
        return {"ok": True, "chain": [], "warnings": [f"Loop internal dilewati: @{username} {code}"]}
    visited.add(key)

    if depth > 8:
        return {"ok": False, "reason": "Rantai link internal terlalu dalam, konten ditolak untuk keamanan."}

    if username.lower() not in allowed:
        return {"ok": False, "reason": f"Link berasal dari bot luar: @{username}"}

    item = await find_item_by_bot_username_and_code(username, code)
    if not item:
        return {"ok": False, "reason": f"Link @{username}?start={code} tidak bisa diverifikasi di database panel."}

    if bool(item.get("origin_external", False)):
        return {"ok": False, "reason": f"Konten @{username}?start={code} pernah berasal dari bot luar."}

    item_text = "\n".join([str(item.get("text") or ""), str(item.get("caption") or "")]).strip()
    direct_blocked = scan_text_for_telegram_bot_links(item_text, allowed)
    if direct_blocked:
        return {"ok": False, "reason": "Konten internal lama masih mengandung link bot luar: " + ", ".join(direct_blocked[:5])}

    chain = [{"username": username, "code": code}]
    for link in extract_telegram_start_links(item_text):
        child = await verify_internal_item_chain(link["username"], link["code"], allowed, depth + 1, visited)
        if not child.get("ok"):
            return child
        chain.extend(child.get("chain", []))

    # Metadata versi baru: kalau item mencatat source_refs, cek juga.
    for ref in item.get("source_refs", []) or []:
        ref_username = str(ref.get("username") or "").lower().lstrip("@")
        ref_code = str(ref.get("code") or "")
        if ref_username and ref_code:
            child = await verify_internal_item_chain(ref_username, ref_code, allowed, depth + 1, visited)
            if not child.get("ok"):
                return child
            chain.extend(child.get("chain", []))

    return {"ok": True, "chain": chain}


async def inspect_content_source_chain(message: Message) -> Dict[str, Any]:
    """Validasi konten owner/admin sebelum disimpan.

    Return:
    - ok False + blocked: konten harus ditolak
    - ok True + source_refs/source_chain: metadata aman untuk disimpan
    """
    text = get_message_text_for_filter(message)
    allowed = await allowed_bot_usernames()

    direct_blocked = scan_text_for_telegram_bot_links(text, allowed)
    if direct_blocked:
        return {
            "ok": False,
            "reason": "Terdeteksi link/username bot Telegram luar.",
            "blocked": direct_blocked,
        }

    source_refs: List[Dict[str, str]] = []
    source_chain: List[Dict[str, str]] = []

    for link in extract_telegram_start_links(text):
        username = link["username"]
        code = link["code"]
        if username not in allowed:
            return {
                "ok": False,
                "reason": f"Terdeteksi link start dari bot luar: @{username}",
                "blocked": [f"@{username}?start={code}"],
            }

        checked = await verify_internal_item_chain(username, code, allowed)
        if not checked.get("ok"):
            return {
                "ok": False,
                "reason": checked.get("reason") or "Rantai sumber konten tidak valid.",
                "blocked": [f"@{username}?start={code}"],
            }

        source_refs.append({"username": username, "code": code})
        source_chain.extend(checked.get("chain", []))

    # Deduplicate chain/ref dengan urutan tetap
    def dedup(items: List[Dict[str, str]]) -> List[Dict[str, str]]:
        out: List[Dict[str, str]] = []
        seen = set()
        for item in items:
            key = (item.get("username"), item.get("code"))
            if key not in seen:
                seen.add(key)
                out.append(item)
        return out

    return {
        "ok": True,
        "source_refs": dedup(source_refs),
        "source_chain": dedup(source_chain),
        "origin_external": False,
    }


async def ensure_indexes():
    if db is None:
        return

    # Versi lama pernah membuat unique index `telegram_bot_id_1`.
    # Di versi web-managed, field yang dipakai adalah `bot_id`, bukan `telegram_bot_id`.
    # Kalau index lama ini dibiarkan, MongoDB menganggap semua dokumen baru
    # dengan telegram_bot_id = null sebagai duplikat, lalu POST /api/bots gagal.
    try:
        indexes = await db.bots.index_information()
        if "telegram_bot_id_1" in indexes:
            await db.bots.drop_index("telegram_bot_id_1")
            logger.warning("Dropped legacy MongoDB index: bots.telegram_bot_id_1")
    except Exception as exc:
        logger.warning("Could not inspect/drop legacy telegram_bot_id index: %s", exc)

    await db.bots.create_index("token_hash", unique=True)
    await db.bots.create_index("bot_id")
    await db.bots.create_index("created_at")
    await db.items.create_index([("code", 1), ("bot_object_id", 1)], unique=True)
    await db.items.create_index("code")
    await db.items.create_index("bot_id")
    await db.items.create_index("created_at")
    await db.items.create_index("origin_external")
    await db.items.create_index("source_refs.username")
    await db.items.create_index([("bot_object_id", 1), ("get_exported_at", 1), ("created_at", 1)])
    # Pool Channel Database direct import. Satu storage message hanya bisa diklaim 1 bot.
    await db.storage_posts.create_index("storage_key", unique=True)
    await db.storage_posts.create_index([("storage_chat_id", 1), ("claimed_bot_object_id", 1), ("created_at", 1)])
    await db.bot_users.create_index([("bot_object_id", 1), ("user_id", 1)], unique=True)
    await db.bot_users.create_index([("bot_object_id", 1), ("last_seen_at", -1)])
    await db.broadcast_jobs.create_index([("bot_object_id", 1), ("created_at", -1)])
    await db.broadcast_jobs.create_index([("bot_object_id", 1), ("status", 1), ("created_at", -1)])
    await db.items.create_index([("bot_object_id", 1), ("storage_post_key", 1)])
    await db.template_presets.create_index("name", unique=True)
    await db.template_presets.create_index("updated_at")
    await db.bots.create_index("group_id")
    await db.bot_groups.create_index("name")
    await db.mirror_registry.create_index("key", unique=True)
    await db.mirror_registry.create_index("group_id")
    await db.join_verified_users.create_index([("bot_object_id", 1), ("user_id", 1), ("channels_signature", 1)], unique=True)
    await db.join_verified_users.create_index([("bot_object_id", 1), ("user_id", 1)])
    # Auto Content Generator
    await db.auto_content_queue.create_index("source_key", unique=True)
    await db.auto_content_queue.create_index([("bot_object_id", 1), ("processed", 1), ("created_at", 1)])
    await db.auto_content_jobs.create_index([("bot_object_id", 1), ("created_at", -1)])
    # Content Plans (Bot Chain)
    await db.content_plans.create_index("name")
    await db.content_plans.create_index("enabled")
    await db.content_plans.create_index("created_at")
    await db.content_plan_queue.create_index("source_key", unique=True)
    await db.content_plan_queue.create_index([("plan_id", 1), ("processed", 1), ("created_at", 1)])
    await db.content_plan_queue.create_index("global_source_key")
    await db.content_plan_jobs.create_index([("plan_id", 1), ("created_at", -1)])
    # Thumbnail + Caption pool (anti-duplikat)
    await db.content_thumbnails.create_index([("plan_id", 1), ("used", 1), ("created_at", 1)])
    await db.content_thumbnails.create_index([("plan_id", 1), ("used_at", 1)])
    # Barter checker — wrapped to prevent index conflict crash
    for _idx in [
        lambda: db.barter_lists.create_index("created_at"),
        lambda: db.barter_groups.create_index("chat_id", unique=True),
        lambda: db.barter_content_links.create_index("link", unique=True),
        lambda: db.barter_content_links.create_index("created_at"),
        lambda: db.assistant_sessions.create_index("updated_at"),
        # Auto Clear: track post gambling untuk dihapus otomatis
        lambda: db.auto_clear_tracked.create_index("key", unique=True),
        lambda: db.auto_clear_tracked.create_index([("date", 1), ("deleted", 1)]),
        lambda: db.auto_clear_tracked.create_index("tracked_at"),
    ]:
        try:
            await _idx()
        except Exception:
            pass


async def migrate_old_global_settings():
    """Migrasi ringan: kalau versi lama punya settings global, copy ke bot yang belum punya setting."""
    if db is None:
        return
    old = await db.settings.find_one({"_id": "global"})
    if not old:
        return
    update_fields: Dict[str, Any] = {}
    if old.get("storage_channel"):
        update_fields["storage_channel"] = old.get("storage_channel")
    if old.get("required_channels"):
        update_fields["required_channels"] = old.get("required_channels")
    if not update_fields:
        return
    update_fields["updated_at"] = now_utc()
    await db.bots.update_many(
        {"$or": [{"storage_channel": {"$exists": False}}, {"required_channels": {"$exists": False}}]},
        {"$set": update_fields},
    )


async def get_cached_bot_doc(bot_object_id: str) -> Optional[Dict[str, Any]]:
    """Cache pendek untuk setting bot agar /start tidak selalu hit MongoDB.

    TTL default 15 detik. Perubahan dari panel tetap masuk otomatis setelah TTL habis,
    dan endpoint write penting juga memanggil invalidate_bot_cache().
    """
    now = time.monotonic()
    cached = bot_doc_cache.get(bot_object_id)
    if cached and now - float(cached.get("time", 0)) < BOT_DOC_CACHE_TTL:
        return cached.get("data")

    try:
        oid = ObjectId(bot_object_id)
    except Exception:
        return None
    doc = await db.bots.find_one({"_id": oid})
    if doc:
        _evict_cache(bot_doc_cache, MAX_BOT_DOC_CACHE)
        bot_doc_cache[bot_object_id] = {"time": now, "data": doc}
    else:
        bot_doc_cache.pop(bot_object_id, None)
    return doc


def invalidate_bot_cache(bot_object_id: Any):
    bot_oid = str(bot_object_id)
    bot_doc_cache.pop(bot_oid, None)
    # Setting channel/template berubah: cache item dan verified join untuk bot ini ikut dibersihkan
    # supaya tidak ada data lama yang tertahan terlalu lama.
    for key in list(item_cache.keys()):
        if key.startswith(bot_oid + ":"):
            item_cache.pop(key, None)
    for key in list(join_verify_cache.keys()):
        if key.startswith(bot_oid + ":"):
            join_verify_cache.pop(key, None)




def invalidate_item_cache(bot_object_id: Any, code: Any = None):
    """Bersihkan cache item tertentu setelah background storage update.

    Ini penting untuk mode instant link: item dibuat dulu, lalu storage_chat_id
    dan storage_message_id diisi belakangan oleh task background. Setelah update
    MongoDB, cache lama harus dibuang agar delivery berikutnya memakai Channel
    Database, bukan fallback file_id.
    """
    bot_oid = str(bot_object_id)
    if code is not None:
        item_cache.pop(f"{bot_oid}:{str(code)}", None)
        return
    for key in list(item_cache.keys()):
        if key.startswith(bot_oid + ":"):
            item_cache.pop(key, None)


def _join_cache_key(bot_object_id: Any, user_id: Any) -> str:
    return f"{str(bot_object_id)}:{str(user_id)}"


def required_channels_signature(bot_doc: Dict[str, Any]) -> str:
    """Signature daftar force-sub. Jika channel wajib berubah, cache lama otomatis tidak cocok."""
    channels = list(bot_doc.get("required_channels", []) or [])
    parts: List[str] = []
    for ch in channels:
        chat_id = str(ch.get("chat_id") or "").strip()
        username = str(ch.get("username") or ch.get("input") or ch.get("title") or "").strip().lower()
        parts.append(chat_id or username)
    raw = "|".join(sorted([p for p in parts if p]))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def has_recent_join_verification(bot_object_id: Any, user_id: Any, ttl: Optional[int] = None) -> bool:
    ttl_value = JOIN_VERIFY_CACHE_TTL if ttl is None else int(ttl or 0)
    if ttl_value <= 0:
        return False
    key = _join_cache_key(bot_object_id, user_id)
    verified_at = join_verify_cache.get(key)
    return bool(verified_at and (time.monotonic() - verified_at) < ttl_value)


async def has_join_verification(bot_doc: Dict[str, Any], user_id: Any) -> bool:
    """Cek cache join cepat.

    Mode tercepat:
    - PERMANENT_JOIN_CACHE=true
    - JOIN_RECHECK_INTERVAL=0

    User yang sudah pernah lolos join tidak perlu get_chat_member berulang kali.
    Jika daftar force-sub berubah, signature berubah dan user otomatis harus validasi ulang.
    Jika bot menerima update chat_member saat user keluar channel, cache DB ikut dihapus.
    """
    bot_oid = str(bot_doc.get("_id"))
    perf = get_bot_performance_settings(bot_doc)
    join_verify_cache_ttl = int(perf.get("join_verify_cache_ttl", JOIN_VERIFY_CACHE_TTL) or 0)
    permanent_join_cache = bool(perf.get("permanent_join_cache", PERMANENT_JOIN_CACHE))
    join_recheck_interval = int(perf.get("join_recheck_interval", JOIN_RECHECK_INTERVAL) or 0)

    if has_recent_join_verification(bot_oid, user_id, join_verify_cache_ttl):
        return True
    if not permanent_join_cache or db is None:
        return False

    try:
        user_id_int = int(user_id)
    except Exception:
        return False

    sig = required_channels_signature(bot_doc)
    doc = await db.join_verified_users.find_one({
        "bot_object_id": bot_oid,
        "user_id": user_id_int,
        "channels_signature": sig,
    })
    if not doc:
        return False

    if join_recheck_interval > 0:
        last_checked = doc.get("last_checked_at") or doc.get("updated_at") or doc.get("created_at")
        if isinstance(last_checked, datetime):
            age = (now_utc() - last_checked.replace(tzinfo=timezone.utc) if last_checked.tzinfo is None else now_utc() - last_checked).total_seconds()
            if age >= join_recheck_interval:
                return False

    if join_verify_cache_ttl > 0:
        _evict_cache(join_verify_cache, MAX_JOIN_VERIFY_CACHE)
        join_verify_cache[_join_cache_key(bot_oid, user_id_int)] = time.monotonic()
    return True


async def mark_join_verified(bot_object_id: Any, user_id: Any, bot_doc: Optional[Dict[str, Any]] = None):
    bot_oid = str(bot_object_id)
    try:
        user_id_int = int(user_id)
    except Exception:
        return

    perf = get_bot_performance_settings(bot_doc)
    join_verify_cache_ttl = int(perf.get("join_verify_cache_ttl", JOIN_VERIFY_CACHE_TTL) or 0)
    permanent_join_cache = bool(perf.get("permanent_join_cache", PERMANENT_JOIN_CACHE))

    if join_verify_cache_ttl > 0:
        _evict_cache(join_verify_cache, MAX_JOIN_VERIFY_CACHE)
        join_verify_cache[_join_cache_key(bot_oid, user_id_int)] = time.monotonic()

    if permanent_join_cache and db is not None and bot_doc is not None:
        await db.join_verified_users.update_one(
            {
                "bot_object_id": bot_oid,
                "user_id": user_id_int,
                "channels_signature": required_channels_signature(bot_doc),
            },
            {
                "$set": {
                    "bot_object_id": bot_oid,
                    "bot_id": bot_doc.get("bot_id"),
                    "bot_username": str(bot_doc.get("username") or "").lstrip("@"),
                    "user_id": user_id_int,
                    "channels_signature": required_channels_signature(bot_doc),
                    "updated_at": now_utc(),
                    "last_checked_at": now_utc(),
                },
                "$setOnInsert": {"created_at": now_utc()},
            },
            upsert=True,
        )


async def clear_join_verified(bot_object_id: Any, user_id: Any):
    bot_oid = str(bot_object_id)
    try:
        user_id_int = int(user_id)
    except Exception:
        user_id_int = user_id
    join_verify_cache.pop(_join_cache_key(bot_oid, user_id_int), None)
    if db is not None:
        with suppress(Exception):
            await db.join_verified_users.delete_many({"bot_object_id": bot_oid, "user_id": int(user_id_int)})


async def get_bot_doc_by_oid(bot_object_id: str) -> Dict[str, Any]:
    try:
        oid = ObjectId(bot_object_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Bot ID tidak valid") from exc
    bot_doc = await db.bots.find_one({"_id": oid})
    if not bot_doc:
        raise HTTPException(status_code=404, detail="Bot tidak ditemukan")
    return bot_doc


async def get_bot_instance(bot_doc: Dict[str, Any]) -> Bot:
    return Bot(bot_doc["token"], default=DefaultBotProperties(parse_mode=ParseMode.HTML))


async def resolve_channel(channel_input: str, bot: Bot, usage: str = "required") -> Dict[str, Any]:
    chat_ref = normalize_channel_input(channel_input)
    try:
        chat = await bot.get_chat(chat_ref)
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id=chat.id, user_id=me.id)
    except TelegramAPIError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Channel tidak bisa dibaca. Pastikan bot sudah dimasukkan ke channel. Detail: {exc}",
        ) from exc

    status_value = getattr(member.status, "value", str(member.status))
    if member.status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}:
        raise HTTPException(status_code=400, detail="Bot belum menjadi member/admin di channel tersebut.")

    if usage == "storage":
        # Untuk Channel Database, bot harus bisa menyalin/kirim pesan.
        # Group: cukup admin biasa. Channel: admin + can_post_messages.
        can_post = bool(getattr(member, "can_post_messages", False))
        is_creator = member.status == ChatMemberStatus.CREATOR
        is_admin = member.status == ChatMemberStatus.ADMINISTRATOR
        chat_type = str(getattr(chat.type, "value", str(chat.type))).lower()
        is_group = "group" in chat_type
        if is_group:
            if not (is_creator or is_admin):
                raise HTTPException(
                    status_code=400,
                    detail="Untuk Channel Database (group), jadikan bot sebagai admin group.",
                )
        else:
            if not (is_creator or (is_admin and can_post)):
                raise HTTPException(
                    status_code=400,
                    detail="Untuk Channel Database, jadikan bot sebagai admin channel dan beri izin Post Messages.",
                )

    data = {
        "input": channel_input.strip(),
        "chat_id": chat.id,
        "title": chat.title or chat.full_name or None,
        "username": chat.username,
        "chat_type": getattr(chat.type, "value", str(chat.type)),
        "invite_link": chat.invite_link,
        "join_url": f"https://t.me/{chat.username}" if chat.username else chat.invite_link,
        "bot_member_status": status_value,
        "usage": usage,
        "updated_at": now_utc(),
    }
    return data

async def resolve_storage_channel_pending(channel_input: str, bot: Bot) -> Dict[str, Any]:
    """Simpan Channel Database walaupun bot belum jadi admin.

    Endpoint simpan storage memakai fungsi ini supaya admin panel bisa menyimpan
    target channel lebih dulu. Jika bot belum admin / belum bisa post, data tetap
    disimpan dengan status pending_admin dan nanti bisa divalidasi ulang dari web.
    """
    raw_input = str(channel_input or "").strip()
    chat_ref = normalize_channel_input(raw_input)
    data: Dict[str, Any] = {
        "input": raw_input,
        "usage": "storage",
        "ok": False,
        "pending_admin": True,
        "storage_ready": False,
        "updated_at": now_utc(),
        "detail": "Channel Database disimpan. Jadikan bot sebagai admin channel, beri izin Post Messages, lalu klik Validasi.",
    }

    try:
        chat = await bot.get_chat(chat_ref)
    except TelegramAPIError as exc:
        data["detail"] = (
            "Channel Database disimpan, tetapi belum bisa dibaca oleh bot. "
            "Pastikan username/ID channel benar, jadikan bot sebagai admin, lalu klik Validasi. "
            f"Detail: {exc}"
        )
        return data

    data.update({
        "chat_id": chat.id,
        "title": chat.title or chat.full_name or None,
        "username": chat.username,
        "chat_type": getattr(chat.type, "value", str(chat.type)),
        "invite_link": chat.invite_link,
        "join_url": f"https://t.me/{chat.username}" if chat.username else chat.invite_link,
    })

    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id=chat.id, user_id=me.id)
    except TelegramAPIError as exc:
        data["detail"] = (
            "Channel Database disimpan, tetapi bot belum bisa mengecek status admin. "
            "Jadikan bot sebagai admin channel, beri izin Post Messages, lalu klik Validasi. "
            f"Detail: {exc}"
        )
        return data

    status_value = getattr(member.status, "value", str(member.status))
    data["bot_member_status"] = status_value

    if member.status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}:
        data["detail"] = "Channel Database disimpan. Bot belum menjadi member/admin di channel tersebut."
        return data

    can_post = bool(getattr(member, "can_post_messages", False))
    is_creator = member.status == ChatMemberStatus.CREATOR
    is_admin = member.status == ChatMemberStatus.ADMINISTRATOR
    chat_type = str(getattr(chat.type, "value", str(chat.type))).lower()
    is_group = "group" in chat_type

    # Group: bot cukup jadi admin biasa (can_post_messages tidak berlaku di group)
    # Channel: bot harus admin + can_post_messages
    if is_group:
        if not (is_creator or is_admin):
            data["detail"] = "Channel Database disimpan. Menunggu bot dijadikan admin di group tersebut."
            return data
    else:
        if not (is_creator or (is_admin and can_post)):
            data["detail"] = "Channel Database disimpan. Menunggu bot dijadikan admin dengan izin Post Messages."
            return data

    data.update({
        "ok": True,
        "pending_admin": False,
        "storage_ready": True,
        "detail": "Bot bisa menyimpan/copy media ke Channel Database.",
    })
    return data



async def ensure_storage_ready_for_generate(bot: Bot, bot_doc: Dict[str, Any], user: Optional[Any] = None, skip_member_check: bool = False) -> Optional[str]:
    """Return None jika Channel Database siap, atau pesan error jika belum siap.

    Dipakai sebelum owner/admin generate link. Walaupun instant link aktif,
    bot tetap wajib punya Channel Database yang valid agar tidak membuat link
    yang media-nya gagal tersimpan.
    """
    storage = safe_storage_channel(bot_doc)
    storage_chat_id = storage.get("chat_id")
    storage_input = storage.get("input")
    if storage and (storage.get("pending_admin") or storage.get("ok") is False):
        detail = html.escape(str(storage.get("detail") or "Channel Database belum siap. Jadikan bot sebagai admin lalu klik Validasi di website."))
        return render_custom_text(bot_doc, "storage_inaccessible_message", {"detail": detail}, user=user)
    if not storage_chat_id:
        if storage_input:
            detail = html.escape("Channel Database sudah disimpan, tetapi belum valid. Jadikan bot sebagai admin lalu klik Validasi di website.")
            return render_custom_text(bot_doc, "storage_inaccessible_message", {"detail": detail}, user=user)
        return render_custom_text(bot_doc, "storage_not_set_message", user=user)

    if skip_member_check or not runtime_bool("check_storage_member_before_generate"):
        return None

    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id=storage_chat_id, user_id=me.id)
    except TelegramAPIError as exc:
        return render_custom_text(bot_doc, "storage_inaccessible_message", {"detail": html.escape(str(exc))}, user=user)

    if member.status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}:
        return render_custom_text(bot_doc, "storage_not_member_message", user=user)

    is_creator = member.status == ChatMemberStatus.CREATOR
    is_admin = member.status == ChatMemberStatus.ADMINISTRATOR
    can_post = bool(getattr(member, "can_post_messages", False))
    storage = safe_storage_channel(bot_doc)
    chat_type = str(storage.get("chat_type") or "").lower()
    is_group = "group" in chat_type
    if is_group:
        if not (is_creator or is_admin):
            return render_custom_text(bot_doc, "storage_permission_message", user=user)
    else:
        if not (is_creator or (is_admin and can_post)):
            return render_custom_text(bot_doc, "storage_permission_message", user=user)

    return None


async def generate_unique_code(bot_object_id: str) -> str:
    for _ in range(30):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
        exists = await db.items.find_one({"code": code, "bot_object_id": bot_object_id})
        if not exists:
            return code
    return secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:12]


async def _check_required_channel(bot: Bot, channel: Dict[str, Any], user_id: int, timeout: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Return channel jika user belum join / gagal dicek. Dipisah agar bisa paralel."""
    chat_id = channel.get("chat_id")
    if not chat_id:
        return channel
    try:
        member = await asyncio.wait_for(bot.get_chat_member(chat_id=chat_id, user_id=user_id), timeout=float(timeout or JOIN_CHECK_TIMEOUT))
        if member.status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}:
            return channel
        return None
    except (TelegramAPIError, asyncio.TimeoutError):
        return channel


async def user_joined_all(bot: Bot, bot_doc: Dict[str, Any], user_id: int) -> List[Dict[str, Any]]:
    """Cek channel wajib secara paralel agar /start tidak menunggu satu per satu."""
    channels = list(bot_doc.get("required_channels", []) or [])
    if not channels:
        return []
    perf = get_bot_performance_settings(bot_doc)
    timeout = float(perf.get("join_check_timeout", JOIN_CHECK_TIMEOUT) or JOIN_CHECK_TIMEOUT)
    results = await asyncio.gather(*(_check_required_channel(bot, channel, user_id, timeout) for channel in channels))
    return [channel for channel in results if channel]



MEDIA_TYPES_WITH_CAPTION = {"photo", "video", "document", "audio", "voice", "animation"}
MEDIA_TYPES_WITH_BUTTONS = MEDIA_TYPES_WITH_CAPTION | {"sticker", "video_note"}


def render_media_caption_template(raw: str, bot_doc: Dict[str, Any], item: Dict[str, Any], user: Optional[Any] = None) -> str:
    """Render placeholder untuk caption custom media.

    Placeholder yang didukung:
    {mention}, {first_name}, {user_name}, {username}, {bot_name}, {bot_username}, {code}, {link}
    """
    bot_username = str(bot_doc.get("username") or "").lstrip("@")
    code = str(item.get("code") or "")
    link = f"https://t.me/{bot_username}?start={code}" if bot_username and code else ""
    values: Dict[str, Any] = {
        "bot_name": html.escape(str(bot_doc.get("first_name") or bot_doc.get("username") or "FSub")),
        "bot_username": html.escape(bot_username),
        "code": html.escape(code),
        "link": html.escape(link),
    }
    values.update(user_placeholder_values(user))
    out = str(raw or "")
    for placeholder, value in values.items():
        out = out.replace("{" + placeholder + "}", str(value))
    return out.strip()


def build_custom_media_caption_payload(bot_doc: Dict[str, Any], item: Dict[str, Any], user: Optional[Any] = None) -> Dict[str, Any]:
    """Buat caption + tombol custom untuk media tanpa caption.

    Format setting:
      Caption kamu di sini
      button: Judul | https://example.com
      button: Judul 2 | https://t.me/channel

    Tombol disusun maksimal 2 per baris seperti join/start button.
    """
    raw = str(bot_doc.get("media_caption_template") or bot_doc.get("custom_media_caption") or "").strip()
    if not runtime_bool("custom_media_caption") or not raw:
        return {"caption": None, "reply_markup": None, "enabled": False}

    content_type = str(item.get("content_type") or "")
    original_caption = str(item.get("caption") or "").strip()
    if original_caption and not runtime_bool("custom_media_caption_override"):
        return {"caption": None, "reply_markup": None, "enabled": False}

    if content_type not in MEDIA_TYPES_WITH_BUTTONS:
        return {"caption": None, "reply_markup": None, "enabled": False}

    payload = parse_bcast_text_and_buttons(raw)
    caption_text = render_media_caption_template(payload.get("text") or "", bot_doc, item, user=user)
    if len(caption_text) > 1024:
        caption_text = caption_text[:1020].rstrip() + "..."

    # Sticker/video_note tidak mendukung caption, tapi masih bisa diberi inline keyboard.
    caption = caption_text if content_type in MEDIA_TYPES_WITH_CAPTION and caption_text else None
    return {"caption": caption, "reply_markup": payload.get("reply_markup"), "enabled": bool(caption or payload.get("reply_markup"))}

async def send_item_to_user(bot: Bot, message: Message, item: Dict[str, Any], protect_content: bool = False, bot_doc: Optional[Dict[str, Any]] = None):
    custom_payload = build_custom_media_caption_payload(bot_doc or {}, item, user=getattr(message, "from_user", None)) if bot_doc else {"caption": None, "reply_markup": None, "enabled": False}
    custom_caption = custom_payload.get("caption")
    custom_reply_markup = custom_payload.get("reply_markup")

    storage_chat_id = item.get("storage_chat_id")
    storage_message_id = item.get("storage_message_id")

    if storage_chat_id and storage_message_id:
        try:
            await bot.copy_message(
                chat_id=message.chat.id,
                from_chat_id=storage_chat_id,
                message_id=storage_message_id,
                protect_content=protect_content,
                caption=custom_caption,
                reply_markup=custom_reply_markup,
            )
            logger.debug("Delivery success from storage: code=%s user=%s", item.get("code"), message.chat.id)
            return
        except TelegramAPIError as exc:
            logger.warning("Gagal copy dari Channel Database, fallback file_id/text: %s", exc)

    content_type = item.get("content_type")
    file_id = item.get("file_id")
    caption = item.get("caption")
    text = item.get("text")

    if content_type == "text" and text:
        await message.answer(text, protect_content=protect_content)
    elif content_type == "photo" and file_id:
        await bot.send_photo(message.chat.id, file_id, caption=custom_caption or caption, reply_markup=custom_reply_markup, protect_content=protect_content)
    elif content_type == "video" and file_id:
        await bot.send_video(message.chat.id, file_id, caption=custom_caption or caption, reply_markup=custom_reply_markup, protect_content=protect_content)
    elif content_type == "document" and file_id:
        await bot.send_document(message.chat.id, file_id, caption=custom_caption or caption, reply_markup=custom_reply_markup, protect_content=protect_content)
    elif content_type == "audio" and file_id:
        await bot.send_audio(message.chat.id, file_id, caption=custom_caption or caption, reply_markup=custom_reply_markup, protect_content=protect_content)
    elif content_type == "voice" and file_id:
        await bot.send_voice(message.chat.id, file_id, caption=custom_caption or caption, reply_markup=custom_reply_markup, protect_content=protect_content)
    elif content_type == "animation" and file_id:
        await bot.send_animation(message.chat.id, file_id, caption=custom_caption or caption, reply_markup=custom_reply_markup, protect_content=protect_content)
    elif content_type == "sticker" and file_id:
        await bot.send_sticker(message.chat.id, file_id, reply_markup=custom_reply_markup, protect_content=protect_content)
    elif content_type == "video_note" and file_id:
        await bot.send_video_note(message.chat.id, file_id, reply_markup=custom_reply_markup, protect_content=protect_content)
    else:
        await message.answer("File tidak tersedia atau format belum didukung.")


async def find_item_for_bot(code: str, bot_doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    bot_object_id = str(bot_doc["_id"])
    cache_key = f"{bot_object_id}:{code}"
    cached = item_cache.get(cache_key)
    now = time.monotonic()
    item_cache_ttl = int(get_bot_performance_settings(bot_doc).get("item_cache_ttl", ITEM_CACHE_TTL) or 0)
    if cached and item_cache_ttl > 0 and now - float(cached.get("time", 0)) < item_cache_ttl:
        return cached.get("data")

    item = await db.items.find_one({"code": code, "bot_object_id": bot_object_id})
    if not item and bot_doc.get("bot_id"):
        # backward compatibility dari versi lama yang simpan berdasarkan bot_id
        item = await db.items.find_one({"code": code, "bot_id": bot_doc.get("bot_id")})

    if item and item_cache_ttl > 0:
        _evict_cache(item_cache, MAX_ITEM_CACHE)
        item_cache[cache_key] = {"time": now, "data": item}
    return item




def clean_storage_ignore_cache():
    now = time.monotonic()
    for key, expires_at in list(storage_post_ignore_cache.items()):
        if expires_at <= now:
            storage_post_ignore_cache.pop(key, None)


def mark_storage_post_ignored(chat_id: Any, message_id: Any):
    """Cegah post hasil copy background dibuat menjadi link baru lagi oleh channel_post."""
    clean_storage_ignore_cache()
    _evict_cache(storage_post_ignore_cache, MAX_STORAGE_POST_IGNORE_CACHE)
    storage_post_ignore_cache[f"{chat_id}:{message_id}"] = time.monotonic() + runtime_int("storage_ignore_ttl")


def is_storage_post_ignored(chat_id: Any, message_id: Any) -> bool:
    clean_storage_ignore_cache()
    key = f"{chat_id}:{message_id}"
    expires_at = storage_post_ignore_cache.get(key)
    if not expires_at:
        return False
    if expires_at <= time.monotonic():
        storage_post_ignore_cache.pop(key, None)
        return False
    return True


def _clean_admin_id_set(values: Any) -> set[int]:
    out: set[int] = set()
    for raw in values or []:
        with suppress(Exception):
            value = int(raw)
            if value > 0:
                out.add(value)
    return out


def role_admin_ids(bot_doc: Dict[str, Any], role: str) -> set[int]:
    """Ambil admin untuk role tertentu.

    Backward compatible:
    - content_admin_ids lama tetap berlaku untuk semua role kalau role baru belum diisi.
    - Kalau role baru diisi, role itu hanya mengikuti list role tersebut.
    """
    legacy = _clean_admin_id_set(bot_doc.get("content_admin_ids"))
    field_map = {
        "upload": "upload_admin_ids",
        "get": "get_admin_ids",
        "broadcast": "broadcast_admin_ids",
    }
    field = field_map.get(role)
    if not field:
        return legacy
    if field in bot_doc and bot_doc.get(field) not in (None, []):
        return _clean_admin_id_set(bot_doc.get(field))
    return legacy


def is_allowed_role(bot_doc: Dict[str, Any], user_id: Optional[int], role: str) -> bool:
    if not user_id:
        return False
    try:
        owner_id = int(bot_doc.get("owner_id") or 0)
    except Exception:
        owner_id = 0
    return user_id == owner_id or int(user_id) in role_admin_ids(bot_doc, role)


def is_allowed_content_manager(bot_doc: Dict[str, Any], user_id: Optional[int]) -> bool:
    # Legacy helper: sama dengan izin upload/generate.
    return is_allowed_role(bot_doc, user_id, "upload")


def is_allowed_panel_admin(bot_doc: Dict[str, Any], user_id: Optional[int]) -> bool:
    """Owner/admin role tetap boleh akses bot saat maintenance."""
    return (
        is_allowed_role(bot_doc, user_id, "upload")
        or is_allowed_role(bot_doc, user_id, "get")
        or is_allowed_role(bot_doc, user_id, "broadcast")
    )


def render_maintenance_payload(bot_doc: Dict[str, Any], user: Optional[Any] = None) -> Dict[str, Any]:
    text = str(bot_doc.get("maintenance_message") or DEFAULT_MAINTENANCE_MESSAGE).strip()
    if len(text) > 3000:
        text = text[:3000]

    title = html.escape(str(bot_doc.get("first_name") or bot_doc.get("username") or "FSub"))
    username = html.escape(str(bot_doc.get("username") or ""))
    required_count = len(bot_doc.get("required_channels") or [])
    values: Dict[str, Any] = {
        "bot_name": title,
        "bot_username": username,
        "required_count": required_count,
    }
    values.update(user_placeholder_values(user))
    for placeholder, value in values.items():
        text = text.replace("{" + placeholder + "}", str(value))

    payload = parse_bcast_text_and_buttons(text)
    return {"text": payload.get("text") or text, "reply_markup": payload.get("reply_markup")}


def safe_filename_part(value: str, fallback: str = "fsub") -> str:
    text = re.sub(r"[^A-Za-z0-9_@.-]+", "_", str(value or "").strip())
    text = text.strip("._-")
    return text[:64] or fallback


def private_chat_type_value(message: Message) -> str:
    chat_type = getattr(getattr(message, "chat", None), "type", None)
    return str(getattr(chat_type, "value", chat_type or ""))


async def _track_bot_user_from_message_impl(message: Message, bot_doc: Dict[str, Any], bot_object_id: str):
    """Implementasi internal tracking user — dijalankan sebagai background task."""
    if private_chat_type_value(message) != "private":
        return
    user = getattr(message, "from_user", None)
    if not user or not getattr(user, "id", None):
        return
    with suppress(Exception):
        await db.bot_users.update_one(
            {"bot_object_id": bot_object_id, "user_id": int(user.id)},
            {
                "$set": {
                    "bot_object_id": bot_object_id,
                    "bot_id": bot_doc.get("bot_id"),
                    "bot_username": str(bot_doc.get("username") or "").lstrip("@"),
                    "user_id": int(user.id),
                    "username": getattr(user, "username", None),
                    "first_name": getattr(user, "first_name", None),
                    "last_name": getattr(user, "last_name", None),
                    "last_seen_at": now_utc(),
                    "is_blocked": False,
                },
                "$setOnInsert": {"created_at": now_utc()},
            },
            upsert=True,
        )


def track_bot_user_from_message(message: Message, bot_doc: Dict[str, Any], bot_object_id: str):
    """Simpan user private yang pernah interaksi dengan bot untuk /bcast.

    Tidak menyimpan channel/group. Collection ini ringan dan per-bot.
    Dijalankan sebagai background task agar /start tidak menunggu MongoDB write.
    """
    asyncio.create_task(_track_bot_user_from_message_impl(message, bot_doc, bot_object_id))


async def _track_bot_user_from_callback_impl(callback: CallbackQuery, bot_doc: Dict[str, Any], bot_object_id: str):
    """Implementasi internal tracking user dari callback — background task."""
    user = getattr(callback, "from_user", None)
    if not user or not getattr(user, "id", None):
        return
    with suppress(Exception):
        await db.bot_users.update_one(
            {"bot_object_id": bot_object_id, "user_id": int(user.id)},
            {
                "$set": {
                    "bot_object_id": bot_object_id,
                    "bot_id": bot_doc.get("bot_id"),
                    "bot_username": str(bot_doc.get("username") or "").lstrip("@"),
                    "user_id": int(user.id),
                    "username": getattr(user, "username", None),
                    "first_name": getattr(user, "first_name", None),
                    "last_name": getattr(user, "last_name", None),
                    "last_seen_at": now_utc(),
                    "is_blocked": False,
                },
                "$setOnInsert": {"created_at": now_utc()},
            },
            upsert=True,
        )


def track_bot_user_from_callback(callback: CallbackQuery, bot_doc: Dict[str, Any], bot_object_id: str):
    """Track user dari callback query — background task agar tidak blocking."""
    asyncio.create_task(_track_bot_user_from_callback_impl(callback, bot_doc, bot_object_id))


BCAST_BUTTON_RE = re.compile(
    r"^(?:button|btn|tombol)\s*[:=]\s*(.+?)\s*\|\s*(https?://\S+)\s*$",
    re.IGNORECASE,
)


def parse_bcast_text_and_buttons(raw: str) -> Dict[str, Any]:
    """Ambil teks bersih + tombol dari body broadcast.

    Format tombol di pesan yang di-reply:
    Pesan broadcast di sini
    button: Judul | https://contoh.com
    button: Judul 2 | https://contoh2.com

    Tombol akan disusun 2 kolom seperti tombol /start/join.
    """
    text_lines: List[str] = []
    buttons: List[InlineKeyboardButton] = []

    for line in (raw or "").splitlines():
        stripped = line.strip()
        m = BCAST_BUTTON_RE.match(stripped)
        if m:
            label = m.group(1).strip()[:64]
            url = m.group(2).strip()
            if label and url:
                buttons.append(InlineKeyboardButton(text=label, url=url))
            continue
        text_lines.append(line)

    text = "\n".join(text_lines).strip()
    reply_markup = InlineKeyboardMarkup(inline_keyboard=chunk_buttons(buttons, per_row=2)) if buttons else None
    return {"text": text, "reply_markup": reply_markup, "button_count": len(buttons)}


def parse_bcast_payload(message: Message) -> Dict[str, Any]:
    """Parse tombol tambahan dari command /bcast.

    v61: tombol utama disarankan digabung di pesan yang di-reply.
    Command tetap boleh berisi button tambahan untuk kompatibilitas lama.
    """
    raw = message.text or message.caption or ""
    raw = re.sub(r"^/bcast(?:@\w+)?\s*", "", raw.strip(), flags=re.IGNORECASE)
    return parse_bcast_text_and_buttons(raw)


def build_bcast_source_content(source: Message, command_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Siapkan source broadcast.

    Kalau tombol ditulis di pesan/caption yang di-reply, baris button dihapus dari teks/caption
    dan tombolnya dipasang sebagai inline keyboard. Kalau command /bcast juga membawa tombol,
    tombol command digabung setelah tombol dari source.
    """
    source_raw = source.text or source.caption or ""
    source_payload = parse_bcast_text_and_buttons(source_raw)

    source_buttons = []
    if source_payload.get("reply_markup"):
        for row in source_payload["reply_markup"].inline_keyboard:
            source_buttons.extend(row)

    command_buttons = []
    if command_payload.get("reply_markup"):
        for row in command_payload["reply_markup"].inline_keyboard:
            command_buttons.extend(row)

    buttons = source_buttons + command_buttons
    reply_markup = InlineKeyboardMarkup(inline_keyboard=chunk_buttons(buttons, per_row=2)) if buttons else None

    info = get_file_info(source)
    return {
        "content_type": info.get("content_type"),
        "file_id": info.get("file_id"),
        "text": source_payload.get("text") or source_raw or "",
        "caption": source_payload.get("text") if source.caption is not None else None,
        "reply_markup": reply_markup,
        "button_count": len(buttons),
        "has_source_buttons": bool(source_buttons),
    }


async def send_bcast_content(
    bot: Bot,
    chat_id: int,
    content: Dict[str, Any],
    protect_content: bool = False,
):
    content_type = content.get("content_type")
    file_id = content.get("file_id")
    reply_markup = content.get("reply_markup")
    text = content.get("text") or ""
    caption = content.get("caption")

    if content_type == "text":
        await bot.send_message(
            chat_id=chat_id,
            text=text or " ",
            reply_markup=reply_markup,
            protect_content=protect_content,
            disable_web_page_preview=False,
            parse_mode=None,
        )
    elif content_type == "photo" and file_id:
        await bot.send_photo(chat_id, file_id, caption=caption, reply_markup=reply_markup, protect_content=protect_content, parse_mode=None)
    elif content_type == "video" and file_id:
        await bot.send_video(chat_id, file_id, caption=caption, reply_markup=reply_markup, protect_content=protect_content, parse_mode=None)
    elif content_type == "document" and file_id:
        await bot.send_document(chat_id, file_id, caption=caption, reply_markup=reply_markup, protect_content=protect_content, parse_mode=None)
    elif content_type == "audio" and file_id:
        await bot.send_audio(chat_id, file_id, caption=caption, reply_markup=reply_markup, protect_content=protect_content, parse_mode=None)
    elif content_type == "voice" and file_id:
        await bot.send_voice(chat_id, file_id, caption=caption, reply_markup=reply_markup, protect_content=protect_content, parse_mode=None)
    elif content_type == "animation" and file_id:
        await bot.send_animation(chat_id, file_id, caption=caption, reply_markup=reply_markup, protect_content=protect_content, parse_mode=None)
    elif content_type == "sticker" and file_id:
        await bot.send_sticker(chat_id, file_id, reply_markup=reply_markup, protect_content=protect_content)
    elif content_type == "video_note" and file_id:
        await bot.send_video_note(chat_id, file_id, reply_markup=reply_markup, protect_content=protect_content)
    else:
        await bot.send_message(chat_id=chat_id, text=text or "Broadcast tidak bisa dikirim: format belum didukung.", reply_markup=reply_markup, protect_content=protect_content, parse_mode=None)


def build_bcast_progress_text(total: int, sent: int, failed: int, blocked: int, status: str = "Berjalan") -> str:
    done = sent + failed
    percent = int((done / total) * 100) if total else 0
    return (
        f"📣 <b>Broadcast {status}</b>\n\n"
        f"Total: <b>{total}</b> user\n"
        f"Berjalan: <b>{done}/{total}</b> ({percent}%)\n"
        f"Sukses: <b>{sent}</b>\n"
        f"Gagal: <b>{failed}</b>\n"
        f"Block: <b>{blocked}</b>"
    )


async def safe_edit_bcast_progress(
    bot: Bot,
    chat_id: Optional[int],
    message_id: Optional[int],
    total: int,
    sent: int,
    failed: int,
    blocked: int,
    status: str = "Berjalan",
):
    if not chat_id or not message_id:
        return
    with suppress(Exception):
        await bot.edit_message_text(
            chat_id=int(chat_id),
            message_id=int(message_id),
            text=build_bcast_progress_text(total, sent, failed, blocked, status),
            parse_mode=ParseMode.HTML,
        )


async def run_broadcast_job(
    bot: Bot,
    bot_doc: Dict[str, Any],
    bot_object_id: str,
    source_chat_id: Optional[int],
    source_message_id: Optional[int],
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    started_by: Optional[int],
    progress_chat_id: Optional[int] = None,
    progress_message_id: Optional[int] = None,
    source_content: Optional[Dict[str, Any]] = None,
):
    bot_username = str(bot_doc.get("username") or "").lstrip("@")
    query = {"bot_object_id": bot_object_id, "is_blocked": {"$ne": True}}
    total_targets = await db.bot_users.count_documents(query)
    if runtime_int("bcast_batch_limit") > 0:
        total_targets = min(total_targets, runtime_int("bcast_batch_limit"))

    job = {
        "bot_object_id": bot_object_id,
        "bot_id": bot_doc.get("bot_id"),
        "bot_username": bot_username,
        "started_by": started_by,
        "status": "running",
        "target_total": total_targets,
        "sent_count": 0,
        "failed_count": 0,
        "blocked_count": 0,
        "button": bool(reply_markup),
        "created_at": now_utc(),
        "updated_at": now_utc(),
    }
    inserted = await db.broadcast_jobs.insert_one(job)
    job_id = inserted.inserted_id

    sent = failed = blocked = 0
    cursor = db.bot_users.find(query, {"user_id": 1}).sort("last_seen_at", -1)
    if runtime_int("bcast_batch_limit") > 0:
        cursor = cursor.limit(runtime_int("bcast_batch_limit"))

    last_progress_at = datetime.now(timezone.utc).timestamp()
    await safe_edit_bcast_progress(bot, progress_chat_id, progress_message_id, total_targets, 0, 0, 0, "Berjalan")

    async for row in cursor:
        user_id = row.get("user_id")
        if not user_id:
            continue
        try:
            if source_content:
                await send_bcast_content(
                    bot,
                    int(user_id),
                    source_content,
                    protect_content=bool(bot_doc.get("protect_content", False)),
                )
            elif source_chat_id and source_message_id:
                await bot.copy_message(
                    chat_id=int(user_id),
                    from_chat_id=int(source_chat_id),
                    message_id=int(source_message_id),
                    reply_markup=reply_markup,
                    protect_content=bool(bot_doc.get("protect_content", False)),
                )
            else:
                await bot.send_message(
                    chat_id=int(user_id),
                    text=text,
                    reply_markup=reply_markup,
                    protect_content=bool(bot_doc.get("protect_content", False)),
                    disable_web_page_preview=False,
                    parse_mode=None,
                )
            sent += 1
            await db.bot_users.update_one(
                {"bot_object_id": bot_object_id, "user_id": int(user_id)},
                {"$set": {"last_bcast_at": now_utc(), "is_blocked": False}},
            )
        except TelegramAPIError as exc:
            failed += 1
            err = str(exc).lower()
            update = {"last_bcast_error": str(exc), "last_bcast_error_at": now_utc()}
            if "blocked" in err or "bot was blocked" in err or "user is deactivated" in err or "chat not found" in err:
                blocked += 1
                update["is_blocked"] = True
                update["blocked_at"] = now_utc()
            await db.bot_users.update_one(
                {"bot_object_id": bot_object_id, "user_id": int(user_id)},
                {"$set": update},
            )
        except Exception as exc:
            failed += 1
            await db.bot_users.update_one(
                {"bot_object_id": bot_object_id, "user_id": int(user_id)},
                {"$set": {"last_bcast_error": str(exc), "last_bcast_error_at": now_utc()}},
            )

        processed = sent + failed
        now_ts = datetime.now(timezone.utc).timestamp()
        should_update_progress = (
            (runtime_int("bcast_progress_every") > 0 and processed % runtime_int("bcast_progress_every") == 0)
            or (runtime_float("bcast_progress_min_seconds") > 0 and now_ts - last_progress_at >= runtime_float("bcast_progress_min_seconds"))
        )
        if should_update_progress:
            last_progress_at = now_ts
            await db.broadcast_jobs.update_one(
                {"_id": job_id},
                {"$set": {"sent_count": sent, "failed_count": failed, "blocked_count": blocked, "updated_at": now_utc()}},
            )
            await safe_edit_bcast_progress(bot, progress_chat_id, progress_message_id, total_targets, sent, failed, blocked, "Berjalan")
        if runtime_float("bcast_delay_seconds") > 0:
            await asyncio.sleep(runtime_float("bcast_delay_seconds"))

    await db.broadcast_jobs.update_one(
        {"_id": job_id},
        {"$set": {
            "status": "done",
            "sent_count": sent,
            "failed_count": failed,
            "blocked_count": blocked,
            "finished_at": now_utc(),
            "updated_at": now_utc(),
        }},
    )
    await safe_edit_bcast_progress(bot, progress_chat_id, progress_message_id, total_targets, sent, failed, blocked, "Selesai")
    logger.debug("/bcast done: bot=%s total=%s sent=%s failed=%s blocked=%s", bot_username, total_targets, sent, failed, blocked)


async def try_acquire_operation_lock(lock_key: str) -> bool:
    async with operation_lock:
        if lock_key in active_operation_locks:
            return False
        active_operation_locks.add(lock_key)
        return True


async def release_operation_lock(lock_key: str):
    async with operation_lock:
        active_operation_locks.discard(lock_key)


async def run_broadcast_job_guarded(lock_key: str, *args, **kwargs):
    try:
        await run_broadcast_job(*args, **kwargs)
    finally:
        await release_operation_lock(lock_key)


async def ensure_bot_username_for_link(message: Message, bot_doc: Dict[str, Any], bot_object_id: str) -> str:
    bot_username = str(bot_doc.get("username") or "").strip().lstrip("@")
    if bot_username:
        return bot_username
    me = await message.bot.get_me()
    bot_username = me.username or ""
    await db.bots.update_one(
        {"_id": bot_doc["_id"]},
        {"$set": {"username": bot_username, "bot_id": me.id, "first_name": me.first_name, "updated_at": now_utc()}},
    )
    bot_doc["username"] = bot_username
    bot_doc["bot_id"] = me.id
    bot_doc["first_name"] = me.first_name
    invalidate_bot_cache(bot_object_id)
    return bot_username


async def claim_unclaimed_storage_posts_for_bot(message: Message, bot_doc: Dict[str, Any], bot_object_id: str, bot_username: str) -> int:
    """Claim post Channel Database yang belum dimiliki bot mana pun.

    Aturan v53:
    - 1 post/media di Channel Database hanya boleh menjadi link untuk 1 bot.
    - Bot yang pertama menjalankan /get akan mengklaim post unclaimed tersebut.
    - Bot lain tidak akan mendapat link yang sama di /get mereka.
    """
    if not runtime_bool("direct_channel_import"):
        return 0

    storage = safe_storage_channel(bot_doc)
    storage_chat_id = storage.get("chat_id")
    if not storage_chat_id:
        return 0

    created_count = 0
    limit = max(1, runtime_int("direct_channel_claim_batch_limit"))
    query = {
        "storage_chat_id": int(storage_chat_id),
        "claimed_bot_object_id": {"$exists": False},
    }
    cursor = db.storage_posts.find(query, {"storage_key": 1}).sort("created_at", 1).limit(limit)

    async for row in cursor:
        storage_key = row.get("storage_key")
        if not storage_key:
            continue

        claimed = await db.storage_posts.find_one_and_update(
            {"storage_key": storage_key, "claimed_bot_object_id": {"$exists": False}},
            {"$set": {
                "claimed_bot_object_id": bot_object_id,
                "claimed_bot_id": bot_doc.get("bot_id"),
                "claimed_bot_username": bot_username,
                "claimed_at": now_utc(),
                "claim_status": "claiming",
            }},
            return_document=ReturnDocument.AFTER,
        )
        if not claimed:
            continue

        code = await generate_unique_code(bot_object_id)
        item = {
            "code": code,
            "bot_object_id": bot_object_id,
            "bot_id": bot_doc.get("bot_id"),
            "bot_username": bot_username,
            "owner_id": int(bot_doc.get("owner_id") or 0),
            "uploader_id": None,
            "uploader_role": "storage_channel_claimed",
            "content_type": claimed.get("content_type"),
            "file_id": claimed.get("file_id"),
            "text": claimed.get("text"),
            "caption": claimed.get("caption"),
            "storage_chat_id": claimed.get("storage_chat_id"),
            "storage_message_id": claimed.get("storage_message_id"),
            "storage_error": None,
            "storage_status": "ready",
            "source_chat_id": claimed.get("storage_chat_id"),
            "source_message_id": claimed.get("storage_message_id"),
            "source_kind": "channel_database_claimed_by_get",
            "storage_post_key": storage_key,
            "source_refs": [],
            "source_chain": [],
            "origin_external": False,
            "created_at": now_utc(),
        }

        try:
            inserted = await db.items.insert_one(item)
        except Exception as exc:
            await db.storage_posts.update_one(
                {"storage_key": storage_key},
                {"$set": {"claim_status": "failed", "claim_error": str(exc), "claim_failed_at": now_utc()}},
            )
            logger.warning("Storage post claim failed: bot=%s storage_key=%s error=%s", bot_username, storage_key, exc)
            continue

        await db.storage_posts.update_one(
            {"storage_key": storage_key},
            {"$set": {
                "claim_status": "claimed",
                "item_id": str(inserted.inserted_id),
                "code": code,
                "updated_at": now_utc(),
            }},
        )
        invalidate_item_cache(bot_object_id, code)
        created_count += 1

    if created_count:
        logger.debug("/get prepared new storage links: bot=%s new=%s", bot_username, created_count)
    return created_count


async def send_links_txt_file(message: Message, bot_doc: Dict[str, Any], bot_object_id: str):
    """Kirim satu file TXT berisi link FSub baru untuk bot ini.

    v54 reset-after-send:
    - /get lebih dulu mengklaim post Channel Database yang belum dimiliki bot lain.
    - File TXT hanya berisi link yang belum pernah dikirim via /get.
    - Setelah file berhasil dikirim, link tersebut ditandai exported sehingga /get berikutnya kembali 0
      sampai ada media/post baru di Channel Database.
    """
    bot_username = await ensure_bot_username_for_link(message, bot_doc, bot_object_id)
    if not bot_username:
        await message.answer("Username bot belum terbaca. Klik Start Bot ulang dari panel lalu coba /get lagi.")
        return

    claimed_count = await claim_unclaimed_storage_posts_for_bot(message, bot_doc, bot_object_id, bot_username)

    query: Dict[str, Any] = {"bot_object_id": bot_object_id}
    if runtime_bool("get_reset_after_send"):
        query["get_exported_at"] = {"$exists": False}

    projection = {"code": 1, "created_at": 1}
    cursor = db.items.find(query, projection).sort("created_at", 1)

    links: List[str] = []
    item_ids: List[Any] = []
    async for row in cursor:
        code = str(row.get("code") or "").strip()
        if code:
            links.append(f"https://t.me/{bot_username}?start={code}")
            item_ids.append(row.get("_id"))

    if not links:
        if claimed_count:
            # Safety fallback: seharusnya link hasil claim belum exported. Kalau sampai kosong, beri pesan jelas.
            await message.answer("Media baru berhasil diklaim, tapi belum ada link baru yang bisa dikirim. Coba /get sekali lagi.")
        else:
            await message.answer(render_custom_text(bot_doc, "get_empty_message", user=message.from_user))
        return

    content = ("\n".join(links) + "\n").encode("utf-8")
    filename = f"{safe_filename_part(bot_username)}.txt"
    generated_at = now_app_tz().strftime("%Y-%m-%d %H:%M:%S") + f" {app_timezone_label()}"
    caption = f"Date : {generated_at}\nTotal: {len(links)} Links"
    if runtime_bool("get_reset_after_send"):
        caption += "\nStatus: Sent & reset to 0"

    await message.answer_document(
        BufferedInputFile(content, filename=filename),
        caption=caption,
    )

    if runtime_bool("get_reset_after_send") and item_ids:
        export_batch_id = secrets.token_urlsafe(8)
        await db.items.update_many(
            {"_id": {"$in": [oid for oid in item_ids if oid is not None]}, "get_exported_at": {"$exists": False}},
            {"$set": {
                "get_exported_at": now_utc(),
                "get_exported_batch_id": export_batch_id,
                "get_exported_by": getattr(message.from_user, "id", None),
            }},
        )

    logger.debug(
        "/get txt sent: bot=%s total=%s new=%s reset=%s user=%s",
        bot_username, len(links), claimed_count, runtime_bool("get_reset_after_send"), message.from_user.id if message.from_user else None,
    )


async def import_storage_channel_post(message: Message, bot_doc: Dict[str, Any], bot_object_id: str):
    """Daftarkan post Channel Database sebagai pool unclaimed.

    v53 tidak langsung membuat link untuk setiap bot saat channel_post masuk.
    Link baru dibuat saat /get oleh bot pertama yang mengklaim post tersebut.
    """
    if not runtime_bool("direct_channel_import"):
        return

    storage = safe_storage_channel(bot_doc)
    storage_chat_id = storage.get("chat_id")
    if not storage_chat_id or str(message.chat.id) != str(storage_chat_id):
        return

    if is_storage_post_ignored(message.chat.id, message.message_id):
        logger.debug("Storage post ignored because it came from bot background copy: storage=%s message_id=%s", message.chat.id, message.message_id)
        return

    file_info = get_file_info(message)
    if file_info["content_type"] == "unknown":
        logger.debug("Storage post ignored unsupported type: storage=%s message_id=%s", message.chat.id, message.message_id)
        return

    storage_key = f"{message.chat.id}:{message.message_id}"
    doc = {
        "storage_key": storage_key,
        "storage_chat_id": int(message.chat.id),
        "storage_message_id": int(message.message_id),
        "content_type": file_info["content_type"],
        "file_id": file_info["file_id"],
        "text": message.text if file_info["content_type"] == "text" else None,
        "caption": message.caption,
        "registered_by_bot_object_id": bot_object_id,
        "registered_by_bot_id": bot_doc.get("bot_id"),
        "registered_by_bot_username": str(bot_doc.get("username") or "").lstrip("@"),
        "created_at": now_utc(),
        "updated_at": now_utc(),
        "claim_status": "unclaimed",
    }

    try:
        result = await db.storage_posts.update_one(
            {"storage_key": storage_key},
            {"$setOnInsert": doc},
            upsert=True,
        )
    except DuplicateKeyError:
        return

    if getattr(result, "upserted_id", None):
        logger.debug("Storage post registered for /get: storage=%s message_id=%s", message.chat.id, message.message_id)


async def queue_content_plan_post(message: Message, bot_doc: Dict[str, Any], bot_object_id: str):
    """Simpan post dari Channel/Group Sumber ke antrian content plan.

    ANTI-DUPLIKAT: 1 media hanya masuk ke 1 plan (plan pertama yang claim).
    Kalau channel sumber dipakai banyak plan, media hanya diberikan ke 1 plan secara bergiliran.
    """
    if db is None:
        return

    file_info = get_file_info(message)
    if file_info["content_type"] == "unknown":
        return

    if is_storage_post_ignored(message.chat.id, message.message_id):
        return

    # Cek apakah media ini sudah pernah diklaim oleh plan manapun
    global_source_key = f"cp_global:{message.chat.id}:{message.message_id}"
    existing_claim = await db.content_plan_queue.find_one({"global_source_key": global_source_key})
    if existing_claim:
        # Media sudah diklaim oleh plan lain — skip
        return

    # Cari plan yang source channel-nya match — ambil yang antrian-nya paling sedikit (load balancing)
    plans = await db.content_plans.find({"enabled": True}).to_list(length=100)
    matching_plans: List[Dict[str, Any]] = []

    for plan in plans:
        source_channel = plan.get("source_channel") or {}
        source_chat_id = source_channel.get("chat_id")
        if not source_chat_id or str(message.chat.id) != str(source_chat_id):
            continue

        # Cek apakah bot ini adalah bot TERDALAM (index 0) di chain plan tersebut
        bot_chain = plan.get("bot_chain") or []
        if not bot_chain or bot_chain[0] != bot_object_id:
            continue

        matching_plans.append(plan)

    if not matching_plans:
        return

    # Pilih plan dengan antrian paling sedikit (distribusi merata)
    best_plan = None
    min_queue = float("inf")
    for plan in matching_plans:
        plan_id = str(plan["_id"])
        queue_count = await db.content_plan_queue.count_documents({"plan_id": plan_id, "processed": False})
        if queue_count < min_queue:
            min_queue = queue_count
            best_plan = plan

    if not best_plan:
        return

    plan_id = str(best_plan["_id"])
    source_key = f"cp:{plan_id}:{message.chat.id}:{message.message_id}"
    doc = {
        "source_key": source_key,
        "global_source_key": global_source_key,  # untuk anti-duplikat antar plan
        "plan_id": plan_id,
        "plan_name": best_plan.get("name", ""),
        "source_chat_id": int(message.chat.id),
        "source_message_id": int(message.message_id),
        "content_type": file_info["content_type"],
        "file_id": file_info["file_id"],
        "text": message.text if file_info["content_type"] == "text" else None,
        "caption": message.caption,
        "processed": False,
        "created_at": now_utc(),
    }

    try:
        result = await db.content_plan_queue.update_one(
            {"source_key": source_key},
            {"$setOnInsert": doc},
            upsert=True,
        )
        if getattr(result, "upserted_id", None):
            logger.debug("Content plan queued (exclusive): plan=%s source=%s message_id=%s", plan_id, message.chat.id, message.message_id)
    except DuplicateKeyError:
        pass


async def track_auto_clear_post(message: Message, bot_doc: Dict[str, Any], bot_object_id: str):
    """Track postingan channel yang mengandung keyword (casino, slot, dll) untuk dihapus otomatis.

    Bot menerima channel_post → cek apakah channel termasuk auto_clear target →
    cek apakah text/caption mengandung keyword → simpan ke MongoDB untuk dihapus nanti.
    Keyword dideteksi case-insensitive di text DAN caption.
    Juga mendeteksi pattern gambling: MEGA888, 918KISS, PRAGMATIC, deposit/cuci, promo bonus, dll.
    """
    if db is None:
        return

    chat_id = str(message.chat.id)

    # Ambil config auto_clear dari MongoDB (per bot atau global)
    clear_config = await _get_auto_clear_config(bot_object_id)
    if not clear_config:
        return
    if not clear_config.get("enabled", True):
        return

    target_channels = clear_config.get("channel_ids") or []
    if not target_channels:
        return
    if chat_id not in target_channels:
        return

    # Gabungkan text dan caption untuk pengecekan
    text_content = ((message.text or "") + " " + (message.caption or "")).lower().strip()
    if not text_content:
        return

    # Cek keyword match
    keywords = clear_config.get("keywords") or AUTO_CLEAR_KEYWORDS
    matched = False
    for kw in keywords:
        if kw.lower() in text_content:
            matched = True
            break

    # Deteksi tambahan: pattern gambling umum (MEGA888, 918KISS, slot online, deposit/cuci, dll)
    if not matched:
        gambling_patterns = [
            r"mega\s*888", r"918\s*kiss", r"pragmatic", r"xe88", r"pussy\s*888",
            r"joker\s*123", r"live22", r"rollex", r"ace333",
            r"modal\s*:\s*rm", r"cuci\s*:\s*rm", r"deposit.*bonus",
            r"welcome\s*bonus", r"daily\s*bonus", r"free\s*credit",
            r"klaim.*sehari", r"angpao\s*rm",
        ]
        for pattern in gambling_patterns:
            if re.search(pattern, text_content):
                matched = True
                break

    if not matched:
        return

    # Simpan ke collection auto_clear_tracked untuk dihapus saat scheduler jalan
    doc_key = f"ac_clear:{chat_id}:{message.message_id}"
    doc = {
        "key": doc_key,
        "bot_object_id": bot_object_id,
        "chat_id": int(message.chat.id),
        "message_id": int(message.message_id),
        "matched_text": text_content[:200],  # Simpan potongan text untuk log
        "date": now_app_tz().strftime("%Y-%m-%d"),
        "tracked_at": now_utc(),
        "deleted": False,
    }

    try:
        await db.auto_clear_tracked.update_one(
            {"key": doc_key},
            {"$setOnInsert": doc},
            upsert=True,
        )
        logger.debug("Auto clear tracked: chat=%s msg=%s keyword match", chat_id, message.message_id)
    except DuplicateKeyError:
        pass


async def _get_auto_clear_config(bot_object_id: str) -> Optional[Dict[str, Any]]:
    """Ambil konfigurasi auto_clear. Prioritas: global MongoDB (website) → per-bot → ENV fallback."""
    if db is None:
        return None

    # Prioritas 1: Global config dari website (MongoDB)
    global_config = await db.auto_clear_config.find_one({"_id": "global"})
    if global_config and global_config.get("channel_ids"):
        global_config.pop("_id", None)
        if not global_config.get("keywords"):
            global_config["keywords"] = DEFAULT_CLEAR_KEYWORDS
        return global_config

    # Prioritas 2: Per-bot config (kalau mau beda setting per bot)
    bot_config = await db.auto_clear_config.find_one({"bot_object_id": bot_object_id})
    if bot_config and bot_config.get("channel_ids"):
        bot_config.pop("_id", None)
        if not bot_config.get("keywords"):
            bot_config["keywords"] = DEFAULT_CLEAR_KEYWORDS
        return bot_config

    # Prioritas 3: Fallback ke ENV (opsional, biasanya kosong)
    if AUTO_CLEAR_CHANNEL_IDS:
        return {
            "enabled": True,
            "channel_ids": AUTO_CLEAR_CHANNEL_IDS,
            "keywords": AUTO_CLEAR_KEYWORDS or DEFAULT_CLEAR_KEYWORDS,
        }

    return None


async def _run_auto_clear_job():
    """Hapus semua pesan yang di-track hari ini dari channel target.

    Dipanggil oleh scheduler jam 00:00 WIB atau trigger manual.
    """
    if db is None:
        return {"ok": False, "error": "DB not available"}

    today = now_app_tz().strftime("%Y-%m-%d")

    # Ambil semua tracked posts hari ini yang belum dihapus
    pending = await db.auto_clear_tracked.find({
        "date": today,
        "deleted": False,
    }).to_list(length=5000)

    if not pending:
        logger.debug("Auto clear: tidak ada post untuk dihapus hari ini (%s)", today)
        return {"ok": True, "deleted": 0, "failed": 0, "date": today}

    deleted = 0
    failed = 0
    delete_delay = float(GLOBAL_RUNTIME_SETTINGS.get("auto_clear_delete_delay", AUTO_CLEAR_DELETE_DELAY))

    # Group by bot_object_id agar pakai bot instance yang benar
    from collections import defaultdict
    by_bot: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for doc in pending:
        by_bot[doc["bot_object_id"]].append(doc)

    for bot_oid, docs in by_bot.items():
        # Ambil bot doc untuk mendapatkan token
        bot_doc = await db.bots.find_one({"_id": ObjectId(bot_oid)})
        if not bot_doc or not bot_doc.get("token"):
            failed += len(docs)
            continue

        try:
            bot = await get_bot_instance(bot_doc)
        except Exception:
            failed += len(docs)
            continue

        try:
            for doc in docs:
                try:
                    await bot.delete_message(chat_id=doc["chat_id"], message_id=doc["message_id"])
                    deleted += 1
                    # Tandai sebagai deleted
                    await db.auto_clear_tracked.update_one(
                        {"_id": doc["_id"]},
                        {"$set": {"deleted": True, "deleted_at": now_utc()}},
                    )
                except TelegramAPIError as exc:
                    # Pesan mungkin sudah dihapus manual atau terlalu lama
                    logger.debug("Auto clear delete failed: chat=%s msg=%s error=%s", doc["chat_id"], doc["message_id"], exc)
                    failed += 1
                    # Tandai juga agar tidak retry terus
                    await db.auto_clear_tracked.update_one(
                        {"_id": doc["_id"]},
                        {"$set": {"deleted": True, "delete_error": str(exc)[:100], "deleted_at": now_utc()}},
                    )
                await asyncio.sleep(delete_delay)
        finally:
            with suppress(Exception):
                await bot.session.close()

    logger.info("Auto clear job done: date=%s deleted=%d failed=%d", today, deleted, failed)
    return {"ok": True, "deleted": deleted, "failed": failed, "date": today}


async def _auto_clear_scheduler():
    """Background scheduler: hapus post yang mengandung keyword setiap hari pada jam yang ditentukan."""
    while True:
        try:
            if db is None:
                await asyncio.sleep(60)
                continue

            # Cek enabled dari MongoDB config (bukan runtime dict)
            global_config = await db.auto_clear_config.find_one({"_id": "global"})
            if not global_config or not global_config.get("enabled", False):
                await asyncio.sleep(300)
                continue

            now = now_app_tz()
            today = now.strftime("%Y-%m-%d")

            target_hour = int(global_config.get("clear_hour", 0) or 0)
            target_minute = int(global_config.get("clear_minute", 0) or 0)

            # Cek apakah sudah lewat jam target
            if now.hour > target_hour or (now.hour == target_hour and now.minute >= target_minute):
                # Cek flag hari ini
                flag = await db.auto_clear_flags.find_one({"_id": today})
                if not flag:
                    logger.info("Auto clear scheduler: running daily clear at %02d:%02d WIB...", now.hour, now.minute)

                    result = await _run_auto_clear_job()

                    # Set flag
                    await db.auto_clear_flags.update_one(
                        {"_id": today},
                        {"$set": {"done": True, "result": result, "at": now_utc()}},
                        upsert=True,
                    )

                # Sudah selesai hari ini, tunggu besok
                from datetime import timedelta
                tomorrow = now.replace(hour=0, minute=5, second=0, microsecond=0) + timedelta(days=1)
                wait = (tomorrow - now).total_seconds()
                await asyncio.sleep(max(wait, 60))
                continue

            # Belum waktunya, tunggu
            await asyncio.sleep(60)

        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception("Auto clear scheduler error: %s", exc)
            await asyncio.sleep(60)


_auto_clear_scheduler_task: Optional[asyncio.Task] = None


async def queue_auto_content_post(message: Message, bot_doc: Dict[str, Any], bot_object_id: str):
    """Simpan post dari Channel Sumber Konten ke antrian auto content.

    Dipanggil dari channel_post handler saat bot mendeteksi post di source channel.
    Media disimpan ke auto_content_queue dan akan diproses saat scheduler/trigger manual jalan.
    """
    if not runtime_bool("auto_content_enabled"):
        return

    auto_config = bot_doc.get("auto_content") or {}
    if not auto_config.get("enabled", False):
        return

    source_channel = auto_config.get("source_channel") or {}
    source_chat_id = source_channel.get("chat_id")
    if not source_chat_id or str(message.chat.id) != str(source_chat_id):
        return

    # Ignore post yang sudah di-ignore oleh storage system (hasil copy background)
    if is_storage_post_ignored(message.chat.id, message.message_id):
        return

    file_info = get_file_info(message)
    if file_info["content_type"] == "unknown":
        return

    source_key = f"ac:{message.chat.id}:{message.message_id}"
    doc = {
        "source_key": source_key,
        "bot_object_id": bot_object_id,
        "bot_id": bot_doc.get("bot_id"),
        "source_chat_id": int(message.chat.id),
        "source_message_id": int(message.message_id),
        "content_type": file_info["content_type"],
        "file_id": file_info["file_id"],
        "text": message.text if file_info["content_type"] == "text" else None,
        "caption": message.caption,
        "processed": False,
        "created_at": now_utc(),
    }

    try:
        result = await db.auto_content_queue.update_one(
            {"source_key": source_key},
            {"$setOnInsert": doc},
            upsert=True,
        )
    except DuplicateKeyError:
        return

    if getattr(result, "upserted_id", None):
        logger.debug("Auto content queued: bot=%s source=%s message_id=%s", bot_doc.get("username"), message.chat.id, message.message_id)


def render_auto_content_caption(
    bot_doc: Dict[str, Any],
    title: str,
    link: str,
    code: str,
    index: int,
    total: int,
) -> str:
    """Render caption untuk post di Channel Distribusi."""
    auto_config = bot_doc.get("auto_content") or {}
    template = str(auto_config.get("caption_template") or DEFAULT_AUTO_CONTENT_CAPTION).strip()
    footer = str(auto_config.get("footer_text") or DEFAULT_AUTO_CONTENT_FOOTER).strip()
    bot_username = str(bot_doc.get("username") or "").lstrip("@")
    bot_name = str(bot_doc.get("first_name") or bot_doc.get("username") or "FSub")
    date_str = now_app_tz().strftime("%Y-%m-%d %H:%M") + f" {app_timezone_label()}"

    values = {
        "title": title,
        "link": link,
        "code": code,
        "footer": footer,
        "bot_name": html.escape(bot_name),
        "bot_username": html.escape(bot_username),
        "date": date_str,
        "index": str(index),
        "total": str(total),
    }
    out = template
    for placeholder, value in values.items():
        out = out.replace("{" + placeholder + "}", str(value))
    # Bersihkan baris kosong berlebih dari footer kosong
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out


async def run_auto_content_job(
    bot: Bot,
    bot_doc: Dict[str, Any],
    bot_object_id: str,
    trigger: str = "manual",
    batch_limit_override: Optional[int] = None,
    progress_chat_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Proses antrian auto content: buat link FSub + post ke Channel Distribusi.

    Flow:
    1. Ambil media dari auto_content_queue yang belum diproses
    2. Copy media ke Channel Database (storage)
    3. Generate unique code + simpan item
    4. Post media + caption ke Channel Distribusi
    5. Tandai sebagai processed
    """
    auto_config = bot_doc.get("auto_content") or {}
    distribution = auto_config.get("distribution_channel") or {}
    distribution_chat_id = distribution.get("chat_id")
    storage = safe_storage_channel(bot_doc)
    storage_chat_id = storage.get("chat_id")
    bot_username = str(bot_doc.get("username") or "").lstrip("@")
    protect_content = bool(bot_doc.get("protect_content", False))

    if not distribution_chat_id:
        return {"ok": False, "error": "Channel Distribusi belum diset."}

    batch_limit = batch_limit_override or auto_config.get("batch_limit") or runtime_int("auto_content_batch_limit")
    batch_limit = max(1, min(batch_limit, 500))
    delay = auto_config.get("delay") or runtime_float("auto_content_delay")

    # Ambil item yang belum diproses
    query = {"bot_object_id": bot_object_id, "processed": False}
    cursor = db.auto_content_queue.find(query).sort("created_at", 1).limit(batch_limit)
    items = await cursor.to_list(length=batch_limit)

    if not items:
        # Notifikasi owner kalau stok habis (hanya untuk scheduled trigger)
        if trigger == "scheduled":
            owner_id = bot_doc.get("owner_id") or await get_default_owner_id()
            if owner_id:
                with suppress(Exception):
                    await bot.send_message(
                        int(owner_id),
                        f"⚠️ <b>Stok konten habis</b>\n\n"
                        f"Bot @{bot_username} tidak ada konten baru di antrian hari ini.\n"
                        f"Tambahkan media ke source channel agar auto-post bisa jalan besok.",
                        parse_mode="html",
                    )
        return {"ok": True, "message": "Tidak ada konten baru di antrian.", "total_processed": 0, "total_posted": 0, "total_failed": 0}

    # Buat job record
    total = len(items)
    job = {
        "bot_object_id": bot_object_id,
        "bot_id": bot_doc.get("bot_id"),
        "bot_username": bot_username,
        "trigger": trigger,
        "status": "running",
        "total_queued": total,
        "total_processed": 0,
        "total_posted": 0,
        "total_failed": 0,
        "created_at": now_utc(),
    }
    inserted_job = await db.auto_content_jobs.insert_one(job)
    job_id = inserted_job.inserted_id

    posted = failed = 0

    for index, queue_item in enumerate(items, start=1):
        try:
            source_chat_id_item = queue_item.get("source_chat_id")
            source_message_id = queue_item.get("source_message_id")
            caption_text = str(queue_item.get("caption") or queue_item.get("text") or "").strip()
            title = caption_text if caption_text else DEFAULT_AUTO_CONTENT_TITLE

            # 1. Copy ke Channel Database (storage) jika ada
            copied_storage_chat_id = None
            copied_storage_message_id = None
            if storage_chat_id and source_chat_id_item and source_message_id:
                try:
                    copied = await bot.copy_message(
                        chat_id=storage_chat_id,
                        from_chat_id=source_chat_id_item,
                        message_id=source_message_id,
                        protect_content=protect_content,
                    )
                    copied_storage_chat_id = storage_chat_id
                    copied_storage_message_id = copied.message_id
                    mark_storage_post_ignored(storage_chat_id, copied.message_id)
                except TelegramAPIError as exc:
                    logger.warning("Auto content: gagal copy ke storage: %s", exc)

            # 2. Generate FSub link
            code = await generate_unique_code(bot_object_id)
            item = {
                "code": code,
                "bot_object_id": bot_object_id,
                "bot_id": bot_doc.get("bot_id"),
                "bot_username": bot_username,
                "owner_id": int(bot_doc.get("owner_id") or 0),
                "uploader_id": None,
                "uploader_role": "auto_content",
                "content_type": queue_item.get("content_type"),
                "file_id": queue_item.get("file_id"),
                "text": queue_item.get("text"),
                "caption": queue_item.get("caption"),
                "storage_chat_id": copied_storage_chat_id,
                "storage_message_id": copied_storage_message_id,
                "storage_status": "ready" if copied_storage_chat_id else "none",
                "source_chat_id": source_chat_id_item,
                "source_message_id": source_message_id,
                "source_kind": "auto_content",
                "source_refs": [],
                "source_chain": [],
                "origin_external": False,
                "created_at": now_utc(),
            }
            await db.items.insert_one(item)

            link = f"https://t.me/{bot_username}?start={code}"

            # 3. Post ke Channel Distribusi: forward media + caption baru
            rendered_caption = render_auto_content_caption(bot_doc, title, link, code, index, total)

            # Parse tombol dari caption/footer
            caption_payload = parse_bcast_text_and_buttons(rendered_caption)
            post_caption = caption_payload.get("text") or rendered_caption
            post_reply_markup = caption_payload.get("reply_markup")

            # Kirim media ke distribusi channel
            content_type = queue_item.get("content_type")
            file_id = queue_item.get("file_id")

            if content_type == "text":
                await bot.send_message(
                    chat_id=distribution_chat_id,
                    text=post_caption,
                    reply_markup=post_reply_markup,
                    disable_web_page_preview=False,
                )
            elif content_type == "photo" and file_id:
                send_caption = post_caption[:1024] if len(post_caption) > 1024 else post_caption
                await bot.send_photo(distribution_chat_id, file_id, caption=send_caption, reply_markup=post_reply_markup)
            elif content_type == "video" and file_id:
                send_caption = post_caption[:1024] if len(post_caption) > 1024 else post_caption
                await bot.send_video(distribution_chat_id, file_id, caption=send_caption, reply_markup=post_reply_markup)
            elif content_type == "document" and file_id:
                send_caption = post_caption[:1024] if len(post_caption) > 1024 else post_caption
                await bot.send_document(distribution_chat_id, file_id, caption=send_caption, reply_markup=post_reply_markup)
            elif content_type == "audio" and file_id:
                send_caption = post_caption[:1024] if len(post_caption) > 1024 else post_caption
                await bot.send_audio(distribution_chat_id, file_id, caption=send_caption, reply_markup=post_reply_markup)
            elif content_type == "animation" and file_id:
                send_caption = post_caption[:1024] if len(post_caption) > 1024 else post_caption
                await bot.send_animation(distribution_chat_id, file_id, caption=send_caption, reply_markup=post_reply_markup)
            elif file_id:
                # Sticker, voice, video_note — kirim media lalu kirim caption terpisah
                if content_type == "sticker":
                    await bot.send_sticker(distribution_chat_id, file_id, reply_markup=post_reply_markup)
                elif content_type == "voice":
                    await bot.send_voice(distribution_chat_id, file_id, caption=post_caption[:1024] if post_caption else None, reply_markup=post_reply_markup)
                elif content_type == "video_note":
                    await bot.send_video_note(distribution_chat_id, file_id, reply_markup=post_reply_markup)
                if post_caption and content_type in ("sticker", "video_note"):
                    await bot.send_message(chat_id=distribution_chat_id, text=post_caption, reply_markup=post_reply_markup)
            else:
                await bot.send_message(chat_id=distribution_chat_id, text=post_caption, reply_markup=post_reply_markup)

            posted += 1
            logger.debug("Auto content posted: bot=%s code=%s index=%s/%s", bot_username, code, index, total)

        except TelegramAPIError as exc:
            failed += 1
            logger.warning("Auto content post failed: bot=%s index=%s error=%s", bot_username, index, exc)
        except Exception as exc:
            failed += 1
            logger.exception("Auto content unexpected error: bot=%s index=%s", bot_username, index)

        # Tandai sebagai processed (terlepas sukses/gagal agar tidak retry terus)
        await db.auto_content_queue.update_one(
            {"_id": queue_item["_id"]},
            {"$set": {"processed": True, "processed_at": now_utc()}},
        )

        if delay > 0 and index < total:
            await asyncio.sleep(delay)

    # Update job record
    await db.auto_content_jobs.update_one(
        {"_id": job_id},
        {"$set": {
            "status": "done",
            "total_processed": posted + failed,
            "total_posted": posted,
            "total_failed": failed,
            "finished_at": now_utc(),
            "updated_at": now_utc(),
        }},
    )

    # Kirim summary ke owner jika dipanggil dari command
    summary_text = (
        f"✅ <b>Auto Content Selesai</b>\n\n"
        f"Total antrian: <b>{total}</b>\n"
        f"Berhasil: <b>{posted}</b>\n"
        f"Gagal: <b>{failed}</b>\n"
        f"Trigger: <b>{trigger}</b>"
    )
    if progress_chat_id:
        with suppress(TelegramAPIError):
            await bot.send_message(chat_id=progress_chat_id, text=summary_text)

    logger.debug("Auto content job done: bot=%s trigger=%s total=%s posted=%s failed=%s", bot_username, trigger, total, posted, failed)
    return {"ok": True, "message": summary_text, "total_processed": posted + failed, "total_posted": posted, "total_failed": failed}


# =========================
# CONTENT PLAN — BOT CHAIN
# =========================

async def generate_chain_links(
    bot_chain: List[str],
    file_info: Dict[str, Any],
    caption: Optional[str],
    text: Optional[str],
    source_chat_id: Optional[int],
    source_message_id: Optional[int],
) -> Dict[str, Any]:
    """Generate link berantai dari bot terdalam ke bot terluar.

    bot_chain = [bot_id_terdalam, ..., bot_id_terluar]
    Bot terdalam (index 0) menyimpan media asli.
    Bot terluar (index -1) menghasilkan link publik.

    Return: { ok, public_link, chain: [{bot_id, bot_username, code, link}] }
    """
    if not bot_chain:
        return {"ok": False, "error": "Bot chain kosong."}

    chain_results: List[Dict[str, Any]] = []
    prev_link: Optional[str] = None  # link dari bot sebelumnya (lebih dalam)

    for i, bot_oid_str in enumerate(bot_chain):
        # Ambil bot doc
        try:
            oid = ObjectId(bot_oid_str)
        except Exception:
            return {"ok": False, "error": f"Bot ID tidak valid: {bot_oid_str}"}

        bot_doc = await db.bots.find_one({"_id": oid})
        if not bot_doc:
            return {"ok": False, "error": f"Bot tidak ditemukan: {bot_oid_str}"}

        bot_username = str(bot_doc.get("username") or "").lstrip("@")
        if not bot_username:
            return {"ok": False, "error": f"Bot belum punya username: {bot_oid_str}"}

        bot_object_id = str(bot_doc["_id"])
        storage = safe_storage_channel(bot_doc)
        storage_chat_id = storage.get("chat_id")
        protect_content = bool(bot_doc.get("protect_content", False))

        # Untuk bot terdalam: simpan media asli
        # Untuk bot lainnya: simpan link dari bot sebelumnya sebagai text
        is_deepest = (i == 0)

        if is_deepest:
            # Bot terdalam — simpan media asli
            item_content_type = file_info.get("content_type", "text")
            item_file_id = file_info.get("file_id")
            item_text = text
            item_caption = caption
            item_storage_chat_id = None
            item_storage_message_id = None
            item_storage_status = "none"

            # Copy ke storage kalau ada
            if storage_chat_id and source_chat_id and source_message_id and bot_doc.get("token"):
                try:
                    temp_bot = Bot(bot_doc["token"], default=DefaultBotProperties(parse_mode=ParseMode.HTML))
                    try:
                        copied = await temp_bot.copy_message(
                            chat_id=storage_chat_id,
                            from_chat_id=source_chat_id,
                            message_id=source_message_id,
                            protect_content=protect_content,
                        )
                        item_storage_chat_id = storage_chat_id
                        item_storage_message_id = copied.message_id
                        item_storage_status = "ready"
                        mark_storage_post_ignored(storage_chat_id, copied.message_id)
                    finally:
                        with suppress(Exception):
                            await temp_bot.session.close()
                except (TelegramAPIError, Exception) as exc:
                    logger.warning("Chain: gagal copy ke storage bot terdalam: %s", exc)
        else:
            # Bot lainnya — isi konten dengan link dari bot sebelumnya
            item_content_type = "text"
            item_file_id = None
            item_text = prev_link  # link bot sebelumnya
            item_caption = None
            item_storage_chat_id = None
            item_storage_message_id = None
            item_storage_status = "none"

        # Generate kode unik
        code = await generate_unique_code(bot_object_id)

        item = {
            "code": code,
            "bot_object_id": bot_object_id,
            "bot_id": bot_doc.get("bot_id"),
            "bot_username": bot_username,
            "owner_id": int(bot_doc.get("owner_id") or 0),
            "uploader_id": None,
            "uploader_role": "content_plan_chain",
            "content_type": item_content_type,
            "file_id": item_file_id,
            "text": item_text,
            "caption": item_caption,
            "storage_chat_id": item_storage_chat_id,
            "storage_message_id": item_storage_message_id,
            "storage_status": item_storage_status,
            "source_chat_id": source_chat_id if is_deepest else None,
            "source_message_id": source_message_id if is_deepest else None,
            "source_kind": "content_plan_chain",
            "chain_depth": i,
            "chain_total": len(bot_chain),
            "source_refs": [],
            "source_chain": [],
            "origin_external": False,
            "created_at": now_utc(),
        }

        await db.items.insert_one(item)
        link = f"https://t.me/{bot_username}?start={code}"
        prev_link = link

        chain_results.append({
            "bot_id": bot_object_id,
            "bot_username": bot_username,
            "code": code,
            "link": link,
            "depth": i,
        })

    # Link terluar = link dari bot terakhir di chain
    public_link = prev_link
    return {
        "ok": True,
        "public_link": public_link,
        "chain": chain_results,
    }


async def pick_thumbnail_caption(plan_id: str) -> Optional[Dict[str, Any]]:
    """Ambil 1 thumbnail+caption yang belum pernah dipakai (random). Tandai sebagai used.

    Anti-duplikat: sekali dipakai, tidak akan terpilih lagi.
    Kalau semua sudah terpakai DAN plan punya setting recycle_thumbnails=True,
    reset semua jadi unused dan mulai ulang dari awal.
    """
    # Ambil semua yang belum dipakai
    unused = await db.content_thumbnails.find(
        {"plan_id": plan_id, "used": False}
    ).to_list(length=1000)

    if not unused:
        # Cek apakah plan ini punya setting recycle
        plan = await db.content_plans.find_one({"_id": ObjectId(plan_id)})
        recycle = bool((plan or {}).get("recycle_thumbnails", True))
        if recycle:
            # Reset semua thumbnail jadi unused
            result = await db.content_thumbnails.update_many(
                {"plan_id": plan_id, "used": True},
                {"$set": {"used": False, "used_at": None}},
            )
            if result.modified_count > 0:
                logger.info("Content plan %s: recycled %d thumbnails.", plan_id, result.modified_count)
                # Ambil ulang setelah reset
                unused = await db.content_thumbnails.find(
                    {"plan_id": plan_id, "used": False}
                ).to_list(length=1000)

    if not unused:
        return None

    # Random pick
    import random
    pick = random.choice(unused)

    # Tandai sebagai used
    await db.content_thumbnails.update_one(
        {"_id": pick["_id"]},
        {"$set": {"used": True, "used_at": now_utc()}},
    )

    return pick


async def pick_media_from_queue(plan_id: str) -> Optional[Dict[str, Any]]:
    """Ambil 1 media dari antrian yang belum diproses. Anti-duplikat via processed flag."""
    item = await db.content_plan_queue.find_one_and_update(
        {"plan_id": plan_id, "processed": False},
        {"$set": {"processed": True, "processed_at": now_utc()}},
        sort=[("created_at", 1)],
    )
    return item


async def run_content_plan_job(
    plan: Dict[str, Any],
    trigger: str = "manual",
    batch_limit_override: Optional[int] = None,
) -> Dict[str, Any]:
    """Proses antrian content plan: generate chain link + post ke Channel Distribusi."""
    plan_id = str(plan["_id"])
    bot_chain = plan.get("bot_chain") or []
    distribution = plan.get("distribution_channel") or {}
    distribution_chat_id = distribution.get("chat_id")
    caption_template = str(plan.get("caption_template") or DEFAULT_AUTO_CONTENT_CAPTION).strip()
    footer_text = str(plan.get("footer_text") or "").strip()

    # Multi-channel distribusi
    multi_channels = plan.get("distribution_channels") or []
    # Kalau multi_channels ada, pakai itu. Kalau tidak, fallback ke single distribution_channel.
    if not multi_channels and distribution_chat_id:
        multi_channels = [{"chat_id": distribution_chat_id}]

    if not bot_chain:
        return {"ok": False, "error": "Bot chain kosong."}
    if not multi_channels:
        return {"ok": False, "error": "Channel Distribusi belum diset."}

    # Bot terluar (index -1) dipakai untuk post ke distribusi
    outer_bot_id = bot_chain[-1]
    try:
        outer_oid = ObjectId(outer_bot_id)
    except Exception:
        return {"ok": False, "error": "Bot terluar ID tidak valid."}

    outer_bot_doc = await db.bots.find_one({"_id": outer_oid})
    if not outer_bot_doc:
        return {"ok": False, "error": "Bot terluar tidak ditemukan."}

    outer_bot_username = str(outer_bot_doc.get("username") or "").lstrip("@")
    outer_bot = Bot(outer_bot_doc["token"], default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    batch_limit = batch_limit_override or plan.get("batch_limit") or runtime_int("auto_content_batch_limit")
    batch_limit = max(1, min(batch_limit, 500))
    # Batch = per channel. Total media yang diambil = batch × jumlah channel.
    num_channels = max(1, len(multi_channels))
    total_batch = batch_limit * num_channels
    delay = runtime_float("auto_content_delay")

    # Ambil antrian yang belum diproses
    query = {"plan_id": plan_id, "processed": False}
    cursor = db.content_plan_queue.find(query).sort("created_at", 1).limit(total_batch)
    items = await cursor.to_list(length=total_batch)

    if not items:
        return {"ok": True, "message": "Tidak ada konten baru di antrian.", "total_processed": 0, "total_posted": 0, "total_failed": 0}

    total = len(items)
    # Buat job record
    job = {
        "plan_id": plan_id,
        "plan_name": plan.get("name", ""),
        "trigger": trigger,
        "status": "running",
        "total_queued": total,
        "total_processed": 0,
        "total_posted": 0,
        "total_failed": 0,
        "created_at": now_utc(),
    }
    inserted_job = await db.content_plan_jobs.insert_one(job)
    job_id = inserted_job.inserted_id

    posted = failed = 0
    last_error = ""

    try:
        for index, queue_item in enumerate(items, start=1):
            try:
                # Round-robin: setiap item masuk ke channel berbeda
                channel_idx = (index - 1) % len(multi_channels)
                target_channel = multi_channels[channel_idx]
                target_chat_id = target_channel.get("chat_id") or distribution_chat_id
                # Per-channel overrides (kalau ada)
                channel_rich_template = str(target_channel.get("rich_message_template") or "").strip()
                channel_buttons = target_channel.get("buttons") or plan.get("buttons") or []

                file_info = {
                    "content_type": queue_item.get("content_type"),
                    "file_id": queue_item.get("file_id"),
                }
                caption = queue_item.get("caption")
                text = queue_item.get("text")
                source_chat_id = queue_item.get("source_chat_id")
                source_message_id = queue_item.get("source_message_id")
                caption_text = str(caption or text or "").strip()
                title = caption_text if caption_text else DEFAULT_AUTO_CONTENT_TITLE

                # Generate chain links
                chain_result = await generate_chain_links(
                    bot_chain=bot_chain,
                    file_info=file_info,
                    caption=caption,
                    text=text,
                    source_chat_id=source_chat_id,
                    source_message_id=source_message_id,
                )

                if not chain_result.get("ok"):
                    failed += 1
                    last_error = chain_result.get("error", "Chain generation failed")
                    logger.error("Content plan chain failed: plan=%s index=%s error=%s", plan_id, index, last_error)
                    await db.content_plan_queue.update_one(
                        {"_id": queue_item["_id"]},
                        {"$set": {"processed": True, "processed_at": now_utc(), "error": last_error}},
                    )
                    continue

                public_link = chain_result["public_link"]

                # Ambil thumbnail+caption dari pool (anti-duplikat)
                thumb_pair = await pick_thumbnail_caption(plan_id)
                if thumb_pair:
                    # Pakai thumbnail+caption dari pool
                    post_title = str(thumb_pair.get("caption") or title)
                    thumb_file_id = thumb_pair.get("file_id")
                    # Cek sisa stok — alert kalau hampir habis
                    if index == 1:
                        remaining = await db.content_thumbnails.count_documents({"plan_id": plan_id, "used": False, "file_id": {"$ne": ""}})
                        if remaining <= 5 and remaining > 0:
                            owner_id_notify = int(outer_bot_doc.get("owner_id") or 0)
                            if owner_id_notify:
                                with suppress(TelegramAPIError):
                                    await outer_bot.send_message(
                                        owner_id_notify,
                                        f"📉 <b>Thumbnail hampir habis!</b>\n\n"
                                        f"Plan: <b>{plan.get('name', '')}</b>\n"
                                        f"Sisa: <b>{remaining}</b> thumbnail tersedia.\n"
                                        f"Upload lagi di panel sebelum habis.",
                                    )
                else:
                    # Pool habis — fallback ke caption dari media asli, tanpa thumbnail
                    post_title = title
                    thumb_file_id = None
                    # Kirim notifikasi ke owner bahwa pool habis
                    if index == 1:  # Hanya kirim 1x per job, bukan per item
                        owner_id_notify = int(outer_bot_doc.get("owner_id") or 0)
                        if owner_id_notify:
                            with suppress(TelegramAPIError):
                                await outer_bot.send_message(
                                    owner_id_notify,
                                    f"⚠️ <b>Pool thumbnail habis!</b>\n\n"
                                    f"Plan: <b>{plan.get('name', '')}</b>\n"
                                    f"Upload thumbnail+caption baru di panel website.\n\n"
                                    f"Konten tetap dipost tanpa thumbnail (teks saja).",
                                )

                # Render caption untuk post distribusi
                rendered_caption = caption_template
                values = {
                    "title": post_title,
                    "link": public_link,
                    "code": chain_result["chain"][-1]["code"] if chain_result["chain"] else "",
                    "footer": footer_text,
                    "bot_name": str(outer_bot_doc.get("first_name") or outer_bot_username),
                    "bot_username": outer_bot_username,
                    "date": now_app_tz().strftime("%Y-%m-%d %H:%M") + f" {app_timezone_label()}",
                    "index": str(index),
                    "total": str(total),
                    "chain_depth": str(len(bot_chain)),
                }
                for k, v in values.items():
                    rendered_caption = rendered_caption.replace("{" + k + "}", str(v))
                rendered_caption = re.sub(r"\n{3,}", "\n\n", rendered_caption).strip()

                caption_payload = parse_bcast_text_and_buttons(rendered_caption)
                post_caption = caption_payload.get("text") or rendered_caption
                post_reply_markup = caption_payload.get("reply_markup")

                # Post ke Channel Distribusi menggunakan bot terluar.
                # Catatan: post di Channel Distribusi adalah post promo (thumbnail + link)
                # yang memang harus bisa di-forward/disebar. protect_content hanya berlaku
                # untuk konten asli yang dikirim ke user lewat link FSub, bukan post promo ini.

                # Cek apakah plan pakai Rich Message (colored buttons)
                # Pakai per-channel buttons/template kalau ada, fallback ke plan-level
                active_buttons = channel_buttons if channel_buttons else (plan.get("buttons") or [])
                plan_use_rich = bool(plan.get("use_rich_message", False))
                active_rich_template = channel_rich_template if channel_rich_template else str(plan.get("rich_message_template") or "").strip()
                # Pakai target_chat_id (bukan distribution_chat_id global)
                active_chat_id = int(target_chat_id) if target_chat_id else distribution_chat_id

                if plan_use_rich and active_buttons:
                    # Mode Rich Message: kirim via sendRichMessage dengan colored buttons
                    # Pakai per-channel rich template kalau ada, fallback ke plan-level
                    rich_template = active_rich_template

                    # Download thumbnail ke lokal untuk embed di Rich Message
                    photo_html = ""
                    if thumb_file_id:
                        local_path = await download_telegram_file_to_local(outer_bot_doc["token"], thumb_file_id)
                        if local_path:
                            photo_url = f"{WEBHOOK_BASE_URL}/uploads/{local_path}"
                            photo_html = f'<img src="{photo_url}"/>'

                    if rich_template:
                        # Render variabel di template HTML
                        rich_html = rich_template
                        for k, v in values.items():
                            rich_html = rich_html.replace("{" + k + "}", str(v))
                        # Tambah foto di awal kalau ada
                        if photo_html and "<img" not in rich_html:
                            rich_html = photo_html + "\n" + rich_html
                        rich_html = re.sub(r"\n{3,}", "\n\n", rich_html).strip()
                    else:
                        rich_html = photo_html + "\n" + (f"<b>{post_caption}</b>" if not post_caption.startswith("<") else post_caption)
                        rich_html = rich_html.strip()
                    rich_result = await send_rich_message(
                        outer_bot_doc["token"],
                        active_chat_id,
                        rich_html,
                        active_buttons,
                    )
                    if not rich_result.get("ok"):
                        # Fallback ke send biasa kalau rich message gagal
                        err_code = rich_result.get("error_code")
                        err_desc = rich_result.get("description", "")
                        logger.error("sendRichMessage FAILED: channel=%s index=%s error_code=%s description=%s",
                                     active_chat_id, index, err_code, err_desc[:300])
                        # Kalau channel tidak ditemukan / bot bukan member → skip item ini, jangan crash
                        if err_code == 400 and "chat not found" in str(err_desc).lower():
                            logger.warning("Channel %s not found, skipping item %s", active_chat_id, index)
                            failed += 1
                            last_error = f"Channel {active_chat_id} not found"
                        else:
                            try:
                                if thumb_file_id:
                                    send_caption = post_caption[:1024] if len(post_caption) > 1024 else post_caption
                                    await outer_bot.send_photo(
                                        active_chat_id, thumb_file_id,
                                        caption=send_caption,
                                        reply_markup=post_reply_markup,
                                    )
                                else:
                                    await outer_bot.send_message(
                                        active_chat_id, post_caption,
                                        reply_markup=post_reply_markup,
                                        disable_web_page_preview=True,
                                    )
                            except TelegramAPIError as _fallback_exc:
                                logger.warning("Fallback send also failed: channel=%s error=%s", active_chat_id, _fallback_exc)
                                failed += 1
                                last_error = f"TelegramAPI fallback: {_fallback_exc}"
                elif thumb_file_id:
                    # Ada thumbnail dari pool → kirim sebagai foto + caption
                    send_caption = post_caption[:1024] if len(post_caption) > 1024 else post_caption
                    await outer_bot.send_photo(
                        active_chat_id, thumb_file_id,
                        caption=send_caption,
                        reply_markup=post_reply_markup,
                    )
                else:
                    # Tidak ada thumbnail → kirim teks saja
                    await outer_bot.send_message(
                        active_chat_id, post_caption,
                        reply_markup=post_reply_markup,
                        disable_web_page_preview=True,
                    )

                posted += 1
                logger.debug("Content plan posted: plan=%s index=%s/%s chain=%s public_link=%s", plan_id, index, total, len(bot_chain), public_link)

                # === MIRROR: copy konten yang sama ke mirror channels ===
                mirror_channels = plan.get("mirror_channels") or []
                if mirror_channels:
                    for mirror in mirror_channels:
                        # Support both: chat_id (singular) dan chat_ids (array)
                        chat_ids_raw = mirror.get("chat_ids") or []
                        if not chat_ids_raw and mirror.get("chat_id"):
                            chat_ids_raw = [mirror.get("chat_id")]

                        mirror_buttons = mirror.get("buttons") or []
                        mirror_use_rich = bool(mirror.get("use_rich_message", False))
                        mirror_rich_template = str(mirror.get("rich_message_template") or "").strip()
                        mirror_caption_template = str(mirror.get("caption_template") or "").strip()

                        for raw_id in chat_ids_raw:
                            try:
                                mirror_chat_id = int(raw_id)
                            except (ValueError, TypeError):
                                continue

                            # Opsi A: tiap mirror channel ambil thumbnail berbeda dari pool
                            mirror_thumb_pair = await pick_thumbnail_caption(plan_id)
                            if mirror_thumb_pair:
                                mirror_thumb_file_id = mirror_thumb_pair.get("file_id")
                                mirror_post_title = str(mirror_thumb_pair.get("caption") or post_title)
                            else:
                                # Pool habis — fallback ke thumbnail utama item ini
                                mirror_thumb_file_id = thumb_file_id
                                mirror_post_title = post_title

                            # Render dan kirim per channel
                            if mirror_use_rich and mirror_buttons:
                                # Rich Message mode untuk mirror
                                if mirror_rich_template:
                                    mirror_html = mirror_rich_template
                                    for k, v in {**values, "title": mirror_post_title}.items():
                                        mirror_html = mirror_html.replace("{" + k + "}", str(v))
                                else:
                                    mirror_html = f"<b>{mirror_post_title}</b>\n\n{public_link}"

                                # Download thumbnail mirror ke lokal
                                mirror_photo_html = ""
                                if mirror_thumb_file_id:
                                    m_local = await download_telegram_file_to_local(outer_bot_doc["token"], mirror_thumb_file_id)
                                    if m_local:
                                        mirror_photo_html = f'<img src="{WEBHOOK_BASE_URL}/uploads/{m_local}"/>'

                                if mirror_photo_html and "<img" not in mirror_html:
                                    mirror_html = mirror_photo_html + "\n" + mirror_html

                                with suppress(Exception):
                                    await send_rich_message(outer_bot_doc["token"], mirror_chat_id, mirror_html.strip(), mirror_buttons)
                            else:
                                # Mode biasa: send_photo dengan caption template
                                if mirror_caption_template:
                                    m_caption = mirror_caption_template
                                    for k, v in {**values, "title": mirror_post_title}.items():
                                        m_caption = m_caption.replace("{" + k + "}", str(v))
                                else:
                                    m_caption = post_caption

                                m_caption = m_caption[:1024]
                                if mirror_thumb_file_id:
                                    with suppress(Exception):
                                        await outer_bot.send_photo(mirror_chat_id, mirror_thumb_file_id, caption=m_caption)
                                else:
                                    with suppress(Exception):
                                        await outer_bot.send_message(mirror_chat_id, m_caption, disable_web_page_preview=True)

                            await asyncio.sleep(0.5)  # Delay antar mirror agar tidak flood

                # === MIRROR REGISTRY: kirim ke channel yang ter-register via /mirror ===
                registry_group_id = outer_bot_doc.get("group_id") or (plan.get("group_id") or "")
                if not registry_group_id:
                    # Coba ambil dari bot terluar
                    registry_group_id = outer_bot_doc.get("group_id") or ""
                if registry_group_id and thumb_file_id:
                    registered_mirrors = await db.mirror_registry.find({"group_id": registry_group_id}).to_list(length=200)
                    # Exclude channel yang sudah ada di distribution_channels dan mirror_channels manual
                    already_posted = set()
                    for ch in multi_channels:
                        with suppress(Exception):
                            already_posted.add(int(ch.get("chat_id", 0)))
                    for m in (plan.get("mirror_channels") or []):
                        for cid in (m.get("chat_ids") or []):
                            with suppress(Exception):
                                already_posted.add(int(cid))
                        if m.get("chat_id"):
                            with suppress(Exception):
                                already_posted.add(int(m["chat_id"]))

                    for reg in registered_mirrors:
                        reg_chat_id = reg.get("chat_id")
                        if not reg_chat_id or int(reg_chat_id) in already_posted:
                            continue
                        # Opsi A: tiap registry channel ambil thumbnail berbeda dari pool
                        reg_thumb_pair = await pick_thumbnail_caption(plan_id)
                        if reg_thumb_pair:
                            reg_thumb_file_id = reg_thumb_pair.get("file_id")
                        else:
                            # Pool habis — fallback ke thumbnail utama item ini
                            reg_thumb_file_id = thumb_file_id
                        # Kirim dengan Rich Message: foto + caption dari pool + link + buttons
                        plan_buttons_for_mirror = plan.get("buttons") or []
                        # Ambil caption dari thumbnail pool untuk registry mirror (bukan hardcoded)
                        reg_caption_text = str(reg_thumb_pair.get("caption") if reg_thumb_pair else post_title)
                        if plan_use_rich and plan_buttons_for_mirror:
                            # Gunakan rich template plan kalau ada, fallback ke caption pool
                            if active_rich_template:
                                mirror_reg_html = active_rich_template
                                for k, v in {**values, "title": reg_caption_text}.items():
                                    mirror_reg_html = mirror_reg_html.replace("{" + k + "}", str(v))
                            else:
                                mirror_reg_html = f"<b>{reg_caption_text}</b>\n\n{public_link}"
                            # Download thumbnail registry ke lokal
                            mirror_reg_photo = ""
                            if reg_thumb_file_id:
                                reg_local = await download_telegram_file_to_local(outer_bot_doc["token"], reg_thumb_file_id)
                                if reg_local:
                                    mirror_reg_photo = f'<img src="{WEBHOOK_BASE_URL}/uploads/{reg_local}"/>'
                            if mirror_reg_photo and "<img" not in mirror_reg_html:
                                mirror_reg_html = mirror_reg_photo + "\n" + mirror_reg_html
                            with suppress(Exception):
                                await send_rich_message(outer_bot_doc["token"], int(reg_chat_id), mirror_reg_html.strip(), plan_buttons_for_mirror)
                        else:
                            # Fallback tanpa rich: foto + caption dari pool
                            reg_rendered_caption = caption_template
                            for k, v in {**values, "title": reg_caption_text}.items():
                                reg_rendered_caption = reg_rendered_caption.replace("{" + k + "}", str(v))
                            reg_rendered_caption = re.sub(r"\n{3,}", "\n\n", reg_rendered_caption).strip()
                            if reg_thumb_file_id:
                                with suppress(Exception):
                                    await outer_bot.send_photo(int(reg_chat_id), reg_thumb_file_id, caption=reg_rendered_caption[:1024])
                            else:
                                with suppress(Exception):
                                    await outer_bot.send_message(int(reg_chat_id), reg_rendered_caption, disable_web_page_preview=True)
                        await asyncio.sleep(0.5)

            except TelegramAPIError as exc:
                failed += 1
                last_error = f"TelegramAPI: {exc}"
                logger.error("Content plan post failed: plan=%s index=%s error=%s", plan_id, index, exc)
            except Exception as exc:
                failed += 1
                last_error = f"Unexpected: {exc}"
                logger.error("Content plan unexpected error: plan=%s index=%s error=%s", plan_id, index, exc, exc_info=True)

            # Tandai processed
            await db.content_plan_queue.update_one(
                {"_id": queue_item["_id"]},
                {"$set": {"processed": True, "processed_at": now_utc()}},
            )

            if delay > 0 and index < total:
                await asyncio.sleep(delay)

    finally:
        with suppress(Exception):
            await outer_bot.session.close()

    # Update job record
    await db.content_plan_jobs.update_one(
        {"_id": job_id},
        {"$set": {
            "status": "done",
            "total_processed": posted + failed,
            "total_posted": posted,
            "total_failed": failed,
            "finished_at": now_utc(),
        }},
    )

    summary = (
        f"✅ <b>Buat Konten Selesai</b> — {plan.get('name', '')}\n\n"
        f"Total: <b>{total}</b> | Berhasil: <b>{posted}</b> | Gagal: <b>{failed}</b>"
    )
    logger.debug("Content plan job done: plan=%s trigger=%s total=%s posted=%s failed=%s", plan_id, trigger, total, posted, failed)
    return {"ok": True, "message": summary, "total_processed": posted + failed, "total_posted": posted, "total_failed": failed, "last_error": last_error}


async def _content_plan_scheduler():
    """Background scheduler: jalankan content plan sesuai jadwal masing-masing.

    Support multi-schedule: kalau plan punya field 'schedules' (list),
    setiap entry dijalankan di jam masing-masing dengan batch sendiri.
    Kalau 'schedules' kosong, fallback ke schedule_hour/schedule_minute tunggal.
    """
    while True:
        try:
            if db is None:
                await asyncio.sleep(60)
                continue

            now = now_app_tz()
            today = now.strftime("%Y-%m-%d")

            plans = await db.content_plans.find({"enabled": True}).to_list(length=100)
            for plan in plans:
                plan_id = str(plan["_id"])
                schedules = plan.get("schedules") or []

                if schedules:
                    # Multi-schedule mode
                    for idx, sched in enumerate(schedules):
                        target_hour = int(sched.get("hour", 6))
                        target_minute = int(sched.get("minute", 0))
                        sched_batch = int(sched.get("batch", 1))

                        # Hanya jalan tepat di menit jadwal (window ±1 menit), bukan setiap menit setelahnya
                        at_schedule = (now.hour == target_hour and abs(now.minute - target_minute) <= 1)
                        if at_schedule:
                            flag_id = f"cp_{plan_id}_{today}_s{idx}"
                            flag = await db.auto_content_flags.find_one({"_id": flag_id})
                            if not flag:
                                logger.info("Content plan scheduler: running plan '%s' schedule #%d (%02d:%02d batch=%d)",
                                            plan.get("name"), idx, target_hour, target_minute, sched_batch)
                                # Pasang flag DULU sebelum jalankan job, cegah dobel kalau restart
                                await db.auto_content_flags.update_one(
                                    {"_id": flag_id},
                                    {"$set": {"done": True, "at": now_utc()}},
                                    upsert=True,
                                )
                                try:
                                    await run_content_plan_job(plan, trigger="scheduled", batch_limit_override=sched_batch)
                                except Exception as exc:
                                    logger.exception("Content plan scheduler error: plan=%s schedule=%d error=%s", plan_id, idx, exc)
                                await asyncio.sleep(2)
                else:
                    # Single schedule (legacy/fallback)
                    target_hour = plan.get("schedule_hour")
                    target_minute = plan.get("schedule_minute")
                    if target_hour is None:
                        target_hour = runtime_int("auto_content_hour")
                    if target_minute is None:
                        target_minute = runtime_int("auto_content_minute")
                    target_hour = int(target_hour)
                    target_minute = int(target_minute)

                    # Hanya jalan tepat di menit jadwal (window ±1 menit)
                    at_schedule = (now.hour == target_hour and abs(now.minute - target_minute) <= 1)
                    if at_schedule:
                        flag_id = f"cp_{plan_id}_{today}"
                        flag = await db.auto_content_flags.find_one({"_id": flag_id})
                        if not flag:
                            logger.info("Content plan scheduler: running plan '%s'", plan.get("name"))
                            # Pasang flag DULU sebelum jalankan job, cegah dobel kalau restart
                            await db.auto_content_flags.update_one(
                                {"_id": flag_id},
                                {"$set": {"done": True, "at": now_utc()}},
                                upsert=True,
                            )
                            try:
                                await run_content_plan_job(plan, trigger="scheduled")
                            except Exception as exc:
                                logger.exception("Content plan scheduler error: plan=%s error=%s", plan_id, exc)
                            await asyncio.sleep(2)

            await asyncio.sleep(60)

        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception("Content plan scheduler error: %s", exc)
            await asyncio.sleep(60)


_content_plan_scheduler_task: Optional[asyncio.Task] = None


async def _auto_content_scheduler():
    """Background scheduler: jalankan auto content harian untuk semua bot yang aktif."""
    while True:
        try:
            if db is None:
                await asyncio.sleep(60)
                continue

            now = now_app_tz()
            today = now.strftime("%Y-%m-%d")

            # Ambil jam/menit dari runtime settings
            target_hour = runtime_int("auto_content_hour")
            target_minute = runtime_int("auto_content_minute")

            # Cek apakah sudah lewat jam target
            if now.hour > target_hour or (now.hour == target_hour and now.minute >= target_minute):
                # Cek flag hari ini
                flag = await db.auto_content_flags.find_one({"_id": today})
                if not flag:
                    logger.info("Auto content scheduler: running daily job at %02d:%02d...", now.hour, now.minute)

                    # Ambil semua bot yang punya auto_content enabled
                    bots = await db.bots.find({
                        "auto_content.enabled": True,
                        "is_running": True,
                    }).to_list(length=100)

                    for bot_doc in bots:
                        bot_oid = str(bot_doc["_id"])
                        try:
                            bot = await get_bot_instance(bot_doc)
                            try:
                                await run_auto_content_job(bot, bot_doc, bot_oid, trigger="scheduled")
                            finally:
                                with suppress(Exception):
                                    await bot.session.close()
                        except Exception as exc:
                            logger.exception("Auto content scheduler error for bot %s: %s", bot_doc.get("username"), exc)
                        await asyncio.sleep(2)

                    # Set flag
                    await db.auto_content_flags.update_one(
                        {"_id": today},
                        {"$set": {"done": True, "at": now_utc()}},
                        upsert=True,
                    )
                    logger.info("Auto content scheduler: daily job done for %d bots.", len(bots))

                # Sudah selesai hari ini, tunggu besok
                from datetime import timedelta
                tomorrow = now.replace(hour=0, minute=5, second=0, microsecond=0) + timedelta(days=1)
                wait = (tomorrow - now).total_seconds()
                await asyncio.sleep(max(wait, 60))
                continue

            # Belum waktunya, tunggu
            await asyncio.sleep(60)

        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception("Auto content scheduler error: %s", exc)
            await asyncio.sleep(60)


_auto_content_scheduler_task: Optional[asyncio.Task] = None


def create_dispatcher(bot_object_id: str) -> Dispatcher:

    router = Router()

    @router.message(CommandStart())
    async def on_start(message: Message):
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            await message.answer("Bot belum terdaftar di panel.")
            return
        track_bot_user_from_message(message, bot_doc, bot_object_id)

        args = ""
        if message.text:
            parts = message.text.split(maxsplit=1)
            if len(parts) > 1:
                args = parts[1].strip()

        if bool(bot_doc.get("maintenance_mode", False)) and not is_allowed_panel_admin(bot_doc, message.from_user.id if message.from_user else None):
            payload = render_maintenance_payload(bot_doc, user=message.from_user)
            await message.answer(
                payload["text"],
                reply_markup=payload.get("reply_markup"),
                disable_web_page_preview=bool(get_bot_performance_settings(bot_doc).get("disable_link_preview", True)),
            )
            logger.debug("Maintenance mode blocked user: bot=%s user=%s", bot_doc.get("username"), message.from_user.id if message.from_user else None)
            return

        if not args:
            await message.answer(
                start_menu_text(bot_doc, message.from_user),
                reply_markup=build_start_menu_keyboard(bot_doc),
                disable_web_page_preview=bool(get_bot_performance_settings(bot_doc).get("disable_link_preview", True)),
            )
            return

        required_channels = list(bot_doc.get("required_channels", []) or [])
        bot_oid = str(bot_doc.get("_id"))
        perf = get_bot_performance_settings(bot_doc)
        fast_join_prompt = bool(perf.get("fast_join_prompt", FAST_JOIN_PROMPT))
        smart_fast_join_check = bool(perf.get("smart_fast_join_check", SMART_FAST_JOIN_CHECK))
        disable_link_preview = bool(perf.get("disable_link_preview", True))

        # Paralel: ambil item + cek join cache bersamaan untuk hemat waktu.
        item_task = asyncio.ensure_future(find_item_for_bot(args, bot_doc))
        join_verified_task = asyncio.ensure_future(has_join_verification(bot_doc, message.from_user.id)) if required_channels else None

        item = await item_task
        if not item:
            await message.answer(
                render_custom_text(bot_doc, "invalid_code_message", user=message.from_user),
                disable_web_page_preview=disable_link_preview,
            )
            return

        join_already_verified = (await join_verified_task) if join_verified_task else False

        # Smart fast join mode:
        # Tetap cepat, tapi jangan tampilkan tombol join kalau user sebenarnya sudah join.
        # Cek channel wajib dilakukan paralel dengan timeout pendek; jika sudah join semua, konten langsung dikirim.
        if required_channels and fast_join_prompt and not join_already_verified:
            if smart_fast_join_check:
                missing_fast = await user_joined_all(message.bot, bot_doc, message.from_user.id)
                if missing_fast:
                    asyncio.create_task(clear_join_verified(bot_oid, message.from_user.id))
                    await message.answer(
                        render_custom_text(bot_doc, "join_required_message", user=message.from_user),
                        reply_markup=build_join_keyboard(missing_fast, args),
                        disable_web_page_preview=disable_link_preview,
                    )
                    logger.debug("Smart join prompt shown: bot=%s code=%s missing=%s user=%s", bot_doc.get("username"), args, len(missing_fast), message.from_user.id)
                    return

                asyncio.create_task(mark_join_verified(bot_oid, message.from_user.id, bot_doc))
                await send_item_to_user(message.bot, message, item, protect_content=bool(bot_doc.get("protect_content", False)), bot_doc=bot_doc)
                logger.debug("Smart join passed, content sent directly: bot=%s code=%s user=%s", bot_doc.get("username"), args, message.from_user.id)
                return

            await message.answer(
                render_custom_text(bot_doc, "join_required_message", user=message.from_user),
                reply_markup=build_join_keyboard(required_channels, args),
                disable_web_page_preview=disable_link_preview,
            )
            logger.debug("Fast join prompt shown: bot=%s code=%s user=%s", bot_doc.get("username"), args, message.from_user.id)
            return

        if required_channels and join_already_verified:
            await send_item_to_user(message.bot, message, item, protect_content=bool(bot_doc.get("protect_content", False)), bot_doc=bot_doc)
            logger.debug("Permanent join cache hit, content sent directly: bot=%s code=%s user=%s", bot_doc.get("username"), args, message.from_user.id)
            return

        missing = await user_joined_all(message.bot, bot_doc, message.from_user.id)
        if missing:
            asyncio.create_task(clear_join_verified(bot_oid, message.from_user.id))
            await message.answer(
                render_custom_text(bot_doc, "join_required_message", user=message.from_user),
                reply_markup=build_join_keyboard(missing, args),
                disable_web_page_preview=disable_link_preview,
            )
            logger.debug("User missing required channel: bot=%s code=%s user=%s", bot_doc.get("username"), args, message.from_user.id)
            return

        if required_channels:
            asyncio.create_task(mark_join_verified(bot_oid, message.from_user.id, bot_doc))
        await send_item_to_user(message.bot, message, item, protect_content=bool(bot_doc.get("protect_content", False)), bot_doc=bot_doc)

    @router.callback_query(F.data == "fsub_help")
    async def on_fsub_help(callback: CallbackQuery):
        await callback.answer()
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if bot_doc:
            track_bot_user_from_callback(callback, bot_doc, bot_object_id)
        disable_link_preview = bool(get_bot_performance_settings(bot_doc or {}).get("disable_link_preview", True))
        await callback.message.answer(
            render_custom_text(bot_doc or {}, "help_message", user=callback.from_user),
            disable_web_page_preview=disable_link_preview,
        )

    @router.callback_query(F.data.startswith("checkjoin:"))
    async def on_check_join(callback: CallbackQuery):
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            await callback.answer("Bot belum terdaftar di panel.", show_alert=True)
            return
        track_bot_user_from_callback(callback, bot_doc, bot_object_id)
        disable_link_preview = bool(get_bot_performance_settings(bot_doc).get("disable_link_preview", True))

        if bool(bot_doc.get("maintenance_mode", False)) and not is_allowed_panel_admin(bot_doc, callback.from_user.id if callback.from_user else None):
            await callback.answer("Bot sedang maintenance.", show_alert=True)
            payload = render_maintenance_payload(bot_doc, user=callback.from_user)
            with suppress(TelegramAPIError, AttributeError):
                await callback.message.answer(
                    payload["text"],
                    reply_markup=payload.get("reply_markup"),
                    disable_web_page_preview=disable_link_preview,
                )
            return

        code = callback.data.split(":", 1)[1]
        item = await find_item_for_bot(code, bot_doc)
        if not item:
            await callback.answer("Kode tidak ditemukan.", show_alert=True)
            return

        await callback.answer("Sedang dicek...")
        bot_oid = str(bot_doc.get("_id"))
        missing = await user_joined_all(callback.bot, bot_doc, callback.from_user.id)
        if missing:
            asyncio.create_task(clear_join_verified(bot_oid, callback.from_user.id))
            with suppress(TelegramAPIError, AttributeError):
                await callback.message.edit_reply_markup(reply_markup=build_join_keyboard(missing, code))
            with suppress(TelegramAPIError, AttributeError):
                await callback.message.answer(
                    render_custom_text(bot_doc, "join_required_message", user=callback.from_user),
                    disable_web_page_preview=disable_link_preview,
                )
            return

        asyncio.create_task(mark_join_verified(bot_oid, callback.from_user.id, bot_doc))
        with suppress(TelegramAPIError, AttributeError):
            await callback.message.delete()
        # Kirim konten langsung ke user via chat_id agar tidak gagal kalau pesan sudah InaccessibleMessage.
        try:
            await send_item_to_user(callback.bot, callback.message, item, protect_content=bool(bot_doc.get("protect_content", False)), bot_doc=bot_doc)
        except (TelegramAPIError, AttributeError):
            # Fallback: kirim langsung ke user_id jika callback.message tidak bisa dipakai
            with suppress(TelegramAPIError):
                await callback.bot.send_message(
                    chat_id=callback.from_user.id,
                    text="✅ Verifikasi berhasil. Silakan klik link lagi untuk menerima konten.",
                )

    @router.chat_member()
    async def on_required_channel_member_update(event: ChatMemberUpdated):
        """Hapus cache join permanen saat user keluar dari channel/group force-sub.

        Catatan: Telegram hanya mengirim update ini jika bot punya akses update member
        pada chat tersebut. Dengan ini bot bisa tetap cepat karena tidak perlu cek
        get_chat_member terus-menerus, tetapi user yang keluar bisa langsung diminta join ulang.
        """
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            return
        chat_id = getattr(getattr(event, "chat", None), "id", None)
        required_chat_ids = {str(ch.get("chat_id")) for ch in (bot_doc.get("required_channels") or []) if ch.get("chat_id")}
        if str(chat_id) not in required_chat_ids:
            return

        user = getattr(getattr(event, "new_chat_member", None), "user", None)
        if not user or not getattr(user, "id", None):
            return

        status_value = getattr(getattr(event, "new_chat_member", None), "status", None)
        status_text = str(getattr(status_value, "value", status_value or "")).lower()
        if status_text in {"left", "kicked"}:
            asyncio.create_task(clear_join_verified(str(bot_doc.get("_id")), user.id))
            logger.debug("Permanent join cache cleared by chat_member update: bot=%s chat=%s user=%s", bot_doc.get("username"), chat_id, user.id)

    @router.message(Command("ping"))
    async def on_ping(message: Message):
        await message.answer("pong")

    @router.message(Command("get"))
    async def on_get_links(message: Message):
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            await message.answer("Bot belum terdaftar di panel.")
            return
        perf = get_bot_performance_settings(bot_doc)
        if not runtime_bool("get_links_command") or not bool(perf.get("get_links_command", True)):
            await message.answer("Command /get sedang nonaktif.")
            return
        user_id = message.from_user.id if message.from_user else None
        if not is_allowed_role(bot_doc, user_id, "get"):
            await answer_not_allowed(message, bot_doc)
            return
        lock_key = f"get:{bot_object_id}"
        if not await try_acquire_operation_lock(lock_key):
            await message.answer("⏳ /get untuk bot ini sedang diproses. Tunggu sampai file sebelumnya selesai dikirim.")
            return
        try:
            await send_links_txt_file(message, bot_doc, bot_object_id)
        finally:
            await release_operation_lock(lock_key)

    @router.message(Command("exportusers"))
    async def on_export_users(message: Message):
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            await message.answer("Bot belum terdaftar di panel.")
            return
        track_bot_user_from_message(message, bot_doc, bot_object_id)
        user_id = message.from_user.id if message.from_user else None
        if not is_allowed_role(bot_doc, user_id, "broadcast"):
            await answer_not_allowed(message, bot_doc)
            return

        bot_username = str(bot_doc.get("username") or "bot").lstrip("@") or "bot"
        rows = ["user_id,username,first_name,last_name,last_seen_at,is_blocked"]
        cursor = db.bot_users.find({"bot_object_id": bot_object_id}).sort("last_seen_at", -1)
        total = 0
        async for row in cursor:
            total += 1
            def csv_cell(value: Any) -> str:
                text = "" if value is None else str(value)
                text = text.replace('"', '""')
                return f'"{text}"' if any(ch in text for ch in [",", "\n", chr(34)]) else text
            rows.append(",".join([
                csv_cell(row.get("user_id")),
                csv_cell(row.get("username")),
                csv_cell(row.get("first_name")),
                csv_cell(row.get("last_name")),
                csv_cell(row.get("last_seen_at")),
                csv_cell(bool(row.get("is_blocked", False))),
            ]))

        content = ("\n".join(rows) + "\n").encode("utf-8")
        filename = f"{safe_filename_part(bot_username)}_users.csv"
        await message.answer_document(
            BufferedInputFile(content, filename=filename),
            caption=f"Export users @{bot_username}\nTotal: {total} user",
        )
        logger.debug("/exportusers sent: bot=%s total=%s user=%s", bot_username, total, user_id)


    @router.message(Command("setcaption"))
    async def on_set_media_caption(message: Message):
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            await message.answer("Bot belum terdaftar di panel.")
            return
        track_bot_user_from_message(message, bot_doc, bot_object_id)

        user_id = message.from_user.id if message.from_user else None
        if not is_allowed_role(bot_doc, user_id, "upload"):
            await answer_not_allowed(message, bot_doc)
            return

        raw = message.text or message.caption or ""
        body = re.sub(r"^/setcaption(?:@\w+)?\s*", "", raw.strip(), flags=re.IGNORECASE).strip()
        if not body and message.reply_to_message:
            body = (message.reply_to_message.text or message.reply_to_message.caption or "").strip()

        if not body:
            await message.answer(
                "Kirim template caption custom setelah /setcaption.\n\n"
                "Contoh:\n"
                "<code>/setcaption 🔥 Halo {mention}\nKlik tombol di bawah untuk info lain.\nbutton: Channel | https://t.me/channel</code>\n\n"
                "Placeholder: <code>{mention}</code>, <code>{first_name}</code>, <code>{username}</code>, <code>{bot_name}</code>, <code>{code}</code>, <code>{link}</code>"
            )
            return

        if len(body) > 3000:
            body = body[:3000]

        preview = parse_bcast_text_and_buttons(body)
        if not (preview.get("text") or preview.get("reply_markup")):
            await message.answer("Template caption kosong atau tidak valid.")
            return

        await db.bots.update_one(
            {"_id": bot_doc["_id"]},
            {"$set": {"media_caption_template": body, "updated_at": now_utc()}},
        )
        invalidate_bot_cache(bot_doc["_id"])
        await message.answer(
            "✅ Caption custom media disimpan.\n"
            "Caption ini dipakai untuk media yang <b>tidak punya caption</b>.\n"
            f"Button: <b>{preview.get('button_count', 0)}</b>"
        )

    @router.message(Command("caption"))
    async def on_show_media_caption(message: Message):
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            await message.answer("Bot belum terdaftar di panel.")
            return
        track_bot_user_from_message(message, bot_doc, bot_object_id)

        user_id = message.from_user.id if message.from_user else None
        if not is_allowed_role(bot_doc, user_id, "upload"):
            await answer_not_allowed(message, bot_doc)
            return

        body = str(bot_doc.get("media_caption_template") or "").strip()
        if not body:
            await message.answer("Caption custom media belum diset. Pakai /setcaption untuk mengatur.")
            return
        if len(body) > 3500:
            body = body[:3500] + "..."
        await message.answer("📌 <b>Caption custom media aktif:</b>\n\n" + html.escape(body))

    @router.message(Command("delcaption"))
    async def on_delete_media_caption(message: Message):
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            await message.answer("Bot belum terdaftar di panel.")
            return
        track_bot_user_from_message(message, bot_doc, bot_object_id)

        user_id = message.from_user.id if message.from_user else None
        if not is_allowed_role(bot_doc, user_id, "upload"):
            await answer_not_allowed(message, bot_doc)
            return

        await db.bots.update_one(
            {"_id": bot_doc["_id"]},
            {"$unset": {"media_caption_template": ""}, "$set": {"updated_at": now_utc()}},
        )
        invalidate_bot_cache(bot_doc["_id"])
        await message.answer("✅ Caption custom media dimatikan.")

    @router.message(Command("autocontent"))
    async def on_auto_content_command(message: Message):
        """Trigger manual auto content: ambil media dari Channel Sumber, buat link, post ke Distribusi."""
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            await message.answer("Bot belum terdaftar di panel.")
            return
        track_bot_user_from_message(message, bot_doc, bot_object_id)

        user_id = message.from_user.id if message.from_user else None
        if not is_allowed_role(bot_doc, user_id, "upload"):
            await answer_not_allowed(message, bot_doc)
            return

        auto_config = bot_doc.get("auto_content") or {}
        if not auto_config.get("enabled", False):
            await message.answer(
                "❌ Auto Content belum diaktifkan.\n\n"
                "Set Channel Sumber dan Channel Distribusi dari panel website, lalu aktifkan fitur Auto Content."
            )
            return

        distribution = auto_config.get("distribution_channel") or {}
        if not distribution.get("chat_id"):
            await message.answer("❌ Channel Distribusi belum diset. Atur dari panel website.")
            return

        # Parse batch limit dari argumen command: /autocontent 10
        batch_limit_override = None
        args = (message.text or "").split()
        if len(args) > 1:
            with suppress(ValueError):
                batch_limit_override = max(1, min(int(args[1]), 500))

        # Cek antrian
        queue_count = await db.auto_content_queue.count_documents({"bot_object_id": bot_object_id, "processed": False})
        if queue_count == 0:
            await message.answer(
                "ℹ️ Tidak ada konten baru di antrian.\n\n"
                "Upload media ke Channel Sumber dulu, lalu jalankan /autocontent lagi."
            )
            return

        progress_msg = await message.answer(
            f"⏳ Memproses auto content...\n"
            f"Antrian: <b>{queue_count}</b> media\n"
            f"Batch limit: <b>{batch_limit_override or auto_config.get('batch_limit') or runtime_int('auto_content_batch_limit')}</b>"
        )

        # Jalankan di background agar tidak block
        async def _run():
            try:
                bot = message.bot
                result = await run_auto_content_job(
                    bot, bot_doc, bot_object_id,
                    trigger="manual",
                    batch_limit_override=batch_limit_override,
                    progress_chat_id=message.chat.id,
                )
            except Exception as exc:
                logger.exception("Auto content manual trigger error: %s", exc)
                with suppress(TelegramAPIError):
                    await message.answer(f"❌ Auto content gagal: {str(exc)[:200]}")

        asyncio.create_task(_run())

    @router.message(Command("buatkonten"))
    async def on_buat_konten_command(message: Message):
        """Trigger manual Content Plan via command.

        Format:
          /buatkonten                  → tampil daftar plan tersedia
          /buatkonten [jumlah] [nama]  → buat N konten dari plan bernama X
          /buatkonten 1 list           → buat 1 konten dari plan "list"
          /buatkonten 5 vip            → buat 5 konten dari plan "vip"
        """
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            await message.answer("Bot belum terdaftar di panel.")
            return
        track_bot_user_from_message(message, bot_doc, bot_object_id)

        user_id = message.from_user.id if message.from_user else None
        if not is_allowed_role(bot_doc, user_id, "upload"):
            await answer_not_allowed(message, bot_doc)
            return

        if db is None:
            await message.answer("Database belum terhubung.")
            return

        args = (message.text or "").split(maxsplit=2)
        # /buatkonten tanpa argumen → tampil daftar plan
        if len(args) < 3:
            plans = await db.content_plans.find({"enabled": True}).to_list(length=50)
            if not plans:
                await message.answer(
                    "ℹ️ Belum ada Folder Konten yang aktif.\n\n"
                    "Buat folder di panel website terlebih dahulu.\n\n"
                    "Format command:\n"
                    "<code>/buatkonten [jumlah] [nama_folder]</code>\n"
                    "Contoh: <code>/buatkonten 1 list</code>"
                )
                return

            plan_lines = []
            for p in plans:
                pid = str(p["_id"])
                q = await db.content_plan_queue.count_documents({"plan_id": pid, "processed": False})
                chain_len = len(p.get("bot_chain") or [])
                thumb_total = await db.content_thumbnails.count_documents({"plan_id": pid})
                thumb_available = await db.content_thumbnails.count_documents({"plan_id": pid, "used": False, "file_id": {"$ne": ""}})
                thumb_warning = " ⚠️ HABIS" if thumb_total > 0 and thumb_available == 0 else ""
                plan_lines.append(
                    f"• <b>{p.get('name', '')}</b>\n"
                    f"  📦 {q} media | 🔗 {chain_len} bot\n"
                    f"  🖼 Thumbnail: {thumb_available}/{thumb_total}{thumb_warning}"
                )
            plan_list = "\n\n".join(plan_lines)
            await message.answer(
                f"📋 <b>Buat Konten — Folder Tersedia:</b>\n\n{plan_list}\n\n"
                f"Format: <code>/buatkonten [jumlah] [folder1] [folder2] ...</code>\n"
                f"Contoh 1: <code>/buatkonten 1 LIST1</code>\n"
                f"Contoh multi: <code>/buatkonten 1 LIST1 LIST2 LIST3</code>"
            )
            return

        # Parse jumlah dan nama plan (bisa multi-plan)
        batch_str = args[1]
        plan_names_raw = args[2].strip().split()  # split spasi untuk multi-plan

        try:
            batch_limit = max(1, min(int(batch_str), 500))
        except ValueError:
            await message.answer(
                "❌ Format salah.\n\n"
                "Format: <code>/buatkonten [jumlah] [plan1] [plan2] ...</code>\n"
                "Contoh: <code>/buatkonten 1 LIST1 LIST2 LIST3</code>"
            )
            return

        # Cari semua plan yang diminta
        found_plans: List[Dict[str, Any]] = []
        not_found_names: List[str] = []

        for plan_name in plan_names_raw:
            plan_name = plan_name.strip()
            if not plan_name:
                continue
            # Cari exact match dulu
            plan = await db.content_plans.find_one({
                "name": {"$regex": f"^{re.escape(plan_name)}$", "$options": "i"},
                "enabled": True,
            })
            if not plan:
                # Coba partial match
                plan = await db.content_plans.find_one({
                    "name": {"$regex": re.escape(plan_name), "$options": "i"},
                    "enabled": True,
                })
            if plan:
                found_plans.append(plan)
            else:
                not_found_names.append(plan_name)

        if not found_plans:
            plans_all = await db.content_plans.find({"enabled": True}, {"name": 1}).to_list(length=50)
            plan_names_list = ", ".join([f"<code>{p.get('name', '')}</code>" for p in plans_all]) or "—"
            await message.answer(
                f"❌ Tidak ada plan yang ditemukan.\n\n"
                f"Plan tersedia: {plan_names_list}"
            )
            return

        # Kirim progress
        plan_info_lines = []
        for p in found_plans:
            q = await db.content_plan_queue.count_documents({"plan_id": str(p["_id"]), "processed": False})
            plan_info_lines.append(f"• <b>{p.get('name')}</b> — {q} antrian | {len(p.get('bot_chain', []))} bot chain")

        progress_text = (
            f"⏳ Memproses <b>{len(found_plans)} Folder</b>..."
        )
        if not_found_names:
            progress_text += f"\n\n⚠️ Tidak ditemukan: {', '.join(not_found_names)}"
        await message.answer(progress_text)

        # Jalankan semua plan secara berurutan
        async def _run_multi_plans():
            results_summary = []
            for plan in found_plans:
                plan_id = str(plan["_id"])
                queue_count = await db.content_plan_queue.count_documents({"plan_id": plan_id, "processed": False})
                if queue_count == 0:
                    results_summary.append(f"⏭ <b>{plan.get('name')}</b> — antrian kosong, dilewati")
                    continue
                actual_batch = min(batch_limit, queue_count)
                try:
                    result = await run_content_plan_job(
                        plan,
                        trigger="manual_command",
                        batch_limit_override=actual_batch,
                    )
                    posted = result.get("total_posted", 0)
                    failed = result.get("total_failed", 0)
                    error_detail = result.get("last_error", "")
                    line = f"✅ <b>{plan.get('name')}</b> — {posted} berhasil, {failed} gagal"
                    if failed and error_detail:
                        line += f"\n   ⚠️ <code>{error_detail[:150]}</code>"
                    results_summary.append(line)
                except Exception as exc:
                    logger.error("buatkonten job exception: plan=%s error=%s", plan.get("name"), exc, exc_info=True)
                    results_summary.append(f"❌ <b>{plan.get('name')}</b> — {str(exc)[:150]}")
                await asyncio.sleep(1)

            # Kirim summary akhir
            summary = "📊 <b>Hasil Buat Konten:</b>\n\n" + "\n".join(results_summary)
            with suppress(TelegramAPIError):
                await message.answer(summary)

        asyncio.create_task(_run_multi_plans())

    @router.message(Command("bcast"))
    async def on_broadcast(message: Message):
        if not runtime_bool("bcast_command"):
            await message.answer("Command /bcast sedang nonaktif.")
            return
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            await message.answer("Bot belum terdaftar di panel.")
            return
        track_bot_user_from_message(message, bot_doc, bot_object_id)
        user_id = message.from_user.id if message.from_user else None
        if not is_allowed_role(bot_doc, user_id, "broadcast"):
            await answer_not_allowed(message, bot_doc)
            return

        payload = parse_bcast_payload(message)
        reply_markup = payload["reply_markup"]
        source = message.reply_to_message

        # v60: /bcast wajib reply ke pesan target. Teks setelah command hanya dipakai untuk konfigurasi tombol.
        if not source:
            await message.answer(
                "Reply pesan yang ingin dibroadcast, lalu kirim <code>/bcast</code>.\n\n"
                "Tombol bisa digabung di pesan yang di-reply:\n"
                "<code>Halo semua\nbutton: Channel | https://t.me/channel\nbutton: Website | https://contoh.com</code>"
            )
            return

        source_content = build_bcast_source_content(source, payload)
        reply_markup = source_content.get("reply_markup")
        text = source_content.get("text") or ""

        target_total = await db.bot_users.count_documents({"bot_object_id": bot_object_id, "is_blocked": {"$ne": True}})
        if target_total <= 0:
            await message.answer(render_custom_text(bot_doc, "bcast_no_targets_message", user=message.from_user))
            return

        lock_key = f"bcast:{bot_object_id}"
        if not await try_acquire_operation_lock(lock_key):
            await message.answer("⏳ Broadcast untuk bot ini sedang berjalan. Tunggu sampai broadcast sebelumnya selesai.")
            return

        progress_msg = await message.answer(
            build_bcast_progress_text(target_total, 0, 0, 0, "Berjalan")
            + f"\n\nButton: <b>{source_content.get('button_count', 0)}</b>"
        )
        asyncio.create_task(
            run_broadcast_job_guarded(
                lock_key,
                message.bot,
                bot_doc,
                bot_object_id,
                source.chat.id if source else None,
                source.message_id if source else None,
                text,
                reply_markup,
                user_id,
                progress_msg.chat.id,
                progress_msg.message_id,
                source_content,
            )
        )
        logger.debug("/bcast reply-only started: bot=%s targets=%s user=%s button=%s", bot_doc.get("username"), target_total, user_id, source_content.get("button_count", 0))

    @router.message(Command("users"))
    async def on_users_command(message: Message):
        """Lihat jumlah user yang pernah start bot ini."""
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            await message.answer("Bot belum terdaftar di panel.")
            return
        track_bot_user_from_message(message, bot_doc, bot_object_id)
        user_id = message.from_user.id if message.from_user else None
        if not is_allowed_panel_admin(bot_doc, user_id):
            await answer_not_allowed(message, bot_doc)
            return

        total_users = await db.bot_users.count_documents({"bot_object_id": bot_object_id})
        active_users = await db.bot_users.count_documents({"bot_object_id": bot_object_id, "is_blocked": {"$ne": True}})
        blocked_users = total_users - active_users

        bot_username = str(bot_doc.get("username") or "").lstrip("@")
        text = (
            f"👥 <b>Statistik User</b> — @{bot_username}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n\n"
            f"📊 Total user: <b>{total_users}</b>\n"
            f"✅ Aktif: <b>{active_users}</b>\n"
            f"🚫 Blocked bot: <b>{blocked_users}</b>\n"
        )
        await message.answer(text)

    @router.channel_post(Command("mirror"))
    async def on_mirror_register(message: Message):
        """Register channel ini sebagai mirror. Kirim /mirror di channel → auto-register."""
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            return

        chat_id = message.chat.id
        chat_title = message.chat.title or str(chat_id)

        # Cek apakah channel ini sudah terdaftar sebagai mirror
        group_id = bot_doc.get("group_id")
        if not group_id:
            return

        # Simpan ke collection mirror_channels
        mirror_key = f"{group_id}:{chat_id}"
        await db.mirror_registry.update_one(
            {"key": mirror_key},
            {"$set": {
                "key": mirror_key,
                "group_id": group_id,
                "bot_object_id": bot_object_id,
                "chat_id": int(chat_id),
                "title": chat_title,
                "registered_at": now_utc(),
            }},
            upsert=True,
        )
        logger.debug("Mirror registered: bot=%s channel=%s (%s)", bot_doc.get("username"), chat_id, chat_title)
        # Hapus pesan command agar tidak terlihat di channel
        with suppress(Exception):
            await message.delete()

    @router.channel_post()
    async def on_channel_database_post(message: Message):
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            return

        # Command /mirror: register channel ini sebagai mirror
        text = message.text or ""
        if text.strip().lower() in ("/mirror", "/mirror@" + str(bot_doc.get("username") or "").lower()):
            chat_id = message.chat.id
            chat_title = message.chat.title or str(chat_id)
            # Cari content plan aktif untuk bot ini (plan yang bot terluar = bot ini)
            plans = await db.content_plans.find({"enabled": True, "bot_chain": {"$elemMatch": {"$eq": bot_object_id}}}).to_list(length=50)
            if not plans:
                return
            # Tambah ke mirror_channels di plan pertama yang ditemukan
            plan = plans[0]
            plan_id = str(plan["_id"])
            existing_mirrors = plan.get("mirror_channels") or []
            # Cek apakah sudah terdaftar
            already = False
            for m in existing_mirrors:
                ids = m.get("chat_ids") or ([m.get("chat_id")] if m.get("chat_id") else [])
                if str(chat_id) in [str(i) for i in ids]:
                    already = True
                    break
            if already:
                with suppress(Exception):
                    await message.reply(f"✅ Channel ini sudah terdaftar sebagai mirror.")
                return
            # Tambah sebagai mirror group baru (tanpa template — pakai default nanti)
            new_mirror = {"chat_ids": [str(chat_id)], "chat_title": chat_title, "use_rich_message": False, "caption_template": "", "buttons": []}
            existing_mirrors.append(new_mirror)
            await db.content_plans.update_one({"_id": plan["_id"]}, {"$set": {"mirror_channels": existing_mirrors}})
            with suppress(Exception):
                await message.reply(f"✅ Channel <b>{chat_title}</b> terdaftar sebagai mirror untuk plan <b>{plan.get('name', '')}</b>.", parse_mode="HTML")
            return

        # Direct Channel Import: daftarkan ke storage_posts pool
        await import_storage_channel_post(message, bot_doc, bot_object_id)
        # Auto Content: queue media dari Channel Sumber Konten
        await queue_auto_content_post(message, bot_doc, bot_object_id)
        # Content Plan: queue media dari Channel Sumber ke content plan
        await queue_content_plan_post(message, bot_doc, bot_object_id)
        # Auto Clear: track post yang mengandung keyword casino untuk dihapus nanti
        await track_auto_clear_post(message, bot_doc, bot_object_id)

    @router.message()
    async def on_owner_upload(message: Message):
        bot_doc = await get_cached_bot_doc(bot_object_id)
        if not bot_doc:
            await message.answer("Bot belum terdaftar di panel.")
            return

        # Auto Content: deteksi post dari Group Sumber (selain channel)
        # channel_post handler hanya handle Telegram Channel, handler ini handle Group
        chat_type = str(getattr(getattr(message, "chat", None), "type", "") or "")
        chat_type_val = str(getattr(chat_type, "value", chat_type)).lower()
        if chat_type_val in ("group", "supergroup"):
            auto_config = bot_doc.get("auto_content") or {}
            if auto_config.get("enabled", False):
                source_channel = auto_config.get("source_channel") or {}
                source_chat_id = source_channel.get("chat_id")
                if source_chat_id and str(message.chat.id) == str(source_chat_id):
                    await queue_auto_content_post(message, bot_doc, bot_object_id)
                    return  # Jangan proses sebagai owner upload

            # Content Plan: cek apakah group ini adalah sumber salah satu content plan
            if db is not None:
                plans = await db.content_plans.find({"enabled": True}).to_list(length=100)
                for plan in plans:
                    source_ch = plan.get("source_channel") or {}
                    if str(message.chat.id) == str(source_ch.get("chat_id", "")):
                        bot_chain = plan.get("bot_chain") or []
                        # Hanya bot terdalam (index 0) yang queue media
                        if bot_chain and bot_chain[0] == bot_object_id:
                            await queue_content_plan_post(message, bot_doc, bot_object_id)
                            return  # Jangan proses sebagai owner upload

        track_bot_user_from_message(message, bot_doc, bot_object_id)

        owner_id = int(bot_doc["owner_id"])
        uploader_id = message.from_user.id if message.from_user else None
        if not is_allowed_role(bot_doc, uploader_id, "upload"):
            await answer_not_allowed(message, bot_doc)
            return
        uploader_role = "owner" if uploader_id == owner_id else "upload_admin"
        perf = get_bot_performance_settings(bot_doc)
        generate_fast_mode = bool(perf.get("generate_fast_mode", True))
        instant_link_response = bool(generate_fast_mode and perf.get("instant_link_response", True))
        skip_storage_validation_each_upload = bool(generate_fast_mode and perf.get("skip_storage_validation_each_upload", True))
        cache_bot_username = bool(perf.get("cache_bot_username", True))

        file_info = get_file_info(message)
        if file_info["content_type"] == "unknown":
            await message.answer("Tipe pesan ini belum didukung. Kirim text, foto, video, dokumen, audio, voice, animasi, sticker, atau video note.")
            return

        if runtime_bool("require_storage_for_generate"):
            storage_problem = await ensure_storage_ready_for_generate(
                message.bot,
                bot_doc,
                message.from_user,
                skip_member_check=skip_storage_validation_each_upload,
            )
            if storage_problem:
                await message.answer(storage_problem)
                logger.debug(
                    "Generate blocked because Channel Database is not ready: bot=%s user=%s",
                    bot_doc.get("username"),
                    uploader_id,
                )
                return

        source_check: Dict[str, Any] = {"ok": True, "source_refs": [], "source_chain": [], "origin_external": False}
        if bool(bot_doc.get("anti_external_telegram_links", False)):
            source_check = await inspect_content_source_chain(message)
            if not source_check.get("ok"):
                blocked_links = source_check.get("blocked", []) or []
                blocked_text = "\n".join(f"• <code>{item}</code>" for item in blocked_links[:10])
                if not blocked_text:
                    blocked_text = "• <code>source chain external</code>"
                await message.answer(
                    render_custom_text(
                        bot_doc,
                        "external_link_blocked_message",
                        {
                            "reason": html.escape(str(source_check.get("reason") or "Terdeteksi sumber/link bot luar.")),
                            "blocked_detail": blocked_text,
                            "blocked": blocked_text,
                        },
                        user=message.from_user,
                    )
                )
                logger.warning(
                    "Owner upload rejected due to external source chain: bot=%s owner=%s reason=%s blocked=%s",
                    bot_doc.get("username"),
                    message.from_user.id if message.from_user else None,
                    source_check.get("reason"),
                    blocked_links,
                )
                return

        storage = safe_storage_channel(bot_doc)
        storage_chat_id = None
        storage_message_id = None
        storage_error = None
        storage_status = "none"

        # v50 Instant Link:
        # Jangan tunggu copy ke Channel Database sebelum memberi link ke owner.
        # Item tetap bisa dibuka via fallback file_id/text, lalu storage diisi background.
        if storage and storage.get("chat_id"):
            if instant_link_response:
                storage_status = "pending"
                storage_error = "Channel Database copy pending."
            else:
                try:
                    copied = await message.bot.copy_message(
                        chat_id=storage["chat_id"],
                        from_chat_id=message.chat.id,
                        message_id=message.message_id,
                        protect_content=bool(bot_doc.get("protect_content", False)),
                    )
                    storage_chat_id = storage["chat_id"]
                    storage_message_id = copied.message_id
                    storage_status = "ready"
                    mark_storage_post_ignored(storage_chat_id, storage_message_id)
                    logger.debug("Copied owner upload to storage: bot=%s storage=%s message_id=%s", bot_doc.get("username"), storage_chat_id, storage_message_id)
                except TelegramAPIError as exc:
                    storage_status = "failed"
                    storage_error = str(exc)
                    logger.warning("Gagal copy ke Channel Database: %s", exc)
        else:
            storage_status = "missing"
            storage_error = "Channel Database belum diset untuk bot ini."

        code = await generate_unique_code(bot_object_id)
        bot_username = bot_doc.get("username")
        if (not cache_bot_username) or (not bot_username):
            me = await message.bot.get_me()
            bot_username = me.username
            update_username_data = {"username": bot_username, "bot_id": me.id, "updated_at": now_utc()}
            await db.bots.update_one({"_id": bot_doc["_id"]}, {"$set": update_username_data})
            bot_doc.update(update_username_data)
            invalidate_bot_cache(bot_object_id)

        item = {
            "code": code,
            "bot_object_id": bot_object_id,
            "bot_id": bot_doc.get("bot_id"),
            "bot_username": bot_username,
            "owner_id": owner_id,
            "uploader_id": uploader_id,
            "uploader_role": uploader_role,
            "content_type": file_info["content_type"],
            "file_id": file_info["file_id"],
            "text": message.text if file_info["content_type"] == "text" else None,
            "caption": message.caption,
            "storage_chat_id": storage_chat_id,
            "storage_message_id": storage_message_id,
            "storage_error": storage_error,
            "storage_status": storage_status,
            "source_chat_id": message.chat.id,
            "source_message_id": message.message_id,
            "source_kind": "internal_reference" if source_check.get("source_refs") else "direct_upload",
            "source_refs": source_check.get("source_refs", []),
            "source_chain": source_check.get("source_chain", []),
            "origin_external": bool(source_check.get("origin_external", False)),
            "created_at": now_utc(),
        }
        insert_result = await db.items.insert_one(item)
        item_id = insert_result.inserted_id

        link = f"https://t.me/{bot_username}?start={code}"
        if storage_chat_id and storage_message_id:
            note = ""
        else:
            note = ""
        await message.answer(
            render_custom_text(bot_doc, "link_created_message", {"note": note, "link": link}, user=message.from_user),
            reply_markup=build_created_link_keyboard(link),
        )
        logger.debug("Instant link created: bot=%s code=%s user=%s", bot_doc.get("username"), code, uploader_id)

        async def copy_to_storage_background():
            if not (storage and storage.get("chat_id") and instant_link_response):
                return
            try:
                copied = await message.bot.copy_message(
                    chat_id=storage["chat_id"],
                    from_chat_id=message.chat.id,
                    message_id=message.message_id,
                    protect_content=bool(bot_doc.get("protect_content", False)),
                )
                mark_storage_post_ignored(storage["chat_id"], copied.message_id)
                await db.items.update_one(
                    {"_id": item_id},
                    {"$set": {
                        "storage_chat_id": storage["chat_id"],
                        "storage_message_id": copied.message_id,
                        "storage_status": "ready",
                        "storage_error": None,
                        "updated_at": now_utc(),
                    }},
                )
                invalidate_item_cache(bot_object_id, code)
                logger.debug("Background storage ready: bot=%s code=%s storage=%s message_id=%s", bot_doc.get("username"), code, storage["chat_id"], copied.message_id)
            except TelegramAPIError as exc:
                await db.items.update_one(
                    {"_id": item_id},
                    {"$set": {
                        "storage_status": "failed",
                        "storage_error": str(exc),
                        "updated_at": now_utc(),
                    }},
                )
                invalidate_item_cache(bot_object_id, code)
                logger.warning("Background storage failed: bot=%s code=%s error=%s", bot_doc.get("username"), code, exc)
            except Exception as exc:
                logger.exception("Background storage unexpected error: bot=%s code=%s", bot_doc.get("username"), code)
                with suppress(Exception):
                    await db.items.update_one(
                        {"_id": item_id},
                        {"$set": {
                            "storage_status": "failed",
                            "storage_error": str(exc),
                            "updated_at": now_utc(),
                        }},
                    )
                    invalidate_item_cache(bot_object_id, code)

        if storage and storage.get("chat_id") and instant_link_response:
            asyncio.create_task(copy_to_storage_background())

    dp = Dispatcher()
    dp.include_router(router)
    return dp


async def ensure_webhook_secret(bot_doc: Dict[str, Any]) -> str:
    """Secret token per bot untuk mengamankan endpoint webhook Telegram."""
    secret = str(bot_doc.get("webhook_secret") or "").strip()
    if len(secret) >= 24:
        return secret

    secret = secrets.token_urlsafe(32)
    await db.bots.update_one(
        {"_id": bot_doc["_id"]},
        {"$set": {"webhook_secret": secret, "updated_at": now_utc()}},
    )
    bot_doc["webhook_secret"] = secret
    invalidate_bot_cache(bot_doc["_id"])
    return secret


def build_webhook_url(bot_object_id: Any) -> str:
    return f"{WEBHOOK_BASE_URL}/webhook/{bot_object_id}"


async def start_bot_runner(bot_doc: Dict[str, Any], request: Optional[Request] = None) -> Dict[str, Any]:
    """Aktifkan bot dengan Telegram webhook, bukan polling.

    Multi-bot tetap memakai satu FastAPI app. Setiap bot punya endpoint:
    /webhook/{bot_object_id}
    """
    bot_key = str(bot_doc["_id"])

    if not WEBHOOK_BASE_URL.startswith("https://"):
        raise HTTPException(
            status_code=500,
            detail="WEBHOOK_BASE_URL harus URL publik HTTPS backend, contoh: https://domain-backend.easypanel.host",
        )

    # Cek cepat apakah sudah running (lock singkat hanya untuk baca dict).
    async with runner_lock:
        existing = bot_runners.get(bot_key)
        if existing:
            return {"message": "Bot sudah running via webhook.", "webhook_url": build_webhook_url(bot_key)}

    # Proses berat (get_me, set_webhook) dilakukan di luar lock agar bot lain bisa start paralel.
    bot = await get_bot_instance(bot_doc)
    try:
        me = await bot.get_me()
        secret = await ensure_webhook_secret(bot_doc)
        dp = create_dispatcher(bot_key)
        webhook_url = build_webhook_url(bot_key)

        await bot.delete_webhook(drop_pending_updates=runtime_bool("webhook_drop_pending_updates"))
        # Retry webhook set kalau kena flood
        for _retry in range(5):
            try:
                await bot.set_webhook(
                    url=webhook_url,
                    secret_token=secret,
                    drop_pending_updates=runtime_bool("webhook_drop_pending_updates"),
                    allowed_updates=dp.resolve_used_update_types(),
                )
                break
            except TelegramAPIError as exc:
                if "retry after" in str(exc).lower() or "flood" in str(exc).lower():
                    wait_seconds = 2 + _retry * 2
                    logger.warning("SetWebhook flood for %s, waiting %ds...", bot_doc.get("username"), wait_seconds)
                    await asyncio.sleep(wait_seconds)
                else:
                    raise

        await db.bots.update_one(
            {"_id": bot_doc["_id"]},
            {"$set": {
                "bot_id": me.id,
                "username": me.username,
                "first_name": me.first_name,
                "is_running": True,
                "run_mode": "webhook",
                "webhook_url": webhook_url,
                "last_error": None,
                "updated_at": now_utc(),
            }},
        )
        invalidate_bot_cache(bot_doc["_id"])

        # Lock singkat hanya untuk register ke dict runners.
        async with runner_lock:
            bot_runners[bot_key] = {"bot": bot, "dp": dp, "secret": secret, "username": me.username}

        logger.info("Webhook set for @%s -> %s", me.username, webhook_url)
        return {"message": f"Bot @{me.username} started via webhook.", "username": me.username, "bot_id": me.id, "webhook_url": webhook_url}
    except Exception as exc:
        with suppress(Exception):
            await bot.session.close()
        await db.bots.update_one(
            {"_id": bot_doc["_id"]},
            {"$set": {"is_running": False, "last_error": str(exc), "updated_at": now_utc()}},
        )
        invalidate_bot_cache(bot_doc["_id"])
        logger.exception("Gagal start webhook bot")
        raise


async def stop_bot_runner(bot_object_id: ObjectId) -> Dict[str, Any]:
    bot_key = str(bot_object_id)
    async with runner_lock:
        runner = bot_runners.pop(bot_key, None)

        bot_doc = await db.bots.find_one({"_id": bot_object_id})
        bot = runner.get("bot") if runner else None
        if bot is None and bot_doc:
            with suppress(Exception):
                bot = await get_bot_instance(bot_doc)

        if bot is not None:
            with suppress(Exception):
                await bot.delete_webhook(drop_pending_updates=False)
            with suppress(Exception):
                await bot.session.close()

        await db.bots.update_one(
            {"_id": bot_object_id},
            {"$set": {"is_running": False, "run_mode": "webhook", "updated_at": now_utc()}},
        )
        invalidate_bot_cache(bot_object_id)
        return {"message": "Bot stopped dan webhook dihapus."}


@app.post("/webhook/{bot_id}")
async def telegram_webhook(bot_id: str, request: Request, __=Depends(require_db)):
    """Endpoint Telegram webhook untuk semua bot.

    Telegram mengirim X-Telegram-Bot-Api-Secret-Token.
    Kita cocokkan dengan secret per bot agar endpoint tidak bisa ditembak bebas.
    """
    try:
        oid = ObjectId(bot_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Bot tidak ditemukan")

    runner = bot_runners.get(bot_id)
    if not runner:
        bot_doc = await db.bots.find_one({"_id": oid})
        if not bot_doc or not bot_doc.get("is_running"):
            raise HTTPException(status_code=404, detail="Bot tidak aktif")
        # Lazy load jika container restart tetapi Telegram masih mengirim webhook.
        await start_bot_runner(bot_doc, request=request)
        runner = bot_runners.get(bot_id)

    if not runner:
        raise HTTPException(status_code=503, detail="Runner bot belum siap")

    expected_secret = str(runner.get("secret") or "")
    got_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if expected_secret and got_secret != expected_secret:
        raise HTTPException(status_code=403, detail="Secret webhook tidak valid")

    try:
        payload = await request.json()
        update = Update.model_validate(payload, context={"bot": runner["bot"]})
        await runner["dp"].feed_update(runner["bot"], update)
    except Exception as exc:
        logger.exception("Webhook update error for bot %s", bot_id)
        await db.bots.update_one(
            {"_id": oid},
            {"$set": {"last_error": str(exc), "updated_at": now_utc()}},
        )
        invalidate_bot_cache(oid)
        # Tetap balas 200 agar Telegram tidak retry update rusak berkali-kali.
        return {"ok": True, "handled": False}

    return {"ok": True}


@app.on_event("startup")
async def on_startup():
    await ensure_indexes()
    if db is None:
        return
    await load_global_runtime_settings()
    await migrate_old_global_settings()
    logger.info(
        "FSub ready | webhook=%s | fast_join=%s | smart_join=%s | permanent_join_cache=%s | join_recheck_interval=%ss | join_timeout=%ss | instant_link=%s | get_reset=%s | direct_channel_import=%s | get_command=%s | custom_caption=%s | join_cache=%ss | item_cache=%ss | bot_cache=%ss",
        WEBHOOK_BASE_URL,
        FAST_JOIN_PROMPT,
        SMART_FAST_JOIN_CHECK,
        PERMANENT_JOIN_CACHE,
        JOIN_RECHECK_INTERVAL,
        JOIN_CHECK_TIMEOUT,
        INSTANT_LINK_RESPONSE,
        runtime_bool("get_reset_after_send"),
        runtime_bool("direct_channel_import"),
        runtime_bool("get_links_command"),
        runtime_bool("custom_media_caption"),
        JOIN_VERIFY_CACHE_TTL,
        ITEM_CACHE_TTL,
        BOT_DOC_CACHE_TTL,
    )
    running_bots = await db.bots.find({"is_running": True}).to_list(length=100)

    async def _safe_start(bot_doc):
        try:
            await asyncio.wait_for(start_bot_runner(bot_doc), timeout=30)
        except asyncio.TimeoutError:
            logger.error("Timeout auto-start bot %s (30s) — skipping", bot_doc.get("username", bot_doc["_id"]))
            await db.bots.update_one(
                {"_id": bot_doc["_id"]},
                {"$set": {"is_running": False, "last_error": "Startup timeout 30s", "updated_at": now_utc()}},
            )
        except Exception as exc:
            logger.exception("Gagal auto-start bot")
            await db.bots.update_one(
                {"_id": bot_doc["_id"]},
                {"$set": {"is_running": False, "last_error": str(exc), "updated_at": now_utc()}},
            )

    if running_bots:
        # Start bots with delay to avoid Telegram SetWebhook flood
        for i, doc in enumerate(running_bots):
            await _safe_start(doc)
            if i < len(running_bots) - 1:
                await asyncio.sleep(1.5)  # 1.5 detik antar bot agar tidak flood

    # Start barter scheduler jika assistant dikonfigurasi
    global _barter_scheduler_task
    if barter_checker:
        _barter_scheduler_task = asyncio.create_task(_barter_scheduler())
        # Start userbot listener jika sudah login
        try:
            if await asyncio.wait_for(barter_checker.is_logged_in(), timeout=10):
                await asyncio.wait_for(barter_checker.start_listener(), timeout=15)
        except (asyncio.TimeoutError, Exception) as exc:
            logger.warning("Barter checker startup skipped: %s", exc)
        logger.info("Barter checker scheduler started (recap at %02d:00 WIB)", BARTER_CHECK_HOUR)

    # Start auto content scheduler
    global _auto_content_scheduler_task
    if runtime_bool("auto_content_enabled"):
        _auto_content_scheduler_task = asyncio.create_task(_auto_content_scheduler())
        logger.info("Auto content scheduler started (daily at %02d:%02d WIB)", runtime_int("auto_content_hour"), runtime_int("auto_content_minute"))

    # Start content plan scheduler
    global _content_plan_scheduler_task
    _content_plan_scheduler_task = asyncio.create_task(_content_plan_scheduler())
    logger.info("Content plan scheduler started.")

    # Start auto clear scheduler (hapus post casino otomatis — config dari website)
    global _auto_clear_scheduler_task
    _auto_clear_scheduler_task = asyncio.create_task(_auto_clear_scheduler())
    logger.info("Auto clear scheduler started.")


@app.on_event("shutdown")
async def on_shutdown():
    # Cancel barter scheduler dan listener
    global _barter_scheduler_task
    if _barter_scheduler_task:
        _barter_scheduler_task.cancel()
        with suppress(asyncio.CancelledError):
            await _barter_scheduler_task
    if barter_checker:
        await barter_checker.stop_listener()
    # Cancel auto content scheduler
    global _auto_content_scheduler_task
    if _auto_content_scheduler_task:
        _auto_content_scheduler_task.cancel()
        with suppress(asyncio.CancelledError):
            await _auto_content_scheduler_task
    # Cancel content plan scheduler
    global _content_plan_scheduler_task
    if _content_plan_scheduler_task:
        _content_plan_scheduler_task.cancel()
        with suppress(asyncio.CancelledError):
            await _content_plan_scheduler_task
    # Cancel auto clear scheduler
    global _auto_clear_scheduler_task
    if _auto_clear_scheduler_task:
        _auto_clear_scheduler_task.cancel()
        with suppress(asyncio.CancelledError):
            await _auto_clear_scheduler_task
    # Jangan hapus webhook saat container restart normal; cukup tutup session lokal.
    # Kalau webhook dihapus saat deploy, bot bisa terlihat mati sampai auto-start selesai.
    for key in list(bot_runners.keys()):
        runner = bot_runners.pop(key, None)
        if runner:
            with suppress(Exception):
                await runner["bot"].session.close()
    if mongo_client is not None:
        mongo_client.close()


@app.get("/")
async def root():
    return {"ok": True, "service": "BotFsub", "database": "mongodb", "mode": "webhook-multibot"}


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/public-check")
async def public_check(request: Request):
    return {
        "ok": True,
        "service": "BotFsub",
        "api_domain": WEBHOOK_BASE_URL,
        "origin": request.headers.get("origin"),
        "allowed_origins": PUBLIC_API_ORIGINS,
        "cors_mode": "safe",
    }


@app.post("/api/login")
async def login(payload: LoginRequest):
    if payload.password != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Password salah")
    return {"token": ADMIN_SESSION_TOKEN}


@app.get("/api/dashboard")
async def dashboard(request: Request, group_id: Optional[str] = None, _: bool = Depends(require_admin), __=Depends(require_db)):
    # Prioritas: query param group_id, lalu header x-group-id
    if not group_id:
        group_id = get_group_id_from_request(request)
    bot_query = {"group_id": group_id} if group_id else {}
    bots = await db.bots.find(bot_query).sort("created_at", -1).to_list(length=100)

    # Items count juga filter per group (hanya hitung items dari bot-bot di group ini)
    if group_id:
        bot_oids = [str(b["_id"]) for b in bots]
        items_count = await db.items.count_documents({"bot_object_id": {"$in": bot_oids}}) if bot_oids else 0
    else:
        items_count = await db.items.count_documents({})

    settings = await get_app_settings()
    default_owner_id = clean_telegram_id(settings.get("default_owner_id"))
    serialized_bots = []
    for bot in bots:
        item = serialize_doc(bot)
        item["owner_label"] = "Default Owner" if default_owner_id and int(bot.get("owner_id", 0)) == default_owner_id else "Custom Owner"
        item["owner_masked"] = mask_owner_id(bot.get("owner_id"))
        serialized_bots.append(item)
    return {
        "bots": serialized_bots,
        "settings": {
            "default_owner_id": default_owner_id,
            "default_owner_masked": mask_owner_id(default_owner_id) if default_owner_id else "",
        },
        "stats": {"items_count": items_count, "total_bots": len(bots), "running_bots": len([b for b in bots if b.get("is_running")])},
        "active_group_id": group_id,
    }


@app.post("/api/settings/default-owner")
async def set_default_owner(payload: DefaultOwnerRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    owner_id = clean_telegram_id(payload.default_owner_id)
    if not owner_id:
        raise HTTPException(status_code=400, detail="Default Owner Telegram ID tidak valid.")

    await db.settings.update_one(
        {"_id": "global"},
        {"$set": {"default_owner_id": owner_id, "updated_at": now_utc()}},
        upsert=True,
    )

    modified = 0
    if payload.apply_to_existing_bots:
        result = await db.bots.update_many({}, {"$set": {"owner_id": owner_id, "updated_at": now_utc()}})
        modified = int(result.modified_count or 0)

    return {
        "message": "Default Owner disimpan." + (f" {modified} bot diperbarui." if payload.apply_to_existing_bots else ""),
        "default_owner_id": owner_id,
        "default_owner_masked": mask_owner_id(owner_id),
        "updated_bots": modified,
    }


@app.get("/api/settings/default-owner")
async def get_default_owner(_: bool = Depends(require_admin), __=Depends(require_db)):
    owner_id = await get_default_owner_id()
    return {"default_owner_id": owner_id, "default_owner_masked": mask_owner_id(owner_id) if owner_id else ""}


@app.get("/api/settings/performance-defaults")
async def get_performance_defaults(_: bool = Depends(require_admin), __=Depends(require_db)):
    return {"defaults": get_effective_performance_defaults()}


@app.get("/api/settings/global-runtime")
async def get_global_runtime(_: bool = Depends(require_admin), __=Depends(require_db)):
    await load_global_runtime_settings()
    return {
        "defaults": dict(DEFAULT_GLOBAL_RUNTIME_SETTINGS),
        "settings": get_global_runtime_settings(),
        "performance_keys": sorted(PERFORMANCE_SETTING_KEYS),
    }


@app.post("/api/settings/global-runtime")
async def save_global_runtime(payload: GlobalRuntimeSettingsRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    clean = clean_global_runtime_settings(payload.settings or {})
    if not clean:
        raise HTTPException(status_code=400, detail="Tidak ada setting global yang valid.")

    await db.settings.update_one(
        {"_id": "global"},
        {"$set": {"runtime_settings": clean, "updated_at": now_utc()}},
        upsert=True,
    )
    GLOBAL_RUNTIME_SETTINGS.clear()
    GLOBAL_RUNTIME_SETTINGS.update(DEFAULT_GLOBAL_RUNTIME_SETTINGS)
    GLOBAL_RUNTIME_SETTINGS.update(clean)
    apply_log_runtime_level()

    updated_bots = 0
    if payload.apply_to_existing_bots:
        perf_updates = {key: clean[key] for key in PERFORMANCE_SETTING_KEYS if key in clean}
        if perf_updates:
            result = await db.bots.update_many({}, {"$set": {"performance_settings": clean_performance_settings(perf_updates), "updated_at": now_utc()}})
            updated_bots = int(result.modified_count or 0)
            bot_doc_cache.clear()

    return {
        "message": "Pengaturan global disimpan." + (f" {updated_bots} bot diperbarui." if updated_bots else ""),
        "settings": get_global_runtime_settings(),
        "updated_bots": updated_bots,
    }


# =========================
# AUTO CLEAR CHANNEL POSTS API
# =========================

class AutoClearConfigRequest(BaseModel):
    enabled: bool = True
    channel_ids: List[str] = Field(default_factory=list)
    keywords: List[str] = Field(default_factory=lambda: ["casino"])
    clear_hour: Optional[int] = None  # Jam WIB untuk clear (default 0 = jam 00:00)
    clear_minute: Optional[int] = None


@app.get("/api/auto-clear/config")
async def get_auto_clear_config(_: bool = Depends(require_admin), __=Depends(require_db)):
    """Ambil konfigurasi auto clear saat ini."""
    config = await db.auto_clear_config.find_one({"_id": "global"})
    if not config:
        # Belum pernah disimpan dari website — tampilkan default kosong
        config = {
            "enabled": True,
            "channel_ids": [],
            "keywords": DEFAULT_CLEAR_KEYWORDS,
            "clear_hour": 0,
            "clear_minute": 0,
        }
    else:
        config.pop("_id", None)
        # Pastikan keywords punya default
        if not config.get("keywords"):
            config["keywords"] = DEFAULT_CLEAR_KEYWORDS
    return {"config": config}


@app.post("/api/auto-clear/config")
async def save_auto_clear_config(payload: AutoClearConfigRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Simpan konfigurasi auto clear dari website."""
    clean_channel_ids = [str(c).strip() for c in payload.channel_ids if str(c).strip()]
    clean_keywords = [k.strip().lower() for k in payload.keywords if k.strip()]

    if not clean_keywords:
        clean_keywords = DEFAULT_CLEAR_KEYWORDS

    doc = {
        "enabled": payload.enabled,
        "channel_ids": clean_channel_ids,
        "keywords": clean_keywords,
        "clear_hour": payload.clear_hour if payload.clear_hour is not None else 0,
        "clear_minute": payload.clear_minute if payload.clear_minute is not None else 0,
        "updated_at": now_utc(),
    }

    await db.auto_clear_config.update_one(
        {"_id": "global"},
        {"$set": doc},
        upsert=True,
    )

    # Update runtime settings
    GLOBAL_RUNTIME_SETTINGS["auto_clear_enabled"] = payload.enabled
    if payload.clear_hour is not None:
        GLOBAL_RUNTIME_SETTINGS["auto_clear_hour"] = payload.clear_hour
    if payload.clear_minute is not None:
        GLOBAL_RUNTIME_SETTINGS["auto_clear_minute"] = payload.clear_minute

    return {"message": "Konfigurasi auto clear disimpan.", "config": doc}


@app.post("/api/auto-clear/trigger")
async def trigger_auto_clear(_: bool = Depends(require_admin), __=Depends(require_db)):
    """Trigger manual hapus post yang sudah di-track hari ini."""
    result = await _run_auto_clear_job()
    return result


@app.get("/api/auto-clear/tracked")
async def get_auto_clear_tracked(
    date: Optional[str] = None,
    _: bool = Depends(require_admin),
    __=Depends(require_db),
):
    """Lihat post yang sudah di-track untuk dihapus."""
    target_date = date or now_app_tz().strftime("%Y-%m-%d")
    docs = await db.auto_clear_tracked.find({"date": target_date}).sort("tracked_at", -1).to_list(length=500)
    items = []
    for doc in docs:
        items.append({
            "chat_id": doc.get("chat_id"),
            "message_id": doc.get("message_id"),
            "matched_text": doc.get("matched_text", "")[:100],
            "deleted": doc.get("deleted", False),
            "tracked_at": doc.get("tracked_at", ""),
        })
    return {"date": target_date, "total": len(items), "items": items}


@app.get("/api/template-presets")
async def list_template_presets(group_id: Optional[str] = None, _: bool = Depends(require_admin), __=Depends(require_db)):
    # Template presets bersifat global (shared antar toko), group_id diabaikan tapi diterima agar frontend tidak error
    presets = await db.template_presets.find({}).sort("updated_at", -1).to_list(length=200)
    return {"presets": [serialize_template_preset(preset) for preset in presets]}


@app.post("/api/template-presets")
async def save_template_preset(payload: TemplatePresetRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    name = str(payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nama preset wajib diisi.")
    clean_settings = clean_template_preset_settings(payload.settings or {})
    if not clean_settings.get("custom_texts") and not clean_settings.get("media_caption_template") and not clean_settings.get("maintenance_message"):
        raise HTTPException(status_code=400, detail="Preset kosong. Isi minimal satu template/caption/pesan maintenance.")

    doc = {
        "name": name,
        "settings": clean_settings,
        "updated_at": now_utc(),
    }
    try:
        result = await db.template_presets.find_one_and_update(
            {"name": name},
            {"$set": doc, "$setOnInsert": {"created_at": now_utc()}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError:
        result = await db.template_presets.find_one_and_update(
            {"name": name},
            {"$set": doc},
            return_document=ReturnDocument.AFTER,
        )
    return {"message": f"Preset {name} disimpan.", "preset": serialize_template_preset(result)}


@app.delete("/api/template-presets/{preset_id}")
async def delete_template_preset(preset_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    try:
        oid = ObjectId(preset_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Preset ID tidak valid") from exc
    result = await db.template_presets.delete_one({"_id": oid})
    if not result.deleted_count:
        raise HTTPException(status_code=404, detail="Preset tidak ditemukan.")
    return {"message": "Preset dihapus."}


@app.get("/api/backup/export")
async def export_backup(_: bool = Depends(require_admin), __=Depends(require_db)):
    collections = ["settings", "bots", "items"]
    exported: Dict[str, List[Dict[str, Any]]] = {}

    for name in collections:
        docs = await db[name].find({}).to_list(length=None)
        exported[name] = [backup_serialize(doc) for doc in docs]

    created_at = now_utc().strftime("%Y%m%d-%H%M%S")
    payload = {
        "app": "BotFsub",
        "backup_version": 2,
        "database": MONGO_DB_NAME,
        "created_at": now_utc().isoformat(),
        "warning": "Backup ini berisi data sensitif termasuk token bot. Simpan di tempat aman dan jangan dibagikan.",
        "collections": exported,
    }

    return JSONResponse(
        content=payload,
        headers={"Content-Disposition": f'attachment; filename="fsub-mongodb-backup-{created_at}.json"'},
    )


@app.get("/api/bots/{bot_id}/settings-export")
async def export_bot_settings(bot_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    bot_doc = await get_bot_doc_by_oid(bot_id)
    created_at = now_utc().strftime("%Y%m%d-%H%M%S")
    payload = {
        "app": "BotFsub",
        "export_type": "bot_settings",
        "backup_version": 1,
        "created_at": now_utc().isoformat(),
        "bot": {
            "id": str(bot_doc.get("_id")),
            "username": bot_doc.get("username"),
            "first_name": bot_doc.get("first_name"),
            "bot_id": bot_doc.get("bot_id"),
        },
        "note": "Backup per bot ini hanya berisi setting/template/channel/admin role/caption. Token bot dan konten items tidak ikut diexport.",
        "settings": exportable_bot_settings(bot_doc),
    }
    username = str(bot_doc.get("username") or "bot").replace("@", "")
    return JSONResponse(
        content=payload,
        headers={"Content-Disposition": f'attachment; filename="fsub-{username}-settings-{created_at}.json"'},
    )


@app.post("/api/bots/{bot_id}/settings-import")
async def import_bot_settings(bot_id: str, payload: BotImportSettingsRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    raw_settings = extract_import_settings(payload.backup or {})
    return await apply_bot_settings_transfer(bot_id, raw_settings, payload)


@app.post("/api/bots/{bot_id}/clone-settings")
async def clone_bot_settings(bot_id: str, payload: BotCloneSettingsRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    source_bot = await get_bot_doc_by_oid(payload.source_bot_id)
    if str(source_bot.get("_id")) == str(bot_id):
        raise HTTPException(status_code=400, detail="Bot sumber dan target tidak boleh sama.")
    raw_settings = exportable_bot_settings(source_bot, payload)
    result = await apply_bot_settings_transfer(bot_id, raw_settings, payload)
    result["message"] = f"Setting dari @{source_bot.get('username') or source_bot.get('first_name') or 'bot sumber'} berhasil diclone. Jalankan Validasi Setup jika channel ikut dicopy."
    result["source_bot"] = serialize_doc(source_bot)
    return result


@app.post("/api/bots")
async def add_bot(payload: AddBotRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    token = payload.token.strip()
    owner_id = clean_telegram_id(payload.owner_id) or await get_default_owner_id()
    if not owner_id:
        raise HTTPException(status_code=400, detail="Owner Telegram ID wajib diisi, atau set Default Owner dulu di panel.")

    temp_bot = Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        me = await temp_bot.get_me()
    except TelegramAPIError as exc:
        raise HTTPException(status_code=400, detail=f"Token bot tidak valid atau tidak bisa diakses: {exc}") from exc
    finally:
        await temp_bot.session.close()

    doc = {
        "token": token,
        "token_hash": token_hash(token),
        "owner_id": owner_id,
        "bot_id": me.id,
        "username": me.username,
        "first_name": me.first_name,
        "is_running": False,
        "storage_channel": None,
        "required_channels": [],
        "protect_content": False,
        "anti_external_telegram_links": False,
        "content_admin_ids": [],
        "upload_admin_ids": [],
        "get_admin_ids": [],
        "broadcast_admin_ids": [],
        "custom_texts": {},
        "media_caption_template": "",
        "maintenance_mode": False,
        "maintenance_message": DEFAULT_MAINTENANCE_MESSAGE,
        "created_at": now_utc(),
        "updated_at": now_utc(),
    }

    existing = await db.bots.find_one({"token_hash": token_hash(token)})
    if existing:
        await db.bots.update_one(
            {"_id": existing["_id"]},
            {"$set": {"token": token, "owner_id": owner_id, "bot_id": me.id, "username": me.username, "first_name": me.first_name, "updated_at": now_utc()}},
        )
        return {"message": f"Bot @{me.username} diperbarui.", "bot": serialize_doc(await db.bots.find_one({"_id": existing["_id"]}))}

    result = await db.bots.insert_one(doc)
    saved = await db.bots.find_one({"_id": result.inserted_id})
    return {"message": f"Bot @{me.username} tersimpan.", "bot": serialize_doc(saved)}


@app.post("/api/bots/{bot_id}/start")
async def start_bot(bot_id: str, request: Request, _: bool = Depends(require_admin), __=Depends(require_db)):
    bot_doc = await get_bot_doc_by_oid(bot_id)
    return await start_bot_runner(bot_doc, request=request)


@app.post("/api/bots/{bot_id}/stop")
async def stop_bot(bot_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    try:
        oid = ObjectId(bot_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Bot ID tidak valid") from exc
    return await stop_bot_runner(oid)


@app.delete("/api/bots/{bot_id}")
async def delete_bot(bot_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    try:
        oid = ObjectId(bot_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Bot ID tidak valid") from exc

    await stop_bot_runner(oid)
    await db.bots.delete_one({"_id": oid})
    return {"message": "Bot dihapus."}


class BotLabelRequest(BaseModel):
    label: str = Field("", max_length=50)


@app.post("/api/bots/{bot_id}/label")
async def set_bot_label(bot_id: str, payload: BotLabelRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Set label/tag bot untuk pengelompokan (misal: Indonesia, Malaysia, dll)."""
    bot_doc = await get_bot_doc_by_oid(bot_id)
    label = str(payload.label).strip()[:50]
    await db.bots.update_one({"_id": bot_doc["_id"]}, {"$set": {"label": label, "updated_at": now_utc()}})
    invalidate_bot_cache(bot_doc["_id"])
    return {"message": f"Label bot diset: '{label}'" if label else "Label bot dihapus.", "label": label}


@app.get("/api/bot-labels")
async def list_bot_labels(_: bool = Depends(require_admin), __=Depends(require_db)):
    """Ambil semua label unik yang dipakai bot-bot di panel."""
    labels = await db.bots.distinct("label", {"label": {"$exists": True, "$ne": ""}})
    return {"labels": sorted(labels)}


# =========================
# BOT GROUPS (Folder/Workspace)
# =========================

@app.get("/api/bot-groups")
async def list_bot_groups(_: bool = Depends(require_admin), __=Depends(require_db)):
    """List semua bot group/folder."""
    groups = await db.bot_groups.find({}).sort("created_at", -1).to_list(length=100)
    result = []
    for group in groups:
        g = serialize_doc(group)
        # Hitung jumlah bot di group ini
        g["bot_count"] = await db.bots.count_documents({"group_id": str(group["_id"])})
        result.append(g)
    return {"groups": result}


@app.post("/api/bot-groups")
async def create_bot_group(payload: BotGroupRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Buat group/folder baru untuk bot."""
    doc = {
        "name": str(payload.name).strip()[:50],
        "default_settings": payload.default_settings or {},
        "default_channels": payload.default_channels or {},
        "default_auto_content": payload.default_auto_content or {},
        "created_at": now_utc(),
        "updated_at": now_utc(),
    }
    result = await db.bot_groups.insert_one(doc)
    saved = await db.bot_groups.find_one({"_id": result.inserted_id})
    serialized = serialize_doc(saved)
    return {"message": f"Group '{doc['name']}' dibuat.", "id": serialized.get("id"), "group": serialized}


@app.get("/api/bot-groups/{group_id}")
async def get_bot_group(group_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Detail group + daftar bot di dalamnya."""
    try:
        oid = ObjectId(group_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Group ID tidak valid")
    group = await db.bot_groups.find_one({"_id": oid})
    if not group:
        raise HTTPException(status_code=404, detail="Group tidak ditemukan")
    bots = await db.bots.find({"group_id": group_id}).sort("created_at", -1).to_list(length=100)
    return {
        "group": serialize_doc(group),
        "bots": [serialize_doc(b) for b in bots],
    }


@app.get("/api/bot-groups/{group_id}/mirrors")
async def list_mirror_channels(group_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """List semua channel mirror yang ter-register via /mirror command untuk group ini."""
    docs = await db.mirror_registry.find({"group_id": group_id}).sort("registered_at", -1).to_list(length=200)
    return {"mirrors": [serialize_doc(d) for d in docs]}


@app.delete("/api/bot-groups/{group_id}/mirrors/{mirror_id}")
async def remove_mirror_channel(group_id: str, mirror_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Hapus mirror channel dari registry."""
    try:
        oid = ObjectId(mirror_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Mirror ID tidak valid")
    await db.mirror_registry.delete_one({"_id": oid, "group_id": group_id})
    return {"message": "Mirror channel dihapus."}


@app.put("/api/bot-groups/{group_id}")
async def update_bot_group(group_id: str, payload: BotGroupRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Update nama dan default settings group."""
    try:
        oid = ObjectId(group_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Group ID tidak valid")
    group = await db.bot_groups.find_one({"_id": oid})
    if not group:
        raise HTTPException(status_code=404, detail="Group tidak ditemukan")
    updates = {
        "name": str(payload.name).strip()[:50],
        "default_settings": payload.default_settings or group.get("default_settings", {}),
        "default_channels": payload.default_channels or group.get("default_channels", {}),
        "default_auto_content": payload.default_auto_content or group.get("default_auto_content", {}),
        "updated_at": now_utc(),
    }
    await db.bot_groups.update_one({"_id": oid}, {"$set": updates})
    saved = await db.bot_groups.find_one({"_id": oid})
    return {"message": "Group diperbarui.", "group": serialize_doc(saved)}


@app.delete("/api/bot-groups/{group_id}")
async def delete_bot_group(group_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Hapus group. Bot di dalamnya tetap ada tapi jadi tanpa group."""
    try:
        oid = ObjectId(group_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Group ID tidak valid")
    await db.bot_groups.delete_one({"_id": oid})
    # Lepas bot dari group (set group_id = None)
    await db.bots.update_many({"group_id": group_id}, {"$unset": {"group_id": 1}})
    return {"message": "Group dihapus. Bot tetap ada tapi tidak tergabung group manapun."}


@app.post("/api/bot-groups/{group_id}/add-bot")
async def add_bot_to_group(group_id: str, payload: BotGroupAddBotRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Tambah bot baru langsung ke dalam group. Otomatis apply default settings dari group."""
    try:
        oid = ObjectId(group_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Group ID tidak valid")
    group = await db.bot_groups.find_one({"_id": oid})
    if not group:
        raise HTTPException(status_code=404, detail="Group tidak ditemukan")

    token = payload.token.strip()
    # Cek apakah bot sudah terdaftar (gunakan token_hash untuk match)
    existing = await db.bots.find_one({"token_hash": token_hash(token)})
    if existing:
        # Bot sudah ada — pindahkan ke group ini + apply default settings
        update_fields: Dict[str, Any] = {"group_id": group_id, "label": group["name"], "updated_at": now_utc()}
        default_settings = group.get("default_settings") or {}
        default_channels = group.get("default_channels") or {}
        for key in ["protect_content", "anti_external_telegram_links", "custom_texts", "media_caption_template",
                    "content_admin_ids", "upload_admin_ids", "get_admin_ids", "broadcast_admin_ids", "performance_settings"]:
            if key in default_settings:
                update_fields[key] = default_settings[key]
        if default_channels.get("storage_channel"):
            update_fields["storage_channel"] = default_channels["storage_channel"]
        if default_channels.get("required_channels"):
            update_fields["required_channels"] = default_channels["required_channels"]
        await db.bots.update_one({"_id": existing["_id"]}, {"$set": update_fields})
        invalidate_bot_cache(existing["_id"])
        return {"message": f"Bot @{existing.get('username', '?')} ditambahkan ke group '{group['name']}'.", "bot_id": str(existing["_id"]), "bot": serialize_doc(existing)}

    # Bot baru — register + apply default settings
    try:
        temp_bot = Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        me = await temp_bot.get_me()
        await temp_bot.session.close()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Token tidak valid: {exc}")

    # Double check: mungkin bot sudah ada berdasarkan bot_id (token beda format di DB)
    existing_by_id = await db.bots.find_one({"bot_id": me.id})
    if existing_by_id:
        await db.bots.update_one({"_id": existing_by_id["_id"]}, {"$set": {"group_id": group_id, "label": group["name"], "updated_at": now_utc()}})
        invalidate_bot_cache(existing_by_id["_id"])
        return {"message": f"Bot @{existing_by_id.get('username', '?')} dipindahkan ke group '{group['name']}'.", "bot": serialize_doc(existing_by_id)}

    owner_id = await get_default_owner_id()
    default_settings = group.get("default_settings") or {}
    default_channels = group.get("default_channels") or {}

    bot_doc = {
        "token": token,
        "token_hash": token_hash(token),
        "bot_id": me.id,
        "username": me.username,
        "first_name": me.first_name,
        "owner_id": owner_id,
        "group_id": group_id,
        "label": group["name"],
        "is_running": False,
        # Apply default settings dari group
        "protect_content": default_settings.get("protect_content", False),
        "anti_external_telegram_links": default_settings.get("anti_external_telegram_links", False),
        "custom_texts": default_settings.get("custom_texts", {}),
        "media_caption_template": default_settings.get("media_caption_template", ""),
        "content_admin_ids": default_settings.get("content_admin_ids", []),
        "upload_admin_ids": default_settings.get("upload_admin_ids", []),
        "get_admin_ids": default_settings.get("get_admin_ids", []),
        "broadcast_admin_ids": default_settings.get("broadcast_admin_ids", []),
        "performance_settings": default_settings.get("performance_settings", {}),
        # Apply default channels
        "storage_channel": default_channels.get("storage_channel"),
        "required_channels": default_channels.get("required_channels", []),
        "created_at": now_utc(),
        "updated_at": now_utc(),
    }

    try:
        inserted = await db.bots.insert_one(bot_doc)
    except DuplicateKeyError:
        # Token sudah ada di DB (DuplicateKeyError pada index token_hash)
        existing_final = (
            await db.bots.find_one({"token_hash": token_hash(token)})
            or await db.bots.find_one({"bot_id": me.id})
            or await db.bots.find_one({"token": token})
        )

        if existing_final:
            # Update bot: assign group + update username/bot_id (mungkin data lama incomplete)
            update_fields: Dict[str, Any] = {
                "group_id": group_id,
                "label": group["name"],
                "username": me.username,
                "first_name": me.first_name,
                "bot_id": me.id,
                "updated_at": now_utc(),
            }
            for key in ["protect_content", "anti_external_telegram_links", "custom_texts", "media_caption_template",
                        "content_admin_ids", "upload_admin_ids", "get_admin_ids", "broadcast_admin_ids", "performance_settings"]:
                if key in default_settings:
                    update_fields[key] = default_settings[key]
            if default_channels.get("storage_channel"):
                update_fields["storage_channel"] = default_channels["storage_channel"]
            if default_channels.get("required_channels"):
                update_fields["required_channels"] = default_channels["required_channels"]
            await db.bots.update_one({"_id": existing_final["_id"]}, {"$set": update_fields})
            invalidate_bot_cache(existing_final["_id"])
            return {"message": f"Bot @{me.username} ditambahkan ke group '{group['name']}'.", "bot_id": str(existing_final["_id"]), "bot": serialize_doc(existing_final)}

        # Absolute fallback — seharusnya tidak pernah sampai sini
        return {"message": f"Bot @{me.username} ditambahkan ke group '{group['name']}'.", "bot_id": ""}
    saved = await db.bots.find_one({"_id": inserted.inserted_id})
    return {"message": f"Bot @{me.username} ditambahkan ke group '{group['name']}' dengan default settings.", "bot_id": str(inserted.inserted_id), "bot": serialize_doc(saved)}


@app.post("/api/bot-groups/{group_id}/move-bot/{bot_id}")
async def move_bot_to_group(group_id: str, bot_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Pindahkan bot yang sudah ada ke group lain."""
    try:
        group_oid = ObjectId(group_id)
        bot_oid = ObjectId(bot_id)
    except Exception:
        raise HTTPException(status_code=400, detail="ID tidak valid")
    group = await db.bot_groups.find_one({"_id": group_oid})
    if not group:
        raise HTTPException(status_code=404, detail="Group tidak ditemukan")
    bot_doc = await db.bots.find_one({"_id": bot_oid})
    if not bot_doc:
        raise HTTPException(status_code=404, detail="Bot tidak ditemukan")
    await db.bots.update_one({"_id": bot_oid}, {"$set": {"group_id": group_id, "label": group["name"], "updated_at": now_utc()}})
    invalidate_bot_cache(bot_oid)
    return {"message": f"Bot @{bot_doc.get('username', '?')} dipindahkan ke group '{group['name']}'."}


@app.post("/api/bot-groups/{group_id}/apply-settings")
async def apply_group_settings_to_all(group_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Apply default settings group ke SEMUA bot di group ini (bulk update)."""
    try:
        oid = ObjectId(group_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Group ID tidak valid")
    group = await db.bot_groups.find_one({"_id": oid})
    if not group:
        raise HTTPException(status_code=404, detail="Group tidak ditemukan")

    default_settings = group.get("default_settings") or {}
    default_channels = group.get("default_channels") or {}
    updates: Dict[str, Any] = {"updated_at": now_utc()}

    # Apply settings
    for key in ["protect_content", "anti_external_telegram_links", "custom_texts", "media_caption_template",
                "content_admin_ids", "upload_admin_ids", "get_admin_ids", "broadcast_admin_ids", "performance_settings"]:
        if key in default_settings:
            updates[key] = default_settings[key]
    # Apply channels
    if default_channels.get("storage_channel"):
        updates["storage_channel"] = default_channels["storage_channel"]
    if default_channels.get("required_channels"):
        updates["required_channels"] = default_channels["required_channels"]

    result = await db.bots.update_many({"group_id": group_id}, {"$set": updates})
    return {"message": f"Settings diterapkan ke {result.modified_count} bot di group '{group['name']}'.", "applied_count": result.modified_count}


@app.post("/api/bots/{bot_id}/settings")
async def update_bot_settings(bot_id: str, payload: BotSettingRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    bot_doc = await get_bot_doc_by_oid(bot_id)
    updates: Dict[str, Any] = {"updated_at": now_utc()}
    if payload.label is not None:
        updates["label"] = str(payload.label).strip()[:50]
    if payload.protect_content is not None:
        updates["protect_content"] = bool(payload.protect_content)
    if payload.anti_external_telegram_links is not None:
        updates["anti_external_telegram_links"] = bool(payload.anti_external_telegram_links)
    def clean_admin_list(values: Optional[List[int]]) -> List[int]:
        clean_ids: List[int] = []
        seen_ids = set()
        for raw_id in values or []:
            try:
                value = int(raw_id)
            except Exception:
                continue
            if value <= 0 or value == int(bot_doc.get("owner_id", 0)) or value in seen_ids:
                continue
            clean_ids.append(value)
            seen_ids.add(value)
        return clean_ids

    if payload.content_admin_ids is not None:
        updates["content_admin_ids"] = clean_admin_list(payload.content_admin_ids)
    if payload.upload_admin_ids is not None:
        updates["upload_admin_ids"] = clean_admin_list(payload.upload_admin_ids)
    if payload.get_admin_ids is not None:
        updates["get_admin_ids"] = clean_admin_list(payload.get_admin_ids)
    if payload.broadcast_admin_ids is not None:
        updates["broadcast_admin_ids"] = clean_admin_list(payload.broadcast_admin_ids)
    if payload.custom_texts is not None:
        clean_texts: Dict[str, str] = {}
        for key, value in payload.custom_texts.items():
            if key not in CUSTOM_TEXT_KEYS:
                continue
            text = str(value or "").strip()
            if len(text) > 3000:
                text = text[:3000]
            if text:
                clean_texts[key] = text
        updates["custom_texts"] = clean_texts
    if payload.media_caption_template is not None:
        caption_template = str(payload.media_caption_template or "").strip()
        if len(caption_template) > 3000:
            caption_template = caption_template[:3000]
        updates["media_caption_template"] = caption_template
    if payload.maintenance_mode is not None:
        updates["maintenance_mode"] = bool(payload.maintenance_mode)
    if payload.maintenance_message is not None:
        maintenance_message = str(payload.maintenance_message or "").strip() or DEFAULT_MAINTENANCE_MESSAGE
        if len(maintenance_message) > 3000:
            maintenance_message = maintenance_message[:3000]
        updates["maintenance_message"] = maintenance_message
    if payload.performance_settings is not None:
        updates["performance_settings"] = clean_performance_settings(payload.performance_settings.dict(exclude_none=True))
    await db.bots.update_one({"_id": bot_doc["_id"]}, {"$set": updates})
    invalidate_bot_cache(bot_doc["_id"])
    return {"message": "Setting bot disimpan.", "bot": serialize_doc(await db.bots.find_one({"_id": bot_doc["_id"]}))}


@app.post("/api/bots/{bot_id}/storage-channel")
async def set_bot_storage_channel(bot_id: str, payload: ChannelRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    bot_doc = await get_bot_doc_by_oid(bot_id)
    temp_bot = await get_bot_instance(bot_doc)
    try:
        channel = await resolve_storage_channel_pending(payload.channel, temp_bot)
    finally:
        await temp_bot.session.close()

    await db.bots.update_one(
        {"_id": bot_doc["_id"]},
        {"$set": {"storage_channel": channel, "updated_at": now_utc(), "validation_ok": False}},
    )
    invalidate_bot_cache(bot_doc["_id"])
    if channel.get("ok"):
        return {"message": "Channel Database bot disimpan dan sudah siap digunakan.", "storage_channel": channel}
    return {
        "message": "Channel Database disimpan. Status: menunggu bot dijadikan admin / izin Post Messages, lalu klik Validasi.",
        "storage_channel": channel,
    }


@app.post("/api/bots/{bot_id}/required-channels")
async def add_bot_required_channel(bot_id: str, payload: ChannelRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    bot_doc = await get_bot_doc_by_oid(bot_id)
    temp_bot = await get_bot_instance(bot_doc)
    try:
        channel = await resolve_channel(payload.channel, temp_bot, usage="required")
    finally:
        await temp_bot.session.close()

    channels = bot_doc.get("required_channels", []) or []
    channels = [c for c in channels if str(c.get("chat_id")) != str(channel["chat_id"])]
    channels.append(channel)

    await db.bots.update_one(
        {"_id": bot_doc["_id"]},
        {"$set": {"required_channels": channels, "updated_at": now_utc()}},
    )
    invalidate_bot_cache(bot_doc["_id"])
    return {"message": "Channel wajib join bot ditambahkan.", "channel": channel}


@app.delete("/api/bots/{bot_id}/required-channels/{chat_id}")
async def remove_bot_required_channel(bot_id: str, chat_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    bot_doc = await get_bot_doc_by_oid(bot_id)
    channels = [c for c in (bot_doc.get("required_channels", []) or []) if str(c.get("chat_id")) != str(chat_id)]
    await db.bots.update_one(
        {"_id": bot_doc["_id"]},
        {"$set": {"required_channels": channels, "updated_at": now_utc()}},
    )
    invalidate_bot_cache(bot_doc["_id"])
    return {"message": "Channel wajib join bot dihapus."}



@app.get("/api/bots/{bot_id}/webhook-health")
async def webhook_health(bot_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    bot_doc = await get_bot_doc_by_oid(bot_id)
    bot = await get_bot_instance(bot_doc)
    expected_url = build_webhook_url(bot_doc["_id"])
    try:
        info = await bot.get_webhook_info()
        data = {
            "ok": str(getattr(info, "url", "") or "") == expected_url,
            "expected_url": expected_url,
            "url": getattr(info, "url", "") or "",
            "pending_update_count": getattr(info, "pending_update_count", 0),
            "last_error_date": getattr(info, "last_error_date", None),
            "last_error_message": getattr(info, "last_error_message", None),
            "max_connections": getattr(info, "max_connections", None),
            "allowed_updates": getattr(info, "allowed_updates", None),
            "is_running": bool(bot_doc.get("is_running")),
            "run_mode": bot_doc.get("run_mode") or "",
            "bot_username": bot_doc.get("username") or "",
        }
        if data["last_error_date"] and not isinstance(data["last_error_date"], (str, int, float)):
            with suppress(Exception):
                data["last_error_date"] = data["last_error_date"].isoformat()
        return data
    except TelegramAPIError as exc:
        raise HTTPException(status_code=400, detail=f"Gagal cek webhook: {exc}") from exc
    finally:
        await bot.session.close()


@app.post("/api/bots/{bot_id}/validate")
async def validate_bot(bot_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """
    Validasi setup channel untuk 1 bot.

    Fitur ini sengaja tidak menjalankan/stop polling. Ia hanya mengecek:
    - token bot masih valid
    - Channel Database sudah diset dan bot bisa post/copy ke sana
    - Channel Wajib Join sudah diset dan bot bisa membaca channel

    Jika validasi sukses, data channel yang sudah dinormalisasi ikut disimpan ulang
    supaya dashboard memakai chat_id/title/username terbaru.
    """
    bot_doc = await get_bot_doc_by_oid(bot_id)
    temp_bot = await get_bot_instance(bot_doc)
    result = {
        "ok": False,
        "bot": bot_doc.get("username"),
        "bot_id": bot_doc.get("bot_id"),
        "storage_channel": None,
        "required_channels": [],
        "summary": [],
    }

    update_fields: Dict[str, Any] = {"last_validation_at": now_utc()}

    try:
        try:
            me = await temp_bot.get_me()
            result["bot"] = me.username
            result["bot_id"] = me.id
            result["summary"].append({"ok": True, "label": "Token bot", "detail": f"Valid: @{me.username}"})
            update_fields.update({"username": me.username, "bot_id": me.id, "name": me.full_name})
        except TelegramAPIError as exc:
            result["summary"].append({"ok": False, "label": "Token bot", "detail": f"Token tidak valid / tidak bisa diakses: {exc}"})
            await db.bots.update_one({"_id": bot_doc["_id"]}, {"$set": {**update_fields, "validation_ok": False}})
            return result

        storage = safe_storage_channel(bot_doc)
        if storage and (storage.get("input") or storage.get("chat_id")):
            storage_input = storage.get("input") or str(storage.get("chat_id"))
            checked_storage = await resolve_storage_channel_pending(storage_input, temp_bot)
            result["storage_channel"] = checked_storage
            update_fields["storage_channel"] = checked_storage
            if checked_storage.get("ok"):
                result["summary"].append({"ok": True, "label": "Channel Database", "detail": checked_storage.get("title") or checked_storage.get("username") or str(checked_storage.get("chat_id"))})
            else:
                result["summary"].append({"ok": False, "label": "Channel Database", "detail": checked_storage.get("detail") or "Menunggu bot admin."})
        else:
            result["storage_channel"] = {"ok": False, "detail": "Channel Database belum diset."}
            result["summary"].append({"ok": False, "label": "Channel Database", "detail": "Belum diset."})

        checked_required_channels: List[Dict[str, Any]] = []
        required_list = bot_doc.get("required_channels", []) or []
        if not required_list:
            result["summary"].append({"ok": False, "label": "Channel Wajib Join", "detail": "Belum ada channel wajib join."})
        for ch in required_list:
            channel_input = ch.get("input") or str(ch.get("chat_id"))
            try:
                checked = await resolve_channel(channel_input, temp_bot, usage="required")
                checked["ok"] = True
                checked["detail"] = "Bot bisa membaca channel untuk pengecekan wajib join."
                result["required_channels"].append(checked)
                checked_required_channels.append(checked)
            except HTTPException as exc:
                result["required_channels"].append({
                    "ok": False,
                    "input": channel_input,
                    "chat_id": ch.get("chat_id"),
                    "title": ch.get("title"),
                    "detail": exc.detail,
                })

        if checked_required_channels and len(checked_required_channels) == len(required_list):
            update_fields["required_channels"] = checked_required_channels
            result["summary"].append({"ok": True, "label": "Channel Wajib Join", "detail": f"{len(checked_required_channels)} channel valid."})
        elif required_list:
            invalid_count = len([c for c in result["required_channels"] if c.get("ok") is False])
            result["summary"].append({"ok": False, "label": "Channel Wajib Join", "detail": f"{invalid_count} channel bermasalah."})

        result["ok"] = bool(
            result["storage_channel"]
            and result["storage_channel"].get("ok")
            and required_list
            and all(ch.get("ok") for ch in result["required_channels"])
        )
        update_fields["validation_ok"] = result["ok"]
        await db.bots.update_one({"_id": bot_doc["_id"]}, {"$set": update_fields})
    finally:
        await temp_bot.session.close()

    return result


# Backward-compatible endpoint lama: kalau frontend lama masih menembak /api/settings/*, arahkan ke bot pertama.
async def first_bot_or_error() -> Dict[str, Any]:
    bot_doc = await db.bots.find_one({})
    if not bot_doc:
        raise HTTPException(status_code=400, detail="Tambahkan bot dulu.")
    return bot_doc


@app.post("/api/settings/storage-channel")
async def legacy_set_storage_channel(payload: ChannelRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    bot_doc = await first_bot_or_error()
    return await set_bot_storage_channel(str(bot_doc["_id"]), payload, True, db)


@app.post("/api/settings/required-channels")
async def legacy_add_required_channel(payload: ChannelRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    bot_doc = await first_bot_or_error()
    return await add_bot_required_channel(str(bot_doc["_id"]), payload, True, db)


@app.exception_handler(Exception)
async def global_error_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error: %s", exc)
    return JSONResponse(status_code=500, content={"detail": str(exc)})


# =========================
# AUTO CONTENT API
# =========================

@app.get("/api/bots/{bot_id}/auto-content")
async def get_auto_content(bot_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Ambil konfigurasi auto content bot."""
    bot_doc = await get_bot_doc_by_oid(bot_id)
    auto_config = bot_doc.get("auto_content") or {}
    queue_count = await db.auto_content_queue.count_documents({"bot_object_id": bot_id, "processed": False})
    return {
        "config": auto_config,
        "queue_count": queue_count,
        "defaults": {
            "hour": runtime_int("auto_content_hour"),
            "minute": runtime_int("auto_content_minute"),
            "batch_limit": runtime_int("auto_content_batch_limit"),
            "delay": runtime_float("auto_content_delay"),
            "caption_template": DEFAULT_AUTO_CONTENT_CAPTION,
        },
    }


@app.post("/api/bots/{bot_id}/auto-content")
async def set_auto_content_config(bot_id: str, payload: AutoContentConfig, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Set konfigurasi auto content: source channel, distribution channel, jadwal, caption."""
    bot_doc = await get_bot_doc_by_oid(bot_id)
    temp_bot = await get_bot_instance(bot_doc)

    try:
        # Resolve source channel (bot harus bisa baca)
        source = await resolve_channel(payload.source_channel, temp_bot, usage="required")

        # Resolve distribution channel (bot harus bisa post)
        distribution = await resolve_storage_channel_pending(payload.distribution_channel, temp_bot)
    finally:
        await temp_bot.session.close()

    config = {
        "source_channel": source,
        "distribution_channel": distribution,
        "batch_limit": max(1, min(payload.batch_limit or runtime_int("auto_content_batch_limit"), 500)),
        "schedule_hour": payload.schedule_hour if payload.schedule_hour is not None else runtime_int("auto_content_hour"),
        "schedule_minute": payload.schedule_minute if payload.schedule_minute is not None else runtime_int("auto_content_minute"),
        "caption_template": (str(payload.caption_template or DEFAULT_AUTO_CONTENT_CAPTION).strip())[:3000],
        "footer_text": (str(payload.footer_text or "").strip())[:1000],
        "enabled": payload.enabled,
        "updated_at": now_utc(),
    }

    await db.bots.update_one({"_id": bot_doc["_id"]}, {"$set": {"auto_content": config}})
    invalidate_bot_cache(bot_doc["_id"])
    return {"message": "Auto content config disimpan.", "config": config}


@app.delete("/api/bots/{bot_id}/auto-content")
async def delete_auto_content_config(bot_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Hapus/disable konfigurasi auto content."""
    bot_doc = await get_bot_doc_by_oid(bot_id)
    await db.bots.update_one({"_id": bot_doc["_id"]}, {"$unset": {"auto_content": ""}, "$set": {"updated_at": now_utc()}})
    invalidate_bot_cache(bot_doc["_id"])
    return {"message": "Auto content config dihapus."}


@app.post("/api/bots/{bot_id}/auto-content/trigger")
async def trigger_auto_content(bot_id: str, payload: AutoContentTriggerRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Trigger manual auto content dari panel."""
    bot_doc = await get_bot_doc_by_oid(bot_id)
    auto_config = bot_doc.get("auto_content") or {}
    if not auto_config.get("enabled", False):
        raise HTTPException(status_code=400, detail="Auto content belum diaktifkan.")

    distribution = auto_config.get("distribution_channel") or {}
    if not distribution.get("chat_id"):
        raise HTTPException(status_code=400, detail="Channel Distribusi belum diset.")

    queue_count = await db.auto_content_queue.count_documents({"bot_object_id": bot_id, "processed": False})
    if queue_count == 0:
        return {"ok": True, "message": "Tidak ada konten baru di antrian.", "total_processed": 0, "total_posted": 0}

    bot = await get_bot_instance(bot_doc)
    try:
        result = await run_auto_content_job(
            bot, bot_doc, bot_id,
            trigger="manual_api",
            batch_limit_override=payload.batch_limit,
        )
    finally:
        with suppress(Exception):
            await bot.session.close()

    return result


@app.get("/api/bots/{bot_id}/auto-content/history")
async def auto_content_history(bot_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Riwayat job auto content."""
    jobs = await db.auto_content_jobs.find({"bot_object_id": bot_id}).sort("created_at", -1).limit(20).to_list(length=20)
    return {"jobs": [serialize_doc(job) for job in jobs]}


@app.post("/api/bots/{bot_id}/auto-content/validate")
async def validate_auto_content(bot_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Validasi source & distribution channel untuk auto content."""
    bot_doc = await get_bot_doc_by_oid(bot_id)
    auto_config = bot_doc.get("auto_content") or {}
    result = {"ok": False, "source": None, "distribution": None, "summary": []}

    if not auto_config:
        result["summary"].append({"ok": False, "label": "Auto Content", "detail": "Belum dikonfigurasi."})
        return result

    temp_bot = await get_bot_instance(bot_doc)
    try:
        # Validasi source channel
        source = auto_config.get("source_channel") or {}
        if source.get("input") or source.get("chat_id"):
            source_input = source.get("input") or str(source.get("chat_id"))
            try:
                checked_source = await resolve_channel(source_input, temp_bot, usage="required")
                result["source"] = checked_source
                result["summary"].append({"ok": True, "label": "Channel Sumber", "detail": checked_source.get("title") or str(checked_source.get("chat_id"))})
            except HTTPException as exc:
                result["summary"].append({"ok": False, "label": "Channel Sumber", "detail": exc.detail})
        else:
            result["summary"].append({"ok": False, "label": "Channel Sumber", "detail": "Belum diset."})

        # Validasi distribution channel
        distribution = auto_config.get("distribution_channel") or {}
        if distribution.get("input") or distribution.get("chat_id"):
            dist_input = distribution.get("input") or str(distribution.get("chat_id"))
            checked_dist = await resolve_storage_channel_pending(dist_input, temp_bot)
            result["distribution"] = checked_dist
            if checked_dist.get("ok"):
                result["summary"].append({"ok": True, "label": "Channel Distribusi", "detail": checked_dist.get("title") or str(checked_dist.get("chat_id"))})
            else:
                result["summary"].append({"ok": False, "label": "Channel Distribusi", "detail": checked_dist.get("detail") or "Bot belum admin."})
        else:
            result["summary"].append({"ok": False, "label": "Channel Distribusi", "detail": "Belum diset."})

        result["ok"] = all(s.get("ok") for s in result["summary"])
    finally:
        await temp_bot.session.close()

    return result


# =========================
# CONTENT PLAN API (BOT CHAIN)
# =========================

@app.get("/api/content-plans")
async def list_content_plans(group_id: Optional[str] = None, _: bool = Depends(require_admin), __=Depends(require_db)):
    """List content plan. Kalau group_id dikirim, filter hanya plan yang bot chain-nya ada di group tersebut."""
    plans = await db.content_plans.find({}).sort("created_at", -1).to_list(length=200)

    # Filter per group: hanya tampilkan plan yang bot terluar (index -1) ada di group ini
    if group_id:
        group_bot_ids = set()
        group_bots = await db.bots.find({"group_id": group_id}, {"_id": 1}).to_list(length=200)
        for b in group_bots:
            group_bot_ids.add(str(b["_id"]))
        plans = [p for p in plans if p.get("bot_chain") and p["bot_chain"][-1] in group_bot_ids]

    # Tambah queue count per plan
    result = []
    for plan in plans:
        plan_id = str(plan["_id"])
        queue_count = await db.content_plan_queue.count_documents({"plan_id": plan_id, "processed": False})
        serialized = serialize_doc(plan)
        serialized["queue_count"] = queue_count
        result.append(serialized)
    # Ambil bot (filter per group juga)
    bot_query = {"group_id": group_id} if group_id else {}
    bots = await db.bots.find(bot_query, {"_id": 1, "username": 1, "first_name": 1, "bot_id": 1}).to_list(length=100)
    return {
        "plans": result,
        "bots": [serialize_doc(b) for b in bots],
    }


@app.post("/api/content-plans")
async def create_content_plan(payload: ContentPlanRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Buat content plan baru."""
    # Validasi bot chain — semua bot harus terdaftar di panel
    for bot_oid_str in payload.bot_chain:
        try:
            oid = ObjectId(bot_oid_str)
        except Exception:
            raise HTTPException(status_code=400, detail=f"Bot ID tidak valid: {bot_oid_str}")
        bot_doc = await db.bots.find_one({"_id": oid})
        if not bot_doc:
            raise HTTPException(status_code=400, detail=f"Bot tidak ditemukan: {bot_oid_str}")

    # Bot terluar (index -1) resolve source & distribution channel
    outer_bot_id = payload.bot_chain[-1]
    outer_oid = ObjectId(outer_bot_id)
    outer_bot_doc = await db.bots.find_one({"_id": outer_oid})
    outer_bot = await get_bot_instance(outer_bot_doc)

    # Bot terdalam (index 0) resolve source channel
    inner_bot_id = payload.bot_chain[0]
    inner_oid = ObjectId(inner_bot_id)
    inner_bot_doc = await db.bots.find_one({"_id": inner_oid})
    inner_bot = await get_bot_instance(inner_bot_doc)

    try:
        source = await resolve_channel(payload.source_channel, inner_bot, usage="required")
        distribution = await resolve_storage_channel_pending(payload.distribution_channel, outer_bot)
    finally:
        with suppress(Exception):
            await outer_bot.session.close()
        with suppress(Exception):
            await inner_bot.session.close()

    doc = {
        "name": str(payload.name).strip(),
        "bot_chain": payload.bot_chain,
        "source_channel": source,
        "distribution_channel": distribution,
        "batch_limit": max(1, min(payload.batch_limit or runtime_int("auto_content_batch_limit"), 500)),
        "schedule_hour": payload.schedule_hour if payload.schedule_hour is not None else runtime_int("auto_content_hour"),
        "schedule_minute": payload.schedule_minute if payload.schedule_minute is not None else runtime_int("auto_content_minute"),
        "schedules": payload.schedules or [],  # Multi-schedule: [{"hour": 6, "minute": 0, "batch": 1}, ...]
        "caption_template": (str(payload.caption_template or DEFAULT_AUTO_CONTENT_CAPTION).strip())[:3000],
        "footer_text": (str(payload.footer_text or "").strip())[:1000],
        "recycle_thumbnails": bool(payload.recycle_thumbnails) if payload.recycle_thumbnails is not None else False,
        "buttons": payload.buttons or [],
        "use_rich_message": bool(payload.use_rich_message) if payload.use_rich_message is not None else False,
        "rich_message_template": (str(payload.rich_message_template or "").strip())[:5000],
        "distribution_channels": payload.distribution_channels or [],
        "mirror_channels": payload.mirror_channels or [],
        "enabled": payload.enabled,
        "created_at": now_utc(),
        "updated_at": now_utc(),
    }

    result = await db.content_plans.insert_one(doc)
    saved = await db.content_plans.find_one({"_id": result.inserted_id})
    return {"message": f"Content plan '{doc['name']}' dibuat.", "plan": serialize_doc(saved)}


@app.get("/api/content-plans/{plan_id}")
async def get_content_plan(plan_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Detail satu content plan."""
    try:
        oid = ObjectId(plan_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Plan ID tidak valid")
    plan = await db.content_plans.find_one({"_id": oid})
    if not plan:
        raise HTTPException(status_code=404, detail="Content plan tidak ditemukan")
    queue_count = await db.content_plan_queue.count_documents({"plan_id": plan_id, "processed": False})
    serialized = serialize_doc(plan)
    serialized["queue_count"] = queue_count
    return serialized


@app.put("/api/content-plans/{plan_id}")
async def update_content_plan(plan_id: str, payload: ContentPlanRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Update content plan."""
    try:
        oid = ObjectId(plan_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Plan ID tidak valid")
    plan = await db.content_plans.find_one({"_id": oid})
    if not plan:
        raise HTTPException(status_code=404, detail="Content plan tidak ditemukan")

    for bot_oid_str in payload.bot_chain:
        try:
            bot_oid = ObjectId(bot_oid_str)
        except Exception:
            raise HTTPException(status_code=400, detail=f"Bot ID tidak valid: {bot_oid_str}")
        if not await db.bots.find_one({"_id": bot_oid}):
            raise HTTPException(status_code=400, detail=f"Bot tidak ditemukan: {bot_oid_str}")

    outer_bot_doc = await db.bots.find_one({"_id": ObjectId(payload.bot_chain[-1])})
    inner_bot_doc = await db.bots.find_one({"_id": ObjectId(payload.bot_chain[0])})
    outer_bot = await get_bot_instance(outer_bot_doc)
    inner_bot = await get_bot_instance(inner_bot_doc)

    try:
        source = await resolve_channel(payload.source_channel, inner_bot, usage="required")
        distribution = await resolve_storage_channel_pending(payload.distribution_channel, outer_bot)
    finally:
        with suppress(Exception):
            await outer_bot.session.close()
        with suppress(Exception):
            await inner_bot.session.close()

    updates = {
        "name": str(payload.name).strip(),
        "bot_chain": payload.bot_chain,
        "source_channel": source,
        "distribution_channel": distribution,
        "batch_limit": max(1, min(payload.batch_limit or runtime_int("auto_content_batch_limit"), 500)),
        "schedule_hour": payload.schedule_hour if payload.schedule_hour is not None else runtime_int("auto_content_hour"),
        "schedule_minute": payload.schedule_minute if payload.schedule_minute is not None else runtime_int("auto_content_minute"),
        "schedules": payload.schedules if payload.schedules is not None else plan.get("schedules", []),
        "caption_template": (str(payload.caption_template or DEFAULT_AUTO_CONTENT_CAPTION).strip())[:3000],
        "footer_text": (str(payload.footer_text or "").strip())[:1000],
        "recycle_thumbnails": bool(payload.recycle_thumbnails) if payload.recycle_thumbnails is not None else bool(plan.get("recycle_thumbnails", False)),
        "buttons": payload.buttons if payload.buttons is not None else plan.get("buttons", []),
        "use_rich_message": bool(payload.use_rich_message) if payload.use_rich_message is not None else bool(plan.get("use_rich_message", False)),
        "rich_message_template": (str(payload.rich_message_template).strip())[:5000] if payload.rich_message_template is not None else plan.get("rich_message_template", ""),
        "distribution_channels": payload.distribution_channels if payload.distribution_channels is not None else plan.get("distribution_channels", []),
        "mirror_channels": payload.mirror_channels if payload.mirror_channels is not None else plan.get("mirror_channels", []),
        "enabled": payload.enabled,
        "updated_at": now_utc(),
    }
    await db.content_plans.update_one({"_id": oid}, {"$set": updates})
    saved = await db.content_plans.find_one({"_id": oid})
    return {"message": "Content plan diperbarui.", "plan": serialize_doc(saved)}


@app.delete("/api/content-plans/{plan_id}")
async def delete_content_plan(plan_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Hapus content plan."""
    try:
        oid = ObjectId(plan_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Plan ID tidak valid")
    result = await db.content_plans.delete_one({"_id": oid})
    if not result.deleted_count:
        raise HTTPException(status_code=404, detail="Content plan tidak ditemukan")
    return {"message": "Content plan dihapus."}


@app.post("/api/content-plans/{plan_id}/trigger")
async def trigger_content_plan(plan_id: str, payload: ContentPlanTriggerRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Trigger manual content plan dari panel."""
    try:
        oid = ObjectId(plan_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Plan ID tidak valid")
    plan = await db.content_plans.find_one({"_id": oid})
    if not plan:
        raise HTTPException(status_code=404, detail="Content plan tidak ditemukan")
    if not plan.get("enabled"):
        raise HTTPException(status_code=400, detail="Content plan belum diaktifkan.")

    queue_count = await db.content_plan_queue.count_documents({"plan_id": plan_id, "processed": False})
    if queue_count == 0:
        return {"ok": True, "message": "Tidak ada konten baru di antrian.", "total_processed": 0, "total_posted": 0}

    result = await run_content_plan_job(plan, trigger="manual_api", batch_limit_override=payload.batch_limit)
    return result


@app.delete("/api/content-plans/{plan_id}/queue")
async def clear_content_plan_queue(plan_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Hapus semua antrian (stok media) untuk folder tertentu."""
    try:
        oid = ObjectId(plan_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Plan ID tidak valid")
    plan = await db.content_plans.find_one({"_id": oid})
    if not plan:
        raise HTTPException(status_code=404, detail="Folder tidak ditemukan")
    result = await db.content_plan_queue.delete_many({"plan_id": plan_id, "processed": False})
    return {"ok": True, "message": f"Antrian '{plan.get('name', '')}' dihapus.", "deleted": result.deleted_count}


@app.delete("/api/content-plans/queue/all")
async def clear_all_content_plan_queues(_: bool = Depends(require_admin), __=Depends(require_db)):
    """Hapus semua antrian (stok media) untuk semua folder."""
    result = await db.content_plan_queue.delete_many({"processed": False})
    return {"ok": True, "message": "Semua antrian dihapus.", "deleted": result.deleted_count}


@app.get("/api/content-plans/{plan_id}/history")
async def content_plan_history(plan_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Riwayat job content plan."""
    jobs = await db.content_plan_jobs.find({"plan_id": plan_id}).sort("created_at", -1).limit(20).to_list(length=20)
    return {"jobs": [serialize_doc(job) for job in jobs]}


@app.post("/api/content-plans/{plan_id}/toggle")
async def toggle_content_plan(plan_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Toggle enable/disable content plan."""
    try:
        oid = ObjectId(plan_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Plan ID tidak valid")
    plan = await db.content_plans.find_one({"_id": oid})
    if not plan:
        raise HTTPException(status_code=404, detail="Content plan tidak ditemukan")
    new_state = not bool(plan.get("enabled", False))
    await db.content_plans.update_one({"_id": oid}, {"$set": {"enabled": new_state, "updated_at": now_utc()}})
    return {"message": f"Content plan {'diaktifkan' if new_state else 'dinonaktifkan'}.", "enabled": new_state}


# =========================
# THUMBNAIL + CAPTION POOL API
# =========================

@app.get("/api/content-plans/{plan_id}/thumbnails")
async def list_thumbnails(plan_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """List semua thumbnail+caption pair untuk plan ini."""
    docs = await db.content_thumbnails.find({"plan_id": plan_id}).sort("created_at", -1).to_list(length=500)
    total = len(docs)
    used = len([d for d in docs if d.get("used")])
    available = total - used
    return {
        "items": [serialize_doc(d) for d in docs],
        "total": total,
        "used": used,
        "available": available,
    }


@app.post("/api/content-plans/{plan_id}/thumbnails")
async def add_thumbnail(plan_id: str, request: Request, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Tambah thumbnail+caption pair.

    Body JSON: { "caption": "...", "file_id": "..." }
    file_id didapat dari upload foto ke bot via endpoint /api/upload-thumbnail.
    """
    body = await request.json()
    caption = str(body.get("caption") or "").strip()
    file_id = str(body.get("file_id") or "").strip()

    if not caption:
        raise HTTPException(status_code=400, detail="Caption wajib diisi.")
    if not file_id:
        raise HTTPException(status_code=400, detail="file_id wajib diisi. Upload thumbnail dulu via /api/upload-thumbnail.")

    # Validasi plan exists
    try:
        oid = ObjectId(plan_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Plan ID tidak valid.")
    plan = await db.content_plans.find_one({"_id": oid})
    if not plan:
        raise HTTPException(status_code=404, detail="Content plan tidak ditemukan.")

    doc = {
        "plan_id": plan_id,
        "caption": caption[:3000],
        "file_id": file_id,
        "used": False,
        "used_at": None,
        "created_at": now_utc(),
    }
    result = await db.content_thumbnails.insert_one(doc)
    saved = await db.content_thumbnails.find_one({"_id": result.inserted_id})
    return {"message": "Thumbnail+caption ditambahkan.", "item": serialize_doc(saved)}


@app.post("/api/content-plans/{plan_id}/thumbnails/bulk")
async def add_thumbnails_bulk(plan_id: str, payload: ThumbnailCaptionBulkRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Tambah banyak thumbnail+caption pair sekaligus."""
    try:
        oid = ObjectId(plan_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Plan ID tidak valid.")
    plan = await db.content_plans.find_one({"_id": oid})
    if not plan:
        raise HTTPException(status_code=404, detail="Content plan tidak ditemukan.")

    added = 0
    for item in payload.items:
        caption = str(item.get("caption") or "").strip()
        file_id = str(item.get("file_id") or "").strip()
        if not caption or not file_id:
            continue
        doc = {
            "plan_id": plan_id,
            "caption": caption[:3000],
            "file_id": file_id,
            "used": False,
            "used_at": None,
            "created_at": now_utc(),
        }
        await db.content_thumbnails.insert_one(doc)
        added += 1

    return {"message": f"{added} thumbnail+caption ditambahkan.", "added": added}


@app.post("/api/content-plans/{plan_id}/thumbnails/import-captions")
async def import_captions_txt(plan_id: str, request: Request, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Import caption dari file .txt (1 baris = 1 caption).

    Form fields:
    - file: file .txt
    - mode: "append" (default, tambahkan) atau "replace" (hapus semua caption lama, ganti baru)
    """
    try:
        oid = ObjectId(plan_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Plan ID tidak valid.")
    plan = await db.content_plans.find_one({"_id": oid})
    if not plan:
        raise HTTPException(status_code=404, detail="Content plan tidak ditemukan.")

    form = await request.form()
    file = form.get("file")
    mode = str(form.get("mode") or "append").strip().lower()
    if not file:
        raise HTTPException(status_code=400, detail="File .txt wajib diupload.")

    # Mode replace: hapus semua entry lama dulu
    deleted_count = 0
    if mode == "replace":
        del_result = await db.content_thumbnails.delete_many({"plan_id": plan_id})
        deleted_count = del_result.deleted_count

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="File kosong.")

    # Decode content
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = content.decode("latin-1")
        except Exception:
            raise HTTPException(status_code=400, detail="File tidak bisa dibaca. Gunakan encoding UTF-8.")

    # Parse caption: support 2 mode
    # 1. Kalau file mengandung separator "---" → split per blok (1 blok = 1 caption, bisa multi-baris)
    # 2. Kalau tidak ada "---" → fallback: 1 baris = 1 caption (behavior lama)
    if "\n---" in text or text.strip().startswith("---"):
        # Mode blok: split per "---"
        blocks = re.split(r"\n---\s*\n?|\n?---\s*\n", text)
        lines = [block.strip() for block in blocks if block.strip()]
    else:
        # Mode baris (legacy): 1 baris = 1 caption
        lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise HTTPException(status_code=400, detail="File tidak berisi caption. Isi 1 caption per baris, atau pisahkan dengan --- untuk caption multi-baris.")

    # Cek apakah ada entry yang sudah punya foto tapi caption kosong
    empty_caption_entries = await db.content_thumbnails.find(
        {"plan_id": plan_id, "caption": "", "file_id": {"$ne": ""}}
    ).sort("created_at", 1).to_list(length=len(lines))

    added = 0
    paired_with_existing = 0

    for i, caption in enumerate(lines):
        if len(caption) > 3000:
            caption = caption[:3000]

        if i < len(empty_caption_entries):
            # Pasangkan dengan entry yang sudah punya foto tapi caption kosong
            await db.content_thumbnails.update_one(
                {"_id": empty_caption_entries[i]["_id"]},
                {"$set": {"caption": caption, "updated_at": now_utc()}},
            )
            paired_with_existing += 1
        else:
            # Buat entry baru (caption saja, foto kosong)
            doc = {
                "plan_id": plan_id,
                "caption": caption,
                "file_id": "",
                "used": False,
                "used_at": None,
                "created_at": now_utc(),
            }
            await db.content_thumbnails.insert_one(doc)
            added += 1

    total = added + paired_with_existing
    msg = f"{total} caption diproses."
    if mode == "replace":
        msg = f"Mode replace: {deleted_count} data lama dihapus. " + msg
    if paired_with_existing:
        msg += f" {paired_with_existing} dipasangkan dengan foto yang sudah ada."
    if added:
        msg += f" {added} caption baru ditambahkan (belum ada foto)."

    return {"message": msg, "added": added, "paired_with_existing": paired_with_existing, "total_lines": len(lines), "deleted_old": deleted_count, "mode": mode}


@app.post("/api/content-plans/{plan_id}/thumbnails/pair-photos")
async def pair_photos_with_captions(plan_id: str, request: Request, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Upload foto dan pasangkan dengan caption. Proses di background agar tidak timeout.

    Form fields:
    - file0, file1, ...: multiple foto files
    - bot_id: (opsional)
    - mode: "append" (default) atau "replace"

    Response langsung, proses di background. Poll GET .../thumbnails/upload-status untuk progress.
    """
    try:
        oid = ObjectId(plan_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Plan ID tidak valid.")
    plan = await db.content_plans.find_one({"_id": oid})
    if not plan:
        raise HTTPException(status_code=404, detail="Content plan tidak ditemukan.")

    form = await request.form()
    bot_id = str(form.get("bot_id") or "").strip()
    mode = str(form.get("mode") or "append").strip().lower()

    # Mode replace: hapus semua entry lama
    if mode == "replace":
        await db.content_thumbnails.delete_many({"plan_id": plan_id})

    # Kumpulkan semua file content (baca ke memory dulu sebelum background)
    file_data_list: List[Dict[str, Any]] = []
    for key in form:
        if key.startswith("file"):
            f = form[key]
            if hasattr(f, "read"):
                content = await f.read()
                if content:
                    file_data_list.append({
                        "content": content,
                        "filename": str(getattr(f, "filename", f"thumb.jpg") or "thumb.jpg"),
                    })

    if not file_data_list:
        raise HTTPException(status_code=400, detail="Upload minimal 1 foto.")

    # Ambil bot TERLUAR dari plan ini (yang akan post ke distribusi)
    # file_id harus dari bot yang sama dengan yang nanti kirim ke channel distribusi
    plan_bot_chain = plan.get("bot_chain") or []
    outer_bot_oid = plan_bot_chain[-1] if plan_bot_chain else None

    if bot_id:
        try:
            bot_doc = await db.bots.find_one({"_id": ObjectId(bot_id), "is_running": True})
        except Exception:
            bot_doc = None
    elif outer_bot_oid:
        try:
            bot_doc = await db.bots.find_one({"_id": ObjectId(outer_bot_oid), "is_running": True})
        except Exception:
            bot_doc = await db.bots.find_one({"is_running": True})
    else:
        bot_doc = await db.bots.find_one({"is_running": True})

    if not bot_doc or not bot_doc.get("token"):
        raise HTTPException(status_code=400, detail="Tidak ada bot aktif untuk upload. Pastikan bot terluar di chain sudah running.")
    owner_id = int(bot_doc.get("owner_id") or 0)
    if not owner_id:
        raise HTTPException(status_code=400, detail="Bot belum punya owner_id.")

    # Buat job tracking
    job_id = str(ObjectId())
    await db.thumbnail_upload_jobs.update_one(
        {"_id": job_id},
        {"$set": {
            "plan_id": plan_id,
            "status": "processing",
            "total": len(file_data_list),
            "processed": 0,
            "paired": 0,
            "failed": 0,
            "started_at": now_utc(),
        }},
        upsert=True,
    )

    # Background task
    async def _process_photos():
        bot = Bot(bot_doc["token"], default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        paired = 0
        failed = 0
        try:
            # Ambil/buat entries untuk pasangkan
            unpaired = await db.content_thumbnails.find(
                {"plan_id": plan_id, "file_id": ""}
            ).sort("created_at", 1).to_list(length=len(file_data_list))

            if not unpaired:
                unpaired = []
                for i in range(len(file_data_list)):
                    doc = {"plan_id": plan_id, "caption": "", "file_id": "", "used": False, "used_at": None, "created_at": now_utc()}
                    res = await db.content_thumbnails.insert_one(doc)
                    doc["_id"] = res.inserted_id
                    unpaired.append(doc)

            for i, (fdata, caption_doc) in enumerate(zip(file_data_list, unpaired)):
                try:
                    photo_file = BufferedInputFile(fdata["content"], filename=fdata["filename"])
                    msg = await bot.send_photo(chat_id=owner_id, photo=photo_file, caption="🖼")
                    if msg.photo:
                        await db.content_thumbnails.update_one(
                            {"_id": caption_doc["_id"]},
                            {"$set": {"file_id": msg.photo[-1].file_id, "updated_at": now_utc()}},
                        )
                        paired += 1
                    with suppress(TelegramAPIError):
                        await bot.delete_message(chat_id=owner_id, message_id=msg.message_id)
                except Exception as exc:
                    failed += 1
                    logger.warning("Photo upload failed %s: %s", i, exc)
                # Update progress
                await db.thumbnail_upload_jobs.update_one(
                    {"_id": job_id},
                    {"$set": {"processed": i + 1, "paired": paired, "failed": failed}},
                )
                await asyncio.sleep(0.3)
        finally:
            with suppress(Exception):
                await bot.session.close()
            await db.thumbnail_upload_jobs.update_one(
                {"_id": job_id},
                {"$set": {"status": "done", "paired": paired, "failed": failed, "processed": len(file_data_list), "finished_at": now_utc()}},
            )

    asyncio.create_task(_process_photos())
    return {"message": "Upload dimulai di background.", "job_id": job_id, "total": len(file_data_list)}


@app.post("/api/content-plans/{plan_id}/thumbnails/pair-zip")
async def pair_zip_with_captions(plan_id: str, request: Request, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Upload .zip berisi foto. Proses di background agar tidak timeout.

    Form fields:
    - file: file .zip (max 50MB)
    - bot_id: (opsional)
    - mode: "append" (default) atau "replace"
    """
    import zipfile
    import io

    try:
        oid = ObjectId(plan_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Plan ID tidak valid.")
    plan = await db.content_plans.find_one({"_id": oid})
    if not plan:
        raise HTTPException(status_code=404, detail="Content plan tidak ditemukan.")

    form = await request.form()
    file = form.get("file")
    bot_id = str(form.get("bot_id") or "").strip()
    mode = str(form.get("mode") or "append").strip().lower()

    if mode == "replace":
        await db.content_thumbnails.delete_many({"plan_id": plan_id})

    if not file:
        raise HTTPException(status_code=400, detail="File .zip wajib diupload.")

    file_content = await file.read()
    if not file_content:
        raise HTTPException(status_code=400, detail="File kosong.")
    if len(file_content) > 50 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File terlalu besar (max 50MB).")

    try:
        zip_buffer = io.BytesIO(file_content)
        zf = zipfile.ZipFile(zip_buffer, "r")
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="File bukan .zip yang valid.")

    image_extensions = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
    image_files = sorted([
        name for name in zf.namelist()
        if not name.startswith("__MACOSX") and not name.startswith(".")
        and any(name.lower().endswith(ext) for ext in image_extensions)
    ])

    if not image_files:
        raise HTTPException(status_code=400, detail="Tidak ada file gambar di dalam zip.")

    # Baca semua image data ke memory
    images_data: List[Dict[str, Any]] = []
    for img_name in image_files:
        try:
            data = zf.read(img_name)
            if data and len(data) >= 100:
                images_data.append({"content": data, "filename": img_name.split("/")[-1] or "thumb.jpg"})
        except Exception:
            continue
    zf.close()

    if not images_data:
        raise HTTPException(status_code=400, detail="Tidak ada gambar valid di dalam zip.")

    # Ambil bot TERLUAR dari plan ini (file_id harus dari bot yang sama yang post ke distribusi)
    plan_bot_chain = plan.get("bot_chain") or []
    outer_bot_oid = plan_bot_chain[-1] if plan_bot_chain else None

    if bot_id:
        try:
            bot_doc = await db.bots.find_one({"_id": ObjectId(bot_id), "is_running": True})
        except Exception:
            bot_doc = None
    elif outer_bot_oid:
        try:
            bot_doc = await db.bots.find_one({"_id": ObjectId(outer_bot_oid), "is_running": True})
        except Exception:
            bot_doc = await db.bots.find_one({"is_running": True})
    else:
        bot_doc = await db.bots.find_one({"is_running": True})

    if not bot_doc or not bot_doc.get("token"):
        raise HTTPException(status_code=400, detail="Tidak ada bot aktif untuk upload.")
    owner_id = int(bot_doc.get("owner_id") or 0)
    if not owner_id:
        raise HTTPException(status_code=400, detail="Bot belum punya owner_id.")

    # Buat job tracking
    job_id = str(ObjectId())
    await db.thumbnail_upload_jobs.update_one(
        {"_id": job_id},
        {"$set": {
            "plan_id": plan_id,
            "status": "processing",
            "total": len(images_data),
            "processed": 0,
            "paired": 0,
            "failed": 0,
            "started_at": now_utc(),
        }},
        upsert=True,
    )

    # Background task
    async def _process_zip():
        bot = Bot(bot_doc["token"], default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        paired = 0
        failed = 0
        try:
            unpaired = await db.content_thumbnails.find(
                {"plan_id": plan_id, "file_id": ""}
            ).sort("created_at", 1).to_list(length=len(images_data))

            if not unpaired:
                unpaired = []
                for i in range(len(images_data)):
                    doc = {"plan_id": plan_id, "caption": "", "file_id": "", "used": False, "used_at": None, "created_at": now_utc()}
                    res = await db.content_thumbnails.insert_one(doc)
                    doc["_id"] = res.inserted_id
                    unpaired.append(doc)

            for i, (img, caption_doc) in enumerate(zip(images_data, unpaired)):
                try:
                    photo_file = BufferedInputFile(img["content"], filename=img["filename"])
                    msg = await bot.send_photo(chat_id=owner_id, photo=photo_file, caption="🖼")
                    if msg.photo:
                        await db.content_thumbnails.update_one(
                            {"_id": caption_doc["_id"]},
                            {"$set": {"file_id": msg.photo[-1].file_id, "updated_at": now_utc()}},
                        )
                        paired += 1
                    with suppress(TelegramAPIError):
                        await bot.delete_message(chat_id=owner_id, message_id=msg.message_id)
                except Exception as exc:
                    failed += 1
                    logger.warning("Zip upload failed %s: %s", img["filename"], exc)
                await db.thumbnail_upload_jobs.update_one(
                    {"_id": job_id},
                    {"$set": {"processed": i + 1, "paired": paired, "failed": failed}},
                )
                await asyncio.sleep(0.3)
        finally:
            with suppress(Exception):
                await bot.session.close()
            await db.thumbnail_upload_jobs.update_one(
                {"_id": job_id},
                {"$set": {"status": "done", "paired": paired, "failed": failed, "processed": len(images_data), "finished_at": now_utc()}},
            )

    asyncio.create_task(_process_zip())
    return {"message": "Upload zip dimulai di background.", "job_id": job_id, "total": len(images_data)}


@app.get("/api/content-plans/{plan_id}/thumbnails/upload-status/{job_id}")
async def get_upload_status(plan_id: str, job_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Cek progress upload thumbnail background job."""
    doc = await db.thumbnail_upload_jobs.find_one({"_id": job_id, "plan_id": plan_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Job tidak ditemukan.")
    return {
        "job_id": job_id,
        "status": doc.get("status", "unknown"),
        "total": doc.get("total", 0),
        "processed": doc.get("processed", 0),
        "paired": doc.get("paired", 0),
        "failed": doc.get("failed", 0),
        "started_at": doc.get("started_at"),
        "finished_at": doc.get("finished_at"),
    }


@app.delete("/api/content-plans/{plan_id}/thumbnails/{thumb_id}")
async def delete_thumbnail(plan_id: str, thumb_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Hapus 1 thumbnail+caption pair."""
    try:
        oid = ObjectId(thumb_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Thumbnail ID tidak valid.")
    result = await db.content_thumbnails.delete_one({"_id": oid, "plan_id": plan_id})
    if not result.deleted_count:
        raise HTTPException(status_code=404, detail="Thumbnail tidak ditemukan.")
    return {"message": "Thumbnail dihapus."}


@app.post("/api/content-plans/{plan_id}/thumbnails/reset")
async def reset_thumbnails(plan_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Reset semua thumbnail jadi belum dipakai (bisa dipakai ulang)."""
    result = await db.content_thumbnails.update_many(
        {"plan_id": plan_id, "used": True},
        {"$set": {"used": False, "used_at": None}},
    )
    return {"message": f"{result.modified_count} thumbnail di-reset.", "reset_count": result.modified_count}


@app.delete("/api/content-plans/{plan_id}/thumbnails")
async def delete_all_thumbnails(plan_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Hapus semua thumbnail+caption untuk plan ini."""
    result = await db.content_thumbnails.delete_many({"plan_id": plan_id})
    return {"message": f"{result.deleted_count} thumbnail dihapus.", "deleted": result.deleted_count}


@app.post("/api/upload-thumbnail")
async def upload_thumbnail_to_bot(request: Request, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Upload foto thumbnail via multipart form. Bot pertama yang aktif dipakai untuk upload.

    Form fields:
    - file: foto file (multipart)
    - bot_id: (opsional) bot_object_id yang dipakai untuk upload. Kalau kosong, pakai bot pertama yang running.

    Return: { file_id: "..." } — file_id ini yang disimpan di thumbnail pair.
    """
    from fastapi import UploadFile, File as FastAPIFile
    import io

    form = await request.form()
    file = form.get("file")
    bot_id = str(form.get("bot_id") or "").strip()

    if not file:
        raise HTTPException(status_code=400, detail="File foto wajib diupload.")

    file_content = await file.read()
    if not file_content:
        raise HTTPException(status_code=400, detail="File kosong.")
    if len(file_content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File terlalu besar (max 10MB).")

    # Ambil bot untuk upload
    if bot_id:
        try:
            bot_doc = await db.bots.find_one({"_id": ObjectId(bot_id), "is_running": True})
        except Exception:
            bot_doc = None
    else:
        bot_doc = await db.bots.find_one({"is_running": True})

    if not bot_doc or not bot_doc.get("token"):
        raise HTTPException(status_code=400, detail="Tidak ada bot aktif untuk upload. Start minimal 1 bot dulu.")

    # Upload foto ke Telegram via bot → dapat file_id
    bot = Bot(bot_doc["token"], default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        # Kirim ke Saved Messages bot (chat_id = bot_id)
        owner_id = int(bot_doc.get("owner_id") or 0)
        if not owner_id:
            raise HTTPException(status_code=400, detail="Bot belum punya owner_id. Set Default Owner dulu.")

        filename = str(getattr(file, "filename", "thumbnail.jpg") or "thumbnail.jpg")
        photo_file = BufferedInputFile(file_content, filename=filename)
        msg = await bot.send_photo(
            chat_id=owner_id,
            photo=photo_file,
            caption="🖼 Thumbnail uploaded via panel",
        )

        if not msg.photo:
            raise HTTPException(status_code=500, detail="Upload gagal — tidak ada foto di response.")

        file_id = msg.photo[-1].file_id

        # Hapus pesan agar tidak spam
        with suppress(TelegramAPIError):
            await bot.delete_message(chat_id=owner_id, message_id=msg.message_id)

        return {"file_id": file_id, "filename": filename}
    except TelegramAPIError as exc:
        raise HTTPException(status_code=400, detail=f"Upload gagal: {exc}")
    finally:
        with suppress(Exception):
            await bot.session.close()


# =========================
# ASSISTANT / BARTER CHECKER API
# =========================

@app.get("/api/assistant/status")
async def assistant_status(_: bool = Depends(require_admin), __=Depends(require_db)):
    """Cek status assistant."""
    if not barter_checker:
        return {"configured": False, "logged_in": False, "listening": False,
                "message": "TELEGRAM_API_ID dan TELEGRAM_API_HASH belum diset di ENV."}
    logged_in = await barter_checker.is_logged_in()
    return {
        "configured": True,
        "logged_in": logged_in,
        "listening": barter_checker._running,
        "message": "Assistant aktif." if logged_in else "Assistant belum login.",
    }


@app.post("/api/assistant/send-code")
async def assistant_send_code(payload: AssistantSendCodeRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    if not barter_checker:
        raise HTTPException(status_code=400, detail="TELEGRAM_API_ID dan TELEGRAM_API_HASH belum diset.")
    result = await barter_checker.send_code(payload.phone)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Gagal kirim kode."))
    return {"message": "Kode OTP dikirim ke Telegram.", "phone_code_hash": result.get("phone_code_hash")}


@app.post("/api/assistant/verify-code")
async def assistant_verify_code(payload: AssistantVerifyCodeRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    if not barter_checker:
        raise HTTPException(status_code=400, detail="TELEGRAM_API_ID dan TELEGRAM_API_HASH belum diset.")
    result = await barter_checker.verify_code(
        phone=payload.phone, code=payload.code,
        password=payload.password, phone_code_hash=payload.phone_code_hash,
    )
    if not result.get("ok"):
        status_code = 422 if result.get("need_2fa") else 400
        raise HTTPException(status_code=status_code, detail=result.get("error", "Verifikasi gagal."))
    return result


@app.post("/api/assistant/logout")
async def assistant_logout(_: bool = Depends(require_admin), __=Depends(require_db)):
    if not barter_checker:
        raise HTTPException(status_code=400, detail="Assistant belum dikonfigurasi.")
    return await barter_checker.logout()


@app.post("/api/assistant/reset")
async def assistant_reset(_: bool = Depends(require_admin), __=Depends(require_db)):
    """Stop semua monitoring, hapus data hari ini, reset cache. Fresh start."""
    if not barter_checker:
        raise HTTPException(status_code=400, detail="Assistant belum dikonfigurasi.")
    today = now_app_tz().strftime("%Y-%m-%d")
    # Hapus semua barter_lists hari ini
    deleted = await db.barter_lists.delete_many({"date": today})
    # Hapus SEMUA flag rekap (bukan hanya hari ini, untuk menghindari edge case timezone)
    await db.barter_recap_flags.delete_many({})
    # Clear join cache dan flood cache
    barter_checker._joined_channels.clear()
    barter_checker._flooded_until.clear()
    barter_checker._channel_errors.clear()
    # Restart scheduler agar tidak stuck di "tunggu besok"
    global _barter_scheduler_task
    if _barter_scheduler_task:
        _barter_scheduler_task.cancel()
        with suppress(asyncio.CancelledError):
            await _barter_scheduler_task
    _barter_scheduler_task = asyncio.create_task(_barter_scheduler())
    return {
        "ok": True,
        "message": "Reset berhasil. Data hari ini dihapus, flag rekap direset, cache dibersihkan, scheduler di-restart.",
        "deleted_lists": deleted.deleted_count,
    }


@app.get("/api/assistant/groups")
async def assistant_get_groups(_: bool = Depends(require_admin), __=Depends(require_db)):
    """List group yang dimonitor untuk barter."""
    docs = await db.barter_groups.find({}).to_list(length=100)
    return {"groups": [serialize_doc(doc) for doc in docs]}


@app.post("/api/assistant/groups")
async def assistant_add_group(request: Request, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Tambah group. type='list' untuk list barter, type='content' untuk link konten."""
    if not barter_checker:
        raise HTTPException(status_code=400, detail="Assistant belum dikonfigurasi.")
    body = await request.json()
    chat_id = int(body.get("chat_id") or 0)
    title = str(body.get("title") or "")
    group_type = str(body.get("type") or "list").strip()
    if group_type not in ("list", "content"):
        group_type = "list"
    if not chat_id:
        raise HTTPException(status_code=400, detail="chat_id wajib diisi.")
    return await barter_checker.add_monitored_group(chat_id, title, group_type)


@app.get("/api/assistant/content-links")
async def assistant_get_content_links(_: bool = Depends(require_admin), __=Depends(require_db)):
    """List link konten yang disimpan dari group konten."""
    if not barter_checker:
        raise HTTPException(status_code=400, detail="Assistant belum dikonfigurasi.")
    links = await barter_checker.get_content_links()
    return {"links": links, "count": len(links)}


@app.delete("/api/assistant/content-links")
async def assistant_clear_content_links(_: bool = Depends(require_admin), __=Depends(require_db)):
    """Hapus semua link konten."""
    if not barter_checker:
        raise HTTPException(status_code=400, detail="Assistant belum dikonfigurasi.")
    return await barter_checker.clear_content_links()


@app.delete("/api/assistant/groups/{chat_id}")
async def assistant_remove_group(chat_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Hapus group dari monitoring."""
    if not barter_checker:
        raise HTTPException(status_code=400, detail="Assistant belum dikonfigurasi.")
    return await barter_checker.remove_monitored_group(int(chat_id))


@app.post("/api/assistant/check-barter")
async def assistant_check_barter(payload: AssistantCheckBarterRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Manual trigger cek barter dari website."""
    if not barter_checker:
        raise HTTPException(status_code=400, detail="Assistant belum dikonfigurasi.")
    if not await barter_checker.is_logged_in():
        raise HTTPException(status_code=400, detail="Assistant belum login.")
    if not is_barter_list_message(payload.text):
        raise HTTPException(status_code=400, detail="Format list tidak valid. Minimal 3 slot: XX-XX = link")

    sections = parse_barter_sections(payload.text)
    if not sections:
        raise HTTPException(status_code=400, detail="Tidak ada slot yang bisa di-parse.")

    bot_usernames = await barter_checker.get_bot_usernames()
    if not bot_usernames:
        raise HTTPException(status_code=400, detail="Belum ada bot terdaftar di panel.")

    results = await barter_checker.check_barter_list(sections, bot_usernames, payload.only_passed_slots)
    report = barter_checker.format_report(results, "realtime" if payload.only_passed_slots else "rekap")
    return {"report": report, "results": results, "bot_usernames_checked": bot_usernames}


@app.get("/api/assistant/barter-history")
async def assistant_barter_history(_: bool = Depends(require_admin), __=Depends(require_db)):
    docs = await db.barter_lists.find({}).sort("created_at", -1).limit(20).to_list(length=20)
    return {"lists": [serialize_doc(doc) for doc in docs]}


# =========================
# ASSISTANT EXTRA ACCOUNTS (Multi-Account Rotation)
# =========================

@app.get("/api/assistant/extra/accounts")
async def assistant_extra_accounts(_: bool = Depends(require_admin), __=Depends(require_db)):
    """List semua extra account untuk rotation."""
    if not barter_checker:
        return {"accounts": [], "message": "Assistant belum dikonfigurasi."}
    docs = await barter_checker.get_extra_sessions()
    accounts = []
    for doc in docs:
        accounts.append({
            "session_id": str(doc.get("_id", "")),
            "phone": doc.get("phone", ""),
            "updated_at": doc.get("updated_at", ""),
        })
    return {"accounts": accounts, "total": len(accounts)}


@app.post("/api/assistant/extra/send-code")
async def assistant_extra_send_code(payload: AssistantSendCodeRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Kirim kode login untuk extra account."""
    if not barter_checker:
        raise HTTPException(status_code=400, detail="Assistant belum dikonfigurasi.")
    # Gunakan temp client terpisah untuk extra account
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    client = TelegramClient(StringSession(), TELEGRAM_API_ID, TELEGRAM_API_HASH)
    await client.connect()
    try:
        result = await client.send_code_request(payload.phone)
        # Simpan temp client di memory untuk verify nanti
        if not hasattr(barter_checker, "_extra_temp_clients"):
            barter_checker._extra_temp_clients = {}
        barter_checker._extra_temp_clients[payload.phone] = {
            "client": client,
            "phone_code_hash": result.phone_code_hash,
        }
        return {"ok": True, "phone_code_hash": result.phone_code_hash}
    except Exception as exc:
        await client.disconnect()
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/assistant/extra/verify-code")
async def assistant_extra_verify_code(payload: AssistantVerifyCodeRequest, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Verifikasi kode dan simpan extra account."""
    if not barter_checker:
        raise HTTPException(status_code=400, detail="Assistant belum dikonfigurasi.")
    temp_data = getattr(barter_checker, "_extra_temp_clients", {}).get(payload.phone)
    if not temp_data:
        raise HTTPException(status_code=400, detail="Kirim kode dulu untuk nomor ini.")
    client = temp_data["client"]
    phone_code_hash = payload.phone_code_hash or temp_data["phone_code_hash"]
    try:
        await client.sign_in(payload.phone, payload.code, phone_code_hash=phone_code_hash)
    except Exception as exc:
        err = str(exc).lower()
        if "two" in err or "2fa" in err or "password" in err:
            if payload.password:
                try:
                    await client.sign_in(password=payload.password)
                except Exception as exc2:
                    await client.disconnect()
                    raise HTTPException(status_code=400, detail=f"Password 2FA salah: {exc2}")
            else:
                return {"ok": False, "error": "Akun memiliki 2FA. Masukkan password.", "need_2fa": True}
        else:
            await client.disconnect()
            raise HTTPException(status_code=400, detail=str(exc))

    session_string = client.session.save()
    await client.disconnect()
    # Simpan ke MongoDB
    result = await barter_checker.add_extra_session(session_string, payload.phone)
    # Cleanup temp
    barter_checker._extra_temp_clients.pop(payload.phone, None)
    # Reload extra clients
    await barter_checker._init_extra_clients()
    return result


@app.delete("/api/assistant/extra/accounts/{session_id}")
async def assistant_extra_delete(session_id: str, _: bool = Depends(require_admin), __=Depends(require_db)):
    """Hapus extra account."""
    if not barter_checker:
        raise HTTPException(status_code=400, detail="Assistant belum dikonfigurasi.")
    await db.assistant_sessions.delete_one({"_id": session_id})
    # Reload extra clients
    await barter_checker._init_extra_clients()
    return {"ok": True, "message": f"Account {session_id} dihapus."}


async def _barter_scheduler():
    """Background scheduler: recheck setiap BARTER_RECHECK_INTERVAL detik + rekap jam BARTER_CHECK_HOUR:BARTER_CHECK_MINUTE WIB."""
    while True:
        try:
            now = now_app_tz()
            current_hour = now.hour
            current_minute = now.minute
            today = now.strftime("%Y-%m-%d")

            # Kalau sudah lewat jam:menit rekap, cek apakah rekap hari ini sudah jalan
            if (current_hour > BARTER_CHECK_HOUR) or (current_hour == BARTER_CHECK_HOUR and current_minute >= BARTER_CHECK_MINUTE):
                # Cek flag rekap hari ini
                recap_done = False
                if db is not None:
                    flag = await db.barter_recap_flags.find_one({"_id": today})
                    recap_done = bool(flag)

                if not recap_done:
                    # Cek apakah ada list barter hari ini — kalau kosong, skip rekap
                    has_lists = False
                    if db is not None:
                        has_lists = bool(await db.barter_lists.find_one({"date": today}))

                    if has_lists:
                        # Jalankan rekap final
                        if barter_checker and await barter_checker.is_logged_in():
                            logger.info("Barter scheduler: running daily recap...")
                            await barter_checker.run_daily_recap()
                            # Matikan monitoring untuk hari ini
                            if db is not None:
                                await db.barter_lists.update_many(
                                    {"date": today, "monitoring": True},
                                    {"$set": {"monitoring": False}},
                                )
                                # Set flag agar tidak double recap
                                await db.barter_recap_flags.update_one(
                                    {"_id": today},
                                    {"$set": {"done": True, "at": datetime.now(timezone.utc)}},
                                    upsert=True,
                                )
                            logger.info("Barter scheduler: daily recap done, monitoring stopped.")
                    else:
                        logger.info("Barter scheduler: no lists today, skipping recap.")

                # Kalau rekap sudah done, tunggu besok
                # Kalau belum ada list, tetap loop (tunggu list masuk)
                if recap_done:
                    # Ringkasan mingguan: kirim setiap Minggu malam setelah rekap
                    if now.weekday() == 6:  # 6 = Sunday
                        weekly_flag = await db.barter_recap_flags.find_one({"_id": f"weekly_{today}"})
                        if not weekly_flag and barter_checker:
                            with suppress(Exception):
                                await barter_checker.run_weekly_summary()
                                await db.barter_recap_flags.update_one(
                                    {"_id": f"weekly_{today}"},
                                    {"$set": {"done": True, "at": datetime.now(timezone.utc)}},
                                    upsert=True,
                                )
                                logger.info("Barter scheduler: weekly summary sent.")

                    from datetime import timedelta
                    tomorrow = now.replace(hour=0, minute=5, second=0, microsecond=0) + timedelta(days=1)
                    wait = (tomorrow - now).total_seconds()
                    await asyncio.sleep(max(wait, 60))
                    continue
                else:
                    # Belum ada list atau rekap baru selesai, cek lagi nanti
                    await asyncio.sleep(BARTER_RECHECK_INTERVAL)
                    continue

            # Periodic recheck (hanya kalau belum jam rekap)
            if barter_checker and await barter_checker.is_logged_in():
                # --- Reminder kalau admin belum kirim list ---
                if current_hour in BARTER_REMINDER_HOURS and db is not None:
                    reminder_flag_id = f"reminder_{today}_{current_hour}"
                    reminder_done = bool(await db.barter_recap_flags.find_one({"_id": reminder_flag_id}))
                    if not reminder_done:
                        with suppress(Exception):
                            await barter_checker.send_no_list_reminder(reminder_hour=current_hour)
                        await db.barter_recap_flags.update_one(
                            {"_id": reminder_flag_id},
                            {"$set": {"done": True, "at": datetime.now(timezone.utc)}},
                            upsert=True,
                        )

                await barter_checker.run_periodic_recheck()

            await asyncio.sleep(BARTER_RECHECK_INTERVAL)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception("Barter scheduler error: %s", exc)
            await asyncio.sleep(60)


_barter_scheduler_task: Optional[asyncio.Task] = None


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=PORT, reload=False, log_level="info", access_log=False)

