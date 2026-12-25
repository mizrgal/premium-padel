#!/usr/bin/env python3
"""Premium Padel - רישום ותפעול טורנירי פאדל"""

import difflib
import functools
import json
import os
import random
import re
import ssl
import string
import time
import urllib.error
import urllib.request
from urllib.parse import quote, unquote
from datetime import datetime, timedelta, timezone

from flask import (Flask, flash, jsonify, redirect, render_template, request,
                    session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import tournament_engine as engine

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")
# trust Render's reverse proxy for scheme/host so url_for(_external=True) yields https://
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
# keep users logged in for 90 days - a home-screen app on iPhone forgets a
# browser-session cookie every time it is closed, which forced a re-login each launch
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=90)
app.config["MAX_CONTENT_LENGTH"] = 85 * 1024 * 1024  # request cap - big enough for אופיר videos
# (avatars/pair photos still self-limit to AVATAR_MAX_BYTES well under this)

APP_VERSION = "1.29.1"  # bump on every change so it's visible which deploy is live
app.jinja_env.globals["APP_VERSION"] = APP_VERSION


@app.before_request
def _persistent_session():
    session.permanent = True  # see PERMANENT_SESSION_LIFETIME above

SUPABASE_URL   = os.environ.get("SUPABASE_URL", "")
SERVICE_KEY    = os.environ.get("SUPABASE_SERVICE_KEY", "")
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL   = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")
# non-admin users who may still re-draw a tournament's groups (before it starts)
REDRAW_USERNAMES = {"חנן ממן"}
# non-admin users who may also enter/edit match scores
SCORE_EDITOR_USERNAMES = {"טבקמן", "איתי שדה", "חן טל", "עידן כץ"}

AVATAR_BUCKET = "avatars"
AVATAR_MAX_BYTES = 3 * 1024 * 1024
AVATAR_EXT_BY_MIME = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}

PLAY_SIDE_LABELS = {"right": "ימין", "left": "שמאל", "both": "כל צד"}
app.jinja_env.globals["PLAY_SIDE_LABELS"] = PLAY_SIDE_LABELS

STAGE_LABELS = {
    "group": "שלב הבתים",
    "quarterfinal": "רבע גמר",
    "semifinal": "חצי גמר",
    "final": "גמר",
}
app.jinja_env.globals["STAGE_LABELS"] = STAGE_LABELS
# chronological order of stages within a tournament (group tiebreaks are played after the
# group games and before the knockouts)
STAGE_SORT_ORDER = {"group": 0, "tiebreak": 0.5, "quarterfinal": 1, "semifinal": 2, "final": 3}

STATUS_LABELS = {
    "open": "פתוח להרשמה",
    "full": "הגרלה בוצעה",
    "in_progress": "בעיצומו",
    "completed": "הסתיים",
}
app.jinja_env.globals["STATUS_LABELS"] = STATUS_LABELS

# one-off group "superlatives" survey, not tied to any tournament - see fun_survey()
FUN_SURVEY_QUESTIONS = [
    ("best_player", "מי שחקן הפאדל הכי טוב בקבוצה?"),
    ("best_right", "מי שחקן ימין הכי טוב?"),
    ("best_left", "מי שחקן שמאל הכי טוב?"),
    ("fun_to_beat", "את מי הכי כיף לנצח?"),
    ("bad_loser", "מי לא יודע להפסיד?"),
    ("talks_big", "מי מדבר ברמה 5 אבל שחקן רמה 3?"),
    ("paris_partner", "את מי היית לוקח איתך לטורניר בפריז?"),
]

# one-off "who will win" poll for the external HEAD Padel Golf Caesarea tournament
# (29.10.2026) - fixed group/candidate lists from the tournament flyer, not tied to any
# padel_tournaments row since it's an outside event. Each voter picks a group winner per
# group (A-D), then an overall winner constrained to one of those 4 picks.
KING_CROSS_TITLE = "מלך הקרוס"
KING_CROSS_GROUPS = [
    ("A", ["יוחאי", "אופיר", "אלי אסולין", "אופק"]),
    ("B", ["רביב", "עידן כץ", "צחובר", "עידן ניסים"]),
    ("C", ["בר", "ירדן", "דניאל", "רום"]),
    ("D", ["רן סוויסה", "אלי", "יגל", "אמרי"]),
]

# one-off "Americano" mixer: 20 players, 5 courts, 10 rounds, partners rotate every round
# so each left-side player plays exactly once with each right-side player. The live
# schedule lives in padel_americano_meta (jsonb) so an admin can re-draw it from the page
# without a deploy; AMERICANO_SCHEDULE_DEFAULT below is only the seed used the first time
# (before any row exists) and after a fresh migration. Results live in
# padel_americano_results, open to anyone (no login) - see get_americano_schedule().
AMERICANO_TITLE = "Eli's Birthday Padel Mixer"
AMERICANO_DATE_LABEL = "חמישי 05.11 · 08:45"
AMERICANO_LEFT = ["דניאל אליעזר", "אור רוח", "אלי לוי", "רן סוויסה", "רום", "גל מזרחי", "חנן ממן", "עדי לחיאני", "גויצ׳ו", "אשלי"]
# manual tiebreak for the Americano leaderboard: players tied on wins are ordered by their
# position here (listed names first, in this order), then alphabetically
AMERICANO_TIEBREAK = ["עידן כץ", "טבקמן"]


def americano_tiebreak_rank(name):
    return AMERICANO_TIEBREAK.index(name) if name in AMERICANO_TIEBREAK else len(AMERICANO_TIEBREAK)


# one-off hype/info page for אופיר עמרם's enlistment-tribute tournament - static content, no
# DB row (the real sign-up tournament, once open, will be a normal padel_tournaments row
# created the usual way). ISO datetime carries the +02:00 Israel-standard-time offset since
# early December is after DST ends, so the countdown lands on the right moment everywhere.
OFIR_TOURNAMENT_TITLE = "טורניר פאדל לכבוד הגיוס של אופיר עמרם"
OFIR_TOURNAMENT_DATE_LABEL = "חמישי 03.12.2026"
OFIR_TOURNAMENT_TIME_LABEL = "19:00"
OFIR_TOURNAMENT_DATETIME_ISO = "2026-12-03T19:00:00+02:00"
OFIR_TOURNAMENT_LOCATION = "פאדל גולף קיסריה"
OFIR_TOURNAMENT_LEVEL = "רמה 4"
OFIR_TOURNAMENT_PAIRS = 20
OFIR_TOURNAMENT_PRIZES = [
    {"rank": "מקום ראשון", "icon": "🏆", "name": "גביע + זוג מחבטים", "css": "gold"},
    {"rank": "מקום שני", "icon": "🥈", "name": "פרס בחסות HEAD", "css": "silver"},
    {"rank": "מקום שלישי", "icon": "🥉", "name": "פרס שווה במיוחד", "css": "bronze"},
]
OFIR_TOURNAMENT_PERKS = [
    {"icon": "💆", "title": "עמדת מסאז'", "desc": "שחרור והתאוששות במהלך הטורניר"},
    {"icon": "📡", "title": "עמדת סנסור למחבט", "desc": "ניתוח ביצועים וסטטיסטיקות משחק"},
    {"icon": "⌚", "title": "עמדת צמידים דיגיטלים", "desc": "רישום, מעקב הוצאות ודיווח בזמן אמת"},
    {"icon": "🍽️", "title": "כיבוד ושתייה", "desc": "כיבוד עשיר ושתייה קלה"},
    {"icon": "🎵", "title": "מוזיקה ואווירה", "desc": "מוזיקה ואווירה טובה"},
]
OFIR_TOURNAMENT_GROUPS = 5  # 20 pairs / 5 houses = 4 pairs each


def list_ofir_pairs():
    return db_get("/rest/v1/padel_ofir_pairs?select=*&order=created_at.asc")


# Built-in photos for players who have none uploaded, matched on the first word of the
# player's name. An uploaded photo (📷 button) always wins over these.
OFIR_STATIC_PLAYER_PHOTOS = {
    "מור": "ofir-player-mor.jpg",
    "בר": "ofir-player-bar.jpg",
    "mor": "ofir-player-mor.jpg",
    "bar": "ofir-player-bar.jpg",
}


def ofir_static_player_photo(name):
    first = (name or "").strip().split(" ")[0].lower() if name else ""
    filename = OFIR_STATIC_PLAYER_PHOTOS.get(first)
    return url_for("static", filename=filename) if filename else None


def _ofir_pair_display_name(player1_name, player2_name):
    return player1_name if not player2_name else f"{player1_name} / {player2_name}"


def add_ofir_pair(player1_name, player2_name=None):
    return db_insert("padel_ofir_pairs", {
        "name": _ofir_pair_display_name(player1_name, player2_name),
        "player1_name": player1_name,
        "player2_name": player2_name,
    })


def update_ofir_pair_names(pid, player1_name, player2_name=None):
    db_patch("padel_ofir_pairs", f"id=eq.{pid}", {
        "name": _ofir_pair_display_name(player1_name, player2_name),
        "player1_name": player1_name,
        "player2_name": player2_name,
    })


def set_ofir_pair_photo(pid, player_num, photo_url):
    column = "player1_photo_url" if player_num == 1 else "player2_photo_url"
    db_patch("padel_ofir_pairs", f"id=eq.{pid}", {column: photo_url})


def delete_ofir_pair(pid):
    _supa("DELETE", f"/rest/v1/padel_ofir_pairs?id=eq.{pid}")


def assign_ofir_pair(pid, group_number):
    db_patch("padel_ofir_pairs", f"id=eq.{pid}", {"group_number": group_number})


def list_ofir_videos():
    return db_get("/rest/v1/padel_ofir_videos?select=*&order=created_at.asc")


def add_ofir_video(video_url):
    return db_insert("padel_ofir_videos", {"video_url": video_url})


def delete_ofir_video(vid):
    _supa("DELETE", f"/rest/v1/padel_ofir_videos?id=eq.{vid}")


def get_ofir_winner_state():
    rows = db_get("/rest/v1/padel_ofir_winner_meta?id=eq.1&select=*")
    return rows[0] if rows else {"id": 1, "revealed": False}


def close_ofir_winner_vote():
    db_patch("padel_ofir_winner_meta", "id=eq.1", {"revealed": True})


def list_ofir_winner_votes():
    return db_get("/rest/v1/padel_ofir_winner_votes?select=*")


def get_ofir_winner_vote_by_name(voter_name):
    normalized = voter_name.strip().lower()
    for v in list_ofir_winner_votes():
        if v["voter_name"].strip().lower() == normalized:
            return v
    return None


def cast_ofir_winner_vote(voter_name, pair_id, existing_vote_id=None):
    if existing_vote_id:
        db_patch("padel_ofir_winner_votes", f"id=eq.{existing_vote_id}", {"pair_id": pair_id})
    else:
        db_insert("padel_ofir_winner_votes", {"voter_name": voter_name, "pair_id": pair_id})


def build_ofir_winner_tally(votes, pairs_by_id):
    """({pair_id: count}, total_votes, leaders) - leaders is every pair tied for the most
    votes (usually one, a list means a tie), same shape as vote_leaders()."""
    counts = {}
    for v in votes:
        counts[v["pair_id"]] = counts.get(v["pair_id"], 0) + 1
    total = len(votes)
    leaders = []
    if counts:
        top = max(counts.values())
        leaders = [
            {"pair": pairs_by_id[pid], "count": top, "pct": int(top / total * 100) if total else 0}
            for pid, c in counts.items() if c == top and pid in pairs_by_id
        ]
    return counts, total, leaders


def build_ofir_winner_breakdown(votes, pairs_by_id):
    """[(pair, [voter_name, ...]), ...] for pairs that got at least one vote, most-voted
    first - the revealed/closed-vote results view, same shape as king_cross's pick_breakdown."""
    by_pair = {}
    for v in votes:
        pid = v["pair_id"]
        if pid in pairs_by_id:
            by_pair.setdefault(pid, []).append(v["voter_name"])
    rows = [(pairs_by_id[pid], voters) for pid, voters in by_pair.items()]
    rows.sort(key=lambda row: -len(row[1]))
    return rows


AMERICANO_RIGHT = ["אמרי", "עידן כץ", "רביב", "טבקמן", "ניקו", "אופיר עמרם", "יובל צחובר", "יוחאי זיו", "יובל דיאז", "משה וזאן"]
AMERICANO_SCHEDULE_DEFAULT = [
    {"round": 1, "matches": [{"court": 1, "a": ["חנן ממן", "עידן כץ"], "b": ["אור רוח", "יוחאי זיו"]}, {"court": 2, "a": ["גויצ׳ו", "טבקמן"], "b": ["אלי לוי", "אופיר עמרם"]}, {"court": 3, "a": ["גל מזרחי", "משה וזאן"], "b": ["רן סוויסה", "אמרי"]}, {"court": 4, "a": ["דניאל אליעזר", "יובל צחובר"], "b": ["אשלי", "יובל דיאז"]}, {"court": 5, "a": ["עדי לחיאני", "ניקו"], "b": ["רום", "רביב"]}]},
    {"round": 2, "matches": [{"court": 1, "a": ["אשלי", "ניקו"], "b": ["רן סוויסה", "עידן כץ"]}, {"court": 2, "a": ["גל מזרחי", "אמרי"], "b": ["אור רוח", "טבקמן"]}, {"court": 3, "a": ["רום", "יוחאי זיו"], "b": ["גויצ׳ו", "משה וזאן"]}, {"court": 4, "a": ["אלי לוי", "רביב"], "b": ["עדי לחיאני", "יובל צחובר"]}, {"court": 5, "a": ["חנן ממן", "יובל דיאז"], "b": ["דניאל אליעזר", "אופיר עמרם"]}]},
    {"round": 3, "matches": [{"court": 1, "a": ["גל מזרחי", "עידן כץ"], "b": ["רום", "טבקמן"]}, {"court": 2, "a": ["עדי לחיאני", "אופיר עמרם"], "b": ["אשלי", "יובל צחובר"]}, {"court": 3, "a": ["רן סוויסה", "יובל דיאז"], "b": ["אור רוח", "משה וזאן"]}, {"court": 4, "a": ["דניאל אליעזר", "רביב"], "b": ["אלי לוי", "יוחאי זיו"]}, {"court": 5, "a": ["חנן ממן", "ניקו"], "b": ["גויצ׳ו", "אמרי"]}]},
    {"round": 4, "matches": [{"court": 1, "a": ["רום", "משה וזאן"], "b": ["דניאל אליעזר", "יוחאי זיו"]}, {"court": 2, "a": ["גויצ׳ו", "עידן כץ"], "b": ["אלי לוי", "טבקמן"]}, {"court": 3, "a": ["עדי לחיאני", "רביב"], "b": ["רן סוויסה", "ניקו"]}, {"court": 4, "a": ["גל מזרחי", "יובל דיאז"], "b": ["אשלי", "אופיר עמרם"]}, {"court": 5, "a": ["אור רוח", "אמרי"], "b": ["חנן ממן", "יובל צחובר"]}]},
    {"round": 5, "matches": [{"court": 1, "a": ["אשלי", "רביב"], "b": ["גויצ׳ו", "יובל דיאז"]}, {"court": 2, "a": ["אלי לוי", "משה וזאן"], "b": ["חנן ממן", "אופיר עמרם"]}, {"court": 3, "a": ["אור רוח", "עידן כץ"], "b": ["עדי לחיאני", "יוחאי זיו"]}, {"court": 4, "a": ["רן סוויסה", "יובל צחובר"], "b": ["רום", "אמרי"]}, {"court": 5, "a": ["גל מזרחי", "ניקו"], "b": ["דניאל אליעזר", "טבקמן"]}]},
    {"round": 6, "matches": [{"court": 1, "a": ["גויצ׳ו", "ניקו"], "b": ["עדי לחיאני", "טבקמן"]}, {"court": 2, "a": ["רום", "עידן כץ"], "b": ["אור רוח", "יובל דיאז"]}, {"court": 3, "a": ["חנן ממן", "רביב"], "b": ["דניאל אליעזר", "משה וזאן"]}, {"court": 4, "a": ["רן סוויסה", "אופיר עמרם"], "b": ["גל מזרחי", "יובל צחובר"]}, {"court": 5, "a": ["אלי לוי", "אמרי"], "b": ["אשלי", "יוחאי זיו"]}]},
    {"round": 7, "matches": [{"court": 1, "a": ["רום", "יובל דיאז"], "b": ["גל מזרחי", "אופיר עמרם"]}, {"court": 2, "a": ["גויצ׳ו", "יובל צחובר"], "b": ["אור רוח", "ניקו"]}, {"court": 3, "a": ["אשלי", "טבקמן"], "b": ["דניאל אליעזר", "אמרי"]}, {"court": 4, "a": ["אלי לוי", "עידן כץ"], "b": ["עדי לחיאני", "משה וזאן"]}, {"court": 5, "a": ["רן סוויסה", "רביב"], "b": ["חנן ממן", "יוחאי זיו"]}]},
    {"round": 8, "matches": [{"court": 1, "a": ["אור רוח", "יובל צחובר"], "b": ["אשלי", "משה וזאן"]}, {"court": 2, "a": ["רן סוויסה", "יוחאי זיו"], "b": ["רום", "ניקו"]}, {"court": 3, "a": ["חנן ממן", "טבקמן"], "b": ["גל מזרחי", "רביב"]}, {"court": 4, "a": ["גויצ׳ו", "אופיר עמרם"], "b": ["אלי לוי", "יובל דיאז"]}, {"court": 5, "a": ["עדי לחיאני", "אמרי"], "b": ["דניאל אליעזר", "עידן כץ"]}]},
    {"round": 9, "matches": [{"court": 1, "a": ["גל מזרחי", "יוחאי זיו"], "b": ["גויצ׳ו", "רביב"]}, {"court": 2, "a": ["רן סוויסה", "טבקמן"], "b": ["דניאל אליעזר", "יובל דיאז"]}, {"court": 3, "a": ["רום", "יובל צחובר"], "b": ["אשלי", "אמרי"]}, {"court": 4, "a": ["עדי לחיאני", "עידן כץ"], "b": ["חנן ממן", "משה וזאן"]}, {"court": 5, "a": ["אור רוח", "אופיר עמרם"], "b": ["אלי לוי", "ניקו"]}]},
    {"round": 10, "matches": [{"court": 1, "a": ["אלי לוי", "יובל צחובר"], "b": ["אשלי", "עידן כץ"]}, {"court": 2, "a": ["רן סוויסה", "משה וזאן"], "b": ["רום", "אופיר עמרם"]}, {"court": 3, "a": ["אור רוח", "רביב"], "b": ["חנן ממן", "אמרי"]}, {"court": 4, "a": ["דניאל אליעזר", "ניקו"], "b": ["גויצ׳ו", "יוחאי זיו"]}, {"court": 5, "a": ["עדי לחיאני", "יובל דיאז"], "b": ["גל מזרחי", "טבקמן"]}]},
]

_ssl_ctx = ssl.create_default_context()


# ─── Supabase REST helpers ─────────────────────────────────────────────────
def _request(method, url, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, context=_ssl_ctx) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else []
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} {method} {url}: {e.read().decode()}")


def _supa(method, path, body=None):
    if not SERVICE_KEY or not SUPABASE_URL:
        raise RuntimeError("SUPABASE_URL / SUPABASE_SERVICE_KEY not configured")
    headers = {
        "apikey": SERVICE_KEY,
        "Authorization": f"Bearer {SERVICE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }
    return _request(method, f"{SUPABASE_URL}{path}", body, headers)


def db_get(path):
    return _supa("GET", path)


def db_insert(table, row):
    result = _supa("POST", f"/rest/v1/{table}", row)
    return result[0] if isinstance(result, list) and result else result


def db_insert_many(table, rows):
    if not rows:
        return []
    return _supa("POST", f"/rest/v1/{table}", rows)


def call_anthropic(system_prompt, user_message, max_tokens=500):
    """Calls the Claude Messages API directly over HTTPS (no SDK dependency, same pattern
    as the Supabase REST calls above). Raises on any failure - callers decide the fallback
    message shown to the user."""
    if not ANTHROPIC_API_KEY:
        raise RuntimeError("ANTHROPIC_API_KEY not configured")
    headers = {
        "x-api-key": ANTHROPIC_API_KEY,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }
    body = {
        "model": ANTHROPIC_MODEL,
        "max_tokens": max_tokens,
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_message}],
    }
    result = _request("POST", "https://api.anthropic.com/v1/messages", body, headers)
    return "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    ).strip()


def db_patch(table, filter_qs, updates):
    return _supa("PATCH", f"/rest/v1/{table}?{filter_qs}", updates)


def _upload_image_to_bucket(path, file_storage):
    """Uploads an image straight to Supabase Storage (raw bytes, not JSON - bypasses _supa),
    at `path` inside AVATAR_BUCKET. Returns (public_url, None) on success or (None,
    error_message) on failure - shared by user avatars and אופיר-tournament participant photos."""
    ext = AVATAR_EXT_BY_MIME.get(file_storage.mimetype)
    if not ext:
        return None, "סוג קובץ לא נתמך (יש להעלות JPG, PNG, WebP או GIF)"
    data = file_storage.read()
    if not data:
        return None, "נא לבחור קובץ תמונה"
    if len(data) > AVATAR_MAX_BYTES:
        return None, "הקובץ גדול מדי (מקסימום 3MB)"
    full_path = f"{path}.{ext}"
    req = urllib.request.Request(
        f"{SUPABASE_URL}/storage/v1/object/{AVATAR_BUCKET}/{full_path}",
        data=data, method="POST",
        headers={
            "apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}",
            "Content-Type": file_storage.mimetype, "x-upsert": "true",
        },
    )
    try:
        with urllib.request.urlopen(req, context=_ssl_ctx):
            pass
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} POST image upload: {e.read().decode()}")
    return f"{SUPABASE_URL}/storage/v1/object/public/{AVATAR_BUCKET}/{full_path}", None


def upload_avatar(user_id, file_storage):
    return _upload_image_to_bucket(f"{user_id}/{int(time.time())}", file_storage)


def upload_ofir_photo(pair_id, player_num, file_storage):
    return _upload_image_to_bucket(f"ofir/{pair_id}/{player_num}-{int(time.time())}", file_storage)


OFIR_VIDEO_BUCKET = "ofir-videos"  # separate from AVATAR_BUCKET, which only allows images
OFIR_VIDEO_MAX_BYTES = 80 * 1024 * 1024
OFIR_VIDEO_EXT_BY_MIME = {"video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm"}


def upload_ofir_video(file_storage):
    """Uploads a video straight to its own Supabase Storage bucket (OFIR_VIDEO_BUCKET - the
    avatars bucket's mime-type allowlist is images-only). Returns (public_url, None) or
    (None, error_message)."""
    ext = OFIR_VIDEO_EXT_BY_MIME.get(file_storage.mimetype)
    if not ext:
        return None, "סוג קובץ לא נתמך (יש להעלות mp4, mov או webm)"
    data = file_storage.read()
    if not data:
        return None, "נא לבחור קובץ וידאו"
    if len(data) > OFIR_VIDEO_MAX_BYTES:
        return None, "הקובץ גדול מדי (מקסימום 80MB)"
    path = f"{int(time.time())}-{random.randint(1000, 9999)}.{ext}"
    req = urllib.request.Request(
        f"{SUPABASE_URL}/storage/v1/object/{OFIR_VIDEO_BUCKET}/{path}",
        data=data, method="POST",
        headers={
            "apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}",
            "Content-Type": file_storage.mimetype, "x-upsert": "true",
        },
    )
    try:
        with urllib.request.urlopen(req, context=_ssl_ctx):
            pass
    except urllib.error.HTTPError as e:
        # surfaced to the admin (not raised as a 500) since this is usually the Storage
        # bucket's own mime-type/size policy rejecting the file, not a real server error
        return None, f"ההעלאה נכשלה בסופהבייס (HTTP {e.code}): {e.read().decode()[:300]}"
    return f"{SUPABASE_URL}/storage/v1/object/public/{OFIR_VIDEO_BUCKET}/{path}", None


# ─── Data access ────────────────────────────────────────────────────────────
def get_user_by_id(user_id):
    rows = db_get(f"/rest/v1/padel_users?id=eq.{quote(user_id)}&select=*")
    return rows[0] if rows else None


def get_user_by_username(username):
    rows = db_get(f"/rest/v1/padel_users?username=eq.{quote(username)}&select=*")
    return rows[0] if rows else None


def update_user(user_id, updates):
    db_patch("padel_users", f"id=eq.{user_id}", updates)


def list_users():
    return db_get("/rest/v1/padel_users?select=*&order=created_at.desc")


def delete_user(user_id):
    """Hard delete. player1_name/player2_name (and added_by/created_by) are already
    denormalized onto pairs/tournaments, so unlinking the account's FK references first
    (rather than cascading the delete into pairs/matches) keeps all existing tournament
    history and displays intact - the user just becomes an unlinked guest name."""
    db_patch("padel_pairs", f"player1_id=eq.{user_id}", {"player1_id": None})
    db_patch("padel_pairs", f"player2_id=eq.{user_id}", {"player2_id": None})
    db_patch("padel_pairs", f"added_by=eq.{user_id}", {"added_by": None})
    db_patch("padel_tournaments", f"created_by=eq.{user_id}", {"created_by": None})
    _supa("DELETE", f"/rest/v1/padel_users?id=eq.{user_id}")


def search_users(q, exclude_ids=()):
    like = quote(f"%{q}%")
    rows = db_get(
        f"/rest/v1/padel_users?or=(username.ilike.{like},phone.ilike.{like})"
        f"&select=id,username,phone&order=username.asc&limit=10"
    )
    return [r for r in rows if r["id"] not in exclude_ids]


def create_user(username, phone, password, is_admin=False):
    return db_insert("padel_users", {
        "username": username,
        "phone": phone,
        "password_hash": generate_password_hash(password),
        "is_admin": is_admin,
    })


def list_tournaments():
    return db_get("/rest/v1/padel_tournaments?select=*&order=date.desc")


def get_tournament(tid):
    rows = db_get(f"/rest/v1/padel_tournaments?id=eq.{quote(tid)}&select=*")
    return rows[0] if rows else None


def create_tournament(name, date, level, pairs_count, groups_count, game_target, created_by,
                       price_per_player=None, about=None, manager=None, location=None,
                       has_consolation=False):
    return db_insert("padel_tournaments", {
        "name": name, "date": date, "level": level,
        "pairs_count": pairs_count, "groups_count": groups_count,
        "game_target": game_target, "status": "open", "created_by": created_by,
        "price_per_player": price_per_player, "about": about,
        "manager": manager, "location": location, "has_consolation": has_consolation,
    })


def update_tournament(tid, updates):
    db_patch("padel_tournaments", f"id=eq.{tid}", updates)


def update_tournament_status(tid, status, winner_pair_id=None):
    updates = {"status": status}
    if winner_pair_id is not None:
        updates["winner_pair_id"] = winner_pair_id
    db_patch("padel_tournaments", f"id=eq.{tid}", updates)


def delete_pairs(pair_ids):
    if not pair_ids:
        return
    ids = ",".join(pair_ids)
    _supa("DELETE", f"/rest/v1/padel_pairs?id=in.({ids})")


def list_pairs(tid):
    return db_get(f"/rest/v1/padel_pairs?tournament_id=eq.{quote(tid)}&select=*&order=created_at.asc")


def get_pair(pid):
    rows = db_get(f"/rest/v1/padel_pairs?id=eq.{quote(pid)}&select=*")
    return rows[0] if rows else None


def update_pair(pid, updates):
    db_patch("padel_pairs", f"id=eq.{pid}", updates)


def list_pairs_for_user(user_id):
    uid = quote(user_id)
    return db_get(
        f"/rest/v1/padel_pairs?or=(player1_id.eq.{uid},player2_id.eq.{uid})"
        f"&select=*&order=created_at.desc"
    )


def create_pair(tournament_id, p1_id, p1_name, p1_phone, p2_id, p2_name, p2_phone, added_by):
    return db_insert("padel_pairs", {
        "tournament_id": tournament_id,
        "player1_id": p1_id, "player1_name": p1_name, "player1_phone": p1_phone,
        "player2_id": p2_id, "player2_name": p2_name, "player2_phone": p2_phone,
        "added_by": added_by,
    })


def update_pair_group(pid, group_number):
    db_patch("padel_pairs", f"id=eq.{pid}", {"group_number": group_number})


def list_votes(tid):
    return db_get(f"/rest/v1/padel_votes?tournament_id=eq.{quote(tid)}&select=*")


def get_vote(vid):
    rows = db_get(f"/rest/v1/padel_votes?id=eq.{quote(vid)}&select=*")
    return rows[0] if rows else None


def get_vote_by_name(tid, voter_name):
    """Case-insensitive match on voter_name within this tournament - there's no login for
    voting, so a person's name (as they typed it) is the only identity we have."""
    normalized = voter_name.strip().lower()
    for v in list_votes(tid):
        if v["voter_name"].strip().lower() == normalized:
            return v
    return None


def cast_vote(tid, voter_name, pair_id, existing_vote_id=None, picks=None):
    """picks (two-stage group vote only): {"groups": {"<g>": {"first": pid, "second": pid}},
    "winner": pid, "runner_up": pid}. pair_id is always the overall-winner pick, so the
    tournament page tally and build_predictors keep working unchanged for both vote kinds."""
    body = {"pair_id": pair_id}
    if picks is not None:
        body["picks"] = picks
    if existing_vote_id:
        db_patch("padel_votes", f"id=eq.{existing_vote_id}", body)
    else:
        db_insert("padel_votes", {"tournament_id": tid, "voter_name": voter_name, **body})


def vote_groups(tournament, pairs):
    """[(group_number, [pair, ...]), ...] when this tournament gets the two-stage vote
    (1st+2nd per group, then overall winner+runner-up among those picks) - i.e. it has 2+
    groups and every pair is already drawn into one. Otherwise None -> plain single pick."""
    if (tournament.get("groups_count") or 0) < 2 or not pairs:
        return None
    if any(p.get("group_number") is None for p in pairs):
        return None
    by_group = {}
    for p in pairs:
        by_group.setdefault(p["group_number"], []).append(p)
    if len(by_group) < 2 or any(len(ps) < 2 for ps in by_group.values()):
        return None
    return sorted(by_group.items())


def build_group_vote_tally(votes, groups):
    """Counts for the two-stage vote: ({g: {"first": {pid: n}, "second": {pid: n}}},
    {"winner": {pid: n}, "runner_up": {pid: n}}, complete_vote_count). Old single-pick
    votes (no picks) only count toward the winner tally."""
    group_tally = {g: {"first": {}, "second": {}} for g, _ in groups}
    final_tally = {"winner": {}, "runner_up": {}}
    complete = 0
    for v in votes:
        final_tally["winner"][v["pair_id"]] = final_tally["winner"].get(v["pair_id"], 0) + 1
        picks = v.get("picks") or {}
        if not picks.get("groups"):
            continue
        complete += 1
        for g, _ in groups:
            gp = picks["groups"].get(str(g)) or {}
            for place in ("first", "second"):
                pid = gp.get(place)
                if pid:
                    group_tally[g][place][pid] = group_tally[g][place].get(pid, 0) + 1
        ru = picks.get("runner_up")
        if ru:
            final_tally["runner_up"][ru] = final_tally["runner_up"].get(ru, 0) + 1
    return group_tally, final_tally, complete


def vote_leaders(counts, pairs_by_id, total):
    """The pair(s) tied for the most votes in a counts dict ({pair_id: n}), as
    [{"pair": ..., "count": n, "pct": p}, ...] - more than one entry means a tie. Empty if
    nobody has any votes yet."""
    if not counts or not total:
        return []
    top = max(counts.values())
    if top <= 0:
        return []
    pct = int(top / total * 100)  # floor, same rounding as the detailed breakdown below it
    return [
        {"pair": pairs_by_id[pid], "count": top, "pct": pct}
        for pid, c in counts.items() if c == top and pid in pairs_by_id
    ]


def close_voting(tid):
    db_patch("padel_tournaments", f"id=eq.{tid}", {"votes_revealed": True})


def get_survey_state():
    rows = db_get("/rest/v1/padel_fun_survey_meta?id=eq.1&select=*")
    return rows[0] if rows else {"id": 1, "revealed": False}


def close_fun_survey():
    db_patch("padel_fun_survey_meta", "id=eq.1", {"revealed": True})


def get_survey_answers_by_name(respondent_name):
    """{question_key: response_row} already saved for this person (case-insensitive name
    match - same identity model as the tournament vote, no login for this survey either)."""
    normalized = respondent_name.strip().lower()
    rows = db_get("/rest/v1/padel_fun_survey_responses?select=*")
    return {r["question_key"]: r for r in rows if r["respondent_name"].strip().lower() == normalized}


def submit_survey_answers(respondent_name, answers, existing):
    """answers: {question_key: answer_name}. existing: {question_key: row} already on file
    for this respondent - updates those in place instead of inserting duplicates."""
    for qkey, answer_name in answers.items():
        existing_row = existing.get(qkey)
        if existing_row:
            db_patch("padel_fun_survey_responses", f"id=eq.{existing_row['id']}", {"answer_name": answer_name})
        else:
            db_insert("padel_fun_survey_responses", {
                "respondent_name": respondent_name, "question_key": qkey, "answer_name": answer_name,
            })


def _canonicalize_survey_answers(qrows):
    """Group one question's raw response rows by canonical answer name. A vote like "אלי לוי
    ולא בשביל הטורניר" folds into the plain "אלי לוי" bucket - but only when "אלי לוי" also
    appears as its own exact answer somewhere in this question, so the embellished text is
    recognized as *that* name plus commentary rather than a distinct identity. This is
    deliberately scoped per-question and to answers actually seen, not matched against every
    registered username - matching that broadly would wrongly fold an unrelated longer name
    (e.g. "דניאל גויצו") into an unrelated short one ("דניאל") just because one happens to
    prefix the other.

    Returns {canonical_lower: {"name", "voters": [respondent_name, ...], "notes": {raw, ...}}}."""
    # shortest match wins (ascending), not longest: an embellishment chain like "רום" ->
    # "רום אלחדד" -> "רום אלחדד ההומו 2.5" must collapse all the way to the root "רום" in one
    # step, not stop at the intermediate "רום אלחדד" just because that also happens to be
    # someone's own literal answer.
    exact_answers = {r["answer_name"].strip() for r in qrows}
    candidates = sorted(exact_answers, key=len)

    def canonicalize(raw):
        for cand in candidates:
            if cand != raw and raw.startswith(cand + " "):
                return cand
        return raw

    bucket = {}
    for r in qrows:
        raw = r["answer_name"].strip()
        canonical = canonicalize(raw)
        entry = bucket.setdefault(canonical.lower(), {"name": canonical, "voters": [], "notes": set()})
        entry["voters"].append(r["respondent_name"])
        if raw != canonical:
            entry["notes"].add(raw)
    return bucket


def _survey_rows_by_question():
    rows = db_get("/rest/v1/padel_fun_survey_responses?select=*")
    by_question = {}
    for r in rows:
        by_question.setdefault(r["question_key"], []).append(r)
    return by_question


def build_survey_admin_breakdown():
    """Per question: every distinct (merged) answer with the full list of respondents who
    gave it and the original text of any embellished variants folded into it. Despite the
    name this now backs both the public survey page and the admin one - the group explicitly
    asked for full attribution (who answered what) to be public - but the name stays as a
    reminder that this exposes respondent identities, unlike a plain tally would."""
    breakdown = {}
    for qkey, qrows in _survey_rows_by_question().items():
        bucket = _canonicalize_survey_answers(qrows)
        entries = sorted(bucket.values(), key=lambda v: (-len(v["voters"]), v["name"]))
        for e in entries:
            e["notes"] = sorted(e["notes"])
        breakdown[qkey] = entries
    return breakdown


# {old_name: new_name} for a player whose name needed correcting (typo, missing surname,
# ...) after a draw already happened - applied, in place, to whatever schedule/predictions
# are currently stored, without touching which pairs/opponents/courts were drawn. Leave
# empty once nothing needs fixing; harmless to leave an old entry in place since a no-op
# migration costs nothing.
AMERICANO_NAME_MIGRATIONS = {"ניב": "גויצ׳ו", "ניב גויצ׳ו": "גויצ׳ו"}


def _migrate_americano_names(schedule):
    """Applies AMERICANO_NAME_MIGRATIONS to every team slot. Returns (schedule, changed)."""
    changed = False
    out = []
    for rnd in schedule:
        matches = []
        for m in rnd["matches"]:
            a = [AMERICANO_NAME_MIGRATIONS.get(n, n) for n in m["a"]]
            b = [AMERICANO_NAME_MIGRATIONS.get(n, n) for n in m["b"]]
            if a != m["a"] or b != m["b"]:
                changed = True
            matches.append({"court": m["court"], "a": a, "b": b})
        out.append({"round": rnd["round"], "matches": matches})
    return out, changed


def get_americano_schedule():
    """The live schedule (list of {"round", "matches"}) - the stored draw if an admin has
    ever generated one, else the hardcoded seed. Self-heals any pending name migration
    (write-through) so a one-off name correction applies immediately, everywhere, without
    an admin action or a re-draw."""
    rows = db_get("/rest/v1/padel_americano_meta?id=eq.1&select=schedule")
    schedule = rows[0]["schedule"] if rows and rows[0].get("schedule") else AMERICANO_SCHEDULE_DEFAULT
    migrated, changed = _migrate_americano_names(schedule)
    if changed:
        db_patch("padel_americano_meta", "id=eq.1", {"schedule": migrated})
    return migrated


def generate_americano_schedule():
    """A fresh random draw: partners rotate every round via cyclic rotation (so every
    left-right pairing occurs exactly once across the 10 rounds), opponents and court
    assignment are then shuffled per round."""
    left = AMERICANO_LEFT[:]
    right = AMERICANO_RIGHT[:]
    random.shuffle(left)
    random.shuffle(right)

    rounds = []
    for r in range(10):
        teams = [[left[i], right[(i + r) % 10]] for i in range(10)]
        random.shuffle(teams)
        courts = list(range(1, 6))
        random.shuffle(courts)
        matches = [{"court": courts[m], "a": teams[m * 2], "b": teams[m * 2 + 1]} for m in range(5)]
        matches.sort(key=lambda m: m["court"])
        rounds.append({"round": r + 1, "matches": matches})
    return rounds


def redraw_americano():
    """Generates a new schedule, stores it, and clears every recorded result - the old
    results no longer correspond to any match under the new draw."""
    schedule = generate_americano_schedule()
    db_patch("padel_americano_meta", "id=eq.1", {"schedule": schedule})
    _supa("DELETE", "/rest/v1/padel_americano_results?round_number=gt.0")
    return schedule


AMERICANO_PREDICT_TITLE = "מי יהיה המנצח הגדול?"


def get_americano_predict_state():
    rows = db_get("/rest/v1/padel_americano_predict_meta?id=eq.1&select=*")
    return rows[0] if rows else {"id": 1, "revealed": False}


def close_americano_predict():
    db_patch("padel_americano_predict_meta", "id=eq.1", {"revealed": True})


def list_americano_predictions():
    """Self-heals any pending name migration (see AMERICANO_NAME_MIGRATIONS) on existing
    votes, same write-through pattern as get_americano_schedule()."""
    rows = db_get("/rest/v1/padel_americano_predictions?select=*")
    for r in rows:
        updates = {}
        if r.get("picked_name") in AMERICANO_NAME_MIGRATIONS:
            updates["picked_name"] = AMERICANO_NAME_MIGRATIONS[r["picked_name"]]
        if r.get("picked_name_2") in AMERICANO_NAME_MIGRATIONS:
            updates["picked_name_2"] = AMERICANO_NAME_MIGRATIONS[r["picked_name_2"]]
        if updates:
            db_patch("padel_americano_predictions", f"id=eq.{r['id']}", updates)
            r.update(updates)
    return rows


def get_americano_prediction_by_name(voter_name):
    normalized = voter_name.strip().lower()
    for v in list_americano_predictions():
        if v["voter_name"].strip().lower() == normalized:
            return v
    return None


def cast_americano_prediction(voter_name, picked_names, existing_id=None):
    """picked_names: exactly 2 distinct player names, independent of side."""
    body = {"picked_name": picked_names[0], "picked_name_2": picked_names[1]}
    if existing_id:
        db_patch("padel_americano_predictions", f"id=eq.{existing_id}", body)
    else:
        db_insert("padel_americano_predictions", {"voter_name": voter_name, **body})


def build_americano_predict_breakdown():
    """[(name, [voter_name, ...]), ...] for every player (including zero votes), most-picked
    first - same full-attribution model as the fun survey/king-cross breakdowns. A voter who
    picked a name as either of their 2 guesses counts once toward that name."""
    by_pick = {}
    for v in list_americano_predictions():
        for picked in (v.get("picked_name"), v.get("picked_name_2")):
            if picked:
                by_pick.setdefault(picked, []).append(v["voter_name"])
    rows = [(name, by_pick.get(name, [])) for name in AMERICANO_LEFT + AMERICANO_RIGHT]
    rows.sort(key=lambda row: (-len(row[1]), row[0]))
    return rows


def list_americano_results():
    """{(round_number, court): "a"|"b"} for every match decided so far."""
    rows = db_get("/rest/v1/padel_americano_results?select=round_number,court,winner")
    return {(r["round_number"], r["court"]): r["winner"] for r in rows}


def set_americano_result(round_number, court, winner):
    """Toggle: tapping the side already recorded as the winner clears the match instead of
    re-recording it - lets anyone courtside fix a mis-tap without a separate undo control."""
    rows = db_get(
        f"/rest/v1/padel_americano_results?round_number=eq.{round_number}&court=eq.{court}&select=id,winner"
    )
    existing = rows[0] if rows else None
    if existing and existing["winner"] == winner:
        _supa("DELETE", f"/rest/v1/padel_americano_results?id=eq.{existing['id']}")
    elif existing:
        db_patch("padel_americano_results", f"id=eq.{existing['id']}", {"winner": winner})
    else:
        db_insert("padel_americano_results", {"round_number": round_number, "court": court, "winner": winner})


def compute_americano_wins(schedule, results):
    """results: {(round_number, court): "a"|"b"}. Returns {player_name: win_count} covering
    every player, including those with zero wins so far."""
    wins = {name: 0 for name in AMERICANO_LEFT + AMERICANO_RIGHT}
    for rnd in schedule:
        for m in rnd["matches"]:
            winner = results.get((rnd["round"], m["court"]))
            if winner in ("a", "b"):
                for name in m[winner]:
                    wins[name] += 1
    return wins


def get_king_cross_state():
    rows = db_get("/rest/v1/padel_king_cross_meta?id=eq.1&select=*")
    return rows[0] if rows else {"id": 1, "revealed": False}


def close_king_cross():
    db_patch("padel_king_cross_meta", "id=eq.1", {"revealed": True})


def list_king_cross_votes():
    return db_get("/rest/v1/padel_king_cross_votes?select=*")


def get_king_cross_vote_by_name(voter_name):
    normalized = voter_name.strip().lower()
    for v in list_king_cross_votes():
        if v["voter_name"].strip().lower() == normalized:
            return v
    return None


def cast_king_cross_vote(voter_name, picks, existing_vote_id=None):
    """picks: {"group_a_pick": name, "group_b_pick": name, ..., "winner_pick": name}."""
    if existing_vote_id:
        db_patch("padel_king_cross_votes", f"id=eq.{existing_vote_id}", picks)
    else:
        db_insert("padel_king_cross_votes", {"voter_name": voter_name, **picks})


def build_king_cross_breakdown():
    """(group_breakdown, ab_breakdown, cd_breakdown):
    - group_breakdown: [(letter, [(name, [voter_name, ...]), ...]), ...] - who people picked
      to top each group, covering every name in that group (including zero votes), ranked
      most-picked first.
    - ab_breakdown / cd_breakdown: [(name, [voter_name, ...]), ...] for the semifinal_ab_pick
      / semifinal_cd_pick fields - only ever names someone's own group A/B or C/D pick, since
      the form constrains each to the voter's own two relevant group picks."""
    votes = list_king_cross_votes()

    group_breakdown = []
    for letter, names in KING_CROSS_GROUPS:
        field = f"group_{letter.lower()}_pick"
        by_name = {name: [] for name in names}
        for v in votes:
            pick = v.get(field)
            if pick in by_name:
                by_name[pick].append(v["voter_name"])
        group_breakdown.append((letter, sorted(by_name.items(), key=lambda kv: (-len(kv[1]), kv[0]))))

    def pick_breakdown(field):
        by_name = {}
        for v in votes:
            pick = v.get(field)
            if pick:
                by_name.setdefault(pick, []).append(v["voter_name"])
        return sorted(by_name.items(), key=lambda kv: (-len(kv[1]), kv[0]))

    return group_breakdown, pick_breakdown("semifinal_ab_pick"), pick_breakdown("semifinal_cd_pick")


def list_matches(tid):
    return db_get(
        f"/rest/v1/padel_matches?tournament_id=eq.{quote(tid)}"
        f"&select=*&order=stage.asc,group_number.asc,match_index.asc"
    )


def get_match(mid):
    rows = db_get(f"/rest/v1/padel_matches?id=eq.{quote(mid)}&select=*")
    return rows[0] if rows else None


def create_matches(rows):
    if rows:
        db_insert_many("padel_matches", rows)


def update_match_score(mid, score_a, score_b, winner_pair_id, stamp_time=False):
    """stamp_time records when the result was first entered (scored_at). Games often get
    played out of the drawn order (whoever's free plays next), so this - not round_number -
    is the real order for streaks. Corrections to an existing result keep the original time."""
    body = {"score_a": score_a, "score_b": score_b, "winner_pair_id": winner_pair_id}
    if stamp_time:
        body["scored_at"] = datetime.now(timezone.utc).isoformat()
    try:
        db_patch("padel_matches", f"id=eq.{mid}", body)
    except RuntimeError as e:
        # the scored_at column hasn't been added in Supabase yet - save the score without it
        if "scored_at" not in str(e):
            raise
        body.pop("scored_at", None)
        db_patch("padel_matches", f"id=eq.{mid}", body)


def match_chrono_key(tournament_date, m):
    """Chronological sort key for a match: tournament date, then when its result was entered
    (scored_at), falling back to the drawn order for matches scored before scored_at existed."""
    return (tournament_date, m.get("scored_at") or "", STAGE_SORT_ORDER.get(m["stage"], 99),
            m["match_index"], m.get("round_number") or 0)


def videos_by_match(match_ids):
    """{match_id: [video rows]} for every video attached to any of these matches."""
    if not match_ids:
        return {}
    ids = ",".join(match_ids)
    rows = db_get(f"/rest/v1/padel_match_videos?match_id=in.({ids})&select=*&order=created_at.asc")
    by_match = {}
    for v in rows:
        by_match.setdefault(v["match_id"], []).append(v)
    return by_match


def add_match_video(mid, video_url, added_by):
    return db_insert("padel_match_videos", {
        "match_id": mid, "video_url": video_url, "added_by": added_by,
    })


def get_match_video(vid):
    rows = db_get(f"/rest/v1/padel_match_videos?id=eq.{quote(vid)}&select=*")
    return rows[0] if rows else None


def delete_match_video(vid):
    _supa("DELETE", f"/rest/v1/padel_match_videos?id=eq.{vid}")


# ─── Auth ───────────────────────────────────────────────────────────────────
def login_required(f):
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)
    return wrapper


def admin_required(f):
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("is_admin"):
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)
    return wrapper


def can_redraw():
    """Admins, plus the specific non-admin users in REDRAW_USERNAMES."""
    if session.get("is_admin"):
        return True
    return bool(session.get("user_id")) and (session.get("username") or "").strip() in REDRAW_USERNAMES


app.jinja_env.globals["can_redraw"] = can_redraw


def can_edit_scores():
    """Admins, plus the specific non-admin users in SCORE_EDITOR_USERNAMES."""
    if session.get("is_admin"):
        return True
    return bool(session.get("user_id")) and (session.get("username") or "").strip() in SCORE_EDITOR_USERNAMES


app.jinja_env.globals["can_edit_scores"] = can_edit_scores


# ─── Tournament engine glue ─────────────────────────────────────────────────
def maybe_run_draw(tournament):
    """If the tournament just filled up, shuffle pairs into groups and create group matches."""
    pairs = list_pairs(tournament["id"])
    if len(pairs) < tournament["pairs_count"]:
        return
    pair_ids = [p["id"] for p in pairs]
    assignments, matches = engine.run_draw(pair_ids, tournament["groups_count"])
    for pid, group_number in assignments.items():
        update_pair_group(pid, group_number)
    create_matches([
        {**m, "tournament_id": tournament["id"], "game_target": tournament["game_target"]}
        for m in matches
    ])
    update_tournament_status(tournament["id"], "full")


def undo_draw(tid):
    """Wipe the group-stage draw entirely: delete all group matches and clear every pair's
    group_number. Leaves the tournament ready for maybe_run_draw() to shuffle a fresh one."""
    delete_matches([m["id"] for m in list_matches(tid) if m["stage"] == "group"])
    for p in list_pairs(tid):
        update_pair_group(p["id"], None)


def stage_order_for(tournament):
    groups_count = tournament["groups_count"]
    if groups_count == 1:
        # a single group has no knockout bracket - group rank 1 is the champion directly
        return ["group"]
    return ["group"] + (["quarterfinal"] if groups_count == 4 else []) + ["semifinal", "final"]


def editable_stages(tournament, matches):
    """A stage's scores stay editable as long as nothing 'real' has been decided downstream
    of it yet. Once any match in a later stage has a recorded winner, everything upstream of
    it locks - editing it would silently invalidate a result that already happened."""
    order = stage_order_for(tournament)
    editable = set()
    for i, stage in enumerate(order):
        stage_matches = [m for m in matches if m["stage"] == stage]
        if not stage_matches:
            continue
        downstream_played = any(
            m["winner_pair_id"] is not None
            for later_stage in order[i + 1:]
            for m in matches if m["stage"] == later_stage
        )
        if not downstream_played:
            editable.add(stage)
    if tournament.get("has_consolation"):
        # a leaf bracket alongside the real knockout stages - nothing is ever downstream of
        # it, so (like the tournament's terminal stage above) it's always editable
        editable.add("consolation")
    return editable


def delete_matches(match_ids):
    if not match_ids:
        return
    ids = ",".join(match_ids)
    _supa("DELETE", f"/rest/v1/padel_matches?id=in.({ids})")


def delete_tournament(tid):
    """Cascade delete: clear the tournament's winner_pair_id (it FKs into padel_pairs, so it
    has to go before the pairs do), then matches, then pairs, then the tournament row itself."""
    db_patch("padel_tournaments", f"id=eq.{tid}", {"winner_pair_id": None})
    delete_matches([m["id"] for m in list_matches(tid)])
    delete_pairs([p["id"] for p in list_pairs(tid)])
    _supa("DELETE", f"/rest/v1/padel_tournaments?id=eq.{tid}")


def _matchups_by_index(stage_matches):
    """Group a knockout stage's match rows by match_index (their pairing slot) - each
    pairing can have 1 or 2 "legs" (round_number 1/2) plus an optional decider (round_number 3)."""
    grouped = {}
    for m in stage_matches:
        grouped.setdefault(m["match_index"], []).append(m)
    return grouped


def _matchup_winner(matchup_rows):
    a, b = matchup_rows[0]["pair_a_id"], matchup_rows[0]["pair_b_id"]
    return engine.resolve_matchup(a, b, matchup_rows)


def _stage_is_resolved(stage, stage_matches):
    if not stage_matches:
        return False
    if stage == "group":
        return all(m["winner_pair_id"] is not None for m in stage_matches)
    return all(_matchup_winner(rows) is not None for rows in _matchups_by_index(stage_matches).values())


def _stage_winners_in_order(stage_matches):
    """Knockout-stage winners in match_index order - one per pairing, however many legs it took."""
    matchups = _matchups_by_index(stage_matches)
    return [_matchup_winner(matchups[idx]) for idx in sorted(matchups.keys())]


def _infer_games_per_matchup(stage_matches):
    """How many legs (1 or 2) the first pairing (match_index 0) was created with, inferred
    from its rows (excluding a decider, round_number 3) - used to preserve the admin's
    original choice when regenerating a stage after an upstream edit."""
    if not stage_matches:
        return 1
    legs = [m for m in stage_matches if m["match_index"] == 0 and m["round_number"] != 3]
    return len(legs) or 1


def _latest_complete_stage(tournament, matches):
    """The furthest stage that has matches AND is fully resolved (every matchup has a
    decided winner - see _stage_is_resolved). Returns None if no stage is fully resolved
    yet, or if that stage is already the final (nothing left to advance to)."""
    order = stage_order_for(tournament)
    current_stage = None
    for stage in order:
        if any(m["stage"] == stage for m in matches):
            current_stage = stage
    if current_stage is None or current_stage == order[-1]:
        return None
    stage_matches = [m for m in matches if m["stage"] == current_stage]
    if not _stage_is_resolved(current_stage, stage_matches):
        return None
    return current_stage


def stage_pending_advance(tournament, matches):
    """The name of the next stage if the current stage just finished but the admin hasn't
    picked a game target and advanced yet - i.e. the UI should prompt for one. None otherwise."""
    order = stage_order_for(tournament)
    complete_stage = _latest_complete_stage(tournament, matches)
    if complete_stage is None:
        return None
    next_stage_name = order[order.index(complete_stage) + 1]
    if any(m["stage"] == next_stage_name for m in matches):
        return None  # already advanced
    return next_stage_name


def _tiebreak_winners_by_group(tid):
    """{group_number: {frozenset({pair_a, pair_b}): winner_pair_id}} from completed tiebreak matches."""
    by_group = {}
    for m in list_matches(tid):
        if m["stage"] != "tiebreak" or m["winner_pair_id"] is None:
            continue
        by_group.setdefault(m["group_number"], {})[frozenset((m["pair_a_id"], m["pair_b_id"]))] = m["winner_pair_id"]
    return by_group


def _group_has_unresolved_ties(group_pair_ids, group_matches, stats, tiebreak_winners):
    """True if any bucket of pairs tied on (wins, game_diff) still can't be ordered - i.e.
    their head-to-head result isn't decisive and no tiebreak match has settled it either
    (e.g. a circular 3-way tie). Mirrors the check tournament_detail shows the admin."""
    for bucket in engine.find_stat_ties(group_pair_ids, stats):
        resolved = any(
            engine.head_to_head_winner(a, b, group_matches) or frozenset((a, b)) in tiebreak_winners
            for a in bucket for b in bucket if a != b
        )
        if not resolved:
            return True
    return False


def _standings_by_group(tournament, pairs, group_stage_matches):
    """{group_number: ranked_pair_ids} from the (possibly still in-progress) group stage."""
    tiebreaks_by_group = _tiebreak_winners_by_group(tournament["id"])
    standings_by_group = {}
    for g in range(1, tournament["groups_count"] + 1):
        group_pair_ids = [p["id"] for p in pairs if p["group_number"] == g]
        group_matches = [m for m in group_stage_matches if m["group_number"] == g]
        ranked_ids, _ = engine.compute_group_standings(
            group_pair_ids, group_matches, tiebreaks_by_group.get(g))
        standings_by_group[g] = ranked_ids
    return standings_by_group


def _next_stage_matches(tournament, from_stage, stage_matches, pairs):
    """Pure computation of what the next stage's matches should be, given `from_stage` is
    fully complete. Returns (next_stage_name_or_None, [match dicts without game_target/tournament_id])."""
    groups_count = tournament["groups_count"]
    if from_stage == "group":
        standings_by_group = _standings_by_group(tournament, pairs, stage_matches)
        return engine.generate_next_stage(
            tournament["pairs_count"], groups_count, "group", standings_by_group=standings_by_group)
    winners = _stage_winners_in_order(stage_matches)
    return engine.generate_next_stage(
        tournament["pairs_count"], groups_count, from_stage, stage_winner_ids_in_order=winners)


def _create_consolation_matches(tournament, pairs, group_stage_matches, game_target):
    """Generate the consolation-group matches (3rd/4th of each group) right after the group
    stage resolves, alongside the real semifinal - see TOURNAMENT_FORMATS' "-cons" variant."""
    tid = tournament["id"]
    standings_by_group = _standings_by_group(tournament, pairs, group_stage_matches)
    pair_ids = engine.consolation_group_pair_ids(tournament["groups_count"], standings_by_group)
    create_matches([
        {**m, "tournament_id": tid, "game_target": game_target}
        for m in engine.consolation_matches(pair_ids)
    ])


def _regenerate_consolation_if_safe(tournament, pairs, group_stage_matches):
    """Mirrors recompute_from_stage's handling of the semifinal: if a group score is edited
    after the consolation bracket was already generated, redraw it from the fresh standings -
    but only while nothing in it has a real result yet (never discard an actual result)."""
    tid = tournament["id"]
    existing = [m for m in list_matches(tid) if m["stage"] == "consolation"]
    if not existing or any(m["winner_pair_id"] is not None for m in existing):
        return
    game_target = existing[0]["game_target"]
    delete_matches([m["id"] for m in existing])
    _create_consolation_matches(tournament, pairs, group_stage_matches, game_target)


def _expand_into_legs(next_matches, tid, next_stage, game_target, games_per_matchup):
    """Turn each {pair_a_id, pair_b_id, match_index} pairing into `games_per_matchup` match
    rows sharing that match_index (the pairing slot), round_number 1..N distinguishing legs.
    A decider (round_number 3) is only ever added later if a 2-leg pairing splits 1-1 -
    see create_matchup_decider."""
    rows = []
    for m in next_matches:
        for leg in range(1, games_per_matchup + 1):
            rows.append({**m, "tournament_id": tid, "stage": next_stage, "round_number": leg,
                         "game_target": game_target})
    return rows


def _advance_from_stage(tournament, from_stage, matches, game_target, games_per_matchup):
    """Shared tail of advance_to_next_stage and force_advance_group_stage: from_stage is
    already confirmed ready to move on from - generate and save the next stage's matches."""
    tid = tournament["id"]
    pairs = list_pairs(tid)
    stage_matches = sorted([m for m in matches if m["stage"] == from_stage], key=lambda m: m["match_index"])
    next_stage, next_matches = _next_stage_matches(tournament, from_stage, stage_matches, pairs)
    if next_stage is not None:
        create_matches(_expand_into_legs(next_matches, tid, next_stage, game_target, games_per_matchup))
    if from_stage == "group" and tournament.get("has_consolation"):
        _create_consolation_matches(tournament, pairs, stage_matches, game_target)


def advance_to_next_stage(tournament, game_target, games_per_matchup=1):
    """Admin-triggered: the current stage just finished and nothing has been generated for
    the next one yet. Creates the next stage's matches with the chosen game_target and
    number of legs (1 or 2) per matchup."""
    matches = list_matches(tournament["id"])
    from_stage = _latest_complete_stage(tournament, matches)
    if from_stage is None:
        return
    order = stage_order_for(tournament)
    next_stage_name = order[order.index(from_stage) + 1]
    if any(m["stage"] == next_stage_name for m in matches):
        return  # already advanced - never overwrite
    _advance_from_stage(tournament, from_stage, matches, game_target, games_per_matchup)


def group_stage_can_force_advance(tournament, matches):
    """True if the group stage has matches but isn't fully played yet, and the admin hasn't
    already advanced past it - i.e. a 'finish the group stage now' action should be offered
    (e.g. the top spots in every group are already decided and the remaining games don't
    matter). Only applies when there's a next stage to advance to - a single-group tournament
    has no crossover and is ended instead via finish_tournament_early."""
    order = stage_order_for(tournament)
    if len(order) < 2:
        return False
    group_matches = [m for m in matches if m["stage"] == "group"]
    if not group_matches:
        return False
    if any(m["stage"] == order[1] for m in matches):
        return False  # already advanced
    return any(m["winner_pair_id"] is None for m in group_matches)


def force_advance_group_stage(tournament, game_target, games_per_matchup=1):
    """Admin-triggered early end of the group stage: the matches still unplayed are left
    exactly as they are (no result), and the next (crossover) stage is generated from the
    group standings as they currently stand."""
    matches = list_matches(tournament["id"])
    if not group_stage_can_force_advance(tournament, matches):
        return
    _advance_from_stage(tournament, "group", matches, game_target, games_per_matchup)


def recompute_from_stage(tournament, edited_stage):
    """Called after a score is saved for a match in `edited_stage`. If that stage is now fully
    complete AND the admin already advanced past it (the next stage's matches exist), regenerates
    those next-stage matches from the fresh results - keeping the game_target already chosen for
    them. If the admin hasn't advanced yet, does nothing (that's a manual action, see
    advance_to_next_stage). By the editable_stages() rule this is only ever reached while the
    next-stage matches are still entirely unplayed, so nothing real is lost."""
    tid = tournament["id"]
    order = stage_order_for(tournament)
    if edited_stage not in order:
        return

    matches = list_matches(tid)

    if edited_stage == order[-1]:  # editing the tournament's terminal stage
        stage_matches = [m for m in matches if m["stage"] == edited_stage]
        if not stage_matches or not _stage_is_resolved(edited_stage, stage_matches):
            return
        if edited_stage == "group":
            # single-group tournament: group rank 1 is the champion directly, no final match
            pairs = list_pairs(tid)
            group_pair_ids = [p["id"] for p in pairs]
            tiebreak_winners = _tiebreak_winners_by_group(tid).get(1, {})
            ranked_ids, stats = engine.compute_group_standings(group_pair_ids, stage_matches, tiebreak_winners)
            if _group_has_unresolved_ties(group_pair_ids, stage_matches, stats, tiebreak_winners):
                return  # waiting on a manual tie-break match before the champion is decided
            winner = ranked_ids[0]
        else:
            winner = _matchup_winner(_matchups_by_index(stage_matches)[0])
        update_tournament_status(tid, "completed", winner_pair_id=winner)
        return

    pairs = list_pairs(tid)
    stage_matches = sorted([m for m in matches if m["stage"] == edited_stage], key=lambda m: m["match_index"])
    if not _stage_is_resolved(edited_stage, stage_matches):
        return  # stage not complete yet, nothing to (re)generate

    next_stage_name = order[order.index(edited_stage) + 1]
    existing_next = [m for m in matches if m["stage"] == next_stage_name]
    if not existing_next:
        return  # admin hasn't advanced to this stage yet - leave it for advance_to_next_stage
    if any(m["winner_pair_id"] is not None for m in existing_next):
        return  # downstream already has a real result - never touch it

    game_target = existing_next[0]["game_target"]
    games_per_matchup = _infer_games_per_matchup(existing_next)
    next_stage, next_matches = _next_stage_matches(tournament, edited_stage, stage_matches, pairs)
    delete_matches([m["id"] for m in existing_next])

    if next_stage is None:
        winner = _matchup_winner(_matchups_by_index(stage_matches)[0])
        update_tournament_status(tid, "completed", winner_pair_id=winner)
        return

    create_matches(_expand_into_legs(next_matches, tid, next_stage, game_target, games_per_matchup))
    if edited_stage == "group" and tournament.get("has_consolation"):
        _regenerate_consolation_if_safe(tournament, pairs, stage_matches)


def suggested_early_winner(tournament, matches, pairs):
    """Best guess at the champion when the admin ends a tournament early (some matches still
    unplayed): the final's winner if it's already decided, otherwise - for a single-group
    tournament - whoever currently tops the standings on the results played so far.
    None if there's no sensible guess (e.g. a multi-group tournament stopped before the final)."""
    order = stage_order_for(tournament)
    final_stage = order[-1]
    stage_matches = [m for m in matches if m["stage"] == final_stage]
    if final_stage != "group":
        if stage_matches:
            return _matchup_winner(_matchups_by_index(stage_matches)[0])
        return None
    played = [m for m in stage_matches if m["winner_pair_id"] is not None]
    if not played:
        return None
    tiebreak_winners = _tiebreak_winners_by_group(tournament["id"]).get(1, {})
    ranked_ids, _ = engine.compute_group_standings([p["id"] for p in pairs], played, tiebreak_winners)
    return ranked_ids[0] if ranked_ids else None


def resolve_player_slot(form, prefix, allow_new, current=None):
    """Resolve one side of a pair from form data. Returns (user_id_or_None, name, phone).
    Raises ValueError with a Hebrew message the caller can flash straight to the user.
    `current`, if given, is (id_or_None, name, phone) returned as-is for mode == "keep"
    (used when editing a pair without touching a slot)."""
    mode = form.get(f"{prefix}_mode", "guest")

    if mode == "keep" and current is not None:
        return current

    if mode == "existing":
        uid = form.get(f"{prefix}_user_id", "").strip()
        if not uid:
            raise ValueError("יש לבחור משתמש קיים מהרשימה")
        user = get_user_by_id(uid)
        if not user:
            raise ValueError("המשתמש שנבחר לא נמצא")
        return user["id"], user["username"], user["phone"]

    if mode == "guest":
        name = form.get(f"{prefix}_guest_name", "").strip()
        phone = form.get(f"{prefix}_guest_phone", "").strip()
        if not name:
            raise ValueError("יש להזין שם משתתף/ת")
        return None, name, phone or "לא צוין"

    if mode == "new" and allow_new:
        username = form.get(f"{prefix}_new_username", "").strip()
        phone = form.get(f"{prefix}_new_phone", "").strip()
        password = form.get(f"{prefix}_new_password", "").strip()
        if not username or not phone:
            raise ValueError("יש להזין שם משתמש וטלפון עבור המשתמש החדש")
        if get_user_by_username(username):
            raise ValueError(f"שם המשתמש '{username}' כבר תפוס")
        generated = False
        if not password:
            password = "".join(random.choices(string.digits, k=6))
            generated = True
        user = create_user(username, phone, password)
        if generated:
            flash(f"נוצר משתמש חדש '{username}' עם סיסמה זמנית: {password}", "info")
        return user["id"], user["username"], user["phone"]

    raise ValueError("בחירה לא תקינה")


def pair_conflicts(existing_pairs, *user_ids):
    taken = set()
    for p in existing_pairs:
        if p["player1_id"]:
            taken.add(p["player1_id"])
        if p["player2_id"]:
            taken.add(p["player2_id"])
    return any(uid and uid in taken for uid in user_ids)


# ─── Auth routes ─────────────────────────────────────────────────────────────
@app.route("/register", methods=["GET", "POST"])
def register():
    if session.get("user_id"):
        return redirect(url_for("index"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "").strip()
        if not username or not phone:
            flash("נא למלא שם משתמש וטלפון", "error")
        elif not password or len(password) < 4:
            flash("סיסמה חייבת להכיל לפחות 4 תווים", "error")
        elif get_user_by_username(username):
            flash("שם המשתמש כבר תפוס, בחר/י שם אחר", "error")
        else:
            is_admin = bool(ADMIN_USERNAME) and username == ADMIN_USERNAME
            user = create_user(username, phone, password, is_admin=is_admin)
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["is_admin"] = user["is_admin"]
            return redirect(url_for("index"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login_page():
    if session.get("user_id"):
        return redirect(url_for("index"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        user = get_user_by_username(username)
        if user and check_password_hash(user["password_hash"], password):
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["is_admin"] = user["is_admin"]
            return redirect(url_for("index"))
        flash("שם משתמש או סיסמה שגויים", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login_page"))


HOME_MIN_TOURNAMENTS = 3  # players need this many tournaments played to appear on the home page


def tournaments_played_by_user(pairs_by_id, all_matches):
    """{user_id: number of distinct tournaments in which they played at least one decided match}."""
    seen = {}
    for m in all_matches:
        if m["winner_pair_id"] is None:
            continue
        for pid in (m["pair_a_id"], m["pair_b_id"]):
            pair = pairs_by_id.get(pid)
            if not pair:
                continue
            for uid in (pair.get("player1_id"), pair.get("player2_id")):
                if uid:
                    seen.setdefault(uid, set()).add(m["tournament_id"])
    return {uid: len(tids) for uid, tids in seen.items()}


def home_eligible_user_ids(pairs_by_id, all_matches, min_tournaments=HOME_MIN_TOURNAMENTS):
    counts = tournaments_played_by_user(pairs_by_id, all_matches)
    return {uid for uid, n in counts.items() if n >= min_tournaments}


def build_leaderboard(min_games=3, top_n=3):
    """Rank every user by win percentage across all their decided matches (tiebreak: total
    wins), among users with at least `min_games` played - otherwise a single lucky win looks
    like a perfect record. Returns the top `top_n` as
    [{"user", "played", "wins", "win_pct", "championships"}, ...]."""
    users_by_id = {u["id"]: u for u in list_users()}
    pairs_by_id = {p["id"]: p for p in db_get("/rest/v1/padel_pairs?select=*")}
    all_matches = db_get("/rest/v1/padel_matches?select=*")

    stats = {uid: {"played": 0, "wins": 0, "championships": 0} for uid in users_by_id}

    for t in list_tournaments():
        pair = pairs_by_id.get(t.get("winner_pair_id"))
        if not pair:
            continue
        for uid in (pair.get("player1_id"), pair.get("player2_id")):
            if uid in stats:
                stats[uid]["championships"] += 1

    for m in all_matches:
        if m["winner_pair_id"] is None:
            continue
        for pid, is_winner in ((m["pair_a_id"], m["winner_pair_id"] == m["pair_a_id"]),
                                (m["pair_b_id"], m["winner_pair_id"] == m["pair_b_id"])):
            pair = pairs_by_id.get(pid)
            if not pair:
                continue
            for uid in (pair.get("player1_id"), pair.get("player2_id")):
                if uid in stats:
                    stats[uid]["played"] += 1
                    stats[uid]["wins"] += 1 if is_winner else 0

    eligible = home_eligible_user_ids(pairs_by_id, all_matches)
    leaderboard = [
        {"user": users_by_id[uid], "played": s["played"], "wins": s["wins"],
         "win_pct": s["wins"] / s["played"] * 100, "championships": s["championships"]}
        for uid, s in stats.items() if s["played"] >= min_games and uid in eligible
    ]
    leaderboard.sort(key=lambda r: (-r["win_pct"], -r["wins"]))
    return leaderboard[:top_n]


def build_predictors(top_n=3, min_predictions=1):
    """Rank voters by prediction accuracy across every tournament that ended with a winner.
    Voting stops on its own once a tournament starts, so a finished tournament counts even if
    the admin never clicked "reveal" on its poll (only per-voter totals are shown here, never
    who voted for whom). Voting has no login, so a voter's identity is just the free-text
    name they typed (case-insensitive, as in get_vote_by_name)."""
    stats = {}
    for t in list_tournaments():
        if not t.get("winner_pair_id"):
            continue
        for v in list_votes(t["id"]):
            key = v["voter_name"].strip().lower()
            s = stats.setdefault(key, {"name": v["voter_name"], "correct": 0, "total": 0})
            s["total"] += 1
            if v["pair_id"] == t["winner_pair_id"]:
                s["correct"] += 1

    predictors = [
        {"name": s["name"], "correct": s["correct"], "total": s["total"],
         "pct": s["correct"] / s["total"] * 100}
        for s in stats.values() if s["total"] >= min_predictions
    ]
    # most correct guesses first, so a single lucky 1/1 doesn't outrank someone at 4/6
    predictors.sort(key=lambda r: (-r["correct"], -r["pct"], r["name"]))
    return predictors[:top_n]


def build_match_histories():
    """Every eligible user's decided matches in chronological order, as a list of won/lost
    booleans. Matches don't record when they were played, so (tournament date, stage,
    match_index) is the best available stand-in for chronological order."""
    users_by_id = {u["id"]: u for u in list_users()}
    pairs_by_id = {p["id"]: p for p in db_get("/rest/v1/padel_pairs?select=*")}
    tournaments_by_id = {t["id"]: t for t in list_tournaments()}
    all_matches = db_get("/rest/v1/padel_matches?select=*")

    per_user = {uid: [] for uid in users_by_id}
    for m in all_matches:
        if m["winner_pair_id"] is None:
            continue
        t = tournaments_by_id.get(m["tournament_id"])
        if not t:
            continue
        for pid, is_winner in ((m["pair_a_id"], m["winner_pair_id"] == m["pair_a_id"]),
                                (m["pair_b_id"], m["winner_pair_id"] == m["pair_b_id"])):
            pair = pairs_by_id.get(pid)
            if not pair:
                continue
            for uid in (pair.get("player1_id"), pair.get("player2_id")):
                if uid in per_user:
                    per_user[uid].append((match_chrono_key(t["date"], m), is_winner))

    eligible = home_eligible_user_ids(pairs_by_id, all_matches)
    histories = {}
    for uid, matches in per_user.items():
        if uid in eligible:
            matches.sort(key=lambda mm: mm[0])
            histories[uid] = [won for _, won in matches]
    return users_by_id, histories


def current_streak(results):
    streak = 0
    for won in reversed(results):
        if not won:
            break
        streak += 1
    return streak


def longest_streak(results):
    best = run = 0
    for won in results:
        run = run + 1 if won else 0
        best = max(best, run)
    return best


def build_hot_streaks(top_n=3, min_streak=2):
    """Current active win streak per user - consecutive wins counting back from their most
    recent match."""
    users_by_id, histories = build_match_histories()
    streaks = [{"user": users_by_id[uid], "streak": current_streak(r)} for uid, r in histories.items()]
    streaks = [s for s in streaks if s["streak"] >= min_streak]
    streaks.sort(key=lambda r: (-r["streak"], r["user"]["username"]))
    return streaks[:top_n]


def build_longest_streaks(top_n=3, min_streak=2):
    """All-time longest run of consecutive match wins per user, carrying across tournaments
    (e.g. the last 4 matches of one tournament + the first 3 of the next = 7)."""
    users_by_id, histories = build_match_histories()
    streaks = []
    for uid, r in histories.items():
        best = longest_streak(r)
        if best >= min_streak:
            streaks.append({"user": users_by_id[uid], "streak": best, "active": current_streak(r) == best})
    streaks.sort(key=lambda r: (-r["streak"], r["user"]["username"]))
    return streaks[:top_n]


def build_rivalries(top_n=3, min_matches=2):
    """The player-vs-player matchups (as individuals, regardless of who their partner was
    each time) with the most head-to-head encounters - ranked by total matches, then by how
    close the record is (a tighter head-to-head reads as a "hotter" rivalry than a blowout)."""
    users_by_id = {u["id"]: u for u in list_users()}
    pairs_by_id = {p["id"]: p for p in db_get("/rest/v1/padel_pairs?select=*")}
    all_matches = db_get("/rest/v1/padel_matches?select=*")

    rivalries = {}
    for m in all_matches:
        if m["winner_pair_id"] is None:
            continue
        pair_a = pairs_by_id.get(m["pair_a_id"])
        pair_b = pairs_by_id.get(m["pair_b_id"])
        if not pair_a or not pair_b:
            continue
        a_players = [pid for pid in (pair_a.get("player1_id"), pair_a.get("player2_id")) if pid in users_by_id]
        b_players = [pid for pid in (pair_b.get("player1_id"), pair_b.get("player2_id")) if pid in users_by_id]
        winner_is_a = m["winner_pair_id"] == m["pair_a_id"]
        for ua in a_players:
            for ub in b_players:
                r = rivalries.setdefault(frozenset((ua, ub)), {"matches": 0, "wins": {}})
                r["matches"] += 1
                r["wins"][ua] = r["wins"].get(ua, 0)
                r["wins"][ub] = r["wins"].get(ub, 0)
                r["wins"][ua if winner_is_a else ub] += 1

    eligible = home_eligible_user_ids(pairs_by_id, all_matches)
    rivalry_rows = []
    for key, r in rivalries.items():
        if r["matches"] < min_matches or not key <= eligible:
            continue
        # frozenset iteration order is arbitrary (and can even change between server
        # restarts) - always put the head-to-head leader first so "X vs Y (3-0)" reads
        # unambiguously and consistently instead of flipping randomly on every deploy.
        ua, ub = tuple(key)
        wins_a, wins_b = r["wins"][ua], r["wins"][ub]
        if wins_a < wins_b or (wins_a == wins_b and users_by_id[ua]["username"] > users_by_id[ub]["username"]):
            ua, ub = ub, ua
            wins_a, wins_b = wins_b, wins_a
        rivalry_rows.append({
            "a": users_by_id[ua], "b": users_by_id[ub],
            "matches": r["matches"], "wins_a": wins_a, "wins_b": wins_b,
        })
    rivalry_rows.sort(key=lambda r: (-r["matches"], abs(r["wins_a"] - r["wins_b"])))
    return rivalry_rows[:top_n]


def build_profile_history(user_id):
    """One entry per tournament the user has a pair in: who their partner was, whether
    they were crowned champion, and every match their pair played with its result."""
    history = []
    for pair in list_pairs_for_user(user_id):
        tournament = get_tournament(pair["tournament_id"])
        if not tournament:
            continue
        partner_name = pair["player2_name"] if pair["player1_id"] == user_id else pair["player1_name"]
        pairs_by_id = {p["id"]: p for p in list_pairs(pair["tournament_id"])}

        my_matches = []
        for m in list_matches(pair["tournament_id"]):
            if m["pair_a_id"] != pair["id"] and m["pair_b_id"] != pair["id"]:
                continue
            opponent_id = m["pair_b_id"] if m["pair_a_id"] == pair["id"] else m["pair_a_id"]
            my_matches.append({
                "stage": m["stage"],
                "opponent": pairs_by_id.get(opponent_id),
                "score_a": m["score_a"], "score_b": m["score_b"],
                "played": m["winner_pair_id"] is not None,
                "won": (m["winner_pair_id"] == pair["id"]) if m["winner_pair_id"] else None,
            })
        my_matches.sort(key=lambda mm: STAGE_SORT_ORDER.get(mm["stage"], 99))

        history.append({
            "tournament": tournament,
            "partner_name": partner_name,
            "is_champion": tournament.get("winner_pair_id") == pair["id"],
            "matches": my_matches,
        })
    history.sort(key=lambda h: h["tournament"]["date"], reverse=True)
    return history


def build_player_profile_data(user_id):
    """Every decided match this user's pairs have played across all their tournaments,
    flattened for the /players stats & filter page (partner, opponent pair, tournament,
    result), plus a one-row-per-tournament summary used for the championship count."""
    matches = []
    tournaments_summary = []
    for pair in list_pairs_for_user(user_id):
        tournament = get_tournament(pair["tournament_id"])
        if not tournament:
            continue
        is_p1 = pair["player1_id"] == user_id
        partner_id = pair["player2_id"] if is_p1 else pair["player1_id"]
        partner_name = pair["player2_name"] if is_p1 else pair["player1_name"]
        pairs_by_id = {p["id"]: p for p in list_pairs(pair["tournament_id"])}

        tournaments_summary.append({
            "tournament": tournament,
            "is_champion": tournament.get("winner_pair_id") == pair["id"],
        })

        for m in list_matches(pair["tournament_id"]):
            if m["pair_a_id"] != pair["id"] and m["pair_b_id"] != pair["id"]:
                continue
            if m["winner_pair_id"] is None:
                continue
            opponent = pairs_by_id.get(m["pair_b_id"] if m["pair_a_id"] == pair["id"] else m["pair_a_id"])
            my_score = m["score_a"] if m["pair_a_id"] == pair["id"] else m["score_b"]
            opp_score = m["score_b"] if m["pair_a_id"] == pair["id"] else m["score_a"]
            matches.append({
                "tournament": tournament, "stage": m["stage"],
                "partner_id": partner_id, "partner_name": partner_name,
                "opponent": opponent, "my_score": my_score, "opp_score": opp_score,
                "won": m["winner_pair_id"] == pair["id"],
                "order": match_chrono_key(tournament["date"], m),
            })
    # newest first all the way down - inside a tournament too (the final on top, the first
    # group game at the bottom), so a streak can be read straight off the list
    matches.sort(key=lambda m: m["order"], reverse=True)
    return matches, tournaments_summary


def build_player_directory():
    """Maps every known player display-name to a padel_users id, so a free-text question
    can be resolved to a real player. Names come from padel_users.username (skipping
    email-style usernames) and from the player1_name/player2_name actually typed into
    padel_pairs, since the spelling used there occasionally differs from the account."""
    directory = {}
    for u in list_users():
        name = (u.get("username") or "").strip()
        if name and "@" not in name:
            directory[name] = u["id"]
    pairs = db_get("/rest/v1/padel_pairs?select=player1_id,player1_name,player2_id,player2_name")
    for p in pairs:
        for pid, pname in ((p.get("player1_id"), p.get("player1_name")), (p.get("player2_id"), p.get("player2_name"))):
            pname = (pname or "").strip()
            if pid and pname:
                directory.setdefault(pname, pid)
    return directory


def match_player_names(question, directory, cutoff=0.75, max_matches=4):
    """Finds every known player name that appears somewhere inside free-text `question`
    (fuzzy-matched over sliding windows of consecutive words, to tolerate a small typo like
    a swapped letter), so a comparison question ("X מול Y") picks up both players instead of
    just one. Short candidates (under 3 chars, e.g. a stray "לי") are skipped since they score
    misleadingly high against short names by pure chance. Greedily keeps the highest-scoring,
    non-overlapping, distinct-name matches. Returns a list of (name, user_id) pairs, best
    match first - empty if nothing scores above cutoff."""
    words = question.split()
    candidates = []
    for name in directory:
        window = len(name.split())
        for span in (window - 1, window, window + 1):
            if span < 1:
                continue
            for i in range(0, max(1, len(words) - span + 1)):
                candidate = " ".join(words[i:i + span])
                if len(candidate) < 3:
                    continue
                ratio = difflib.SequenceMatcher(None, candidate, name).ratio()
                if ratio >= cutoff:
                    candidates.append((ratio, i, i + span, name))
    candidates.sort(key=lambda c: -c[0])

    matches, used_names, occupied = [], set(), []
    for ratio, start, end, name in candidates:
        if name in used_names or any(start < oe and end > os for os, oe in occupied):
            continue
        matches.append((name, directory[name]))
        used_names.add(name)
        occupied.append((start, end))
        if len(matches) >= max_matches:
            break
    return matches


def build_player_stats_text(uid):
    """Flattens a player's full match history into a compact Hebrew text block, meant as
    grounding context handed to the model - every number in it traces back to a real row
    in padel_pairs/padel_matches, so the model has nothing to invent."""
    user = get_user_by_id(uid)
    if not user:
        return None
    matches, tournaments_summary = build_player_profile_data(uid)
    played = len(matches)
    wins = sum(1 for m in matches if m["won"])
    championships = sum(1 for t in tournaments_summary if t["is_champion"])

    by_partner = {}
    for m in matches:
        key = m["partner_name"] or "—"
        stats = by_partner.setdefault(key, [0, 0])
        stats[0] += 1
        stats[1] += 1 if m["won"] else 0
    partner_lines = [
        f"- {name}: {w}/{p} ניצחונות ({round(w / p * 100)}%)"
        for name, (p, w) in sorted(by_partner.items(), key=lambda kv: -kv[1][0])
    ]

    recent_lines = []
    for m in matches[:12]:
        opp = m["opponent"]
        opp_name = f"{opp['player1_name']} / {opp['player2_name']}" if opp else "?"
        result = "ניצחון" if m["won"] else "הפסד"
        recent_lines.append(
            f"- {m['tournament']['date']} ({m['tournament']['name']}), שותף/ה: {m['partner_name']}, "
            f"מול {opp_name}, {m['my_score']}-{m['opp_score']} — {result}"
        )

    lines = [
        f"שם השחקן/ית: {user['username']}",
        f"סה״כ משחקים: {played}, ניצחונות: {wins}, הפסדים: {played - wins}, "
        f"אחוז הצלחה: {round(wins / played * 100) if played else 0}%",
        f"טורנירים ששיחק/ה בהם: {len(tournaments_summary)}, אליפויות: {championships}",
        "פירוט לפי שותף/ה (ניצחונות/משחקים):",
        *(partner_lines or ["- אין עדיין מספיק משחקים"]),
        "המשחקים האחרונים (מהחדש לישן):",
        *(recent_lines or ["- אין עדיין משחקים"]),
    ]
    return "\n".join(lines)


def build_league_overview_text():
    """A leaderboard-style snapshot of the whole community - used as grounding context for
    a general question that doesn't name one specific player (e.g. "who would you want as
    a partner?"). Reuses the exact same builders the home page itself shows, just with a
    wider top_n, so nothing here is invented either."""
    leaderboard = build_leaderboard(min_games=3, top_n=15)
    hot = build_hot_streaks(top_n=5)
    longest = build_longest_streaks(top_n=5)
    rivalries = build_rivalries(top_n=5)

    lines = ["טבלת הדירוג (שחקנים עם 3+ משחקים, לפי אחוז הצלחה):"]
    lines += [
        f"- {r['user']['username']}: {r['wins']}/{r['played']} ניצחונות ({round(r['win_pct'])}%), "
        f"אליפויות: {r['championships']}"
        for r in leaderboard
    ] or ["- אין עדיין מספיק נתונים"]

    lines.append("רצפי ניצחונות פעילים כרגע:")
    lines += [f"- {s['user']['username']}: {s['streak']} ניצחונות רצופים" for s in hot] or ["- אין כרגע רצף פעיל"]

    lines.append("רצפי הניצחונות הארוכים ביותר מתמיד:")
    lines += [
        f"- {s['user']['username']}: {s['streak']} ({'פעיל כרגע' if s['active'] else 'בעבר'})"
        for s in longest
    ] or ["- אין נתונים"]

    lines.append("היריבויות הכי חמות (הכי הרבה פעמים ששיחקו אחד מול השני, ראש בראש):")
    lines += [
        f"- {r['a']['username']} מול {r['b']['username']}: {r['matches']} משחקים ({r['wins_a']}-{r['wins_b']})"
        for r in rivalries
    ] or ["- אין נתונים"]

    return "\n".join(lines)


PLAYER_ASK_SYSTEM_PROMPT = (
    "אתה הבוט החצוף אבל האוהב של קהילת הפאדל 'Premium Padel'. אתה עונה בעברית, בטון "
    "הומוריסטי וציני-חברי עם קצת פלפל וציקצוקים - כמו חבר שמרים עליך אבל אוהב אותך. בלי "
    "פוגענות אמיתית. ענה בקצרה: 2-4 משפטים, לכל היותר שני פסקאות קצרות, אימוג'ים בצמצום. "
    "למטה מופיע קונטקסט - נתוני שחקן/ית אחד/ת, נתוני כמה שחקנים (אם זו שאלת השוואה כמו "
    "'X מול Y'), או תמונת מצב כללית של הקהילה (למשל כשהשאלה כללית כמו 'את מי היית בוחר "
    "כשותף'). התבסס אך ורק על הנתונים שמופיעים שם - אל תמציא תוצאות, שמות או אירועים שלא "
    "מוזכרים בהם; אם ניתנו נתונים על כמה שחקנים, תענה בפועל על ההשוואה ביניהם. אם זו שאלה "
    "כללית, תן תשובה מבוססת על המספרים (למשל מי הכי הרבה ניצחונות/אליפויות) ותסביר בקצרה "
    "למה. אם השאלה לא נוגעת לפאדל או לקהילה בכלל, תגיד בקיצור שאתה פה רק לרכל על שחקני "
    "הקהילה."
)


@app.route("/players/ask", methods=["GET", "POST"])
@login_required
def players_ask():
    answer = None
    question = ""
    matched_name = None
    error = None

    if request.method == "POST":
        question = request.form.get("question", "").strip()
        if not question:
            flash("כתבו שאלה קודם 🙂", "error")
            return redirect(url_for("players_ask"))

        matched_players = match_player_names(question, build_player_directory())
        matched_name = " מול ".join(name for name, _ in matched_players) if matched_players else None
        if not ANTHROPIC_API_KEY:
            error = "הפיצ'ר הזה עדיין לא מופעל בשרת (חסר מפתח API) - דברו עם המנהל."
        else:
            try:
                if matched_players:
                    context = "\n\n".join(
                        f"נתוני השחקן/ית ({name}):\n{build_player_stats_text(uid)}"
                        for name, uid in matched_players
                    )
                else:
                    context = (
                        "לא זוהה שם שחקן/ית ספציפי בשאלה - הנה תמונת מצב כללית של הקהילה:\n"
                        + build_league_overview_text()
                    )
                answer = call_anthropic(PLAYER_ASK_SYSTEM_PROMPT, f"השאלה: {question}\n\n{context}")
            except Exception:
                error = "משהו התקלקל בדרך לקלוד. נסו שוב בעוד רגע."

    return render_template(
        "players_ask.html", question=question, answer=answer,
        matched_name=matched_name, error=error,
    )


@app.route("/")
@login_required
def index():
    return render_template(
        "home.html",
        leaderboard=build_leaderboard(),
        predictors=build_predictors(),
        hot_streaks=build_hot_streaks(),
        longest_streaks=build_longest_streaks(),
        rivalries=build_rivalries(),
    )


@app.route("/players/<pid>")
@login_required
def player_detail(pid):
    player = get_user_by_id(pid)
    if not player:
        return redirect(url_for("index"))

    all_matches, tournaments_summary = build_player_profile_data(pid)

    partners, opponents, tournaments = {}, {}, {}
    for m in all_matches:
        if m["partner_id"]:
            partners[m["partner_id"]] = m["partner_name"]
        if m["opponent"]:
            for oid, oname in (
                (m["opponent"]["player1_id"], m["opponent"]["player1_name"]),
                (m["opponent"]["player2_id"], m["opponent"]["player2_name"]),
            ):
                if oid and oid != pid:
                    opponents[oid] = oname
        tournaments[m["tournament"]["id"]] = m["tournament"]["name"]

    partner_filter = request.args.get("partner", "")
    opponent_filter = request.args.get("opponent", "")
    tournament_filter = request.args.get("tournament", "")

    matches = all_matches
    if partner_filter:
        matches = [m for m in matches if m["partner_id"] == partner_filter]
    if opponent_filter:
        matches = [
            m for m in matches
            if m["opponent"] and opponent_filter in (m["opponent"]["player1_id"], m["opponent"]["player2_id"])
        ]
    if tournament_filter:
        matches = [m for m in matches if m["tournament"]["id"] == tournament_filter]

    played = len(matches)
    wins = sum(1 for m in matches if m["won"])
    stats = {
        "played": played, "wins": wins, "losses": played - wins,
        "win_pct": round(wins / played * 100) if played else None,
        "tournaments_played": len(tournaments_summary),
        "championships": sum(1 for t in tournaments_summary if t["is_champion"]),
    }

    return render_template(
        "player_detail.html", player=player, matches=matches, stats=stats,
        partners=sorted(partners.items(), key=lambda kv: kv[1]),
        opponents=sorted(opponents.items(), key=lambda kv: kv[1]),
        tournaments=sorted(tournaments.items(), key=lambda kv: kv[1]),
        partner_filter=partner_filter, opponent_filter=opponent_filter, tournament_filter=tournament_filter,
    )


@app.route("/profile")
@login_required
def profile():
    user = get_user_by_id(session["user_id"])
    history = build_profile_history(user["id"])
    return render_template("profile.html", user=user, history=history)


@app.route("/profile/phone", methods=["POST"])
@login_required
def update_phone():
    phone = request.form.get("phone", "").strip()
    if not phone:
        flash("נא להזין מספר טלפון", "error")
    else:
        update_user(session["user_id"], {"phone": phone})
        flash("הטלפון עודכן בהצלחה", "success")
    return redirect(url_for("profile"))


@app.route("/profile/details", methods=["POST"])
@login_required
def update_profile_details():
    bio = request.form.get("bio", "").strip()[:280] or None
    play_side = request.form.get("play_side", "").strip() or None
    if play_side not in (None, "right", "left", "both"):
        flash("צד משחק לא תקין", "error")
    else:
        update_user(session["user_id"], {"bio": bio, "play_side": play_side})
        flash("הפרטים עודכנו", "success")
    return redirect(url_for("profile"))


@app.route("/profile/avatar", methods=["POST"])
@login_required
def update_avatar():
    file = request.files.get("avatar")
    if not file or not file.filename:
        flash("נא לבחור קובץ תמונה", "error")
        return redirect(url_for("profile"))
    url, error = upload_avatar(session["user_id"], file)
    if error:
        flash(error, "error")
    else:
        update_user(session["user_id"], {"avatar_url": url})
        flash("תמונת הפרופיל עודכנה", "success")
    return redirect(url_for("profile"))


@app.route("/profile/password", methods=["POST"])
@login_required
def update_password():
    current = request.form.get("current_password", "").strip()
    new = request.form.get("new_password", "").strip()
    confirm = request.form.get("confirm_password", "").strip()
    user = get_user_by_id(session["user_id"])
    if not check_password_hash(user["password_hash"], current):
        flash("הסיסמה הנוכחית שגויה", "error")
    elif not new or len(new) < 4:
        flash("סיסמה חדשה חייבת להכיל לפחות 4 תווים", "error")
    elif new != confirm:
        flash("הסיסמאות החדשות אינן תואמות", "error")
    else:
        update_user(session["user_id"], {"password_hash": generate_password_hash(new)})
        flash("הסיסמה עודכנה בהצלחה", "success")
    return redirect(url_for("profile"))


# ─── Dashboard & tournament creation ────────────────────────────────────────
@app.route("/tournaments")
@login_required
def tournaments_list():
    tournaments = list_tournaments()
    for t in tournaments:
        t["pairs_registered"] = len(list_pairs(t["id"]))
    return render_template("index.html", tournaments=tournaments)


def parse_price(raw):
    """Returns (price_or_None, error_message_or_None)."""
    raw = raw.strip()
    if not raw:
        return None, None
    try:
        price = float(raw)
    except ValueError:
        return None, "עלות לא תקינה"
    if price < 0:
        return None, "עלות לא יכולה להיות שלילית"
    return price, None


# pairs_count select value -> (pairs_count, groups_count, has_consolation). 8 and 16 pairs
# each have two layouts (8: 2 groups of 4, or a single round-robin group of 8; 16: 4 groups
# of 4, or 2 round-robin groups of 8 with a crossed semifinal), so pairs_count alone can't
# tell them apart - the engine already handles groups_count==2 generically (same crossover
# logic as the 8-pairs/2-groups case, just with 8-pair round robins instead of 4-pair ones).
# 10 pairs is a single round-robin group of 10 (9 rounds, 45 matches, no knockout).
# "8-cons" is the same 2-groups-of-4 layout as "8", but the two pairs that DON'T cross over
# to the semifinal (3rd/4th of each group) keep playing each other in their own round-robin
# "בית ניחומים" instead of being done for the day - see tournament_engine.consolation_matches.
TOURNAMENT_FORMATS = {
    "4": (4, 1, False),
    "6": (6, 1, False),
    "8": (8, 2, False),
    "8-cons": (8, 2, True),
    "8-1": (8, 1, False),
    "10": (10, 1, False),
    "12": (12, 4, False),
    "16": (16, 4, False),
    "16-2": (16, 2, False),
}


@app.route("/tournaments/new", methods=["GET", "POST"])
@admin_required
def tournament_new():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        date = request.form.get("date", "").strip()
        level = request.form.get("level", "").strip()
        format_key = request.form.get("pairs_count", "")
        game_target = request.form.get("game_target", "")
        about = request.form.get("about", "").strip() or None
        manager = request.form.get("manager", "").strip() or None
        location = request.form.get("location", "").strip() or None
        price, price_error = parse_price(request.form.get("price_per_player", ""))
        if not name or not date or not level:
            flash("נא למלא את כל השדות", "error")
        elif format_key not in TOURNAMENT_FORMATS:
            flash("יש לבחור כמות זוגות תקינה", "error")
        elif game_target not in ("4", "6", "8"):
            flash("יש לבחור משך משחק תקין", "error")
        elif price_error:
            flash(price_error, "error")
        else:
            pairs_count, groups_count, has_consolation = TOURNAMENT_FORMATS[format_key]
            t = create_tournament(name, date, level, pairs_count, groups_count, int(game_target),
                                   session["user_id"], price_per_player=price, about=about,
                                   manager=manager, location=location, has_consolation=has_consolation)
            return redirect(url_for("tournament_detail", tid=t["id"]))
    return render_template("tournament_new.html")


@app.route("/tournaments/<tid>/edit", methods=["GET", "POST"])
@admin_required
def tournament_edit(tid):
    tournament = get_tournament(tid)
    if not tournament:
        return redirect(url_for("index"))

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        date = request.form.get("date", "").strip()
        level = request.form.get("level", "").strip()
        price, price_error = parse_price(request.form.get("price_per_player", ""))

        if not name or not date or not level:
            flash("נא למלא את כל השדות", "error")
            return render_template("tournament_edit.html", tournament=tournament)
        if price_error:
            flash(price_error, "error")
            return render_template("tournament_edit.html", tournament=tournament)

        about = request.form.get("about", "").strip() or None
        manager = request.form.get("manager", "").strip() or None
        location = request.form.get("location", "").strip() or None
        updates = {"name": name, "date": date, "level": level, "price_per_player": price,
                   "about": about, "manager": manager, "location": location}

        if tournament["status"] in ("open", "full"):
            format_key = request.form.get("pairs_count", "")
            game_target = request.form.get("game_target", "")
            if format_key not in TOURNAMENT_FORMATS:
                flash("יש לבחור כמות זוגות תקינה", "error")
                return render_template("tournament_edit.html", tournament=tournament)
            if game_target not in ("4", "6", "8"):
                flash("יש לבחור משך משחק תקין", "error")
                return render_template("tournament_edit.html", tournament=tournament)
            pairs_count, groups_count, has_consolation = TOURNAMENT_FORMATS[format_key]
            current_pairs = len(list_pairs(tid))
            if pairs_count < current_pairs:
                flash(f"אי אפשר להקטין את כמות הזוגות מתחת ל-{current_pairs} (כבר רשומים)", "error")
                return render_template("tournament_edit.html", tournament=tournament)
            format_changed = (
                pairs_count != tournament["pairs_count"] or groups_count != tournament["groups_count"]
                or has_consolation != tournament.get("has_consolation", False)
            )
            updates["pairs_count"] = pairs_count
            updates["groups_count"] = groups_count
            updates["game_target"] = int(game_target)
            updates["has_consolation"] = has_consolation
            if tournament["status"] == "full" and format_changed:
                # the existing group-stage draw no longer matches the new format - undo it
                # and reopen registration for the added spots (maybe_run_draw below redraws
                # immediately if the new capacity happens to already be met)
                undo_draw(tid)
                updates["status"] = "open"

        update_tournament(tid, updates)
        tournament = get_tournament(tid)
        if tournament["status"] == "open":
            maybe_run_draw(tournament)
        flash("פרטי הטורניר עודכנו", "success")
        return redirect(url_for("tournament_detail", tid=tid))

    return render_template("tournament_edit.html", tournament=tournament)


@app.route("/tournaments/<tid>/delete", methods=["POST"])
@admin_required
def delete_tournament_route(tid):
    tournament = get_tournament(tid)
    if not tournament:
        return redirect(url_for("index"))
    delete_tournament(tid)
    flash(f"הטורניר '{tournament['name']}' נמחק", "success")
    return redirect(url_for("tournaments_list"))


@app.route("/admin/users/new", methods=["GET", "POST"])
@admin_required
def admin_user_new():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "").strip()
        is_admin = request.form.get("is_admin") == "on"
        if not username or not phone:
            flash("נא למלא שם משתמש וטלפון", "error")
        elif get_user_by_username(username):
            flash("שם המשתמש כבר תפוס", "error")
        else:
            generated = False
            if not password:
                password = "".join(random.choices(string.digits, k=6))
                generated = True
            create_user(username, phone, password, is_admin=is_admin)
            role = "אדמין" if is_admin else "משתמש"
            msg = f"נוצר {role} חדש: '{username}'"
            if generated:
                msg += f" עם סיסמה זמנית: {password}"
            flash(msg, "success")
            return redirect(url_for("admin_user_new"))
    return render_template("admin_user_new.html")


@app.route("/admin/users")
@admin_required
def admin_users():
    users = list_users()
    return render_template("admin_users.html", users=users)


@app.route("/admin/users/<uid>/edit", methods=["GET", "POST"])
@admin_required
def admin_user_edit(uid):
    user = get_user_by_id(uid)
    if not user:
        return redirect(url_for("admin_users"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "").strip()
        is_admin = request.form.get("is_admin") == "on"
        bio = request.form.get("bio", "").strip()[:280] or None
        play_side = request.form.get("play_side", "").strip() or None
        avatar_file = request.files.get("avatar")

        existing = get_user_by_username(username) if username else None
        if not username or not phone:
            flash("נא למלא שם משתמש וטלפון", "error")
        elif existing and existing["id"] != uid:
            flash("שם המשתמש כבר תפוס", "error")
        elif password and len(password) < 4:
            flash("סיסמה חדשה חייבת להכיל לפחות 4 תווים", "error")
        elif play_side not in (None, "right", "left", "both"):
            flash("צד משחק לא תקין", "error")
        elif uid == session["user_id"] and not is_admin:
            flash("אי אפשר להסיר הרשאת אדמין מעצמך", "error")
        else:
            avatar_url, avatar_error = (None, None)
            if avatar_file and avatar_file.filename:
                avatar_url, avatar_error = upload_avatar(uid, avatar_file)
            if avatar_error:
                flash(avatar_error, "error")
                return render_template("admin_user_edit.html", user=user)
            updates = {"username": username, "phone": phone, "is_admin": is_admin,
                       "bio": bio, "play_side": play_side}
            if avatar_url:
                updates["avatar_url"] = avatar_url
            if password:
                updates["password_hash"] = generate_password_hash(password)
            update_user(uid, updates)
            if uid == session["user_id"]:
                session["username"] = username
                session["is_admin"] = is_admin
            flash("הפרטים עודכנו בהצלחה", "success")
            return redirect(url_for("admin_users"))
        return render_template("admin_user_edit.html", user=user)

    return render_template("admin_user_edit.html", user=user)


@app.route("/admin/users/<uid>/password", methods=["POST"])
@admin_required
def admin_user_set_password(uid):
    user = get_user_by_id(uid)
    if not user:
        return redirect(url_for("admin_users"))
    password = request.form.get("password", "").strip()
    if len(password) < 4:
        flash("סיסמה חייבת להכיל לפחות 4 תווים", "error")
    else:
        update_user(uid, {"password_hash": generate_password_hash(password)})
        flash(f"הסיסמה של '{user['username']}' עודכנה", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<uid>/delete", methods=["POST"])
@admin_required
def admin_user_delete(uid):
    if uid == session["user_id"]:
        flash("אי אפשר למחוק את עצמך", "error")
        return redirect(url_for("admin_users"))
    user = get_user_by_id(uid)
    if not user:
        return redirect(url_for("admin_users"))
    delete_user(uid)
    flash(f"המשתמש '{user['username']}' נמחק", "success")
    return redirect(url_for("admin_users"))


# ─── Tournament detail, registration, draw, scoring ─────────────────────────
@app.route("/tournaments/<tid>")
@login_required
def tournament_detail(tid):
    tournament = get_tournament(tid)
    if not tournament:
        return redirect(url_for("index"))

    pairs = list_pairs(tid)
    pairs_by_id = {p["id"]: p for p in pairs}
    matches = list_matches(tid)
    videos = videos_by_match([m["id"] for m in matches])
    for m in matches:
        m["videos"] = videos.get(m["id"], [])
    user_id = session.get("user_id")

    already_in = pair_conflicts(pairs, user_id)
    spots_left = tournament["pairs_count"] - len(pairs)

    groups = {}
    if tournament["status"] in ("full", "in_progress", "completed"):
        for g in range(1, tournament["groups_count"] + 1):
            group_pairs = [p for p in pairs if p["group_number"] == g]
            group_pair_ids = [p["id"] for p in group_pairs]
            group_matches_all = [m for m in matches if m["stage"] == "group" and m["group_number"] == g]
            completed = [m for m in group_matches_all if m["winner_pair_id"]]
            # display order: matches still waiting on a result float to the top
            group_matches = sorted(group_matches_all, key=lambda m: (m["winner_pair_id"] is not None, m["match_index"]))
            tiebreak_matches = sorted(
                [m for m in matches if m["stage"] == "tiebreak" and m["group_number"] == g],
                key=lambda m: (m["winner_pair_id"] is not None, m["match_index"]),
            )
            tiebreak_winners = {
                frozenset((m["pair_a_id"], m["pair_b_id"])): m["winner_pair_id"]
                for m in tiebreak_matches if m["winner_pair_id"]
            }
            ranked_ids, stats = engine.compute_group_standings(group_pair_ids, completed, tiebreak_winners)

            unresolved_ties = []
            if len(completed) == len(group_matches) and group_matches:
                for bucket in engine.find_stat_ties(group_pair_ids, stats):
                    resolved = any(
                        engine.head_to_head_winner(a, b, completed) or frozenset((a, b)) in tiebreak_winners
                        for a in bucket for b in bucket if a != b
                    )
                    if not resolved:
                        unresolved_ties.append([pairs_by_id[pid] for pid in bucket])

            groups[g] = {
                "matches": group_matches,
                "tiebreak_matches": tiebreak_matches,
                "standings": [{"pair": pairs_by_id[pid], **stats[pid]} for pid in ranked_ids],
                "unresolved_ties": unresolved_ties,
            }

    consolation = None
    if tournament.get("has_consolation"):
        consolation_matches_all = [m for m in matches if m["stage"] == "consolation"]
        if consolation_matches_all:
            consolation_pair_ids = list({
                pid for m in consolation_matches_all for pid in (m["pair_a_id"], m["pair_b_id"])
            })
            completed = [m for m in consolation_matches_all if m["winner_pair_id"]]
            ranked_ids, stats = engine.compute_group_standings(consolation_pair_ids, completed)
            consolation = {
                "matches": sorted(consolation_matches_all, key=lambda m: (m["winner_pair_id"] is not None, m["match_index"])),
                "standings": [{"pair": pairs_by_id[pid], **stats[pid]} for pid in ranked_ids],
            }

    knockout_stages = []
    for stage in ("quarterfinal", "semifinal", "final"):
        stage_matches = [m for m in matches if m["stage"] == stage]
        if not stage_matches:
            continue
        matchups = []
        for idx in sorted(_matchups_by_index(stage_matches).keys()):
            rows = _matchups_by_index(stage_matches)[idx]
            legs = sorted([m for m in rows if m["round_number"] != 3], key=lambda m: m["round_number"] or 1)
            decider = next((m for m in rows if m["round_number"] == 3), None)
            needs_decider = (
                decider is None and len(legs) == 2
                and all(m["winner_pair_id"] for m in legs)
                and engine.resolve_matchup(legs[0]["pair_a_id"], legs[0]["pair_b_id"], legs) is None
            )
            resolved = engine.resolve_matchup(legs[0]["pair_a_id"], legs[0]["pair_b_id"], rows) is not None
            matchups.append({
                "match_index": idx, "legs": legs, "decider": decider, "needs_decider": needs_decider,
                "pair_a": pairs_by_id[legs[0]["pair_a_id"]], "pair_b": pairs_by_id[legs[0]["pair_b_id"]],
                "resolved": resolved,
            })
        # display order: matchups still waiting on a result float to the top
        matchups.sort(key=lambda mu: (mu["resolved"], mu["match_index"]))
        knockout_stages.append((stage, matchups))
    # most advanced stage first (e.g. semifinal above the now-historical group stage),
    # so the section that actually needs attention isn't buried below finished ones
    knockout_stages.reverse()

    winner_pair = pairs_by_id.get(tournament.get("winner_pair_id"))
    early_winner_id = (
        suggested_early_winner(tournament, matches, pairs)
        if tournament["status"] == "in_progress" and session.get("is_admin") else None
    )
    editable = editable_stages(tournament, matches)
    pending_stage = stage_pending_advance(tournament, matches)
    can_force_advance_group = (
        tournament["status"] == "in_progress" and group_stage_can_force_advance(tournament, matches)
    )

    # fetched regardless of tournament status (not just while status == 'full') so the admin
    # can still close out and reveal a poll they forgot about after the tournament moved on
    votes = list_votes(tid)
    vote_total = len(votes)
    vote_tally, vote_voters = {}, {}
    if tournament.get("votes_revealed"):
        for v in votes:
            vote_tally[v["pair_id"]] = vote_tally.get(v["pair_id"], 0) + 1
            vote_voters.setdefault(v["pair_id"], []).append(v["voter_name"])

    return render_template(
        "tournament_detail.html",
        tournament=tournament,
        pairs=pairs,
        pairs_by_id=pairs_by_id,
        already_in=already_in,
        spots_left=spots_left,
        groups=groups,
        consolation=consolation,
        knockout_stages=knockout_stages,
        winner_pair=winner_pair,
        editable_stages=editable,
        pending_stage=pending_stage,
        can_force_advance_group=can_force_advance_group,
        early_winner_id=early_winner_id,
        vote_tally=vote_tally,
        vote_voters=vote_voters,
        vote_total=vote_total,
    )


@app.route("/tournaments/<tid>/vote", methods=["GET", "POST"])
def tournament_vote(tid):
    """No login required - voting only asks for the person's name (see get_vote_by_name for
    how that's used to keep one vote per person) so anyone with the link can take part."""
    tournament = get_tournament(tid)
    if not tournament:
        return redirect(url_for("index"))

    pairs = list_pairs(tid)
    groups = vote_groups(tournament, pairs)
    cookie_key = f"pp_vote_{tid}"
    my_vote = None
    voted_id = request.cookies.get(cookie_key)
    if voted_id:
        my_vote = get_vote(voted_id)

    if request.method == "POST":
        if tournament["status"] != "full" or tournament.get("votes_revealed"):
            flash("ההצבעה סגורה", "error")
            return redirect(url_for("tournament_vote", tid=tid))
        voter_name = request.form.get("voter_name", "").strip()
        if len(voter_name) < 2:
            flash("יש להזין שם מלא", "error")
            return redirect(url_for("tournament_vote", tid=tid))

        picks = None
        if groups:
            # stage 1: 1st + 2nd in every group; stage 2: winner + runner-up, both from
            # the voter's own stage-1 picks
            picks = {"groups": {}}
            advancing = set()
            for g, gpairs in groups:
                ids = {p["id"] for p in gpairs}
                first = request.form.get(f"g{g}_first", "")
                second = request.form.get(f"g{g}_second", "")
                if first not in ids or second not in ids or first == second:
                    flash(f"יש לבחור מקום ראשון ומקום שני (שונים) בבית {g}", "error")
                    return redirect(url_for("tournament_vote", tid=tid))
                picks["groups"][str(g)] = {"first": first, "second": second}
                advancing.update((first, second))
            pair_id = request.form.get("winner", "")
            runner_up = request.form.get("runner_up", "")
            if pair_id not in advancing or runner_up not in advancing or pair_id == runner_up:
                flash("יש לבחור מנצח ומקום שני (שונים) מתוך הזוגות שבחרת בשלב הבתים", "error")
                return redirect(url_for("tournament_vote", tid=tid))
            picks["winner"], picks["runner_up"] = pair_id, runner_up
        else:
            pair_id = request.form.get("pair_id", "")
            if not any(p["id"] == pair_id for p in pairs):
                flash("יש לבחור זוג מהרשימה", "error")
                return redirect(url_for("tournament_vote", tid=tid))

        existing = my_vote or get_vote_by_name(tid, voter_name)
        try:
            cast_vote(tid, voter_name, pair_id, existing_vote_id=existing["id"] if existing else None,
                      picks=picks)
        except RuntimeError as e:
            if "picks" not in str(e):
                raise
            app.logger.error("padel_votes.picks column missing - run padel_setup.sql: %s", e)
            flash("ההצבעה לא נשמרה - חסר עדכון בבסיס הנתונים (padel_votes.picks). יש לפנות למנהל.", "error")
            return redirect(url_for("tournament_vote", tid=tid))
        if not existing:
            existing = get_vote_by_name(tid, voter_name)
        flash("ההצבעה נשמרה!", "success")
        resp = redirect(url_for("tournament_vote", tid=tid))
        resp.set_cookie(cookie_key, existing["id"], max_age=60 * 60 * 24 * 180)
        return resp

    tally, total_votes = {}, 0
    group_tally, final_tally, complete_votes = {}, {}, 0
    leaders = None
    pairs_by_id = {p["id"]: p for p in pairs}
    admin_preview = session.get("is_admin") and not tournament.get("votes_revealed")
    if tournament.get("votes_revealed") or admin_preview:
        votes = list_votes(tid)
        total_votes = len(votes)
        for v in votes:
            tally[v["pair_id"]] = tally.get(v["pair_id"], 0) + 1
        if groups:
            group_tally, final_tally, complete_votes = build_group_vote_tally(votes, groups)
            leaders = {
                "winner": vote_leaders(final_tally.get("winner", {}), pairs_by_id, total_votes),
                "runner_up": vote_leaders(final_tally.get("runner_up", {}), pairs_by_id, complete_votes),
                "groups": {
                    g: {
                        "first": vote_leaders(group_tally[g]["first"], pairs_by_id, complete_votes),
                        "second": vote_leaders(group_tally[g]["second"], pairs_by_id, complete_votes),
                    }
                    for g, _ in groups
                },
            }

    return render_template(
        "vote.html", tournament=tournament, pairs=pairs, my_vote=my_vote,
        tally=tally, total_votes=total_votes, groups=groups,
        pairs_by_id=pairs_by_id,
        my_picks=(my_vote or {}).get("picks") or {},
        group_tally=group_tally, final_tally=final_tally, complete_votes=complete_votes,
        leaders=leaders, admin_preview=admin_preview,
    )


@app.route("/tournaments/<tid>/vote/close", methods=["POST"])
@admin_required
def close_voting_route(tid):
    tournament = get_tournament(tid)
    if not tournament:
        return redirect(url_for("index"))
    close_voting(tid)
    flash("ההצבעה נסגרה והתוצאות פורסמו", "success")
    return redirect(url_for("tournament_vote", tid=tid))


@app.route("/survey", methods=["GET", "POST"])
def fun_survey():
    """No login required, same as the tournament vote - a free-text name is the only
    identity. One set of answers per person (by name), editable until an admin closes it."""
    state = get_survey_state()
    cookie_key = "pp_survey_name"
    my_name = unquote(request.cookies.get(cookie_key, ""))
    existing = get_survey_answers_by_name(my_name) if my_name else {}

    if request.method == "POST":
        if state.get("revealed"):
            flash("הסקר סגור", "error")
            return redirect(url_for("fun_survey"))
        respondent_name = request.form.get("respondent_name", "").strip()
        if len(respondent_name) < 2:
            flash("יש להזין שם מלא", "error")
            return redirect(url_for("fun_survey"))
        answers = {}
        for qkey, _ in FUN_SURVEY_QUESTIONS:
            val = request.form.get(qkey, "").strip()
            if len(val) < 2:
                flash("יש למלא תשובה לכל השאלות", "error")
                return redirect(url_for("fun_survey"))
            answers[qkey] = val

        submit_survey_answers(respondent_name, answers, get_survey_answers_by_name(respondent_name))
        flash("התשובות נשמרו!", "success")
        resp = redirect(url_for("fun_survey"))
        resp.set_cookie(cookie_key, quote(respondent_name), max_age=60 * 60 * 24 * 180)
        return resp

    # explicit user request: results are fully public, including who answered what and
    # any commentary folded into an embellished answer - same data admins see.
    breakdown = build_survey_admin_breakdown() if state.get("revealed") else {}
    return render_template(
        "survey.html", questions=FUN_SURVEY_QUESTIONS, state=state,
        my_name=my_name, existing=existing, breakdown=breakdown,
        insights=state.get("insights") if state.get("revealed") else None,
    )


@app.route("/survey/close", methods=["POST"])
@admin_required
def close_fun_survey_route():
    close_fun_survey()
    flash("הסקר נסגר והתוצאות פורסמו", "success")
    return redirect(url_for("fun_survey"))


@app.route("/survey/admin")
@admin_required
def fun_survey_admin():
    return render_template(
        "survey_admin.html", questions=FUN_SURVEY_QUESTIONS,
        breakdown=build_survey_admin_breakdown(),
        insights=get_survey_state().get("insights"),
    )


@app.route("/king-cross-vote", methods=["GET", "POST"])
def king_cross_vote():
    """No login required, same model as the tournament vote and fun survey - a free-text
    name is the only identity, one vote per person, editable until an admin closes it."""
    state = get_king_cross_state()
    cookie_key = "pp_king_cross_name"
    my_name = unquote(request.cookies.get(cookie_key, ""))
    my_vote = get_king_cross_vote_by_name(my_name) if my_name else None

    if request.method == "POST":
        if state.get("revealed"):
            flash("ההצבעה סגורה", "error")
            return redirect(url_for("king_cross_vote"))
        voter_name = request.form.get("voter_name", "").strip()
        if len(voter_name) < 2:
            flash("יש להזין שם מלא", "error")
            return redirect(url_for("king_cross_vote"))

        picks = {}
        for letter, names in KING_CROSS_GROUPS:
            field = f"group_{letter.lower()}_pick"
            val = request.form.get(field, "")
            if val not in names:
                flash(f"יש לבחור מנצח/ת מבית {letter}", "error")
                return redirect(url_for("king_cross_vote"))
            picks[field] = val

        ab_pick = request.form.get("semifinal_ab_pick", "")
        if ab_pick not in (picks["group_a_pick"], picks["group_b_pick"]):
            flash("יש לבחור מנצח/ת בין מנצחי בית A ובית B", "error")
            return redirect(url_for("king_cross_vote"))
        picks["semifinal_ab_pick"] = ab_pick

        cd_pick = request.form.get("semifinal_cd_pick", "")
        if cd_pick not in (picks["group_c_pick"], picks["group_d_pick"]):
            flash("יש לבחור מנצח/ת בין מנצחי בית C ובית D", "error")
            return redirect(url_for("king_cross_vote"))
        picks["semifinal_cd_pick"] = cd_pick

        existing = my_vote or get_king_cross_vote_by_name(voter_name)
        cast_king_cross_vote(voter_name, picks, existing_vote_id=existing["id"] if existing else None)
        if not existing:
            existing = get_king_cross_vote_by_name(voter_name)
        flash("ההצבעה נשמרה!", "success")
        resp = redirect(url_for("king_cross_vote"))
        resp.set_cookie(cookie_key, quote(voter_name), max_age=60 * 60 * 24 * 180)
        return resp

    if state.get("revealed"):
        group_breakdown, ab_breakdown, cd_breakdown = build_king_cross_breakdown()
    else:
        group_breakdown, ab_breakdown, cd_breakdown = [], [], []
    return render_template(
        "king_cross_vote.html", title=KING_CROSS_TITLE, groups=KING_CROSS_GROUPS,
        state=state, my_name=my_name, my_vote=my_vote,
        group_breakdown=group_breakdown, ab_breakdown=ab_breakdown, cd_breakdown=cd_breakdown,
    )


@app.route("/king-cross-vote/close", methods=["POST"])
@admin_required
def close_king_cross_route():
    close_king_cross()
    flash("ההצבעה נסגרה והתוצאות פורסמו", "success")
    return redirect(url_for("king_cross_vote"))


@app.route("/ofir-tournament")
def ofir_tournament():
    """No login required to view - a one-off hype/info page for אופיר עמרם's enlistment
    tournament (03.12.2026, פאדל גולף קיסריה), same open-access pattern as the
    Americano/king-cross pages. The entry list/seeding board lives on its own page
    (ofir_tournament_entry) reached via the "כניסה לטורניר" button here."""
    return render_template(
        "ofir_tournament.html",
        title=OFIR_TOURNAMENT_TITLE,
        date_label=OFIR_TOURNAMENT_DATE_LABEL,
        time_label=OFIR_TOURNAMENT_TIME_LABEL,
        datetime_iso=OFIR_TOURNAMENT_DATETIME_ISO,
        location=OFIR_TOURNAMENT_LOCATION,
        level=OFIR_TOURNAMENT_LEVEL,
        pairs_count=OFIR_TOURNAMENT_PAIRS,
        groups_count=OFIR_TOURNAMENT_GROUPS,
        prizes=OFIR_TOURNAMENT_PRIZES,
        perks=OFIR_TOURNAMENT_PERKS,
    )


@app.route("/ofir-tournament/videos")
def ofir_tournament_videos():
    """No login required to view - אופיר's video clips, on their own page (linked from a tile
    in the hype page's perks grid). Upload/delete below are admin-only."""
    return render_template(
        "ofir_tournament_videos.html", title=OFIR_TOURNAMENT_TITLE, videos=list_ofir_videos())


@app.route("/ofir-tournament/videos", methods=["POST"])
@admin_required
def add_ofir_video_route():
    file = request.files.get("video")
    if not file or not file.filename:
        flash("נא לבחור קובץ וידאו", "error")
        return redirect(url_for("ofir_tournament_videos"))
    url, error = upload_ofir_video(file)
    if error:
        flash(error, "error")
        return redirect(url_for("ofir_tournament_videos"))
    add_ofir_video(url)
    flash("הסרטון נוסף", "success")
    return redirect(url_for("ofir_tournament_videos"))


@app.route("/ofir-tournament/videos/<vid>/delete", methods=["POST"])
@admin_required
def delete_ofir_video_route(vid):
    delete_ofir_video(vid)
    return redirect(url_for("ofir_tournament_videos"))


@app.route("/ofir-tournament/entry")
def ofir_tournament_entry():
    """No login required to view - the 24-pair entry list and 6-house seeding board for
    אופיר עמרם's tournament. Admin manages it (add/delete/drag); everyone else sees it
    read-only."""
    pairs = list_ofir_pairs()
    for p in pairs:
        for num in (1, 2):
            key = f"player{num}_photo_url"
            if not p.get(key):
                fallback = ofir_static_player_photo(p.get(f"player{num}_name"))
                if fallback:
                    p[key] = fallback
    unassigned_pairs = [p for p in pairs if p["group_number"] is None]
    pairs_by_group = {}
    for p in pairs:
        if p["group_number"] is not None:
            pairs_by_group.setdefault(p["group_number"], []).append(p)
    return render_template(
        "ofir_tournament_entry.html",
        title=OFIR_TOURNAMENT_TITLE,
        pairs_count=OFIR_TOURNAMENT_PAIRS,
        groups_count=OFIR_TOURNAMENT_GROUPS,
        group_size=OFIR_TOURNAMENT_PAIRS // OFIR_TOURNAMENT_GROUPS,
        pairs=pairs,
        unassigned_pairs=unassigned_pairs,
        pairs_by_group=pairs_by_group,
    )


@app.route("/ofir-tournament/pairs", methods=["POST"])
@admin_required
def add_ofir_pair_route():
    player1_name = request.form.get("player1_name", "").strip()
    player2_name = request.form.get("player2_name", "").strip() or None
    if not player1_name:
        flash("יש להזין לפחות שם אחד לזוג", "error")
        return redirect(url_for("ofir_tournament_entry"))
    if len(list_ofir_pairs()) >= OFIR_TOURNAMENT_PAIRS:
        flash(f"כבר יש {OFIR_TOURNAMENT_PAIRS} זוגות ברשימה", "error")
        return redirect(url_for("ofir_tournament_entry"))
    add_ofir_pair(player1_name, player2_name)
    return redirect(url_for("ofir_tournament_entry"))


@app.route("/ofir-tournament/pairs/<pid>/delete", methods=["POST"])
@admin_required
def delete_ofir_pair_route(pid):
    delete_ofir_pair(pid)
    return redirect(url_for("ofir_tournament_entry"))


@app.route("/ofir-tournament/pairs/<pid>/edit", methods=["POST"])
@admin_required
def edit_ofir_pair_route(pid):
    player1_name = request.form.get("player1_name", "").strip()
    player2_name = request.form.get("player2_name", "").strip() or None
    if not player1_name:
        flash("יש להזין לפחות שם אחד לזוג", "error")
        return redirect(url_for("ofir_tournament_entry"))
    current = next((p for p in list_ofir_pairs() if str(p["id"]) == str(pid)), None)
    update_ofir_pair_names(pid, player1_name, player2_name)
    # a replaced player shouldn't keep the previous player's photo
    if current:
        for num, new_name in ((1, player1_name), (2, player2_name)):
            if (current.get(f"player{num}_name") or "") != (new_name or "") and current.get(f"player{num}_photo_url"):
                set_ofir_pair_photo(pid, num, None)
    return redirect(url_for("ofir_tournament_entry"))


@app.route("/ofir-tournament/pairs/<pid>/photo", methods=["POST"])
@admin_required
def upload_ofir_pair_photo_route(pid):
    player_num = request.form.get("player", "")
    if player_num not in ("1", "2"):
        flash("בחירת שחקן לא תקינה", "error")
        return redirect(url_for("ofir_tournament_entry"))
    file = request.files.get("photo")
    if not file or not file.filename:
        flash("נא לבחור קובץ תמונה", "error")
        return redirect(url_for("ofir_tournament_entry"))
    url, error = upload_ofir_photo(pid, player_num, file)
    if error:
        flash(error, "error")
        return redirect(url_for("ofir_tournament_entry"))
    set_ofir_pair_photo(pid, int(player_num), url)
    return redirect(url_for("ofir_tournament_entry"))


@app.route("/ofir-tournament/pairs/<pid>/assign", methods=["POST"])
@admin_required
def assign_ofir_pair_route(pid):
    """Moves a pair into a house (group_number 1..6) or back to the unassigned pool (empty
    group_number) - called both by the drag-and-drop board (fetch(), which follows this
    redirect and treats it as success) and by the plain <select> fallback (a normal form
    submit, which needs a real redirect, not JSON - the select is the one that works on
    touch/mobile, where native HTML5 drag-and-drop doesn't)."""
    raw = request.form.get("group_number", "").strip()
    group_number = None
    if raw:
        try:
            group_number = int(raw)
        except ValueError:
            flash("שיבוץ לא תקין", "error")
            return redirect(url_for("ofir_tournament_entry"))
        if not (1 <= group_number <= OFIR_TOURNAMENT_GROUPS):
            flash("שיבוץ לא תקין", "error")
            return redirect(url_for("ofir_tournament_entry"))
    assign_ofir_pair(pid, group_number)
    return redirect(url_for("ofir_tournament_entry"))


@app.route("/ofir-tournament/winner-vote", methods=["GET", "POST"])
def ofir_winner_vote():
    """No login required, same model as the king-cross vote - a free-text name is the only
    identity, one vote per person, editable until an admin closes it. Picks the pair expected
    to win the whole tournament (not a per-house/bracket prediction)."""
    state = get_ofir_winner_state()
    cookie_key = "pp_ofir_winner_name"
    my_name = unquote(request.cookies.get(cookie_key, ""))
    my_vote = get_ofir_winner_vote_by_name(my_name) if my_name else None

    pairs = list_ofir_pairs()
    pairs_by_id = {p["id"]: p for p in pairs}
    pairs_by_group = {}
    for p in pairs:
        if p["group_number"] is not None:
            pairs_by_group.setdefault(p["group_number"], []).append(p)

    if request.method == "POST":
        if state.get("revealed"):
            flash("ההצבעה סגורה", "error")
            return redirect(url_for("ofir_winner_vote"))
        voter_name = request.form.get("voter_name", "").strip()
        if len(voter_name) < 2:
            flash("יש להזין שם מלא", "error")
            return redirect(url_for("ofir_winner_vote"))
        pair_id = request.form.get("pair_id", "")
        if pair_id not in pairs_by_id:
            flash("יש לבחור זוג", "error")
            return redirect(url_for("ofir_winner_vote"))

        existing = my_vote or get_ofir_winner_vote_by_name(voter_name)
        cast_ofir_winner_vote(voter_name, pair_id, existing_vote_id=existing["id"] if existing else None)
        flash("ההצבעה נשמרה!", "success")
        resp = redirect(url_for("ofir_winner_vote"))
        resp.set_cookie(cookie_key, quote(voter_name), max_age=60 * 60 * 24 * 180)
        return resp

    admin_preview = session.get("is_admin") and not state.get("revealed")
    counts, total, leaders, ranked = {}, 0, [], []
    if state.get("revealed") or admin_preview:
        votes = list_ofir_winner_votes()
        counts, total, leaders = build_ofir_winner_tally(votes, pairs_by_id)
        if state.get("revealed"):
            ranked = build_ofir_winner_breakdown(votes, pairs_by_id)

    return render_template(
        "ofir_winner_vote.html", title=OFIR_TOURNAMENT_TITLE, state=state,
        my_name=my_name, my_vote=my_vote, pairs_by_group=pairs_by_group,
        groups_count=OFIR_TOURNAMENT_GROUPS, counts=counts, total=total, leaders=leaders,
        ranked=ranked, admin_preview=admin_preview,
    )


@app.route("/ofir-tournament/winner-vote/close", methods=["POST"])
@admin_required
def close_ofir_winner_vote_route():
    close_ofir_winner_vote()
    flash("ההצבעה נסגרה והתוצאות פורסמו", "success")
    return redirect(url_for("ofir_winner_vote"))


@app.route("/americano")
def americano():
    """No login required - anyone with the link can view the schedule/leaderboard and tap
    in a result, same open-access model as the vote/survey pages. Built for Eli's birthday
    mixer (05.11.2026). The redraw button (below) is admin-only."""
    schedule = get_americano_schedule()
    results = list_americano_results()
    wins = compute_americano_wins(schedule, results)
    leaderboard = sorted(
        ((name, count, "ימין" if name in AMERICANO_RIGHT else "שמאל") for name, count in wins.items()),
        key=lambda row: (-row[1], americano_tiebreak_rank(row[0]), row[0]),
    )
    decided = sum(1 for w in results.values() if w in ("a", "b"))
    total_matches = sum(len(rnd["matches"]) for rnd in schedule)
    results_by_key = {f"{r}-{c}": w for (r, c), w in results.items()}
    names = sorted(AMERICANO_LEFT + AMERICANO_RIGHT)
    return render_template(
        "americano.html", title=AMERICANO_TITLE, date_label=AMERICANO_DATE_LABEL,
        schedule=schedule, results=results_by_key, leaderboard=leaderboard, names=names, tiebreak=AMERICANO_TIEBREAK,
        decided=decided, total_matches=total_matches,
    )


@app.route("/americano/data")
def americano_data():
    """Polled by the page's own JS every few seconds so everyone's leaderboard and match
    buttons stay in sync without a full reload."""
    schedule = get_americano_schedule()
    results = list_americano_results()
    wins = compute_americano_wins(schedule, results)
    return jsonify({
        "results": {f"{r}-{c}": w for (r, c), w in results.items()},
        "wins": wins,
    })


@app.route("/americano/result", methods=["POST"])
def americano_result():
    round_number = request.form.get("round", type=int)
    court = request.form.get("court", type=int)
    winner = request.form.get("winner", "")
    schedule = get_americano_schedule()
    valid = winner in ("a", "b") and any(
        m["court"] == court for rnd in schedule if rnd["round"] == round_number for m in rnd["matches"]
    )
    if not valid:
        return jsonify({"ok": False, "error": "משחק לא תקין"}), 400
    set_americano_result(round_number, court, winner)
    results = list_americano_results()
    wins = compute_americano_wins(schedule, results)
    return jsonify({
        "ok": True,
        "results": {f"{r}-{c}": w for (r, c), w in results.items()},
        "wins": wins,
    })


@app.route("/americano/redraw", methods=["POST"])
@admin_required
def americano_redraw():
    redraw_americano()
    flash("הוגרל שיבוץ חדש והתוצאות אופסו", "success")
    return redirect(url_for("americano"))


@app.route("/americano/predict", methods=["GET", "POST"])
def americano_predict():
    """No login required - pick who you think will be the overall winner of tomorrow's
    Americano mixer. One vote per person (by name), editable until an admin closes it."""
    state = get_americano_predict_state()
    cookie_key = "pp_americano_predict_name"
    my_name = unquote(request.cookies.get(cookie_key, ""))
    my_vote = get_americano_prediction_by_name(my_name) if my_name else None

    if request.method == "POST":
        if state.get("revealed"):
            flash("ההצבעה סגורה", "error")
            return redirect(url_for("americano_predict"))
        voter_name = request.form.get("voter_name", "").strip()
        picked_names = [p for p in request.form.getlist("picked_names") if p]
        if len(voter_name) < 2:
            flash("יש להזין שם מלא", "error")
            return redirect(url_for("americano_predict"))
        all_names = AMERICANO_LEFT + AMERICANO_RIGHT
        if len(picked_names) != 2 or len(set(picked_names)) != 2 or any(p not in all_names for p in picked_names):
            flash("יש לבחור בדיוק שני שחקנים שונים", "error")
            return redirect(url_for("americano_predict"))
        existing = my_vote or get_americano_prediction_by_name(voter_name)
        cast_americano_prediction(voter_name, picked_names, existing_id=existing["id"] if existing else None)
        flash("ההצבעה נשמרה!", "success")
        resp = redirect(url_for("americano_predict"))
        resp.set_cookie(cookie_key, quote(voter_name), max_age=60 * 60 * 24 * 180)
        return resp

    breakdown = build_americano_predict_breakdown() if state.get("revealed") else []
    names = sorted(AMERICANO_LEFT + AMERICANO_RIGHT)
    vote_count = len(list_americano_predictions())
    return render_template(
        "americano_predict.html", title=AMERICANO_PREDICT_TITLE, names=names,
        state=state, my_name=my_name, my_vote=my_vote, breakdown=breakdown, vote_count=vote_count,
    )


@app.route("/americano/predict/close", methods=["POST"])
@admin_required
def close_americano_predict_route():
    close_americano_predict()
    flash("ההצבעה נסגרה והתוצאות פורסמו", "success")
    return redirect(url_for("americano_predict"))


@app.route("/tournaments/<tid>/register", methods=["POST"])
@login_required
def register_pair(tid):
    tournament = get_tournament(tid)
    if not tournament or tournament["status"] != "open":
        flash("ההרשמה לטורניר זה סגורה", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    pairs = list_pairs(tid)
    if len(pairs) >= tournament["pairs_count"]:
        flash("הטורניר מלא", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    user_id = session["user_id"]
    if pair_conflicts(pairs, user_id):
        flash("את/ה כבר רשום/ה לטורניר הזה", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    me = get_user_by_id(user_id)
    try:
        p2_id, p2_name, p2_phone = resolve_player_slot(request.form, "p2", allow_new=False)
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("tournament_detail", tid=tid))

    if pair_conflicts(pairs, p2_id):
        flash("השותף/ה שנבחר/ה כבר רשום/ה לטורניר הזה", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    create_pair(tid, user_id, me["username"], me["phone"], p2_id, p2_name, p2_phone, added_by=user_id)
    tournament = get_tournament(tid)
    maybe_run_draw(tournament)
    flash("נרשמתם לטורניר בהצלחה!", "success")
    return redirect(url_for("tournament_detail", tid=tid))


@app.route("/tournaments/<tid>/admin-add-pair", methods=["POST"])
@admin_required
def admin_add_pair(tid):
    tournament = get_tournament(tid)
    if not tournament or tournament["status"] != "open":
        flash("אי אפשר להוסיף זוגות לטורניר שאינו פתוח להרשמה", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    pairs = list_pairs(tid)
    if len(pairs) >= tournament["pairs_count"]:
        flash("הטורניר מלא", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    try:
        p1_id, p1_name, p1_phone = resolve_player_slot(request.form, "p1", allow_new=True)
        p2_id, p2_name, p2_phone = resolve_player_slot(request.form, "p2", allow_new=True)
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("tournament_detail", tid=tid))

    if pair_conflicts(pairs, p1_id, p2_id):
        flash("אחד המשתתפים כבר רשום לטורניר הזה", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    create_pair(tid, p1_id, p1_name, p1_phone, p2_id, p2_name, p2_phone, added_by=session["user_id"])
    tournament = get_tournament(tid)
    maybe_run_draw(tournament)
    flash("הזוג נוסף לטורניר", "success")
    return redirect(url_for("tournament_detail", tid=tid))


@app.route("/tournaments/<tid>/pairs/<pid>/edit", methods=["GET", "POST"])
@admin_required
def edit_pair(tid, pid):
    tournament = get_tournament(tid)
    pair = get_pair(pid)
    if not tournament or not pair or pair["tournament_id"] != tid:
        return redirect(url_for("tournament_detail", tid=tid))
    if tournament["status"] not in ("open", "full"):
        flash("אי אפשר לערוך זוג אחרי שהטורניר התחיל", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    if request.method == "POST":
        current_p1 = (pair["player1_id"], pair["player1_name"], pair["player1_phone"])
        current_p2 = (pair["player2_id"], pair["player2_name"], pair["player2_phone"])
        try:
            p1_id, p1_name, p1_phone = resolve_player_slot(request.form, "p1", allow_new=True, current=current_p1)
            p2_id, p2_name, p2_phone = resolve_player_slot(request.form, "p2", allow_new=True, current=current_p2)
        except ValueError as e:
            flash(str(e), "error")
            return render_template("pair_edit.html", tournament=tournament, pair=pair)

        other_pairs = [p for p in list_pairs(tid) if p["id"] != pid]
        if pair_conflicts(other_pairs, p1_id, p2_id):
            flash("אחד המשתתפים כבר רשום לטורניר הזה בזוג אחר", "error")
            return render_template("pair_edit.html", tournament=tournament, pair=pair)

        update_pair(pid, {
            "player1_id": p1_id, "player1_name": p1_name, "player1_phone": p1_phone,
            "player2_id": p2_id, "player2_name": p2_name, "player2_phone": p2_phone,
        })
        flash("הזוג עודכן", "success")
        return redirect(url_for("tournament_detail", tid=tid))

    return render_template("pair_edit.html", tournament=tournament, pair=pair)


@app.route("/tournaments/<tid>/pairs/<pid>/delete", methods=["POST"])
@admin_required
def delete_pair_route(tid, pid):
    tournament = get_tournament(tid)
    pair = get_pair(pid)
    if not tournament or not pair or pair["tournament_id"] != tid:
        return redirect(url_for("tournament_detail", tid=tid))
    if tournament["status"] not in ("open", "full"):
        flash("אי אפשר להסיר זוג אחרי שהטורניר התחיל", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    if tournament["status"] == "full":
        # the draw already happened - removing one pair breaks every group's round-robin,
        # so undo the whole draw (no scores exist yet, nothing real is lost) and reopen
        # registration. A fresh draw runs automatically once the tournament refills.
        undo_draw(tid)
        update_tournament_status(tid, "open")

    delete_pairs([pid])
    flash("הזוג הוסר מהטורניר", "success")
    return redirect(url_for("tournament_detail", tid=tid))


@app.route("/tournaments/<tid>/start", methods=["POST"])
@admin_required
def start_tournament(tid):
    tournament = get_tournament(tid)
    if tournament and tournament["status"] == "full":
        update_tournament_status(tid, "in_progress")
        flash("הטורניר התחיל!", "success")
    return redirect(url_for("tournament_detail", tid=tid))


@app.route("/tournaments/<tid>/finish", methods=["POST"])
@admin_required
def finish_tournament_early(tid):
    """Admin ends an in-progress tournament now, even with matches still unplayed. Recorded
    results stay exactly as they are; unplayed matches just stay without a result."""
    tournament = get_tournament(tid)
    if not tournament or tournament["status"] != "in_progress":
        flash("אפשר לסיים רק טורניר שנמצא בעיצומו", "error")
        return redirect(url_for("tournament_detail", tid=tid))
    winner = request.form.get("winner_pair_id") or None
    if winner and winner not in {p["id"] for p in list_pairs(tid)}:
        flash("הזוג שנבחר לא שייך לטורניר", "error")
        return redirect(url_for("tournament_detail", tid=tid))
    update_tournament_status(tid, "completed", winner_pair_id=winner)
    flash("הטורניר הסתיים", "success")
    return redirect(url_for("tournament_detail", tid=tid))


@app.route("/tournaments/<tid>/redraw", methods=["POST"])
def redraw_tournament(tid):
    if not can_redraw():
        return redirect(url_for("login_page"))
    tournament = get_tournament(tid)
    if not tournament or tournament["status"] != "full":
        flash("אפשר להגריל מחדש רק אחרי שהטורניר מלא ולפני שהוא התחיל", "error")
        return redirect(url_for("tournament_detail", tid=tid))
    undo_draw(tid)
    tournament = get_tournament(tid)
    maybe_run_draw(tournament)  # pairs are still at full capacity, so this reshuffles immediately
    flash("ההגרלה בוצעה מחדש", "success")
    return redirect(url_for("tournament_detail", tid=tid))


@app.route("/tournaments/<tid>/manual-draw", methods=["POST"])
@admin_required
def manual_draw_tournament(tid):
    """Let the admin override the (random) group draw with an explicit group per pair -
    e.g. to match a physical/manual draw done by hand with paper slips."""
    tournament = get_tournament(tid)
    if not tournament or tournament["status"] != "full":
        flash("אפשר לשבץ בתים ידנית רק אחרי שהטורניר מלא ולפני שהוא התחיל", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    pairs = list_pairs(tid)
    groups_count = tournament["groups_count"]
    group_size = len(pairs) // groups_count

    assignments = {}
    for p in pairs:
        try:
            g = int(request.form.get(f"group_{p['id']}", ""))
        except ValueError:
            g = None
        if g is None or not (1 <= g <= groups_count):
            flash("יש לשבץ כל זוג לבית תקין", "error")
            return redirect(url_for("tournament_detail", tid=tid))
        assignments[p["id"]] = g

    sizes = {g: 0 for g in range(1, groups_count + 1)}
    for g in assignments.values():
        sizes[g] += 1
    if any(count != group_size for count in sizes.values()):
        flash(f"כל בית צריך בדיוק {group_size} זוגות", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    undo_draw(tid)
    for pid, g in assignments.items():
        update_pair_group(pid, g)
    matches = engine.build_group_matches(assignments, groups_count)
    create_matches([
        {**m, "tournament_id": tid, "game_target": tournament["game_target"]}
        for m in matches
    ])
    flash("הבתים שובצו ידנית", "success")
    return redirect(url_for("tournament_detail", tid=tid))


@app.route("/tournaments/<tid>/advance-stage", methods=["POST"])
@admin_required
def advance_stage(tid):
    tournament = get_tournament(tid)
    if not tournament:
        return redirect(url_for("index"))
    game_target = request.form.get("game_target", "")
    games_per_matchup = request.form.get("games_per_matchup", "1")
    if game_target not in ("4", "6", "8"):
        flash("יש לבחור עד כמה games תקין", "error")
        return redirect(url_for("tournament_detail", tid=tid))
    if games_per_matchup not in ("1", "2"):
        flash("יש לבחור כמות משחקים תקינה", "error")
        return redirect(url_for("tournament_detail", tid=tid))
    matches = list_matches(tid)
    if stage_pending_advance(tournament, matches) is None:
        flash("אין שלב הממתין להתקדמות כרגע", "error")
        return redirect(url_for("tournament_detail", tid=tid))
    advance_to_next_stage(tournament, int(game_target), int(games_per_matchup))
    flash("השלב הבא נוצר!", "success")
    return redirect(url_for("tournament_detail", tid=tid))


@app.route("/tournaments/<tid>/force-advance-group", methods=["POST"])
@admin_required
def force_advance_group_route(tid):
    """Admin ends the group stage now, even with some matches still unplayed (e.g. the top 2
    in every group are already decided and the rest don't matter) - advances straight to the
    next (crossover) stage. Unplayed group matches stay without a result."""
    tournament = get_tournament(tid)
    if not tournament:
        return redirect(url_for("index"))
    matches = list_matches(tid)
    if not group_stage_can_force_advance(tournament, matches):
        flash("אין שלב בתים פתוח שאפשר לסיים ידנית כרגע", "error")
        return redirect(url_for("tournament_detail", tid=tid))
    game_target = request.form.get("game_target", "")
    games_per_matchup = request.form.get("games_per_matchup", "1")
    if game_target not in ("4", "6", "8"):
        flash("יש לבחור עד כמה games תקין", "error")
        return redirect(url_for("tournament_detail", tid=tid))
    if games_per_matchup not in ("1", "2"):
        flash("יש לבחור כמות משחקים תקינה", "error")
        return redirect(url_for("tournament_detail", tid=tid))
    force_advance_group_stage(tournament, int(game_target), int(games_per_matchup))
    flash("שלב הבתים הסתיים ועברנו לשלב הבא. המשחקים שלא שוחקו נשארו בלי תוצאה.", "success")
    return redirect(url_for("tournament_detail", tid=tid))


@app.route("/tournaments/<tid>/stages/<stage>/<int:match_index>/decider", methods=["POST"])
@admin_required
def create_matchup_decider(tid, stage, match_index):
    tournament = get_tournament(tid)
    if not tournament:
        return redirect(url_for("index"))
    matchup = [m for m in list_matches(tid) if m["stage"] == stage and m["match_index"] == match_index]
    if not matchup:
        return redirect(url_for("tournament_detail", tid=tid))
    if any(m["round_number"] == 3 for m in matchup):
        flash("כבר קיים משחק מכריע", "error")
        return redirect(url_for("tournament_detail", tid=tid))
    if engine.resolve_matchup(matchup[0]["pair_a_id"], matchup[0]["pair_b_id"], matchup) is not None:
        flash("הזוגיה הזו כבר הוכרעה", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    a, b = matchup[0]["pair_a_id"], matchup[0]["pair_b_id"]
    create_matches([{
        "tournament_id": tid, "stage": stage, "match_index": match_index, "round_number": 3,
        "pair_a_id": a, "pair_b_id": b, "game_target": matchup[0]["game_target"],
    }])
    flash("משחק מכריע נוצר — הזן/י את התוצאה כשהוא מסתיים", "success")
    return redirect(url_for("tournament_detail", tid=tid))


@app.route("/tournaments/<tid>/groups/<int:g>/tiebreak", methods=["POST"])
@admin_required
def create_tiebreak(tid, g):
    tournament = get_tournament(tid)
    if not tournament:
        return redirect(url_for("index"))
    pair_a_id = request.form.get("pair_a_id", "")
    pair_b_id = request.form.get("pair_b_id", "")
    if not pair_a_id or not pair_b_id or pair_a_id == pair_b_id:
        flash("יש לבחור שני זוגות שונים", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    matches = list_matches(tid)
    group_matches = [m for m in matches if m["stage"] == "group" and m["group_number"] == g]
    game_target = group_matches[0]["game_target"] if group_matches else tournament["game_target"]
    existing_tiebreaks = [m for m in matches if m["stage"] == "tiebreak" and m["group_number"] == g]

    create_matches([{
        "tournament_id": tid, "stage": "tiebreak", "group_number": g,
        "match_index": len(existing_tiebreaks),
        "pair_a_id": pair_a_id, "pair_b_id": pair_b_id, "game_target": game_target,
    }])
    flash("משחק טיי-ברייק נוצר — הזן/י את התוצאה כשהוא מסתיים", "success")
    return redirect(url_for("tournament_detail", tid=tid))


@app.route("/matches/<mid>/score", methods=["POST"])
def submit_score(mid):
    if not can_edit_scores():
        return redirect(url_for("login_page"))
    match = get_match(mid)
    if not match:
        return redirect(url_for("index"))
    tournament = get_tournament(match["tournament_id"])

    if match["winner_pair_id"] is not None:
        matches = list_matches(tournament["id"])
        editable = editable_stages(tournament, matches)
        is_editable = match["stage"] in editable or (match["stage"] == "tiebreak" and "group" in editable)
        if not is_editable:
            flash("אי אפשר לערוך תוצאה זו - השלב הבא כבר שוחק", "error")
            return redirect(url_for("tournament_detail", tid=tournament["id"]))

    try:
        score_a = int(request.form.get("score_a", ""))
        score_b = int(request.form.get("score_b", ""))
        if score_a < 0 or score_b < 0:
            raise ValueError
        winner = engine.score_winner(match["pair_a_id"], match["pair_b_id"], score_a, score_b)
    except ValueError:
        flash("תוצאה לא תקינה - אין תיקו בפאדל", "error")
        return redirect(url_for("tournament_detail", tid=tournament["id"]))

    update_match_score(mid, score_a, score_b, winner, stamp_time=match["winner_pair_id"] is None)
    tournament = get_tournament(tournament["id"])
    # a tiebreak match's result only matters as an input to the group standings
    recompute_stage = "group" if match["stage"] == "tiebreak" else match["stage"]
    recompute_from_stage(tournament, recompute_stage)
    return redirect(url_for("tournament_detail", tid=tournament["id"]))


@app.route("/matches/<mid>/reset", methods=["POST"])
def reset_score(mid):
    """Wipes a result entered by mistake: the match goes back to 'not played yet'. Same lock as
    editing - only while nothing downstream has been played. If the admin had already advanced
    to the next stage, its (still unplayed) matches are removed, since they were drawn from
    results that no longer stand; the advance button comes back once the stage is complete."""
    if not can_edit_scores():
        return redirect(url_for("login_page"))
    match = get_match(mid)
    if not match:
        return redirect(url_for("index"))
    tournament = get_tournament(match["tournament_id"])
    tid = tournament["id"]
    if tournament["status"] != "in_progress":
        flash("אפשר לאפס תוצאה רק בטורניר שעדיין רץ", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    matches = list_matches(tid)
    editable = editable_stages(tournament, matches)
    stage = "group" if match["stage"] == "tiebreak" else match["stage"]
    if stage not in editable:
        flash("אי אפשר לאפס תוצאה זו - השלב הבא כבר שוחק", "error")
        return redirect(url_for("tournament_detail", tid=tid))

    body = {"score_a": None, "score_b": None, "winner_pair_id": None, "scored_at": None}
    try:
        db_patch("padel_matches", f"id=eq.{mid}", body)
    except RuntimeError as e:
        if "scored_at" not in str(e):
            raise
        body.pop("scored_at")
        db_patch("padel_matches", f"id=eq.{mid}", body)

    order = stage_order_for(tournament)
    if stage in order and order.index(stage) + 1 < len(order):
        next_stage = order[order.index(stage) + 1]
        stale = [m for m in matches if m["stage"] == next_stage]
        if stale and not any(m["winner_pair_id"] for m in stale):
            delete_matches([m["id"] for m in stale])
    if stage == "group" and tournament.get("has_consolation"):
        stale_consolation = [m for m in matches if m["stage"] == "consolation"]
        if stale_consolation and not any(m["winner_pair_id"] for m in stale_consolation):
            delete_matches([m["id"] for m in stale_consolation])

    flash("התוצאה אופסה - המשחק חזר להיות 'טרם שוחק'", "success")
    return redirect(url_for("tournament_detail", tid=tid))


# ─── Voice score entry ──────────────────────────────────────────────────────
VOICE_SCORE_SYSTEM_PROMPT = (
    "You map a padel result (Hebrew, spoken and transcribed by speech recognition or typed, so "
    "names may be slightly misspelled or misheard) onto one match from a numbered list. Each match "
    "lists side A and side B with the two players of each pair. The speaker may name one or both "
    "pairs, any subset of the players, in any order, and may say who won or who lost. Prefer "
    "matches that have no result yet. Decide which side WON from the sentence's meaning (e.g. "
    "'X ניצחו 4:2 את Y' or 'Y הפסידו ל-X 2:4' both mean X won) - the side order in the list "
    "has nothing to do with who won. "
    "Reply with JSON only, no prose: "
    '{\"match\": <number or null>, \"winner\": \"A\" or \"B\" or null, '
    '\"winner_games\": <int or null>, \"loser_games\": <int or null>, '
    '\"note\": \"<short Hebrew explanation, only when match is null or something is unclear>\"}. '
    "winner_games is the winning pair's games and loser_games the losing pair's games. Use null "
    "for match if no listed match fits, or if two matches fit equally well."
)


_WIN_WORDS = ("ניצח", "גבר")
_LOSE_WORDS = ("הפסיד",)
_NAME_PREFIXES = ("", "ו", "ל", "ול", "מ", "ומ", "ש")


def _name_tokens(pair):
    """First word of each player's name - what people actually say out loud."""
    return {(n or "").split()[0] for n in (pair.get("player1_name"), pair.get("player2_name")) if (n or "").split()}


def _voice_winner_from_text(text, pair_a, pair_b):
    """Deterministic check of who won, for the plain sentence shapes 'X ניצחו ... את Y' and
    'X הפסידו ... ל-Y': returns 'A', 'B' or None when the sentence isn't clear-cut (names not
    heard exactly, a name shared by both sides, object-first wording...). Used to overrule the
    model, so a result can never land on the wrong side because of the order the match is listed in."""
    words = [w.strip(".,!?\"'״׳:;()") for w in re.split(r"[\s\-–־]+", text)]
    names_a, names_b = _name_tokens(pair_a), _name_tokens(pair_b)
    shared = names_a & names_b

    def side_of(word):
        hits = {side for side, names in (("A", names_a), ("B", names_b))
                for n in names - shared for pre in _NAME_PREFIXES if word == pre + n}
        return hits.pop() if len(hits) == 1 else None

    verb_idx, verb_wins = None, None
    for i, w in enumerate(words):
        if any(v in w for v in _WIN_WORDS + _LOSE_WORDS):
            if verb_idx is not None:
                return None  # more than one verb - not a simple sentence
            verb_idx, verb_wins = i, any(v in w for v in _WIN_WORDS)
    if verb_idx is None or "את" in words[:verb_idx]:
        return None
    before = {side_of(w) for w in words[:verb_idx]} - {None}
    after = {side_of(w) for w in words[verb_idx + 1:]} - {None}
    # only the subject may be named ("גל ורביב ניצחו 4:1"); if the other side is named too it
    # must be a different side
    if len(before) != 1 or len(after) > 1 or before == after:
        return None
    subject = before.pop()
    if verb_wins:
        return subject
    return "B" if subject == "A" else "A"


def _voice_scores(parsed, text, pair_a, pair_b):
    """Turns the model's winner/games answer into (score_a, score_b) for the match's own sides.
    The winner always gets the higher number, whichever order the two numbers were said in."""
    winner = _voice_winner_from_text(text, pair_a, pair_b) or parsed.get("winner")
    wg, lg = parsed.get("winner_games"), parsed.get("loser_games")
    if winner not in ("A", "B") or not isinstance(wg, int) or not isinstance(lg, int) or wg == lg:
        return None, None
    high, low = max(wg, lg), min(wg, lg)
    return (high, low) if winner == "A" else (low, high)


def _voice_score_candidates(tournament, matches, pairs_by_id):
    """Matches whose score can be entered or edited right now, unscored ones first."""
    editable = editable_stages(tournament, matches)
    cands = [
        m for m in matches
        if (m["stage"] in editable or (m["stage"] == "tiebreak" and "group" in editable))
        and m["pair_a_id"] in pairs_by_id and m["pair_b_id"] in pairs_by_id
    ]
    cands.sort(key=lambda m: (m["winner_pair_id"] is not None, STAGE_SORT_ORDER.get(m["stage"], 99),
                              m.get("group_number") or 0, m["match_index"], m.get("round_number") or 0))
    return cands


def _voice_match_label(m):
    if m["stage"] == "group":
        label = f"בית {m.get('group_number')}"
    elif m["stage"] == "tiebreak":
        label = f"שובר שוויון · בית {m.get('group_number')}"
    else:
        label = STAGE_LABELS.get(m["stage"], m["stage"])
        rn = m.get("round_number")
        if rn == 3:
            label += " · משחק מכריע"
        elif rn == 2:
            label += " · משחק 2"
    return label


def _parse_json_reply(text):
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON in reply")
    return json.loads(text[start:end + 1])


@app.route("/tournaments/<tid>/voice-score", methods=["POST"])
@admin_required
def voice_score_parse(tid):
    """Takes the transcribed sentence, asks Claude which open match it describes and with what
    score, and returns that for the admin to confirm. Nothing is saved here - the confirm
    button posts to the regular submit_score route, so all the usual validation applies."""
    tournament = get_tournament(tid)
    if not tournament or tournament["status"] != "in_progress":
        return jsonify(ok=False, error="אפשר להקליט תוצאה רק בטורניר שכבר התחיל")
    text = ((request.get_json(silent=True) or {}).get("text") or "").strip()
    if not text:
        return jsonify(ok=False, error="לא נקלט טקסט - נסו שוב")
    if not ANTHROPIC_API_KEY:
        return jsonify(ok=False, error="הפיצ'ר לא מופעל בשרת (חסר מפתח API)")

    pairs_by_id = {p["id"]: p for p in list_pairs(tid)}
    cands = _voice_score_candidates(tournament, list_matches(tid), pairs_by_id)
    if not cands:
        return jsonify(ok=False, error="אין כרגע משחקים פתוחים להזנת תוצאה")

    lines = []
    for i, m in enumerate(cands, 1):
        a, b = pairs_by_id[m["pair_a_id"]], pairs_by_id[m["pair_b_id"]]
        status = (f"already scored {m['score_a']}:{m['score_b']}" if m["winner_pair_id"] else "no result yet")
        lines.append(f"{i}. [{_voice_match_label(m)}] A: {a['player1_name']} + {a['player2_name']} | "
                     f"B: {b['player1_name']} + {b['player2_name']} | {status}")
    try:
        reply = call_anthropic(VOICE_SCORE_SYSTEM_PROMPT,
                               "Matches:\n" + "\n".join(lines) + f"\n\nSpoken: {text}", max_tokens=300)
        parsed = _parse_json_reply(reply)
    except Exception:
        return jsonify(ok=False, error="משהו התקלקל בדרך לקלוד. נסו שוב בעוד רגע.")

    idx = parsed.get("match")
    if not isinstance(idx, int) or not 1 <= idx <= len(cands):
        return jsonify(ok=False, error=parsed.get("note") or "לא הצלחתי לזהות את המשחק - נסו לומר את שמות שני הזוגות")
    m = cands[idx - 1]
    a, b = pairs_by_id[m["pair_a_id"]], pairs_by_id[m["pair_b_id"]]
    score_a, score_b = _voice_scores(parsed, text, a, b)
    return jsonify(
        ok=True,
        match_id=m["id"],
        action=url_for("submit_score", mid=m["id"]),
        label=_voice_match_label(m),
        pair_a=f"{a['player1_name']} / {a['player2_name']}",
        pair_b=f"{b['player1_name']} / {b['player2_name']}",
        score_a=score_a,
        score_b=score_b,
        existing=f"{m['score_a']} : {m['score_b']}" if m["winner_pair_id"] else None,
        note=parsed.get("note") or "",
    )


@app.route("/matches/<mid>/videos", methods=["POST"])
@admin_required
def add_match_video_route(mid):
    match = get_match(mid)
    if not match:
        return redirect(url_for("index"))

    video_url = request.form.get("video_url", "").strip()
    if not video_url or not ("youtube.com/" in video_url or "youtu.be/" in video_url):
        flash("זה לא נראה כמו קישור YouTube תקין", "error")
        return redirect(url_for("tournament_detail", tid=match["tournament_id"]))

    add_match_video(mid, video_url, session.get("user_id"))
    return redirect(url_for("tournament_detail", tid=match["tournament_id"]))


@app.route("/videos/<vid>/delete", methods=["POST"])
@admin_required
def delete_match_video_route(vid):
    video = get_match_video(vid)
    if not video:
        return redirect(url_for("index"))
    match = get_match(video["match_id"])
    delete_match_video(vid)
    return redirect(url_for("tournament_detail", tid=match["tournament_id"]))


@app.route("/api/users/search")
@login_required
def api_users_search():
    q = request.args.get("q", "").strip()
    if len(q) < 2:
        return jsonify([])
    return jsonify(search_users(q, exclude_ids=(session.get("user_id"),)))


@app.route("/health")
def health():
    return "ok"


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG") == "1")
