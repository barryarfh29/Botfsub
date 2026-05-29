"""
Barter Checker Assistant — Userbot Telethon untuk cek channel barter.

Fitur:
- Login via website (kirim OTP, verifikasi, simpan session di MongoDB)
- Auto-detect list barter dari group (format: XX-XX = link/username)
- Realtime check saat admin kirim list (cek slot yang jam-nya sudah lewat)
- Scheduled check jam 23:00 WIB (rekap final semua slot)
- Scan 50 pesan terakhir per channel
- Laporan dikirim ke group yang sama
"""

import asyncio
import logging
import re
import time
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from telethon import TelegramClient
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

# Rate limit: jeda antar join channel agar akun tidak kena ban
JOIN_DELAY_SECONDS = 3.0
# Jumlah pesan yang di-scan per channel
SCAN_MESSAGE_LIMIT = 50
# Timezone
APP_TZ = ZoneInfo("Asia/Jakarta")


def now_wib() -> datetime:
    return datetime.now(APP_TZ)


def parse_invite_hash(url: str) -> Optional[str]:
    """Extract invite hash dari link private channel (t.me/+xxx atau t.me/joinchat/xxx)."""
    patterns = [
        r"(?:https?://)?(?:www\.)?t\.me/\+([A-Za-z0-9_-]+)",
        r"(?:https?://)?(?:www\.)?t\.me/joinchat/([A-Za-z0-9_-]+)",
        r"(?:https?://)?(?:www\.)?telegram\.me/\+([A-Za-z0-9_-]+)",
        r"(?:https?://)?(?:www\.)?telegram\.me/joinchat/([A-Za-z0-9_-]+)",
    ]
    for pattern in patterns:
        m = re.search(pattern, url.strip())
        if m:
            return m.group(1)
    return None


def parse_public_username(url: str) -> Optional[str]:
    """Extract username dari link publik atau @username."""
    url = url.strip()
    if url.startswith("@"):
        return url.lstrip("@").strip()
    patterns = [
        r"(?:https?://)?(?:www\.)?t\.me/([A-Za-z0-9_]{5,32})(?:\?|$|/)",
        r"(?:https?://)?(?:www\.)?t\.me/([A-Za-z0-9_]{5,32})$",
    ]
    for pattern in patterns:
        m = re.search(pattern, url.strip())
        if m:
            username = m.group(1)
            # Exclude jika ini invite link
            if username in ("joinchat",):
                return None
            if username.startswith("+"):
                return None
            return username
    return None


def parse_barter_list(text: str) -> List[Dict[str, Any]]:
    """Parse list barter dari pesan admin.

    Format yang didukung:
    XX-XX = link/username [emoji/note]

    Contoh:
    02-04 = @enokiliaa_fish 1 🦷
    04-06 = https://t.me/+ZiRkIZO1wzo1OGQ1 🤮

    Return list of:
    {
        "slot": "02-04",
        "hour_start": 2,
        "hour_end": 4,
        "target": "@username" atau "https://t.me/+xxx",
        "invite_hash": "xxx" atau None,
        "public_username": "xxx" atau None,
    }
    """
    lines = text.strip().splitlines()
    slots: List[Dict[str, Any]] = []

    slot_pattern = re.compile(
        r"(\d{1,2})\s*[-–]\s*(\d{1,2})\s*=\s*(.+)",
        re.IGNORECASE,
    )

    for line in lines:
        line = line.strip()
        m = slot_pattern.match(line)
        if not m:
            continue

        hour_start = int(m.group(1))
        hour_end = int(m.group(2))
        target_raw = m.group(3).strip()

        # Extract link/username dari target (bisa ada emoji/note setelahnya)
        # Cari URL atau @username pertama
        url_match = re.search(
            r"(https?://[^\s]+|@[A-Za-z0-9_]{5,32})",
            target_raw,
        )
        if not url_match:
            # Slot kosong (tidak ada link)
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
    """Parse multiple channel sections dari satu pesan list barter.

    Format:
    NAMA_CHANNEL link -XXk
    02-04 = ...
    ...

    NAMA_CHANNEL_2 link -XXk
    02-04 = ...
    """
    sections: List[Dict[str, Any]] = []

    # Split berdasarkan baris yang mengandung link channel + member count
    # Pattern: nama channel diikuti link t.me dan -XXk
    header_pattern = re.compile(
        r"^([A-Za-z0-9_ ]+)\s+((?:https?://)?t\.me/[^\s]+)\s+.*?-\d+k",
        re.IGNORECASE | re.MULTILINE,
    )

    # Coba split per section
    parts = re.split(r"\n(?=[A-Z].*?t\.me.*?-\d+k)", text.strip())

    for part in parts:
        part = part.strip()
        if not part:
            continue

        # Coba extract header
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
                "channel_name": channel_name or "Unknown",
                "channel_link": channel_link,
                "slots": slots,
            })

    # Fallback: kalau tidak ada section header, treat seluruh text sebagai 1 section
    if not sections:
        slots = parse_barter_list(text)
        if slots:
            sections.append({
                "channel_name": "Barter",
                "channel_link": "",
                "slots": slots,
            })

    return sections


def is_barter_list_message(text: str) -> bool:
    """Deteksi apakah pesan berisi list barter berdasarkan format XX-XX = link."""
    if not text:
        return False
    slot_pattern = re.compile(r"\d{1,2}\s*[-–]\s*\d{1,2}\s*=\s*\S+")
    matches = slot_pattern.findall(text)
    return len(matches) >= 3  # Minimal 3 slot untuk dianggap list barter


def slot_already_passed(hour_start: int, hour_end: int) -> bool:
    """Cek apakah slot jam sudah lewat berdasarkan waktu sekarang WIB."""
    now = now_wib()
    current_hour = now.hour
    # Slot 22-00 artinya end = 0 (besok), jadi kalau sekarang >= 22 sudah lewat
    if hour_end == 0:
        hour_end = 24
    return current_hour >= hour_end


class BarterChecker:
    """Userbot checker menggunakan Telethon."""

    def __init__(self, api_id: int, api_hash: str, db):
        self.api_id = api_id
        self.api_hash = api_hash
        self.db = db
        self.client: Optional[TelegramClient] = None
        self._connected = False
        self._phone_code_hash: Optional[str] = None

    async def _get_session_string(self) -> Optional[str]:
        """Ambil session string dari MongoDB."""
        doc = await self.db.assistant_sessions.find_one({"_id": "active"})
        if doc:
            return doc.get("session_string")
        return None

    async def _save_session_string(self, session_string: str, phone: str = ""):
        """Simpan session string ke MongoDB."""
        await self.db.assistant_sessions.update_one(
            {"_id": "active"},
            {"$set": {
                "session_string": session_string,
                "phone": phone,
                "updated_at": datetime.now(timezone.utc),
            }},
            upsert=True,
        )

    async def is_logged_in(self) -> bool:
        """Cek apakah assistant sudah login dan session valid."""
        session_string = await self._get_session_string()
        if not session_string:
            return False
        try:
            client = TelegramClient(
                StringSession(session_string),
                self.api_id,
                self.api_hash,
            )
            await client.connect()
            authorized = await client.is_user_authorized()
            await client.disconnect()
            return authorized
        except Exception:
            return False

    async def send_code(self, phone: str) -> Dict[str, Any]:
        """Kirim OTP ke nomor HP untuk login."""
        client = TelegramClient(
            StringSession(),
            self.api_id,
            self.api_hash,
        )
        await client.connect()
        try:
            result = await client.send_code_request(phone)
            self._phone_code_hash = result.phone_code_hash
            # Simpan client sementara untuk verify
            self._temp_client = client
            self._temp_phone = phone
            return {"ok": True, "phone_code_hash": result.phone_code_hash}
        except Exception as exc:
            await client.disconnect()
            return {"ok": False, "error": str(exc)}

    async def verify_code(self, phone: str, code: str, password: Optional[str] = None, phone_code_hash: Optional[str] = None) -> Dict[str, Any]:
        """Verifikasi OTP dan simpan session."""
        client = getattr(self, "_temp_client", None)
        if not client:
            return {"ok": False, "error": "Kirim kode dulu sebelum verifikasi."}

        try:
            hash_to_use = phone_code_hash or self._phone_code_hash
            await client.sign_in(phone, code, phone_code_hash=hash_to_use)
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
                    return {"ok": False, "error": "Akun ini memiliki 2FA. Masukkan password.", "need_2fa": True}
            else:
                await client.disconnect()
                return {"ok": False, "error": str(exc)}

        # Simpan session
        session_string = client.session.save()
        await self._save_session_string(session_string, phone)
        await client.disconnect()

        self._temp_client = None
        self._phone_code_hash = None
        return {"ok": True, "message": "Login berhasil. Assistant aktif."}

    async def get_client(self) -> Optional[TelegramClient]:
        """Dapatkan connected client dari saved session."""
        session_string = await self._get_session_string()
        if not session_string:
            return None

        client = TelegramClient(
            StringSession(session_string),
            self.api_id,
            self.api_hash,
        )
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            return None
        return client

    async def logout(self) -> Dict[str, Any]:
        """Logout dan hapus session."""
        client = await self.get_client()
        if client:
            with suppress(Exception):
                await client.log_out()
            await client.disconnect()
        await self.db.assistant_sessions.delete_one({"_id": "active"})
        return {"ok": True, "message": "Assistant logged out."}

    async def join_channel(self, client: TelegramClient, slot: Dict[str, Any]) -> Dict[str, Any]:
        """Join channel dari invite hash atau username."""
        invite_hash = slot.get("invite_hash")
        public_username = slot.get("public_username")

        try:
            if invite_hash:
                try:
                    await client(ImportChatInviteRequest(invite_hash))
                except UserAlreadyParticipantError:
                    pass
            elif public_username:
                try:
                    await client(JoinChannelRequest(public_username))
                except UserAlreadyParticipantError:
                    pass
            else:
                return {"ok": False, "error": "Tidak ada link/username valid"}

            return {"ok": True}
        except InviteHashExpiredError:
            return {"ok": False, "error": "Link expired"}
        except InviteHashInvalidError:
            return {"ok": False, "error": "Link invalid"}
        except ChannelPrivateError:
            return {"ok": False, "error": "Channel private/banned"}
        except FloodWaitError as exc:
            return {"ok": False, "error": f"Flood wait {exc.seconds}s"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:100]}

    async def scan_channel_for_bot_links(
        self,
        client: TelegramClient,
        slot: Dict[str, Any],
        bot_usernames: List[str],
    ) -> Dict[str, Any]:
        """Scan 50 pesan terakhir di channel, cari link bot kita."""
        invite_hash = slot.get("invite_hash")
        public_username = slot.get("public_username")
        target = slot.get("target", "")

        try:
            # Resolve entity
            if public_username:
                entity = await client.get_entity(public_username)
            elif invite_hash:
                # Untuk private channel yang sudah di-join, cari dari dialogs
                entity = None
                async for dialog in client.iter_dialogs(limit=200):
                    if hasattr(dialog.entity, "username") and dialog.entity.username:
                        continue
                    # Match berdasarkan invite hash di entity
                    entity = dialog.entity
                    # Kita tidak bisa match exact invite hash ke entity,
                    # jadi kita coba get_entity dari link
                    break
                # Fallback: coba resolve dari link langsung
                if not entity:
                    try:
                        result = await client(ImportChatInviteRequest(invite_hash))
                        entity = result.chats[0] if hasattr(result, "chats") else None
                    except UserAlreadyParticipantError:
                        # Sudah join, cari dari recent messages
                        pass
                    except Exception:
                        pass

                if not entity:
                    return {
                        "ok": False,
                        "found": False,
                        "error": "Tidak bisa resolve channel private",
                    }
            else:
                return {"ok": False, "found": False, "error": "Tidak ada target valid"}

            # Scan pesan
            found_messages: List[Dict[str, Any]] = []
            bot_patterns = [
                re.compile(
                    rf"(?:https?://)?t\.me/{re.escape(username)}(?:\?start=\S+)?",
                    re.IGNORECASE,
                )
                for username in bot_usernames
            ]
            at_patterns = [
                re.compile(rf"@{re.escape(username)}\b", re.IGNORECASE)
                for username in bot_usernames
            ]

            async for message in client.iter_messages(entity, limit=SCAN_MESSAGE_LIMIT):
                text = message.text or message.message or ""
                if not text:
                    continue

                for pattern in bot_patterns + at_patterns:
                    if pattern.search(text):
                        found_messages.append({
                            "message_id": message.id,
                            "date": message.date,
                            "views": getattr(message, "views", None),
                            "text_preview": text[:100],
                        })
                        break

            if found_messages:
                # Ambil yang paling baru
                latest = found_messages[0]
                post_time = latest["date"]
                if post_time and post_time.tzinfo is None:
                    post_time = post_time.replace(tzinfo=timezone.utc)
                post_time_wib = post_time.astimezone(APP_TZ) if post_time else None

                return {
                    "ok": True,
                    "found": True,
                    "views": latest.get("views"),
                    "post_time": post_time_wib,
                    "post_time_str": post_time_wib.strftime("%H:%M WIB") if post_time_wib else "?",
                    "message_count": len(found_messages),
                }
            else:
                return {
                    "ok": True,
                    "found": False,
                    "views": None,
                    "post_time": None,
                }

        except ChannelPrivateError:
            return {"ok": False, "found": False, "error": "Channel private, belum join"}
        except Exception as exc:
            return {"ok": False, "found": False, "error": str(exc)[:100]}

    async def check_barter_list(
        self,
        sections: List[Dict[str, Any]],
        bot_usernames: List[str],
        only_passed_slots: bool = True,
    ) -> List[Dict[str, Any]]:
        """Cek semua slot di list barter.

        Args:
            sections: Hasil parse_barter_sections
            bot_usernames: List username bot yang dicari
            only_passed_slots: Jika True, hanya cek slot yang jam-nya sudah lewat
        """
        client = await self.get_client()
        if not client:
            return [{"error": "Assistant belum login. Login dulu dari website."}]

        results: List[Dict[str, Any]] = []

        try:
            for section in sections:
                section_result = {
                    "channel_name": section.get("channel_name", ""),
                    "channel_link": section.get("channel_link", ""),
                    "slots": [],
                }

                for slot in section.get("slots", []):
                    # Skip slot yang belum waktunya (kalau mode realtime)
                    if only_passed_slots and not slot_already_passed(slot["hour_start"], slot["hour_end"]):
                        section_result["slots"].append({
                            "slot": slot["slot"],
                            "target": slot["target"],
                            "status": "pending",
                            "message": "Belum waktunya",
                        })
                        continue

                    # Join channel dulu
                    join_result = await self.join_channel(client, slot)
                    if not join_result.get("ok"):
                        section_result["slots"].append({
                            "slot": slot["slot"],
                            "target": slot["target"],
                            "status": "error",
                            "message": join_result.get("error", "Gagal join"),
                        })
                        await asyncio.sleep(JOIN_DELAY_SECONDS)
                        continue

                    await asyncio.sleep(1)  # Jeda setelah join sebelum scan

                    # Scan channel
                    scan_result = await self.scan_channel_for_bot_links(client, slot, bot_usernames)

                    if scan_result.get("found"):
                        section_result["slots"].append({
                            "slot": slot["slot"],
                            "target": slot["target"],
                            "status": "found",
                            "views": scan_result.get("views"),
                            "post_time": scan_result.get("post_time_str"),
                            "message": f"✅ Ditemukan | View: {scan_result.get('views') or '?'} | Posted: {scan_result.get('post_time_str', '?')}",
                        })
                    elif scan_result.get("ok"):
                        section_result["slots"].append({
                            "slot": slot["slot"],
                            "target": slot["target"],
                            "status": "not_found",
                            "message": "❌ Link bot TIDAK ditemukan",
                        })
                    else:
                        section_result["slots"].append({
                            "slot": slot["slot"],
                            "target": slot["target"],
                            "status": "error",
                            "message": f"⚠️ {scan_result.get('error', 'Gagal scan')}",
                        })

                    await asyncio.sleep(JOIN_DELAY_SECONDS)

                results.append(section_result)
        finally:
            await client.disconnect()

        return results

    def format_report(self, results: List[Dict[str, Any]], mode: str = "realtime") -> str:
        """Format hasil cek menjadi teks laporan untuk dikirim ke group."""
        now = now_wib()
        header = f"📊 <b>Laporan Barter</b> — {now.strftime('%d/%m/%Y %H:%M WIB')}\n"
        header += f"Mode: {'🔄 Realtime' if mode == 'realtime' else '📋 Rekap Harian'}\n"
        header += "━━━━━━━━━━━━━━━━━━━━\n\n"

        body_parts: List[str] = []
        total_found = 0
        total_not_found = 0
        total_error = 0
        total_pending = 0

        for section in results:
            if section.get("error"):
                body_parts.append(f"❌ Error: {section['error']}\n")
                continue

            section_header = f"📢 <b>{section.get('channel_name', 'Channel')}</b>\n"
            if section.get("channel_link"):
                section_header += f"    {section['channel_link']}\n"
            section_header += "\n"

            slot_lines: List[str] = []
            for slot in section.get("slots", []):
                status = slot.get("status", "")
                slot_text = slot.get("slot", "")
                target = slot.get("target", "")
                message = slot.get("message", "")

                if status == "found":
                    total_found += 1
                    emoji = "✅"
                elif status == "not_found":
                    total_not_found += 1
                    emoji = "❌"
                elif status == "pending":
                    total_pending += 1
                    emoji = "⏳"
                else:
                    total_error += 1
                    emoji = "⚠️"

                slot_lines.append(f"{emoji} <b>{slot_text}</b> | {message}")

            body_parts.append(section_header + "\n".join(slot_lines) + "\n")

        # Summary
        total = total_found + total_not_found + total_error + total_pending
        summary = "\n━━━━━━━━━━━━━━━━━━━━\n"
        summary += f"📈 <b>Summary:</b> {total_found}/{total} slot terisi\n"
        summary += f"   ✅ Ditemukan: {total_found}\n"
        summary += f"   ❌ Tidak ada: {total_not_found}\n"
        if total_error:
            summary += f"   ⚠️ Error: {total_error}\n"
        if total_pending:
            summary += f"   ⏳ Belum waktunya: {total_pending}\n"

        return header + "\n".join(body_parts) + summary
