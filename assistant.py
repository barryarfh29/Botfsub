"""
Barter Checker Assistant — Userbot Telethon.

Semua dihandle oleh userbot (akun Telegram biasa):
- Userbot join group admin → detect list barter otomatis
- Userbot join channel barter lawan → scan post
- Cari link bot kamu (t.me/NamaBot?start=xxx) di channel lawan
- Cek view + jam posting
- Kirim laporan ke group admin

Tidak perlu bot utama di group. Tidak perlu admin terdaftar di panel.
Cukup daftarkan group ID dari website.
"""

import asyncio
import logging
import os
import re
import time
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from telethon import TelegramClient, events
from telethon.errors import (
    ChannelPrivateError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    UserAlreadyParticipantError,
)
from telethon.sessions import StringSession
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest

logger = logging.getLogger("assistant")

JOIN_DELAY_SECONDS = float(os.getenv("BARTER_JOIN_DELAY", "5.0") or "5.0")
FLOOD_WAIT_THRESHOLD = int(os.getenv("BARTER_FLOOD_THRESHOLD", "120") or "120")  # Tunggu otomatis kalau flood <= ini (detik)
SCAN_MESSAGE_LIMIT = 200  # Scan lebih banyak agar konten lama juga terscan
APP_TZ = ZoneInfo("Asia/Jakarta")


def now_wib() -> datetime:
    return datetime.now(APP_TZ)


def parse_invite_hash(url: str) -> Optional[str]:
    """Extract invite hash dari link private channel."""
    # Normalize: replace fullwidth plus and URL-encoded plus
    url_normalized = url.strip().replace("\uff0b", "+").replace("%2B", "+").replace("%2b", "+")
    patterns = [
        r"(?:https?://)?(?:www\.)?t\.me/\+([A-Za-z0-9_-]+)",
        r"(?:https?://)?(?:www\.)?t\.me/joinchat/([A-Za-z0-9_-]+)",
        r"(?:https?://)?(?:www\.)?telegram\.me/\+([A-Za-z0-9_-]+)",
        r"(?:https?://)?(?:www\.)?telegram\.me/joinchat/([A-Za-z0-9_-]+)",
    ]
    for pattern in patterns:
        m = re.search(pattern, url_normalized)
        if m:
            return m.group(1)
    return None


def parse_public_username(url: str) -> Optional[str]:
    """Extract username dari link publik atau @username."""
    url = url.strip()
    if url.startswith("@"):
        return url.lstrip("@").strip()
    # Reject private invite links (contain + or joinchat)
    if "/+" in url or "/joinchat/" in url:
        return None
    # Also reject fullwidth plus and URL-encoded plus
    if "/\uff0b" in url or "/%2B" in url or "/%2b" in url:
        return None
    patterns = [
        r"(?:https?://)?(?:www\.)?t\.me/([A-Za-z0-9_]{5,32})(?:\?|$|/|$)",
    ]
    for pattern in patterns:
        m = re.search(pattern, url.strip())
        if m:
            username = m.group(1)
            if username in ("joinchat",):
                return None
            return username
    return None


def parse_barter_list(text: str) -> List[Dict[str, Any]]:
    """Parse list barter. Format: XX-XX = link/username [emoji/note]"""
    lines = text.strip().splitlines()
    slots: List[Dict[str, Any]] = []
    slot_pattern = re.compile(r"(\d{1,2})\s*[-–]\s*(\d{1,2})\s*=\s*(.+)", re.IGNORECASE)

    for line in lines:
        line = line.strip()
        m = slot_pattern.match(line)
        if not m:
            continue
        hour_start = int(m.group(1))
        hour_end = int(m.group(2))
        target_raw = m.group(3).strip()

        url_match = re.search(r"(https?://[^\s]+|@[A-Za-z0-9_]{5,32})", target_raw)
        if not url_match:
            continue

        target = url_match.group(1).strip()
        invite_hash = parse_invite_hash(target)
        public_username = parse_public_username(target) if not invite_hash else None

        slots.append({
            "slot": f"{hour_start:02d}-{hour_end:02d}",
            "hour_start": hour_start,
            "hour_end": hour_end,
            "target": target,
            "invite_hash": invite_hash,
            "public_username": public_username,
        })
    return slots


def parse_barter_sections(text: str) -> List[Dict[str, Any]]:
    """Parse multiple channel sections dari satu pesan."""
    sections: List[Dict[str, Any]] = []
    parts = re.split(r"\n(?=[A-Z].*?t\.me.*?-\d+k)", text.strip())

    for part in parts:
        part = part.strip()
        if not part:
            continue
        first_line = part.split("\n")[0].strip()
        channel_name = ""
        channel_link = ""
        header_m = re.match(r"(.+?)\s+((?:https?://)?t\.me/[^\s]+)", first_line)
        if header_m:
            channel_name = header_m.group(1).strip()
            channel_link = header_m.group(2).strip()

        slots = parse_barter_list(part)
        if slots:
            sections.append({
                "channel_name": channel_name or "Barter",
                "channel_link": channel_link,
                "slots": slots,
            })

    if not sections:
        slots = parse_barter_list(text)
        if slots:
            sections.append({"channel_name": "Barter", "channel_link": "", "slots": slots})
    return sections


def is_barter_list_message(text: str) -> bool:
    """Deteksi apakah pesan berisi list barter (minimal 3 slot)."""
    if not text:
        return False
    slot_pattern = re.compile(r"\d{1,2}\s*[-–]\s*\d{1,2}\s*=\s*\S+")
    return len(slot_pattern.findall(text)) >= 3


def slot_already_passed(hour_start: int, hour_end: int) -> bool:
    """Selalu return True — semua slot langsung dicek realtime."""
    return True


class BarterChecker:
    """Userbot checker — handle semua: detect list, join, scan, kirim laporan."""

    def __init__(self, api_id: int, api_hash: str, db):
        self.api_id = api_id
        self.api_hash = api_hash
        self.db = db
        self.client: Optional[TelegramClient] = None
        self._running = False
        self._listener_task: Optional[asyncio.Task] = None
        self._phone_code_hash: Optional[str] = None
        self._temp_client: Optional[TelegramClient] = None
        self._temp_phone: Optional[str] = None
        # Cache channel yang sudah di-join: key = invite_hash atau username, value = entity
        self._joined_channels: Dict[str, Any] = {}
        # Multi-account: extra clients untuk rotate saat flood
        self._extra_clients: List[TelegramClient] = []
        self._flooded_until: Dict[int, float] = {}  # client_index -> timestamp flood habis
        # Blacklist: channel yang error berkali-kali, skip di cek berikutnya
        # key = cache_key (invite_hash/username), value = error count
        self._channel_errors: Dict[str, int] = {}
        BLACKLIST_THRESHOLD = 3  # skip setelah 3x error berturut-turut
        # Batch: kumpulkan list yang masuk dalam 30 detik sebelum proses
        self._pending_lists: Dict[int, List[Dict[str, Any]]] = {}  # chat_id -> list of pending items
        self._batch_tasks: Dict[int, asyncio.Task] = {}  # chat_id -> batch timer task

    async def _get_session_string(self) -> Optional[str]:
        doc = await self.db.assistant_sessions.find_one({"_id": "active"})
        return doc.get("session_string") if doc else None

    async def _save_session_string(self, session_string: str, phone: str = ""):
        await self.db.assistant_sessions.update_one(
            {"_id": "active"},
            {"$set": {"session_string": session_string, "phone": phone,
                      "updated_at": datetime.now(timezone.utc)}},
            upsert=True,
        )

    async def get_extra_sessions(self) -> List[Dict[str, Any]]:
        """Ambil semua extra session untuk multi-account rotation."""
        docs = await self.db.assistant_sessions.find({"_id": {"$ne": "active"}}).to_list(length=10)
        return docs

    async def add_extra_session(self, session_string: str, phone: str = "") -> Dict[str, Any]:
        """Tambah extra account untuk rotation."""
        session_id = f"extra_{phone or int(time.time())}"
        await self.db.assistant_sessions.update_one(
            {"_id": session_id},
            {"$set": {"session_string": session_string, "phone": phone,
                      "updated_at": datetime.now(timezone.utc)}},
            upsert=True,
        )
        return {"ok": True, "message": f"Extra account {phone} ditambahkan.", "session_id": session_id}

    async def _init_extra_clients(self):
        """Initialize extra clients dari MongoDB untuk rotation."""
        self._extra_clients = []
        extra_sessions = await self.get_extra_sessions()
        for doc in extra_sessions:
            ss = doc.get("session_string")
            if not ss:
                continue
            try:
                client = TelegramClient(StringSession(ss), self.api_id, self.api_hash)
                await client.connect()
                if await client.is_user_authorized():
                    self._extra_clients.append(client)
                else:
                    await client.disconnect()
            except Exception:
                continue
        if self._extra_clients:
            logger.info("Loaded %d extra accounts for rotation.", len(self._extra_clients))

    def _get_available_client(self) -> Optional[TelegramClient]:
        """Get client yang tidak sedang flood. Prioritas: extra dulu, lalu main."""
        now_ts = time.time()
        # Prioritas: extra clients dulu (agar main tidak kena flood dari join/scan)
        for i, client in enumerate(self._extra_clients, start=1):
            if self._flooded_until.get(i, 0) <= now_ts:
                return client
        # Fallback ke main client kalau tidak ada extra
        if self.client and self._flooded_until.get(0, 0) <= now_ts:
            return self.client
        # Semua flood — return extra pertama atau main
        if self._extra_clients:
            return self._extra_clients[0]
        return self.client

    def _get_worker_client(self) -> Optional[TelegramClient]:
        """Get client khusus untuk join/scan channel (hindari pakai main client).
        Main client hanya dipakai kalau tidak ada extra sama sekali."""
        now_ts = time.time()
        # Pakai extra clients untuk kerja berat
        for i, client in enumerate(self._extra_clients, start=1):
            if self._flooded_until.get(i, 0) <= now_ts:
                return client
        # Tidak ada extra yang available — fallback ke main
        if self.client and self._flooded_until.get(0, 0) <= now_ts:
            return self.client
        return self._extra_clients[0] if self._extra_clients else self.client

    def _mark_flooded(self, client: TelegramClient, seconds: int):
        """Tandai client sebagai flooded."""
        now_ts = time.time()
        if client is self.client:
            self._flooded_until[0] = now_ts + seconds
        else:
            for i, c in enumerate(self._extra_clients, start=1):
                if c is client:
                    self._flooded_until[i] = now_ts + seconds
                    break

    async def is_logged_in(self) -> bool:
        # Kalau listener aktif, pasti sudah login
        if self.client and self._running:
            return True
        session_string = await self._get_session_string()
        if not session_string:
            return False
        try:
            client = TelegramClient(StringSession(session_string), self.api_id, self.api_hash)
            await client.connect()
            authorized = await client.is_user_authorized()
            await client.disconnect()
            return authorized
        except Exception:
            return False

    async def send_code(self, phone: str) -> Dict[str, Any]:
        client = TelegramClient(StringSession(), self.api_id, self.api_hash)
        await client.connect()
        try:
            result = await client.send_code_request(phone)
            self._phone_code_hash = result.phone_code_hash
            self._temp_client = client
            self._temp_phone = phone
            return {"ok": True, "phone_code_hash": result.phone_code_hash}
        except Exception as exc:
            await client.disconnect()
            return {"ok": False, "error": str(exc)}

    async def verify_code(self, phone: str, code: str,
                          password: Optional[str] = None,
                          phone_code_hash: Optional[str] = None) -> Dict[str, Any]:
        client = self._temp_client
        if not client:
            return {"ok": False, "error": "Kirim kode dulu."}
        try:
            h = phone_code_hash or self._phone_code_hash
            await client.sign_in(phone, code, phone_code_hash=h)
        except Exception as exc:
            err = str(exc).lower()
            if "two" in err or "2fa" in err or "password" in err:
                if password:
                    try:
                        await client.sign_in(password=password)
                    except Exception as exc2:
                        await client.disconnect()
                        return {"ok": False, "error": f"Password 2FA salah: {exc2}"}
                else:
                    return {"ok": False, "error": "Akun memiliki 2FA. Masukkan password.", "need_2fa": True}
            else:
                await client.disconnect()
                return {"ok": False, "error": str(exc)}

        session_string = client.session.save()
        await self._save_session_string(session_string, phone)
        await client.disconnect()
        self._temp_client = None
        self._phone_code_hash = None
        # Start listener setelah login
        await self.start_listener()
        return {"ok": True, "message": "Login berhasil. Assistant aktif."}

    async def get_client(self) -> Optional[TelegramClient]:
        """Get a Telegram client. Reuse listener client if active, otherwise create new."""
        if self.client and self._running:
            # Listener aktif — gunakan client yang sama, jangan buat koneksi baru
            return self.client
        session_string = await self._get_session_string()
        if not session_string:
            return None
        client = TelegramClient(StringSession(session_string), self.api_id, self.api_hash)
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            return None
        return client

    def _is_shared_client(self, client: Optional[TelegramClient]) -> bool:
        """Check if client is the shared listener client (should NOT be disconnected)."""
        return client is not None and client is self.client

    async def logout(self) -> Dict[str, Any]:
        await self.stop_listener()
        client = await self.get_client()
        if client:
            with suppress(Exception):
                await client.log_out()
            await client.disconnect()
        await self.db.assistant_sessions.delete_one({"_id": "active"})
        return {"ok": True, "message": "Assistant logged out."}

    async def get_monitored_groups(self) -> List[int]:
        """Ambil list group ID yang dimonitor untuk list barter."""
        docs = await self.db.barter_groups.find({"type": {"$ne": "content"}}).to_list(length=100)
        return [int(doc["chat_id"]) for doc in docs if doc.get("chat_id")]

    async def get_content_groups(self) -> List[int]:
        """Ambil list group ID khusus admin kirim link konten."""
        docs = await self.db.barter_groups.find({"type": "content"}).to_list(length=100)
        return [int(doc["chat_id"]) for doc in docs if doc.get("chat_id")]

    async def add_monitored_group(self, chat_id: int, title: str = "", group_type: str = "list") -> Dict[str, Any]:
        """Tambah group. type='list' untuk list barter, type='content' untuk link konten."""
        await self.db.barter_groups.update_one(
            {"chat_id": chat_id},
            {"$set": {"chat_id": chat_id, "title": title, "type": group_type,
                      "updated_at": datetime.now(timezone.utc)},
             "$setOnInsert": {"created_at": datetime.now(timezone.utc)}},
            upsert=True,
        )
        label = "Group List Barter" if group_type == "list" else "Group Konten"
        return {"ok": True, "message": f"{label} {chat_id} ditambahkan."}

    async def remove_monitored_group(self, chat_id: int) -> Dict[str, Any]:
        await self.db.barter_groups.delete_one({"chat_id": chat_id})
        return {"ok": True, "message": f"Group {chat_id} dihapus."}

    async def save_content_links(self, chat_id: int, links: List[str]):
        """Simpan link konten yang dikirim admin di group konten."""
        if not links:
            return
        for link in links:
            await self.db.barter_content_links.update_one(
                {"link": link},
                {"$set": {
                    "link": link,
                    "chat_id": chat_id,
                    "updated_at": datetime.now(timezone.utc),
                }, "$setOnInsert": {"created_at": datetime.now(timezone.utc)}},
                upsert=True,
            )

    async def get_content_links(self) -> List[str]:
        """Ambil semua link konten yang harus dicari di channel barter."""
        docs = await self.db.barter_content_links.find({}).sort("created_at", -1).limit(100).to_list(length=100)
        return [doc["link"] for doc in docs if doc.get("link")]

    async def clear_content_links(self) -> Dict[str, Any]:
        """Hapus semua link konten."""
        result = await self.db.barter_content_links.delete_many({})
        return {"ok": True, "deleted": result.deleted_count}

    async def get_bot_usernames(self) -> List[str]:
        """Ambil semua username bot dari panel."""
        rows = await self.db.bots.find(
            {"username": {"$exists": True, "$ne": None}}, {"username": 1}
        ).to_list(length=None)
        usernames = []
        for row in rows:
            u = str(row.get("username") or "").strip().lstrip("@").lower()
            if u:
                usernames.append(u)
        return usernames

    async def join_channel(self, client: TelegramClient, slot: Dict[str, Any]) -> Dict[str, Any]:
        """Join channel dan return entity yang valid untuk iter_messages.
        Kalau gagal, coba akun lain. Kalau flood, rotate atau tunggu."""
        invite_hash = slot.get("invite_hash")
        public_username = slot.get("public_username")
        cache_key = invite_hash or public_username
        
        # Cek cache dulu — kalau sudah pernah join, langsung return entity
        if cache_key and cache_key in self._joined_channels:
            entity = self._joined_channels[cache_key]
            if entity:
                return {"ok": True, "entity": entity}

        # Blacklist: skip channel yang error berkali-kali
        if cache_key and self._channel_errors.get(cache_key, 0) >= 3:
            return {"ok": False, "error": "Blacklisted (error 3x+)"}

        # Pilih worker client (extra dulu, main hanya fallback)
        active_client = self._get_worker_client() or client

        try:
            entity = await self._do_join(active_client, slot)
            if entity:
                # Validasi entity: coba get_entity by ID untuk dapat object yang valid
                try:
                    valid_entity = await active_client.get_entity(entity.id)
                    self._joined_channels[cache_key] = valid_entity
                    # Reset error count kalau berhasil
                    if cache_key:
                        self._channel_errors.pop(cache_key, None)
                    return {"ok": True, "entity": valid_entity}
                except Exception:
                    # get_entity gagal, pakai entity asli
                    self._joined_channels[cache_key] = entity
                    if cache_key:
                        self._channel_errors.pop(cache_key, None)
                    return {"ok": True, "entity": entity}
            else:
                return {"ok": False, "error": "Gagal resolve channel"}

        except FloodWaitError as exc:
            return await self._handle_flood_join(active_client, slot, exc)
        except InviteHashExpiredError:
            if cache_key:
                self._channel_errors[cache_key] = self._channel_errors.get(cache_key, 0) + 1
            return {"ok": False, "error": "Link expired"}
        except InviteHashInvalidError:
            if cache_key:
                self._channel_errors[cache_key] = self._channel_errors.get(cache_key, 0) + 1
            return {"ok": False, "error": "Link invalid"}
        except ChannelPrivateError:
            if cache_key:
                self._channel_errors[cache_key] = self._channel_errors.get(cache_key, 0) + 1
            return {"ok": False, "error": "Channel private/banned"}
        except Exception as exc:
            # Coba akun lain sebelum menyerah
            alt_client = self._get_available_client()
            if alt_client and alt_client is not active_client:
                try:
                    entity = await self._do_join(alt_client, slot)
                    if entity:
                        try:
                            valid_entity = await alt_client.get_entity(entity.id)
                            self._joined_channels[cache_key] = valid_entity
                            return {"ok": True, "entity": valid_entity}
                        except Exception:
                            self._joined_channels[cache_key] = entity
                            return {"ok": True, "entity": entity}
                except Exception:
                    pass
            return {"ok": False, "error": str(exc)[:50]}

    async def _do_join(self, client: TelegramClient, slot: Dict[str, Any]):
        """Actual join logic — return entity atau raise exception."""
        invite_hash = slot.get("invite_hash")
        public_username = slot.get("public_username")

        # Safety: if public_username looks like an invite hash, correct it
        if public_username and ('+' in public_username or len(public_username) > 32):
            invite_hash = public_username
            public_username = None
            slot["invite_hash"] = invite_hash
            slot["public_username"] = None

        if public_username:
            try:
                return await client.get_entity(public_username)
            except FloodWaitError:
                raise
            except Exception:
                try:
                    await client(JoinChannelRequest(public_username))
                    return await client.get_entity(public_username)
                except UserAlreadyParticipantError:
                    return await client.get_entity(public_username)

        elif invite_hash:
            from telethon.tl.functions.messages import CheckChatInviteRequest

            # Cek apakah sudah join — ChatInviteAlready punya .chat
            try:
                invite_info = await client(CheckChatInviteRequest(invite_hash))
                if hasattr(invite_info, "chat") and invite_info.chat:
                    chat = invite_info.chat
                    # Get full entity with access_hash for iter_messages to work
                    try:
                        return await client.get_entity(chat.id)
                    except Exception:
                        return chat
            except FloodWaitError:
                raise
            except Exception:
                pass

            # Belum join — coba import
            try:
                result = await client(ImportChatInviteRequest(invite_hash))
                if hasattr(result, "chats") and result.chats:
                    chat = result.chats[0]
                    try:
                        return await client.get_entity(chat.id)
                    except Exception:
                        return chat
            except UserAlreadyParticipantError:
                # Sudah join — retry CheckChatInviteRequest after short delay
                await asyncio.sleep(2)
                try:
                    invite_info = await client(CheckChatInviteRequest(invite_hash))
                    if hasattr(invite_info, "chat") and invite_info.chat:
                        chat = invite_info.chat
                        try:
                            return await client.get_entity(chat.id)
                        except Exception:
                            return chat
                except Exception:
                    pass
                # Last resort: resolve from dialogs
                return await self._resolve_private_entity(client, invite_hash)

        return None

    async def _handle_flood_join(self, flooded_client: TelegramClient,
                                  slot: Dict[str, Any], exc: FloodWaitError) -> Dict[str, Any]:
        """Handle flood: rotate ke akun lain, atau tunggu kalau di bawah threshold."""
        seconds = exc.seconds
        self._mark_flooded(flooded_client, seconds)

        # Coba rotate ke akun lain yang tidak flood
        alt_client = self._get_available_client()
        if alt_client and alt_client is not flooded_client:
            logger.info("Flood %ds on account, rotating to another account...", seconds)
            await asyncio.sleep(2)
            return await self.join_channel(alt_client, slot)

        # Tidak ada akun lain — tunggu kalau di bawah threshold
        if seconds <= FLOOD_WAIT_THRESHOLD:
            logger.info("Flood wait %ds (under threshold %ds), waiting...", seconds, FLOOD_WAIT_THRESHOLD)
            await asyncio.sleep(seconds + 1)
            return await self.join_channel(flooded_client, slot)

        # Flood terlalu lama, semua akun kena — kirim notifikasi ke group
        await self._notify_flood_to_groups(seconds)
        return {"ok": False, "error": f"Flood wait {seconds}s"}

    async def _notify_flood_to_groups(self, seconds: int):
        """Kirim notifikasi flood ke group yang dimonitor (hanya 1x per flood period)."""
        now_ts = time.time()
        # Cegah spam: hanya kirim 1x per 10 menit
        last_notif = getattr(self, "_last_flood_notif", 0)
        if now_ts - last_notif < 600:
            return
        self._last_flood_notif = now_ts

        minutes = (seconds + 59) // 60
        msg = (
            f"⚠️ <b>Semua akun kena flood wait.</b>\n"
            f"Cek ulang akan dilanjutkan dalam ~{minutes} menit.\n\n"
            f"💡 Tambah extra account di panel untuk mengurangi flood."
        )
        monitored = await self.get_monitored_groups()
        if self.client and monitored:
            for chat_id in monitored[:3]:  # max 3 group agar tidak spam
                with suppress(Exception):
                    await self.client.send_message(int(chat_id), msg, parse_mode="html")
                    await asyncio.sleep(1)

    async def _resolve_private_entity(self, client: TelegramClient, invite_hash: str):
        """Resolve entity private channel dari dialogs setelah sudah join."""
        # Tunggu sebentar agar Telegram sync dialogs
        await asyncio.sleep(1)
        # Coba resolve dari CheckChatInviteRequest + get_entity untuk full access_hash
        try:
            from telethon.tl.functions.messages import CheckChatInviteRequest
            invite_info = await client(CheckChatInviteRequest(invite_hash))
            if hasattr(invite_info, "chat") and invite_info.chat:
                chat = invite_info.chat
                try:
                    return await client.get_entity(chat.id)
                except Exception:
                    return chat
        except Exception:
            pass

        # Fallback: scan recent dialogs dan cari channel yang baru di-join
        async for dialog in client.iter_dialogs(limit=100):
            ent = dialog.entity
            if hasattr(ent, "broadcast") or hasattr(ent, "megagroup"):
                # Test apakah bisa baca pesan
                try:
                    msgs = await client.get_messages(ent, limit=1)
                    if msgs:
                        return ent
                except Exception:
                    continue
        return None

    async def scan_channel(self, client: TelegramClient, slot: Dict[str, Any],
                           bot_usernames: List[str],
                           content_links: Optional[List[str]] = None,
                           entity=None) -> Dict[str, Any]:
        """Scan pesan di channel, cari link bot atau exact link dari group konten."""
        invite_hash = slot.get("invite_hash")
        public_username = slot.get("public_username")

        # Safety: if public_username looks like an invite hash, correct it
        if public_username and ('+' in public_username or len(public_username) > 32):
            invite_hash = public_username
            public_username = None
            slot["invite_hash"] = invite_hash
            slot["public_username"] = None
        try:
            # Entity bisa sudah di-pass dari join_channel
            if not entity:
                if public_username:
                    entity = await client.get_entity(public_username)
                elif invite_hash:
                    entity = await self._resolve_private_entity(client, invite_hash)

            if not entity:
                return {"ok": False, "found": False, "error": "Gagal resolve channel"}

            # Validate entity has required attributes for iter_messages
            if not hasattr(entity, 'id'):
                return {"ok": False, "found": False, "error": "Entity tidak valid"}

            # Build patterns: exact content links + bot username patterns
            search_patterns = []

            # Exact link dari group konten (prioritas utama)
            if content_links:
                for link in content_links:
                    escaped = re.escape(link.strip())
                    search_patterns.append(re.compile(escaped, re.IGNORECASE))

            # Fallback: bot username patterns
            for username in bot_usernames:
                search_patterns.append(re.compile(
                    rf"(?:https?://)?t\.me/{re.escape(username)}(?:\?start=\S+)?",
                    re.IGNORECASE,
                ))
                search_patterns.append(re.compile(
                    rf"@{re.escape(username)}\b", re.IGNORECASE,
                ))

            found_messages = []
            async for message in client.iter_messages(entity, limit=SCAN_MESSAGE_LIMIT):
                text = message.text or message.message or ""

                # Extract URLs from inline buttons (reply_markup)
                button_urls: List[str] = []
                if message.reply_markup and hasattr(message.reply_markup, "rows"):
                    for row in message.reply_markup.rows:
                        for button in row.buttons:
                            if hasattr(button, "url") and button.url:
                                button_urls.append(button.url)

                # Skip only if both text and button URLs are empty
                if not text and not button_urls:
                    continue

                matched = False
                for pattern in search_patterns:
                    if text and pattern.search(text):
                        matched = True
                        break
                    for url in button_urls:
                        if pattern.search(url):
                            matched = True
                            break
                    if matched:
                        break

                if matched:
                    post_time = message.date
                    if post_time and post_time.tzinfo is None:
                        post_time = post_time.replace(tzinfo=timezone.utc)
                    found_messages.append({
                        "message_id": message.id,
                        "date": post_time,
                        "views": getattr(message, "views", None),
                    })

            if found_messages:
                latest = found_messages[0]
                pt_wib = latest["date"].astimezone(APP_TZ) if latest["date"] else None
                return {
                    "ok": True, "found": True,
                    "views": latest.get("views"),
                    "post_time_str": pt_wib.strftime("%H:%M WIB") if pt_wib else "?",
                    "message_count": len(found_messages),
                    "message_id": latest.get("message_id"),
                }
            return {"ok": True, "found": False}

        except ChannelPrivateError:
            # Retry once after 2 seconds (join may not have propagated yet)
            if not slot.get("_retry_private"):
                slot["_retry_private"] = True
                await asyncio.sleep(2)
                try:
                    return await self.scan_channel(client, slot, bot_usernames, content_links, entity=entity)
                except Exception:
                    pass
            return {"ok": False, "found": False, "error": "Belum join / private"}
        except Exception as exc:
            # Hapus entity dari cache kalau error (mungkin entity corrupt)
            cache_key = invite_hash or public_username
            if cache_key and cache_key in self._joined_channels:
                del self._joined_channels[cache_key]
            err_msg = str(exc)[:50]
            if "invalid channel" in err_msg.lower() or "channel_invalid" in err_msg.lower() or "peer" in err_msg.lower():
                # Entity corrupt — re-resolve fresh and retry (max 1x)
                if not slot.get("_retry_scan"):
                    slot["_retry_scan"] = True
                    try:
                        fresh_entity = None
                        if public_username:
                            # Force join then resolve fresh
                            with suppress(UserAlreadyParticipantError):
                                await client(JoinChannelRequest(public_username))
                            await asyncio.sleep(3)
                            fresh_entity = await client.get_entity(public_username)
                        elif invite_hash:
                            # Force join then resolve fresh
                            try:
                                result = await client(ImportChatInviteRequest(invite_hash))
                                if hasattr(result, "chats") and result.chats:
                                    fresh_entity = result.chats[0]
                            except UserAlreadyParticipantError:
                                pass

                            if not fresh_entity:
                                await asyncio.sleep(3)
                                fresh_entity = await self._resolve_private_entity(client, invite_hash)

                        if fresh_entity:
                            # Update cache with fresh entity
                            if cache_key:
                                self._joined_channels[cache_key] = fresh_entity
                            # Retry scan with fresh entity
                            return await self.scan_channel(client, slot, bot_usernames, content_links, entity=fresh_entity)
                    except (FloodWaitError, ChannelPrivateError):
                        pass
                    except Exception:
                        pass
                err_msg = "Channel tidak valid"
            return {"ok": False, "found": False, "error": err_msg}

    async def check_barter_list(self, sections: List[Dict[str, Any]],
                                bot_usernames: List[str],
                                only_passed_slots: bool = True) -> List[Dict[str, Any]]:
        """Cek semua slot di list barter. Pakai worker client untuk join/scan."""
        # Worker client untuk join/scan (extra akun kalau ada)
        worker = self._get_worker_client()
        if not worker:
            return [{"error": "Tidak ada akun tersedia untuk cek."}]

        # Ambil link konten spesifik dari group konten
        content_links = await self.get_content_links()

        results: List[Dict[str, Any]] = []
        try:
            for section in sections:
                section_result = {
                    "channel_name": section.get("channel_name", ""),
                    "channel_link": section.get("channel_link", ""),
                    "slots": [],
                }
                for slot in section.get("slots", []):
                    if only_passed_slots and not slot_already_passed(slot["hour_start"], slot["hour_end"]):
                        section_result["slots"].append({
                            "slot": slot["slot"], "target": slot["target"],
                            "status": "pending", "message": "Belum waktunya",
                        })
                        continue

                    join_result = await self.join_channel(worker, slot)
                    if not join_result.get("ok"):
                        section_result["slots"].append({
                            "slot": slot["slot"], "target": slot["target"],
                            "status": "error",
                            "message": join_result.get("error", "Gagal join"),
                        })
                        await asyncio.sleep(JOIN_DELAY_SECONDS)
                        continue

                    await asyncio.sleep(3)
                    scan = await self.scan_channel(worker, slot, bot_usernames, content_links,
                                                   entity=join_result.get("entity"))

                    # If channel invalid, clear cache and retry with fresh resolve
                    if not scan.get("ok") and "tidak valid" in (scan.get("error") or ""):
                        cache_key = slot.get("invite_hash") or slot.get("public_username")
                        if cache_key and cache_key in self._joined_channels:
                            del self._joined_channels[cache_key]
                        await asyncio.sleep(3)
                        # Let scan_channel re-resolve entity itself
                        scan = await self.scan_channel(worker, slot, bot_usernames, content_links, entity=None)

                    if scan.get("found"):
                        section_result["slots"].append({
                            "slot": slot["slot"], "target": slot["target"],
                            "status": "found",
                            "views": scan.get("views"),
                            "post_time": scan.get("post_time_str"),
                            "message": f"✅ | View: {scan.get('views') or '?'} | {scan.get('post_time_str', '?')}",
                            "found_message_id": scan.get("message_id"),
                            "invite_hash": slot.get("invite_hash"),
                            "public_username": slot.get("public_username"),
                        })
                    elif scan.get("ok"):
                        section_result["slots"].append({
                            "slot": slot["slot"], "target": slot["target"],
                            "status": "not_found",
                            "message": "❌ Konten tidak ada",
                            "invite_hash": slot.get("invite_hash"),
                            "public_username": slot.get("public_username"),
                        })
                    else:
                        section_result["slots"].append({
                            "slot": slot["slot"], "target": slot["target"],
                            "status": "error",
                            "message": f"⚠️ {scan.get('error', 'Gagal')}",
                        })
                    await asyncio.sleep(JOIN_DELAY_SECONDS)
                results.append(section_result)
        except Exception:
            pass
        return results

    def format_report(self, results: List[Dict[str, Any]], mode: str = "realtime") -> str:
        """Format hasil cek menjadi teks laporan."""
        now = now_wib()
        header = f"📊 <b>Laporan Barter</b> — {now.strftime('%d/%m/%Y %H:%M WIB')}\n"
        header += f"Mode: {'🔄 Realtime' if mode == 'realtime' else '📋 Rekap Harian'}\n"
        header += "━━━━━━━━━━━━━━━━━━━━\n\n"

        body_parts: List[str] = []
        total_found = total_not_found = total_error = total_pending = 0

        for section in results:
            if section.get("error"):
                body_parts.append(f"❌ Error: {section['error']}\n")
                continue

            # Hanya tampilkan header section kalau ada nama channel yang jelas (bukan link slot)
            ch_name = section.get("channel_name", "").strip()
            ch_link = section.get("channel_link", "").strip()
            sec_header = ""
            if ch_name and ch_name != "Barter" and not ch_name.startswith("02") and not ch_name.startswith("0"):
                sec_header = f"📢 <b>{ch_name}</b>\n"
                if ch_link:
                    sec_header += f"    {ch_link}\n"
                sec_header += "\n"

            slot_lines: List[str] = []
            for slot in section.get("slots", []):
                st = slot.get("status", "")
                if st == "found":
                    total_found += 1
                    emoji = "✅"
                elif st == "not_found":
                    total_not_found += 1
                    emoji = "❌"
                elif st == "pending":
                    total_pending += 1
                    emoji = "⏳"
                else:
                    total_error += 1
                    emoji = "⚠️"
                slot_lines.append(f"{emoji} <b>{slot['slot']}</b> | {slot.get('message', '')}")

            body_parts.append(sec_header + "\n".join(slot_lines) + "\n")

        total = total_found + total_not_found + total_error + total_pending
        summary = "\n━━━━━━━━━━━━━━━━━━━━\n"
        summary += f"📈 <b>Summary:</b> {total_found}/{total} slot terisi\n"
        summary += f"   ✅ Ditemukan: {total_found}\n"
        summary += f"   ❌ Konten tidak ada: {total_not_found}\n"
        if total_error:
            summary += f"   ⚠️ Error: {total_error}\n"
        if total_pending:
            summary += f"   ⏳ Belum waktunya: {total_pending}\n"

        return header + "\n".join(body_parts) + summary

    async def _handle_group_message(self, event):
        """Handler: detect list barter atau link konten di group yang dimonitor."""
        try:
            text = event.message.text or event.message.message or ""
            if not text:
                return

            chat_id = event.chat_id

            # Cek apakah ini group konten — simpan link yang dikirim
            content_groups = await self.get_content_groups()
            if chat_id in content_groups or -chat_id in content_groups:
                # Extract semua link t.me dari pesan
                link_pattern = re.compile(r"https?://t\.me/[^\s]+", re.IGNORECASE)
                links = link_pattern.findall(text)
                if links:
                    await self.save_content_links(chat_id, links)
                    logger.info("Content links saved from group %s: %d links", chat_id, len(links))
                return

            # Cek apakah ini command /cek untuk trigger manual recheck
            if text.strip().lower() in ("/cek", "/check"):
                monitored = await self.get_monitored_groups()
                if chat_id in monitored or -chat_id in monitored:
                    asyncio.create_task(self._handle_manual_check(chat_id))
                return

            # Cek apakah ini group list barter
            if not is_barter_list_message(text):
                return

            monitored = await self.get_monitored_groups()
            if chat_id not in monitored and -chat_id not in monitored:
                return

            logger.info("Barter list detected in group %s (msg %s), checking...", chat_id, event.message.id)

            bot_usernames = await self.get_bot_usernames()
            if not bot_usernames:
                logger.warning("No bot usernames found in panel, skipping barter check.")
                return

            sections = parse_barter_sections(text)
            if not sections:
                return

            # Batch: kumpulkan list, tunggu 30 detik sebelum proses
            item = {
                "chat_id": chat_id,
                "msg_id": event.message.id,
                "sender_id": event.sender_id,
                "text": text,
                "sections": sections,
                "bot_usernames": bot_usernames,
            }

            if chat_id not in self._pending_lists:
                self._pending_lists[chat_id] = []
            self._pending_lists[chat_id].append(item)

            # Cancel timer lama, mulai timer baru (30 detik)
            if chat_id in self._batch_tasks:
                self._batch_tasks[chat_id].cancel()
            self._batch_tasks[chat_id] = asyncio.create_task(self._batch_timer(chat_id))

        except Exception as exc:
            logger.exception("Error handling barter list: %s", exc)

    async def _batch_timer(self, chat_id: int):
        """Tunggu 30 detik. Kalau tidak ada list baru, proses semua pending lists."""
        try:
            await asyncio.sleep(30)
            # Ambil semua pending lists untuk chat ini
            items = self._pending_lists.pop(chat_id, [])
            self._batch_tasks.pop(chat_id, None)
            if not items:
                return
            # Proses semua list secara berurutan, kirim semua detail setelah selesai
            asyncio.create_task(self._process_batch(chat_id, items))
        except asyncio.CancelledError:
            pass  # Timer di-cancel karena ada list baru masuk

    async def _process_batch(self, chat_id: int, items: List[Dict[str, Any]]):
        """Proses batch: cek list satu per satu dengan live-edit, kirim detail berurutan."""
        try:
            # Determine target date based on cutoff hour
            now = now_wib()
            current_hour = now.hour
            today_str = now.strftime("%Y-%m-%d")

            # Check if recap already done today
            recap_done = False
            recap_flag = await self.db.barter_recap_flags.find_one({"_id": today_str})
            if recap_flag:
                recap_done = True

            # If after cutoff hour AND recap already done, save as tomorrow
            from datetime import timedelta
            cutoff_hour = int(os.getenv("BARTER_CUTOFF_HOUR", "20") or "20")
            if current_hour >= cutoff_hour and recap_done:
                target_date = (now + timedelta(days=1)).strftime("%Y-%m-%d")
                is_pending_for_tomorrow = True
            else:
                target_date = today_str
                is_pending_for_tomorrow = False

            # Simpan semua list ke MongoDB
            for item in items:
                await self.db.barter_lists.update_one(
                    {"chat_id": int(chat_id), "date": target_date, "message_id": item["msg_id"]},
                    {"$set": {
                        "chat_id": int(chat_id), "text": item["text"][:4000],
                        "sections": item["sections"],
                        "sender_id": item["sender_id"],
                        "message_id": item["msg_id"],
                        "date": target_date,
                        "updated_at": datetime.now(timezone.utc),
                    }, "$setOnInsert": {"created_at": datetime.now(timezone.utc)}},
                    upsert=True,
                )

            # If pending for tomorrow, notify and skip processing
            if is_pending_for_tomorrow:
                client = await self.get_client()
                if client:
                    shared = self._is_shared_client(client)
                    try:
                        await client.send_message(
                            int(chat_id),
                            f"\U0001f4cb List diterima! Akan diproses besok ({target_date}) saat slot dimulai.",
                            parse_mode="html",
                        )
                    except Exception:
                        pass
                    finally:
                        if not shared:
                            await client.disconnect()
                return  # Don't process now, wait for tomorrow

            # Proses setiap list satu per satu dengan live-edit
            for item in items:
                await self._process_single_list_live(chat_id, item)
                await asyncio.sleep(1)

        except Exception as exc:
            logger.exception("Error processing batch for group %s: %s", chat_id, exc)

    async def _process_single_list_live(self, chat_id: int, item: Dict[str, Any]):
        """Proses 1 list dengan live-edit: kirim 1 pesan, edit per slot, jadi laporan final."""
        try:
            sections = item["sections"]
            bot_usernames = item["bot_usernames"]
            msg_id = item["msg_id"]
            content_links = await self.get_content_links()
            worker = self._get_worker_client()

            if not worker:
                logger.warning("No worker client available.")
                return

            total_slots = sum(len(s.get("slots", [])) for s in sections)

            # Kirim 1 pesan awal (akan di-edit terus)
            live_msg = None
            if self.client:
                with suppress(Exception):
                    live_msg = await self.client.send_message(
                        chat_id,
                        f"🔄 <b>Checking... (0/{total_slots})</b>",
                        parse_mode="html",
                        reply_to=msg_id,
                    )

            all_results: List[Dict[str, Any]] = []
            checked_count = 0

            for section in sections:
                section_result = {
                    "channel_name": section.get("channel_name", ""),
                    "channel_link": section.get("channel_link", ""),
                    "slots": [],
                }
                for slot in section.get("slots", []):
                    join_result = await self.join_channel(worker, slot)
                    if not join_result.get("ok"):
                        section_result["slots"].append({
                            "slot": slot["slot"], "target": slot["target"],
                            "status": "error",
                            "message": f"⚠️ {join_result.get('error', 'Gagal join')}",
                        })
                    else:
                        await asyncio.sleep(3)
                        scan = await self.scan_channel(worker, slot, bot_usernames, content_links,
                                                       entity=join_result.get("entity"))

                        # If channel invalid, clear cache and retry with fresh resolve
                        if not scan.get("ok") and "tidak valid" in (scan.get("error") or ""):
                            cache_key = slot.get("invite_hash") or slot.get("public_username")
                            if cache_key and cache_key in self._joined_channels:
                                del self._joined_channels[cache_key]
                            await asyncio.sleep(3)
                            scan = await self.scan_channel(worker, slot, bot_usernames, content_links, entity=None)

                        if scan.get("found"):
                            section_result["slots"].append({
                                "slot": slot["slot"], "target": slot["target"],
                                "status": "found",
                                "views": scan.get("views"),
                                "post_time": scan.get("post_time_str"),
                                "message": f"✅ | View: {scan.get('views') or '?'} | {scan.get('post_time_str', '?')}",
                            })
                        elif scan.get("ok"):
                            section_result["slots"].append({
                                "slot": slot["slot"], "target": slot["target"],
                                "status": "not_found",
                                "message": "❌ Konten tidak ada",
                            })
                        else:
                            section_result["slots"].append({
                                "slot": slot["slot"], "target": slot["target"],
                                "status": "error",
                                "message": f"⚠️ {scan.get('error', 'Gagal')}",
                            })

                    checked_count += 1

                    # Live edit progress
                    if live_msg and self.client:
                        progress_results = all_results + [section_result]
                        progress_report = self.format_report(progress_results, mode="realtime")
                        progress_text = f"🔄 <b>Checking... ({checked_count}/{total_slots})</b>\n\n{progress_report}"
                        if len(progress_text) <= 4000:
                            with suppress(Exception):
                                await self.client.edit_message(chat_id, live_msg.id, progress_text, parse_mode="html")

                    await asyncio.sleep(JOIN_DELAY_SECONDS)

                all_results.append(section_result)

            # Final edit: laporan lengkap (pesan yang sama, bukan pesan baru)
            final_report = self.format_report(all_results, mode="realtime")
            if live_msg and self.client:
                if len(final_report) <= 4000:
                    with suppress(Exception):
                        await self.client.edit_message(chat_id, live_msg.id, final_report, parse_mode="html")
                else:
                    # Terlalu panjang — hapus pesan lama, kirim baru
                    with suppress(Exception):
                        await self.client.delete_messages(chat_id, [live_msg.id])
                    parts = [final_report[i:i + 4000] for i in range(0, len(final_report), 4000)]
                    for part in parts:
                        with suppress(Exception):
                            await self.client.send_message(chat_id, part, parse_mode="html")
                        await asyncio.sleep(0.5)

            # Simpan hasil ke DB
            report_id = live_msg.id if live_msg else None
            await self.db.barter_lists.update_one(
                {"chat_id": int(chat_id), "date": now_wib().strftime("%Y-%m-%d"), "message_id": msg_id},
                {"$set": {
                    "report_message_id": report_id,
                    "last_results": all_results,
                    "monitoring": True,
                }},
            )

        except Exception as exc:
            logger.exception("Error processing single list live for group %s: %s", chat_id, exc)

    async def _handle_manual_check(self, chat_id: int):
        """Handle /cek command: recheck list barter terakhir di group ini."""
        try:
            today = now_wib().strftime("%Y-%m-%d")
            # Ambil list terakhir untuk group ini hari ini
            barter_list = await self.db.barter_lists.find_one(
                {"chat_id": int(chat_id), "date": today},
                sort=[("updated_at", -1)],
            )
            if not barter_list:
                if self.client:
                    with suppress(Exception):
                        await self.client.send_message(
                            chat_id, "ℹ️ Belum ada list barter hari ini. Kirim list dulu.",
                            parse_mode="html",
                        )
                return

            sections = barter_list.get("sections")
            if not sections:
                return

            bot_usernames = await self.get_bot_usernames()
            if not bot_usernames:
                return

            # Kirim progress
            live_msg = None
            if self.client:
                with suppress(Exception):
                    live_msg = await self.client.send_message(
                        chat_id, "🔄 <b>Manual recheck...</b>", parse_mode="html",
                    )

            results = await self.check_barter_list(sections, bot_usernames, only_passed_slots=False)
            report = self.format_report(results, mode="realtime")

            if self.client:
                if live_msg and len(report) <= 4000:
                    with suppress(Exception):
                        await self.client.edit_message(chat_id, live_msg.id, report, parse_mode="html")
                elif self.client:
                    if live_msg:
                        with suppress(Exception):
                            await self.client.delete_messages(chat_id, [live_msg.id])
                    parts = [report[i:i + 4000] for i in range(0, len(report), 4000)]
                    for part in parts:
                        await self.client.send_message(chat_id, part, parse_mode="html")
                        await asyncio.sleep(0.5)

        except Exception as exc:
            logger.exception("Error handling manual check: %s", exc)

    async def start_listener(self):
        """Start userbot listener untuk auto-detect list barter di group."""
        if self._running:
            return
        session_string = await self._get_session_string()
        if not session_string:
            return

        self._running = True
        self._listener_task = asyncio.create_task(self._run_listener(session_string))
        # Init extra clients untuk multi-account rotation
        await self._init_extra_clients()
        logger.info("Assistant listener started.")

    async def _run_listener(self, session_string: str):
        """Long-running listener userbot dengan auto-reconnect."""
        max_retries = 0  # unlimited retries
        retry_delay = 5  # mulai dari 5 detik
        max_retry_delay = 60  # max 60 detik antar retry

        while True:
            try:
                client = TelegramClient(StringSession(session_string), self.api_id, self.api_hash)
                await client.connect()
                if not await client.is_user_authorized():
                    logger.warning("Assistant session expired.")
                    self._running = False
                    return

                self.client = client

                @client.on(events.NewMessage)
                async def handler(event):
                    await self._handle_group_message(event)

                logger.info("Assistant userbot listening for barter lists...")
                retry_delay = 5  # reset delay setelah berhasil connect
                await client.run_until_disconnected()

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("Assistant listener error: %s", exc)

            # Disconnect cleanup sebelum retry
            if self.client:
                with suppress(Exception):
                    await self.client.disconnect()
                self.client = None

            # Auto-reconnect
            logger.info("Assistant listener disconnected, reconnecting in %ds...", retry_delay)
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, max_retry_delay)

            # Refresh session string (mungkin sudah di-update)
            new_session = await self._get_session_string()
            if new_session:
                session_string = new_session
            else:
                logger.warning("No session string found, stopping listener.")
                break

        self._running = False
        if self.client:
            with suppress(Exception):
                await self.client.disconnect()
            self.client = None

    async def stop_listener(self):
        """Stop userbot listener."""
        if self._listener_task:
            self._listener_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._listener_task
            self._listener_task = None
        if self.client:
            with suppress(Exception):
                await self.client.disconnect()
            self.client = None
        # Disconnect extra clients
        for client in self._extra_clients:
            with suppress(Exception):
                await client.disconnect()
        self._extra_clients = []
        self._running = False
        logger.info("Assistant listener stopped.")

    async def run_daily_recap(self):
        """Rekap harian: cek ulang semua list barter hari ini. Hapus pesan realtime lama, ganti dengan rekap."""
        today = now_wib().strftime("%Y-%m-%d")
        lists = await self.db.barter_lists.find({"date": today}).to_list(length=50)
        if not lists:
            return

        bot_usernames = await self.get_bot_usernames()
        if not bot_usernames:
            return

        for barter_list in lists:
            chat_id = barter_list.get("chat_id")
            sections = barter_list.get("sections")
            report_msg_id = barter_list.get("report_message_id")
            original_msg_id = barter_list.get("message_id")  # pesan list asli dari admin
            if not chat_id or not sections:
                continue

            results = await self.check_barter_list(sections, bot_usernames, only_passed_slots=False)
            report = self.format_report(results, mode="rekap")

            client = await self.get_client()
            if client:
                shared = self._is_shared_client(client)
                try:
                    # Hapus pesan realtime lama kalau ada
                    if report_msg_id:
                        with suppress(Exception):
                            await client.delete_messages(int(chat_id), [int(report_msg_id)])

                    # Tag admin jika ada slot not_found — kelompokkan per channel
                    reply_to = int(original_msg_id) if original_msg_id else None
                    not_found_by_channel: Dict[str, List[str]] = {}
                    for section in results:
                        ch_name = section.get("channel_name", "Barter")
                        ch_link = section.get("channel_link", "")
                        ch_label = f"{ch_name} {ch_link}".strip() if ch_name != "Barter" else ""
                        for slot in section.get("slots", []):
                            if slot.get("status") == "not_found":
                                s = slot.get("slot", "?")
                                key = ch_label or "Channel"
                                if key not in not_found_by_channel:
                                    not_found_by_channel[key] = []
                                if s not in not_found_by_channel[key]:
                                    not_found_by_channel[key].append(s)

                    if not_found_by_channel:
                        sender_id = barter_list.get("sender_id")
                        if sender_id:
                            total_nf = sum(len(v) for v in not_found_by_channel.values())
                            tag_msg = (
                                f"⚠️ <a href=\"tg://user?id={sender_id}\">Admin</a>, "
                                f"ada {total_nf} slot yang ga di post sama ch nya:\n\n"
                            )
                            for ch_label, slots in not_found_by_channel.items():
                                tag_msg += f"📢 <b>{ch_label}</b>\n"
                                for s in slots:
                                    tag_msg += f"• {s}\n"
                                tag_msg += "\n"
                            tag_msg += "🔔 Tolong tanyakan ke admin nya ya"
                            with suppress(Exception):
                                try:
                                    await client.send_message(int(chat_id), tag_msg, parse_mode="html", reply_to=reply_to)
                                except FloodWaitError as fw:
                                    if fw.seconds <= 180:
                                        await asyncio.sleep(fw.seconds + 1)
                                        await client.send_message(int(chat_id), tag_msg, parse_mode="html", reply_to=reply_to)
                finally:
                    if not shared:
                        await client.disconnect()
            await asyncio.sleep(2)

    async def run_periodic_recheck(self):
        """Recheck slot dan detect perubahan: konten dihapus, view rendah."""
        today = now_wib().strftime("%Y-%m-%d")
        lists = await self.db.barter_lists.find({
            "date": today,
            "monitoring": True,
            "report_message_id": {"$exists": True},
        }).to_list(length=50)

        if not lists:
            return

        bot_usernames = await self.get_bot_usernames()
        content_links = await self.get_content_links()
        if not bot_usernames and not content_links:
            return

        # Threshold view rendah (ENV atau default 10)
        low_view_threshold = int(os.getenv("BARTER_LOW_VIEW_THRESHOLD", "10") or "10")

        for barter_list in lists:
            chat_id = barter_list.get("chat_id")
            sections = barter_list.get("sections")
            report_msg_id = barter_list.get("report_message_id")
            original_msg_id = barter_list.get("message_id")
            prev_results = barter_list.get("last_results") or []
            if not chat_id or not sections or not report_msg_id:
                continue

            # Recheck semua slot
            results = await self.check_barter_list(sections, bot_usernames, only_passed_slots=True)
            report = self.format_report(results, mode="realtime")

            # Edit pesan laporan
            client = await self.get_client()
            if client:
                shared = self._is_shared_client(client)
                try:
                    if len(report) <= 4000:
                        with suppress(Exception):
                            await client.edit_message(int(chat_id), int(report_msg_id), report, parse_mode="html")

                    # --- Deteksi konten dihapus ---
                    deleted_slots = await self._detect_deleted_content(prev_results, results, bot_usernames, content_links)
                    if deleted_slots:
                        # Only alert once per slot per day
                        deleted_notified_key = f"deleted_{today}_{chat_id}"
                        deleted_already_notified = getattr(self, "_deleted_notified", set())
                        new_deleted = [s for s in deleted_slots if f"{deleted_notified_key}_{s['slot']}" not in deleted_already_notified]
                        if new_deleted:
                            alert = "🚨 <b>Konten dihapus oleh BT!</b>\n\n"
                            for slot_info in new_deleted:
                                alert += f"• <b>{slot_info['slot']}</b> — sebelumnya ada, sekarang hilang\n"
                                deleted_already_notified.add(f"{deleted_notified_key}_{slot_info['slot']}")
                            self._deleted_notified = deleted_already_notified
                            alert += "\n⚠️ Kemungkinan BT hapus postingan."
                            with suppress(Exception):
                                await client.send_message(int(chat_id), alert, parse_mode="html", reply_to=int(original_msg_id) if original_msg_id else None)

                    # --- Monitoring view rendah ---
                    # Hanya cek di 1 jam sebelum jam akhir
                    current_hour = now_wib().hour
                    recap_hour = int(os.getenv("BARTER_CHECK_HOUR", "23") or "23")
                    is_warning_hour = (current_hour >= recap_hour - 1)

                    if is_warning_hour:
                        low_view_slots = self._detect_low_views(results, low_view_threshold)
                        if low_view_slots:
                            # Hanya kirim 1x per hari per slot (cek flag)
                            notified_key = f"low_view_{today}_{chat_id}"
                            already_notified = getattr(self, "_low_view_notified", set())
                            new_alerts = [s for s in low_view_slots if f"{notified_key}_{s['slot']}" not in already_notified]
                            if new_alerts:
                                warning = "📉 <b>View rendah terdeteksi:</b>\n\n"
                                for slot_info in new_alerts:
                                    warning += f"• <b>{slot_info['slot']}</b> — View: {slot_info['views']} (di bawah {low_view_threshold})\n"
                                    already_notified.add(f"{notified_key}_{slot_info['slot']}")
                                self._low_view_notified = already_notified
                                warning += "\n💡 Channel BT mungkin sepi."
                                with suppress(Exception):
                                    await client.send_message(int(chat_id), warning, parse_mode="html", reply_to=int(original_msg_id) if original_msg_id else None)

                except Exception:
                    pass
                finally:
                    if not shared:
                        await client.disconnect()

            # Update results di DB
            await self.db.barter_lists.update_one(
                {"chat_id": int(chat_id), "date": today},
                {"$set": {"last_results": results, "last_recheck_at": datetime.now(timezone.utc)}},
            )
            await asyncio.sleep(2)

    async def _detect_deleted_content(self, prev_results: List[Dict[str, Any]],
                                 new_results: List[Dict[str, Any]],
                                 bot_usernames: List[str],
                                 content_links: List[str]) -> List[Dict[str, Any]]:
        """Bandingkan hasil sebelumnya vs baru. Return slot yang konten benar-benar hilang.

        Hanya flag sebagai 'deleted' jika:
        - Slot sebelumnya found, sekarang not_found
        - DAN message_id lama sudah tidak ada atau link bot sudah hilang dari message tersebut
        """
        deleted = []
        # Build map slot -> (status, message_id, target) dari prev
        prev_map: Dict[str, Dict[str, Any]] = {}
        for section in prev_results:
            for slot in section.get("slots", []):
                slot_name = slot.get("slot", "")
                prev_map[slot_name] = {
                    "status": slot.get("status", ""),
                    "message_id": slot.get("found_message_id"),
                    "target": slot.get("target", ""),
                }

        # Build search patterns for verification
        search_patterns = []
        if content_links:
            for link in content_links:
                search_patterns.append(re.compile(re.escape(link.strip()), re.IGNORECASE))
        for username in bot_usernames:
            search_patterns.append(re.compile(
                rf"(?:https?://)?t\.me/{re.escape(username)}(?:\?start=\S+)?",
                re.IGNORECASE,
            ))
            search_patterns.append(re.compile(
                rf"@{re.escape(username)}\b", re.IGNORECASE,
            ))

        # Cek slot yang sebelumnya found tapi sekarang not_found
        for section in new_results:
            for slot in section.get("slots", []):
                slot_name = slot.get("slot", "")
                prev = prev_map.get(slot_name, {})
                if prev.get("status") == "found" and slot.get("status") == "not_found":
                    prev_msg_id = prev.get("message_id")

                    # If we don't have message_id, skip alert (can't verify, wait for next cycle)
                    if not prev_msg_id:
                        continue

                    # Verify the specific message directly
                    still_has_link = await self._verify_message_has_link(
                        slot, prev_msg_id, search_patterns
                    )
                    if still_has_link:
                        # Link masih ada, jangan alert (kemungkinan edit foto saja)
                        continue

                    # Link benar-benar hilang atau message dihapus
                    deleted.append({"slot": slot_name, "target": prev.get("target", "")})
        return deleted

    async def _verify_message_has_link(self, slot: Dict[str, Any], message_id: int,
                                        search_patterns: List) -> bool:
        """Cek apakah message tertentu masih punya link bot.
        Return True jika link masih ada (jangan alert)."""
        try:
            worker = self._get_worker_client()
            if not worker:
                return False

            # Get entity from cache
            invite_hash = slot.get("invite_hash")
            public_username = slot.get("public_username")
            cache_key = invite_hash or public_username
            entity = self._joined_channels.get(cache_key) if cache_key else None

            if not entity:
                return False  # Can't verify, assume deleted

            # Fetch the specific message by ID
            try:
                messages = await worker.get_messages(entity, ids=message_id)
                message = messages if not isinstance(messages, list) else (messages[0] if messages else None)
            except Exception:
                return False

            if not message:
                return False  # Message truly deleted

            # Check text/caption for link
            text = message.text or message.message or ""
            if text:
                for pattern in search_patterns:
                    if pattern.search(text):
                        return True  # Link still in text/caption

            # Check inline buttons for link
            if message.reply_markup and hasattr(message.reply_markup, "rows"):
                for row in message.reply_markup.rows:
                    for button in row.buttons:
                        if hasattr(button, "url") and button.url:
                            for pattern in search_patterns:
                                if pattern.search(button.url):
                                    return True  # Link still in button

            return False  # Link is gone from message
        except Exception:
            return False  # Error verifying, assume deleted to be safe

    def _detect_low_views(self, results: List[Dict[str, Any]], threshold: int) -> List[Dict[str, Any]]:
        """Return slot yang view-nya di bawah threshold DAN sudah diposting 4+ jam lalu."""
        low = []
        current_hour = now_wib().hour
        for section in results:
            for slot in section.get("slots", []):
                if slot.get("status") == "found":
                    views = slot.get("views")
                    if views is not None and views < threshold:
                        # Cek apakah sudah 4+ jam sejak posting
                        post_time_str = slot.get("post_time", "")
                        if post_time_str:
                            try:
                                # post_time format: "HH:MM WIB"
                                post_hour = int(post_time_str.split(":")[0])
                                hours_ago = current_hour - post_hour
                                if hours_ago < 0:
                                    hours_ago += 24
                                if hours_ago >= 4:
                                    low.append({"slot": slot.get("slot", ""), "views": views})
                            except (ValueError, IndexError):
                                # Kalau gagal parse, tetap masukkan
                                low.append({"slot": slot.get("slot", ""), "views": views})
                        else:
                            low.append({"slot": slot.get("slot", ""), "views": views})
        return low

    async def run_weekly_summary(self):
        """Ringkasan mingguan: kirim summary slot terisi vs kosong selama 7 hari terakhir."""
        from datetime import timedelta

        now = now_wib()
        # Hitung 7 hari terakhir
        dates = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]

        lists = await self.db.barter_lists.find({"date": {"$in": dates}}).to_list(length=500)
        if not lists:
            return

        # Hitung statistik
        total_found = 0
        total_not_found = 0
        total_error = 0
        # Track channel yang paling sering not_found
        not_found_channels: Dict[str, int] = {}

        for barter_list in lists:
            results = barter_list.get("last_results") or []
            for section in results:
                for slot in section.get("slots", []):
                    st = slot.get("status", "")
                    if st == "found":
                        total_found += 1
                    elif st == "not_found":
                        total_not_found += 1
                        target = slot.get("target", "?")
                        not_found_channels[target] = not_found_channels.get(target, 0) + 1
                    elif st == "error":
                        total_error += 1

        total = total_found + total_not_found + total_error
        if total == 0:
            return

        # Top 5 channel yang paling sering tidak posting
        sorted_channels = sorted(not_found_channels.items(), key=lambda x: x[1], reverse=True)[:5]

        # Format pesan
        msg = f"📊 <b>Ringkasan Mingguan Barter</b>\n"
        msg += f"Periode: {dates[-1]} s/d {dates[0]}\n"
        msg += "━━━━━━━━━━━━━━━━━━━━\n\n"
        msg += f"📈 Total slot dicek: {total}\n"
        msg += f"   ✅ Terisi: {total_found} ({(total_found * 100 // total) if total else 0}%)\n"
        msg += f"   ❌ Kosong: {total_not_found} ({(total_not_found * 100 // total) if total else 0}%)\n"
        if total_error:
            msg += f"   ⚠️ Error: {total_error}\n"

        if sorted_channels:
            msg += "\n🚫 <b>Lawan barter paling sering tidak posting:</b>\n"
            for i, (target, count) in enumerate(sorted_channels, 1):
                msg += f"   {i}. {target} — {count}x kosong\n"

        msg += "\n━━━━━━━━━━━━━━━━━━━━"

        # Kirim ke semua group yang dimonitor
        monitored = await self.get_monitored_groups()
        client = await self.get_client()
        if client and monitored:
            shared = self._is_shared_client(client)
            try:
                for chat_id in monitored:
                    with suppress(Exception):
                        await client.send_message(int(chat_id), msg, parse_mode="html")
                        await asyncio.sleep(1)
            finally:
                if not shared:
                    await client.disconnect()
