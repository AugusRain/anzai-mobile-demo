from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import Config

ROLES = ("family", "elder")
ALERT_STATUSES = {"pending", "acked", "escalated", "false_alarm", "resolved_local"}
ALERT_STAGES = {"primary_family", "backup_family", "closed"}
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")
AUDIO_TYPES = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/aac": "aac",
}
MAX_ALERTS = 200
MAX_CHAT = 500
MAX_LETTERS = 300
MAX_MEMORIES = 300
MAX_QUEUE = 200
MAX_AUDIT = 2000


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    return value[:limit]


def _num(value: Any, default: float = 0.0, low: float = 0.0, high: float = 1.0) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    if n != n:
        return default
    return max(low, min(high, n))


def _int(value: Any, default: int = 0, low: int = 0, high: int = 10**6) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _id(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not ID_RE.match(value):
        return None
    return value


def _clean_alert(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    alert_id = _id(raw.get("id"))
    if not alert_id:
        return None
    stage = _text(raw.get("escalationStage"), 40) or "primary_family"
    if stage not in ALERT_STAGES:
        stage = "primary_family"
    criteria = []
    for item in (raw.get("criteria") or [])[:10]:
        if isinstance(item, dict):
            criteria.append(
                {"label": _text(item.get("label"), 200), "passed": bool(item.get("passed"))}
            )
    evidence = []
    for item in (raw.get("evidence") or [])[:12]:
        if not isinstance(item, dict):
            continue
        evidence.append(
            {
                "source": _text(item.get("source"), 80),
                "reading": _text(item.get("reading"), 400),
                "score": _text(item.get("score"), 80),
                "kind": _text(item.get("kind"), 20),
            }
        )
    return {
        "id": alert_id,
        "title": _text(raw.get("title"), 120) or "未命名事件",
        "room": _text(raw.get("room"), 120),
        "time": _text(raw.get("time"), 40),
        "status": "pending",
        "severity": _text(raw.get("severity"), 20) or "medium",
        "confidence": _num(raw.get("confidence"), 0.5),
        "conflictK": _num(raw.get("conflictK"), 0.0),
        "summary": _text(raw.get("summary"), 1000),
        "voicePromptStatus": _text(raw.get("voicePromptStatus"), 200),
        "escalationStage": stage,
        "criteria": criteria,
        "evidence": evidence,
        "poseType": _text(raw.get("poseType"), 40),
    }


def _clean_chat(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    message_id = _id(raw.get("id"))
    role = raw.get("role")
    text = _text(raw.get("text"), 3000)
    if not message_id or role not in ("elder", "ai") or not text:
        return None
    message: Dict[str, Any] = {
        "id": message_id,
        "role": role,
        "text": text,
        "time": _text(raw.get("time"), 40),
    }
    card = raw.get("actionCard")
    if isinstance(card, dict):
        message["actionCard"] = {
            "type": _text(card.get("type"), 20),
            "label": _text(card.get("label"), 120),
            "payload": _text(card.get("payload"), 80),
        }
    return message


def _clean_memory(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    memory_id = _id(raw.get("id"))
    if not memory_id:
        return None
    return {
        "id": memory_id,
        "date": _text(raw.get("date"), 60),
        "topicHans": _text(raw.get("topicHans"), 160),
        "moodHans": _text(raw.get("moodHans"), 40),
        "moodTone": _text(raw.get("moodTone"), 20),
        "summaryHans": _text(raw.get("summaryHans"), 800),
        "quoteHans": _text(raw.get("quoteHans"), 800),
        "fromLiveAi": bool(raw.get("fromLiveAi")),
        "bookmarked": bool(raw.get("bookmarked")),
    }


def _clean_reply(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    text = _text(raw.get("textHans"), 2000)
    if not text:
        return None
    return {
        "senderHans": _text(raw.get("senderHans"), 80) or "家人",
        "senderHant": _text(raw.get("senderHant"), 80) or "家人",
        "textHans": text,
        "textHant": _text(raw.get("textHant"), 2000) or text,
        "time": _text(raw.get("time"), 40),
        "durationSec": _int(raw.get("durationSec"), 0, 0, 600),
    }


def _clean_letter(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    letter_id = _id(raw.get("id"))
    if not letter_id:
        return None
    return {
        "id": letter_id,
        "createdAt": _text(raw.get("createdAt"), 80),
        "durationSec": _int(raw.get("durationSec"), 0, 0, 600),
        "titleHant": _text(raw.get("titleHant"), 160),
        "titleHans": _text(raw.get("titleHans"), 160),
        "transcriptHant": _text(raw.get("transcriptHant"), 4000),
        "transcriptHans": _text(raw.get("transcriptHans"), 4000),
        "moodTagHant": _text(raw.get("moodTagHant"), 80),
        "moodTagHans": _text(raw.get("moodTagHans"), 80),
        "confirmedByElder": bool(raw.get("confirmedByElder")),
        "sharedToHant": _text(raw.get("sharedToHant"), 80),
        "sharedToHans": _text(raw.get("sharedToHans"), 80),
        "audioUrl": _text(raw.get("audioUrl"), 300),
    }


def _clean_queue_entry(raw: Any, songs: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    song_id = _id(raw.get("songId"))
    if not song_id or song_id not in songs:
        return None
    return {
        "songId": song_id,
        "noteHans": _text(raw.get("noteHans"), 500),
        "noteHant": _text(raw.get("noteHant"), 500),
        "time": _text(raw.get("time"), 60),
        "played": bool(raw.get("played")),
    }


def _clean_mood(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    breakdown = []
    for item in (raw.get("breakdown") or [])[:8]:
        if isinstance(item, dict):
            breakdown.append(
                {
                    "label": _text(item.get("label"), 60),
                    "pct": _int(item.get("pct"), 0, 0, 100),
                    "color": _text(item.get("color"), 20),
                }
            )
    suggestions = [
        _text(item, 240)
        for item in (raw.get("suggestionsHans") or [])[:8]
        if isinstance(item, str) and item.strip()
    ]
    return {
        "updatedAt": _text(raw.get("updatedAt"), 120),
        "headlineHans": _text(raw.get("headlineHans"), 240),
        "overviewHans": _text(raw.get("overviewHans"), 4000),
        "breakdown": breakdown,
        "suggestionsHans": suggestions,
    }


class Store:
    def __init__(self, config: Config):
        self.config = config
        self.data_dir = Path(config.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir = self.data_dir / "media"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "anzai.sqlite3"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()
        self._secret = self._load_secret()
        self._ensure_seed()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _migrate(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS households (
                id TEXT PRIMARY KEY,
                state_json TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                household_id TEXT NOT NULL,
                role TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                household_id TEXT NOT NULL,
                role TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT,
                detail_json TEXT,
                at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS media (
                id TEXT PRIMARY KEY,
                household_id TEXT NOT NULL,
                letter_id TEXT,
                filename TEXT NOT NULL,
                content_type TEXT NOT NULL,
                size INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_media_letter
                ON media(household_id, letter_id);
            """
        )
        self._conn.commit()

    def _load_secret(self) -> bytes:
        path = self.data_dir / "secret.key"
        if path.exists():
            return path.read_bytes()
        secret = os.urandom(32)
        path.write_bytes(secret)
        return secret

    def _ensure_seed(self) -> None:
        row = self._conn.execute("SELECT COUNT(*) AS n FROM households").fetchone()
        if row["n"]:
            return
        seed_path = Path(self.config.repo_root) / "backend" / "seed" / "demo_state.json"
        state = json.loads(seed_path.read_text(encoding="utf-8"))
        state.setdefault("aiSettings", {})["apiKey"] = ""
        self._conn.execute(
            "INSERT INTO households (id, state_json, version, updated_at) VALUES (?, ?, 1, ?)",
            (
                self.config.household_id,
                json.dumps(state, ensure_ascii=False, separators=(",", ":")),
                iso(now()),
            ),
        )
        self._conn.commit()

    # ---- sessions -----------------------------------------------------

    def create_session(self, role: str, ttl_seconds: Optional[int] = None) -> Tuple[str, str]:
        if role not in ROLES:
            raise ValueError("invalid role")
        ttl = int(ttl_seconds or self.config.token_ttl_seconds)
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        created = now()
        expires = created + timedelta(seconds=ttl)
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (iso(created),))
            self._conn.execute(
                "INSERT INTO sessions (token_hash, household_id, role, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (digest, self.config.household_id, role, iso(created), iso(expires)),
            )
        return token, iso(expires)

    def get_session(self, token: str) -> Optional[Dict[str, Any]]:
        if not token:
            return None
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE token_hash = ?", (digest,)
            ).fetchone()
            if not row:
                return None
            if row["expires_at"] <= iso(now()):
                self._conn.execute("DELETE FROM sessions WHERE token_hash = ?", (digest,))
                self._conn.commit()
                return None
            if row["household_id"] != self.config.household_id:
                return None
            return {
                "token_hash": digest,
                "household_id": row["household_id"],
                "role": row["role"],
                "expires_at": row["expires_at"],
            }

    def revoke_session(self, token: str) -> None:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM sessions WHERE token_hash = ?", (digest,))

    # ---- state --------------------------------------------------------

    def get_state(self) -> Tuple[Dict[str, Any], int, str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT state_json, version, updated_at FROM households WHERE id = ?",
                (self.config.household_id,),
            ).fetchone()
            if not row:
                raise KeyError("household missing")
            return json.loads(row["state_json"]), int(row["version"]), row["updated_at"]

    def apply_sync(self, role: str, changes: Any) -> Tuple[Dict[str, Any], int, List[str]]:
        if role not in ROLES:
            raise ValueError("invalid role")
        if not isinstance(changes, dict):
            raise ValueError("changes must be an object")
        with self._lock:
            state, version, _ = self.get_state()
            applied = self._apply(state, role, changes)
            if applied:
                version += 1
                self._conn.execute(
                    "UPDATE households SET state_json = ?, version = ?, updated_at = ? WHERE id = ?",
                    (
                        json.dumps(state, ensure_ascii=False, separators=(",", ":")),
                        version,
                        iso(now()),
                        self.config.household_id,
                    ),
                )
                self._conn.commit()
            return state, version, applied

    def _audit(self, role: str, action: str, target: Optional[str] = None, detail: Any = None) -> None:
        self._conn.execute(
            "INSERT INTO audit (household_id, role, action, target, detail_json, at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                self.config.household_id,
                role,
                action,
                target,
                json.dumps(detail, ensure_ascii=False) if detail is not None else None,
                iso(now()),
            ),
        )
        self._conn.execute(
            "DELETE FROM audit WHERE id NOT IN ("
            " SELECT id FROM audit ORDER BY id DESC LIMIT ?)", (MAX_AUDIT,)
        )

    def _media_url_ok(self, url: str) -> bool:
        match = re.match(r"^/api/v1/media/([a-f0-9]{16,64})\?sig=([a-f0-9]{32,64})$", url)
        if not match:
            return False
        media_id, sig = match.group(1), match.group(2)
        if not self.verify_media_signature(media_id, sig):
            return False
        row = self._conn.execute(
            "SELECT household_id FROM media WHERE id = ?", (media_id,)
        ).fetchone()
        return bool(row and row["household_id"] == self.config.household_id)

    def _apply(self, state: Dict[str, Any], role: str, changes: Dict[str, Any]) -> List[str]:
        applied: List[str] = []
        stamp = iso(now())
        alerts = state.setdefault("alerts", [])
        alerts_by_id = {a.get("id"): a for a in alerts if isinstance(a, dict)}

        if role == "elder":
            created = []
            for raw in (changes.get("alertsCreate") or [])[:20]:
                alert = _clean_alert(raw)
                if alert and alert["id"] not in alerts_by_id:
                    created.append(alert)
                    alerts_by_id[alert["id"]] = alert
            if created:
                alerts[0:0] = created
                del alerts[MAX_ALERTS:]
                applied.append("alert.create")
                self._audit(role, "alert.create", created[0]["id"], {"count": len(created)})

        if role == "family":
            updates = {}
            for raw in (changes.get("alertsUpdate") or [])[:50]:
                if isinstance(raw, dict) and _id(raw.get("id")):
                    updates[raw["id"]] = raw
            for alert_id, raw in updates.items():
                alert = alerts_by_id.get(alert_id)
                if not alert:
                    continue
                status = raw.get("status")
                stage = raw.get("escalationStage")
                previous = alert.get("status")
                changed = False
                if status in ALERT_STATUSES and status != alert.get("status"):
                    alert["status"] = status
                    changed = True
                    if status == "acked":
                        alert["acked_at"] = stamp
                        alert["acked_by"] = role
                    elif status == "escalated":
                        alert["escalated_at"] = stamp
                    elif status == "false_alarm":
                        alert["closed_at"] = stamp
                    self._audit(
                        role, "alert.update", alert_id, {"from": previous, "to": status}
                    )
                if stage in ALERT_STAGES and stage != alert.get("escalationStage"):
                    alert["escalationStage"] = stage
                    changed = True
                    if stage == "closed":
                        alert["closed_at"] = stamp
                if changed:
                    applied.append("alert.update")

        chat = state.setdefault("chatMessages", [])
        if role == "elder":
            known = {m.get("id") for m in chat if isinstance(m, dict)}
            new_messages = []
            for raw in (changes.get("chatMessages") or [])[:80]:
                message = _clean_chat(raw)
                if message and message["id"] not in known:
                    new_messages.append(message)
                    known.add(message["id"])
            if new_messages:
                chat.extend(new_messages)
                del chat[: max(0, len(chat) - MAX_CHAT)]
                applied.append("chat.create")

        if role == "elder":
            memories = state.setdefault("memories", [])
            known = {m.get("id") for m in memories if isinstance(m, dict)}
            new_memories = []
            for raw in (changes.get("memories") or [])[:50]:
                memory = _clean_memory(raw)
                if memory and memory["id"] not in known:
                    new_memories.append(memory)
                    known.add(memory["id"])
            if new_memories:
                memories[0:0] = new_memories
                del memories[MAX_MEMORIES:]
                applied.append("memory.create")

        letters = state.setdefault("letters", [])
        letters_by_id = {x.get("id"): x for x in letters if isinstance(x, dict)}
        if role == "elder":
            new_letters = []
            for raw in (changes.get("lettersCreate") or [])[:20]:
                letter = _clean_letter(raw)
                if not letter or letter["id"] in letters_by_id:
                    continue
                if letter.get("audioUrl") and not self._media_url_ok(letter["audioUrl"]):
                    letter.pop("audioUrl", None)
                new_letters.append(letter)
                letters_by_id[letter["id"]] = letter
            if new_letters:
                letters[0:0] = new_letters
                del letters[MAX_LETTERS:]
                applied.append("letter.create")
                self._audit(role, "letter.create", new_letters[0]["id"], {"count": len(new_letters)})
        if role == "family":
            for raw in (changes.get("lettersReply") or [])[:20]:
                if not isinstance(raw, dict):
                    continue
                letter = letters_by_id.get(raw.get("id"))
                reply = _clean_reply(raw.get("familyReply"))
                if not letter or not reply:
                    continue
                letter["familyReply"] = reply
                letter["familyRepliedAt"] = stamp
                applied.append("letter.reply")
                self._audit(role, "letter.reply", letter["id"], {"time": reply["time"]})

        if role == "family":
            songs = state.setdefault("songs", [])
            songs_by_id = {s.get("id"): s for s in songs if isinstance(s, dict)}
            for raw in (changes.get("songs") or [])[:50]:
                if not isinstance(raw, dict):
                    continue
                song = songs_by_id.get(raw.get("id"))
                if not song:
                    continue
                changed = False
                for field, limit in (("pushedBy", 80), ("pushedMessage", 500), ("pushedAt", 60)):
                    if field in raw:
                        value = _text(raw.get(field), limit)
                        if value != song.get(field):
                            song[field] = value
                            changed = True
                if changed:
                    applied.append("song.push")
                    self._audit(role, "song.push", song["id"])
            queue = state.setdefault("pushedSongQueue", [])
            known = {(x.get("songId"), x.get("time")) for x in queue if isinstance(x, dict)}
            new_entries = []
            for raw in (changes.get("songPushes") or [])[:50]:
                entry = _clean_queue_entry(raw, songs_by_id)
                if not entry:
                    continue
                key = (entry["songId"], entry["time"])
                if key in known:
                    continue
                known.add(key)
                new_entries.append(entry)
            if new_entries:
                queue[0:0] = new_entries
                del queue[MAX_QUEUE:]
                applied.append("song.queue")
                self._audit(role, "song.queue", new_entries[0]["songId"], {"count": len(new_entries)})

        if role == "elder":
            queue = state.setdefault("pushedSongQueue", [])
            for raw in (changes.get("queuePlayed") or [])[:50]:
                if not isinstance(raw, dict):
                    continue
                song_id = raw.get("songId")
                played_time = raw.get("time")
                for entry in queue:
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("songId") != song_id or entry.get("played"):
                        continue
                    if played_time and entry.get("time") != played_time:
                        continue
                    entry["played"] = True
                    applied.append("song.played")
                    break

        if role == "elder":
            mood = _clean_mood(changes.get("moodSummary"))
            if mood and mood != state.get("moodSummary"):
                state["moodSummary"] = mood
                applied.append("mood.update")

            elder_name = _text(changes.get("elderName"), 40).strip()
            if elder_name and state.setdefault("aiSettings", {}).get("elderName") != elder_name:
                state["aiSettings"]["elderName"] = elder_name
                applied.append("prefs.update")

        return applied

    def list_audit(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, role, action, target, detail_json, at FROM audit"
                " WHERE household_id = ? ORDER BY id DESC LIMIT ?",
                (self.config.household_id, max(1, min(limit, 200))),
            ).fetchall()
            out = []
            for row in rows:
                out.append(
                    {
                        "id": row["id"],
                        "role": row["role"],
                        "action": row["action"],
                        "target": row["target"],
                        "detail": json.loads(row["detail_json"]) if row["detail_json"] else None,
                        "at": row["at"],
                    }
                )
            return out

    # ---- media --------------------------------------------------------

    def media_signature(self, media_id: str) -> str:
        return hmac.new(self._secret, media_id.encode("ascii"), hashlib.sha256).hexdigest()

    def verify_media_signature(self, media_id: str, signature: str) -> bool:
        expected = self.media_signature(media_id)
        return hmac.compare_digest(expected, signature)

    def put_letter_audio(
        self, letter_id: str, data: bytes, content_type: str
    ) -> Tuple[str, str]:
        mime = content_type.split(";", 1)[0].strip().lower()
        ext = AUDIO_TYPES.get(mime)
        if not ext:
            raise ValueError("unsupported audio type")
        stamp = iso(now())
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM media WHERE household_id = ? AND letter_id = ?",
                (self.config.household_id, letter_id),
            ).fetchone()
            if row:
                media_id = row["id"]
                old_path = self.media_dir / row["filename"]
                filename = f"{media_id}.{ext}"
                new_path = self.media_dir / filename
                tmp_path = self.media_dir / (filename + ".tmp")
                tmp_path.write_bytes(data)
                os.replace(tmp_path, new_path)
                self._conn.execute(
                    "UPDATE media SET filename = ?, content_type = ?, size = ?, created_at = ?"
                    " WHERE id = ?",
                    (filename, mime, len(data), stamp, media_id),
                )
                self._conn.commit()
                if old_path != new_path and old_path.exists():
                    old_path.unlink(missing_ok=True)
            else:
                media_id = secrets.token_hex(16)
                filename = f"{media_id}.{ext}"
                tmp_path = self.media_dir / (filename + ".tmp")
                tmp_path.write_bytes(data)
                os.replace(tmp_path, self.media_dir / filename)
                self._conn.execute(
                    "INSERT INTO media (id, household_id, letter_id, filename, content_type, size, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        media_id,
                        self.config.household_id,
                        letter_id,
                        filename,
                        mime,
                        len(data),
                        stamp,
                    ),
                )
                self._conn.commit()
            self._audit("elder", "letter.audio", letter_id, {"size": len(data), "type": mime})
            self._conn.commit()
            return media_id, self.media_url(media_id)

    def media_url(self, media_id: str) -> str:
        return f"/api/v1/media/{media_id}?sig={self.media_signature(media_id)}"

    def get_media(self, media_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM media WHERE id = ? AND household_id = ?",
                (media_id, self.config.household_id),
            ).fetchone()
            if not row:
                return None
            return {
                "id": row["id"],
                "filename": row["filename"],
                "content_type": row["content_type"],
                "size": row["size"],
                "path": self.media_dir / row["filename"],
            }
