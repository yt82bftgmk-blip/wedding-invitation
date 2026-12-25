#!/usr/bin/env python3
"""
Wedding Invitation & RSVP Server for Nazar & Sofia
Supports bilingual website, Israeli Bit integration, Telegram notifications, and Owner Admin Dashboard with CMS & Photo Upload.
"""

import os
import re
import sys
import json
import sqlite3
import base64
import time
import threading
import urllib.request
import urllib.parse
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from datetime import datetime

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", 8080))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")
UPLOADS_DIR = os.path.join(PUBLIC_DIR, "uploads")
DB_PATH = os.environ.get("WEDDING_DB_PATH", os.path.join(BASE_DIR, "wedding.db"))
CONFIG_PATH = os.environ.get("WEDDING_CONFIG_PATH", os.path.join(BASE_DIR, "config.json"))
ADMIN_PATH = os.environ.get("WEDDING_ADMIN_PATH", "/admin").rstrip("/") or "/admin"

os.makedirs(UPLOADS_DIR, exist_ok=True)


def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"Error loading config: {e}")
    return {
        "wedding": {
            "groom_ru": "Назар",
            "bride_ru": "София",
            "groom_he": "נזר",
            "bride_he": "סופיה",
            "date": "2027-09-15T18:00:00",
            "venue_name_ru": "Зал торжеств «Royal Garden»",
            "venue_name_he": "אולם אירועים «Royal Garden»",
            "venue_city_ru": "Тель-Авив / Центр Израиля",
            "venue_city_he": "תל אביב / מרכז",
            "waze_link": "https://waze.com/ul",
            "google_maps_link": "https://maps.google.com",
            "bit_phone": "+972 50-000-0000",
            "bit_name": "Nazar & Sofia",
            "bit_link": "",
            "bit_reason_ru": "Подарок на свадьбу Назара и Софии",
            "bit_reason_he": "מתנה לחתונה של נזר וסופיה"
        },
        "photos": {
            "hero": "https://images.unsplash.com/photo-1519741497674-611481863552?auto=format&fit=crop&w=800&q=80",
            "gallery": []
        },
        "telegram": {
            "enabled": False,
            "bot_token": "",
            "chat_id": ""
        },
        "google_sheets": {
            "enabled": False,
            "spreadsheet_id": "1zveZY_w_MAsfhQ8R6Dofp_bpJMpsL-371qN8LoimJyE",
            "webhook_url": "",
            "secret": ""
        },
        "admin": {
            "password": "wedding2027admin"
        }
    }


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


_RATE_LIMIT_STORE = {}
_RATE_LIMIT_LOCK = threading.Lock()
_PHONE_ALLOWED_RE = re.compile(r"^[0-9+\-\s().]{6,30}$")


def is_rate_limited(client_ip, bucket, limit, window_sec):
    """Sliding-window in-memory rate limiter keyed by (bucket, client_ip)."""
    now = time.time()
    key = (bucket, client_ip or "unknown")
    with _RATE_LIMIT_LOCK:
        timestamps = [t for t in _RATE_LIMIT_STORE.get(key, []) if now - t < window_sec]
        if len(timestamps) >= limit:
            _RATE_LIMIT_STORE[key] = timestamps
            return True
        timestamps.append(now)
        _RATE_LIMIT_STORE[key] = timestamps
        if len(_RATE_LIMIT_STORE) > 5000:
            cutoff = now - 3600
            stale = [k for k, v in _RATE_LIMIT_STORE.items() if not v or v[-1] < cutoff]
            for k in stale:
                del _RATE_LIMIT_STORE[k]
    return False


def validate_rsvp_payload(payload):
    """Validate RSVP fields, enforce length bounds, and detect honeypot bots.
    Returns (is_honeypot, error_message, cleaned_dict).
    """
    if not isinstance(payload, dict):
        return False, "Invalid payload", None

    if str(payload.get("website_url", "") or "").strip():
        return True, None, None

    first_name = str(payload.get("first_name", "") or "").strip()
    last_name = str(payload.get("last_name", "") or "").strip()
    phone = str(payload.get("phone", "") or "").strip()
    attendance = str(payload.get("attendance", "attending") or "attending").strip()
    message = str(payload.get("message", "") or "").strip()
    language = str(payload.get("language", "ru") or "ru").strip()

    if not first_name or not last_name or not phone:
        return False, "First name, last name, and phone are required", None
    if len(first_name) > 80 or len(last_name) > 80:
        return False, "Name is too long (max 80 characters)", None
    if not _PHONE_ALLOWED_RE.match(phone) or sum(c.isdigit() for c in phone) < 6:
        return False, "Invalid phone number format", None
    if attendance not in ("attending", "declined"):
        return False, "Invalid attendance value", None
    if language not in ("ru", "he"):
        language = "ru"
    if len(message) > 1000:
        return False, "Message is too long (max 1000 characters)", None

    try:
        guests_count = int(payload.get("guests_count", 1))
    except (TypeError, ValueError):
        return False, "Invalid guests_count", None
    if guests_count < 1 or guests_count > 20:
        return False, "guests_count must be between 1 and 20", None

    custom_answers = payload.get("custom_answers")
    if not isinstance(custom_answers, dict):
        custom_answers = {}
    elif len(custom_answers) > 30 or len(json.dumps(custom_answers, ensure_ascii=False)) > 8192:
        return False, "custom_answers is too large", None

    return False, None, {
        "first_name": first_name,
        "last_name": last_name,
        "phone": phone,
        "attendance": attendance,
        "guests_count": guests_count,
        "message": message,
        "language": language,
        "custom_answers": custom_answers,
    }


_TRANSLATION_CACHE = {}
_TRANSLATION_LOCK = threading.Lock()


def translate_ru_to_he(text):
    """Translate Russian text to Hebrew using Google Translate with MyMemory fallback."""
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    if not cleaned:
        return ""

    with _TRANSLATION_LOCK:
        cached = _TRANSLATION_CACHE.get(cleaned)
    if cached is not None:
        return cached

    translated = None

    # Primary: Google Translate unofficial endpoint (stdlib urllib)
    try:
        q = urllib.parse.quote(cleaned)
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=ru&tl=he&dt=t&q={q}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, list) and data and isinstance(data[0], list):
                parts = [part[0] for part in data[0] if isinstance(part, list) and part and part[0]]
                candidate = "".join(parts).strip()
                if candidate:
                    translated = candidate
    except Exception as e:
        print(f"Google translate error: {e}")

    # Fallback: MyMemory API
    if not translated:
        try:
            q = urllib.parse.quote(cleaned)
            url = f"https://api.mymemory.translated.net/get?q={q}&langpair=ru|he"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                candidate = (data.get("responseData") or {}).get("translatedText", "").strip()
                if candidate and "MYMEMORY WARNING" not in candidate.upper():
                    translated = candidate
        except Exception as e:
            print(f"MyMemory translate error: {e}")

    if translated:
        with _TRANSLATION_LOCK:
            if len(_TRANSLATION_CACHE) > 2000:
                _TRANSLATION_CACHE.clear()
            _TRANSLATION_CACHE[cleaned] = translated
    return translated


def _translate_pair_if_needed(new_ru, new_he, old_ru, old_he, default_ru=None, default_he=None):
    """Return translated Hebrew string if Russian changed and Hebrew was not manually edited."""
    if not isinstance(new_ru, str):
        return None
    ru_clean = new_ru.strip()
    if not ru_clean:
        return None

    old_ru_clean = old_ru.strip() if isinstance(old_ru, str) else None
    old_he_clean = old_he.strip() if isinstance(old_he, str) else None
    new_he_clean = new_he.strip() if isinstance(new_he, str) else ""

    if old_ru_clean is not None:
        ru_changed = (ru_clean != old_ru_clean)
        he_untouched = (new_he_clean == (old_he_clean or ""))
        if (ru_changed and he_untouched) or (not new_he_clean):
            return translate_ru_to_he(ru_clean)
    else:
        # New item/key
        is_default_ru = (default_ru is not None and ru_clean == default_ru)
        is_default_he = (default_he is not None and new_he_clean == default_he)
        if (not new_he_clean) or (is_default_he and not is_default_ru):
            return translate_ru_to_he(ru_clean)
    return None


def auto_translate_config_ru_to_he(old_cfg, new_cfg):
    """Automatically translate changed/new Russian fields in config to Hebrew."""
    count = 0
    old_w = old_cfg.get("wedding") or {}
    new_w = new_cfg.get("wedding") or {}

    for ru_key, he_key in (
        ("groom_ru", "groom_he"),
        ("bride_ru", "bride_he"),
        ("venue_name_ru", "venue_name_he"),
        ("venue_city_ru", "venue_city_he"),
        ("bit_reason_ru", "bit_reason_he"),
    ):
        tr = _translate_pair_if_needed(
            new_w.get(ru_key),
            new_w.get(he_key),
            old_w.get(ru_key),
            old_w.get(he_key),
        )
        if tr:
            new_w[he_key] = tr
            count += 1

    # wedding.texts.ru -> wedding.texts.he
    old_texts = old_w.get("texts") or {}
    old_ru_texts = old_texts.get("ru") or {}
    old_he_texts = old_texts.get("he") or {}
    if isinstance(new_w.get("texts"), dict):
        new_ru_texts = new_w["texts"].setdefault("ru", {})
        new_he_texts = new_w["texts"].setdefault("he", {})
        for key, ru_val in list(new_ru_texts.items()):
            if not isinstance(ru_val, str) or not ru_val.strip():
                continue
            tr = _translate_pair_if_needed(
                ru_val,
                new_he_texts.get(key),
                old_ru_texts.get(key),
                old_he_texts.get(key),
            )
            if tr:
                new_he_texts[key] = tr
                count += 1

    # wedding.rsvp_custom_fields
    old_fields = old_w.get("rsvp_custom_fields") or []
    old_fields_by_id = {f.get("id"): f for f in old_fields if isinstance(f, dict) and f.get("id")}
    if isinstance(new_w.get("rsvp_custom_fields"), list):
        for f in new_w["rsvp_custom_fields"]:
            if not isinstance(f, dict):
                continue
            old_f = old_fields_by_id.get(f.get("id"), {})
            tr_label = _translate_pair_if_needed(
                f.get("label_ru"),
                f.get("label_he"),
                old_f.get("label_ru") if old_f else None,
                old_f.get("label_he") if old_f else None,
                default_ru="Новый пункт",
                default_he="שדה חדש",
            )
            if tr_label:
                f["label_he"] = tr_label
                count += 1

            tr_ph = _translate_pair_if_needed(
                f.get("placeholder_ru"),
                f.get("placeholder_he"),
                old_f.get("placeholder_ru") if old_f else None,
                old_f.get("placeholder_he") if old_f else None,
            )
            if tr_ph:
                f["placeholder_he"] = tr_ph
                count += 1

            old_opts = old_f.get("options") if isinstance(old_f.get("options"), list) else []
            if isinstance(f.get("options"), list):
                for idx, opt in enumerate(f["options"]):
                    if not isinstance(opt, dict):
                        continue
                    old_opt = old_opts[idx] if idx < len(old_opts) and isinstance(old_opts[idx], dict) else {}
                    ru_opt = (opt.get("label_ru") or "").strip()
                    he_opt = (opt.get("label_he") or "").strip()
                    if old_opt:
                        tr_opt = _translate_pair_if_needed(
                            ru_opt, he_opt, old_opt.get("label_ru"), old_opt.get("label_he")
                        )
                    else:
                        is_def_ru = bool(re.match(r"^Вариант \d+$", ru_opt))
                        is_def_he = bool(re.match(r"^אפשרות \d+$", he_opt))
                        tr_opt = translate_ru_to_he(ru_opt) if (ru_opt and ((not he_opt) or (is_def_he and not is_def_ru))) else None
                    if tr_opt:
                        opt["label_he"] = tr_opt
                        count += 1

    # wedding.guest_options
    old_guest_opts = old_w.get("guest_options") or []
    if isinstance(new_w.get("guest_options"), list):
        for idx, opt in enumerate(new_w["guest_options"]):
            if not isinstance(opt, dict):
                continue
            old_opt = old_guest_opts[idx] if idx < len(old_guest_opts) and isinstance(old_guest_opts[idx], dict) else {}
            tr_go = _translate_pair_if_needed(
                opt.get("label_ru"),
                opt.get("label_he"),
                old_opt.get("label_ru") if old_opt else None,
                old_opt.get("label_he") if old_opt else None,
            )
            if tr_go:
                opt["label_he"] = tr_go
                count += 1

    # photos.stories
    old_stories = (old_cfg.get("photos") or {}).get("stories") or []
    new_stories = (new_cfg.get("photos") or {}).get("stories")
    if isinstance(new_stories, list):
        for idx, st in enumerate(new_stories):
            if not isinstance(st, dict):
                continue
            old_st = old_stories[idx] if idx < len(old_stories) and isinstance(old_stories[idx], dict) else {}
            tr_title = _translate_pair_if_needed(
                st.get("title_ru"),
                st.get("title_he"),
                old_st.get("title_ru") if old_st else None,
                old_st.get("title_he") if old_st else None,
                default_ru="Наше маленькое чудо",
                default_he="הנס הקטן שלנו",
            )
            if tr_title:
                st["title_he"] = tr_title
                count += 1

            tr_story = _translate_pair_if_needed(
                st.get("story_ru"),
                st.get("story_he"),
                old_st.get("story_ru") if old_st else None,
                old_st.get("story_he") if old_st else None,
                default_ru="Особенное мгновение нашей любви, наполненное теплом, нежностью и искренней радостью.",
                default_he="רגע מיוחד של אהבה, מלא בחום, רוך ושמחה כנה.",
            )
            if tr_story:
                st["story_he"] = tr_story
                count += 1

    return count


def normalize_phone(phone):
    """Normalize Israeli (+972 / 05X) and Russian (+7 / 8) phone numbers to a canonical digit form."""
    digits = re.sub(r"\D", "", str(phone or ""))
    if not digits:
        return ""
    if digits.startswith("972") and len(digits) == 12:
        return "972" + digits[3:]
    if digits.startswith("0") and len(digits) == 10:
        return "972" + digits[1:]
    if len(digits) == 9 and digits.startswith("5"):
        return "972" + digits
    if len(digits) == 11 and digits[0] in ("7", "8"):
        return "7" + digits[1:]
    if len(digits) == 10 and digits.startswith("9"):
        return "7" + digits
    return digits


def normalize_name_part(value):
    return " ".join(str(value or "").split()).lower().replace("ё", "е")


def normalize_full_name_string(value):
    return " ".join(normalize_name_part(value).split())


def is_valid_full_name(value):
    parts = [p for p in normalize_full_name_string(value).split() if p]
    return len(parts) >= 2


def build_full_name_key(first_name, last_name):
    fn = normalize_name_part(first_name)
    ln = normalize_name_part(last_name)
    if not fn or not ln:
        return ""
    return f"{fn}|{ln}"


def extract_adult_names_from_custom(custom_answers):
    """Return list of (group_key, raw_name) from family_adults and companion_name."""
    results = []
    if not isinstance(custom_answers, dict):
        return results
    for key in ("family_adults", "companion_name"):
        entry = custom_answers.get(key)
        if not entry:
            continue
        raw_val = entry.get("value", "") if isinstance(entry, dict) else str(entry)
        raw_str = str(raw_val or "").strip()
        if not raw_str or raw_str.isdigit():
            continue
        for part in re.split(r"[,;\n]+", raw_str):
            cleaned = " ".join(part.split()).strip()
            if cleaned:
                results.append((key, cleaned))
    return results


def validate_adult_names_and_duplicates(cursor, first_name, last_name, attendance, custom_answers, exclude_id=None):
    """Validate full names (first + last) for non-child guests and check duplicates across form & DB."""
    if attendance == "attending":
        # 1. Validate that every family_adults / companion_name entry has full name (2+ words)
        if isinstance(custom_answers, dict):
            for key in ("family_adults", "companion_name"):
                entry = custom_answers.get(key)
                if not isinstance(entry, dict):
                    continue
                count = int(entry.get("count") or 0)
                names = [n for k, n in extract_adult_names_from_custom({key: entry}) if k == key]
                if count > 0 and len(names) < count:
                    return 400, {
                        "error": "invalid_adult_name",
                        "message_ru": "Укажите полное имя и фамилию для каждого гостя (кроме детей).",
                        "message_he": "יש להזין שם פרטי ושם משפחה מלאים לכל אורח/ת (למעט ילדים).",
                    }
                for raw_name in names:
                    if not is_valid_full_name(raw_name):
                        return 400, {
                            "error": "invalid_adult_name",
                            "name": raw_name,
                            "message_ru": f"Укажите имя и фамилию полностью для «{raw_name}».",
                            "message_he": f"יש להזין שם פרטי ושם משפחה מלאים עבור «{raw_name}».",
                        }

        # 2. Check internal duplicates within this submission
        primary_raw = f"{first_name} {last_name}".strip()
        submitted = [(primary_raw, normalize_full_name_string(primary_raw))]
        for _, raw_name in extract_adult_names_from_custom(custom_answers):
            submitted.append((raw_name, normalize_full_name_string(raw_name)))

        seen = set()
        for raw_name, norm_name in submitted:
            if not norm_name:
                continue
            if norm_name in seen:
                return 409, {
                    "error": "duplicate_guest_name",
                    "duplicate_name": raw_name,
                    "message_ru": f"Этот человек («{raw_name}») уже указан в списке!",
                    "message_he": f"אורח/ת זה («{raw_name}») כבר רשום/ה ברשימה!",
                }
            seen.add(norm_name)

        # 3. Check against all existing adult guests in DB (primary + family_adults + companion_name)
        if exclude_id is not None:
            cursor.execute("SELECT id, first_name, last_name, custom_answers FROM rsvps WHERE id != ?", (exclude_id,))
        else:
            cursor.execute("SELECT id, first_name, last_name, custom_answers FROM rsvps")
        existing_norms = set()
        for row in cursor.fetchall():
            row_primary = normalize_full_name_string(f"{row[1]} {row[2]}")
            if row_primary:
                existing_norms.add(row_primary)
            try:
                row_ca = json.loads(row[3]) if row[3] else {}
            except Exception:
                row_ca = {}
            for _, ex_name in extract_adult_names_from_custom(row_ca):
                ex_norm = normalize_full_name_string(ex_name)
                if ex_norm:
                    existing_norms.add(ex_norm)

        for raw_name, norm_name in submitted:
            if norm_name and norm_name in existing_norms:
                return 409, {
                    "error": "duplicate_guest_name",
                    "duplicate_name": raw_name,
                    "message_ru": f"Этот человек («{raw_name}») уже записан в списке гостей!",
                    "message_he": f"אורח/ת זה («{raw_name}») כבר רשום/ה ברשימת האורחים!",
                }

    return None, None


def find_duplicate_rsvp(cursor, first_name="", last_name="", phone="", exclude_id=None):
    """Check if an RSVP already exists by normalized phone or normalized full name."""
    select_cols = (
        "id, first_name, last_name, phone, attendance, guests_count, "
        "message, custom_answers, created_at"
    )
    norm_phone = normalize_phone(phone)
    if norm_phone:
        if exclude_id is not None:
            cursor.execute(
                f"SELECT {select_cols} FROM rsvps WHERE phone_normalized = ? AND id != ? LIMIT 1",
                (norm_phone, exclude_id)
            )
        else:
            cursor.execute(
                f"SELECT {select_cols} FROM rsvps WHERE phone_normalized = ? LIMIT 1",
                (norm_phone,)
            )
        row = cursor.fetchone()
        if row:
            return "phone", row

    full_name_key = build_full_name_key(first_name, last_name)
    if full_name_key:
        if exclude_id is not None:
            cursor.execute(
                f"SELECT {select_cols} FROM rsvps WHERE full_name_normalized = ? AND id != ? LIMIT 1",
                (full_name_key, exclude_id)
            )
        else:
            cursor.execute(
                f"SELECT {select_cols} FROM rsvps WHERE full_name_normalized = ? LIMIT 1",
                (full_name_key,)
            )
        row = cursor.fetchone()
        if row:
            return "name", row

    return None, None


def serialize_existing_rsvp(row):
    if not row:
        return None
    raw_custom = row[7]
    try:
        custom_answers = json.loads(raw_custom) if raw_custom else {}
    except Exception:
        custom_answers = {}
    if not isinstance(custom_answers, dict):
        custom_answers = {}
    return {
        "id": row[0],
        "first_name": row[1],
        "last_name": row[2],
        "phone": row[3],
        "attendance": row[4],
        "guests_count": row[5],
        "message": row[6] or "",
        "custom_answers": custom_answers,
        "created_at": row[8],
    }


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS rsvps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            first_name TEXT NOT NULL,
            last_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            attendance TEXT NOT NULL,
            guests_count INTEGER DEFAULT 1,
            message TEXT,
            language TEXT DEFAULT 'ru',
            custom_answers TEXT DEFAULT '{}',
            phone_normalized TEXT DEFAULT '',
            full_name_normalized TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("PRAGMA table_info(rsvps)")
    cols = [row[1] for row in cursor.fetchall()]
    if "custom_answers" not in cols:
        cursor.execute("ALTER TABLE rsvps ADD COLUMN custom_answers TEXT DEFAULT '{}'")
    if "phone_normalized" not in cols:
        cursor.execute("ALTER TABLE rsvps ADD COLUMN phone_normalized TEXT DEFAULT ''")
    if "full_name_normalized" not in cols:
        cursor.execute("ALTER TABLE rsvps ADD COLUMN full_name_normalized TEXT DEFAULT ''")

    cursor.execute("SELECT id, first_name, last_name, phone, phone_normalized, full_name_normalized FROM rsvps")
    for row_id, fn, ln, ph, p_norm, n_norm in cursor.fetchall():
        expected_p = normalize_phone(ph)
        expected_n = build_full_name_key(fn, ln)
        if p_norm != expected_p or n_norm != expected_n:
            cursor.execute(
                "UPDATE rsvps SET phone_normalized = ?, full_name_normalized = ? WHERE id = ?",
                (expected_p, expected_n, row_id)
            )

    cursor.execute("CREATE INDEX IF NOT EXISTS idx_rsvps_phone_norm ON rsvps(phone_normalized)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_rsvps_full_name_norm ON rsvps(full_name_normalized)")
    conn.commit()
    conn.close()


def send_telegram_notification(rsvp_data, is_update=False, prev_guests_count=None):
    cfg = load_config()
    tg = cfg.get("telegram", {})
    if not tg.get("enabled") or not tg.get("bot_token") or not tg.get("chat_id"):
        return False

    bot_token = tg["bot_token"]
    raw_chat_id = tg["chat_id"]

    if isinstance(raw_chat_id, list):
        chat_ids = [str(x).strip() for x in raw_chat_id if str(x).strip()]
    elif isinstance(raw_chat_id, str):
        chat_ids = [x.strip() for x in raw_chat_id.replace(",", " ").split() if x.strip()]
    else:
        chat_ids = [str(raw_chat_id)] if raw_chat_id else []

    if not chat_ids:
        return False

    status_icon = "🎉" if rsvp_data.get("attendance") == "attending" else "💔"
    status_text = "БУДЕТ ПРИСУТСТВОВАТЬ" if rsvp_data.get("attendance") == "attending" else "НЕ СМОЖЕТ ПРИЙТИ"
    header = (
        f"✏️ <b>Гость обновил свою запись!</b>"
        if is_update
        else f"{status_icon} <b>Новый ответ на приглашение!</b>"
    )
    new_count = rsvp_data.get("guests_count", 1)
    if is_update and prev_guests_count is not None and prev_guests_count != new_count:
        guests_line = f"👥 <b>Количество человек:</b> {prev_guests_count} → <b>{new_count}</b>"
    else:
        guests_line = f"👥 <b>Количество человек:</b> {new_count}"

    msg_lines = [
        header,
        "",
        f"👤 <b>Гость:</b> {rsvp_data.get('first_name', '')} {rsvp_data.get('last_name', '')}",
        f"📞 <b>Телефон:</b> {rsvp_data.get('phone', '')}",
        f"📊 <b>Статус:</b> {status_icon} {status_text}",
        guests_line,
    ]

    if rsvp_data.get("message"):
        msg_lines.append(f"💌 <b>Поздравление:</b>\n<i>«{rsvp_data.get('message')}»</i>")

    custom_answers = rsvp_data.get("custom_answers") or {}
    if isinstance(custom_answers, dict) and custom_answers:
        for k, v in custom_answers.items():
            if isinstance(v, dict):
                label = v.get("label_ru") or v.get("label_he") or k
                val = v.get("value", "")
            else:
                label = k
                val = v
            if val not in (None, ""):
                msg_lines.append(f"📝 <b>{label}:</b> {val}")

    msg_lines.append("")
    msg_lines.append(f"⏰ {datetime.now().strftime('%Y-%m-%d %H:%M')}")

    full_text = "\n".join(msg_lines)
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"

    success_any = False
    for cid in chat_ids:
        payload = {
            "chat_id": cid,
            "text": full_text,
            "parse_mode": "HTML"
        }
        try:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as response:
                success_any = True
        except Exception as e:
            print(f"Failed to send Telegram alert to {cid}: {e}")

    return success_any


_GSHEETS_SYNC_LOCK = threading.Lock()


def build_gsheets_rows():
    """Build 2D array of all RSVPs formatted for the 'Гости' Google Sheet tab."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, first_name, last_name, phone, attendance, guests_count,
               message, language, custom_answers, created_at
        FROM rsvps
        ORDER BY id ASC
    """)
    db_rows = cursor.fetchall()
    conn.close()

    rows = []
    for r in db_rows:
        rsvp_id, fn, ln, ph, att, g_count, msg, lang, ca_raw, created_at = r
        try:
            ca = json.loads(ca_raw) if ca_raw else {}
            if not isinstance(ca, dict):
                ca = {}
        except Exception:
            ca = {}

        is_attending = (att == "attending")
        status_label = "Придёт 🎉" if is_attending else "Не сможет 💔"

        def extract_group(key):
            entry = ca.get(key)
            if not isinstance(entry, dict):
                return 0, ""
            cnt = int(entry.get("count") or 0)
            val = str(entry.get("value") or "").strip()
            if cnt == 0 and val:
                cnt = 1
            # If value is just the numeric count string, leave names blank
            if val == str(cnt):
                val = ""
            return cnt, val

        children_cnt, children_names = extract_group("children_names") if is_attending else (0, "")
        family_cnt, family_names = extract_group("family_adults") if is_attending else (0, "")
        plus_cnt, plus_names = extract_group("companion_name") if is_attending else (0, "")

        extra_parts = []
        for k, v in ca.items():
            if k in ("children_names", "family_adults", "companion_name"):
                continue
            if isinstance(v, dict):
                label = v.get("label_ru") or v.get("label_he") or k
                val = str(v.get("value") or "").strip()
            else:
                label = k
                val = str(v or "").strip()
            if val:
                extra_parts.append(f"{label}: {val}")

        rows.append([
            rsvp_id,
            fn or "",
            ln or "",
            ph or "",
            status_label,
            int(g_count or 0) if is_attending else 0,
            children_cnt,
            children_names,
            family_cnt,
            family_names,
            plus_cnt,
            plus_names,
            "; ".join(extra_parts),
            msg or "",
            (lang or "ru").upper(),
            str(created_at or "")
        ])
    return rows


def sync_google_sheet(async_mode=True):
    """Push current RSVP list to Google Apps Script webhook so Google Sheet stays 1:1 in real time."""
    cfg = load_config()
    gs = cfg.get("google_sheets") or {}
    webhook_url = (gs.get("webhook_url") or "").strip()
    if not gs.get("enabled") or not webhook_url:
        return False, "Google Sheets sync is not configured"

    secret = (gs.get("secret") or "").strip()

    def _do_sync():
        with _GSHEETS_SYNC_LOCK:
            rows = build_gsheets_rows()
            payload = {
                "secret": secret,
                "rows": rows
            }
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                webhook_url,
                data=data,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp_text = resp.read().decode("utf-8", errors="replace")
                return True, len(rows), resp_text

    if async_mode:
        def _bg():
            try:
                _do_sync()
            except Exception as e:
                print(f"Google Sheets background sync error: {e}")

        threading.Thread(target=_bg, daemon=True).start()
        return True, "Sync started"

    try:
        ok, count, resp_text = _do_sync()
        return ok, {"synced_rows": count, "response": resp_text}
    except Exception as e:
        return False, str(e)


def get_stats_message():
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT attendance, guests_count FROM rsvps")
        rows = cursor.fetchall()
        conn.close()

        total_responses = len(rows)
        attending_responses = 0
        declined_responses = 0
        total_people = 0

        for att, cnt in rows:
            if att == 'attending':
                attending_responses += 1
                total_people += (cnt or 1)
            else:
                declined_responses += 1

        lines = [
            "📊 <b>Статистика гостей на данный момент:</b>",
            "━━━━━━━━━━━━━━━━━━",
            f"🎉 <b>Подтвердили (анкет):</b> {attending_responses}",
            f"👥 <b>ВСЕГО ГОСТЕЙ ПРИДЕТ:</b> <b>{total_people} чел.</b>",
            f"💔 <b>Не смогут прийти:</b> {declined_responses} чел.",
            f"📨 <b>Всего ответов получено:</b> {total_responses}",
            "━━━━━━━━━━━━━━━━━━",
            f"⏰ <i>Обновлено: {datetime.now().strftime('%d.%m.%Y %H:%M')}</i>"
        ]
        return "\n".join(lines)
    except Exception as e:
        return f"Ошибка при получении статистики: {e}"


def get_guest_list_message(attending=True):
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        status = 'attending' if attending else 'declined'
        cursor.execute("SELECT first_name, last_name, phone, guests_count, message FROM rsvps WHERE attendance = ? ORDER BY id ASC", (status,))
        rows = cursor.fetchall()
        conn.close()

        if not rows:
            if attending:
                return "📋 <b>Список гостей пока пуст.</b>\nКогда гости заполнят анкету на сайте, они появятся здесь!"
            else:
                return "💔 <b>Пока никто не отказался!</b>\nВсе приглашённые планируют присутствовать! 🎉"

        if attending:
            total_people = sum(r[3] or 1 for r in rows)
            lines = [
                f"📋 <b>Список подтверждённых гостей</b>",
                f"<i>(Анкет: {len(rows)}, Всего людей: {total_people})</i>",
                "━━━━━━━━━━━━━━━━━━"
            ]
            for idx, r in enumerate(rows, 1):
                f_name, l_name, phone, count, msg = r
                count_str = f" (+{count-1})" if count and count > 1 else ""
                lines.append(f"<b>{idx}. {f_name} {l_name}</b> — <b>{count or 1} чел.</b>{count_str}")
                lines.append(f"   📞 <code>{phone}</code>")
                if msg:
                    lines.append(f"   💌 <i>«{msg}»</i>")
                lines.append("")
        else:
            lines = [
                f"💔 <b>Гости, которые не смогут прийти ({len(rows)} чел.):</b>",
                "━━━━━━━━━━━━━━━━━━"
            ]
            for idx, r in enumerate(rows, 1):
                f_name, l_name, phone, _, msg = r
                lines.append(f"<b>{idx}. {f_name} {l_name}</b>")
                lines.append(f"   📞 <code>{phone}</code>")
                if msg:
                    lines.append(f"   💌 <i>«{msg}»</i>")
                lines.append("")

        return "\n".join(lines)
    except Exception as e:
        return f"Ошибка при получении списка: {e}"


def get_wishes_message():
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT first_name, last_name, message, created_at FROM rsvps WHERE message IS NOT NULL AND TRIM(message) != '' ORDER BY id DESC LIMIT 15")
        rows = cursor.fetchall()
        conn.close()

        if not rows:
            return "💌 <b>Пока нет поздравлений.</b>\nКак только гости напишут тёплые слова, они появятся здесь!"

        lines = [
            f"💌 <b>Тёплые слова и поздравления от гостей:</b>",
            "━━━━━━━━━━━━━━━━━━"
        ]
        for r in rows:
            f_name, l_name, msg, date = r
            lines.append(f"👤 <b>{f_name} {l_name}:</b>")
            lines.append(f"<i>«{msg}»</i>\n")

        return "\n".join(lines)
    except Exception as e:
        return f"Ошибка при получении поздравлений: {e}"


def send_telegram_reply(bot_token, chat_id, text):
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": {
            "keyboard": [
                [{"text": "📊 Сколько придет"}, {"text": "📋 Список гостей"}],
                [{"text": "💔 Кто не сможет"}, {"text": "💌 Поздравления"}]
            ],
            "resize_keyboard": True,
            "is_persistent": True
        }
    }
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as response:
            return True
    except Exception as e:
        print(f"Failed to send reply to {chat_id}: {e}")
        return False


class WeddingHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=PUBLIC_DIR, **kwargs)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def get_client_ip(self):
        peer = self.client_address[0] if self.client_address else ""
        if peer in ("127.0.0.1", "::1"):
            xff = self.headers.get("X-Forwarded-For", "")
            if xff:
                return xff.split(",")[0].strip()
        return peer

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if ".." in path or "/." in path or path.startswith("/."):
            self.send_error(404, "Not found")
            return

        if path == "/" or path == "/index.html":
            self.send_file(os.path.join(PUBLIC_DIR, "index.html"), "text/html; charset=utf-8")
            return
        elif path == "/robots.txt":
            self.send_file(os.path.join(PUBLIC_DIR, "robots.txt"), "text/plain; charset=utf-8")
            return
        elif path == ADMIN_PATH or path == ADMIN_PATH + "/":
            self.send_file(os.path.join(PUBLIC_DIR, "admin.html"), "text/html; charset=utf-8")
            return
        elif path in ("/admin", "/admin.html", "/admin/"):
            self.send_error(404, "Not found")
            return
        elif path == "/api/config":
            cfg = load_config()
            public_cfg = {
                "wedding": cfg.get("wedding", {}),
                "photos": cfg.get("photos", {}),
                "telegram_configured": bool(cfg.get("telegram", {}).get("enabled") and cfg.get("telegram", {}).get("bot_token"))
            }
            self.send_json(public_cfg)
            return
        elif path == "/api/rsvps":
            self.handle_get_rsvps()
            return
        elif path == "/api/export-csv":
            self.handle_export_csv()
            return
        elif path == "/api/setup-webhook":
            self.handle_setup_webhook()
            return
        elif path == "/api/sync-github":
            self.handle_sync_github()
            return
        elif path == "/api/backup":
            self.handle_backup()
            return
        elif path == "/app.js":
            self.send_file(os.path.join(PUBLIC_DIR, "app.js"), "application/javascript; charset=utf-8")
            return
        elif path == "/style.css":
            self.send_file(os.path.join(PUBLIC_DIR, "style.css"), "text/css; charset=utf-8")
            return

        super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self.send_error(400, "Invalid Content-Length")
            return

        max_body = 15 * 1024 * 1024 if path in ("/api/upload-photo", "/api/restore") else 65536
        if content_length < 0 or content_length > max_body:
            self.send_json({"error": "Payload too large"}, status=413)
            return

        body = self.rfile.read(content_length)

        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except Exception:
            self.send_error(400, "Invalid JSON")
            return

        if path == "/api/rsvp":
            self.handle_post_rsvp(payload)
        elif path == "/api/rsvp/check":
            self.handle_check_rsvp(payload)
        elif path == "/api/rsvp/update":
            self.handle_update_rsvp(payload)
        elif path == "/api/telegram-webhook":
            self.handle_telegram_webhook(payload)
        elif path == "/api/setup-webhook":
            self.handle_setup_webhook()
        elif path == "/api/settings":
            self.handle_save_settings(payload)
        elif path == "/api/translate":
            self.handle_translate(payload)
        elif path == "/api/upload-photo":
            self.handle_upload_photo(payload)
        elif path == "/api/test-telegram":
            self.handle_test_telegram(payload)
        elif path == "/api/gsheets/sync":
            self.handle_sync_gsheets()
        elif path == "/api/rsvps/clear":
            self.handle_clear_rsvps()
        elif path == "/api/rsvps/delete":
            self.handle_delete_rsvp(payload)
        elif path == "/api/restore":
            self.handle_restore(payload)
        else:
            self.send_error(404, "Endpoint not found")

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/rsvps/clear":
            self.handle_clear_rsvps()
        elif path == "/api/rsvps":
            query = urllib.parse.parse_qs(parsed.query)
            rsvp_id = query.get("id", [None])[0]
            self.handle_delete_rsvp({"id": rsvp_id})
        else:
            self.send_error(404, "Endpoint not found")

    def check_admin(self):
        auth_header = self.headers.get("Authorization", "")
        cfg = load_config()
        expected_pass = cfg.get("admin", {}).get("password", "wedding2027admin")
        return auth_header == f"Bearer {expected_pass}"

    def handle_check_rsvp(self, payload):
        if is_rate_limited(self.get_client_ip(), "rsvp_check", limit=30, window_sec=600):
            self.send_json({"error": "Too many requests"}, status=429)
            return

        first_name = str(payload.get("first_name", "") or "").strip()[:80]
        last_name = str(payload.get("last_name", "") or "").strip()[:80]
        phone = str(payload.get("phone", "") or "").strip()[:30]

        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            reason, existing = find_duplicate_rsvp(cursor, first_name=first_name, last_name=last_name, phone=phone)
            conn.close()
        except Exception as e:
            self.send_json({"error": f"Database error: {str(e)}"}, status=500)
            return

        if reason and existing:
            self.send_json({
                "registered": True,
                "reason": reason,
                "existing": serialize_existing_rsvp(existing),
            })
        else:
            self.send_json({"registered": False})

    def handle_update_rsvp(self, payload):
        if is_rate_limited(self.get_client_ip(), "rsvp_write", limit=10, window_sec=600):
            self.send_json({"error": "Too many requests, please wait"}, status=429)
            return

        is_bot, err_msg, cleaned = validate_rsvp_payload(payload)
        if is_bot:
            self.send_json({"success": True, "id": 0, "message": "RSVP updated successfully"})
            return
        if err_msg:
            self.send_json({"error": err_msg}, status=400)
            return

        rsvp_id = payload.get("rsvp_id")
        first_name = cleaned["first_name"]
        last_name = cleaned["last_name"]
        phone = cleaned["phone"]
        attendance = cleaned["attendance"]
        guests_count = cleaned["guests_count"]
        message = cleaned["message"]
        language = cleaned["language"]
        custom_answers = cleaned["custom_answers"]
        custom_answers_json = json.dumps(custom_answers, ensure_ascii=False)

        phone_norm = normalize_phone(phone)
        full_name_norm = build_full_name_key(first_name, last_name)

        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()

            target_row = None
            if rsvp_id is not None:
                cursor.execute(
                    "SELECT id, guests_count FROM rsvps WHERE id = ? LIMIT 1",
                    (int(rsvp_id),)
                )
                target_row = cursor.fetchone()

            if not target_row:
                _, dup_row = find_duplicate_rsvp(
                    cursor, first_name=first_name, last_name=last_name, phone=phone
                )
                if dup_row:
                    target_row = (dup_row[0], dup_row[5])

            if not target_row:
                conn.close()
                self.send_json({"error": "Existing RSVP not found"}, status=404)
                return

            target_id, prev_guests_count = target_row

            conflict_reason, conflict_row = find_duplicate_rsvp(
                cursor, first_name=first_name, last_name=last_name, phone=phone, exclude_id=target_id
            )
            if conflict_reason and conflict_row:
                conn.close()
                self.send_json({
                    "error": "already_registered",
                    "reason": conflict_reason,
                    "existing": serialize_existing_rsvp(conflict_row),
                }, status=409)
                return

            err_status, err_body = validate_adult_names_and_duplicates(
                cursor, first_name, last_name, attendance, custom_answers, exclude_id=target_id
            )
            if err_status:
                conn.close()
                self.send_json(err_body, status=err_status)
                return

            cursor.execute("""
                UPDATE rsvps
                SET first_name = ?, last_name = ?, phone = ?, attendance = ?, guests_count = ?,
                    message = ?, language = ?, custom_answers = ?, phone_normalized = ?, full_name_normalized = ?
                WHERE id = ?
            """, (
                first_name, last_name, phone, attendance, guests_count,
                message, language, custom_answers_json, phone_norm, full_name_norm, target_id
            ))
            conn.commit()
            conn.close()
        except Exception as e:
            self.send_json({"error": f"Database error: {str(e)}"}, status=500)
            return

        rsvp_data = {
            "id": target_id,
            "first_name": first_name,
            "last_name": last_name,
            "phone": phone,
            "attendance": attendance,
            "guests_count": guests_count,
            "message": message,
            "language": language,
            "custom_answers": custom_answers
        }

        telegram_sent = send_telegram_notification(
            rsvp_data, is_update=True, prev_guests_count=prev_guests_count
        )
        sync_google_sheet(async_mode=True)

        self.send_json({
            "success": True,
            "updated": True,
            "id": target_id,
            "telegram_sent": telegram_sent,
            "rsvp": rsvp_data,
            "message": "RSVP updated successfully"
        })

    def handle_post_rsvp(self, payload):
        if is_rate_limited(self.get_client_ip(), "rsvp_write", limit=10, window_sec=600):
            self.send_json({"error": "Too many requests, please wait"}, status=429)
            return

        is_bot, err_msg, cleaned = validate_rsvp_payload(payload)
        if is_bot:
            self.send_json({"success": True, "id": 0, "telegram_sent": False, "message": "RSVP recorded successfully"})
            return
        if err_msg:
            self.send_json({"error": err_msg}, status=400)
            return

        first_name = cleaned["first_name"]
        last_name = cleaned["last_name"]
        phone = cleaned["phone"]
        attendance = cleaned["attendance"]
        guests_count = cleaned["guests_count"]
        message = cleaned["message"]
        language = cleaned["language"]
        custom_answers = cleaned["custom_answers"]
        custom_answers_json = json.dumps(custom_answers, ensure_ascii=False)

        phone_norm = normalize_phone(phone)
        full_name_norm = build_full_name_key(first_name, last_name)

        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            dup_reason, existing = find_duplicate_rsvp(
                cursor, first_name=first_name, last_name=last_name, phone=phone
            )
            if dup_reason and existing:
                conn.close()
                self.send_json({
                    "error": "already_registered",
                    "reason": dup_reason,
                    "existing": serialize_existing_rsvp(existing),
                }, status=409)
                return

            err_status, err_body = validate_adult_names_and_duplicates(
                cursor, first_name, last_name, attendance, custom_answers
            )
            if err_status:
                conn.close()
                self.send_json(err_body, status=err_status)
                return

            cursor.execute("""
                INSERT INTO rsvps (first_name, last_name, phone, attendance, guests_count, message, language, custom_answers, phone_normalized, full_name_normalized)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (first_name, last_name, phone, attendance, guests_count, message, language, custom_answers_json, phone_norm, full_name_norm))
            conn.commit()
            rsvp_id = cursor.lastrowid
            conn.close()
        except Exception as e:
            self.send_json({"error": f"Database error: {str(e)}"}, status=500)
            return

        rsvp_data = {
            "id": rsvp_id,
            "first_name": first_name,
            "last_name": last_name,
            "phone": phone,
            "attendance": attendance,
            "guests_count": guests_count,
            "message": message,
            "language": language,
            "custom_answers": custom_answers
        }

        telegram_sent = send_telegram_notification(rsvp_data)
        sync_google_sheet(async_mode=True)

        self.send_json({
            "success": True,
            "id": rsvp_id,
            "telegram_sent": telegram_sent,
            "message": "RSVP recorded successfully"
        })

    def handle_get_rsvps(self):
        if not self.check_admin():
            self.send_json({"error": "Unauthorized"}, status=401)
            return

        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT id, first_name, last_name, phone, attendance, guests_count, message, language, created_at, custom_answers FROM rsvps ORDER BY id DESC")
        rows = cursor.fetchall()
        conn.close()

        items = []
        attending_count = 0
        declined_count = 0
        total_people = 0

        for r in rows:
            is_attending = (r[4] == "attending")
            if is_attending:
                attending_count += 1
                total_people += (r[5] or 1)
            else:
                declined_count += 1

            try:
                ca = json.loads(r[9]) if r[9] else {}
            except Exception:
                ca = {}

            items.append({
                "id": r[0],
                "first_name": r[1],
                "last_name": r[2],
                "phone": r[3],
                "attendance": r[4],
                "guests_count": r[5],
                "message": r[6],
                "language": r[7],
                "created_at": r[8],
                "custom_answers": ca
            })

        cfg = load_config()
        self.send_json({
            "stats": {
                "total_responses": len(rows),
                "attending_responses": attending_count,
                "declined_responses": declined_count,
                "total_people_attending": total_people
            },
            "rsvps": items,
            "config": {
                "wedding": cfg.get("wedding", {}),
                "photos": cfg.get("photos", {}),
                "telegram": {
                    "enabled": cfg.get("telegram", {}).get("enabled", False),
                    "bot_token": "***" if cfg.get("telegram", {}).get("bot_token") else "",
                    "chat_id": cfg.get("telegram", {}).get("chat_id", "")
                }
            }
        })

    def handle_clear_rsvps(self):
        if not self.check_admin():
            self.send_json({"error": "Unauthorized"}, status=401)
            return
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("DELETE FROM rsvps;")
        cursor.execute("DELETE FROM sqlite_sequence WHERE name='rsvps';")
        conn.commit()
        conn.close()
        sync_google_sheet(async_mode=True)
        self.send_json({"success": True, "message": "All RSVPs cleared"})

    def handle_delete_rsvp(self, payload):
        if not self.check_admin():
            self.send_json({"error": "Unauthorized"}, status=401)
            return
        rsvp_id = payload.get("id")
        if not rsvp_id:
            self.send_json({"error": "Missing id"}, status=400)
            return
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("DELETE FROM rsvps WHERE id = ?;", (rsvp_id,))
        conn.commit()
        conn.close()
        sync_google_sheet(async_mode=True)
        self.send_json({"success": True, "message": "RSVP deleted"})

    def handle_upload_photo(self, payload):
        if not self.check_admin():
            self.send_json({"error": "Unauthorized"}, status=401)
            return

        image_data = payload.get("image", "")
        file_name = payload.get("filename", "")

        if not image_data:
            self.send_json({"error": "No image data provided"}, status=400)
            return

        # Expect base64 data url e.g. "data:image/jpeg;base64,..."
        try:
            if "," in image_data:
                header, encoded = image_data.split(",", 1)
            else:
                encoded = image_data

            ext = ".jpg"
            if "png" in header:
                ext = ".png"
            elif "webp" in header:
                ext = ".webp"

            timestamp = int(time.time() * 1000)
            out_filename = f"photo_{timestamp}{ext}"
            out_path = os.path.join(UPLOADS_DIR, out_filename)

            with open(out_path, "wb") as f:
                f.write(base64.b64decode(encoded))

            photo_url = f"/uploads/{out_filename}"
            self.send_json({"success": True, "url": photo_url})
        except Exception as e:
            self.send_json({"error": f"Failed to save image: {e}"}, status=500)

    def handle_export_csv(self):
        auth_query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("key", [""])[0]
        cfg = load_config()
        expected_pass = cfg.get("admin", {}).get("password", "wedding2027admin")

        if auth_query != expected_pass:
            self.send_error(401, "Unauthorized")
            return

        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT id, first_name, last_name, phone, attendance, guests_count, message, language, created_at, custom_answers FROM rsvps ORDER BY id ASC")
        rows = cursor.fetchall()
        conn.close()

        import csv
        import io
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["ID", "Имя", "Фамилия", "Телефон", "Присутствие", "Кол-во гостей", "Поздравление", "Доп. пункты", "Язык", "Дата регистрации"])

        for r in rows:
            ca_str = ""
            try:
                ca = json.loads(r[9]) if r[9] else {}
                if isinstance(ca, dict) and ca:
                    parts = []
                    for k, v in ca.items():
                        if isinstance(v, dict):
                            parts.append(f"{v.get('label_ru') or k}: {v.get('value', '')}")
                        else:
                            parts.append(f"{k}: {v}")
                    ca_str = "; ".join(parts)
            except Exception:
                ca_str = ""
            writer.writerow([r[0], r[1], r[2], r[3], "Придет" if r[4] == "attending" else "Не придет", r[5], r[6], ca_str, r[7], r[8]])

        csv_data = output.getvalue().encode("utf-8-sig")

        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", 'attachment; filename="wedding_guests_nazar_sofia.csv"')
        self.send_header("Content-Length", str(len(csv_data)))
        self.end_headers()
        self.wfile.write(csv_data)

    def handle_translate(self, payload):
        if not self.check_admin():
            self.send_json({"error": "Unauthorized"}, status=401)
            return

        texts = payload.get("texts")
        if isinstance(texts, list):
            results = []
            for item in texts[:100]:
                if isinstance(item, str) and item.strip():
                    tr = translate_ru_to_he(item)
                    results.append(tr if tr is not None else "")
                else:
                    results.append("")
            self.send_json({"success": True, "translations": results})
            return

        text = payload.get("text", "")
        tr = translate_ru_to_he(text) if isinstance(text, str) and text.strip() else ""
        self.send_json({"success": True, "translation": tr if tr is not None else ""})

    def handle_save_settings(self, payload):
        if not self.check_admin():
            self.send_json({"error": "Unauthorized"}, status=401)
            return

        old_cfg = load_config()
        cfg = json.loads(json.dumps(old_cfg, ensure_ascii=False))

        if "wedding" in payload:
            cfg["wedding"].update(payload["wedding"])
        if "photos" in payload:
            cfg["photos"].update(payload["photos"])
        if "telegram" in payload:
            cfg["telegram"].update(payload["telegram"])
        if "google_sheets" in payload:
            if "google_sheets" not in cfg or not isinstance(cfg["google_sheets"], dict):
                cfg["google_sheets"] = {}
            cfg["google_sheets"].update(payload["google_sheets"])

        translated_count = auto_translate_config_ru_to_he(old_cfg, cfg)
        save_config(cfg)
        self.send_json({
            "success": True,
            "message": "Settings saved successfully",
            "translated_count": translated_count,
            "config": cfg
        })

    def handle_backup(self):
        if not self.check_admin():
            self.send_json({"error": "Unauthorized"}, status=401)
            return

        cfg = load_config()
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT id, first_name, last_name, phone, attendance, guests_count, message, language, created_at, custom_answers FROM rsvps ORDER BY id ASC")
        rows = cursor.fetchall()
        conn.close()

        rsvps = [
            {
                "id": r[0],
                "first_name": r[1],
                "last_name": r[2],
                "phone": r[3],
                "attendance": r[4],
                "guests_count": r[5],
                "message": r[6],
                "language": r[7],
                "created_at": r[8],
                "custom_answers": json.loads(r[9]) if r[9] else {}
            }
            for r in rows
        ]

        uploads = {}
        if os.path.exists(UPLOADS_DIR):
            for fname in os.listdir(UPLOADS_DIR):
                fpath = os.path.join(UPLOADS_DIR, fname)
                if os.path.isfile(fpath):
                    try:
                        with open(fpath, "rb") as f:
                            uploads[fname] = base64.b64encode(f.read()).decode("ascii")
                    except Exception as e:
                        print(f"Backup read upload error ({fname}): {e}")

        self.send_json({
            "exported_at": datetime.now().isoformat(),
            "wedding": cfg.get("wedding", {}),
            "photos": cfg.get("photos", {}),
            "rsvps": rsvps,
            "uploads": uploads
        })

    def handle_restore(self, payload):
        if not self.check_admin():
            self.send_json({"error": "Unauthorized"}, status=401)
            return

        cfg = load_config()
        if "wedding" in payload and isinstance(payload["wedding"], dict):
            cfg["wedding"].update(payload["wedding"])
        if "photos" in payload and isinstance(payload["photos"], dict):
            cfg["photos"].update(payload["photos"])
        save_config(cfg)

        uploads = payload.get("uploads", {})
        if isinstance(uploads, dict):
            os.makedirs(UPLOADS_DIR, exist_ok=True)
            for fname, b64 in uploads.items():
                safe_name = os.path.basename(fname)
                if not safe_name:
                    continue
                try:
                    with open(os.path.join(UPLOADS_DIR, safe_name), "wb") as f:
                        f.write(base64.b64decode(b64))
                except Exception as e:
                    print(f"Restore upload error ({safe_name}): {e}")

        rsvps = payload.get("rsvps", [])
        if isinstance(rsvps, list) and (rsvps or payload.get("replace_rsvps")):
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            if payload.get("replace_rsvps"):
                cursor.execute("DELETE FROM rsvps;")
            for r in rsvps:
                cursor.execute(
                    "SELECT id FROM rsvps WHERE first_name = ? AND last_name = ? AND phone = ?",
                    (r.get("first_name", ""), r.get("last_name", ""), r.get("phone", ""))
                )
                if not cursor.fetchone():
                    fn = r.get("first_name", "")
                    ln = r.get("last_name", "")
                    ph = r.get("phone", "")
                    cursor.execute("""
                        INSERT INTO rsvps (first_name, last_name, phone, attendance, guests_count, message, language, custom_answers, phone_normalized, full_name_normalized, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        fn,
                        ln,
                        ph,
                        r.get("attendance", "attending"),
                        int(r.get("guests_count", 1)),
                        r.get("message", ""),
                        r.get("language", "ru"),
                        json.dumps(r.get("custom_answers") or {}, ensure_ascii=False),
                        normalize_phone(ph),
                        build_full_name_key(fn, ln),
                        r.get("created_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    ))
            conn.commit()
            conn.close()

        sync_google_sheet(async_mode=True)
        self.send_json({"success": True, "message": "Backup restored successfully"})

    def handle_sync_gsheets(self):
        if not self.check_admin():
            self.send_json({"error": "Unauthorized"}, status=401)
            return
        ok, info = sync_google_sheet(async_mode=False)
        if ok:
            self.send_json({"success": True, **info})
        else:
            self.send_json({"success": False, "error": str(info)}, status=400)

    def handle_test_telegram(self, payload):
        if not self.check_admin():
            self.send_json({"error": "Unauthorized"}, status=401)
            return

        test_data = {
            "first_name": "Тестовый",
            "last_name": "Гость",
            "phone": "+972 50-123-4567",
            "attendance": "attending",
            "guests_count": 2,
            "message": "Тестовое поздравление! Бот настроен и работает отлично! 🎉🥂"
        }
        success = send_telegram_notification(test_data)
        self.send_json({"success": success})

    def handle_telegram_webhook(self, payload):
        msg = payload.get("message") or payload.get("edited_message")
        if not msg:
            self.send_json({"ok": True})
            return

        chat = msg.get("chat", {})
        chat_id = str(chat.get("id", ""))
        text = (msg.get("text") or "").strip().lower()

        cfg = load_config()
        tg = cfg.get("telegram", {})
        bot_token = tg.get("bot_token")
        raw_allowed = tg.get("chat_id", "")

        if isinstance(raw_allowed, list):
            allowed_ids = [str(x).strip() for x in raw_allowed]
        else:
            allowed_ids = [x.strip() for x in str(raw_allowed).replace(",", " ").split() if x.strip()]

        if not bot_token:
            self.send_json({"ok": True})
            return

        # Security check: only Nazar and Sofia
        if chat_id not in allowed_ids:
            send_telegram_reply(bot_token, chat_id, "🔒 Этот бот приватный и предназначен только для жениха и невесты (Назара и Софии).")
            self.send_json({"ok": True})
            return

        # Commands handling
        if text in ["/start", "/help", "старт", "меню", "привет", "главная"]:
            greeting = (
                "💍 <b>Приветствуем, молодожёны!</b>\n\n"
                "Я ваш свадебный бот-ассистент.\n"
                "Вы можете просто нажимать кнопки внизу экрана или писать мне обычные вопросы:\n\n"
                "• <b>«Сколько придет»</b> — покажет точный подсчет людей\n"
                "• <b>«Список гостей»</b> — пришлет полный список подтвердивших с телефонами\n"
                "• <b>«Кто не сможет»</b> — покажет тех, кто отклонил\n"
                "• <b>«Поздравления»</b> — покажет все тёплые пожелания от гостей"
            )
            send_telegram_reply(bot_token, chat_id, greeting)
        elif any(k in text for k in ["сколько", "статистик", "стата", "сколько людей", "/stats", "📊 сколько придет"]):
            reply_text = get_stats_message()
            send_telegram_reply(bot_token, chat_id, reply_text)
        elif any(k in text for k in ["список", "кто придет", "/list", "гости", "📋 список гостей"]):
            reply_text = get_guest_list_message(attending=True)
            send_telegram_reply(bot_token, chat_id, reply_text)
        elif any(k in text for k in ["отказал", "не сможет", "не придет", "/declined", "💔 кто не сможет"]):
            reply_text = get_guest_list_message(attending=False)
            send_telegram_reply(bot_token, chat_id, reply_text)
        elif any(k in text for k in ["поздравлен", "пожелан", "слова", "💌 поздравления", "/wishes"]):
            reply_text = get_wishes_message()
            send_telegram_reply(bot_token, chat_id, reply_text)
        else:
            default_reply = (
                "Я вас понял, но лучше нажмите одну из кнопок внизу меню 👇\n"
                "или напишите <b>«Сколько придет»</b> или <b>«Список гостей»</b>!"
            )
            send_telegram_reply(bot_token, chat_id, default_reply)

        self.send_json({"ok": True})

    def handle_setup_webhook(self):
        if not self.check_admin():
            self.send_json({"error": "Unauthorized"}, status=401)
            return

        cfg = load_config()
        tg = cfg.get("telegram", {})
        bot_token = tg.get("bot_token")
        if not bot_token:
            self.send_json({"error": "No bot token configured"}, status=400)
            return

        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "nazar-sofia.tail0653f8.ts.net"
        host = host.split(",")[0].strip()
        webhook_url = f"https://{host}/api/telegram-webhook"
        set_url = f"https://api.telegram.org/bot{bot_token}/setWebhook?url={urllib.parse.quote(webhook_url)}"
        try:
            req = urllib.request.Request(set_url)
            with urllib.request.urlopen(req, timeout=5) as response:
                res_body = json.loads(response.read().decode())
                
                # Send greeting with buttons to Nazar and Sofia
                raw_allowed = tg.get("chat_id", "")
                if isinstance(raw_allowed, list):
                    chat_ids = [str(x).strip() for x in raw_allowed]
                else:
                    chat_ids = [x.strip() for x in str(raw_allowed).replace(",", " ").split() if x.strip()]
                for cid in chat_ids:
                    send_telegram_reply(bot_token, cid, "⚡ <b>Команды и кнопки активированы!</b>\nТеперь внизу экрана у вас есть кнопки для подсчёта гостей.")

                self.send_json({"success": True, "telegram_response": res_body})
        except Exception as e:
            self.send_json({"error": str(e)}, status=500)

    def handle_sync_github(self):
        if not self.check_admin():
            self.send_json({"error": "Unauthorized"}, status=401)
            return

        files_to_sync = ["public/index.html", "public/app.js", "public/style.css", "public/admin.html"]
        synced = []
        for rel_path in files_to_sync:
            raw_url = f"https://raw.githubusercontent.com/yt82bftgmk-blip/wedding-invitation/main/{rel_path}?t={int(time.time())}"
            try:
                req = urllib.request.Request(raw_url, headers={"Cache-Control": "no-cache"})
                with urllib.request.urlopen(req, timeout=10) as res:
                    data = res.read()
                    dest = os.path.join(BASE_DIR, rel_path)
                    with open(dest, "wb") as f:
                        f.write(data)
                    synced.append(rel_path)
            except Exception as e:
                print(f"Sync error for {rel_path}: {e}")
        self.send_json({"success": True, "synced": synced})

    def send_file(self, filepath, content_type):
        try:
            with open(filepath, "rb") as f:
                content = f.read()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        except FileNotFoundError:
            self.send_error(404, "File not found")

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def auto_setup_webhook():
    time.sleep(3)
    cfg = load_config()
    tg = cfg.get("telegram", {})
    bot_token = tg.get("bot_token")
    if not bot_token:
        return
    webhook_url = "https://nazar-sofia.tail0653f8.ts.net/api/telegram-webhook"
    set_url = f"https://api.telegram.org/bot{bot_token}/setWebhook?url={urllib.parse.quote(webhook_url)}"
    try:
        req = urllib.request.Request(set_url)
        with urllib.request.urlopen(req, timeout=5) as res:
            print("Webhook registered on startup:", res.read().decode())
    except Exception as e:
        print("Auto webhook setup error:", e)


def run_server():
    init_db()
    threading.Thread(target=auto_setup_webhook, daemon=True).start()
    server_address = (HOST, PORT)
    httpd = ThreadingHTTPServer(server_address, WeddingHandler)
    print(f"==================================================")
    print(f"💍 Свадебное приложение Назара и Софии запущено!")
    print(f"🌐 Сайт приглашения:    http://localhost:{PORT}")
    print(f"👑 Панель владельца:    http://localhost:{PORT}/admin")
    print(f"==================================================")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nСервер остановлен.")
        httpd.server_close()


if __name__ == "__main__":
    run_server()
