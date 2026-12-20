#!/usr/bin/env python3
"""ComfyUI image gallery. Stdlib + optional Pillow for thumbnails.
Listens on GALLERY_HOST:GALLERY_PORT (default 127.0.0.1:8090),
typically behind a reverse proxy. Run setup.py once before first start."""
import base64, copy, shutil, subprocess, concurrent.futures, hashlib, html, hmac, io, ipaddress, json, os, re, secrets, struct, tempfile, threading, time, urllib.parse, urllib.request, urllib.error, zipfile, zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http import cookies

import edit_tools

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
except Exception:
    Image = ImageDraw = ImageFilter = ImageFont = None

import ai_tagging
import semantic as semantic_mod

BASE = os.path.dirname(os.path.abspath(__file__))
import sys as _sys
if BASE not in _sys.path: _sys.path.insert(0, BASE)
import jobs as jobs_mod
import replicate as replicate_mod
# Build stamp, kept in sync with <meta name="gallery-build"> in
# static/index.html. The settings page compares the two: static files
# are served from disk, so after an update that forgot to restart the
# process the page is new but this backend is old, and newer endpoints
# (e.g. /api/change-password) answer a bare 404 "not found". The
# comparison turns that into an explicit "restart the service" hint.
BUILD = "2026-12-19.9"
DATA = os.path.join(BASE, "data")
THUMBS = os.path.join(BASE, "thumbs")
PREVIEWS = os.path.join(BASE, "previews")
INDEX = os.path.join(BASE, "index.json")
CONFIG = os.path.join(BASE, "config.json")
PACKAGES = os.path.join(BASE, "packages")
PKG_CACHE = os.path.join(PACKAGES, "cache")
PKG_INDEX = os.path.join(BASE, "packages.json")
AI_CONFIG = os.path.join(BASE, "ai_config.json")
SOURCES_FILE = os.path.join(BASE, "comfyui_sources.json")
CANDIDATES_FILE = os.path.join(BASE, "comfyui_candidates.json")
REFRESH_FILE = os.path.join(BASE, "refresh_state.json")
TRASH = os.path.join(BASE, "trash")
BACKUP_STATUS = os.path.join(BASE, "backup_status.json")
PROMPT_FAVS = os.path.join(BASE, "prompt_favs.json")
SHARES_FILE = os.path.join(BASE, "shares.json")
GITHUB_CONFIG = os.path.join(BASE, "github_config.json")
SESSIONS_FILE = os.path.join(BASE, "sessions.json")
LOGIN_GUARD_FILE = os.path.join(BASE, "login_guard.json")
LFS_LEDGER = os.path.join(BASE, "lfs_ledger.json")
LFS_CACHE = os.path.join(BASE, "lfs_cache")
ENC_KEY_FILE = os.path.join(BASE, "encryption_key.json")
FILEBASE_CONFIG = os.path.join(BASE, "filebase_config.json")
FILEBASE_STATE = os.path.join(BASE, "filebase_state.json")
TIGRIS_CONFIG = os.path.join(BASE, "tigris_config.json")
TIGRIS_STATE = os.path.join(BASE, "tigris_state.json")
QUARK_CONFIG = os.path.join(BASE, "quark_config.json")
QUARK_STATE = os.path.join(BASE, "quark_state.json")
API_KEYS_FILE = os.path.join(BASE, "api_keys.json")
PREFERENCES_FILE = os.path.join(BASE, "preferences.json")
FAVORITE_GROUPS_FILE = os.path.join(BASE, "favorite_groups.json")
EMBEDDINGS_FILE = os.path.join(BASE, "embeddings.json")

# Gallery dates (ingest date, Quark date subfolders) follow the
# user's timezone, not the server's: altare runs UTC, so images
# ingested 00:00-08:00 CST were filed under the previous day and a
# 16-image sync split 8/8 across two date folders (2026-12-18 bug).
try:
    from zoneinfo import ZoneInfo
    GALLERY_TZ = ZoneInfo(os.environ.get("GALLERY_TIMEZONE",
                                         "Asia/Shanghai"))
except Exception:
    import datetime as _dt
    GALLERY_TZ = _dt.timezone(_dt.timedelta(hours=8))

def gallery_date(ts=None):
    """YYYY-MM-DD in the gallery timezone for an epoch timestamp."""
    import datetime as _dt
    return _dt.datetime.fromtimestamp(
        ts or time.time(), GALLERY_TZ).strftime("%Y-%m-%d")
JOBS_FILE = os.path.join(BASE, "jobs.json")
QUOTA_BYTES = 15 * 1024**3
TRASH_KEEP_DAYS = 30
os.makedirs(DATA, exist_ok=True)
os.makedirs(THUMBS, exist_ok=True)
os.makedirs(PREVIEWS, exist_ok=True)
os.makedirs(PACKAGES, exist_ok=True)
os.makedirs(TRASH, exist_ok=True)
os.makedirs(LFS_CACHE, exist_ok=True)
INDEX_LOCK = threading.Lock()
REFRESH_LOCK = threading.Lock()
SHARES_LOCK = threading.Lock()

def load_json(p, default):
    # Retry transient read failures: on Windows, opening a file while
    # another thread os.replace()s it (save_index) can raise
    # PermissionError, and a torn read can fail JSON parsing. Returning
    # the default (e.g. [] for the image index) in that instant made
    # the gallery briefly report zero images until the next refresh.
    for attempt in range(6):
        try:
            with open(p, encoding="utf-8") as f: return json.load(f)
        except FileNotFoundError:
            return default
        except Exception:
            if attempt == 5:
                return default
            time.sleep(0.05 * (attempt + 1))

CFG = load_json(CONFIG, {})

def save_index(items):
    tmp = INDEX + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f: json.dump(items, f, ensure_ascii=False)
    os.replace(tmp, INDEX)

def migrate_evaluation(items):
    """旧备注 -> 评价 + 新备注 (2026-12-18.3). An item without an
    "evaluation" key predates the split: its note was the user's own
    备注， which becomes 评价， and the new 备注 starts empty (AI tagging
    writes there). Items that already carry "evaluation" (even empty)
    are migrated/new and left untouched, so this is idempotent and
    never overwrites either field. Caller holds INDEX_LOCK and saves
    when True is returned."""
    changed = False
    for i in items:
        if not isinstance(i, dict) or "evaluation" in i:
            continue
        old = i.get("note")
        i["evaluation"] = old if isinstance(old, str) else ""
        i["note"] = ""
        changed = True
    return changed

def save_private_json(path, obj):
    """Atomic write with mode 600 (secrets / session state)."""
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)
    try: os.chmod(path, 0o600)
    except OSError: pass

PREFS_LOCK = threading.Lock()
def load_preferences():
    d = load_json(PREFERENCES_FILE, {})
    if not isinstance(d, dict): d = {}
    theme = d.get("theme") if d.get("theme") in (
        "system", "light", "dark") else None
    density = d.get("density") if d.get("density") in (
        "comfortable", "compact") else None
    return {"theme": theme, "density": density}

def save_preferences(theme, density):
    if theme not in ("system", "light", "dark"):
        raise ValueError("theme")
    if density not in ("comfortable", "compact"):
        raise ValueError("density")
    with PREFS_LOCK:
        save_private_json(PREFERENCES_FILE,
                          {"theme": theme, "density": density})
    return {"theme": theme, "density": density}

def valid_rating(v):
    """Star rating: int 0-5 (0 = unrated). bool is an int subclass,
    reject it explicitly; anything else -> None (invalid)."""
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v if 0 <= v <= 5 else None

def rating_of(item):
    r = valid_rating(item.get("rating"))
    return r if r is not None else 0

def hash_secret(salt, secret):
    # Legacy fast hash. Still used for the upload token only: that token
    # is 43 chars of randomness, so preimage resistance of sha256 is
    # enough and a slow KDF would just tax every puller request. The
    # human password uses PBKDF2 below (migrated on next login).
    return hashlib.sha256((salt + secret).encode()).hexdigest()

# ---- password hashing: PBKDF2-HMAC-SHA256, transparent migration ----
PBKDF2_ITERATIONS = 600_000  # OWASP recommendation for HMAC-SHA256

def _pbkdf2_encode(secret):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", secret.encode(), salt,
                             PBKDF2_ITERATIONS)
    return "pbkdf2_sha256$%d$%s$%s" % (
        PBKDF2_ITERATIONS,
        base64.b64encode(salt).decode(), base64.b64encode(dk).decode())

def _pbkdf2_verify(secret, encoded):
    try:
        algo, iters, salt_b64, dk_b64 = encoded.split("$")
        if algo != "pbkdf2_sha256": return False
        dk = hashlib.pbkdf2_hmac("sha256", secret.encode(),
                                 base64.b64decode(salt_b64), int(iters))
        return hmac.compare_digest(dk, base64.b64decode(dk_b64))
    except Exception:
        return False

def verify_password(pw):
    """Verify against PBKDF2 hash; a legacy sha256 hash that matches is
    transparently upgraded (and the fast hash removed) so the user's
    password keeps working with no reset."""
    encoded = CFG.get("password_hash_v2", "")
    if encoded:
        return _pbkdf2_verify(pw, encoded)
    legacy = CFG.get("password_hash", "")
    if legacy and hmac.compare_digest(
            hash_secret(CFG.get("salt", ""), pw), legacy):
        CFG["password_hash_v2"] = _pbkdf2_encode(pw)
        CFG.pop("password_hash", None)
        try: save_private_json(CONFIG, CFG)
        except OSError: pass  # login still succeeds; retry next time
        return True
    return False

PASSWORD_MIN_LEN = 8
PASSWORD_MAX_LEN = 256
_password_lock = threading.Lock()

def change_password(current_pw, new_pw):
    """Verify the current password and persist a new PBKDF2 hash.

    Returns "ok", "wrong" (current password mismatch) or "error"
    (could not persist; in-memory config rolled back so the old
    password keeps working). The plaintext is never stored or
    logged. Serialized so two concurrent changes cannot both pass
    verification against the same old password."""
    with _password_lock:
        if not verify_password(current_pw):
            return "wrong"
        old_v2 = CFG.get("password_hash_v2")
        old_legacy = CFG.get("password_hash")
        CFG["password_hash_v2"] = _pbkdf2_encode(new_pw)
        CFG.pop("password_hash", None)
        try:
            save_private_json(CONFIG, CFG)
        except OSError:
            if old_v2 is None:
                CFG.pop("password_hash_v2", None)
            else:
                CFG["password_hash_v2"] = old_v2
            if old_legacy is not None:
                CFG["password_hash"] = old_legacy
            return "error"
        return "ok"

# ---- persistent login sessions ----
# Sessions survive app restarts (deploy / keepalive): only the sha256
# hash of each token is stored in sessions.json (mode 600), never the
# plaintext token, so a leaked file yields no usable cookie. 30-day
# expiry with sliding renewal on activity; last_seen writes are
# throttled so normal browsing does not rewrite the file per request.
SESSION_TTL = 30 * 86400
SESSION_RENEW_AFTER = 86400   # renew expiry+cookie if idle > 1 day
SESSION_SAVE_THROTTLE = 300   # min seconds between last_seen flushes
_sessions = None              # token_hash -> record
_sessions_lock = threading.Lock()
_sessions_saved_at = 0.0

def _prune_sessions(now):
    for h in [h for h, r in _sessions.items()
              if r.get("expires_at", 0) <= now]:
        del _sessions[h]

def _load_sessions():
    global _sessions
    if _sessions is None:
        data = load_json(SESSIONS_FILE, {})
        _sessions = data if isinstance(data, dict) else {}
        _prune_sessions(time.time())
    return _sessions

def _save_sessions(force=False):
    global _sessions_saved_at
    now = time.time()
    if not force and now - _sessions_saved_at < SESSION_SAVE_THROTTLE:
        return
    _prune_sessions(now)
    try:
        save_private_json(SESSIONS_FILE, _sessions)
        _sessions_saved_at = now
    except OSError:
        pass

def _token_hash(tok):
    return hashlib.sha256(tok.encode()).hexdigest()

def ua_label(ua):
    """Short human label for the session list (no raw UA stored)."""
    ua = ua or ""
    os_name = ("iPhone/iPad" if re.search(r"iPhone|iPad", ua) else
               "Android" if "Android" in ua else
               "Windows" if "Windows" in ua else
               "macOS" if "Macintosh" in ua else
               "Linux" if "Linux" in ua else "未知设备")
    browser = ("微信" if "MicroMessenger" in ua else
               "Edge" if "Edg/" in ua else
               "Chrome" if "Chrome/" in ua else
               "Firefox" if "Firefox/" in ua else
               "Safari" if "Safari/" in ua else "浏览器")
    return "%s · %s" % (os_name, browser)

def session_create(ua):
    tok = secrets.token_urlsafe(32)
    now = int(time.time())
    with _sessions_lock:
        _load_sessions()
        _sessions[_token_hash(tok)] = {
            "id": secrets.token_hex(6), "created_at": now,
            "last_seen": now, "expires_at": now + SESSION_TTL,
            "ua_label": ua_label(ua),
            "ua_hash": hashlib.sha256((ua or "").encode()).hexdigest()[:16]}
        _save_sessions(force=True)
    return tok

def session_lookup(tok):
    """(record, renewed) for a valid token, else (None, False).
    Updates last_seen and sliding-renews expiry when due."""
    if not tok: return None, False
    now = time.time()
    with _sessions_lock:
        _load_sessions()
        rec = _sessions.get(_token_hash(tok))
        if not rec or rec.get("expires_at", 0) <= now:
            if rec:  # expired: drop it now
                del _sessions[_token_hash(tok)]
                _save_sessions(force=True)
            return None, False
        renewed = now - rec.get("last_seen", 0) > SESSION_RENEW_AFTER
        rec["last_seen"] = int(now)
        if renewed:
            rec["expires_at"] = int(now) + SESSION_TTL
        _save_sessions(force=renewed)
        return rec, renewed

def session_revoke(tok):
    if not tok: return
    with _sessions_lock:
        _load_sessions()
        if _sessions.pop(_token_hash(tok), None) is not None:
            _save_sessions(force=True)

def session_revoke_others(current_tok):
    cur = _token_hash(current_tok) if current_tok else ""
    with _sessions_lock:
        _load_sessions()
        keep = {cur: _sessions[cur]} if cur in _sessions else {}
        n = len(_sessions) - len(keep)
        _sessions.clear(); _sessions.update(keep)
        _save_sessions(force=True)
        return n

def session_list(current_tok):
    cur = _token_hash(current_tok) if current_tok else ""
    now = time.time()
    with _sessions_lock:
        _load_sessions(); _prune_sessions(now)
        rows = [{"id": r.get("id", ""), "created_at": r.get("created_at"),
                 "last_seen": r.get("last_seen"),
                 "expires_at": r.get("expires_at"),
                 "ua_label": r.get("ua_label", "未知设备"),
                 "current": h == cur}
                for h, r in _sessions.items()]
    return sorted(rows, key=lambda r: r["last_seen"] or 0, reverse=True)

# ---- login brute-force guard (per source IP, persisted) ----
# 5 consecutive failures lock the IP for 5 minutes; each subsequent
# lock doubles (cap 1 hour). State is on disk so restarting the app
# does not reset an attacker's progress. Success clears the entry.
LOGIN_MAX_FAILS = 5
LOGIN_LOCK_BASE = 300
LOGIN_LOCK_CAP = 3600
_guard = None
_guard_lock = threading.Lock()

def _load_guard():
    global _guard
    if _guard is None:
        data = load_json(LOGIN_GUARD_FILE, {})
        _guard = data if isinstance(data, dict) else {}
    return _guard

def _save_guard():
    # drop stale entries so the file cannot grow unbounded
    cutoff = time.time() - 86400
    for ip in [ip for ip, r in _guard.items()
               if r.get("lock_until", 0) < cutoff
               and r.get("last_fail", 0) < cutoff]:
        del _guard[ip]
    try: save_private_json(LOGIN_GUARD_FILE, _guard)
    except OSError: pass

def login_lock_remaining(ip):
    with _guard_lock:
        rec = _load_guard().get(ip) or {}
        return max(0, int(rec.get("lock_until", 0) - time.time()))

def login_record_failure(ip):
    """Returns lock seconds if this failure triggered a lock, else 0."""
    now = time.time()
    with _guard_lock:
        guard = _load_guard()
        rec = guard.setdefault(ip, {"fails": 0, "locks": 0,
                                    "lock_until": 0, "last_fail": 0})
        rec["fails"] += 1; rec["last_fail"] = int(now)
        locked = 0
        if rec["fails"] >= LOGIN_MAX_FAILS:
            locked = min(LOGIN_LOCK_BASE * 2 ** rec["locks"],
                         LOGIN_LOCK_CAP)
            rec["lock_until"] = int(now) + locked
            rec["locks"] += 1; rec["fails"] = 0
        _save_guard()
        return locked

def login_record_success(ip):
    with _guard_lock:
        if _load_guard().pop(ip, None) is not None:
            _save_guard()

# ---- temporary share links (single image, expiring, revocable) ----
# Only the sha256 hash of the token is stored in shares.json; the
# plaintext token is returned once at creation and never persisted,
# so a leaked shares.json does not yield usable links.
SHARE_DAYS = (1, 7, 30)

def load_shares():
    data = load_json(SHARES_FILE, [])
    return data if isinstance(data, list) else []

def save_shares(shares):
    tmp = SHARES_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(shares, f, ensure_ascii=False)
    os.replace(tmp, SHARES_FILE)
    try: os.chmod(SHARES_FILE, 0o600)
    except OSError: pass

def create_share(kind, target_id, days, allow_download):
    """Create + persist a share exactly like the web UI does.
    Returns (share_record, plaintext_token); only the token hash is
    stored, the plaintext exists only in the creation response."""
    token = secrets.token_urlsafe(24)
    now = int(time.time())
    share = {"id": secrets.token_hex(8),
             "token_hash": share_token_hash(token),
             "created_at": now,
             "expires_at": now + int(days) * 86400,
             "allow_download": bool(allow_download)}
    if kind == "package":
        share["kind"] = "package"; share["package_id"] = target_id
    elif kind == "collection":
        share["kind"] = "collection"; share["image_ids"] = list(target_id)
    else:
        share["image_id"] = target_id
    with SHARES_LOCK:
        shares = load_shares()
        while any(x["id"] == share["id"] for x in shares):
            share["id"] = secrets.token_hex(8)
        shares.append(share); save_shares(shares)
    return share, token


SHARE_COLLECTION_MAX = 100

def validate_collection_ids(handler, raw):
    """Returns (ids, error_tuple). Dedupes preserving order; every id
    must exist and not be trashed."""
    if not isinstance(raw, list) or not raw:
        return None, (400, "image_ids 必须是非空数组")
    if len(raw) > SHARE_COLLECTION_MAX:
        return None, (400, "一次最多分享 %d 张" % SHARE_COLLECTION_MAX)
    ids = []
    for v in raw:
        if not isinstance(v, str) or not v.strip():
            return None, (400, "image_ids 必须是图片 id 字符串数组")
        if v not in ids:
            ids.append(v)
    missing = [i for i in ids
               if not (lambda it: it and not it.get("deleted_at"))(
                   handler.find_item(i))]
    if missing:
        return None, (404, "有 %d 张图片不存在或已在回收站" % len(missing))
    return ids, None

# ---- prompt favorites (prompt_favs.json: list of prompt strings,
# most recently favorited first; shared by web UI and API v1) ----
def load_prompt_favs():
    data = load_json(PROMPT_FAVS, [])
    if not isinstance(data, list):
        return []
    return [p for p in data if isinstance(p, str) and p.strip()]

def save_prompt_favs(favs):
    tmp = PROMPT_FAVS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(favs, f, ensure_ascii=False)
    os.replace(tmp, PROMPT_FAVS)

# ---- favorite groups / collections (favorite_groups.json, private
# mode 600: [{id, name, created_at, order}]; membership lives on the
# item as group_ids: [] in index.json, old items without the field
# count as []). Rule, enforced server-side everywhere: joining a
# group auto-favorites the image; unfavoriting removes it from ALL
# groups. An image may belong to several groups. ----
FAV_GROUPS_LOCK = threading.Lock()
FAV_GROUP_NAME_MAX = 40

def group_ids_of(item):
    raw = item.get("group_ids")
    if not isinstance(raw, list):
        return []
    return [g for g in raw if isinstance(g, str)]

def load_favorite_groups():
    data = load_json(FAVORITE_GROUPS_FILE, [])
    if not isinstance(data, list):
        return []
    groups = []
    for idx, g in enumerate(data):
        if not isinstance(g, dict):
            continue
        gid, name = g.get("id"), g.get("name")
        if not (isinstance(gid, str) and gid
                and isinstance(name, str) and name.strip()):
            continue
        order = g.get("order")
        if isinstance(order, bool) or not isinstance(order, int):
            order = idx
        created = g.get("created_at")
        groups.append({"id": gid, "name": name.strip(),
                       "created_at": created
                       if isinstance(created, int) else 0,
                       "order": order})
    groups.sort(key=lambda g: (g["order"], g["created_at"], g["id"]))
    return groups

def save_favorite_groups(groups):
    save_private_json(FAVORITE_GROUPS_FILE, groups)

def fav_group_public(group, items=None):
    out = {"id": group["id"], "name": group["name"],
           "created_at": group["created_at"], "order": group["order"]}
    if items is not None:
        out["count"] = sum(
            1 for i in items if not i.get("deleted_at")
            and group["id"] in group_ids_of(i))
    return out

def fav_groups_payload():
    """Group list with counts + favorite totals (both surfaces)."""
    groups = load_favorite_groups()
    items = [i for i in load_json(INDEX, []) if not i.get("deleted_at")]
    known = {g["id"] for g in groups}
    favs = [i for i in items if i.get("favorite")]
    ungrouped = sum(1 for i in favs
                    if not [g for g in group_ids_of(i) if g in known])
    return {"groups": [fav_group_public(g, items) for g in groups],
            "total_favorites": len(favs), "ungrouped": ungrouped}

def validate_group_name(name, groups, exclude_id=None):
    """Returns (clean_name, error_code); error_code is None,
    'empty', 'too_long' or 'duplicate' (case-insensitive)."""
    if not isinstance(name, str) or not name.strip():
        return None, "empty"
    clean = name.strip()
    if len(clean) > FAV_GROUP_NAME_MAX:
        return None, "too_long"
    folded = clean.casefold()
    for g in groups:
        if g["id"] != exclude_id and g["name"].casefold() == folded:
            return None, "duplicate"
    return clean, None

def create_favorite_group(name):
    """Returns (group, error_code)."""
    with FAV_GROUPS_LOCK:
        groups = load_favorite_groups()
        clean, err = validate_group_name(name, groups)
        if err:
            return None, err
        group = {"id": secrets.token_hex(8), "name": clean,
                 "created_at": int(time.time()),
                 "order": max([g["order"] for g in groups],
                              default=-1) + 1}
        while any(g["id"] == group["id"] for g in groups):
            group["id"] = secrets.token_hex(8)
        groups.append(group)
        save_favorite_groups(groups)
        return group, None

def rename_favorite_group(gid, name=None, order=None):
    """Returns (group, error_code); group None + error None = 404."""
    with FAV_GROUPS_LOCK:
        groups = load_favorite_groups()
        group = next((g for g in groups if g["id"] == gid), None)
        if not group:
            return None, None
        if name is not None:
            clean, err = validate_group_name(name, groups,
                                             exclude_id=gid)
            if err:
                return None, err
            group["name"] = clean
        if order is not None:
            group["order"] = order
        save_favorite_groups(groups)
        return group, None

def delete_favorite_group(gid):
    """Delete the group and strip its id from every item; images
    stay favorited. Returns removed_from count, or None (404)."""
    with INDEX_LOCK:
        with FAV_GROUPS_LOCK:
            groups = load_favorite_groups()
            keep = [g for g in groups if g["id"] != gid]
            if len(keep) == len(groups):
                return None
            save_favorite_groups(keep)
        items = load_json(INDEX, [])
        removed = 0
        for item in items:
            gids = group_ids_of(item)
            if gid in gids:
                item["group_ids"] = [g for g in gids if g != gid]
                removed += 1
        if removed:
            save_index(items)
        return removed

def fav_group_batch_images(gid, image_ids, add):
    """Batch add (auto-favorites) / remove images. Returns
    (group, updated_ids, changed_count, missing_ids) or None (404).
    Missing/trashed ids are reported, not an error (batch rule)."""
    with INDEX_LOCK:
        group = next((g for g in load_favorite_groups()
                      if g["id"] == gid), None)
        if not group:
            return None
        items = load_json(INDEX, [])
        by_id = {i["id"]: i for i in items if not i.get("deleted_at")}
        updated, missing, changed = [], [], 0
        for iid in dict.fromkeys(image_ids):
            item = by_id.get(iid)
            if not item:
                missing.append(iid)
                continue
            gids = group_ids_of(item)
            if add:
                if gid not in gids:
                    gids.append(gid)
                    changed += 1
                if not item.get("favorite"):
                    item["favorite"] = True
                    changed += 1
                item["group_ids"] = gids
            elif gid in gids:
                item["group_ids"] = [g for g in gids if g != gid]
                changed += 1
            updated.append(iid)
        if changed:
            save_index(items)
        return group, updated, changed, missing, items

def validate_group_ids(value):
    """PATCH group_ids: list of existing group ids, de-duplicated.
    Returns (clean, error_message)."""
    if not isinstance(value, list) or \
            not all(isinstance(g, str) for g in value):
        return None, "group_ids must be a list of group id strings"
    known = {g["id"] for g in load_favorite_groups()}
    clean = list(dict.fromkeys(value))
    unknown = [g for g in clean if g not in known]
    if unknown:
        return None, "unknown group id(s): %s" % ", ".join(unknown)
    return clean, None



# ---- GitHub LFS original storage (optional; unconfigured = local only) ----
# Originals can be pushed to a private GitHub repo via the LFS batch API
# plus a pointer-file commit through the Contents API (stdlib only).
# The PAT lives only in github_config.json (mode 600), never in Git,
# logs, or API responses (masked only). Local originals are kept until
# the user explicitly runs cleanup; deleting a migrated image records
# reclaimable bytes in lfs_ledger.json because LFS deletion does not
# free quota (repo rebuild is the reclaim path, see README).
GITHUB_API_BASE = os.environ.get("GITHUB_API_BASE", "https://api.github.com").rstrip("/")
GITHUB_LFS_BASE = os.environ.get("GITHUB_LFS_BASE", "https://github.com").rstrip("/")
LFS_LOCK = threading.Lock()
LFS_STATE = {"migrating": False, "last_error": "", "last_run_at": None}

# ---- sync progress tracking (Quark / GitHub) ----
# Every sync run is a JobStore job (type quark_sync / github_sync) so
# progress survives page refresh and shows in the job center. The
# `sync` dict on the job carries counts/bytes/current file/results;
# it never contains credentials, tokens, or remote URLs with secrets.
SYNC_CANCEL = set()
SYNC_CANCEL_LOCK = threading.Lock()

def _sync_cancelled(job_id):
    if not job_id:
        return False
    with SYNC_CANCEL_LOCK:
        if job_id in SYNC_CANCEL:
            return True
    job = JOB_STORE.get(job_id)
    return bool(job and job.get("status") == "cancelled")

def _latest_sync_job(kind):
    try:
        jobs = JOB_STORE.list(type=kind + "_sync", limit=1)
    except Exception:
        return None
    return job_public(jobs[0]) if jobs else None

def _sync_jobs_public(limit=50):
    out = []
    for kind in ("quark", "github"):
        out += [job_public(j) for j in
                JOB_STORE.list(type=kind + "_sync", limit=limit)]
    out.sort(key=lambda j: j.get("created_at") or 0, reverse=True)
    return out[:limit]

class SyncProgress:
    """Per-run progress writer: counts, bytes, speed/ETA, results."""
    def __init__(self, job_id, kind, total, bytes_total=0,
                 target_dir="", package_id=""):
        self.job_id = job_id
        self.kind = kind
        self.total = int(total or 0)
        self.bytes_total = int(bytes_total or 0)
        self.uploaded = self.skipped = self.failed = 0
        self.bytes_done = 0
        self.current = ""
        self.current_id = ""
        self.results = []
        self.started_at = time.time()
        self.target_dir = target_dir or ""
        self.package_id = package_id or ""
        self.push(status="running")

    def _sync_dict(self, finished_at=None):
        processed = self.uploaded + self.skipped + self.failed
        elapsed = max(0.001, time.time() - self.started_at)
        speed = int(self.bytes_done / elapsed) if self.bytes_done else 0
        eta = None
        if speed and self.bytes_total > self.bytes_done:
            eta = int((self.bytes_total - self.bytes_done) / speed)
        elif processed and processed < self.total:
            eta = int(elapsed / processed * (self.total - processed))
        percent = (int(processed * 100 / self.total)
                   if self.total else 100)
        return {"kind": self.kind, "total": self.total,
                "uploaded": self.uploaded, "skipped": self.skipped,
                "failed": self.failed, "processed": processed,
                "percent": percent, "current": self.current,
                "current_id": self.current_id,
                "bytes_total": self.bytes_total,
                "bytes_done": self.bytes_done,
                "speed_bps": speed, "eta_seconds": eta,
                "started_at": int(self.started_at),
                "finished_at": finished_at,
                "target_dir": self.target_dir,
                "package_id": self.package_id,
                "results": self.results[-500:]}

    def push(self, status=None, label=None, error=None):
        if not self.job_id:
            return
        sync = self._sync_dict()
        fields = {"progress": sync["percent"], "total": self.total,
                  "done": sync["processed"], "sync": sync}
        if status:
            fields["status"] = status
        if label is not None:
            fields["label"] = label
        if error is not None:
            fields["error"] = error
        JOB_STORE.update(self.job_id, **fields)

    def set_current(self, iid, name):
        self.current_id = iid or ""
        self.current = str(name or "")[:200]
        self.push()

    def record(self, iid, name, status, nbytes=0, error="",
               reason="", remote_path=""):
        if status == "uploaded":
            self.uploaded += 1
        elif status == "skipped":
            self.skipped += 1
        else:
            self.failed += 1
        if status in ("uploaded", "skipped"):
            self.bytes_done += int(nbytes or 0)
        self.results.append(
            {"id": iid, "name": str(name or "")[:200],
             "status": status, "bytes": int(nbytes or 0),
             "error": str(error or "")[:300],
             "reason": str(reason or "")[:200],
             "remote_path": str(remote_path or "")[:500]})
        self.push()

    def finish(self, cancelled=False, fatal=""):
        processed = self.uploaded + self.skipped + self.failed
        if cancelled:
            status, label = "cancelled", "已取消"
        elif fatal or (self.failed and not
                       (self.uploaded or self.skipped)):
            status, label = "failed", "同步失败"
        elif self.failed:
            status, label = "done", "部分完成"
        else:
            status, label = "done", "同步完成"
        sync = self._sync_dict(finished_at=int(time.time()))
        sync["eta_seconds"] = 0
        result = {"total": self.total, "uploaded": self.uploaded,
                  "skipped": self.skipped, "failed": self.failed,
                  "cancelled": bool(cancelled),
                  "errors": [{"id": r["id"], "error": r["error"]}
                             for r in self.results
                             if r["status"] == "failed"][:20]}
        if self.job_id:
            JOB_STORE.update(
                self.job_id, status=status, label=label,
                progress=sync["percent"], total=self.total,
                done=processed, sync=sync, result=result,
                error=(fatal or "")[:300])
            with SYNC_CANCEL_LOCK:
                SYNC_CANCEL.discard(self.job_id)
        return result

def _sync_job_create(kind, ids, label, extra=None):
    params = {"kind": kind, "image_ids": list(ids)}
    if extra:
        params.update(extra)
    job = JOB_STORE.create(kind + "_sync", None, params, label=label)
    JOB_STORE.update(job["id"], total=len(ids), done=0)
    return job["id"]

def gh_settings():
    cfg = load_json(GITHUB_CONFIG, {})
    if not isinstance(cfg, dict): cfg = {}
    return {"owner": str(cfg.get("owner") or ""), "repo": str(cfg.get("repo") or "gallery-originals"),
            "branch": str(cfg.get("branch") or "main"),
            "token": str(cfg.get("token") or "")}

def gh_configured(cfg=None):
    cfg = cfg or gh_settings()
    return bool(cfg["owner"] and cfg["repo"] and cfg["token"])

def save_gh_settings(owner, repo, branch, token):
    cfg = {"owner": owner, "repo": repo, "branch": branch or "main", "token": token}
    tmp = GITHUB_CONFIG + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f: json.dump(cfg, f, ensure_ascii=False)
    os.replace(tmp, GITHUB_CONFIG)
    os.chmod(GITHUB_CONFIG, 0o600)

def load_ledger():
    d = load_json(LFS_LEDGER, {})
    if not isinstance(d, dict): d = {}
    return {"pending_reclaim_bytes": int(d.get("pending_reclaim_bytes") or 0),
            "entries": d.get("entries") if isinstance(d.get("entries"), list) else []}

def save_ledger(ledger):
    tmp = LFS_LEDGER + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f: json.dump(ledger, f, ensure_ascii=False)
    os.replace(tmp, LFS_LEDGER)
    try: os.chmod(LFS_LEDGER, 0o600)
    except OSError: pass

def ledger_add_object(image_id, oid, size, reason="deleted"):
    """Record an LFS object that deletion cannot reclaim (deleted image
    or replaced plaintext original). Deduped by image+oid."""
    if not oid: return
    ledger = load_ledger()
    if any(e.get("oid") == oid and e.get("image_id") == image_id
           for e in ledger["entries"]): return
    size = int(size or 0)
    ledger["entries"].append({"image_id": image_id, "oid": oid,
                              "size": size, "at": int(time.time()),
                              "reason": reason})
    ledger["pending_reclaim_bytes"] += size
    save_ledger(ledger)

def ledger_add(item):
    lfs = item.get("lfs") or {}
    if not lfs.get("oid"): return
    ledger_add_object(item["id"], lfs["oid"],
                      int(lfs.get("size") or item.get("size") or 0))

class LfsError(RuntimeError): pass

def _http(method, url, headers=None, data=None, timeout=120):
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        body = b""
        try: body = e.read()
        except Exception: pass
        raise LfsError("GitHub 接口 HTTP %s：%s" % (e.code, body.decode("utf-8", "ignore")[:200]))
    except LfsError:
        raise
    except Exception as e:
        raise LfsError("GitHub 接口连接失败：%s" % e)

def gh_api(method, path, body=None):
    cfg = gh_settings()
    if not gh_configured(cfg): raise LfsError("尚未配置 GitHub LFS（仓库或 Token 为空）")
    headers = {"Authorization": "Bearer " + cfg["token"],
               "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "sorrel-gallery"}
    data = json.dumps(body).encode() if body is not None else None
    if data: headers["Content-Type"] = "application/json"
    status, _h, raw = _http(method, GITHUB_API_BASE + path, headers, data)
    try: return json.loads(raw.decode("utf-8", "ignore") or "{}")
    except Exception: return {}

# ---- Original encryption (AES-256-GCM via libcrypto, ctypes) ----
# Originals are encrypted on this server before upload to GitHub LFS, so
# GitHub only ever stores ciphertext (its policy bans adult content incl.
# computer-generated images; private repos are not exempt). The 256-bit
# key lives only in encryption_key.json (mode 600, included in the daily
# off-site backup). KEY LOSS = ALL LFS ORIGINALS UNRECOVERABLE.
# Blob format: MAGIC(4) + version(1) + nonce(12) + ciphertext + tag(16).
ENC_MAGIC = b"SGR1"
ENC_VERSION = 1
ENC_AAD = b"sgr-enc-v1"
_ENC_LOCK = threading.Lock()
_enc_key_cache = None
_libcrypto = None

def _load_libcrypto():
    global _libcrypto
    if _libcrypto is not None: return _libcrypto
    import ctypes, ctypes.util
    lib = None
    for name in (ctypes.util.find_library("crypto"), "libcrypto.so.3",
                 "libcrypto.so", "libcrypto-3-x64.dll", "libcrypto-3.dll",
                 "libcrypto-1_1-x64.dll"):
        if not name: continue
        try: lib = ctypes.CDLL(name); break
        except OSError: continue
    if lib is None: raise LfsError("服务器缺少 libcrypto，无法加密原图")
    VP, CP, IP = ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)
    lib.EVP_CIPHER_CTX_new.restype = VP; lib.EVP_CIPHER_CTX_new.argtypes = []
    lib.EVP_aes_256_gcm.restype = VP; lib.EVP_aes_256_gcm.argtypes = []
    lib.EVP_CIPHER_CTX_free.argtypes = [VP]
    for n in ("EVP_EncryptInit_ex", "EVP_DecryptInit_ex"):
        f = getattr(lib, n); f.restype = ctypes.c_int
        f.argtypes = [VP, VP, VP, CP, CP]
    for n in ("EVP_EncryptUpdate", "EVP_DecryptUpdate"):
        f = getattr(lib, n); f.restype = ctypes.c_int
        f.argtypes = [VP, VP, IP, CP, ctypes.c_int]
    for n in ("EVP_EncryptFinal_ex", "EVP_DecryptFinal_ex"):
        f = getattr(lib, n); f.restype = ctypes.c_int; f.argtypes = [VP, VP, IP]
    lib.EVP_CIPHER_CTX_ctrl.restype = ctypes.c_int
    lib.EVP_CIPHER_CTX_ctrl.argtypes = [VP, ctypes.c_int, ctypes.c_int, VP]
    _libcrypto = lib
    return lib

def _aes_gcm(encrypt, key, nonce, data, tag=None):
    import ctypes
    try:
        lib = _load_libcrypto()
    except LfsError:
        # Windows / no OpenSSL shared lib: use the cryptography package,
        # same AES-256-GCM + AAD, blob format unchanged.
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except Exception:
            raise LfsError("服务器缺少 libcrypto/cryptography，无法加密原图")
        if encrypt:
            out = AESGCM(key).encrypt(nonce, data, ENC_AAD)
            return out[:-16], out[-16:]
        try:
            return AESGCM(key).decrypt(nonce, data + tag, ENC_AAD)
        except Exception:
            raise LfsError("原图解密校验失败（密文损坏或密钥不匹配）")
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx: raise LfsError("加密上下文创建失败")
    try:
        init = lib.EVP_EncryptInit_ex if encrypt else lib.EVP_DecryptInit_ex
        upd = lib.EVP_EncryptUpdate if encrypt else lib.EVP_DecryptUpdate
        fin = lib.EVP_EncryptFinal_ex if encrypt else lib.EVP_DecryptFinal_ex
        if init(ctx, lib.EVP_aes_256_gcm(), None, None, None) != 1: raise LfsError("加密初始化失败")
        if lib.EVP_CIPHER_CTX_ctrl(ctx, 0x9, len(nonce), None) != 1: raise LfsError("加密初始化失败")  # SET_IVLEN
        if init(ctx, None, None, key, nonce) != 1: raise LfsError("加密初始化失败")
        out = ctypes.create_string_buffer(len(data) + 16)
        outl = ctypes.c_int(0)
        if upd(ctx, None, ctypes.byref(outl), ENC_AAD, len(ENC_AAD)) != 1: raise LfsError("加密失败")
        if upd(ctx, out, ctypes.byref(outl), data, len(data)) != 1: raise LfsError("加密失败")
        total = outl.value
        if not encrypt:
            tb = ctypes.create_string_buffer(tag, 16)
            if lib.EVP_CIPHER_CTX_ctrl(ctx, 0x11, 16, tb) != 1: raise LfsError("解密初始化失败")  # SET_TAG
        finl = ctypes.c_int(0)
        if fin(ctx, ctypes.byref(out, total), ctypes.byref(finl)) != 1:
            raise LfsError("原图解密校验失败（密文损坏或密钥不匹配）")
        total += finl.value
        if encrypt:
            t = ctypes.create_string_buffer(16)
            if lib.EVP_CIPHER_CTX_ctrl(ctx, 0x10, 16, t) != 1: raise LfsError("加密失败")  # GET_TAG
            return out.raw[:total], t.raw
        return out.raw[:total]
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)

def encryption_key(create=False):
    """Load the 256-bit key; optionally generate+persist on first use.
    A corrupt key file is fatal, never silently replaced (that would
    orphan every ciphertext already in LFS)."""
    global _enc_key_cache
    with _ENC_LOCK:
        if _enc_key_cache: return _enc_key_cache
        cfg = load_json(ENC_KEY_FILE, None)
        if cfg is not None:
            try: key = base64.b64decode(cfg["key"])
            except Exception: raise LfsError("encryption_key.json 损坏，已停止加密操作")
            if len(key) != 32: raise LfsError("encryption_key.json 密钥长度不对，已停止加密操作")
            _enc_key_cache = key; return key
        if not create: return None
        key = secrets.token_bytes(32)
        save_private_json(ENC_KEY_FILE, {"version": 1,
            "key": base64.b64encode(key).decode(),
            "created_at": int(time.time())})
        _enc_key_cache = key
        return key

def encrypt_original(data):
    key = encryption_key(create=True)
    nonce = secrets.token_bytes(12)
    ct, tag = _aes_gcm(True, key, nonce, data)
    return ENC_MAGIC + bytes([ENC_VERSION]) + nonce + ct + tag

def decrypt_original(blob):
    if len(blob) < 4 + 1 + 12 + 16 or blob[:4] != ENC_MAGIC:
        raise LfsError("LFS 对象不是加密原图格式")
    if blob[4] != ENC_VERSION: raise LfsError("加密原图版本不支持：%d" % blob[4])
    key = encryption_key(create=False)
    if not key: raise LfsError("缺少 encryption_key.json，无法解密原图")
    return _aes_gcm(False, key, blob[5:17], blob[17:-16], blob[-16:])


def lfs_batch(operation, oid, size):
    cfg = gh_settings()
    if not gh_configured(cfg): raise LfsError("尚未配置 GitHub LFS（仓库或 Token 为空）")
    url = "%s/%s/%s.git/info/lfs/objects/batch" % (GITHUB_LFS_BASE, cfg["owner"], cfg["repo"])
    basic = base64.b64encode(("%s:%s" % (cfg["owner"], cfg["token"])).encode()).decode()
    headers = {"Authorization": "Basic " + basic,
               "Accept": "application/vnd.git-lfs+json",
               "Content-Type": "application/vnd.git-lfs+json",
               "User-Agent": "sorrel-gallery"}
    payload = {"operation": operation, "transfers": ["basic"],
               "ref": {"name": "refs/heads/" + cfg["branch"]},
               "objects": [{"oid": oid, "size": size}]}
    _s, _h, raw = _http("POST", url, headers, json.dumps(payload).encode())
    try: resp = json.loads(raw.decode("utf-8", "ignore"))
    except Exception: raise LfsError("LFS batch 返回解析失败")
    objs = resp.get("objects") or []
    if not objs: raise LfsError("LFS batch 未返回对象")
    obj = objs[0]
    if obj.get("error"):
        raise LfsError("LFS 对象错误：%s" % str(obj["error"])[:200])
    return obj

def lfs_pointer(oid, size):
    return ("version https://git-lfs.github.com/spec/v1\n"
            "oid sha256:%s\nsize %d\n" % (oid, size))

def lfs_commit_pointer(path, oid, size):
    cfg = gh_settings()
    api_path = "/repos/%s/%s/contents/%s" % (
        cfg["owner"], cfg["repo"], urllib.parse.quote(path))
    existing_sha = None
    try:
        cur = gh_api("GET", api_path + "?ref=" + urllib.parse.quote(cfg["branch"]))
        existing_sha = cur.get("sha")
        content = cur.get("content") or ""
        try:
            text = base64.b64decode(content).decode("utf-8", "ignore")
            if ("oid sha256:" + oid) in text: return  # already committed
        except Exception: pass
    except LfsError as e:
        if "HTTP 404" not in str(e): raise
    body = {"message": "gallery: add original " + os.path.basename(path),
            "content": base64.b64encode(lfs_pointer(oid, size).encode()).decode(),
            "branch": cfg["branch"]}
    if existing_sha: body["sha"] = existing_sha
    gh_api("PUT", api_path, body)

def lfs_upload(data, oid, path):
    """Upload object (if needed), verify presence, commit pointer."""
    size = len(data)
    obj = lfs_batch("upload", oid, size)
    actions = obj.get("actions") or {}
    up = actions.get("upload")
    if up:
        headers = dict(up.get("header") or {})
        _http("PUT", up["href"], headers, data, timeout=600)
        verify = actions.get("verify")
        if verify:
            vh = dict(verify.get("header") or {})
            vh.setdefault("Content-Type", "application/vnd.git-lfs+json")
            _http("POST", verify["href"], vh,
                  json.dumps({"oid": oid, "size": size}).encode())
    # verify the object is really there before marking migrated
    check = lfs_batch("download", oid, size)
    if not (check.get("actions") or {}).get("download"):
        raise LfsError("LFS 上传后校验失败：对象不可下载")
    lfs_commit_pointer(path, oid, size)

def lfs_download(oid, size):
    obj = lfs_batch("download", oid, size)
    dl = (obj.get("actions") or {}).get("download")
    if not dl: raise LfsError("LFS 中找不到该原图对象")
    _s, _h, data = _http("GET", dl["href"], dict(dl.get("header") or {}), timeout=600)
    if hashlib.sha256(data).hexdigest() != oid:
        raise LfsError("LFS 下载校验失败（sha256 不一致）")
    return data

def _set_lfs_status(iid, **fields):
    with INDEX_LOCK:
        items = load_json(INDEX, [])
        for i in items:
            if i["id"] == iid:
                i.update(fields); save_index(items); return i
    return None

def upload_item_lfs(iid):
    """Push one original to LFS, encrypted (AES-256-GCM) so GitHub only
    stores ciphertext. Already-migrated plaintext originals are pulled
    back, encrypted and re-uploaded; the old plaintext object cannot be
    deleted from LFS, so it is recorded in the reclaim ledger. Local file is removed after verified upload only when
    auto_clean_local.flag exists (Altare; teleagent2 keeps local
    originals). Returns True on success."""
    if not gh_configured(): return False
    with LFS_LOCK:
        item = next((i for i in load_json(INDEX, []) if i["id"] == iid), None)
        if not item or item.get("deleted_at"): return False
        old = item.get("lfs") or {}
        if old.get("oid") and item.get("lfs_status") == "done" and old.get("encrypted"):
            if os.path.exists(os.path.join(BASE, "auto_clean_local.flag")):
                try:
                    os.remove(os.path.join(DATA, item["relpath"]))
                    _set_lfs_status(iid, local_original=False)
                except OSError:
                    pass
            return True
        _set_lfs_status(iid, lfs_status="uploading", lfs_error="")
        try:
            fp = os.path.join(DATA, item["relpath"])
            if os.path.isfile(fp):
                with open(fp, "rb") as f: data = f.read()
            elif old.get("oid") and not old.get("encrypted"):
                data = lfs_download(old["oid"],
                                    int(old.get("size") or item.get("size") or 0))
            else:
                raise LfsError("本地原图不存在，无法迁移")
            plain_sha = hashlib.sha256(data).hexdigest()
            blob = encrypt_original(data)
            oid = hashlib.sha256(blob).hexdigest()
            path = "encrypted/" + item["relpath"].replace(os.sep, "/") + ".enc"
            lfs_upload(blob, oid, path)
            # read back from LFS and verify decrypt round-trip
            back = lfs_download(oid, len(blob))
            if hashlib.sha256(decrypt_original(back)).hexdigest() != plain_sha:
                raise LfsError("加密原图回读校验失败（解密后 sha256 不一致）")
        except Exception as e:
            msg = str(e)[:300]
            LFS_STATE["last_error"] = msg
            _set_lfs_status(iid, lfs_status="error", lfs_error=msg,
                            lfs_attempts=int(item.get("lfs_attempts") or 0) + 1)
            return False
        if old.get("oid") and not old.get("encrypted"):
            ledger_add_object(iid, old["oid"],
                              int(old.get("size") or len(data)),
                              reason="plaintext-replaced")
        _set_lfs_status(iid, lfs_status="done", lfs_error="",
                        lfs={"oid": oid, "size": len(blob), "path": path,
                             "uploaded_at": int(time.time()), "verified": True,
                             "encrypted": True, "plain_sha256": plain_sha,
                             "plain_size": len(data)})
        fb_enqueue_blob(path, blob, oid)  # second backup, non-blocking
        tg_enqueue_blob(path, blob, oid)  # tigris backup, non-blocking
        if os.path.exists(os.path.join(BASE, "auto_clean_local.flag")):
            try:
                os.remove(fp)
                _set_lfs_status(iid, local_original=False)
            except OSError:
                pass
        return True

def enqueue_lfs(ids=None, package_id="", job_id=None):
    """Background upload of pending originals (retry queue = items not
    yet done). Never blocks upload/puller paths. Returns the sync
    job id (progress in the job center / GET /sync/jobs) or None."""
    if not gh_configured():
        if job_id:
            JOB_STORE.update(job_id, status="failed", label="同步失败",
                             error="尚未配置 GitHub LFS")
        return None
    if ids is None:
        todo = [i["id"] for i in load_json(INDEX, [])
                if not i.get("deleted_at") and not (
                    i.get("lfs_status") == "done"
                    and (i.get("lfs") or {}).get("encrypted"))]
    else:
        todo = list(dict.fromkeys(str(i) for i in ids))
    if not job_id:
        job_id = _sync_job_create(
            "github", todo, "同步到 GitHub · %d 张" % len(todo),
            {"package_id": package_id or ""})
    def run():
        items = {i["id"]: i for i in load_json(INDEX, [])}
        bytes_total = sum(int((items.get(i) or {}).get("size") or 0)
                          for i in todo)
        prog = SyncProgress(job_id, "github", len(todo), bytes_total,
                            package_id=package_id or "")
        LFS_STATE["migrating"] = True
        LFS_STATE["job_id"] = job_id
        cancelled = False
        try:
            for iid in todo:
                if _sync_cancelled(job_id):
                    cancelled = True
                    break
                item = items.get(iid) or {}
                name = item.get("original_name") or iid
                prog.set_current(iid, name)
                already = (item.get("lfs_status") == "done"
                           and (item.get("lfs") or {}).get("encrypted"))
                if already:
                    prog.record(iid, name, "skipped",
                                int(item.get("size") or 0))
                    continue
                ok = upload_item_lfs(iid)
                fresh = next((i for i in load_json(INDEX, [])
                              if i["id"] == iid), item)
                if ok:
                    prog.record(iid, name, "uploaded",
                                int(fresh.get("size")
                                    or item.get("size") or 0))
                else:
                    prog.record(iid, name, "failed", 0,
                                fresh.get("lfs_error")
                                or LFS_STATE.get("last_error")
                                or "上传失败")
        finally:
            prog.finish(cancelled=cancelled)
            LFS_STATE["migrating"] = False
            LFS_STATE["last_run_at"] = int(time.time())
    threading.Thread(target=run, daemon=True).start()
    return job_id

def ensure_original_path(item):
    """Local original path, downloading from LFS into cache when the
    local copy was cleaned up. Encrypted LFS objects are decrypted
    server-side; the cache holds plaintext on this server only (same
    trust boundary as thumbnails/previews). Legacy plaintext objects
    (pre-encryption, migration in flight) still work. Returns None if
    unavailable."""
    fp = item_path(item)
    if os.path.isfile(fp): return fp
    lfs = item.get("lfs") or {}
    if not lfs.get("oid"): return None
    ext = os.path.splitext(item["relpath"])[1] or ".png"
    cache = os.path.join(LFS_CACHE, item["id"] + ext)
    plain_size = int(lfs.get("plain_size") or item.get("size") or -1)
    plain_sha = lfs.get("plain_sha256") or item.get("sha256")
    if os.path.isfile(cache) and os.path.getsize(cache) == plain_size:
        try: os.utime(cache, None)
        except OSError: pass
        if not plain_sha: return cache
        h = hashlib.sha256()
        with open(cache, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""): h.update(chunk)
        if h.hexdigest() == plain_sha:
            try: os.utime(cache, None)
            except OSError: pass
            return cache
    data = lfs_download(lfs["oid"], int(lfs.get("size") or item.get("size") or 0))
    if lfs.get("encrypted"):
        data = decrypt_original(data)
        if plain_sha and hashlib.sha256(data).hexdigest() != plain_sha:
            raise LfsError("原图解密后校验失败（sha256 不一致）")
    os.makedirs(LFS_CACHE, exist_ok=True)
    tmp = cache + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f: f.write(data)
    os.replace(tmp, cache)
    prune_lfs_cache(keep=cache)
    return cache

LFS_CACHE_LIMIT = int(os.environ.get("GALLERY_LFS_CACHE_BYTES",
                                     str(1024 ** 3)))
def prune_lfs_cache(keep=None):
    """LRU-evict decrypted-original cache down to LFS_CACHE_LIMIT
    (default 1 GiB). Cache only: originals stay in GitHub LFS."""
    try:
        entries = []
        total = 0
        for name in os.listdir(LFS_CACHE):
            fp = os.path.join(LFS_CACHE, name)
            if not os.path.isfile(fp) or name.endswith(".tmp"):
                continue
            st = os.stat(fp)
            entries.append((st.st_mtime, st.st_size, fp))
            total += st.st_size
        for _mt, size, fp in sorted(entries):
            if total <= LFS_CACHE_LIMIT:
                break
            if keep and os.path.abspath(fp) == os.path.abspath(keep):
                continue
            try:
                os.remove(fp); total -= size
            except OSError:
                pass
    except OSError:
        pass

def gh_status():
    cfg = gh_settings()
    items = [i for i in load_json(INDEX, []) if not i.get("deleted_at")]
    done = [i for i in items if i.get("lfs_status") == "done" and (i.get("lfs") or {}).get("oid")]
    errors = [i for i in items if i.get("lfs_status") == "error"]
    ledger = load_ledger()
    return {"configured": gh_configured(cfg), "owner": cfg["owner"],
            "repo": cfg["repo"], "branch": cfg["branch"],
            "masked": ("••••" + cfg["token"][-4:]) if len(cfg["token"]) >= 4 else ("••••" if cfg["token"] else ""),
            "total": len(items), "migrated": len(done),
            "pending": len(items) - len(done) - len(errors),
            "errors": len(errors),
            "error_samples": [{"id": i["id"], "error": i.get("lfs_error", "")} for i in errors[:5]],
            "lfs_bytes": sum(int((i.get("lfs") or {}).get("size") or 0) for i in done),
            "local_cleaned": sum(1 for i in done if i.get("local_original") is False),
            "encrypted_count": sum(1 for i in done if (i.get("lfs") or {}).get("encrypted")),
            "pending_encrypt": len(items) - sum(1 for i in done if (i.get("lfs") or {}).get("encrypted")),
            "plaintext_residual_bytes": sum(int(e.get("size") or 0) for e in ledger["entries"]
                                            if e.get("reason") == "plaintext-replaced"),
            "pending_reclaim_bytes": ledger["pending_reclaim_bytes"],
            "reclaim_over_1gib": ledger["pending_reclaim_bytes"] > 1024**3,
            "migrating": LFS_STATE["migrating"],
            "sync_job": _latest_sync_job("github"),
            "last_error": LFS_STATE["last_error"],
            "last_run_at": LFS_STATE["last_run_at"]}

def cleanup_local_originals():
    """Delete local originals ONLY for verified-migrated items.
    Caller must have explicit user confirmation. Returns (n, freed)."""
    n, freed = 0, 0
    with INDEX_LOCK:
        items = load_json(INDEX, [])
        for i in items:
            if i.get("deleted_at"): continue
            if i.get("lfs_status") != "done" or not (i.get("lfs") or {}).get("verified"):
                continue
            fp = os.path.join(DATA, i["relpath"])
            if os.path.isfile(fp):
                try:
                    freed += os.path.getsize(fp); os.remove(fp); n += 1
                except OSError:
                    continue
            i["local_original"] = False
        save_index(items)
    return n, freed


# ---- S3 ciphertext backups: Filebase + Tigris (ciphertext only) ----
# Mirrors the encrypted LFS objects (encrypted/*.enc) to private S3
# buckets as extra copies. Only AES-256-GCM ciphertext is transferred;
# the encryption key never leaves this server / its daily backup and
# is never written to either bucket. Each provider's keys live only in
# its own config file (mode 600), never in Git, logs, or API responses
# (masked only). Sync is additive: nothing is deleted on either side.
S3_PROVIDERS = {
    "filebase": {"label": "Filebase", "config": FILEBASE_CONFIG,
                 "state": FILEBASE_STATE,
                 "default_bucket": "gallery-backup",
                 "default_endpoint": "https://s3.filebase.io",
                 "region": os.environ.get("FILEBASE_REGION", "us-east-1")},
    "tigris": {"label": "Tigris", "config": TIGRIS_CONFIG,
               "state": TIGRIS_STATE,
               "default_bucket": "sorrel-backup2",
               "default_endpoint": "https://t3.storage.dev",
               "region": os.environ.get("TIGRIS_REGION", "auto")},
}
for _p in S3_PROVIDERS.values():
    _p["lock"] = threading.Lock()
    _p["state_lock"] = threading.Lock()
    _p["runtime"] = {"syncing": False, "last_error": "",
                     "last_run_at": None, "last_result": None}
FB_REGION = S3_PROVIDERS["filebase"]["region"]

def s3_settings(prov):
    p = S3_PROVIDERS[prov]
    cfg = load_json(p["config"], {})
    if not isinstance(cfg, dict): cfg = {}
    return {"access_key": str(cfg.get("access_key") or ""),
            "secret_key": str(cfg.get("secret_key") or ""),
            "bucket": str(cfg.get("bucket") or p["default_bucket"]),
            "endpoint": str(cfg.get("endpoint") or
                            p["default_endpoint"]).rstrip("/")}

def s3_configured(prov, cfg=None):
    cfg = cfg or s3_settings(prov)
    return bool(cfg["access_key"] and cfg["secret_key"] and cfg["bucket"])

def save_s3_settings(prov, access_key, secret_key, bucket, endpoint):
    p = S3_PROVIDERS[prov]
    cfg = {"access_key": access_key, "secret_key": secret_key,
           "bucket": bucket or p["default_bucket"],
           "endpoint": (endpoint or p["default_endpoint"]).rstrip("/")}
    tmp = p["config"] + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    os.replace(tmp, p["config"])
    os.chmod(p["config"], 0o600)

def _s3_load_state(prov):
    d = load_json(S3_PROVIDERS[prov]["state"], {})
    if not isinstance(d, dict): d = {}
    if not isinstance(d.get("synced"), dict): d["synced"] = {}
    return d

def _s3_save_state(prov, state):
    path = S3_PROVIDERS[prov]["state"]
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, path)
    try: os.chmod(path, 0o600)
    except OSError: pass

def _sigv4_headers(method, url, payload_hash, cfg, extra=None,
                   region=None):
    """AWS Signature Version 4 headers for one S3 request (stdlib)."""
    region = region or FB_REGION
    u = urllib.parse.urlparse(url)
    now = time.gmtime()
    amz_date = time.strftime("%Y%m%dT%H%M%SZ", now)
    date_stamp = time.strftime("%Y%m%d", now)
    headers = {"host": u.netloc, "x-amz-content-sha256": payload_hash,
               "x-amz-date": amz_date}
    if extra: headers.update({k.lower(): v for k, v in extra.items()})
    signed = ";".join(sorted(headers))
    canon_headers = "".join("%s:%s\n" % (k, headers[k].strip())
                            for k in sorted(headers))
    # url path is already percent-encoded once by s3_request; keep %
    canon_uri = urllib.parse.quote(u.path or "/", safe="/~%")
    canon_qs = "&".join("%s=%s" % (urllib.parse.quote(k, safe="~"),
                                   urllib.parse.quote(v, safe="~"))
                        for k, v in sorted(urllib.parse.parse_qsl(u.query)))
    canon_req = "\n".join([method, canon_uri, canon_qs, canon_headers,
                            signed, payload_hash])
    scope = "%s/%s/s3/aws4_request" % (date_stamp, region)
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                          hashlib.sha256(canon_req.encode()).hexdigest()])
    def _hmac(key, msg):
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()
    k = _hmac(("AWS4" + cfg["secret_key"]).encode(), date_stamp)
    k = _hmac(k, region); k = _hmac(k, "s3"); k = _hmac(k, "aws4_request")
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    out = {"Authorization": "AWS4-HMAC-SHA256 Credential=%s/%s, "
           "SignedHeaders=%s, Signature=%s" %
           (cfg["access_key"], scope, signed, sig),
           "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
    if extra: out.update(extra)
    return out

def s3_request(prov, method, key="", data=None, timeout=300):
    """One signed S3 request. Returns (status, headers, body); HTTP
    errors return their status instead of raising so callers can treat
    404 (missing object) as a normal outcome."""
    p = S3_PROVIDERS[prov]
    cfg = s3_settings(prov)
    if not s3_configured(prov, cfg):
        raise LfsError("尚未配置 %s（Access Key / Secret Key 为空）"
                       % p["label"])
    url = "%s/%s" % (cfg["endpoint"],
                     urllib.parse.quote(cfg["bucket"], safe=""))
    if key: url += "/" + urllib.parse.quote(key, safe="/~")
    payload = data or b""
    payload_hash = hashlib.sha256(payload).hexdigest()
    extra = {"Content-Type": "application/octet-stream"} if data is not None else None
    headers = _sigv4_headers(method, url, payload_hash, cfg, extra,
                             region=p["region"])
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        body = b""
        try: body = e.read()
        except Exception: pass
        return e.code, e.headers, body
    except Exception as e:
        raise LfsError("%s 连接失败：%s" % (p["label"], e))

def s3_head_size(prov, key):
    """Remote object size, or None when the object does not exist."""
    status, headers, _b = s3_request(prov, "HEAD", key, timeout=60)
    if status == 404: return None
    if status != 200:
        raise LfsError("%s HEAD %s 返回 HTTP %s"
                       % (S3_PROVIDERS[prov]["label"], key, status))
    try: return int(headers.get("Content-Length"))
    except Exception: return -1

def s3_test(prov):
    status, _h, body = s3_request(prov, "HEAD", "", timeout=60)
    if status == 200: return True
    raise LfsError("%s 连接测试失败：HTTP %s %s" %
                   (S3_PROVIDERS[prov]["label"], status,
                    body.decode("utf-8", "ignore")[:200]))

def s3_sync_blob(prov, key, blob):
    """Upload one ciphertext blob unless an identical-size object is
    already there. Returns 'uploaded' or 'skipped'."""
    label = S3_PROVIDERS[prov]["label"]
    if s3_head_size(prov, key) == len(blob):
        return "skipped"
    last = None
    for attempt in range(3):
        try:
            status, _h, body = s3_request(prov, "PUT", key, data=blob,
                                          timeout=600)
            if status not in (200, 201):
                raise LfsError("%s PUT %s 返回 HTTP %s %s" %
                               (label, key, status,
                                body.decode("utf-8", "ignore")[:200]))
            if s3_head_size(prov, key) != len(blob):
                raise LfsError("%s 上传后大小校验不一致：%s" % (label, key))
            return "uploaded"
        except Exception as e:
            last = e
            if attempt < 2: time.sleep(2 * (attempt + 1))
    raise last

def _s3_record(prov, key, oid, size):
    with S3_PROVIDERS[prov]["state_lock"]:
        state = _s3_load_state(prov)
        state["synced"][key] = {"oid": oid, "size": size,
                                "at": int(time.time())}
        _s3_save_state(prov, state)

def s3_enqueue_blob(prov, key, blob, oid):
    """Fire-and-forget backup copy of a fresh ciphertext blob.
    Never blocks or fails the main LFS upload path."""
    if not s3_configured(prov): return
    def run():
        try:
            s3_sync_blob(prov, key, blob)
            _s3_record(prov, key, oid, len(blob))
        except Exception as e:
            S3_PROVIDERS[prov]["runtime"]["last_error"] = str(e)[:300]
    threading.Thread(target=run, daemon=True).start()

def _s3_list_ciphertexts():
    """All encrypted/*.enc objects in the GitHub repo as
    [{path, oid, size}], from the repo tree + LFS pointer files so
    orphans are included too. Falls back to the gallery index."""
    cfg = gh_settings()
    out = []
    try:
        tree = gh_api("GET", "/repos/%s/%s/git/trees/%s?recursive=1" %
                      (cfg["owner"], cfg["repo"], cfg["branch"]))
        paths = [t["path"] for t in tree.get("tree", [])
                 if t.get("type") == "blob"
                 and t["path"].startswith("encrypted/")
                 and t["path"].endswith(".enc")]
        if tree.get("truncated"): raise LfsError("仓库树过大被截断")
        # oid/size for gallery items are already in the index; only
        # orphan paths need a contents fetch (avoids ~1000 API calls
        # before every sync run).
        known = {}
        for i in load_json(INDEX, []):
            lfs = i.get("lfs") or {}
            if lfs.get("encrypted") and lfs.get("oid") and lfs.get("path"):
                known[lfs["path"]] = {"path": lfs["path"],
                                      "oid": lfs["oid"],
                                      "size": int(lfs.get("size") or 0)}
        for path in paths:
            if path in known:
                out.append(known[path]); continue
            info = gh_api("GET", "/repos/%s/%s/contents/%s?ref=%s" %
                          (cfg["owner"], cfg["repo"],
                           urllib.parse.quote(path), cfg["branch"]))
            raw = base64.b64decode(info.get("content") or "").decode(
                "utf-8", "ignore")
            m_oid = re.search(r"oid sha256:([0-9a-f]{64})", raw)
            m_size = re.search(r"size (\d+)", raw)
            if m_oid and m_size:
                out.append({"path": path, "oid": m_oid.group(1),
                            "size": int(m_size.group(1))})
        if out: return out
    except Exception:
        pass
    for i in load_json(INDEX, []):
        lfs = i.get("lfs") or {}
        if lfs.get("encrypted") and lfs.get("oid") and lfs.get("path"):
            out.append({"path": lfs["path"], "oid": lfs["oid"],
                        "size": int(lfs.get("size") or 0)})
    return out

def s3_sync_all(prov):
    """Mirror every ciphertext object GitHub LFS -> provider bucket.
    Additive only; existing same-size objects are skipped."""
    p = S3_PROVIDERS[prov]
    if not p["lock"].acquire(blocking=False):
        return False
    def run():
        rt = p["runtime"]
        rt["syncing"] = True
        result = {"total": 0, "uploaded": 0, "skipped": 0, "failed": 0,
                  "errors": []}
        try:
            objects = _s3_list_ciphertexts()
            result["total"] = len(objects)
            # Parallel workers: each object is an LFS download + S3 PUT
            # of ~10MB; single-threaded that is ~0.8MB/s end to end.
            workers = max(1, min(12, int(os.environ.get(
                "S3_SYNC_WORKERS", "3"))))
            res_lock = threading.Lock()
            def one(obj):
                try:
                    if s3_head_size(prov, obj["path"]) == obj["size"]:
                        outcome = "skipped"
                    else:
                        blob = lfs_download(obj["oid"], obj["size"])
                        outcome = s3_sync_blob(prov, obj["path"], blob)
                    _s3_record(prov, obj["path"], obj["oid"], obj["size"])
                    with res_lock: result[outcome] += 1
                except Exception as e:
                    with res_lock:
                        result["failed"] += 1
                        if len(result["errors"]) < 5:
                            result["errors"].append(
                                {"path": obj["path"],
                                 "error": str(e)[:200]})
            if workers == 1:
                for obj in objects: one(obj)
            else:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    list(ex.map(one, objects))
            rt["last_error"] = ("; ".join(
                e["error"] for e in result["errors"]))[:300]
        except Exception as e:
            rt["last_error"] = str(e)[:300]
            result["failed"] += 1
        finally:
            rt["syncing"] = False
            rt["last_run_at"] = int(time.time())
            rt["last_result"] = result
            state = _s3_load_state(prov)
            state["last_run_at"] = rt["last_run_at"]
            state["last_result"] = result
            _s3_save_state(prov, state)
            p["lock"].release()
    threading.Thread(target=run, daemon=True).start()
    return True

def s3_status(prov):
    cfg = s3_settings(prov)
    state = _s3_load_state(prov)
    rt = S3_PROVIDERS[prov]["runtime"]
    items = [i for i in load_json(INDEX, []) if not i.get("deleted_at")]
    total = sum(1 for i in items
                if (i.get("lfs") or {}).get("encrypted"))
    return {"configured": s3_configured(prov, cfg), "bucket": cfg["bucket"],
            "endpoint": cfg["endpoint"],
            "access_masked": ("••••" + cfg["access_key"][-4:])
                if len(cfg["access_key"]) >= 4 else
                ("••••" if cfg["access_key"] else ""),
            "secret_configured": bool(cfg["secret_key"]),
            "total": total, "synced": len(state["synced"]),
            "syncing": rt["syncing"],
            "last_error": rt["last_error"],
            "last_run_at": rt["last_run_at"] or
                           state.get("last_run_at"),
            "last_result": rt["last_result"] or
                           state.get("last_result")}

# Back-compat wrappers (Filebase entry points keep their old names).
def fb_settings(): return s3_settings("filebase")
def fb_configured(cfg=None): return s3_configured("filebase", cfg)
def save_fb_settings(a, s, b, e):
    save_s3_settings("filebase", a, s, b, e)
def fb_enqueue_blob(key, blob, oid):
    s3_enqueue_blob("filebase", key, blob, oid)
def tg_enqueue_blob(key, blob, oid):
    s3_enqueue_blob("tigris", key, blob, oid)
def fb_sync_all(): return s3_sync_all("filebase")
def fb_status(): return s3_status("filebase")


# ---- Quark backup via OpenList (plaintext, manual, selected only) ----
# The gallery talks only to the user's self-hosted OpenList/AList, which
# holds the Quark storage (and its cookie); the gallery never sees the
# Quark cookie. Unlike the Filebase backup this copies PLAINTEXT
# originals, and only for images the user explicitly multi-selects and
# confirms with the "同步到夸克" button: nothing is queued on ingest,
# on LFS migration, or at startup. OpenList credentials live only in
# quark_config.json (mode 600), never in Git, logs, or API responses
# (masked only). Sync is additive: nothing is deleted on either side.
# OpenList API (official docs, fox.oplist.org): POST /api/auth/login
# {username,password} -> data.token, sent as the Authorization header
# (raw JWT, no "Bearer"); POST /api/fs/list|get|mkdir {path,...};
# PUT /api/fs/put with the URL-encoded File-Path header and the raw
# body (As-Task: false for a synchronous upload). Responses are
# {code, message, data} with code 200 on success.
QK_LOCK = threading.Lock()
QK_STATE = {"syncing": False, "last_error": "", "last_run_at": None,
            "last_result": None}
_QK_TOKEN = {"key": "", "token": "", "at": 0}

def qk_validate_base_url(url):
    """OpenList base URL: http/https only, no embedded credentials,
    query or fragment. A path prefix is allowed (reverse-proxy
    subpath deployments). Returns the normalized URL or raises."""
    url = str(url or "").strip().rstrip("/")
    if not url or any(ord(c) < 32 or c.isspace() for c in url):
        raise LfsError("OpenList 地址格式不对")
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.netloc or not u.hostname:
        raise LfsError("OpenList 地址需以 http:// 或 https:// 开头")
    if u.username or u.password:
        raise LfsError("OpenList 地址里不要带账号密码，请填在下面的字段里")
    if u.query or u.fragment:
        raise LfsError("OpenList 地址不要带 ? 或 # 后面的部分")
    return url

def qk_sanitize_remote_path(path, default="/comfyui-gallery"):
    """Normalize an OpenList mount path and reject traversal. Keeps
    unicode segments (e.g. a 夸克 mount name); drops empty and "."
    segments, refuses "..", backslashes and control characters."""
    path = str(path or "").strip() or default
    if len(path) > 512:
        raise LfsError("远程目录太长")
    if "\\" in path or any(ord(c) < 32 for c in path):
        raise LfsError("远程目录格式不对")
    parts = []
    for seg in path.split("/"):
        if seg in ("", "."): continue
        if seg == "..":
            raise LfsError("远程目录不能包含 ..")
        parts.append(seg)
    return "/" + "/".join(parts) if parts else "/"

def qk_validate_folder_name(name):
    """One new folder name from the destination picker: a single
    segment only, no separators/traversal/control chars."""
    name = str(name or "").strip()
    if not name or name in (".", "..") or len(name) > 100:
        raise LfsError("文件夹名不对（1–100 字）")
    if "/" in name or "\\" in name or any(ord(c) < 32 for c in name):
        raise LfsError("文件夹名不能包含 / \\ 或控制字符")
    return name

def _qk_safe_segment(name, fallback):
    name = str(name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = "".join(c for c in name if ord(c) >= 32)
    if name in ("", ".", ".."): return fallback
    return name

def qk_settings():
    cfg = load_json(QUARK_CONFIG, {})
    if not isinstance(cfg, dict): cfg = {}
    try: base_url = qk_validate_base_url(cfg.get("base_url") or "")
    except LfsError: base_url = ""
    try:
        remote_dir = qk_sanitize_remote_path(cfg.get("remote_dir") or "")
    except LfsError:
        remote_dir = "/comfyui-gallery"
    return {"base_url": base_url,
            "username": str(cfg.get("username") or ""),
            "password": str(cfg.get("password") or ""),
            "token": str(cfg.get("token") or ""),
            "remote_dir": remote_dir}

def qk_configured(cfg=None):
    cfg = cfg or qk_settings()
    return bool(cfg["base_url"] and cfg["remote_dir"] and
                (cfg["token"] or (cfg["username"] and cfg["password"])))

def save_qk_settings(base_url, username, password, token, remote_dir):
    cfg = {"base_url": qk_validate_base_url(base_url) if str(base_url or "").strip() else "",
           "username": str(username or "").strip(),
           "password": str(password or ""),
           "token": str(token or "").strip(),
           "remote_dir": qk_sanitize_remote_path(remote_dir)}
    save_private_json(QUARK_CONFIG, cfg)
    _QK_TOKEN.update({"key": "", "token": "", "at": 0})
    return cfg

def _qk_load_state():
    d = load_json(QUARK_STATE, {})
    if not isinstance(d, dict): d = {}
    if not isinstance(d.get("synced"), dict): d["synced"] = {}
    return d

def _qk_save_state(state):
    save_private_json(QUARK_STATE, state)

def _qk_http(cfg, method, path, token="", body=None, data=None,
             headers=None, timeout=120):
    """One OpenList request. Returns the response `data`; raises
    LfsError with the server message (never credentials) otherwise."""
    hdrs = {"User-Agent": "sorrel-gallery"}
    if token: hdrs["Authorization"] = token
    if headers: hdrs.update(headers)
    payload = data
    if body is not None:
        payload = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(cfg["base_url"] + path, data=payload,
                                 method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status = e.code
        try: raw = e.read()
        except Exception: raw = b""
    except Exception as e:
        raise LfsError("OpenList 连接失败：%s" % e)
    try: resp = json.loads(raw.decode("utf-8", "ignore") or "{}")
    except Exception: resp = {}
    code = resp.get("code")
    if status != 200 or (code is not None and code != 200):
        msg = str(resp.get("message") or "").strip()
        raise LfsError("OpenList 接口错误（HTTP %s%s）：%s" %
                       (status, ("/code %s" % code) if code else "",
                        (msg or raw.decode("utf-8", "ignore")[:200])[:200]))
    return resp.get("data")

def qk_login(cfg=None, force=False):
    """JWT for OpenList: a configured token wins; otherwise log in
    with username/password and cache the token in memory only."""
    cfg = cfg or qk_settings()
    if not qk_configured(cfg):
        raise LfsError("尚未配置夸克备份：请先填 OpenList 地址和账号")
    if cfg["token"]: return cfg["token"]
    key = hashlib.sha256(("%s\0%s\0%s" % (cfg["base_url"], cfg["username"],
                                           cfg["password"])).encode()).hexdigest()
    if (not force and _QK_TOKEN["key"] == key and _QK_TOKEN["token"]
            and time.time() - _QK_TOKEN["at"] < 1800):
        return _QK_TOKEN["token"]
    data = _qk_http(cfg, "POST", "/api/auth/login",
                    body={"username": cfg["username"],
                          "password": cfg["password"]}, timeout=60)
    token = str((data or {}).get("token") or "")
    if not token: raise LfsError("OpenList 登录未返回 token")
    _QK_TOKEN.update({"key": key, "token": token, "at": time.time()})
    return token

def qk_api(method, path, body=None, data=None, headers=None, timeout=120,
           cfg=None):
    cfg = cfg or qk_settings()
    token = qk_login(cfg)
    try:
        return _qk_http(cfg, method, path, token, body, data, headers,
                        timeout)
    except LfsError as e:
        # cached JWT may have expired: re-login once and retry
        if cfg["token"] or "401" not in str(e): raise
        token = qk_login(cfg, force=True)
        return _qk_http(cfg, method, path, token, body, data, headers,
                        timeout)

def _qk_not_found(e):
    msg = str(e).lower()
    return ("404" in msg or "not found" in msg or "不存在" in msg
            or "object not found" in msg)

def qk_fs_get(path, cfg=None):
    """Remote object info ({name,size,is_dir,...}) or None."""
    try:
        return qk_api("POST", "/api/fs/get", body={"path": path},
                      timeout=60, cfg=cfg)
    except LfsError as e:
        if _qk_not_found(e): return None
        raise

def qk_fs_list(path, cfg=None):
    return qk_api("POST", "/api/fs/list",
                  body={"path": path, "page": 1, "per_page": 1,
                        "refresh": False}, timeout=60, cfg=cfg)

def qk_list_folders(path):
    """Read-only folder browsing for the destination picker.
    Returns folders (and files, marked) under `path`; a missing
    folder is reported as exists=False (created only on sync /
    explicit mkdir), never created here."""
    path = qk_sanitize_remote_path(path, default="/")
    cfg = qk_settings()
    qk_login(cfg, force=not cfg["token"])
    parent = path.rsplit("/", 1)[0] or "/"
    try:
        data = qk_api("POST", "/api/fs/list",
                      body={"path": path, "page": 1, "per_page": 500,
                            "refresh": False}, timeout=60, cfg=cfg)
    except LfsError as e:
        if _qk_not_found(e):
            return {"path": path, "parent": parent, "exists": False,
                    "folders": [], "files": []}
        raise
    content = (data or {}).get("content") or []
    folders, files = [], []
    for it in content:
        if not isinstance(it, dict): continue
        name = str(it.get("name") or "").strip()
        if not name or name in (".", "..") or "/" in name: continue
        entry = {"name": name,
                 "path": (path.rstrip("/") + "/" + name) if path != "/"
                         else "/" + name,
                 "size": int(it.get("size") or 0)}
        (folders if it.get("is_dir") else files).append(entry)
    folders.sort(key=lambda e: e["name"].lower())
    files.sort(key=lambda e: e["name"].lower())
    return {"path": path, "parent": parent, "exists": True,
            "folders": folders, "files": files}

def qk_mkdir(path, name):
    """Create one folder inside `path`. Explicit user action only
    (picker 新建文件夹 button); parents are created as needed."""
    parent = qk_sanitize_remote_path(path, default="/")
    name = qk_validate_folder_name(name)
    target = (parent.rstrip("/") + "/" + name) if parent != "/" \
        else "/" + name
    cfg = qk_settings()
    qk_login(cfg, force=not cfg["token"])
    info = qk_fs_get(target, cfg=cfg)
    if info is not None:
        if info.get("is_dir"):
            raise LfsError("文件夹已存在：%s" % target)
        raise LfsError("同名文件已存在：%s" % target)
    qk_ensure_dir(target, cfg=cfg)
    return {"path": target, "parent": parent, "name": name}

def qk_test():
    """Read-only connection test: login + list the remote folder.
    Writes nothing; a missing folder is reported, not created
    (creation happens only on a manual sync)."""
    cfg = qk_settings()
    qk_login(cfg, force=not cfg["token"])
    try:
        qk_fs_list(cfg["remote_dir"], cfg=cfg)
        return {"remote_exists": True}
    except LfsError as e:
        if _qk_not_found(e): return {"remote_exists": False}
        raise

def qk_ensure_dir(path, cfg=None):
    """Create a remote directory chain. Manual-sync only."""
    path = qk_sanitize_remote_path(path, default="/")
    cur = ""
    for seg in [s for s in path.split("/") if s]:
        cur += "/" + seg
        info = qk_fs_get(cur, cfg=cfg)
        if info is not None:
            if not info.get("is_dir"):
                raise LfsError("远程路径已存在且不是文件夹：%s" % cur)
            continue
        try:
            qk_api("POST", "/api/fs/mkdir", body={"path": cur},
                   timeout=60, cfg=cfg)
        except LfsError as e:
            if "exist" not in str(e).lower() and "已存在" not in str(e):
                raise

def _qk_remote_hash_matches(info, blob):
    """True only when OpenList reports a content hash for the remote
    object and it matches blob (sha256/sha1/md5 in hashinfo).
    Same name + same size is NOT proof of same content."""
    hi = (info or {}).get("hashinfo") or {}
    if not isinstance(hi, dict):
        return False
    for algo in ("sha256", "sha1", "md5"):
        want = str(hi.get(algo) or "").lower()
        if want and hashlib.new(algo, blob).hexdigest() == want:
            return True
    return False

def qk_upload_blob(remote_path, blob, cfg=None):
    """Upload one plaintext, metadata-stripped original and verify
    the remote size afterwards. Always uploads: the skip decision
    (verified same content in the exact destination) is the
    caller's, never a same-name/same-size guess here."""
    cfg = cfg or qk_settings()
    remote_path = qk_sanitize_remote_path(remote_path, default="/")
    last = None
    for attempt in range(3):
        try:
            qk_api("PUT", "/api/fs/put", data=blob, timeout=900, cfg=cfg,
                   headers={"File-Path": urllib.parse.quote(
                                remote_path, safe=""),
                            "As-Task": "false", "Overwrite": "true",
                            "Content-Type": "application/octet-stream",
                            "Content-Length": str(len(blob))})
            info = qk_fs_get(remote_path, cfg=cfg)
            if info is None or int(info.get("size") or -1) != len(blob):
                raise LfsError("夸克上传后大小校验不一致：%s" % remote_path)
            return "uploaded"
        except Exception as e:
            last = e
            if attempt < 2: time.sleep(2 * (attempt + 1))
    raise last

def qk_remote_path(item, cfg=None, target_dir=None, date_subfolder=True):
    """<target>/<date?>/<original filename>, all sanitized.
    target_dir defaults to the configured remote_dir; the picker
    passes a custom destination, date_subfolder toggles the
    per-date level (default on, preserving old behavior)."""
    cfg = cfg or qk_settings()
    base = qk_sanitize_remote_path(target_dir or cfg["remote_dir"],
                                   default="/")
    # Date folder = image ingest date in the gallery timezone.
    # item["date"] was stamped in server time (UTC on altare), so
    # early-morning CST images landed in yesterday's folder.
    if item.get("uploaded_at"):
        date = gallery_date(item["uploaded_at"])
    else:
        date = _qk_safe_segment(item.get("date") or "", "")
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            date = gallery_date()
    ext = os.path.splitext(item.get("relpath") or "")[1].lower()
    name = _qk_safe_segment(item.get("original_name") or "",
                            item["id"] + (ext or ".png"))
    if ext and not name.lower().endswith(ext):
        name += ext
    if date_subfolder:
        return "%s/%s/%s" % (base.rstrip("/"), date, name)
    return "%s/%s" % (base.rstrip("/"), name)

def qk_original_bytes(item):
    """Plaintext original bytes: local file first; when the local
    copy was cleaned up, pull + decrypt from GitHub LFS via the
    existing ensure_original_path. Raises when unavailable."""
    fp = item_path(item)
    if not os.path.isfile(fp):
        fp = ensure_original_path(item)
    if not fp or not os.path.isfile(fp):
        raise LfsError("原图拿不到（本地已清理且 LFS 中也没有）")
    with open(fp, "rb") as f: data = f.read()
    sha = item.get("sha256")
    if sha and hashlib.sha256(data).hexdigest() != sha:
        raise LfsError("原图 sha256 校验不一致，已跳过")
    return data

def _qk_record(image_id, remote_path, size, sha):
    state = _qk_load_state()
    now = int(time.time())
    state["synced"][image_id] = {"remote_path": remote_path,
                                 "size": size, "sha256": sha,
                                 "metadata_stripped": True,
                                 "at": now, "synced_at": now}
    _qk_save_state(state)

def qk_sync_selected(ids, target_dir=None, date_subfolder=True,
                     set_default=False, package_id="", job_id=None):
    """Background manual sync of exactly the selected images to
    target_dir (default: configured remote_dir). Returns the sync
    job id, or None when a sync is already running. Manual only —
    callers are the picker confirm button / publish page; nothing
    here runs automatically."""
    target = qk_sanitize_remote_path(
        target_dir, default="/") if target_dir else None
    ids = list(dict.fromkeys(str(i) for i in ids))
    if job_id:
        # retry runner: wait for the running sync to finish
        while not QK_LOCK.acquire(timeout=2):
            if _sync_cancelled(job_id):
                JOB_STORE.update(job_id, status="cancelled",
                                 label="已取消")
                return job_id
    elif not QK_LOCK.acquire(blocking=False):
        return None
    if not job_id:
        job_id = _sync_job_create(
            "quark", ids, "同步到夸克 · %d 张" % len(ids),
            {"target_dir": target or "",
             "date_subfolder": bool(date_subfolder),
             "set_default": bool(set_default),
             "package_id": package_id or ""})
    def run():
        QK_STATE["syncing"] = True
        QK_STATE["job_id"] = job_id
        items0 = {i["id"]: i for i in load_json(INDEX, [])}
        prog = SyncProgress(
            job_id, "quark", len(ids),
            sum(int((items0.get(i) or {}).get("size") or 0)
                for i in ids),
            target_dir=target or "", package_id=package_id or "")
        result = {"total": len(ids), "uploaded": 0, "skipped": 0,
                  "failed": 0, "errors": []}
        cancelled = False
        fatal = ""
        try:
            cfg = qk_settings()
            if not qk_configured(cfg):
                raise LfsError("尚未配置夸克备份")
            qk_login(cfg, force=not cfg["token"])
            dest = target or cfg["remote_dir"]
            if set_default and dest != cfg["remote_dir"]:
                save_qk_settings(cfg["base_url"], cfg["username"],
                                 cfg["password"], cfg["token"], dest)
                cfg = qk_settings()
            # remember last-used destination for the picker
            st0 = _qk_load_state()
            st0["last_target_dir"] = dest
            st0["last_date_subfolder"] = bool(date_subfolder)
            _qk_save_state(st0)
            qk_ensure_dir(dest, cfg=cfg)
            items = {i["id"]: i for i in load_json(INDEX, [])
                     if not i.get("deleted_at")}
            state = _qk_load_state()
            ensured = {dest}
            prog.target_dir = dest
            prog.push()
            for iid in ids:
                if _sync_cancelled(job_id):
                    cancelled = True
                    break
                item = items.get(iid)
                prog.set_current(
                    iid, (item or {}).get("original_name") or iid)
                try:
                    if not item:
                        raise LfsError("图片不存在或已删除")
                    # Quark copies are plaintext but metadata-free:
                    # strip ComfyUI prompt/workflow + EXIF losslessly
                    # (pixels verbatim). The stored gallery original
                    # keeps its metadata. sha/size below are of the
                    # stripped bytes, so skip/conflict checks compare
                    # against what actually lands on Quark; a file
                    # synced before this change (unstripped, recorded
                    # sha differs) is not wrongly skipped — it takes
                    # the conflict-rename path and a clean copy is
                    # added alongside, nothing deleted.
                    data = strip_export_metadata(
                        qk_original_bytes(item))
                    sha = hashlib.sha256(data).hexdigest()
                    remote = qk_remote_path(item, cfg, dest,
                                            date_subfolder)
                    rec = state["synced"].get(iid) or {}
                    recorded = ""
                    if rec.get("sha256") == sha and rec.get("remote_path"):
                        # reuse the recorded path only when it is in
                        # the same destination folder; choosing a
                        # new location copies there instead
                        cand = qk_sanitize_remote_path(
                            rec["remote_path"], default="/")
                        if (cand.rsplit("/", 1)[0] or "/") == \
                                (remote.rsplit("/", 1)[0] or "/"):
                            recorded = cand
                            remote = cand
                    parent = remote.rsplit("/", 1)[0] or "/"
                    if parent not in ensured:
                        qk_ensure_dir(parent, cfg=cfg)
                        ensured.add(parent)
                    # Skip ONLY on verified same content in the exact
                    # destination: remote hash match, or our own sync
                    # record (same sha, same path) + size still there.
                    # Same name with anything else = a different image
                    # squatting on the name: rename, never skip/overwrite.
                    outcome = reason = ""
                    info = qk_fs_get(remote, cfg=cfg)
                    if info is not None and not info.get("is_dir"):
                        if _qk_remote_hash_matches(info, data):
                            outcome, reason = "skipped", "已在目标文件夹（内容一致）"
                        elif recorded and remote == recorded and \
                                int(info.get("size") or -1) == len(data):
                            outcome, reason = "skipped", "已同步过（记录核实）"
                        else:
                            stem, ext = os.path.splitext(remote)
                            base_remote = "%s-%s%s" % (stem, iid[:8], ext)
                            remote, n = base_remote, 2
                            while True:
                                alt = qk_fs_get(remote, cfg=cfg)
                                if alt is None or alt.get("is_dir"):
                                    break
                                if _qk_remote_hash_matches(alt, data) or \
                                        (recorded and remote == recorded
                                         and int(alt.get("size") or -1)
                                         == len(data)):
                                    outcome, reason = ("skipped",
                                        "已在目标文件夹（改名副本，内容一致）")
                                    break
                                stem2, ext2 = os.path.splitext(base_remote)
                                remote = "%s-%d%s" % (stem2, n, ext2)
                                n += 1
                            if not outcome:
                                reason = "同名不同图，已改名上传"
                    if not outcome:
                        parent = remote.rsplit("/", 1)[0] or "/"
                        if parent not in ensured:
                            qk_ensure_dir(parent, cfg=cfg)
                            ensured.add(parent)
                        outcome = qk_upload_blob(remote, data, cfg=cfg)
                    result[outcome] += 1
                    prog.record(iid, item.get("original_name") or iid,
                                outcome, len(data), reason=reason,
                                remote_path=remote)
                    _qk_record(iid, remote, len(data), sha)
                    state = _qk_load_state()
                except Exception as e:
                    result["failed"] += 1
                    prog.record(
                        iid,
                        (item or {}).get("original_name") or iid,
                        "failed", 0, str(e)[:300])
                    if len(result["errors"]) < 5:
                        result["errors"].append(
                            {"id": iid, "error": str(e)[:200]})
            QK_STATE["last_error"] = ("; ".join(
                e["error"] for e in result["errors"]))[:300]
        except Exception as e:
            fatal = str(e)[:300]
            QK_STATE["last_error"] = fatal
            result["failed"] = result["total"] - result["uploaded"] \
                - result["skipped"]
            if not result["errors"]:
                result["errors"].append({"id": "", "error": str(e)[:200]})
        finally:
            prog.finish(cancelled=cancelled, fatal=fatal)
            QK_STATE["syncing"] = False
            QK_STATE["last_run_at"] = int(time.time())
            QK_STATE["last_result"] = result
            state = _qk_load_state()
            state["last_run_at"] = QK_STATE["last_run_at"]
            state["last_result"] = result
            _qk_save_state(state)
            QK_LOCK.release()
    threading.Thread(target=run, daemon=True).start()
    return job_id

def annotate_sync_state(items):
    """Copies of items with per-image sync badges for the UI:
    quark_sync {remote_path, at} from the sync record (only ever
    written on verified upload/skip), github_sync bool from the
    LFS oid. Historical records backfill the badge automatically."""
    synced = (_qk_load_state().get("synced") or {})
    out = []
    for i in items:
        i = dict(i)
        rec = synced.get(i.get("id")) or {}
        synced_at = rec.get("synced_at") or rec.get("at")
        i["quark_sync"] = ({"remote_path": rec.get("remote_path", ""),
                            "at": synced_at, "synced_at": synced_at}
                           if rec.get("remote_path") else None)
        i["github_sync"] = bool((i.get("lfs") or {}).get("oid"))
        i["platform"] = platform_of(i)
        out.append(i)
    return out

def qk_status():
    cfg = qk_settings()
    state = _qk_load_state()
    def masked(s):
        return ("••••" + s[-4:]) if len(s) >= 4 else ("••••" if s else "")
    return {"configured": qk_configured(cfg), "base_url": cfg["base_url"],
            "username": cfg["username"], "remote_dir": cfg["remote_dir"],
            "password_configured": bool(cfg["password"]),
            "password_masked": masked(cfg["password"]),
            "token_configured": bool(cfg["token"]),
            "token_masked": masked(cfg["token"]),
            "synced": len(state["synced"]),
            "last_target_dir": state.get("last_target_dir") or "",
            "last_date_subfolder": state.get(
                "last_date_subfolder", True),
            "syncing": QK_STATE["syncing"],
            "sync_job": _latest_sync_job("quark"),
            "last_error": QK_STATE["last_error"],
            "last_run_at": QK_STATE["last_run_at"] or
                           state.get("last_run_at"),
            "last_result": QK_STATE["last_result"] or
                           state.get("last_result")}

def qk_status_public():
    """Quark status for API v1: destinations + sync outcome only.
    Never carries the OpenList base_url, username, password or token
    (not even masked) — those stay web-settings-only."""
    st = qk_status()
    return {"configured": st["configured"],
            "default_dir": st["remote_dir"],
            "last_target_dir": st["last_target_dir"],
            "last_date_subfolder": st["last_date_subfolder"],
            "synced_count": st["synced"],
            "syncing": st["syncing"],
            "sync_job": st.get("sync_job"),
            "last_error": st["last_error"],
            "last_run_at": st["last_run_at"],
            "last_result": st["last_result"]}

def backup_status_public():
    """Whitelisted backup report (written by the backup job via the
    upload token): at/ok/files/bytes/error only, types coerced, so a
    stray field in backup_status.json can never leak via the API."""
    d = load_json(BACKUP_STATUS, None)
    if not isinstance(d, dict):
        return None
    def _int(v):
        try: return max(0, int(v))
        except (TypeError, ValueError): return 0
    return {"at": _int(d.get("at")), "ok": bool(d.get("ok")),
            "files": _int(d.get("files")), "bytes": _int(d.get("bytes")),
            "error": str(d.get("error") or "")[:300]}

def source_public(s):
    """ComfyUI source for API v1: identity + pull status, no tokens.
    The URL is re-normalized and any userinfo stripped (stored URLs
    already drop query/fragment via normalize_source_url)."""
    url = normalize_source_url(s.get("url") or "") or ""
    if url:
        u = urllib.parse.urlparse(url)
        if u.username or u.password:
            host = u.hostname or ""
            if u.port: host += ":%d" % u.port
            url = urllib.parse.urlunparse(
                (u.scheme, host, u.path, "", "", ""))
    return {"id": s.get("id", ""), "name": s.get("name", ""),
            "url": url, "enabled": bool(s.get("enabled", True)),
            "status": s.get("status", "unknown"),
            "last_ok_at": s.get("last_ok_at"),
            "last_check_at": s.get("last_check_at"),
            "last_error": str(s.get("last_error") or "")[:200],
            "pulled_count": s.get("pulled_count", 0),
            "created_at": s.get("created_at")}

def _prompt_tokens(t):
    return set(w for w in re.split(
        r"[^a-z0-9\u4e00-\u9fff]+", str(t or "").lower())
        if len(w) > 1)

def group_images(items):
    """Server-side port of the web UI's groupImages (index.html),
    same conservative rule: exact same prompt, or prompt token
    Jaccard >= 0.88 AND (shared tag or <= 2 days apart). Input order
    is preserved inside groups; groups sort by newest member first.
    Returns (groups, singles) as lists of items."""
    groups, used = [], set()
    by_prompt = {}
    for i in items:
        k = (i.get("prompt") or "").strip().lower()
        if k: by_prompt.setdefault(k, []).append(i)
    for m in by_prompt.values():
        if len(m) >= 2:
            groups.append(m)
            used.update(i["id"] for i in m)
    rest = [i for i in items
            if i["id"] not in used and (i.get("prompt") or "").strip()]
    toks = {i["id"]: _prompt_tokens(i.get("prompt")) for i in rest}
    for a in range(len(rest)):
        if rest[a]["id"] in used: continue
        grp = [rest[a]]
        for b in range(a + 1, len(rest)):
            if rest[b]["id"] in used: continue
            A, B = toks[rest[a]["id"]], toks[rest[b]["id"]]
            if not A or not B: continue
            jac = len(A & B) / len(A | B)
            shared_tag = bool(set(rest[a].get("tags") or [])
                              & set(rest[b].get("tags") or []))
            close_time = abs((rest[a].get("uploaded_at") or 0)
                             - (rest[b].get("uploaded_at") or 0)) \
                <= 2 * 86400
            if jac >= 0.88 and (shared_tag or close_time):
                grp.append(rest[b])
        if len(grp) >= 2:
            groups.append(grp)
            used.update(i["id"] for i in grp)
    groups.sort(key=lambda g: max(i.get("uploaded_at") or 0
                                  for i in g), reverse=True)
    return groups, [i for i in items if i["id"] not in used]


def share_token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()

def share_public(share, now=None):
    """Share record as exposed to the logged-in UI: never carries the
    token or its hash."""
    now = time.time() if now is None else now
    out = {"id": share["id"], "kind": share.get("kind", "image"),
            "image_id": share.get("image_id"),
            "package_id": share.get("package_id"),
            "created_at": share["created_at"],
            "expires_at": share["expires_at"],
            "allow_download": bool(share.get("allow_download")),
            "expired": share["expires_at"] <= now}
    if out["kind"] == "collection":
        ids = share.get("image_ids") or []
        out["image_ids"] = ids
        out["image_count"] = len(ids)
        out["thumb_id"] = ids[0] if ids else None
    if out["kind"] == "package":
        pkg = next((p for p in load_json(PKG_INDEX, [])
                    if p["id"] == share.get("package_id")), None)
        out["package_title"] = pkg.get("title", "") if pkg else ""
        out["image_count"] = len(pkg.get("image_ids", [])) if pkg else 0
        out["thumb_id"] = (pkg["image_ids"][0]
                           if pkg and pkg.get("image_ids") else None)
    return out

def find_share(token):
    if not token or len(token) > 128: return None
    digest = share_token_hash(token)
    for share in load_shares():
        if hmac.compare_digest(str(share.get("token_hash", "")), digest):
            return share
    return None

_SHARE_CSS = (
    "*{box-sizing:border-box}body{margin:0;min-height:100dvh;display:flex;"
    "flex-direction:column;align-items:center;justify-content:center;gap:18px;"
    "padding:24px 16px calc(24px + env(safe-area-inset-bottom));background:#f5f5f7;"
    "color:#1d1d1f;font-family:system-ui,-apple-system,'PingFang SC',"
    "'Microsoft YaHei',sans-serif}"
    "img{max-width:min(100%,1100px);max-height:82dvh;border-radius:18px;"
    "box-shadow:rgba(0,0,0,.16) 0 12px 40px;background:#e8e8ed}"
    "a.btn{display:inline-block;background:#0066cc;color:#fff;text-decoration:none;"
    "padding:12px 26px;border-radius:999px;font-size:15px;min-height:44px}"
    "a.btn:active{transform:scale(.96)}"
    ".note{color:#6e6e73;font-size:13px;margin:0;text-align:center}"
    "h1{font-size:21px;font-weight:600;margin:0}")

def share_page_html(token, allow_download):
    # Relative src/href ("<token>/preview") so the page works both at
    # /s/<token> and under the /gallery/ prefix. No image metadata
    # (prompt/model/filename/category) is ever rendered here.
    t = urllib.parse.quote(token, safe="")
    dl = f'<a class="btn" href="{t}/download">下载原图</a>' if allow_download else ""
    return ("<!DOCTYPE html><html lang=\"zh\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<meta name=\"robots\" content=\"noindex,nofollow\">"
            "<title>分享图片</title><style>" + _SHARE_CSS + "</style></head><body>"
            f"<img src=\"{t}/preview\" alt=\"分享图片\">{dl}"
            "<p class=\"note\">临时分享链接，到期后自动失效</p>"
            "</body></html>")

_PKG_SHARE_CSS = (
    "*{box-sizing:border-box}body{margin:0;min-height:100dvh;"
    "background:#f5f5f7;color:#1d1d1f;font-family:system-ui,-apple-system,"
    "'PingFang SC','Microsoft YaHei',sans-serif;padding:24px 16px "
    "calc(32px + env(safe-area-inset-bottom))}"
    ".wrap{max-width:980px;margin:0 auto;display:flex;flex-direction:"
    "column;gap:16px}h1{font-size:22px;font-weight:650;margin:0;"
    "line-height:1.35}.body{font-size:15px;line-height:1.65;margin:0;"
    "white-space:pre-wrap}.tags{color:#0066cc;font-size:14px;margin:0}"
    ".grid{display:flex;flex-wrap:wrap;gap:6px}"
    ".grid img{height:180px;flex:1 1 auto;object-fit:cover;"
    "border-radius:12px;background:#e8e8ed;min-width:0}"
    "@media(max-width:560px){.grid img{height:120px}}"
    ".row{display:flex;gap:10px;flex-wrap:wrap}"
    "button,a.btn{border:0;cursor:pointer;display:inline-flex;"
    "align-items:center;justify-content:center;background:#0066cc;"
    "color:#fff;text-decoration:none;padding:12px 24px;"
    "border-radius:999px;font-size:15px;min-height:44px;font-family:inherit}"
    "button.ghost{background:#fff;color:#1d1d1f;border:1px solid #d2d2d7}"
    "button:active,a.btn:active{transform:scale(.96)}"
    "button[disabled]{opacity:.55}"
    ".note{color:#6e6e73;font-size:13px;margin:0;text-align:center}")

def package_share_page_html(token, pkg, items, allow_download):
    """Public package share page: previews + copy only. No prompt /
    model / filename metadata is ever rendered here."""
    t = urllib.parse.quote(token, safe="")
    title = html.escape(pkg.get("title", "") or "分享发布包")
    body = html.escape(pkg.get("body", ""))
    tags = html.escape(" ".join(pkg.get("hashtags", [])))
    def _flex(it):
        try:
            return max(0.4, min(2.4, float(it["width"]) / float(it["height"])))
        except Exception:
            return 1.0
    imgs = "".join(
        '<img loading="lazy" style="flex:%.2f 1 0" src="%s/preview/%d" '
        'alt="分享图片 %d">' % (_flex(it), t, n, n + 1)
        for n, it in enumerate(items))
    dl = ('<button id="dl" onclick="dl()">下载 ZIP</button>'
          if allow_download else "")
    script = (
        "<script>var T=" + json.dumps(t) + ";"
        "function cp(){var s=document.getElementById('copy').textContent;"
        "function done(){var b=document.getElementById('cp');"
        "b.textContent='已复制';setTimeout(function(){"
        "b.textContent='复制文案'},1600)}"
        "if(navigator.clipboard&&navigator.clipboard.writeText){"
        "navigator.clipboard.writeText(s).then(done,function(){fb()})}"
        "else fb();function fb(){var ta=document.createElement('textarea');"
        "ta.value=s;document.body.appendChild(ta);ta.select();"
        "try{document.execCommand('copy')}catch(e){}ta.remove();done()}}"
        "function dl(){var b=document.getElementById('dl');"
        "b.disabled=true;b.textContent='打包中…';"
        "function poll(){fetch(T+'/prepare',{method:'POST'})"
        ".then(function(r){return r.json()}).then(function(d){"
        "if(d.state==='ready'){b.textContent='开始下载';"
        "location.href=T+'/download';"
        "setTimeout(function(){b.disabled=false;"
        "b.textContent='下载 ZIP'},3000)}"
        "else if(d.state==='error'){b.disabled=false;"
        "b.textContent='打包失败，重试';alert(d.error||'打包失败')}"
        "else{b.textContent='打包中 '+d.done+'/'+d.total+' 张…';"
        "setTimeout(poll,2000)}})"
        ".catch(function(){setTimeout(poll,3000)})}poll()}"
        "</script>")
    copy = copy_text(pkg)
    return ("<!DOCTYPE html><html lang=\"zh\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,"
            "initial-scale=1\">"
            "<meta name=\"robots\" content=\"noindex,nofollow\">"
            "<title>" + title + "</title><style>" + _PKG_SHARE_CSS +
            "</style></head><body><div class=\"wrap\">"
            "<h1>" + title + "</h1>"
            + (('<p class="body">' + body + "</p>") if body else "")
            + (('<p class="tags">' + tags + "</p>") if tags else "")
            + '<div class="row"><button class="ghost" id="cp" '
              'onclick="cp()">复制文案</button>' + dl + "</div>"
            + '<div class="grid">' + imgs + "</div>"
            + '<p class="note">临时分享链接，到期后自动失效 · 共 '
            + str(len(items)) + " 张图</p>"
            + '<pre id="copy" hidden>' + html.escape(copy) + "</pre>"
            + "</div>" + script + "</body></html>")

def collection_share_page_html(token, items, allow_download):
    """Public multi-image share: masonry previews + tap-to-view detail.
    No prompt/model/filename/evaluation/note metadata is rendered here."""
    t = urllib.parse.quote(token, safe="")
    cards = "".join(
        '<figure><img loading="lazy" src="%s/preview/%d" alt="分享图片 %d" '
        'onclick="view(%d)"></figure>' % (t, n, n + 1, n)
        for n in range(len(items)))
    dl = "true" if allow_download else "false"
    script = ("<script>var T=" + json.dumps(t) + ",DL=" + dl + ",N="
              + str(len(items)) + ";var cur=0;"
              "function view(n){cur=n;var v=document.getElementById('view');"
              "document.getElementById('vimg').src=T+'/preview/'+n;"
              "document.getElementById('vcount').textContent=(n+1)+' / '+N;"
              "var d=document.getElementById('vdl'),c=document.getElementById('vclean');"
              "if(DL){d.href=T+'/download/'+n;c.href=T+'/download/'+n+'?clean=1'}"
              "v.classList.add('show')}"
              "function step(d){view((cur+d+N)%N)}"
              "function shut(){document.getElementById('view').classList.remove('show')}"
              "document.addEventListener('keydown',function(e){"
              "if(!document.getElementById('view').classList.contains('show'))return;"
              "if(e.key==='Escape')shut();"
              "if(e.key==='ArrowRight')step(1);if(e.key==='ArrowLeft')step(-1)})"
              "</script>")
    dlrow = ('<div class="vrow"><a class="btn" id="vdl" href="#">下载原图</a>'
             '<a class="btn ghost" id="vclean" href="#">下载去元数据版</a></div>'
             if allow_download else "")
    return ("<!DOCTYPE html><html lang=\"zh\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,"
            "initial-scale=1\">"
            "<meta name=\"robots\" content=\"noindex,nofollow\">"
            "<title>分享图片</title><style>" + _PKG_SHARE_CSS +
            ".masonry{columns:2;column-gap:8px}"
            "@media(min-width:700px){.masonry{columns:3;column-gap:12px}}"
            "@media(min-width:1100px){.masonry{columns:4}}"
            ".masonry figure{margin:0 0 8px;break-inside:avoid}"
            ".masonry img{width:100%;display:block;border-radius:12px;"
            "background:#e8e8ed;cursor:pointer}"
            "#view{position:fixed;inset:0;background:rgba(0,0,0,.94);"
            "display:none;flex-direction:column;align-items:center;"
            "justify-content:center;gap:14px;padding:20px 14px;"
            "z-index:9}#view.show{display:flex}"
            "#vimg{max-width:100%;max-height:76dvh;border-radius:14px}"
            ".vrow{display:flex;gap:10px;flex-wrap:wrap;justify-content:center}"
            ".vnav{position:absolute;top:50%;transform:translateY(-50%);"
            "width:48px;height:48px;border-radius:50%;padding:0;"
            "background:rgba(255,255,255,.16);font-size:22px}"
            "#vprev{left:10px}#vnext{right:10px}"
            "#vclose{position:absolute;top:14px;right:14px;width:48px;"
            "height:48px;border-radius:50%;padding:0;"
            "background:rgba(255,255,255,.16);font-size:20px}"
            "#vcount{color:#fff;font-size:14px}"
            "a.btn.ghost{background:#fff;color:#1d1d1f}"
            "</style></head><body><div class=\"wrap\">"
            "<h1>分享图片</h1>"
            '<div class="masonry">' + cards + "</div>"
            '<p class="note">临时分享链接，到期后自动失效 · 共 '
            + str(len(items)) + " 张图</p></div>"
            '<div id="view" role="dialog" aria-label="查看图片">'
            '<button id="vclose" onclick="shut()" aria-label="关闭">✕</button>'
            '<button class="vnav" id="vprev" onclick="step(-1)" aria-label="上一张">‹</button>'
            '<img id="vimg" alt="分享图片">'
            '<button class="vnav" id="vnext" onclick="step(1)" aria-label="下一张">›</button>'
            '<div id="vcount"></div>' + dlrow + "</div>"
            + script + "</body></html>")


def share_gone_html():
    # One generic page for expired / revoked / unknown / deleted-image
    # links: never reveals which case it is.
    return ("<!DOCTYPE html><html lang=\"zh\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<meta name=\"robots\" content=\"noindex,nofollow\">"
            "<title>链接已失效</title><style>" + _SHARE_CSS + "</style></head><body>"
            "<h1>链接已失效</h1>"
            "<p class=\"note\">这个分享链接已过期或已被撤销。</p>"
            "</body></html>")

def thumb_path(iid):
    return os.path.join(THUMBS, iid + ".jpg")

def is_video_bytes(data):
    return bool(data) and len(data) > 12 and data[4:8] == b"ftyp"

def is_video_item(item):
    return bool(item) and (item.get("kind") == "video" or
                           str(item.get("relpath", "")).lower().endswith(".mp4"))

def mp4_meta(src):
    """(width, height, duration_seconds) from MP4 boxes, stdlib only.
    src: bytes or file path. Any field may be None."""
    try:
        if isinstance(src, (bytes, bytearray)):
            data = bytes(src)
        else:
            with open(src, "rb") as f:
                data = f.read(64 * 1024 * 1024)
    except Exception:
        return None, None, None
    width = height = None
    duration = None
    def boxes(buf, start, end):
        i = start
        while i + 8 <= end:
            size = struct.unpack(">I", buf[i:i + 4])[0]
            typ = buf[i + 4:i + 8]
            hdr = 8
            if size == 1 and i + 16 <= end:
                size = struct.unpack(">Q", buf[i + 8:i + 16])[0]; hdr = 16
            elif size == 0:
                size = end - i
            if size < hdr or i + size > end + 8:
                break
            yield typ, i + hdr, min(i + size, end)
            i += size
    def walk(buf, start, end, depth=0):
        nonlocal width, height, duration
        if depth > 6:
            return
        for typ, a, b in boxes(buf, start, end):
            if typ == b"mvhd" and b - a >= 20:
                ver = buf[a]
                try:
                    if ver == 1 and b - a >= 32:
                        scale = struct.unpack(">I", buf[a + 20:a + 24])[0]
                        dur = struct.unpack(">Q", buf[a + 24:a + 32])[0]
                    else:
                        scale = struct.unpack(">I", buf[a + 12:a + 16])[0]
                        dur = struct.unpack(">I", buf[a + 16:a + 20])[0]
                    if scale:
                        duration = round(dur / scale, 3)
                except Exception:
                    pass
            elif typ == b"tkhd" and b - a >= 8:
                try:
                    w = struct.unpack(">I", buf[b - 8:b - 4])[0] >> 16
                    h = struct.unpack(">I", buf[b - 4:b])[0] >> 16
                    if w and h and (width is None or w * h > width * height):
                        width, height = w, h
                except Exception:
                    pass
            elif typ in (b"moov", b"trak", b"mdia", b"minf", b"stbl"):
                walk(buf, a, b, depth + 1)
    try:
        walk(data, 0, len(data))
    except Exception:
        pass
    return width, height, duration

def _video_frame(src_path, max_edge):
    """First-frame PIL image via ffmpeg if available, else None."""
    ff = shutil.which("ffmpeg") or next(
        (c for c in (os.path.join(BASE, "bin", "ffmpeg"),
                     os.path.join(BASE, "bin", "ffmpeg.exe"))
         if os.path.isfile(c)), None)
    if not ff or Image is None or not src_path or not os.path.isfile(src_path):
        return None
    try:
        out = subprocess.run(
            [ff, "-v", "error", "-ss", "0.5", "-i", src_path,
             "-frames:v", "1", "-vf",
             "scale='min(%d,iw)':-2" % max_edge,
             "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
            capture_output=True, timeout=60)
        if out.returncode == 0 and out.stdout:
            return Image.open(io.BytesIO(out.stdout)).convert("RGB")
    except Exception:
        pass
    return None

def _video_placeholder(w, h, max_edge):
    """Light placeholder with a play triangle when no ffmpeg frame."""
    if Image is None:
        return None
    w = w or 1280; h = h or 720
    scale = min(1.0, max_edge / max(w, h))
    pw, ph = max(64, int(w * scale)), max(64, int(h * scale))
    im = Image.new("RGB", (pw, ph), (232, 232, 237))
    try:
        d = ImageDraw.Draw(im)
        r = max(18, min(pw, ph) // 5)
        cx, cy = pw // 2, ph // 2
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(60, 60, 67))
        t = r * 0.55
        d.polygon([(cx - t * 0.6, cy - t), (cx - t * 0.6, cy + t),
                   (cx + t, cy)], fill=(255, 255, 255))
    except Exception:
        pass
    return im

def _src_is_video(src):
    if isinstance(src, (bytes, bytearray)):
        return is_video_bytes(src)
    return str(src).lower().endswith(".mp4")

def make_thumb(src, iid):
    """src: bytes or file path. Returns True if thumbnail exists afterwards."""
    tp = thumb_path(iid)
    if os.path.isfile(tp): return True
    if Image is None: return False
    try:
        if _src_is_video(src):
            im = _video_frame(src if isinstance(src, str) else None, 480)
            if im is None:
                w, h, _d = mp4_meta(src)
                im = _video_placeholder(w, h, 480)
            if im is None: return False
        else:
            im = Image.open(io.BytesIO(src) if isinstance(src, (bytes, bytearray)) else src)
            im = im.convert("RGB")
        im.thumbnail((480, 480), Image.LANCZOS)
        tmp = tp + ".tmp"
        im.save(tmp, "JPEG", quality=80)
        os.replace(tmp, tp)
        return True
    except Exception:
        return False

def preview_file(iid):
    """Existing preview path, or None."""
    for ext in (".webp", ".jpg"):
        p = os.path.join(PREVIEWS, iid + ext)
        if os.path.isfile(p): return p
    return None

def make_preview(src, iid):
    """1600px-long-edge WebP (JPEG fallback) for the lightbox.
    src: bytes or file path. Returns preview path or None."""
    existing = preview_file(iid)
    if existing: return existing
    if Image is None: return None
    try:
        if _src_is_video(src):
            im = _video_frame(src if isinstance(src, str) else None, 1600)
            if im is None:
                w, h, _d = mp4_meta(src)
                im = _video_placeholder(w, h, 1600)
            if im is None: return None
        else:
            im = Image.open(io.BytesIO(src) if isinstance(src, (bytes, bytearray)) else src)
            im = im.convert("RGB")
        im.thumbnail((1600, 1600), Image.LANCZOS)
        for ext, fmt, kw in ((".webp", "WEBP", {"quality": 82, "method": 4}),
                             (".jpg", "JPEG", {"quality": 85})):
            try:
                tmp = os.path.join(PREVIEWS, iid + ext + ".tmp")
                im.save(tmp, fmt, **kw)
                out = os.path.join(PREVIEWS, iid + ext)
                os.replace(tmp, out)
                return out
            except Exception:
                continue
        return None
    except Exception:
        return None

def image_size(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) > 24:
        return struct.unpack(">II", data[16:24])
    if Image is not None:
        try:
            with Image.open(io.BytesIO(data)) as im: return im.size
        except Exception:
            pass
    return None, None

CATEGORIES = [
    ("人物", ["woman","man","girl","boy","portrait","face","person","people","lady","female","male","汉服","女性","男性","少女","女孩","男孩","人物","肖像","美女","帅哥","东亚女性"]),
    ("动漫", ["anime","manga","cartoon","illustration","2d","动漫","二次元","插画","漫画","卡通"]),
    ("风景", ["landscape","mountain","sea","ocean","sunset","sunrise","forest","lake","sky","cloud","云海","山","海","日出","日落","风景","古镇","瀑布","森林","湖"]),
    ("建筑", ["building","architecture","city","street","temple","castle","建筑","城市","街道","寺庙","城堡","石桥"]),
    ("动物", ["cat","dog","bird","animal","fox","wolf","猫","狗","鸟","动物","狐狸"]),
    ("科幻", ["cyberpunk","sci-fi","robot","futuristic","space","未来","科幻","机器人","赛博"]),
]
def classify(prompt, filename=""):
    text = (prompt + " " + filename).lower()
    best, score = "其他", 0
    for cat, kws in CATEGORIES:
        s = sum(1 for k in kws if k.lower() in text)
        if s > score: best, score = cat, s
    return best

def png_text_chunks(data):
    out = {}
    if data[:8] != b"\x89PNG\r\n\x1a\n": return out
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos+4])[0]
        ctype = data[pos+4:pos+8].decode("latin1")
        chunk = data[pos+8:pos+8+length]
        if ctype == "tEXt" and b"\x00" in chunk:
            k, v = chunk.split(b"\x00", 1)
            out[k.decode("latin1")] = v.decode("utf-8", "ignore")
        elif ctype == "zTXt" and b"\x00" in chunk:
            k, rest = chunk.split(b"\x00", 1)
            try: out[k.decode("latin1")] = zlib.decompress(rest[1:]).decode("utf-8", "ignore")
            except Exception: pass
        elif ctype == "iTXt":
            parts = chunk.split(b"\x00", 5)
            if len(parts) == 6:
                raw = parts[5]
                if parts[1] == b"\x01":
                    try: raw = zlib.decompress(raw)
                    except Exception: pass
                out[parts[0].decode("latin1")] = raw.decode("utf-8", "ignore")
        if ctype == "IEND": break
        pos += 12 + length
    return out


def _mp4_boxes(buf, off, end):
    i = off
    while i + 8 <= end:
        size = struct.unpack(">I", buf[i:i+4])[0]
        typ = buf[i+4:i+8].decode("latin1")
        hdr = 8
        if size == 1 and i + 16 <= end:
            size = struct.unpack(">Q", buf[i+8:i+16])[0]; hdr = 16
        if size == 0:
            size = end - i
        if size < hdr:
            break
        yield typ, i + hdr, min(i + size, end)
        i += size

def mp4_text_meta(data):
    """ComfyUI SaveVideo embeds the prompt graph JSON in
    moov/udta/meta (mdta keys: prompt / encoder, ilst data atoms).
    Returns {key: text} like png_text_chunks, {} when absent."""
    out = {}
    try:
        for typ, s, e in _mp4_boxes(data, 0, len(data)):
            if typ != "moov":
                continue
            for t2, s2, e2 in _mp4_boxes(data, s, e):
                if t2 != "udta":
                    continue
                for t3, s3, e3 in _mp4_boxes(data, s2, e2):
                    if t3 != "meta":
                        continue
                    keys = []
                    for t4, s4, e4 in _mp4_boxes(data, s3 + 4, e3):
                        if t4 == "keys" and e4 - s4 >= 8:
                            n = struct.unpack(">I", data[s4+4:s4+8])[0]
                            p = s4 + 8
                            for _ in range(n):
                                if p + 8 > e4:
                                    break
                                sz = struct.unpack(">I", data[p:p+4])[0]
                                if sz < 8 or p + sz > e4:
                                    break
                                keys.append(data[p+8:p+sz].decode(
                                    "utf-8", "ignore"))
                                p += sz
                        elif t4 == "ilst":
                            for t5, s5, e5 in _mp4_boxes(data, s4, e4):
                                idx = int.from_bytes(
                                    t5.encode("latin1"), "big")
                                for t6, s6, e6 in _mp4_boxes(data, s5, e5):
                                    if t6 == "data" and e6 - s6 >= 8:
                                        name = (keys[idx-1]
                                                if 0 < idx <= len(keys)
                                                else "")
                                        if name:
                                            out[name] = data[s6+8:e6].decode(
                                                "utf-8", "ignore")
    except Exception:
        pass
    return out

def mp4_text_from_file(fp):
    """Read only the moov box from an MP4 file (seek past mdat)."""
    try:
        with open(fp, "rb") as f:
            while True:
                head = f.read(8)
                if len(head) < 8:
                    return {}
                size = struct.unpack(">I", head[:4])[0]
                typ = head[4:8].decode("latin1")
                hdr = 8
                if size == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        return {}
                    size = struct.unpack(">Q", ext)[0]; hdr = 16
                if typ == "moov":
                    body = f.read(size - hdr)
                    fake = head + (b"\x00" * (hdr - 8)) + body
                    return mp4_text_meta(fake)
                if size == 0:
                    return {}
                f.seek(size - hdr, 1)
    except OSError:
        return {}

def media_text_chunks(data):
    """PNG text chunks, or MP4 mdta metadata for videos."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return png_text_chunks(data)
    if len(data) > 8 and data[4:8] == b"ftyp":
        return mp4_text_meta(data)
    return {}

def extract_prompt(data):
    chunks = media_text_chunks(data)
    if "parameters" in chunks:
        return chunks["parameters"].split("\nNegative prompt:")[0].strip()
    raw = chunks.get("prompt")
    if raw:
        try:
            graph = json.loads(raw)
            texts = []
            for node in graph.values():
                if not isinstance(node, dict): continue
                inp = node.get("inputs", {})
                title = str(node.get("_meta", {}).get("title", ""))
                for field in ("text", "prompt"):
                    if isinstance(inp.get(field), str) and inp[field].strip():
                        texts.append((title, inp[field].strip()))
                        break
            for title, t in texts:
                if "positive" in title.lower() or "正向" in title: return t
            cand = [t for title, t in texts if "negative" not in title.lower() and "负向" not in title]
            if cand: return max(cand, key=len)
        except Exception:
            pass
    return ""


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

def extract_gen_meta(data):
    """Parse model / LoRAs / sampler params from ComfyUI PNG metadata.
    Conservative: anything unparseable stays empty, never raises.
    Main sampler = the KSampler with the most steps (base pass, not the
    low-denoise refine pass). Upscale models are not the main model."""
    meta = {"model": "", "loras": [], "lora_details": [], "seed": None, "steps": None,
            "cfg": None, "sampler": "", "scheduler": ""}
    try:
        chunks = media_text_chunks(data)
    except Exception:
        return meta
    return _gen_meta_from_chunks(chunks)

def png_text_from_file(fp):
    """Read only text chunks from a PNG file, seeking past image data."""
    out = {}
    try:
        with open(fp, "rb") as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n": return out
            while True:
                head = f.read(8)
                if len(head) < 8: break
                length = struct.unpack(">I", head[:4])[0]
                ctype = head[4:8].decode("latin1")
                if ctype in ("tEXt", "zTXt", "iTXt"):
                    chunk = f.read(length)
                    fake = b"\x89PNG\r\n\x1a\n" + head + chunk + b"\x00\x00\x00\x00"
                    out.update(png_text_chunks(fake))
                    f.seek(4, 1)
                else:
                    f.seek(length + 4, 1)
                if ctype == "IEND": break
    except OSError:
        pass
    return out

def extract_gen_meta_file(fp):
    chunks = (mp4_text_from_file(fp)
              if str(fp).lower().endswith(".mp4")
              else png_text_from_file(fp))
    if not chunks: return {"model": "", "loras": [], "lora_details": [], "seed": None, "steps": None,
                            "cfg": None, "sampler": "", "scheduler": ""}
    return _gen_meta_from_chunks(chunks)

def _gen_meta_from_chunks(chunks):
    meta = {"model": "", "loras": [], "lora_details": [], "seed": None, "steps": None,
            "cfg": None, "sampler": "", "scheduler": ""}
    raw = chunks.get("prompt")
    if raw:
        try:
            graph = json.loads(raw); samplers = []
            def _w(v):
                if isinstance(v, bool): return None
                if isinstance(v, (int, float)): return float(v)
                if isinstance(v, str):
                    try: return float(v.strip())
                    except ValueError: return None
                return None  # link reference [node, slot] etc: unknown
            def _add_lora(name, sm, sc):
                if not isinstance(name, str) or not name: return
                meta["lora_details"].append(
                    {"name": name, "strength_model": _w(sm),
                     "strength_clip": _w(sc)})
                if name not in meta["loras"]: meta["loras"].append(name)
            for node in graph.values():
                if not isinstance(node, dict): continue
                inp = node.get("inputs", {}) or {}
                if not isinstance(inp, dict): inp = {}
                ct = str(node.get("class_type", ""))
                for k in ("ckpt_name", "unet_name"):
                    if isinstance(inp.get(k), str) and inp[k] and not meta["model"]:
                        meta["model"] = inp[k]
                if isinstance(inp.get("lora_name"), str) and inp["lora_name"]:
                    _add_lora(inp["lora_name"], inp.get("strength_model"),
                              inp.get("strength_clip"))
                # rgthree Power Lora Loader: lora_1/lora_2... dicts;
                # on=false entries are skipped (not applied to image)
                for k, v in inp.items():
                    if re.fullmatch(r"lora_\d+", str(k)) and isinstance(v, dict):
                        if v.get("on") is False: continue
                        _add_lora(v.get("lora"), v.get("strength"),
                                  v.get("strengthTwo"))
                    elif isinstance(v, list):
                        # generic custom-node lora lists, conservative:
                        # dict entries naming a lora file + a weight
                        for e in v:
                            if not isinstance(e, dict): continue
                            nm = e.get("lora") or e.get("name") or e.get("lora_name")
                            if not isinstance(nm, str): continue
                            if not re.search(r"\.(safetensors|pt|ckpt|bin)$", nm, re.I):
                                continue
                            if e.get("on") is False or e.get("enabled") is False:
                                continue
                            _add_lora(nm,
                                      e.get("strength_model", e.get("strength",
                                              e.get("weight"))),
                                      e.get("strength_clip", e.get("strengthTwo")))
                if "sampler" in ct.lower() and ("seed" in inp or "steps" in inp):
                    samplers.append(inp)
            if samplers:
                main = max(samplers, key=lambda d: (_num(d.get("steps")) or 0,
                                                    _num(d.get("denoise")) or 0))
                meta["seed"] = _num(main.get("seed"))
                if isinstance(meta["seed"], float) and meta["seed"].is_integer():
                    meta["seed"] = int(meta["seed"])
                meta["steps"] = _num(main.get("steps")); meta["cfg"] = _num(main.get("cfg"))
                meta["sampler"] = str(main.get("sampler_name") or "")
                meta["scheduler"] = str(main.get("scheduler") or "")
            return meta
        except Exception:
            pass
    params = chunks.get("parameters", "")
    if params:
        for key, field in (("Seed", "seed"), ("Steps", "steps"), ("CFG scale", "cfg")):
            m = re.search(key + r":\s*([0-9.]+)", params)
            if m:
                v = float(m.group(1)); meta[field] = int(v) if field != "cfg" else v
        m = re.search(r"Sampler:\s*([^,]+)", params)
        if m: meta["sampler"] = m.group(1).strip()
        m = re.search(r"Model:\s*([^,]+)", params)
        if m: meta["model"] = m.group(1).strip()
        for nm, w1, w2 in re.findall(
                r"<lora:([^:>]+)(?::(-?[0-9.]+))?(?::(-?[0-9.]+))?>", params):
            def _f(x):
                try: return float(x) if x else None
                except ValueError: return None
            meta["lora_details"].append(
                {"name": nm, "strength_model": _f(w1),
                 "strength_clip": _f(w2)})
            if nm not in meta["loras"]: meta["loras"].append(nm)
    return meta

def ensure_gen_meta(items):
    """Backfill generation metadata / lora_details. Caller holds lock.
    lora_details re-parsed from local original text chunks only;
    original not local (cleaned/LFS) -> stays [], no download."""
    changed = False
    for i in items:
        gen = i.get("gen")
        if isinstance(gen, dict) and "lora_details" in gen: continue
        try: parsed = extract_gen_meta_file(item_path(i))
        except Exception:
            parsed = {"model": "", "loras": [], "lora_details": [],
                      "seed": None, "steps": None, "cfg": None,
                      "sampler": "", "scheduler": ""}
        if isinstance(gen, dict):
            gen["lora_details"] = parsed.get("lora_details") or []
            if not gen.get("loras") and parsed.get("loras"):
                gen["loras"] = parsed["loras"]
        else:
            i["gen"] = parsed
        changed = True
    return changed


# ---- trash / storage / backup status ----
def item_path(item):
    if item.get("deleted_at"):
        return os.path.join(TRASH, item.get("trash_name") or (item["id"] + os.path.splitext(item["relpath"])[1]))
    return os.path.join(DATA, item["relpath"])

def dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try: total += os.path.getsize(os.path.join(root, f))
            except OSError: pass
    return total

def storage_info():
    parts = {"images": dir_size(DATA), "thumbs": dir_size(THUMBS),
             "previews": dir_size(PREVIEWS), "packages": dir_size(PACKAGES),
             "trash": dir_size(TRASH)}
    total = sum(parts.values())
    return {"parts": parts, "total": total, "quota": QUOTA_BYTES,
            "percent": round(total * 100.0 / QUOTA_BYTES, 2),
            "backup": load_json(BACKUP_STATUS, None)}

def trash_item(item):
    """Move original into trash/; thumb/preview stay for the trash list."""
    if item.get("deleted_at"): return False
    ext = os.path.splitext(item["relpath"])[1]
    name = item["id"] + ext
    src, dst = os.path.join(DATA, item["relpath"]), os.path.join(TRASH, name)
    try: os.replace(src, dst)
    except OSError:
        try:
            import shutil; shutil.move(src, dst)
        except OSError: pass
    item["trash_name"] = name
    item["deleted_at"] = int(time.time())
    return True

def restore_item(item):
    if not item.get("deleted_at"): return False
    if not os.path.isfile(item_path(item)):
        # local original was cleaned after LFS migration: nothing to move,
        # the LFS copy becomes the original again
        if (item.get("lfs") or {}).get("oid"):
            item.pop("deleted_at", None); item.pop("trash_name", None)
            return True
        return False
    dst = os.path.join(DATA, item["relpath"])
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try: os.replace(item_path(item), dst)
    except OSError:
        try:
            import shutil; shutil.move(item_path(item), dst)
        except OSError: return False
    item.pop("deleted_at", None); item.pop("trash_name", None)
    return True

def purge_item(item):
    try: EMBED_STORE.remove([item["id"]])  # stale-vector cleanup
    except Exception: pass
    ledger_add(item)  # LFS quota is not freed by deletion; track reclaim
    for fp in (item_path(item), thumb_path(item["id"]),
               os.path.join(LFS_CACHE, item["id"] + os.path.splitext(item["relpath"])[1]),
               os.path.join(PREVIEWS, item["id"] + ".webp"),
               os.path.join(PREVIEWS, item["id"] + ".jpg")):
        try: os.remove(fp)
        except OSError: pass

def cleanup_expired_trash():
    """Permanently delete trash older than TRASH_KEEP_DAYS. Caller holds lock."""
    items = load_json(INDEX, [])
    cutoff = time.time() - TRASH_KEEP_DAYS * 86400
    keep, n = [], 0
    for i in items:
        if i.get("deleted_at") and i["deleted_at"] < cutoff:
            purge_item(i); n += 1
        else: keep.append(i)
    if n: save_index(keep)
    return n

# ---- Douyin publish packages + AI copywriting ----
def save_packages(pkgs):
    tmp = PKG_INDEX + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f: json.dump(pkgs, f, ensure_ascii=False)
    os.replace(tmp, PKG_INDEX)

DEFAULT_STYLE = {
    "persona": "一个爱分享 AI 绘画过程的创作者，语气亲切口语化，像跟朋友聊天",
    "title_style": "吸睛有钩子，可用悬念/反问/数字，20字以内，不标题党",
    "body_structure": "先一句钩子点出画面亮点，再聊创作小故事或细节，最后提问引导评论",
    "fixed_tags": "#AI绘画 #ComfyUI #AIGC",
    "banned_words": "",
}

def ai_settings():
    cfg = load_json(AI_CONFIG, {})
    style = dict(DEFAULT_STYLE)
    if isinstance(cfg.get("style"), dict):
        for k in DEFAULT_STYLE:
            if isinstance(cfg["style"].get(k), str): style[k] = cfg["style"][k]
    return {"base_url": cfg.get("base_url") or "",
            "model": cfg.get("model") or "",
            "api_key": cfg.get("api_key") or "", "style": style,
            "ai_auto_tag": cfg.get("ai_auto_tag") is True,
            "semantic_enabled": cfg.get("semantic_enabled") is True,
            "embedding_model": cfg.get("embedding_model")
            if isinstance(cfg.get("embedding_model"), str) else "",
            "semantic_base_url": cfg.get("semantic_base_url")
            if isinstance(cfg.get("semantic_base_url"), str) else "",
            "semantic_api_key": cfg.get("semantic_api_key") or ""}

# ---- ComfyUI sources (notebook addresses; they change, there can be many) ----
# The puller may run on another host; it fetches this list each cycle with the upload token and reports per-source status back.
SEED_SOURCES = []  # add ComfyUI addresses in Settings -> ComfyUI 地址

def normalize_source_url(raw):
    """Normalize a pasted notebook/ComfyUI link to a base URL ending in '/'.
    Drops hash/query, trims anything after /proxy/<port>/, adds trailing
    slash. Returns None if it does not look like an http(s) URL."""
    raw = (raw or "").strip()
    if not raw: return None
    if not re.match(r"^https?://", raw): raw = "https://" + raw
    try: u = urllib.parse.urlparse(raw)
    except Exception: return None
    if u.scheme not in ("http", "https") or not u.netloc: return None
    path = u.path or "/"
    m = re.search(r"^(.*?/proxy/\d+)(?:/.*)?$", path)
    if m: path = m.group(1) + "/"
    elif not path.endswith("/"): path += "/"
    return urllib.parse.urlunparse((u.scheme, u.netloc, path, "", "", ""))

def default_source_name(url):
    m = re.search(r"notebook_[0-9a-f]+_(task\d+)", url)
    p = re.search(r"/proxy/(\d+)/", url)
    if m: return "notebook %s%s" % (m.group(1), " · " + p.group(1) if p else "")
    host = urllib.parse.urlparse(url).netloc
    return host + (" · " + p.group(1) if p else "")

def save_sources(sources):
    tmp = SOURCES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f: json.dump(sources, f, ensure_ascii=False)
    os.replace(tmp, SOURCES_FILE)

def load_sources():
    """Load sources, seeding the two pre-existing notebook addresses on
    first run so the migration from comfyui_url.txt loses nothing."""
    sources = load_json(SOURCES_FILE, None)
    if sources is None:
        sources = [{"id": secrets.token_hex(6), "name": name, "url": url,
                    "enabled": True, "status": "unknown", "last_ok_at": None,
                    "last_check_at": None, "last_error": "", "pulled_count": 0,
                    "created_at": int(time.time())} for name, url in SEED_SOURCES]
        try: save_sources(sources)
        except Exception: pass
    return sources


# ---- ComfyUI address auto-discovery ----
# A plain SaveImage PNG carries only prompt/workflow text chunks -- no
# host/port -- so the address cannot come from image metadata. But our
# SaveToGallery node runs inside ComfyUI and uploads each image: it now
# reports its own ComfyUI URL (comfyui_url field / X-ComfyUI-URL header),
# and the puller reports the source it pulled from. Older nodes that
# report nothing still reveal their source IP to the upload endpoint;
# for private/loopback/tailnet IPs we derive http://<ip>:8188 as a
# weaker candidate. Candidates are NEVER auto-added: Settings lists
# them, the user clicks 检测 (probe /system_stats, 2s) and 添加.
CANDIDATE_VIA_RANK = {"node": 0, "puller": 0, "origin": 1}

def load_candidates():
    data = load_json(CANDIDATES_FILE, [])
    return data if isinstance(data, list) else []

def save_candidates(cands):
    tmp = CANDIDATES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cands, f, ensure_ascii=False)
    os.replace(tmp, CANDIDATES_FILE)

def _candidate_url(raw):
    url = normalize_source_url(raw or "")
    if not url: return None
    if "@" in urllib.parse.urlparse(url).netloc: return None
    return url

def record_candidate(raw_url, via):
    """Remember a possible ComfyUI address seen in upload traffic."""
    url = _candidate_url(raw_url)
    if not url or via not in CANDIDATE_VIA_RANK: return None
    now = int(time.time())
    with INDEX_LOCK:
        cands = load_candidates()
        cur = next((c for c in cands if c.get("url") == url), None)
        if cur is None:
            cur = {"url": url, "via": via, "first_seen": now,
                   "last_seen": now, "count": 0, "dismissed": False}
            cands.append(cur)
        # a node/puller report upgrades an origin guess for same URL
        if CANDIDATE_VIA_RANK[via] < CANDIDATE_VIA_RANK.get(cur.get("via"), 9):
            cur["via"] = via
        cur["last_seen"] = now
        cur["count"] = int(cur.get("count") or 0) + 1
        cands.sort(key=lambda c: c.get("last_seen", 0), reverse=True)
        save_candidates(cands[:20])
    return cur

def note_upload_origin(handler, fields):
    """Best-effort candidate capture on an authenticated upload.
    Never raises: discovery must not break ingest."""
    try:
        reported = (fields.get("comfyui_url") or
                    handler.headers.get("X-ComfyUI-URL") or "").strip()
        ua = handler.headers.get("User-Agent", "")
        if reported:
            via = "puller" if ua.startswith("GalleryPuller") else "node"
            record_candidate(reported, via)
            return
        # Older SaveToGallery: no report, derive from source IP.
        # Only private/loopback/tailnet: a public IP is usually NAT,
        # probing its :8188 would be guessing at someone's router.
        if not (ua.startswith("SaveToGallery") or
                "SaveToGallery" in (fields.get("tags") or "")):
            return
        ip = ipaddress.ip_address(handler.client_ip())
        tailnet = ip in ipaddress.ip_network("100.64.0.0/10")
        if ip.is_private or ip.is_loopback or tailnet:
            host = "[%s]" % ip if ip.version == 6 else str(ip)
            record_candidate("http://%s:8188/" % host, "origin")
    except Exception:
        pass

def candidates_public(probe=False):
    configured = {src.get("url") for src in load_sources()
                  if isinstance(src, dict)}
    out = []
    for c in load_candidates():
        if c.get("dismissed") or c.get("url") in configured: continue
        out.append({"url": c["url"], "via": c.get("via", "origin"),
                    "first_seen": c.get("first_seen"),
                    "last_seen": c.get("last_seen"),
                    "count": c.get("count", 0), "online": None})
    out.sort(key=lambda c: (CANDIDATE_VIA_RANK.get(c["via"], 9),
                            -(c["last_seen"] or 0)))
    out = out[:8]
    if probe and out:
        def check(c):
            c["online"] = replicate_mod.ComfyClient(c["url"]).online(timeout=2)
            return c
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(out)) as ex:
            out = list(ex.map(check, out))
    return out

def ensure_hashes(items):
    """Backfill sha256 for index items that lack it (content dedupe).
    Caller holds INDEX_LOCK. Returns True if anything changed."""
    changed = False
    for i in items:
        if i.get("sha256"): continue
        fp = item_path(i)
        try:
            h = hashlib.sha256()
            with open(fp, "rb") as f:
                while True:
                    chunk = f.read(1048576)
                    if not chunk: break
                    h.update(chunk)
            i["sha256"] = h.hexdigest(); changed = True
        except OSError:
            i["sha256"] = ""; changed = True
    return changed

def save_ai_settings(base_url, model, api_key, style=None, extra=None):
    cur = ai_settings()
    cfg = {"base_url": base_url.rstrip("/"), "model": model, "api_key": api_key,
           "style": style if isinstance(style, dict) else cur["style"],
           "ai_auto_tag": cur["ai_auto_tag"],
           "semantic_enabled": cur["semantic_enabled"],
           "embedding_model": cur["embedding_model"],
           "semantic_base_url": cur["semantic_base_url"],
           "semantic_api_key": cur["semantic_api_key"]}
    if isinstance(extra, dict):
        for k in ("ai_auto_tag", "semantic_enabled"):
            if isinstance(extra.get(k), bool):
                cfg[k] = extra[k]
        if isinstance(extra.get("embedding_model"), str):
            cfg["embedding_model"] = extra["embedding_model"].strip()[:100]
        if isinstance(extra.get("semantic_base_url"), str):
            cfg["semantic_base_url"] = extra["semantic_base_url"].strip().rstrip("/")[:300]
        if isinstance(extra.get("semantic_api_key"), str) and extra["semantic_api_key"].strip():
            cfg["semantic_api_key"] = extra["semantic_api_key"].strip()[:300]
        if extra.get("clear_semantic_key"):
            cfg["semantic_api_key"] = ""
    tmp = AI_CONFIG + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f: json.dump(cfg, f, ensure_ascii=False)
    os.replace(tmp, AI_CONFIG)
    os.chmod(AI_CONFIG, 0o600)

CAT_TAGS = {"人物": ["#人物写真", "#氛围感", "#AI写真"], "动漫": ["#动漫", "#二次元", "#AI插画"],
            "风景": ["#风景", "#治愈系", "#壁纸"], "建筑": ["#建筑美学", "#城市风光", "#壁纸"],
            "动物": ["#萌宠", "#治愈系", "#AI绘画"], "科幻": ["#科幻", "#未来感", "#赛博朋克"],
            "其他": ["#AI绘画", "#壁纸", "#视觉艺术"]}
CAT_TITLES = {"人物": "这一眼，氛围感直接拉满", "动漫": "二次元的梦，照进现实了",
              "风景": "想把这一幕，装进相册里", "建筑": "这座建筑，美得不像话",
              "动物": "被这小家伙治愈到了", "科幻": "未来已来，你准备好了吗",
              "其他": "AI 画的这一幕，绝了"}

def _fixed_tags(style):
    return [t if t.startswith("#") else "#" + t
            for t in re.split(r"[\s,，]+", style.get("fixed_tags", "")) if t.strip()]

def _banned_words(style):
    return [w.strip() for w in re.split(r"[,，、\s]+", style.get("banned_words", "")) if w.strip()]

def _clean_copy(title, body, tags, style, limit=8):
    """Normalize one copy: fixed tags first, dedupe, strip banned words."""
    merged, seen = [], set()
    for t in _fixed_tags(style) + list(tags):
        t = str(t).strip()
        if not t: continue
        if not t.startswith("#"): t = "#" + t
        if t not in seen: seen.add(t); merged.append(t)
    for w in _banned_words(style):
        title = title.replace(w, ""); body = body.replace(w, "")
        merged = [t for t in merged if w not in t]
    return {"title": title.strip(), "body": body.strip(), "hashtags": merged[:limit]}

def _main_category(items):
    cats = [i.get("category", "其他") for i in items]
    return max(set(cats), key=cats.count) if cats else "其他"

def template_copy(items):
    cat = _main_category(items)
    n = len(items)
    title = CAT_TITLES.get(cat, CAT_TITLES["其他"]) + ("（%d图合集）" % n if n > 1 else "")
    body = ("用 AI 一点点磨出来的画面，每一处细节都藏着小心思。"
            + ("这次一共 %d 张，越往后翻越惊艳。" % n if n > 1 else "")
            + "你最喜欢哪一张？评论区告诉我，下一期按你们说的画。")
    tags = CAT_TAGS.get(cat, CAT_TAGS["其他"]) + ["#抖音图文"]
    return _clean_copy(title, body, tags, ai_settings()["style"])

CANDIDATE_STYLES = ["氛围感", "故事感", "互动提问"]
CAT_TITLES_STORY = {"人物": "这张图背后，藏着一个小故事", "动漫": "画到第三版，才找到这个感觉",
                    "风景": "那天想象中的远方，长这样", "建筑": "如果这座建筑会讲故事",
                    "动物": "它望向镜头的这一秒，我心软了", "科幻": "来自未来的明信片，寄到了",
                    "其他": "从一句提示词，到这一幕"}
CAT_TITLES_ASK = {"人物": "如果是你，会为这一眼停留吗？", "动漫": "这一幕，你想走进哪个故事？",
                  "风景": "这样的地方，你想和谁一起去？", "建筑": "这样的建筑，你给几分？",
                  "动物": "说实话，你被它萌到了吗？", "科幻": "未来长这样，你愿意住吗？",
                  "其他": "先别划走，你的第一感觉是什么？"}

def template_candidates(items):
    """Three clearly different template copies (atmosphere / story /
    interactive question), honoring fixed tags and banned words."""
    cat = _main_category(items)
    n = len(items)
    suffix = "（%d图合集）" % n if n > 1 else ""
    multi = "这次一共 %d 张，越往后翻越惊艳。" % n if n > 1 else ""
    style = ai_settings()["style"]
    cat_tags = CAT_TAGS.get(cat, CAT_TAGS["其他"])
    variants = [
        (CANDIDATE_STYLES[0],
         CAT_TITLES.get(cat, CAT_TITLES["其他"]) + suffix,
         "这一幕的氛围感，是我想要的样子。" + multi
         + "光影和细节都刚刚好，适合慢慢看、静静存下来当壁纸。",
         ["#氛围感大片"] + cat_tags + ["#抖音图文"]),
        (CANDIDATE_STYLES[1],
         CAT_TITLES_STORY.get(cat, CAT_TITLES_STORY["其他"]) + suffix,
         "从一句提示词开始，反复调整了好几版，才磨出这一幕。" + multi
         + "每一处细节都藏着小心思，创作的过程本身就很治愈。",
         ["#创作日常", "#AI绘画过程"] + cat_tags),
        (CANDIDATE_STYLES[2],
         CAT_TITLES_ASK.get(cat, CAT_TITLES_ASK["其他"]) + suffix,
         "先别划走，帮我选一下：" + (multi or "这一张你打几分？")
         + "你最喜欢哪一处细节？评论区告诉我，下一期按你们说的画。",
         ["#评论区见"] + cat_tags + ["#抖音图文"]),
    ]
    return [{"style_label": label, **_clean_copy(title, body, tags, style)}
            for label, title, body, tags in variants]

def _items_desc(items):
    return ["图%d：分类=%s；提示词=%s" % (idx, i.get("category", ""),
                                          (i.get("prompt") or i.get("original_name", ""))[:800])
            for idx, i in enumerate(items, 1)]

def _ai_style_prompt(style):
    return ("账号人设：" + style.get("persona", "") + "。"
            "标题风格：" + style.get("title_style", "") + "。"
            "正文结构：" + style.get("body_structure", "") + "，正文80-150字、口语化、有互动钩子。"
            "话题标签5-8个，每个以#开头，必须包含这些固定标签：" + style.get("fixed_tags", "") + "。"
            + (("禁用词（绝对不要出现）：" + style["banned_words"] + "。") if style.get("banned_words") else "")
            + "多图时写成合集文案。")

def _ai_chat(sys_prompt, user_content):
    """One OpenAI-compatible chat completion; returns the message text.
    Raises RuntimeError with a user-facing message. Never logs the key,
    and scrubs it out of any provider error detail before surfacing."""
    cfg = ai_settings()
    if not cfg["api_key"]:
        raise RuntimeError("尚未配置 AI API Key")
    payload = {"model": cfg["model"], "temperature": 0.8,
               "messages": [{"role": "system", "content": sys_prompt},
                            {"role": "user", "content": user_content}]}
    base = cfg["base_url"].rstrip("/")
    if not base.endswith("/v1"): base += "/v1"
    req = urllib.request.Request(base + "/chat/completions",
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "OpenAI/Python 1.0 (sorrel-gallery)",
                                          "Authorization": "Bearer " + cfg["api_key"]},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            resp = json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        detail = ""
        try: detail = e.read().decode("utf-8", "ignore")[:200]
        except Exception: pass
        if cfg["api_key"]: detail = detail.replace(cfg["api_key"], "***")
        raise RuntimeError("AI 接口返回 HTTP %s：%s" % (e.code, detail))
    except Exception as e:
        msg = str(e)
        if cfg["api_key"]: msg = msg.replace(cfg["api_key"], "***")
        raise RuntimeError("AI 接口连接失败：%s" % msg)
    try:
        return resp["choices"][0]["message"]["content"].strip()
    except Exception:
        raise RuntimeError("AI 返回内容解析失败")

def ai_copy(items):
    """Single AI copy for package create/regenerate (unchanged behavior)."""
    style = ai_settings().get("style") or DEFAULT_STYLE
    sys_prompt = ("你是抖音图文爆款文案写手。根据给出的 AI 生成图片信息，写一篇抖音发布文案。"
                  + _ai_style_prompt(style)
                  + "只输出 JSON，不要任何其他文字："
                    "{\"title\":\"...\",\"body\":\"...\",\"hashtags\":[\"#...\",\"#...\"]}")
    text = _ai_chat(sys_prompt, "\n".join(_items_desc(items)))
    try:
        text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
        m = re.search(r"\{.*\}", text, re.S)
        data = json.loads(m.group(0) if m else text)
        title = str(data["title"]).strip(); body = str(data["body"]).strip()
        tags = [str(t).strip() for t in data.get("hashtags", []) if str(t).strip()]
        tags = [t if t.startswith("#") else "#" + t for t in tags]
        if not title or not body: raise ValueError("empty")
        return {"title": title, "body": body, "hashtags": tags[:10]}
    except Exception:
        raise RuntimeError("AI 返回内容解析失败")


# ---- AI tagging + semantic search (ai_tagging.py / semantic.py) ----
# Provider config is shared with AI copywriting (ai_config.json);
# the api_key is only ever used server-side and scrubbed from errors.
# Batch tag / semantic rebuild jobs live in the unified JOB_STORE
# (jobs.py, defined with the replicate section below) and register
# runners there, so they appear in the job center with cancel/retry.
EMBED_STORE = semantic_mod.EmbeddingStore(EMBEDDINGS_FILE)
_ai_batch_lock = threading.Lock()
_semantic_rebuild_lock = threading.Lock()

def _job_create(type_, source_image_id=None, params=None, label=""):
    try:
        job = JOB_STORE.create(type_, source_image_id, params or {},
                               label)
        return job if isinstance(job, dict) else {"id": str(job)}
    except Exception:
        return {"id": None}

def _job_update(job_id, **fields):
    if not job_id:
        return
    try:
        JOB_STORE.update(job_id, **fields)
    except Exception:
        pass

def _job_get(job_id):
    try:
        job = JOB_STORE.get(job_id)
        return job if isinstance(job, dict) else None
    except Exception:
        return None

def ai_tag_thumb_bytes(item):
    """Downscaled JPEG for the vision call (thumb, else preview,
    else a fresh thumb from the original). Never the full original
    when a smaller copy exists: cheaper and less data leaves."""
    iid = item["id"]
    for fp in (thumb_path(iid), preview_file(iid)):
        if fp and os.path.isfile(fp):
            with open(fp, "rb") as f:
                return f.read(), ("image/webp" if fp.endswith(".webp")
                                  else "image/jpeg")
    fp = item_path(item)
    if make_thumb(fp, iid) and os.path.isfile(thumb_path(iid)):
        with open(thumb_path(iid), "rb") as f:
            return f.read(), "image/jpeg"
    if os.path.isfile(fp):
        ext = os.path.splitext(fp)[1].lower()
        mime = {".png": "image/png", ".webp": "image/webp",
                ".gif": "image/gif"}.get(ext, "image/jpeg")
        with open(fp, "rb") as f:
            return f.read(), mime
    raise ai_tagging.AiTagError("图片文件不存在，无法打标")

def ai_tag_one(iid):
    """Tag one image synchronously. Returns (item, summary).
    Raises ai_tagging.AiTagError with a user-facing message."""
    cfg = ai_settings()
    if not ai_tagging.configured(cfg):
        raise ai_tagging.AiTagError(
            "尚未配置 AI 服务商，请先到设置 → AI 文案里填写 "
            "Base URL、模型名和 API Key")
    item = next((i for i in load_json(INDEX, [])
                 if i["id"] == iid and not i.get("deleted_at")), None)
    if not item:
        raise ai_tagging.AiTagError("图片不存在")
    data, mime = ai_tag_thumb_bytes(item)
    result = ai_tagging.tag_image(cfg, data, mime)  # network, off-lock
    with INDEX_LOCK:
        items = load_json(INDEX, [])
        item = next((i for i in items if i["id"] == iid
                     and not i.get("deleted_at")), None)
        if not item:
            raise ai_tagging.AiTagError("图片不存在")
        summary = ai_tagging.apply_tag_result(item, result)
        save_index(items)
    return item, summary

def _ai_tag_batch_worker(job_id, ids):
    done = ok = 0
    errors = []
    _job_update(job_id, status="running", total=len(ids), done=0,
                progress=0)
    def one(iid):
        try:
            ai_tag_one(iid)
            return iid, None
        except Exception as e:
            return iid, str(e)[:200]
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=ai_tagging.BATCH_CONCURRENCY) as ex:
        for iid, err in ex.map(one, ids):
            cur = _job_get(job_id)
            if cur and cur.get("status") == "cancelled":
                return  # job center cancelled us; keep that status
            done += 1
            if err:
                errors.append({"id": iid, "error": err})
            else:
                ok += 1
            _job_update(job_id, done=done,
                        progress=int(done * 100 / max(1, len(ids))))
    cur = _job_get(job_id)
    if cur and cur.get("status") == "cancelled":
        return
    _job_update(job_id, status="done" if ok else "error", done=done,
                progress=100,
                result={"ok": ok, "failed": len(errors),
                        "errors": errors[:20]},
                error="" if ok else "全部打标失败")

def ai_tag_batch_start(ids):
    """Start a batch job (cap enforced by caller). Returns job dict."""
    job = _job_create("tag", None, {"ids": ids, "batch": True},
                      label="AI 打标 ×%d" % len(ids))
    start_job(job)  # unified runner registry (job center cancel/retry)
    return job


def _run_tag_job(job_id):
    job = _job_get(job_id) or {}
    ids = (job.get("params") or {}).get("ids") or []
    _ai_tag_batch_worker(job_id, ids)

LOCAL_SEMANTIC_BASE = "http://127.0.0.1:8199/v1"
LOCAL_SEMANTIC_MODEL = "bge-small-zh-v1.5"

def semantic_cfg(cfg=None):
    """Semantic search has its OWN endpoint/key so a local embedding
    service never hijacks AI tagging/copy (which keep base_url/api_key).
    Empty semantic fields fall back to the shared provider for old setups."""
    cfg = dict(cfg or ai_settings())
    if (cfg.get("semantic_base_url") or "").strip():
        cfg["base_url"] = cfg["semantic_base_url"].strip()
        cfg["api_key"] = (cfg.get("semantic_api_key") or "").strip()
    return cfg

def semantic_provider(cfg=None):
    return semantic_mod.OpenAIEmbeddingProvider(semantic_cfg(cfg))

def semantic_status():
    cfg = ai_settings()
    provider = semantic_provider(cfg)
    items = [i for i in load_json(INDEX, []) if not i.get("deleted_at")]
    indexed = EMBED_STORE.count(provider.model or None)
    job = None
    try:
        recent = JOB_STORE.list(type="semantic", limit=1)
        if recent:
            j = recent[0]
            job = {"id": j.get("id"), "status": j.get("status"),
                   "done": j.get("done"), "total": j.get("total"),
                   "progress": j.get("progress"),
                   "error": j.get("error") or ""}
    except Exception:
        pass
    return {"enabled": cfg["semantic_enabled"],
            "configured": provider.configured(),
            "embedding_model": provider.model,
            "indexed": indexed, "total": len(items),
            "rebuild": job,
            "hint": ("" if provider.configured() else
                     "尚未配置语义搜索：到设置 → AI 设置里填语义服务"
                     "地址和 Embedding 模型名，或点「使用本地语义服务」")}

def semantic_index_items(items, job_id=None):
    """Embed + store vectors for items (chunked). Returns count."""
    provider = semantic_provider()
    if not provider.configured():
        raise semantic_mod.SemanticError(semantic_status()["hint"])
    done = 0
    for i in range(0, len(items), semantic_mod.EMBED_BATCH):
        if job_id:
            cur = _job_get(job_id)
            if cur and cur.get("status") == "cancelled":
                raise _JobCancelled()
        chunk = items[i:i + semantic_mod.EMBED_BATCH]
        vecs = provider.embed([semantic_mod.image_text(x)
                               for x in chunk])
        EMBED_STORE.put_many({x["id"]: (v, provider.model)
                              for x, v in zip(chunk, vecs)})
        done += len(chunk)
        if job_id:
            _job_update(job_id, done=done,
                        progress=int(done * 100 / max(1, len(items))))
    return done

class _JobCancelled(Exception):
    pass


def _semantic_rebuild_worker(job_id):
    try:
        with INDEX_LOCK:
            items = [i for i in load_json(INDEX, [])
                     if not i.get("deleted_at")]
            EMBED_STORE.prune([i["id"] for i in items])
        _job_update(job_id, status="running", total=len(items),
                    done=0, progress=0)
        n = semantic_index_items(items, job_id)
        cur = _job_get(job_id)
        if not (cur and cur.get("status") == "cancelled"):
            _job_update(job_id, status="done", done=n, progress=100,
                        result={"indexed": n})
    except _JobCancelled:
        pass  # keep the cancelled status from the job center
    except Exception as e:
        _job_update(job_id, status="error", error=str(e)[:300])
    finally:
        _semantic_rebuild_lock.release()

def semantic_rebuild_start():
    """Returns (job, started). One rebuild at a time."""
    if not _semantic_rebuild_lock.acquire(blocking=False):
        return None, False
    job = _job_create("semantic", None, {"rebuild": True},
                      label="语义索引重建")
    threading.Thread(target=_semantic_rebuild_worker,
                     args=(job.get("id"),), daemon=True).start()
    return job, True

def _run_semantic_job(job_id):
    """Retry entry: same one-at-a-time lock as semantic_rebuild_start
    (which starts its worker directly because it already holds it)."""
    if not _semantic_rebuild_lock.acquire(blocking=False):
        _job_update(job_id, status="error",
                    error="已有语义索引重建在进行，稍后再重试")
        return
    _semantic_rebuild_worker(job_id)  # releases the lock


def semantic_search(query=None, image_id=None, limit=60):
    """Ranked [{item, score}] for a text query or a similar image.
    Raises semantic_mod.SemanticError when disabled/unconfigured."""
    cfg = ai_settings()
    if not cfg["semantic_enabled"]:
        raise semantic_mod.SemanticError(
            "语义搜索未开启：到设置 → AI 文案里打开开关并重建索引")
    provider = semantic_provider(cfg)
    if not provider.configured():
        raise semantic_mod.SemanticError(semantic_status()["hint"])
    if image_id:
        rec = EMBED_STORE.get(image_id)
        if not rec or rec.get("model") != provider.model:
            item = next((i for i in load_json(INDEX, [])
                         if i["id"] == image_id
                         and not i.get("deleted_at")), None)
            if not item:
                raise semantic_mod.SemanticError("图片不存在")
            semantic_index_items([item])
            rec = EMBED_STORE.get(image_id)
        vector = rec["vector"]
    else:
        vector = provider.embed([query])[0]
    ranked = EMBED_STORE.search(vector, limit=limit,
                                model=provider.model,
                                exclude_id=image_id)
    by_id = {i["id"]: i for i in load_json(INDEX, [])
             if not i.get("deleted_at")}
    return [{"item": by_id[iid], "score": round(score, 4)}
            for iid, score in ranked if iid in by_id]

def _ingest_ai_hooks(iid):
    """Auto-tag / incremental semantic index after ingest. Both are
    opt-in settings (default off); failures never block the upload."""
    cfg = ai_settings()
    if cfg["ai_auto_tag"] and ai_tagging.configured(cfg):
        def tag():
            try:
                ai_tag_one(iid)
            except Exception:
                pass
            _ingest_semantic(iid)
        threading.Thread(target=tag, daemon=True).start()
    else:
        _ingest_semantic(iid)

def _ingest_semantic(iid):
    cfg = ai_settings()
    if not (cfg["semantic_enabled"]
            and semantic_provider(cfg).configured()):
        return
    def index():
        try:
            item = next((i for i in load_json(INDEX, [])
                         if i["id"] == iid
                         and not i.get("deleted_at")), None)
            if item:
                semantic_index_items([item])
        except Exception:
            pass
    threading.Thread(target=index, daemon=True).start()

def parse_ai_candidates(text, style):
    """Parse 3 structured candidates from an AI reply. Tolerates code
    fences, surrounding prose, a bare JSON array, or
    {"candidates": [...]}. Raises ValueError unless 3 usable, distinctly
    titled candidates come out."""
    cleaned = re.sub(r"```(?:json)?", "", text or "").strip()
    data = None
    spans = []
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        i, j = cleaned.find(open_ch), cleaned.rfind(close_ch)
        if 0 <= i < j: spans.append((i, cleaned[i:j + 1]))
    for _, chunk in sorted(spans):
        try:
            data = json.loads(chunk); break
        except Exception:
            continue
    if data is None:
        raise ValueError("no json")
    if isinstance(data, dict):
        raw = None
        for key in ("candidates", "items", "data", "results"):
            if isinstance(data.get(key), list): raw = data[key]; break
        if raw is None: raise ValueError("no candidates list")
    elif isinstance(data, list):
        raw = data
    else:
        raise ValueError("unexpected shape")
    out, used_labels, used_titles = [], set(), set()
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict): continue
        title = str(entry.get("title") or "").strip()
        body = str(entry.get("body") or "").strip()
        if not title or not body: continue
        tags = entry.get("hashtags") or entry.get("tags") or []
        if isinstance(tags, str): tags = re.split(r"[\s,，]+", tags)
        if not isinstance(tags, list): tags = []
        label = str(entry.get("style_label") or entry.get("style")
                    or entry.get("label") or "").strip()
        if not label or label in used_labels:
            label = next((s for s in CANDIDATE_STYLES if s not in used_labels),
                         "候选%d" % (idx + 1))
        cleaned_copy = _clean_copy(title, body, [str(t) for t in tags], style, limit=10)
        if not cleaned_copy["title"] or not cleaned_copy["body"]: continue
        if cleaned_copy["title"] in used_titles: continue
        used_labels.add(label); used_titles.add(cleaned_copy["title"])
        out.append({"style_label": label, **cleaned_copy})
        if len(out) == 3: break
    if len(out) < 3 or len({c["title"] for c in out}) < 3:
        raise ValueError("fewer than 3 distinct candidates")
    return out

def ai_candidates(items):
    """One AI request returning 3 differently-styled candidate copies."""
    style = ai_settings().get("style") or DEFAULT_STYLE
    sys_prompt = ("你是抖音图文爆款文案写手。根据给出的 AI 生成图片信息，一次写 3 篇风格明显不同的"
                  "抖音发布文案候选：第1篇「氛围感」重画面情绪与光影细节；第2篇「故事感」重创作过程"
                  "或画面背后的小故事；第3篇「互动提问」以提问和选择题引导评论。三篇的标题、正文、"
                  "话题标签都要明显不同，不要互相重复。"
                  + _ai_style_prompt(style)
                  + "只输出 JSON，不要任何其他文字：{\"candidates\":["
                    "{\"style_label\":\"氛围感\",\"title\":\"...\",\"body\":\"...\",\"hashtags\":[\"#...\"]},"
                    "{\"style_label\":\"故事感\",\"title\":\"...\",\"body\":\"...\",\"hashtags\":[\"#...\"]},"
                    "{\"style_label\":\"互动提问\",\"title\":\"...\",\"body\":\"...\",\"hashtags\":[\"#...\"]}]}")
    text = _ai_chat(sys_prompt, "\n".join(_items_desc(items)))
    try:
        return parse_ai_candidates(text, style)
    except Exception:
        raise RuntimeError("AI 返回的候选文案解析失败（不足 3 篇）")

PACKAGE_NOTICE = (
    "发布提示\n\n"
    "包内每张图片已写入 AI 生成内容隐式标识，作者：Sorrel。\n"
    "在抖音发布时，请同时勾选「AI 生成内容」显式声明。\n"
    "禁止商用，禁止二改；转载须标明出处（作者：Sorrel）。\n")

def copy_text(pkg):
    return ("【标题】\n%s\n\n【正文】\n%s\n\n【话题标签】\n%s\n"
            % (pkg.get("title", ""), pkg.get("body", ""), " ".join(pkg.get("hashtags", []))))

# ---- author signature watermark (adapted from watermark_sorrel.py) ----
# Bottom-right italic-serif signature, 3x supersampled layer pasted onto
# the original: pixels outside the watermark box are untouched, output
# is lossless PNG at the original resolution. No crop, no recompression.
WM_TEXT = "Sorrel"
WM_SS = 3
WM_SHADOW_OFFSET = (0.045, 0.055)
WM_SHADOW_BLUR = 0.10
WM_SHADOW_ALPHA = 155
WM_EDGE_ALPHA = 85
WM_TEXT_ALPHA = 235
WM_RULE_ALPHA = 110
WM_FONT_CANDIDATES = [
    os.environ.get("WM_FONT_PATH", ""),
    "/System/Library/Fonts/Supplemental/Georgia Italic.ttf",
    "C:\\Windows\\Fonts\\georgiai.ttf",
    os.path.join(BASE, "static", "fonts", "LiberationSerif-Italic.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Italic.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSerif-Italic.ttf",
    "/usr/share/fonts/truetype/noto/NotoSerif-Italic.ttf",
]
_wm_font_path = None
def wm_font_path():
    global _wm_font_path
    if _wm_font_path is None:
        _wm_font_path = next((p for p in WM_FONT_CANDIDATES
                              if os.path.isfile(p)), "")
    return _wm_font_path or None

def render_signature(text, size_px, spacing_ratio=0.02, with_rule=True):
    """Tight RGBA signature layer, supersampled then downsampled."""
    size = max(8, int(size_px * WM_SS))
    fp = wm_font_path()
    font = ImageFont.truetype(fp, size) if fp else ImageFont.load_default()
    spacing = size * spacing_ratio
    ascent, descent = font.getmetrics()
    text_h = ascent + descent
    widths = [font.getlength(ch) for ch in text]
    text_w = sum(widths) + spacing * max(0, len(text) - 1)
    rule_w = size * 0.95 if with_rule else 0.0
    rule_gap = size * 0.35 if with_rule else 0.0
    rule_th = max(2, int(size * 0.035))
    pad = int(size * 0.45)
    W = int(round(rule_w + rule_gap + text_w)) + pad * 2
    H = int(text_h) + pad * 2
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    edge = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    body = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    x0 = pad + rule_w + rule_gap
    y_base = pad + ascent
    off = (size * WM_SHADOW_OFFSET[0], size * WM_SHADOW_OFFSET[1])
    stroke = max(1, int(size * 0.016))
    for layer, dx, dy, color, sw in (
        (ImageDraw.Draw(shadow), off[0], off[1], (0, 0, 0, WM_SHADOW_ALPHA), 0),
        (ImageDraw.Draw(edge), 0, 0, (0, 0, 0, WM_EDGE_ALPHA), stroke),
        (ImageDraw.Draw(body), 0, 0, (255, 255, 255, WM_TEXT_ALPHA), 0),
    ):
        cx = x0
        for ch, w in zip(text, widths):
            layer.text((cx + dx, pad + dy), ch, font=font, fill=color,
                       anchor="la", stroke_width=sw, stroke_fill=color)
            cx += w + spacing
        if with_rule:
            ry = y_base - text_h * 0.30 + dy
            layer.rectangle(
                [pad + dx, ry, pad + rule_w + dx, ry + rule_th],
                fill=(255, 255, 255, WM_RULE_ALPHA if color[0] == 255
                      else WM_SHADOW_ALPHA))
    shadow = shadow.filter(ImageFilter.GaussianBlur(max(1.0, size * WM_SHADOW_BLUR)))
    out = Image.alpha_composite(Image.alpha_composite(shadow, edge), body)
    bbox = out.getbbox()
    if bbox: out = out.crop(bbox)
    return out.resize((max(1, out.width // WM_SS),
                       max(1, out.height // WM_SS)), Image.LANCZOS)

# PNG is lossless at any compress_level; optimize=True makes Pillow try
# every filter and took ~76s for one 3840x2160 image on the small
# a small sandbox, so a 7-image package (watermark + 2 split halves =
# 21 encodes) blew past nginx's 60s proxy timeout before any response
# header was sent (504). Level 1 encodes several times faster for a
# modest size increase and identical pixels.
PNG_ENCODE_KW = {"format": "PNG", "compress_level": 1}

def encode_png(im):
    buf = io.BytesIO()
    im.save(buf, **PNG_ENCODE_KW)
    return buf.getvalue()

def watermark_image(fp, text=WM_TEXT):
    """PIL image of fp with the signature pasted bottom-right, or None.
    Font size = short side x 0.028, right margin = W x 0.032,
    bottom margin = H x 0.040."""
    if Image is None: return None
    try:
        with Image.open(fp) as src:
            im = src.convert("RGB") if src.mode not in ("RGB", "RGBA") \
                else src.copy()
        im.load()
        W, H = im.size
        size_px = max(12, int(round(min(W, H) * 0.028)))
        sig = render_signature(text, size_px)
        x = max(0, W - int(round(W * 0.032)) - sig.width)
        y = max(0, H - int(round(H * 0.040)) - sig.height)
        im.paste(sig, (x, y), sig)
        return im
    except Exception:
        return None

def watermark_png_bytes(fp, text=WM_TEXT):
    """Lossless PNG bytes of fp with the signature pasted bottom-right.
    Returns None on failure."""
    im = watermark_image(fp, text)
    if im is None: return None
    try:
        return encode_png(im)
    except Exception:
        return None

class PackageBuildError(RuntimeError):
    pass

def drop_legacy_package_zip(pkg_id):
    """Lazy packages keep only metadata (image refs + copy); any pre-built
    packages/<id>.zip from the old flow is redundant and removed."""
    try: os.remove(os.path.join(PACKAGES, pkg_id + ".zip"))
    except OSError: pass

def sweep_legacy_package_zips():
    """Delete old pre-built ZIPs whose metadata record is complete enough
    to rebuild on download (image_ids + copy). Orphan ZIPs with no
    metadata are kept: they may be the only copy."""
    pkgs = {p["id"]: p for p in load_json(PKG_INDEX, [])}
    try: names = os.listdir(PACKAGES)
    except OSError: return
    for name in names:
        if not name.endswith(".zip"): continue
        pkg = pkgs.get(name[:-4])
        if pkg and pkg.get("image_ids") and "title" in pkg:
            drop_legacy_package_zip(pkg["id"])

# ---- Export metadata stripping (Douyin package copies only) ----
# Stored originals keep their ComfyUI metadata (prompt parsing / info
# panel need it); package exports must not leak prompt/workflow/EXIF.
# Chunk/segment-level removal only: image data bytes are kept verbatim,
# no pixel re-encode, no resolution or quality change.
_PNG_DROP = {b"tEXt", b"iTXt", b"zTXt", b"eXIf", b"tIME"}

def _strip_png(data):
    if data[:8] != b"\x89PNG\r\n\x1a\n": return data
    out = [data[:8]]; pos = 8
    while pos + 8 <= len(data):
        ln = struct.unpack(">I", data[pos:pos+4])[0]
        typ = data[pos+4:pos+8]
        end = pos + 12 + ln
        if end > len(data): return data  # malformed: leave untouched
        if typ not in _PNG_DROP: out.append(data[pos:end])
        pos = end
        if typ == b"IEND": break
    return b"".join(out)

def _strip_jpeg(data):
    if data[:2] != b"\xff\xd8": return data
    out = [data[:2]]; pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF: return data  # malformed: leave untouched
        marker = data[pos+1]
        if marker == 0xDA:  # SOS: scan data follows verbatim
            out.append(data[pos:]); return b"".join(out)
        ln = struct.unpack(">H", data[pos+2:pos+4])[0]
        if ln < 2 or pos + 2 + ln > len(data): return data
        seg = data[pos:pos+2+ln]
        # drop APP1 (EXIF/XMP), APP13 (Photoshop IRB), COM; keep APP0
        # JFIF, APP2 ICC, APP14 Adobe (needed for correct decoding)
        if marker not in (0xE1, 0xED, 0xFE): out.append(seg)
        pos += 2 + ln
    out.append(data[pos:])
    return b"".join(out)

def _strip_webp(data):
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP": return data
    out = []; pos = 12
    while pos + 8 <= len(data):
        typ = data[pos:pos+4]
        ln = struct.unpack("<I", data[pos+4:pos+8])[0]
        end = pos + 8 + ln + (ln & 1)
        if end > len(data): return data
        if typ not in (b"EXIF", b"XMP "):
            chunk = bytearray(data[pos:end])
            if typ == b"VP8X" and ln >= 1:
                chunk[8] &= ~0x0C  # clear EXIF/XMP feature flags
            out.append(bytes(chunk))
        pos = end
    body = b"WEBP" + b"".join(out)
    return b"RIFF" + struct.pack("<I", len(body)) + body

def clean_download_name(name):
    """Filename for a metadata-stripped copy: stem + _clean + ext,
    so original and clean downloads can coexist in one folder."""
    stem, ext = os.path.splitext(name or "image")
    return "%s_clean%s" % (stem or "image", ext)

# ---- AI implicit label (GB 45438-2025 / TC260) + author rights ----
# Exports drop ComfyUI prompt/workflow/EXIF, then carry exactly one
# compliant implicit label: XMP TC260:AIGC JSON (Label 1 = AI
# generated) plus dc:creator / dc:rights / xmpRights usage terms.
EXPORT_META_VERSION = "aigc2"
EXPORT_AUTHOR = "Sorrel"
EXPORT_NOTE = "作者 Sorrel，禁止商用，禁止二改，转载请标明出处。偷图商用的人小弟短 10 厘米。本图由神秘力量制作"
EXPORT_RIGHTS = ("\u00a9 Sorrel. \u7981\u6b62\u5546\u7528\uff0c\u7981\u6b62\u4e8c\u6539\uff1b"
                 "\u8f6c\u8f7d\u987b\u6807\u660e\u51fa\u5904\uff08\u4f5c\u8005\uff1aSorrel\uff09\u3002"
                 " No commercial use, no derivative works; "
                 "reposts must credit the author (Sorrel).")

def _export_xmp(produce_id):
    aigc = json.dumps({"AIGC": {
        "Label": "1", "ContentProducer": EXPORT_AUTHOR,
        "ProduceID": produce_id, "ReservedCode1": "",
        "ContentPropagator": EXPORT_AUTHOR,
        "PropagateID": produce_id, "ReservedCode2": ""}},
        ensure_ascii=False, separators=(",", ":"))
    esc = lambda t: (t.replace("&", "&amp;").replace("<", "&lt;")
                     .replace(">", "&gt;"))
    return (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about=""'
        ' xmlns:dc="http://purl.org/dc/elements/1.1/"'
        ' xmlns:xmpRights="http://ns.adobe.com/xap/1.0/rights/"'
        ' xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/"'
        ' xmlns:TC260="http://www.tc260.org.cn/ns/AIGC/1.0/">'
        '<dc:creator><rdf:Seq><rdf:li>' + esc(EXPORT_AUTHOR) +
        '</rdf:li></rdf:Seq></dc:creator>'
        '<dc:rights><rdf:Alt><rdf:li xml:lang="x-default">' +
        esc(EXPORT_RIGHTS) + '</rdf:li></rdf:Alt></dc:rights>'
        '<xmpRights:Marked>True</xmpRights:Marked>'
        '<xmpRights:UsageTerms><rdf:Alt>'
        '<rdf:li xml:lang="x-default">' + esc(EXPORT_RIGHTS) +
        '</rdf:li></rdf:Alt></xmpRights:UsageTerms>'
        '<photoshop:Credit>' + esc(EXPORT_AUTHOR) +
        '</photoshop:Credit>'
        '<dc:description><rdf:Alt>'
        '<rdf:li xml:lang="x-default">' + esc(EXPORT_NOTE) +
        '</rdf:li></rdf:Alt></dc:description>'
        '<TC260:AIGC>' + esc(aigc) + '</TC260:AIGC>'
        '</rdf:Description></rdf:RDF></x:xmpmeta>').encode("utf-8")

def _png_chunk(typ, payload):
    return (struct.pack(">I", len(payload)) + typ + payload +
            struct.pack(">I", zlib.crc32(typ + payload) & 0xffffffff))

def _inject_png_xmp(data, xmp):
    # iTXt right after IHDR (first chunk, 8 sig + 25 bytes)
    if len(data) < 33 or data[12:16] != b"IHDR": return data
    payload = b"XML:com.adobe.xmp\x00\x00\x00\x00\x00" + xmp
    return data[:33] + _png_chunk(b"iTXt", payload) + data[33:]

def _inject_jpeg_xmp(data, xmp):
    payload = b"http://ns.adobe.com/xap/1.0/\x00" + xmp
    if len(payload) + 2 > 0xFFFF: return data
    seg = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    return data[:2] + seg + data[2:]

def _webp_canvas(data):
    """(w, h) from a simple VP8/VP8L chunk, else None."""
    pos = 12
    while pos + 8 <= len(data):
        typ = data[pos:pos+4]
        ln = struct.unpack("<I", data[pos+4:pos+8])[0]
        body = data[pos+8:pos+8+ln]
        if typ == b"VP8L" and len(body) >= 5 and body[0] == 0x2f:
            bits = struct.unpack("<I", body[1:5])[0]
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if typ == b"VP8 " and len(body) >= 10 and \
                body[3:6] == b"\x9d\x01\x2a":
            w = struct.unpack("<H", body[6:8])[0] & 0x3FFF
            h = struct.unpack("<H", body[8:10])[0] & 0x3FFF
            return w, h
        pos += 8 + ln + (ln & 1)
    return None

def _inject_webp_xmp(data, xmp):
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP": return data
    chunks = []; pos = 12; has_vp8x = False
    while pos + 8 <= len(data):
        typ = data[pos:pos+4]
        ln = struct.unpack("<I", data[pos+4:pos+8])[0]
        end = pos + 8 + ln + (ln & 1)
        if end > len(data): return data
        chunk = bytearray(data[pos:end])
        if typ == b"VP8X" and ln >= 1:
            has_vp8x = True
            chunk[8] |= 0x04  # XMP feature flag
        chunks.append(bytes(chunk)); pos = end
    if not has_vp8x:
        canvas = _webp_canvas(data)
        if not canvas: return data
        w, h = canvas
        vp8x = (bytes([0x04, 0, 0, 0]) +
                (w - 1).to_bytes(3, "little") +
                (h - 1).to_bytes(3, "little"))
        chunks.insert(0, b"VP8X" + struct.pack("<I", len(vp8x)) + vp8x)
    chunks.append(b"XMP " + struct.pack("<I", len(xmp)) + xmp +
                  (b"\x00" if len(xmp) & 1 else b""))
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body

def strip_export_metadata(data):
    """Exported copy: ComfyUI prompt/workflow, EXIF and similar
    metadata removed losslessly (container-level only, pixels
    verbatim), then the AI implicit label + author/rights XMP is
    written. Non-image data (e.g. MP4) passes through unchanged."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        clean, inject = _strip_png(data), _inject_png_xmp
    elif data[:2] == b"\xff\xd8":
        clean, inject = _strip_jpeg(data), _inject_jpeg_xmp
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        clean, inject = _strip_webp(data), _inject_webp_xmp
    else:
        return data
    produce_id = hashlib.sha256(clean).hexdigest()[:32]
    try:
        return inject(clean, _export_xmp(produce_id))
    except Exception:
        return clean


# 16:9 detection tolerance: relative ratio error within 2%. Covers exact
# 1920x1080 / 2560x1440 / 3840x2160 and near sizes ComfyUI commonly
# emits such as 3840x2176 (ratio 1.765, 0.7% off) and 1366x768.
SPLIT_16_9_TOLERANCE = 0.02

def is_16_9(w, h):
    try:
        w = float(w); h = float(h)
    except (TypeError, ValueError):
        return False
    if w <= 0 or h <= 0: return False
    return abs(w / h - 16 / 9) / (16 / 9) <= SPLIT_16_9_TOLERANCE

def package_split_count(pkg, items_by_id):
    """How many images in pkg are ~16:9 (each yields a left+right pair
    in the ZIP's 分割/ folder). Based on indexed dimensions."""
    n = 0
    for iid in pkg.get("image_ids", []):
        it = items_by_id.get(iid)
        if it and is_16_9(it.get("width"), it.get("height")): n += 1
    return n

def split_image_halves(im):
    """Split a ~16:9 PIL image vertically down the middle into
    (left, right) lossless PNG bytes, or None if not ~16:9. No
    scaling, no black bars, no pixel loss: the two halves reassemble
    pixel-for-pixel into the source. Odd widths give the middle
    column to the right half so no column is dropped or duplicated."""
    W, H = im.size
    if not is_16_9(W, H): return None
    mid = W // 2
    return [strip_export_metadata(encode_png(im.crop(box)))
            for box in ((0, 0, mid, H), (mid, 0, W, H))]

def split_png_halves(png_bytes):
    if Image is None: return None
    with Image.open(io.BytesIO(png_bytes)) as im:
        im.load()
        return split_image_halves(im)

PKG_ENTRY_CACHE = os.path.join(PACKAGES, "entry-cache")
PKG_ENTRY_CACHE_MAX = 1024**3

def _entry_cache_key(item, tag):
    h = hashlib.sha256()
    h.update(("%s|%s|%s|%s|%s|%s" % (item.get("id"), item.get("size"),
             item.get("uploaded_at"), item.get("sha256") or "",
             WM_TEXT, EXPORT_META_VERSION)).encode())
    return h.hexdigest()[:24] + "-" + tag + ".png"

def _entry_cache_get(item, tag):
    try:
        p = os.path.join(PKG_ENTRY_CACHE, _entry_cache_key(item, tag))
        with open(p, "rb") as f: data = f.read()
        os.utime(p, None)
        return data
    except OSError:
        return None

def _entry_cache_put(item, tag, data):
    try:
        os.makedirs(PKG_ENTRY_CACHE, exist_ok=True)
        p = os.path.join(PKG_ENTRY_CACHE, _entry_cache_key(item, tag))
        tmp = p + ".tmp%d" % threading.get_ident()
        with open(tmp, "wb") as f: f.write(data)
        os.replace(tmp, p)
        # opportunistic LRU eviction, only when clearly over budget
        names = os.listdir(PKG_ENTRY_CACHE)
        files = []
        total = 0
        for n in names:
            fp = os.path.join(PKG_ENTRY_CACHE, n)
            try:
                sz = os.path.getsize(fp); total += sz
                files.append((os.path.getmtime(fp), sz, fp))
            except OSError: pass
        if total > PKG_ENTRY_CACHE_MAX:
            for _mt, sz, fp in sorted(files):
                if total <= PKG_ENTRY_CACHE_MAX: break
                try: os.remove(fp); total -= sz
                except OSError: pass
    except OSError:
        pass

PKG_KINDS = ("all", "original", "watermark", "split")
PKG_KIND_LABEL = {"all": "全部", "original": "原图",
                  "watermark": "水印图", "split": "分割图"}

def _package_image_entries(item, name, kind="all"):
    """(entries, error) for one package image as (arcname, bytes):
    kind=all 原图+水印+分割 halves; original/watermark/split only
    that type (separate downloads, no wasted encoding). Worker
    thread; PNG encoding releases the GIL in zlib."""
    try: fp = ensure_original_path(item)
    except Exception: fp = None
    if not fp or not os.path.isfile(fp):
        return None, (item.get("original_name") or item["id"])
    entries = []
    if kind in ("all", "original"):
        with open(fp, "rb") as f: raw = f.read()
        entries.append(("原图/" + name, strip_export_metadata(raw)))
        if kind == "original":
            return entries, None
    if is_video_item(item):
        return entries, None
    stem = os.path.splitext(name)[0]
    # Reuse cached watermark/split PNGs: a watermark ZIP after an
    # "all" ZIP (or a repeat download) then skips re-encoding every
    # 4K image, which is the slow part on a small sandbox.
    wm = _entry_cache_get(item, "wm") if kind in ("all", "watermark") else None
    halves = None
    if kind in ("all", "split") and is_16_9(item.get("width"),
                                            item.get("height")):
        left = _entry_cache_get(item, "splitL")
        right = _entry_cache_get(item, "splitR")
        if left and right: halves = [left, right]
    need_im = (kind in ("all", "watermark") and wm is None) or \
        (kind in ("all", "split") and halves is None and
         is_16_9(item.get("width"), item.get("height")))
    im = watermark_image(fp) if need_im else None
    if need_im and im is None:
        return None, name + "（水印生成失败）"
    try:
        if kind in ("all", "watermark"):
            if wm is None:
                wm = strip_export_metadata(encode_png(im))
                _entry_cache_put(item, "wm", wm)
            entries.append(("水印/" + stem + ".png", wm))
        if kind in ("all", "split") and halves is None and im is not None:
            halves = split_image_halves(im)
            if halves:
                _entry_cache_put(item, "splitL", halves[0])
                _entry_cache_put(item, "splitR", halves[1])
    except Exception:
        if is_16_9(item.get("width"), item.get("height")):
            return None, name + "（16:9 分割失败）"
        halves = None
    if halves:
        entries.append(("分割/" + stem + "_1_左.png", halves[0]))
        entries.append(("分割/" + stem + "_2_右.png", halves[1]))
    return entries, None

def package_single_file(item, kind, side=""):
    """(filename, bytes, mime) for one image of one type, or
    (None, error, None). kind=original|watermark|split; split needs
    side=left|right (default left). Metadata stripped as in ZIP."""
    name = item.get("original_name") or (item["id"] + ".png")
    entries, err = _package_image_entries(item, name, kind)
    if err or not entries:
        return None, err or "这张图没有该类型的图片", None
    if kind == "split":
        want = "_2_右" if side in ("right", "2") else "_1_左"
        entries = [e for e in entries if want in e[0]] or entries[:1]
    arc, data = entries[0]
    fname = os.path.basename(arc)
    stem, ext = os.path.splitext(fname)
    if kind == "watermark":
        fname = stem + "_watermark" + ext
    elif kind == "split":
        fname = stem.replace("_1_左", "_split_left").replace(
            "_2_右", "_split_right") + ext
    mime = "image/png" if fname.lower().endswith(".png") else \
        "image/jpeg" if fname.lower().endswith((".jpg", ".jpeg")) else \
        "image/webp" if fname.lower().endswith(".webp") else \
        "video/mp4" if fname.lower().endswith(".mp4") else \
        "application/octet-stream"
    return fname, data, mime

def build_package_zip_to(pkg, items, dest, progress=None, kind="all"):
    """Build the Douyin ZIP into dest: per image the original (pixels
    untouched, ComfyUI/EXIF metadata stripped) + a lossless
    watermarked PNG (also metadata-free), plus the copy txt. ~16:9
    images additionally get left/right halves of the watermarked
    version under 分割/ (watermark first, then split, so the signature
    lands in the right half's bottom-right; the untouched original is
    already in the ZIP). No cropping/scaling/black bars. Stored
    originals keep their metadata. Images are encoded in parallel;
    progress(done, total) is called as each finishes. Raises
    PackageBuildError instead of producing an incomplete ZIP."""
    used = {}; names = []
    for i in items:
        name = i.get("original_name") or (i["id"] + ".png")
        if name in used:
            stem, ext = os.path.splitext(name); used[name] += 1
            name = "%s_%d%s" % (stem, used[name], ext)
        else:
            used[name] = 1
        names.append(name)
    failed = []; done = 0
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_STORED) as z:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            futs = {ex.submit(_package_image_entries, i, n, kind): n
                    for i, n in zip(items, names)}
            for fut in concurrent.futures.as_completed(futs):
                entries, err = fut.result()
                done += 1
                if progress: progress(done, len(items))
                if err:
                    failed.append(err); continue
                for arc, data in entries:
                    z.writestr(arc, data)
        if kind == "split" and not any(
                is_16_9(i.get("width"), i.get("height")) for i in items):
            raise PackageBuildError("这个发布包没有 16:9 分割图")
        if failed:
            raise PackageBuildError(
                "有 %d 张原图拉取失败（%s），未生成不完整的 ZIP，请稍后重试"
                % (len(failed), "、".join(failed[:3])))
        z.writestr("文案.txt", copy_text(pkg))
        z.writestr("发布提示.txt", PACKAGE_NOTICE)

# ---- package ZIP build cache / dedupe / progress ----
# Building a multi-image 4K package takes minutes on a small sandbox,
# far beyond a reverse proxy's read timeout, so downloads never build
# inline before responding any more: a build runs once in a background
# thread (repeat clicks / share downloads join the same build), the
# finished ZIP is cached under packages/cache/, and the download
# endpoint streams the cache file as it grows. The UI polls prepare
# for progress, then downloads the cached file instantly.
PKG_BUILD_LOCK = threading.Lock()
PKG_BUILDS = {}          # cache key -> state dict
PKG_CACHE_MAX_BYTES = 2 * 1024**3

def package_cache_key(pkg, items, kind="all"):
    h = hashlib.sha256()
    h.update((kind + "|" + EXPORT_META_VERSION + "|").encode())
    h.update(json.dumps([pkg.get("image_ids"), pkg.get("title"),
                         pkg.get("body"), pkg.get("hashtags")],
                        ensure_ascii=False).encode())
    for i in items:
        h.update(("%s:%s:%s;" % (i["id"], i.get("size"),
                                 i.get("uploaded_at"))).encode())
    return h.hexdigest()[:24]

def _pkg_cache_path(key):
    return os.path.join(PKG_CACHE, key + ".zip")

def _evict_pkg_cache(keep_key):
    try: names = os.listdir(PKG_CACHE)
    except OSError: return
    files = []
    for n in names:
        if not n.endswith(".zip"): continue
        p = os.path.join(PKG_CACHE, n)
        try: files.append((os.path.getmtime(p), os.path.getsize(p), p))
        except OSError: pass
    files.sort(reverse=True)
    total = 0
    for _mt, size, p in files:
        total += size
        if total > PKG_CACHE_MAX_BYTES and \
                os.path.basename(p) != keep_key + ".zip":
            try: os.remove(p)
            except OSError: pass

def package_build_state(pkg, items, start=False, kind="all"):
    """State dict for this package's ZIP: {state: idle|building|ready|
    error, done, total, size, error}. With start=True, kicks off the
    background build if needed (deduplicated across callers)."""
    key = package_cache_key(pkg, items, kind)
    path = _pkg_cache_path(key)
    with PKG_BUILD_LOCK:
        st = PKG_BUILDS.get(key)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return {"state": "ready", "done": len(items),
                    "total": len(items), "size": os.path.getsize(path),
                    "error": None, "_key": key, "_path": path}
        if st and st["state"] == "building":
            th = st.get("_thread")
            if th is not None and not th.is_alive():
                # build thread died without recording an outcome;
                # never leave pollers staring at building 0/N forever
                st.update(state="error",
                          error="打包进程意外中断，请重新点击下载")
            else:
                return dict(st, _key=key, _path=path)
        if not start:
            if st and st["state"] == "error":
                return dict(st, _key=key, _path=path)
            return {"state": "idle", "done": 0, "total": len(items),
                    "size": 0, "error": None, "_key": key, "_path": path}
        st = {"state": "building", "done": 0, "total": len(items),
              "size": 0, "error": None, "_thread": None,
              "started_at": time.time()}
        PKG_BUILDS[key] = st
    def run():
        os.makedirs(PKG_CACHE, exist_ok=True)
        tmp = path + ".tmp"
        def prog(done, total):
            with PKG_BUILD_LOCK:
                st["done"] = done; st["total"] = total
        try:
            build_package_zip_to(pkg, items, tmp, progress=prog, kind=kind)
            os.replace(tmp, path)
            with PKG_BUILD_LOCK:
                st.update(state="ready", done=len(items),
                          size=os.path.getsize(path))
            _evict_pkg_cache(key)
        except BaseException as e:
            try: os.remove(tmp)
            except OSError: pass
            with PKG_BUILD_LOCK:
                st.update(state="error",
                          error=str(e) or "打包失败，请重试")
    th = threading.Thread(target=run, daemon=True)
    st["_thread"] = th
    th.start()
    return dict(st, _key=key, _path=path)

def package_build_public(st):
    return {k: st.get(k) for k in ("state", "done", "total", "size",
                                   "error")}

# ---- Package originals: GitHub LFS direct download ----
# Originals on GitHub are AES-256-GCM ciphertext in a PRIVATE LFS repo
# (plaintext must never go to GitHub). Direct download therefore means:
# server authorizes + mints a short-lived signed LFS URL (PAT stays
# server-side), bytes flow GitHub CDN -> browser, and the browser
# decrypts + strips metadata locally. Server bandwidth ~zero. The
# server ZIP (watermark/split) remains the fallback.
def package_direct_files(pkg, items, base=""):
    """Per-file direct-download manifest for a package. source is
    github (encrypted LFS object verified present in index),
    server (not synced yet; ZIP/server path), or missing."""
    files = []
    used = {}
    for i in items:
        name = i.get("original_name") or (i["id"] + ".png")
        if name in used:
            stem, ext = os.path.splitext(name); used[name] += 1
            name = "%s_%d%s" % (stem, used[name], ext)
        else:
            used[name] = 1
        lfs = i.get("lfs") or {}
        on_github = bool(i.get("lfs_status") == "done" and lfs.get("oid")
                         and lfs.get("encrypted") and gh_configured())
        files.append({
            "image_id": i["id"], "name": name,
            "size": int(lfs.get("plain_size") or i.get("size") or 0),
            "enc_size": int(lfs.get("size") or 0) if on_github else 0,
            "sha256": lfs.get("plain_sha256") or i.get("sha256") or "",
            "source": "github" if on_github else "server",
            "lfs_status": i.get("lfs_status") or "",
            "direct_url": ("%s/api/packages/%s/files/%s/direct"
                           % (base, pkg["id"], i["id"])) if on_github else None,
        })
    return files

def lfs_signed_download_url(item):
    """Short-lived signed GitHub LFS CDN URL for one encrypted
    original, minted with the server-side PAT. Returns None when the
    object is not on GitHub or the action needs extra auth headers
    (those must never be handed to a browser)."""
    lfs = item.get("lfs") or {}
    if not (item.get("lfs_status") == "done" and lfs.get("oid")
            and lfs.get("encrypted")):
        return None
    obj = lfs_batch("download", lfs["oid"],
                    int(lfs.get("size") or item.get("size") or 0))
    dl = (obj.get("actions") or {}).get("download") or {}
    href = dl.get("href") or ""
    headers = dl.get("header") or {}
    if not href.startswith("https://") and not (
            GITHUB_LFS_BASE.startswith("http://127.0.0.1")
            and href.startswith("http://127.0.0.1")):
        return None  # https only (loopback mock in tests)
    if any(k.lower() == "authorization" for k in headers):
        return None
    return href

PAGE_FILE = os.path.join(BASE, "static", "index.html")
# PWA assets served without login (install needs them before auth).
# Whitelist only: request path -> (file in static/, content type, cache).
PWA_FILES = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json", "no-cache"),
    "/sw.js": ("sw.js", "application/javascript", "no-cache"),
    "/icon-192.png": ("icon-192.png", "image/png", "public, max-age=86400"),
    "/icon-512.png": ("icon-512.png", "image/png", "public, max-age=86400"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png", "public, max-age=86400"),
}
_ICON_CACHE = {}
def icon_png_bytes(size):
    """PWA icon, generated on the fly (geometric landscape) so the repo
    needs no binary assets. A real static/icon-<size>.png, if present,
    takes precedence (see PWA serving)."""
    if size in _ICON_CACHE: return _ICON_CACHE[size]
    if Image is None: return None
    # Redesign mark: Action-Blue rounded square + white image glyph,
    # glyph kept inside the maskable safe zone (central 80%).
    ss = size * 4  # supersample for crisp edges at 16px..512px
    img = Image.new("RGB", (ss, ss), (0, 113, 227))
    d = ImageDraw.Draw(img)
    m, w = ss * 0.20, max(4, int(ss * 0.055))
    d.rounded_rectangle([m, m * 1.08, ss - m, ss - m * 1.08],
                        radius=ss * 0.07, outline=(255, 255, 255), width=w)
    cx, cy, r = ss * 0.375, ss * 0.40, ss * 0.045
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 255, 255))
    d.line([(ss * 0.24, ss * 0.72), (ss * 0.43, ss * 0.53),
            (ss * 0.56, ss * 0.65), (ss * 0.66, ss * 0.56),
            (ss * 0.76, ss * 0.72)], fill=(255, 255, 255), width=w,
           joint="curve")
    img = img.resize((size, size), Image.LANCZOS)
    buf = io.BytesIO(); img.save(buf, "PNG")
    _ICON_CACHE[size] = buf.getvalue()
    return _ICON_CACHE[size]
_PAGE_CACHE = {"mtime": None, "html": ""}
def page_html():
    """Frontend lives in static/index.html (split out for branch-parallel
    development). Reloaded when the file changes; deploy must sync
    static/ together with app.py."""
    try:
        mtime = os.path.getmtime(PAGE_FILE)
        if _PAGE_CACHE["mtime"] != mtime:
            with open(PAGE_FILE, encoding="utf-8") as f:
                _PAGE_CACHE["html"] = f.read()
            _PAGE_CACHE["mtime"] = mtime
        return _PAGE_CACHE["html"]
    except OSError:
        return "<!DOCTYPE html><title>图库</title><p>前端文件缺失：static/index.html 未部署。</p>"


def parse_multipart(body, content_type):
    m = re.search(r"boundary=([^;]+)", content_type or "")
    if not m: return {}, {}
    boundary = m.group(1).strip().strip('"').encode()
    fields, files = {}, {}
    for part in body.split(b"--" + boundary):
        if b"\r\n\r\n" not in part: continue
        head, data = part.split(b"\r\n\r\n", 1)
        data = data.rstrip(b"\r\n")
        if data.endswith(b"--"): data = data[:-2].rstrip(b"\r\n")
        name_m = re.search(rb'name="([^"]+)"', head)
        if not name_m: continue
        name = name_m.group(1).decode()
        file_m = re.search(rb'filename="([^"]*)"', head)
        if file_m and file_m.group(1):
            files[name] = (os.path.basename(file_m.group(1).decode("utf-8", "ignore")), data)
        else:
            fields[name] = data.decode("utf-8", "ignore")
    return fields, files

CTYPE = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
         ".webp": "image/webp", ".gif": "image/gif", ".mp4": "video/mp4"}

# CSP: the frontend is one inline <style>/<script> page with inline
# onclick handlers, hence 'unsafe-inline' for script/style; everything
# else is same-origin only (no external fonts/scripts/images at all).
# connect-src also allows GitHub LFS CDN hosts so package originals
# can download GitHub -> browser and decrypt locally (ciphertext
# only; see package_direct_files). Loopback mock only in tests.
_CSP_CONNECT = ("'self' https://media.githubusercontent.com "
                "https://objects.githubusercontent.com "
                "https://github-cloud.githubusercontent.com "
                "https://release-assets.githubusercontent.com")
if GITHUB_LFS_BASE.startswith("http://127.0.0.1"):
    _CSP_CONNECT += " " + GITHUB_LFS_BASE
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
       "style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; "
       "connect-src " + _CSP_CONNECT + "; manifest-src 'self'; "
       "worker-src 'self'; font-src 'self'; base-uri 'self'; "
       "form-action 'self'; frame-ancestors 'none'; object-src 'none'")
ALLOWED_HOSTS = {h.strip().lower() for h in
                 os.environ.get("GALLERY_ALLOWED_HOSTS", "").split(",") if h.strip()}


# ---- manual refresh queue ----
# The puller may run on another host, so a
# click in the UI only records a request here; the puller daemon polls
# GET /api/refresh every ~10s, runs a pull cycle, and reports back via
# POST /api/refresh/report. State survives restarts in refresh_state.json.
REFRESH_COOLDOWN = 15      # seconds after a finished pull
REFRESH_STALE = 900        # requested/running older than this = dead

def load_refresh():
    st = load_json(REFRESH_FILE, None)
    if not isinstance(st, dict) or "status" not in st:
        st = {"status": "idle", "requested_at": 0, "started_at": 0,
              "finished_at": 0, "added": 0, "sources": []}
    return st

def save_refresh(st):
    tmp = REFRESH_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, REFRESH_FILE)

def refresh_public(st):
    now = int(time.time())
    out = dict(st)
    out["pending"] = st["status"] in ("requested", "running")
    out["stale"] = bool(out["pending"] and
                        now - max(st.get("requested_at", 0),
                                  st.get("started_at", 0)) > REFRESH_STALE)
    out["cooldown_left"] = max(
        0, REFRESH_COOLDOWN - (now - st.get("finished_at", 0))) \
        if st["status"] in ("done", "error") else 0
    return out

# ---- public REST API v1 (/api/v1/...) ----
# Bearer API keys managed in Settings -> API 接口. Only sha256 hashes
# are stored (api_keys.json, mode 600); the plaintext key is shown once
# at creation. Scopes: "read" (GET only) and "write" (all). The
# internal /api/* surface and the upload-token mechanism are untouched.
API_RATE_LIMIT = 120          # requests per key per minute
API_RATE_WINDOW = 60
API_KEYS_LOCK = threading.Lock()
_api_rate = {}                # key id -> [timestamps]

def load_api_keys():
    data = load_json(API_KEYS_FILE, [])
    return data if isinstance(data, list) else []

def save_api_keys(keys):
    save_private_json(API_KEYS_FILE, keys)

def api_key_public(k):
    return {"id": k["id"], "name": k.get("name", ""),
            "scope": k.get("scope", "read"),
            "masked": k.get("masked", "••••"),
            "created_at": k.get("created_at"),
            "last_used_at": k.get("last_used_at")}

def create_api_key(name, scope):
    plain = "gk_live_" + secrets.token_urlsafe(32)
    rec = {"id": secrets.token_hex(8),
           "name": (name or "").strip()[:60] or "未命名",
           "scope": "write" if scope == "write" else "read",
           "hash": hashlib.sha256(plain.encode()).hexdigest(),
           "masked": plain[:12] + "••••" + plain[-4:],
           "created_at": int(time.time()), "last_used_at": None}
    with API_KEYS_LOCK:
        keys = load_api_keys(); keys.append(rec); save_api_keys(keys)
    return rec, plain

def find_api_key(plain):
    if not plain:
        return None
    digest = hashlib.sha256(plain.encode()).hexdigest()
    for k in load_api_keys():
        if hmac.compare_digest(k.get("hash", ""), digest):
            return k
    return None

def touch_api_key(kid):
    now = int(time.time())
    with API_KEYS_LOCK:
        keys = load_api_keys()
        for k in keys:
            if k["id"] == kid:
                if now - (k.get("last_used_at") or 0) > 60:
                    k["last_used_at"] = now; save_api_keys(keys)
                break

def api_rate_check(kid):
    """Sliding window; returns (allowed, remaining, retry_after)."""
    now = time.time()
    with API_KEYS_LOCK:
        hits = [t for t in _api_rate.get(kid, [])
                if now - t < API_RATE_WINDOW]
        if len(hits) >= API_RATE_LIMIT:
            _api_rate[kid] = hits
            return False, 0, max(1, int(hits[0] + API_RATE_WINDOW - now) + 1)
        hits.append(now); _api_rate[kid] = hits
        return True, API_RATE_LIMIT - len(hits), 0

API_BATCH_MAX_IDS = 1000      # ids per batch call (internal UI batch
                              # has no cap; the public API does)

def orientation_of(item):
    """Same rule as the web UI: ratio within +/-5% of 1 is square."""
    w, h = item.get("width") or 0, item.get("height") or 0
    if not (isinstance(w, (int, float)) and isinstance(h, (int, float))
            and w > 0 and h > 0):
        return ""
    r = w / h
    return "landscape" if r > 1.05 else "portrait" if r < 0.95 else "square"

PLATFORMS = {"openi": "OpenI", "baidu": "百度 AI Studio",
             "tencent": "腾讯 Cloud Studio", "pixai": "PixAI",
             "modelscope": "魔搭", "amd": "AMD", "other": "其他"}
PLATFORM_ALIASES = {"openi": "openi", "baidu": "baidu",
                    "baidu-aistudio": "baidu", "aistudio": "baidu",
                    "tencent": "tencent", "cloudstudio": "tencent",
                    "cloud-studio": "tencent", "pixai": "pixai",
                    "modelscope": "modelscope", "amd": "amd",
                    "radeon": "amd", "radeon-cloud": "amd", "other": "other"}

def normalize_platform(value, default="openi"):
    """Canonical platform id; unknown/empty falls back to default.
    Historical items have no platform field and read as openi."""
    if isinstance(value, str):
        v = PLATFORM_ALIASES.get(value.strip().lower())
        if v: return v
    return default

def platform_of(item):
    return normalize_platform((item or {}).get("platform"))

def validate_image_patch(patch):
    """Validate a PATCH body (single + batch share this). Returns
    (clean, error_message); clean holds only the fields present."""
    clean = {}
    if "tags" in patch:
        tags = patch["tags"]
        if isinstance(tags, str):
            tags = re.split(r"[,，]", tags)
        if not isinstance(tags, list) or \
                not all(isinstance(t, str) for t in tags):
            return None, "tags must be a list of strings or a string"
        tags = [t.strip() for t in tags if t.strip()]
        if len(tags) > 50 or any(len(t) > 100 for t in tags):
            return None, "tags: at most 50 tags, each at most 100 chars"
        clean["tags"] = tags
    if "favorite" in patch:
        if not isinstance(patch["favorite"], bool):
            return None, "favorite must be a boolean"
        clean["favorite"] = patch["favorite"]
    if "group_ids" in patch:
        gids, err = validate_group_ids(patch["group_ids"])
        if err:
            return None, err
        clean["group_ids"] = gids
    if "rejected" in patch:
        if not isinstance(patch["rejected"], bool):
            return None, "rejected must be a boolean"
        clean["rejected"] = patch["rejected"]
    if "rating" in patch:
        if valid_rating(patch["rating"]) is None:
            return None, "rating must be an integer 0-5"
        clean["rating"] = patch["rating"]
    if "note" in patch:
        note = patch["note"]
        if not isinstance(note, str):
            return None, "note must be a string"
        # keep newlines/tabs, drop other control chars
        note = "".join(c for c in note
                       if c in "\n\t" or ord(c) >= 32)
        if len(note) > 2000:
            return None, "note must be at most 2000 chars"
        clean["note"] = note
    if "evaluation" in patch:
        ev = patch["evaluation"]
        if not isinstance(ev, str):
            return None, "evaluation must be a string"
        ev = "".join(c for c in ev if c in "\n\t" or ord(c) >= 32)
        if len(ev) > 2000:
            return None, "evaluation must be at most 2000 chars"
        clean["evaluation"] = ev
    if "ai_note_suggestion" in patch:
        sug = patch["ai_note_suggestion"]
        if sug is not None and not isinstance(sug, str):
            return None, "ai_note_suggestion must be a string or null"
        if isinstance(sug, str) and len(sug) > 500:
            return None, "ai_note_suggestion must be at most 500 chars"
        clean["ai_note_suggestion"] = sug
    if "platform" in patch:
        if not isinstance(patch["platform"], str) or \
                patch["platform"].strip().lower() not in PLATFORM_ALIASES:
            return None, ("platform must be one of: "
                          + ", ".join(sorted(PLATFORMS)))
        clean["platform"] = normalize_platform(patch["platform"])
    if "category" in patch:
        cat = patch["category"]
        if not isinstance(cat, str) or not cat.strip():
            return None, "category must be a non-empty string"
        cat = cat.strip()
        if len(cat) > 100 or cat in (".", "..") or \
                any(c in cat for c in "/\\\x00"):
            return None, "category must not contain path separators"
        clean["category"] = cat
    return clean, None

def apply_image_patch(item, clean):
    """Apply a validated patch in place (caller holds INDEX_LOCK and
    saves). Category change moves the original, like the UI does."""
    if "tags" in clean:
        item["tags"] = clean["tags"]
    if "group_ids" in clean:
        # filter again at apply time: a group deleted between
        # validation and here must not leave a dangling reference
        known = {g["id"] for g in load_favorite_groups()}
        item["group_ids"] = [g for g in clean["group_ids"]
                             if g in known]
        if item["group_ids"]:
            # joining a group auto-favorites (also wins over a
            # favorite=false in the same patch)
            item["favorite"] = True
    if "favorite" in clean:
        if clean["favorite"]:
            item["favorite"] = True
        elif not ("group_ids" in clean and item.get("group_ids")):
            # unfavoriting removes the image from ALL groups
            item["favorite"] = False
            item["group_ids"] = []
    if "rating" in clean:
        item["rating"] = clean["rating"]
    if "rejected" in clean:
        item["rejected"] = clean["rejected"]
    if "note" in clean:
        item["note"] = clean["note"]
    if "evaluation" in clean:
        item["evaluation"] = clean["evaluation"]
    if "ai_note_suggestion" in clean:
        item["ai_note_suggestion"] = clean["ai_note_suggestion"]
    if "platform" in clean:
        item["platform"] = clean["platform"]
    newcat = clean.get("category")
    if newcat and newcat != item["category"] and not item.get("deleted_at"):
        ext = os.path.splitext(item["relpath"])[1]
        rel = "/".join((newcat, item["date"], item["id"] + ext))
        fp = os.path.join(DATA, rel)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        try:
            os.replace(os.path.join(DATA, item["relpath"]), fp)
            item["relpath"] = rel
        except OSError:
            pass
        item["category"] = newcat

def validate_batch_ids(body, extra_fields):
    """Validate a batch request body. Returns (ids, error_message).
    ids are de-duplicated, request order preserved."""
    unknown = set(body) - {"ids"} - set(extra_fields)
    if unknown:
        return None, "unknown field(s): %s" % ", ".join(sorted(unknown))
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids:
        return None, "ids (non-empty list) required"
    if len(ids) > API_BATCH_MAX_IDS:
        return None, "at most %d ids per batch call" % API_BATCH_MAX_IDS
    if not all(isinstance(i, str) and i.strip() for i in ids):
        return None, "ids must be non-empty strings"
    seen, out = set(), []
    for i in ids:
        if i not in seen:
            seen.add(i); out.append(i)
    return out, None

def ingest_image(orig, data, fields):
    """Shared ingest for /api/upload and POST /api/v1/images.
    Returns (item, duplicate, restored_from_trash)."""
    digest = hashlib.sha256(data).hexdigest()
    with INDEX_LOCK:
        items = load_json(INDEX, [])
        if ensure_hashes(items): save_index(items)
        dup = next((i for i in items if i.get("sha256") == digest), None)
        restored = bool(dup and dup.get("deleted_at") and restore_item(dup))
        if dup and fields.get("platform"):
            # explicit platform on re-upload corrects the stored origin
            dup["platform"] = normalize_platform(fields.get("platform"))
            save_index(items)
        elif restored: save_index(items)
    if dup:
        return dup, True, restored
    video = is_video_bytes(data) or orig.lower().endswith(".mp4")
    prompt = fields.get("prompt", "") or extract_prompt(data)
    category = fields.get("category", "") or classify(prompt, orig)
    tags = [t.strip() for t in re.split(r"[,，]", fields.get("tags", ""))
            if t.strip()]
    date = gallery_date()
    ext = os.path.splitext(orig)[1].lower() or ".png"
    if video: ext = ".mp4"
    elif ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"): ext = ".png"
    iid = secrets.token_hex(8)
    rel = "/".join((category, date, iid + ext))
    fp = os.path.join(DATA, rel)
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    with open(fp, "wb") as f: f.write(data)
    make_thumb(fp if video else data, iid)
    threading.Thread(target=make_preview, args=(fp, iid),
                     daemon=True).start()
    if video:
        w, h, duration = mp4_meta(data)
    else:
        w, h = image_size(data); duration = None
    item = {"id": iid, "original_name": orig, "relpath": rel,
            "category": category, "tags": tags, "prompt": prompt,
            "date": date, "size": len(data), "width": w, "height": h,
            "uploaded_at": int(time.time()), "favorite": False, "rating": 0, "rejected": False, "note": "", "evaluation": "",
            "group_ids": [],
            "sha256": digest,
            "kind": "video" if video else "image",
            "platform": normalize_platform(fields.get("platform")),
            "duration": duration,
            "gen": extract_gen_meta(data)}
    with INDEX_LOCK:
        items = load_json(INDEX, [])
        dup = next((i for i in items if i.get("sha256") == digest), None)
        if dup:
            for pth in (fp, thumb_path(iid),
                        os.path.join(PREVIEWS, iid + ".webp"),
                        os.path.join(PREVIEWS, iid + ".jpg")):
                try: os.remove(pth)
                except OSError: pass
            return dup, True, False
        items.append(item); save_index(items)
    if gh_configured(): enqueue_lfs([iid])
    _ingest_ai_hooks(iid)
    return item, False, False

# ---- AI 修图工具箱 (edit_tools.py; templates/edit/*.json) ----
def _edit_item_bytes(item):
    fp = ensure_original_path(item)
    if not fp or not os.path.isfile(fp):
        raise edit_tools.EditError("原图文件不在本地（可能在云端备份里），先恢复原图再修图", 409)
    with open(fp, "rb") as f:
        return f.read()

def _edit_ingest_result(orig_name, data, parent, tool, job_id):
    """Ingest a ComfyUI edit output as a NEW image linked to its parent.
    The parent file/index entry is never modified."""
    label = edit_tools.TOOLS[tool]["label"]
    fields = {"category": parent.get("category", ""),
              "tags": "AI修图,%s" % label,
              "platform": platform_of(parent),
              "prompt": parent.get("prompt", "")}
    item, _dup, _restored = ingest_image(orig_name, data, fields)
    with INDEX_LOCK:
        items = load_json(INDEX, [])
        for i in items:
            if i["id"] == item["id"]:
                i["parent_id"] = parent["id"]
                i["edit_of"] = parent["id"]
                i["edit_tool"] = tool
                i["edit_job_id"] = job_id
                tags = i.get("tags") or []
                for t in ("AI修图", label):
                    if t not in tags:
                        tags.append(t)
                i["tags"] = tags
                item = i
                break
        save_index(items)
    return item

edit_tools.init({
    "sources": lambda: load_sources(),
    "find_item": lambda iid: next(
        (i for i in load_json(INDEX, []) if i["id"] == iid), None),
    "item_bytes": _edit_item_bytes,
    "ingest_result": _edit_ingest_result,
})
# ---- background jobs + ComfyUI replicate / variant ----
# Shared job contract lives in jobs.py (JobStore). Runners register
# by job type; replicate/variant are registered below, other types
# (edit/tag/semantic) register theirs at integration time. A job
# whose type has no runner stays queued (visible in the job center)
# instead of failing silently.
JOB_STORE = jobs_mod.JobStore(JOBS_FILE)
JOB_RUNNERS = {}
_JOB_ACTIVE = {}          # job_id -> (source_url, comfy prompt_id)
_JOB_ACTIVE_LOCK = threading.Lock()


def register_job_runner(job_type, fn):
    JOB_RUNNERS[job_type] = fn


def start_job(job):
    """Run a queued job on a daemon thread if a runner exists."""
    runner = JOB_RUNNERS.get(job.get("type"))
    if runner is None:
        return False
    threading.Thread(target=_run_job_guarded, args=(runner, job["id"]),
                     daemon=True).start()
    return True


def _run_job_guarded(runner, job_id):
    try:
        runner(job_id)
    except Exception as e:  # runner bugs must not strand the job
        job = JOB_STORE.get(job_id)
        if job and job.get("status") in jobs_mod.ACTIVE_STATUSES:
            JOB_STORE.update(job_id, status="failed", label="失败",
                             error="任务执行出错：%s" % str(e)[:300])


def job_public(job):
    return {k: job.get(k) for k in (
        "id", "type", "status", "source_image_id", "result_image_ids",
        "progress", "label", "error", "created_at", "updated_at",
        "params", "total", "done", "result", "sync")}


def _job_poll_seconds():
    try:
        return max(0.05, float(os.environ.get(
            "GALLERY_JOB_POLL_MS", "1000")) / 1000.0)
    except ValueError:
        return 1.0


def _job_timeout_seconds():
    try:
        return max(5, int(os.environ.get("GALLERY_JOB_TIMEOUT", "1800")))
    except ValueError:
        return 1800


REPLICATE_BOUNDS = {
    "count": (1, 8), "steps": (1, 150), "cfg": (0, 30),
    "width": (64, 4096), "height": (64, 4096),
    "seed": (0, 999999999999999),
}


def validate_replicate_params(body, job_type):
    """Validate a replicate/variant submit body. Returns
    (params, error_message). params is what gets stored on the job
    (and replayed verbatim on retry)."""
    if not isinstance(body, dict):
        return None, "请求体必须是 JSON 对象"
    unknown = set(body) - {"type", "source_image_id", "image_id",
                           "count", "source_id", "tweaks", "label"}
    if unknown:
        return None, "unknown field(s): %s" % ", ".join(sorted(unknown))
    tweaks_in = body.get("tweaks") or {}
    if not isinstance(tweaks_in, dict):
        return None, "tweaks 必须是对象"
    unknown = set(tweaks_in) - {"prompt", "loras", "steps", "cfg",
                                "width", "height", "seed"}
    if unknown:
        return None, "tweaks unknown field(s): %s" % ", ".join(
            sorted(unknown))
    params = {"count": 1, "source_id": body.get("source_id") or "",
              "tweaks": {}}
    count = body.get("count", 1)
    if isinstance(count, bool) or not isinstance(count, int) or \
            not REPLICATE_BOUNDS["count"][0] <= count <= \
            REPLICATE_BOUNDS["count"][1]:
        return None, "count 必须是 1-8 的整数"
    params["count"] = count
    if params["source_id"] and not isinstance(params["source_id"], str):
        return None, "source_id 必须是字符串"
    tweaks = {}
    if tweaks_in.get("prompt") is not None:
        if not isinstance(tweaks_in["prompt"], str) or \
                len(tweaks_in["prompt"]) > 8000:
            return None, "prompt 必须是 8000 字以内的字符串"
        tweaks["prompt"] = tweaks_in["prompt"]
    for field in ("steps", "width", "height", "seed"):
        v = tweaks_in.get(field)
        if v is None:
            continue
        lo, hi = REPLICATE_BOUNDS[field]
        if isinstance(v, bool) or not isinstance(v, int) or \
                not lo <= v <= hi:
            return None, "%s 必须是 %d-%d 的整数" % (field, lo, hi)
        tweaks[field] = v
    if tweaks_in.get("cfg") is not None:
        v = tweaks_in["cfg"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or \
                not REPLICATE_BOUNDS["cfg"][0] <= v <= \
                REPLICATE_BOUNDS["cfg"][1]:
            return None, "cfg 必须是 0-30 的数字"
        tweaks["cfg"] = float(v)
    if tweaks_in.get("loras") is not None:
        loras = tweaks_in["loras"]
        if not isinstance(loras, list) or len(loras) > 20:
            return None, "loras 必须是最多 20 项的列表"
        clean = []
        for entry in loras:
            if not isinstance(entry, dict) or \
                    not isinstance(entry.get("name"), str) or \
                    not entry["name"]:
                return None, "loras 每项要有 name"
            item = {"name": entry["name"]}
            for wfield in ("strength_model", "strength_clip"):
                w = entry.get(wfield)
                if w is None:
                    continue
                if isinstance(w, bool) or \
                        not isinstance(w, (int, float)) or \
                        not -3 <= w <= 3:
                    return None, "LoRA 权重必须是 -3 到 3 的数字"
                item[wfield] = float(w)
            clean.append(item)
        tweaks["loras"] = clean
    params["tweaks"] = tweaks
    return params, None


def pick_comfy_source(source_id=""):
    """Configured ComfyUI source by id, else first enabled one.
    Returns (source_dict, error_message)."""
    sources = [s for s in load_sources() if isinstance(s, dict)]
    if source_id:
        src = next((s for s in sources if s.get("id") == source_id),
                   None)
        if not src:
            return None, "选的 ComfyUI 地址不存在了，刷新后重新选一个。"
        return src, None
    src = next((s for s in sources if s.get("enabled", True)), None)
    if not src:
        return None, ("还没有配置 ComfyUI 地址。先到设置 → ComfyUI "
                      "地址里添加一个，再回来出图。")
    return src, None


def replicate_info(item):
    """What the tweak panel needs: workflow availability + defaults."""
    gen = item.get("gen") or {}
    info = {"image_id": item["id"], "prompt": item.get("prompt", ""),
            "width": item.get("width"), "height": item.get("height"),
            "gen": gen, "has_workflow": False, "workflow_kind": "",
            "workflow_error": ""}
    try:
        fp = ensure_original_path(item)
    except Exception:
        fp = None
    if not fp or not os.path.isfile(fp):
        info["workflow_error"] = "原图不在本地（可能已清理），没法读取工作流。"
        return info
    chunks = png_text_from_file(fp)
    try:
        kind, _data = replicate_mod.extract_workflow(chunks)
        info["has_workflow"] = True
        info["workflow_kind"] = kind
    except replicate_mod.WorkflowError as e:
        info["workflow_error"] = str(e)
    return info


def create_replicate_job(job_type, source_image_id, body):
    """Validate + create + start. Returns (job, error, http_status)."""
    item = next((i for i in load_json(INDEX, [])
                 if i["id"] == source_image_id
                 and not i.get("deleted_at")), None)
    if not item:
        return None, "原图不存在（可能已删除）", 404
    params, err = validate_replicate_params(body, job_type)
    if err:
        return None, err, 400
    src, err = pick_comfy_source(params.get("source_id") or "")
    if err:
        return None, err, 400
    params["source_id"] = src.get("id", "")
    info = replicate_info(item)
    if not info["has_workflow"]:
        return None, info["workflow_error"], 422
    label = "复刻出图" if job_type == "replicate" else "变体出图"
    if params["count"] > 1:
        label += " ×%d" % params["count"]
    job = JOB_STORE.create(job_type, source_image_id, params,
                           label=label)
    start_job(job)
    return job, None, 202


def cancel_job(job_id):
    """Cancel via the store + tell ComfyUI (delete queued prompt /
    interrupt running one). Returns the job or None."""
    job = JOB_STORE.get(job_id)
    if not job:
        return None
    was_active = job.get("status") in jobs_mod.ACTIVE_STATUSES
    if was_active and job.get("type") in ("quark_sync",
                                          "github_sync"):
        with SYNC_CANCEL_LOCK:
            SYNC_CANCEL.add(job_id)
    if was_active and job.get("type") == "edit":
        edit_tools.cancel_active(job)
    job = JOB_STORE.cancel(job_id)
    if was_active:
        with _JOB_ACTIVE_LOCK:
            active = _JOB_ACTIVE.get(job_id)
        if active:
            url, prompt_id = active
            client = replicate_mod.ComfyClient(url)
            state = ""
            try:
                state = replicate_mod.queue_state(client.queue(),
                                                  prompt_id)
            except replicate_mod.ComfyError:
                pass
            if state == "queued":
                client.delete_queued([prompt_id])
            elif state == "running":
                client.interrupt()
            else:
                # unknown: try both, they are harmless no-ops
                client.delete_queued([prompt_id])
                client.interrupt()
    return job


def retry_job(job_id):
    """Retry a failed/cancelled job. Returns (job, error, status).
    Sync jobs retry only the failed / not-yet-processed files."""
    old = JOB_STORE.get(job_id)
    if not old:
        return None, "任务不存在", 404
    if old.get("type") in ("quark_sync", "github_sync"):
        sync = old.get("sync") or {}
        if old.get("status") in ("queued", "running"):
            return None, "同步还在进行中", 409
        if not sync.get("failed") and \
                old.get("status") not in ("failed", "cancelled"):
            return None, "没有失败的文件需要重试", 409
        params = dict(old.get("params") or {})
        results = sync.get("results") or []
        done_ok = {r["id"] for r in results
                   if r.get("status") in ("uploaded", "skipped")}
        retry_ids = [i for i in (params.get("image_ids") or [])
                     if i not in done_ok]
        if not retry_ids:
            return None, "没有失败的文件需要重试", 409
        params["image_ids"] = retry_ids
        params["retry_of"] = job_id
        kind = "quark" if old["type"] == "quark_sync" else "github"
        label = ("同步到夸克 · 重试 %d 张" % len(retry_ids)
                 if kind == "quark"
                 else "同步到 GitHub · 重试 %d 张" % len(retry_ids))
        job = JOB_STORE.create(old["type"], None, params, label=label)
        JOB_STORE.update(job["id"], total=len(retry_ids), done=0)
        start_job(job)
        return JOB_STORE.get(job["id"]) or job, None, 202
    if old.get("status") not in ("failed", "cancelled"):
        return None, "只有失败或已取消的任务可以重试", 409
    job = JOB_STORE.retry(job_id)
    start_job(job)
    return job, None, 202


def _run_quark_sync_job(job_id):
    job = JOB_STORE.get(job_id)
    if not job:
        return
    params = job.get("params") or {}
    qk_sync_selected(params.get("image_ids") or [],
                     target_dir=params.get("target_dir") or None,
                     date_subfolder=params.get(
                         "date_subfolder", True),
                     set_default=bool(params.get("set_default")),
                     package_id=params.get("package_id") or "",
                     job_id=job_id)


def _run_github_sync_job(job_id):
    job = JOB_STORE.get(job_id)
    if not job:
        return
    params = job.get("params") or {}
    enqueue_lfs(params.get("image_ids") or [],
                package_id=params.get("package_id") or "",
                job_id=job_id)


def _ingest_job_result(data, filename, source_item, job):
    """Ingest one generated image, link it to its parent, return id.
    Dedupe: identical bytes return the existing image id (replicate
    with the same seed can legitimately reproduce the source)."""
    item, dup, _restored = ingest_image(
        filename, data, {"category": source_item.get("category", ""),
                         "platform": platform_of(source_item)})
    if item["id"] != source_item["id"]:
        with INDEX_LOCK:
            items = load_json(INDEX, [])
            for it in items:
                if it["id"] == item["id"] and not it.get("parent_id"):
                    it["parent_id"] = source_item["id"]
                    it["variant_of"] = source_item["id"]
                    it["job_id"] = job["id"]
                    it["job_type"] = job["type"]
                    save_index(items)
                    break
    return item["id"]


def _run_replicate_job(job_id):
    job = JOB_STORE.get(job_id)
    if not job or job.get("status") == "cancelled":
        return
    params = job.get("params") or {}
    tweaks = dict(params.get("tweaks") or {})
    count = params.get("count") or 1
    JOB_STORE.update(job_id, status="running", progress=2,
                     label="准备工作流…", total=count, done=0)
    item = next((i for i in load_json(INDEX, [])
                 if i["id"] == job.get("source_image_id")
                 and not i.get("deleted_at")), None)
    if not item:
        JOB_STORE.update(job_id, status="failed", label="失败",
                         error="原图不存在（可能已删除），没法出图。")
        return
    src, err = pick_comfy_source(params.get("source_id") or "")
    if err:
        JOB_STORE.update(job_id, status="failed", label="失败",
                         error=err)
        return
    client = replicate_mod.ComfyClient(src.get("url") or "")
    try:
        fp = ensure_original_path(item)
    except Exception:
        fp = None
    if not fp or not os.path.isfile(fp):
        JOB_STORE.update(job_id, status="failed", label="失败",
                         error="原图不在本地（可能已清理），没法读取工作流。")
        return
    try:
        kind, workflow = replicate_mod.extract_workflow(
            png_text_from_file(fp))
        # object_info doubles as the online check and drives both
        # UI->API conversion and the missing node/model preflight
        object_info = client.object_info()
        base_prompt = replicate_mod.to_api_prompt(kind, workflow,
                                                  object_info)
        problems = replicate_mod.preflight(base_prompt, object_info)
        if problems:
            raise replicate_mod.ComfyError(
                "这个 ComfyUI 缺东西，跑不了：" + "；".join(problems[:6])
                + ("；等共 %d 处" % len(problems)
                   if len(problems) > 6 else "")
                + "。补齐后点重试，或换一个地址。")
    except (replicate_mod.WorkflowError,
            replicate_mod.ComfyError) as e:
        JOB_STORE.update(job_id, status="failed", label="失败",
                         error=str(e))
        return
    result_ids = []
    poll = _job_poll_seconds()
    timeout = _job_timeout_seconds()
    for index in range(count):
        current = JOB_STORE.get(job_id)
        if not current or current.get("status") == "cancelled":
            return
        run_tweaks = dict(tweaks)
        if job["type"] == "variant":
            base_seed = run_tweaks.get("seed")
            run_tweaks["seed"] = (base_seed + index) \
                if base_seed is not None else \
                secrets.randbelow(999999999999999)
        prompt = copy.deepcopy(base_prompt)
        try:
            replicate_mod.apply_tweaks(prompt, run_tweaks)
            JOB_STORE.update(
                job_id, progress=int(index * 100 / count) + 3,
                label="提交到 ComfyUI（%d/%d）…" % (index + 1, count))
            prompt_id = client.submit(prompt, "gallery-" + job_id)
        except (replicate_mod.WorkflowError,
                replicate_mod.ComfyError) as e:
            JOB_STORE.update(job_id, status="failed", label="失败",
                             error=str(e),
                             result_image_ids=result_ids)
            return
        with _JOB_ACTIVE_LOCK:
            _JOB_ACTIVE[job_id] = (src.get("url") or "", prompt_id)
        entry = None
        deadline = time.time() + timeout
        try:
            while True:
                current = JOB_STORE.get(job_id)
                if not current or current.get("status") == "cancelled":
                    return
                entry = client.history(prompt_id)
                if entry is not None:
                    break
                state = ""
                try:
                    state = replicate_mod.queue_state(client.queue(),
                                                      prompt_id)
                except replicate_mod.ComfyError:
                    pass
                frac = 0.6 if state == "running" else 0.25
                JOB_STORE.update(
                    job_id,
                    progress=int((index + frac) * 100 / count),
                    label=("ComfyUI 生成中（%d/%d）…"
                           if state == "running" else
                           "ComfyUI 排队中（%d/%d）…")
                    % (index + 1, count))
                if time.time() > deadline:
                    client.interrupt()
                    raise replicate_mod.ComfyError(
                        "ComfyUI 超过 %d 秒还没出图，已中断。"
                        "可能是它卡住了，确认状态后点重试。" % timeout)
                time.sleep(poll)
        except replicate_mod.ComfyError as e:
            JOB_STORE.update(job_id, status="failed", label="失败",
                             error=str(e),
                             result_image_ids=result_ids)
            return
        finally:
            with _JOB_ACTIVE_LOCK:
                _JOB_ACTIVE.pop(job_id, None)
        current = JOB_STORE.get(job_id)
        if not current or current.get("status") == "cancelled":
            return
        error = replicate_mod.history_error(entry)
        outputs = replicate_mod.history_outputs(entry)
        if error or not outputs:
            JOB_STORE.update(
                job_id, status="failed", label="失败",
                error=error or "ComfyUI 跑完了但没有输出图片"
                               "（工作流可能没有 SaveImage 节点）。",
                result_image_ids=result_ids)
            return
        try:
            for filename, subfolder, type_ in outputs:
                data = client.view(filename, subfolder, type_)
                rid = _ingest_job_result(data, filename, item, job)
                if rid not in result_ids:
                    result_ids.append(rid)
        except replicate_mod.ComfyError as e:
            JOB_STORE.update(job_id, status="failed", label="失败",
                             error=str(e),
                             result_image_ids=result_ids)
            return
        JOB_STORE.update(
            job_id, done=index + 1, result_image_ids=result_ids,
            progress=int((index + 1) * 100 / count),
            label="已出 %d/%d 张" % (index + 1, count))
    JOB_STORE.update(job_id, status="done", progress=100,
                     label="完成，新增 %d 张" % len(result_ids),
                     result_image_ids=result_ids, done=count)


register_job_runner("replicate", _run_replicate_job)
register_job_runner("variant", _run_replicate_job)
register_job_runner("tag", _run_tag_job)
register_job_runner("semantic", _run_semantic_job)
edit_tools.init({"job_store": JOB_STORE, "start_job": start_job})
register_job_runner("edit", edit_tools.run_job)
register_job_runner("quark_sync", _run_quark_sync_job)
register_job_runner("github_sync", _run_github_sync_job)


def openapi_spec():
    def op(summary, scope="read"):
        return {"summary": summary,
                "security": [{"bearerAuth": []}],
                "x-required-scope": scope,
                "responses": {"200": {"description": "OK"},
                              "401": {"description": "Missing/invalid API key"},
                              "403": {"description": "Scope insufficient"},
                              "404": {"description": "Not found"},
                              "429": {"description": "Rate limited"}}}
    paths = {
        "/health": {"get": {"summary": "Health check (no auth)",
                            "responses": {"200": {"description": "OK"}}}},
        "/images": {"get": dict(
            op("List images (paginated, searchable, filterable)"),
            parameters=[
                {"name": n, "in": "query", "schema": s}
                for n, s in [
                    ("page", {"type": "integer", "default": 1}),
                    ("page_size", {"type": "integer", "default": 50,
                                   "maximum": 200}),
                    ("q", {"type": "string"}),
                    ("category", {"type": "string"}),
                    ("favorite", {"type": "string", "enum": ["1"]}),
                    ("group_id", {"type": "string",
                                  "description": "favorite-group "
                                  "id, or 'none' for favorited but "
                                  "ungrouped; unknown id -> 404"}),
                    ("min_rating", {"type": "integer", "minimum": 0,
                                    "maximum": 5}),
                    ("rating", {"type": "integer", "minimum": 0,
                                "maximum": 5,
                                "description": "exact rating"}),
                    ("unrated", {"type": "string", "enum": ["1"],
                                 "description": "only rating=0"}),
                    ("model", {"type": "string",
                               "description": "exact model name"}),
                    ("lora", {"type": "string",
                              "description": "exact LoRA name"}),
                    ("tag", {"type": "string",
                             "description": "exact tag"}),
                    ("orientation", {"type": "string", "enum": [
                        "landscape", "portrait", "square"],
                        "description": "square = ratio within "
                                       "+/-5% of 1, as in the UI"}),
                    ("min_long_edge", {"type": "integer", "minimum": 1,
                                       "description": "max(width,"
                                       "height) >= value"}),
                    ("date_from", {"type": "string",
                                   "format": "date"}),
                    ("date_to", {"type": "string", "format": "date"}),
                    ("sort", {"type": "string", "enum": [
                        "newest", "oldest", "size_desc", "size_asc",
                        "rating_desc"], "default": "newest"})]]),
                    "post": op("Upload image (multipart)", "write")},
        "/images/{id}": {"get": op("Image detail"),
                         "patch": op("Update tags/category/favorite/rating (0-5)/evaluation+note (each <=2000 chars, private)/rejected (bool)/"
                         "group_ids (joining a group auto-"
                         "favorites; favorite=false clears "
                         "group_ids)", "write"),
                         "delete": op("Move image to trash", "write")},
        "/images/{id}/file": {"get": dict(
            op("Download thumb/preview/original; "
               "variant=original&metadata=strip returns a "
               "metadata-stripped original (lossless, pixels "
               "unchanged, filename gets _clean suffix)"),
            parameters=[
                {"name": "id", "in": "path", "required": True,
                 "schema": {"type": "string"}},
                {"name": "variant", "in": "query",
                 "schema": {"type": "string",
                            "enum": ["thumb", "preview", "original"],
                            "default": "original"}},
                {"name": "metadata", "in": "query",
                 "description": "Only with variant=original: "
                                "strip removes ComfyUI prompt/"
                                "workflow text and EXIF losslessly; "
                                "keep (default) is byte-identical",
                 "schema": {"type": "string",
                            "enum": ["keep", "strip"],
                            "default": "keep"}}])},
        "/images/batch-delete": {"post": op(
            "Batch move images to trash {ids}; missing/already-"
            "trashed ids are reported in 'missing', not an error",
            "write")},
        "/images/batch-patch": {"post": op(
            "Batch update {ids, tags?/category?/favorite?/rating?/evaluation?/note?/rejected?/"
            "group_ids?}; "
            "validated like PATCH /images/{id}; missing ids "
            "reported in 'missing'", "write")},
        "/images/batch-zip": {"post": op(
            "Batch download ZIP {ids, metadata=keep|strip}; strip "
            "uses _clean filenames; missing ids skipped "
            "(X-Missing-Count header), 400 if none exist", "write")},
        "/trash": {"get": op(
            "List trash (paginated; deleted_at + days_left)")},
        "/trash/{id}/restore": {"post": op(
            "Restore image from trash", "write")},
        "/trash/{id}": {"delete": op(
            "Permanently purge one trashed image", "write")},
        "/trash/empty": {"post": op(
            "Permanently purge the whole trash", "write")},
        "/categories": {"get": op("Category counts")},
        "/stats": {"get": op("Totals and storage")},
        "/refresh": {"post": op("Trigger notebook pull", "write")},
        "/refresh/status": {"get": op("Pull status")},
        "/packages": {"get": op("List publish packages"),
                      "post": op("Create publish package", "write")},
        "/packages/{id}": {
            "get": op("Publish package detail"),
            "patch": op("Update package status "
                        "{status: pending|published} only", "write"),
            "delete": op("Delete publish package (images kept)",
                         "write")},
        "/packages/{id}/regenerate": {"post": op(
            "Regenerate package copy {ai?: bool}; default template, "
            "ai=true uses the gallery's configured AI (key never "
            "exposed), failure 422", "write")},
        "/packages/{id}/download": {"get": op(
            "Download package ZIP; ?kind=all (default, originals+"
            "watermark+split+copy) | original | watermark | split "
            "(each separate ZIP with copy txt; split 422 when the "
            "package has no ~16:9 images)")},
        "/packages/{id}/files/{image_id}/download": {"get": op(
            "Download one package image: ?kind=original (metadata "
            "stripped) | watermark | split&side=left|right")},
        "/packages/{id}/files/{image_id}/direct": {"get": op(
            "302 redirect to short-lived signed GitHub LFS URL for "
            "the encrypted original (.enc, AES-256-GCM; decrypt "
            "locally). 404 when not synced to GitHub. PAT never "
            "exposed")},
        "/prompts": {"get": dict(
            op("Prompt library: distinct prompts with count, "
               "last_used, favorite"),
            parameters=[
                {"name": n, "in": "query", "schema": s}
                for n, s in [
                    ("page", {"type": "integer", "default": 1}),
                    ("page_size", {"type": "integer", "default": 50,
                                   "maximum": 200}),
                    ("q", {"type": "string",
                           "description": "substring search"}),
                    ("favorite", {"type": "string", "enum": ["1"],
                                  "description":
                                      "only favorited prompts"})]])},
        "/prompt-favs": {
            "get": op("List favorited prompts"),
            "post": op("Favorite a prompt {prompt} (idempotent add, "
                       "not a toggle)", "write"),
            "delete": op("Unfavorite a prompt: JSON body {prompt} "
                         "or ?prompt= query", "write")},
        "/shares": {
            "get": op("List share links (id/type/target/expiry; "
                      "url is null - tokens are hash-only and shown "
                      "once at creation)"),
            "post": op("Create share link {image_id XOR package_id XOR "
                       "image_ids[<=100] (collection), days: 1|7|30, "
                       "allow_download}; returns the public url once",
                       "write")},
        "/shares/{id}": {"delete": op("Revoke a share link",
                                      "write")},
        "/images/changes": {"get": dict(
            op("Incremental feed: images with uploaded_at >= since "
               "(max 100, newest first); since=0 uses total like the "
               "web live-refresh poll"),
            parameters=[
                {"name": "since", "in": "query",
                 "schema": {"type": "integer", "minimum": 0,
                            "default": 0}},
                {"name": "total", "in": "query",
                 "description": "Known total, only with since=0",
                 "schema": {"type": "integer", "minimum": 0,
                            "default": 0}}])},
        "/favorite-groups": {
            "get": op("Favorite groups/collections with counts "
                      "(+ total_favorites, ungrouped)"),
            "post": op("Create favorite group {name} (trimmed, "
                       "1-40 chars, unique case-insensitive; "
                       "duplicate -> 409)", "write")},
        "/favorite-groups/{id}": {
            "patch": op("Rename favorite group {name} and/or "
                        "reorder {order}", "write"),
            "delete": op("Delete favorite group only: images are "
                         "kept and stay favorited", "write")},
        "/favorite-groups/{id}/images": {
            "post": op("Batch add images {image_ids} (auto-"
                       "favorites them; missing ids reported in "
                       "'missing')", "write"),
            "delete": op("Batch remove images {image_ids} from "
                         "the group (stay favorited)", "write")},
        "/groups": {"get": op(
            "Similar-image groups (same rule as the web UI: exact "
            "prompt, or token Jaccard >= 0.88 with shared tag / "
            "<=2 days apart) + single ids")},
        "/storage": {"get": op(
            "Storage breakdown (images/thumbs/previews/packages/"
            "trash bytes, quota, percent, last backup report)")},
        "/sources/status": {"get": op(
            "ComfyUI source instances and pull status (no tokens)")},
        "/backup/status": {"get": op(
            "Last backup job report {at, ok, files, bytes, error} "
            "or backup=null when none reported yet")},
        "/quark/status": {"get": op(
            "Quark/OpenList backup status: configured, default/last "
            "destination, last sync result; no credentials, no "
            "base_url/username")},
        "/quark/list": {"post": op(
            "Browse remote folders {path} (read-only despite POST: "
            "never creates anything; read scope is enough)")},
        "/quark/mkdir": {"post": op(
            "Create one remote folder {path} or {path, name}",
            "write")},
        "/quark/sync": {"post": op(
            "Sync selected images to Quark {image_ids, target_dir?, "
            "date_subfolder?}; plaintext metadata-stripped copies, "
            "explicit call only, remote files never deleted; "
            "202 when started + job_id, poll /sync/jobs/{id} "
            "(or /quark/sync/status)", "write")},
        "/sync/jobs": {"get": op(
            "Sync progress jobs (Quark + GitHub), newest first: "
            "status/progress percent, sync{total,uploaded,skipped,"
            "failed,current,bytes_done,bytes_total,speed_bps,"
            "eta_seconds,results[]}; read-only, no credentials")},
        "/sync/jobs/{id}": {"get": op(
            "One sync job's progress (poll until done/failed/"
            "cancelled)")},
        "/packages/{id}/sync-quark": {"post": op(
            "Sync a publish package's originals (metadata-stripped "
            "plaintext) to Quark via OpenList {target_dir?, "
            "date_subfolder?}; manual only, already-synced files "
            "skipped; 202 + job_id, poll /sync/jobs/{id}", "write")},
        "/jobs": {
            "get": op("Background jobs (replicate/variant/edit/tag/"
                      "semantic/quark_sync/github_sync), newest "
                      "first; ?type=&status="),
            "post": op("Submit replicate/variant job {type, "
                       "source_image_id, count 1-8, source_id?, "
                       "tweaks?{prompt,loras,steps,cfg,width,height,"
                       "seed}}; 202 + job, poll /jobs/{id}", "write")},
        "/jobs/{id}": {"get": op("One job: status/progress/label/"
                                 "error/result_image_ids")},
        "/jobs/{id}/cancel": {"post": op(
            "Cancel queued/running job (ComfyUI queue delete / "
            "interrupt)", "write")},
        "/jobs/{id}/retry": {"post": op(
            "Retry a failed/cancelled job as a new job (409 "
            "otherwise)", "write")},
        "/images/{id}/replicate": {"post": op(
            "Replicate this image's workflow (same seed unless "
            "tweaks.seed); body like POST /jobs minus type/"
            "source_image_id", "write")},
        "/images/{id}/variant": {"post": op(
            "Variant of this image (new seed per image, count "
            "1-8)", "write")},
        "/images/{id}/ai-tag": {"post": op(
            "AI-tag one image with the configured vision model: "
            "tags merged (user tags kept), note filled only if "
            "empty else returned as ai_note_suggestion; image "
            "thumbnail is sent to the configured provider only; "
            "422 when no provider is configured", "write")},
        "/ai-tag/batch": {"post": op(
            "Batch AI-tag {ids} (max 50 per call, concurrency 2); "
            "202 + job_id, poll /ai-tag/batch/{job_id}", "write")},
        "/ai-tag/batch/{job_id}": {"get": op(
            "AI-tag batch job progress/result")},
        "/semantic/search": {"post": op(
            "Semantic search {query, limit?} or similar images "
            "{image_id, limit?}; read scope is enough; results "
            "ranked with similarity score; 422 when disabled or "
            "no embedding model configured")},
        "/semantic/status": {"get": op(
            "Semantic search status: enabled/configured/indexed/"
            "total + rebuild job progress (no secrets)")},
        "/semantic/rebuild": {"post": op(
            "Rebuild the embedding index for all images; 202 + "
            "job_id, poll /semantic/status", "write")},
        "/quark/sync/status": {"get": op(
            "Quark sync progress: syncing/last_run_at/last_result/"
            "last_error (also included in /quark/status)")},
        "/edit": {"post": op(
            "Submit an AI edit job {tool: upscale|outpaint|bgremove|"
            "inpaint, source_image_id, source_id?, params} against a "
            "configured ComfyUI source; preflight (object_info nodes/"
            "models) runs first: missing -> 422 with missing list and "
            "no job created, ComfyUI offline -> 502; 202 {job}",
            "write")},
        "/edit/tools": {"get": op(
            "AI edit tools + configured ComfyUI sources (id/name/"
            "enabled/status, no urls)")},
        "/edit/preflight": {"get": op(
            "Preflight one tool against a ComfyUI source "
            "(?tool=&source_id=&bg_mode=): {ok, missing:{nodes,"
            "models}, required_*}")},
    }
    return {"openapi": "3.0.3",
            "info": {"title": "sorrel Gallery API", "version": "1.0.0",
                     "description": "ComfyUI image gallery REST API. "
                     "Full docs: GET /api/v1/docs"},
            "servers": [{"url": "/api/v1"}],
            "paths": paths,
            "components": {"securitySchemes": {"bearerAuth": {
                "type": "http", "scheme": "bearer",
                "description": "API key from Settings -> API 接口; "
                               "X-API-Key header also accepted"}}}}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send_response(self, code, message=None):
        # Single choke point for security headers on every response
        # (page, API, images, share pages, downloads).
        super().send_response(code, message)
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy",
                         getattr(self, "_referrer_policy", "same-origin"))
        self.send_header("Permissions-Policy",
                         "camera=(), microphone=(), geolocation=(), "
                         "payment=(), usb=()")
        pending = getattr(self, "_pending_cookie", None)
        if pending:
            self._pending_cookie = None
            self.send_header("Set-Cookie", pending)
    def send_json(self, obj, code=200, extra=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Gallery-Build", BUILD)
        if getattr(self, "_cors", False):
            self.send_header("Access-Control-Allow-Origin", "*")
            for k, v in getattr(self, "_rate_headers", {}).items():
                self.send_header(k, v)
        for k, v in (extra or {}).items():
            for one in (v if isinstance(v, list) else [v]):
                self.send_header(k, one)
        self.end_headers(); self.wfile.write(body)
    def session_token(self):
        c = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        return c["gallery_session"].value if "gallery_session" in c else ""
    def authed(self):
        tok = self.session_token()
        rec, renewed = session_lookup(tok)
        if not rec: return False
        self._session_rec = rec
        if renewed:
            # sliding renewal: push the cookie's Max-Age out too, on
            # whichever entry point (root domain or /gallery/) this
            # request came through
            self._pending_cookie = self.session_cookie(tok)
        return True
    def client_ip(self):
        """Source IP for login rate limiting.

        Trust boundary: the app binds 127.0.0.1 only, so the direct
        peer is always the local nginx; the real client is conveyed by
        proxy headers. Cloudflare (when proxied) sets CF-Connecting-IP,
        the reverse proxy / nginx append X-Forwarded-For (nginx config in
        deploy/ sets X-Forwarded-For/X-Real-IP explicitly). A client
        hitting the origin port directly could spoof these headers to
        rotate the rate-limit key, so failures also carry a progressive
        delay and PBKDF2 cost; the lock is a brake, not the only wall.
        """
        candidates = [self.headers.get("CF-Connecting-IP", ""),
                      (self.headers.get("X-Forwarded-For", "")
                       .split(",")[0].strip()),
                      self.headers.get("X-Real-IP", "")]
        for cand in candidates:
            try:
                return str(ipaddress.ip_address(cand.strip()))
            except ValueError:
                continue
        return self.client_address[0]
    def csrf_ok(self):
        """Same-origin check for state-changing requests (defense in
        depth on top of SameSite=Lax). Browsers always send Origin on
        POST/PATCH/DELETE; the puller/backup authenticate with the
        X-Upload-Token custom header instead, which a cross-site form
        cannot set, so those pass through to their own auth check."""
        if self.headers.get("X-Upload-Token"):
            return True
        origin = self.headers.get("Origin", "")
        referer = self.headers.get("Referer", "")
        src = origin or referer
        if not src:
            return False
        host = (urllib.parse.urlparse(src).hostname or "").lower()
        if not host:
            return False
        own = {(self.headers.get("Host", "") or "").split(":")[0].lower(),
               (self.headers.get("X-Forwarded-Host", "")
                or "").split(":")[0].lower()}
        return host in ALLOWED_HOSTS or host in own
    def request_is_https(self):
        if self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https":
            return True
        for h in ("Origin", "Referer"):
            if (self.headers.get(h, "") or "").startswith("https://"):
                return True
        return False
    def cookie_path(self, base_hint=""):
        """Session cookie Path for the entry point in use. The gallery is
        reachable both under a /gallery/ path prefix (nginx strips
        the prefix) and at the domain root, so the path
        cannot be hard-coded. The frontend sends its base path; fall back
        to the Referer directory, then Host. Only whitelisted values."""
        if base_hint in ("/", "/gallery/"): return base_hint
        ref = urllib.parse.urlparse(self.headers.get("Referer", "")).path
        if ref.startswith("/gallery/") or ref == "/gallery": return "/gallery/"
        if ref: return "/"
        host = (self.headers.get("Host", "") or "").split(":")[0].lower()
        return "/gallery/" if host.startswith("status.") else "/"
    def session_cookie(self, tok, base_hint=""):
        secure = "; Secure" if self.request_is_https() else ""
        return (f"gallery_session={tok}; Path={self.cookie_path(base_hint)}; "
                f"HttpOnly; SameSite=Lax; Max-Age=2592000{secure}")
    def token_ok(self, supplied=""):
        tok = self.headers.get("X-Upload-Token", "") or supplied
        return bool(tok) and hmac.compare_digest(hash_secret(CFG.get("salt", ""), tok), CFG.get("token_hash", ""))
    def api_key_record(self):
        auth = self.headers.get("Authorization", "")
        plain = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        plain = plain or self.headers.get("X-API-Key", "").strip()
        return find_api_key(plain) if plain else None
    def read_auth_ok(self):
        """Web session or any API key (read scope is enough)."""
        return self.authed() or self.api_key_record() is not None
    def write_auth_ok(self):
        """Web session (CSRF checked by caller) or write API key."""
        if self.authed(): return True
        key = self.api_key_record()
        return bool(key and key.get("scope") == "write")
    def read_body(self):
        n = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(n) if n else b""
    def find_item(self, iid):
        return next((i for i in load_json(INDEX, []) if i["id"] == iid), None)
    def serve_file(self, fp, ctype, download_name=None, cache_control=None,
                   extra_headers=None):
        size = os.path.getsize(fp)
        etag = '"%x-%x"' % (size, int(os.path.getmtime(fp)))
        if (not download_name and not cache_control
                and self.headers.get("If-None-Match") == etag):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "private, max-age=86400")
            self.end_headers(); return
        # single-range support: package ZIPs run to hundreds of MB and
        # a dropped mobile/edge connection must resume, not restart
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)$",
                     self.headers.get("Range", "").strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                if m.group(2): end = min(int(m.group(2)), size - 1)
            else:
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers(); return
        partial = (start, end) != (0, size - 1)
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        if getattr(self, "_cors", False):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range",
                             "bytes %d-%d/%d" % (start, end, size))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache_control or "private, max-age=86400")
        for k, v in (extra_headers or {}).items(): self.send_header(k, v)
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.end_headers()
        remaining = end - start + 1
        with open(fp, "rb") as f:
            f.seek(start)
            while remaining > 0:
                chunk = f.read(min(262144, remaining))
                if not chunk: break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def serve_bytes(self, data, ctype, download_name=None,
                    extra_headers=None):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if getattr(self, "_cors", False):
            self.send_header("Access-Control-Allow-Origin", "*")
            for k, v in getattr(self, "_rate_headers", {}).items():
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if download_name:
            self.send_header(
                "Content-Disposition",
                "attachment; filename*=UTF-8''" +
                urllib.parse.quote(download_name))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers(); self.wfile.write(data)

    def resolve_package(self, pkg_id):
        pkg = next((p for p in load_json(PKG_INDEX, [])
                    if p["id"] == pkg_id), None)
        if not pkg: return None, [], 0
        all_items = {i["id"]: i for i in load_json(INDEX, [])
                     if not i.get("deleted_at")}
        items = [all_items[i] for i in pkg["image_ids"] if i in all_items]
        return pkg, items, len(pkg["image_ids"]) - len(items)

    def serve_package_download(self, pkg, items, fname,
                               cache_control="no-store", kind="all"):
        """Stream the package ZIP, building it in the background if
        needed. Headers go out immediately and bytes follow the cache
        file as the build appends, so no proxy read timeout can kill
        a slow build; a ready cache is served as a plain file."""
        st = package_build_state(pkg, items, start=True, kind=kind)
        if st["state"] == "ready":
            return self.serve_file(st["_path"], "application/zip", fname,
                                   cache_control=cache_control)
        if st["state"] == "error":
            return self.send_json({"error": st["error"] or "打包失败"}, 422)
        tmp = st["_path"] + ".tmp"
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition",
                         'attachment; filename="%s"' % fname)
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        pos = 0
        while True:
            st = package_build_state(pkg, items, kind=kind)
            src = st["_path"] if st["state"] == "ready" else tmp
            try:
                with open(src, "rb") as f:
                    f.seek(pos)
                    chunk = f.read(262144)
            except OSError:
                chunk = b""
            if chunk:
                pos += len(chunk)
                self.wfile.write(chunk)
                continue
            if st["state"] in ("ready", "error"):
                return
            time.sleep(0.25)

    def send_share_html(self, html, code=200):
        body = html.encode()
        self._referrer_policy = "no-referrer"
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex")
        self.end_headers(); self.wfile.write(body)

    def serve_package_share(self, token, share, kind, index=None):
        pkg, items, gone = self.resolve_package(share.get("package_id"))
        if not pkg or not items:
            return self.send_share_html(share_gone_html(), 410)
        self._referrer_policy = "no-referrer"
        noindex = {"X-Robots-Tag": "noindex"}
        if kind is None:
            return self.send_share_html(package_share_page_html(
                token, pkg, items, bool(share.get("allow_download"))))
        if kind == "preview":
            try: n = int(index)
            except (TypeError, ValueError): n = -1
            if n < 0 or n >= len(items):
                return self.send_share_html(share_gone_html(), 410)
            item = items[n]
            fp = item_path(item)
            pv = preview_file(item["id"]) or \
                (make_preview(fp, item["id"]) if os.path.isfile(fp) else None)
            if pv:
                return self.serve_file(
                    pv, "image/webp" if pv.endswith(".webp") else "image/jpeg",
                    cache_control="no-store", extra_headers=noindex)
            if os.path.isfile(thumb_path(item["id"])):
                return self.serve_file(thumb_path(item["id"]), "image/jpeg",
                                       cache_control="no-store",
                                       extra_headers=noindex)
            return self.send_share_html(share_gone_html(), 410)
        # kind == "download"
        if not share.get("allow_download"):
            return self.send_share_html(share_gone_html(), 403)
        if gone:
            return self.send_share_html(share_gone_html(), 410)
        fname = "douyin_%s.zip" % time.strftime(
            "%Y%m%d_%H%M", time.localtime(pkg["created_at"]))
        return self.serve_package_download(pkg, items, fname)

    def serve_collection_share(self, token, share, kind, index=None,
                               clean=False):
        ids = share.get("image_ids") or []
        items = []
        for iid in ids:
            it = self.find_item(iid)
            if it and not it.get("deleted_at"):
                items.append(it)
        if not items:
            return self.send_share_html(share_gone_html(), 410)
        self._referrer_policy = "no-referrer"
        noindex = {"X-Robots-Tag": "noindex"}
        if kind is None:
            return self.send_share_html(collection_share_page_html(
                token, items, bool(share.get("allow_download"))))
        try: n = int(index)
        except (TypeError, ValueError): n = -1
        if n < 0 or n >= len(items):
            return self.send_share_html(share_gone_html(), 410)
        item = items[n]
        if kind == "preview":
            fp = item_path(item)
            pv = preview_file(item["id"]) or \
                (make_preview(fp, item["id"]) if os.path.isfile(fp) else None)
            if pv:
                return self.serve_file(
                    pv, "image/webp" if pv.endswith(".webp") else "image/jpeg",
                    cache_control="no-store", extra_headers=noindex)
            if os.path.isfile(thumb_path(item["id"])):
                return self.serve_file(thumb_path(item["id"]), "image/jpeg",
                                       cache_control="no-store",
                                       extra_headers=noindex)
            return self.send_share_html(share_gone_html(), 410)
        if not share.get("allow_download"):
            return self.send_share_html(share_gone_html(), 403)
        try: fp = ensure_original_path(item)
        except Exception: fp = None
        if not fp:
            return self.send_share_html(share_gone_html(), 410)
        ext = os.path.splitext(fp)[1].lower() or ".png"
        if clean:
            with open(fp, "rb") as f: data = f.read()
            return self.serve_bytes(
                strip_export_metadata(data),
                CTYPE.get(ext, "application/octet-stream"),
                download_name="shared-image-%d_clean%s" % (n + 1, ext),
                extra_headers=noindex)
        return self.serve_file(
            fp, CTYPE.get(ext, "application/octet-stream"),
            download_name="shared-image-%d%s" % (n + 1, ext),
            cache_control="no-store", extra_headers=noindex)


    def serve_share(self, token, kind, index=None, clean=False):
        """Public (no login) share page / preview / download. Every
        failure except download-not-allowed returns the same generic
        gone page so links cannot be probed for existence."""
        share = find_share(token)
        if not share or share["expires_at"] <= time.time():
            return self.send_share_html(share_gone_html(), 410)
        if share.get("kind") == "package":
            return self.serve_package_share(token, share, kind, index)
        if share.get("kind") == "collection":
            return self.serve_collection_share(token, share, kind, index,
                                               clean)
        item = self.find_item(share["image_id"])
        if not item or item.get("deleted_at"):
            return self.send_share_html(share_gone_html(), 410)
        fp = item_path(item)
        if not os.path.isfile(fp) and not (item.get("lfs") or {}).get("oid"):
            return self.send_share_html(share_gone_html(), 410)
        self._referrer_policy = "no-referrer"
        noindex = {"X-Robots-Tag": "noindex"}
        if kind is None:
            return self.send_share_html(
                share_page_html(token, bool(share.get("allow_download"))))
        if kind == "preview":
            # 1600px preview only; never fall back to the original
            # (it carries full resolution + generation metadata).
            pv = preview_file(item["id"]) or (make_preview(fp, item["id"]) if os.path.isfile(fp) else None)
            if pv:
                return self.serve_file(
                    pv, "image/webp" if pv.endswith(".webp") else "image/jpeg",
                    cache_control="no-store", extra_headers=noindex)
            if os.path.isfile(thumb_path(item["id"])):
                return self.serve_file(thumb_path(item["id"]), "image/jpeg",
                                       cache_control="no-store",
                                       extra_headers=noindex)
            return self.send_share_html(share_gone_html(), 410)
        # kind == "download"
        if not share.get("allow_download"):
            return self.send_share_html(share_gone_html(), 403)
        try: fp = ensure_original_path(item)
        except Exception: fp = None
        if not fp:
            return self.send_share_html(share_gone_html(), 410)
        ext = os.path.splitext(fp)[1].lower() or ".png"
        if clean:
            with open(fp, "rb") as f: data = f.read()
            return self.serve_bytes(
                strip_export_metadata(data),
                CTYPE.get(ext, "application/octet-stream"),
                download_name="shared-image_clean" + ext,
                extra_headers=noindex)
        return self.serve_file(
            fp, CTYPE.get(ext, "application/octet-stream"),
            download_name="shared-image" + ext,
            cache_control="no-store", extra_headers=noindex)

    # ---- public API v1 ----
    def api_error(self, code, message, status, extra=None):
        return self.send_json({"error": {"code": code, "message": message}},
                              status, extra=extra)

    def api_base_url(self):
        host = (self.headers.get("X-Forwarded-Host")
                or self.headers.get("Host") or "127.0.0.1:8090")
        host = host.split(",")[0].strip()
        proto = self.headers.get("X-Forwarded-Proto") or (
            "https" if self.request_is_https() else "http")
        prefix = "/gallery" if host.startswith("status.") else ""
        return "%s://%s%s" % (proto, host, prefix)

    def api_image(self, item):
        gen = item.get("gen") or {}
        base = self.api_base_url()
        return {
            "id": item["id"], "filename": item.get("original_name", ""),
            "kind": "video" if is_video_item(item) else "image",
            "platform": platform_of(item),
            "duration": item.get("duration"),
            "category": item.get("category", ""),
            "tags": item.get("tags", []),
            "width": item.get("width"), "height": item.get("height"),
            "size": item.get("size"),
            "prompt": item.get("prompt", ""),
            "model": gen.get("model", ""), "loras": gen.get("loras", []),
            "lora_details": gen.get("lora_details", []),
            "seed": gen.get("seed"), "steps": gen.get("steps"),
            "cfg": gen.get("cfg"), "sampler": gen.get("sampler", ""),
            "favorite": bool(item.get("favorite")),
            "group_ids": group_ids_of(item),
            "rating": rating_of(item),
            "rejected": bool(item.get("rejected")),
            "parent_id": item.get("parent_id"),
            "edit_of": item.get("edit_of"),
            "edit_tool": item.get("edit_tool"),
            "evaluation": item.get("evaluation", "") if isinstance(
                item.get("evaluation", ""), str) else "",
            "note": item.get("note", "") if isinstance(
                item.get("note", ""), str) else "",
            "quark_sync": (annotate_sync_state([item])[0]["quark_sync"]),
            "github_sync": bool((item.get("lfs") or {}).get("oid")),
            "ai_tagged_at": item.get("ai_tagged_at"),
            "ai_note_suggestion": item.get("ai_note_suggestion"),
            "date": item.get("date", ""),
            "parent_id": item.get("parent_id"),
            "variant_of": item.get("variant_of"),
            "created_at": item.get("uploaded_at"),
            "urls": {
                "thumb": "%s/api/v1/images/%s/file?variant=thumb"
                         % (base, item["id"]),
                "preview": "%s/api/v1/images/%s/file?variant=preview"
                           % (base, item["id"]),
                "original": "%s/api/v1/images/%s/file?variant=original"
                            % (base, item["id"]),
                "original_clean":
                    "%s/api/v1/images/%s/file?variant=original"
                    "&metadata=strip" % (base, item["id"])}}

    def api_package(self, pkg):
        items_by_id = {i["id"]: i for i in load_json(INDEX, [])
                       if not i.get("deleted_at")}
        image_ids = pkg.get("image_ids", [])
        return {"id": pkg["id"], "created_at": pkg.get("created_at"),
                "status": pkg.get("status", "pending"),
                "published_at": pkg.get("published_at"),
                "image_ids": image_ids,
                "image_count": len(image_ids),
                "missing": sum(1 for i in image_ids
                               if i not in items_by_id),
                "split_count": package_split_count(pkg, items_by_id),
                "title": pkg.get("title", ""), "body": pkg.get("body", ""),
                "hashtags": pkg.get("hashtags", []),
                "source": pkg.get("source", ""),
                "scheduled_date": pkg.get("scheduled_date", ""),
                "download_url": "%s/api/v1/packages/%s/download"
                                % (self.api_base_url(), pkg["id"]),
                "downloads": {
                    k: "%s/api/v1/packages/%s/download?kind=%s"
                       % (self.api_base_url(), pkg["id"], k)
                    for k in PKG_KINDS},
                "files": [dict(f, direct_url=(
                    "%s/api/v1/packages/%s/files/%s/direct"
                    % (self.api_base_url(), pkg["id"], f["image_id"])
                    if f["source"] == "github" else None))
                    for f in package_direct_files(
                        pkg, [items_by_id[i] for i in image_ids
                              if i in items_by_id])]}

    def api_share(self, share, token=None):
        """Share as exposed to API-key holders. The plaintext token is
        never stored (hash only, same as the web UI), so `url` is only
        present in the creation response; list entries carry url=null
        and are managed/revoked by `id`."""
        out = share_public(share)
        out["type"] = out["kind"]
        out["url"] = ("%s/s/%s" % (self.api_base_url(), token)
                      if token else None)
        return out

    def do_OPTIONS(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/v1"):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods",
                             "GET, POST, PATCH, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             "Authorization, X-API-Key, Content-Type")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("Content-Length", "0")
            self.end_headers(); return
        self.send_json({"error": "not found"}, 404)

    def handle_api_v1(self, method):
        """Returns True if the request was an /api/v1 request."""
        u = urllib.parse.urlparse(self.path)
        path = u.path
        if not (path == "/api/v1" or path.startswith("/api/v1/")):
            return False
        self._cors = True
        sub = path[len("/api/v1"):] or "/"
        q = urllib.parse.parse_qs(u.query)
        def q1(name, default=""):
            v = q.get(name, [default])
            return v[0] if v else default
        # public endpoints
        if sub == "/health" and method == "GET":
            self.send_json({"ok": True, "service": "sorrel-gallery",
                            "version": "v1", "time": int(time.time())})
            return True
        if sub == "/openapi.json" and method == "GET":
            self.send_json(openapi_spec()); return True
        if sub == "/docs" and method == "GET":
            fp = os.path.join(BASE, "API.md")
            if os.path.isfile(fp):
                with open(fp, "rb") as f: body = f.read()
                self.send_response(200)
                self.send_header("Content-Type",
                                 "text/markdown; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers(); self.wfile.write(body)
            else:
                self.api_error("not_found", "docs not deployed", 404)
            return True
        # auth
        auth = self.headers.get("Authorization", "")
        plain = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        plain = plain or self.headers.get("X-API-Key", "").strip()
        key = find_api_key(plain)
        if not key:
            self.api_error("unauthorized",
                           "missing or invalid API key", 401,
                           extra={"WWW-Authenticate": "Bearer"})
            return True
        allowed, remaining, retry = api_rate_check(key["id"])
        self._rate_headers = {
            "X-RateLimit-Limit": str(API_RATE_LIMIT),
            "X-RateLimit-Remaining": str(remaining)}
        if not allowed:
            self.api_error("rate_limited", "too many requests", 429,
                           extra={"Retry-After": str(retry)})
            return True
        touch_api_key(key["id"])
        # POST /quark/list is a read-only browse (path in the body,
        # zero remote writes), so a read key may use it; every other
        # non-GET still needs write scope.
        read_only_post = (method == "POST" and sub in
                          ("/quark/list", "/semantic/search"))
        if method != "GET" and not read_only_post \
                and key.get("scope") != "write":
            self.api_error("forbidden",
                           "this API key is read-only", 403)
            return True
        try:
            self.route_api_v1(method, sub, q1)
        except BrokenPipeError:
            pass
        except Exception as e:
            try:
                self.api_error("internal_error", str(e)[:200], 500)
            except Exception:
                pass
        return True

    def route_api_v1(self, method, sub, q1):
        items_all = lambda: [i for i in load_json(INDEX, [])
                             if not i.get("deleted_at")]
        if sub == "/images" and method == "GET":
            try:
                page = max(1, int(q1("page", "1")))
                page_size = min(200, max(1, int(q1("page_size", "50"))))
            except ValueError:
                return self.api_error("bad_request",
                                      "page/page_size must be integers", 400)
            items = items_all()
            needle = q1("q").strip().lower()
            if needle:
                items = [i for i in items if needle in (
                    (i.get("prompt") or "") + " " +
                    (i.get("original_name") or "") + " " +
                    " ".join(i.get("tags") or []) + " " +
                    (i.get("evaluation") or "") + " " +
                    (i.get("note") or "") + " " +
                    ((i.get("gen") or {}).get("model") or "")).lower()]
            if q1("category"):
                items = [i for i in items
                         if i.get("category") == q1("category")]
            for _f in ("has_evaluation", "has_note"):
                if q1(_f):
                    if q1(_f) not in ("1", "true", "yes", "0", "false", "no"):
                        return self.api_error(
                            "bad_request", _f + " must be 1 or 0", 400)
                    _key = "evaluation" if _f == "has_evaluation" else "note"
                    _want = q1(_f) in ("1", "true", "yes")
                    items = [i for i in items
                             if bool(str(i.get(_key) or "").strip()) == _want]
            if q1("rejected"):
                if q1("rejected") not in ("1", "true", "yes", "0", "false", "no"):
                    return self.api_error(
                        "bad_request", "rejected must be 1 or 0", 400)
                _want = q1("rejected") in ("1", "true", "yes")
                items = [i for i in items
                         if bool(i.get("rejected")) == _want]
            if q1("favorite"):
                if q1("favorite") not in ("1", "true", "yes"):
                    return self.api_error(
                        "bad_request", "favorite must be 1", 400)
                items = [i for i in items if i.get("favorite")]
            if q1("group_id"):
                gid = q1("group_id")
                if gid == "none":
                    known = {g["id"] for g in load_favorite_groups()}
                    items = [i for i in items if i.get("favorite")
                             and not [g for g in group_ids_of(i)
                                      if g in known]]
                elif gid not in {g["id"]
                                 for g in load_favorite_groups()}:
                    return self.api_error(
                        "not_found", "favorite group not found", 404)
                else:
                    items = [i for i in items
                             if gid in group_ids_of(i)]
            def rating_param(name):
                try:
                    v = int(q1(name))
                    if not 0 <= v <= 5: raise ValueError
                    return v
                except ValueError:
                    return None
            min_rating = rating = None
            if q1("min_rating"):
                min_rating = rating_param("min_rating")
                if min_rating is None:
                    return self.api_error(
                        "bad_request", "min_rating must be 0-5", 400)
                items = [i for i in items if rating_of(i) >= min_rating]
            if q1("rating"):
                rating = rating_param("rating")
                if rating is None:
                    return self.api_error(
                        "bad_request", "rating must be 0-5", 400)
                items = [i for i in items if rating_of(i) == rating]
            if q1("unrated"):
                if q1("unrated") not in ("1", "true", "yes"):
                    return self.api_error(
                        "bad_request", "unrated must be 1", 400)
                if (rating or 0) > 0 or (min_rating or 0) > 0:
                    return self.api_error(
                        "bad_request",
                        "unrated=1 conflicts with rating/min_rating > 0",
                        400)
                items = [i for i in items if rating_of(i) == 0]
            if q1("model"):
                items = [i for i in items
                         if ((i.get("gen") or {}).get("model") or "")
                         == q1("model")]
            if q1("lora"):
                items = [i for i in items
                         if q1("lora") in
                         ((i.get("gen") or {}).get("loras") or [])]
            if q1("tag"):
                items = [i for i in items
                         if q1("tag") in (i.get("tags") or [])]
            if q1("orientation"):
                if q1("orientation") not in ("landscape", "portrait",
                                              "square"):
                    return self.api_error(
                        "bad_request",
                        "orientation must be "
                        "landscape|portrait|square", 400)
                items = [i for i in items
                         if orientation_of(i) == q1("orientation")]
            if q1("min_long_edge"):
                try:
                    mle = int(q1("min_long_edge"))
                    if not 1 <= mle <= 100000: raise ValueError
                except ValueError:
                    return self.api_error(
                        "bad_request",
                        "min_long_edge must be a positive integer", 400)
                items = [i for i in items
                         if max(i.get("width") or 0,
                                i.get("height") or 0) >= mle]
            for name in ("date_from", "date_to"):
                if q1(name):
                    try:
                        time.strptime(q1(name), "%Y-%m-%d")
                        if len(q1(name)) != 10: raise ValueError
                    except ValueError:
                        return self.api_error(
                            "bad_request",
                            "%s must be YYYY-MM-DD" % name, 400)
            if q1("date_from"):
                items = [i for i in items
                         if (i.get("date") or "") >= q1("date_from")]
            if q1("date_to"):
                items = [i for i in items
                         if (i.get("date") or "") <= q1("date_to")]
            plat = q1("platform", "")
            if plat:
                if plat.strip().lower() not in PLATFORM_ALIASES:
                    return self.api_error(
                        "bad_request",
                        "platform must be one of: "
                        + ", ".join(sorted(PLATFORMS)), 400)
                want = normalize_platform(plat)
                items = [i for i in items if platform_of(i) == want]
            sort = q1("sort", "newest")
            if sort not in ("newest", "oldest", "size_desc",
                            "size_asc", "rating_desc"):
                return self.api_error(
                    "bad_request",
                    "sort must be newest|oldest|size_desc|size_asc|"
                    "rating_desc", 400)
            if sort == "oldest":
                items.sort(key=lambda i: i.get("uploaded_at", 0))
            elif sort == "size_desc":
                items.sort(key=lambda i: i.get("size", 0), reverse=True)
            elif sort == "size_asc":
                items.sort(key=lambda i: i.get("size", 0))
            elif sort == "rating_desc":
                items.sort(key=lambda i: (rating_of(i),
                                          i.get("uploaded_at", 0)),
                           reverse=True)
            else:
                items.sort(key=lambda i: i.get("uploaded_at", 0),
                           reverse=True)
            total = len(items)
            chunk = items[(page - 1) * page_size: page * page_size]
            return self.send_json({
                "items": [self.api_image(i) for i in chunk],
                "page": page, "page_size": page_size, "total": total,
                "total_pages": (total + page_size - 1) // page_size})
        if sub == "/images" and method == "POST":
            body = self.read_body()
            fields, files = parse_multipart(
                body, self.headers.get("Content-Type", ""))
            if "file" not in files:
                return self.api_error("bad_request",
                                      "multipart field 'file' required", 400)
            orig, data = files["file"]
            if not data:
                return self.api_error("bad_request", "empty file", 400)
            item, dup, restored = ingest_image(orig, data, fields)
            return self.send_json(
                {"item": self.api_image(item), "duplicate": dup,
                 "restored_from_trash": restored},
                200 if dup else 201)
        m = re.match(r"^/images/([0-9a-f]+)$", sub)
        if m and method == "GET":
            item = self.find_item(m.group(1))
            if not item or item.get("deleted_at"):
                return self.api_error("not_found", "image not found", 404)
            return self.send_json({"item": self.api_image(item)})
        if m and method == "PATCH":
            try: patch = json.loads(self.read_body() or b"{}")
            except Exception: patch = None
            if not isinstance(patch, dict):
                return self.api_error("bad_request", "invalid JSON", 400)
            clean, err = validate_image_patch(patch)
            if err:
                return self.api_error("bad_request", err, 400)
            with INDEX_LOCK:
                items = load_json(INDEX, [])
                item = next((i for i in items if i["id"] == m.group(1)
                             and not i.get("deleted_at")), None)
                if not item:
                    return self.api_error("not_found",
                                          "image not found", 404)
                apply_image_patch(item, clean)
                save_index(items)
            return self.send_json({"item": self.api_image(item)})
        if m and method == "DELETE":
            with INDEX_LOCK:
                items = load_json(INDEX, [])
                item = next((i for i in items if i["id"] == m.group(1)
                             and not i.get("deleted_at")), None)
                if not item:
                    return self.api_error("not_found",
                                          "image not found", 404)
                trash_item(item); save_index(items)
            return self.send_json({"ok": True, "trashed": True,
                                   "id": m.group(1)})
        # ---- batch (write scope enforced by handle_api_v1) ----
        if sub in ("/images/batch-delete", "/images/batch-patch",
                   "/images/batch-zip") and method == "POST":
            try: body = json.loads(self.read_body() or b"{}")
            except Exception: body = None
            if not isinstance(body, dict):
                return self.api_error("bad_request", "invalid JSON", 400)
            extra = {"delete": (),
                     "patch": ("tags", "category", "favorite",
                               "rating", "group_ids", "evaluation", "note", "rejected"),
                     "zip": ("metadata",)}[
                         sub.rsplit("-", 1)[1]]
            ids, err = validate_batch_ids(body, extra)
            if err:
                return self.api_error("bad_request", err, 400)
            if sub == "/images/batch-delete":
                with INDEX_LOCK:
                    items = load_json(INDEX, [])
                    by_id = {i["id"]: i for i in items}
                    removed, missing = [], []
                    for iid in ids:
                        item = by_id.get(iid)
                        if item and trash_item(item):
                            removed.append(iid)
                        else:
                            missing.append(iid)
                    if removed: save_index(items)
                return self.send_json({
                    "ok": True, "trashed": True,
                    "removed": len(removed), "ids": removed,
                    "missing": missing})
            if sub == "/images/batch-patch":
                patch = {k: body[k] for k in extra if k in body}
                if not patch:
                    return self.api_error(
                        "bad_request",
                        "at least one of tags/category/favorite/"
                        "rating/group_ids/evaluation/note/rejected required", 400)
                clean, err = validate_image_patch(patch)
                if err:
                    return self.api_error("bad_request", err, 400)
                with INDEX_LOCK:
                    items = load_json(INDEX, [])
                    by_id = {i["id"]: i for i in items
                             if not i.get("deleted_at")}
                    updated, missing = [], []
                    for iid in ids:
                        item = by_id.get(iid)
                        if item:
                            apply_image_patch(item, clean)
                            updated.append(item)
                        else:
                            missing.append(iid)
                    if updated: save_index(items)
                return self.send_json({
                    "ok": True, "updated": len(updated),
                    "items": [self.api_image(i) for i in updated],
                    "missing": missing})
            # batch-zip: same ZIP construction as the internal
            # /api/batch/zip (stored, de-duplicated names, _clean
            # names + stripped bytes for metadata=strip)
            metadata = body.get("metadata", "keep")
            if metadata not in ("keep", "strip"):
                return self.api_error(
                    "bad_request", "metadata must be keep|strip", 400)
            by_id = {i["id"]: i for i in items_all()}
            found = [by_id[i] for i in ids if i in by_id]
            missing = [i for i in ids if i not in by_id]
            if not found:
                return self.api_error(
                    "bad_request", "none of the images exist", 400)
            buf = io.BytesIO(); used = {}; skipped = list(missing)
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
                for i in found:
                    try: fp = ensure_original_path(i)
                    except Exception: fp = None
                    if not fp or not os.path.isfile(fp):
                        skipped.append(i["id"]); continue
                    name = i["original_name"] or (
                        i["id"] + os.path.splitext(fp)[1])
                    if metadata == "strip":
                        name = clean_download_name(name)
                    if name in used:
                        stem, ext = os.path.splitext(name)
                        used[name] += 1
                        name = "%s_%d%s" % (stem, used[name], ext)
                    else:
                        used[name] = 1
                    if metadata == "strip":
                        with open(fp, "rb") as f:
                            z.writestr(name, strip_export_metadata(
                                f.read()))
                    else:
                        z.write(fp, name)
            if not used:
                return self.api_error(
                    "gone", "no originals available", 422)
            return self.serve_bytes(
                buf.getvalue(), "application/zip",
                download_name=("gallery-clean.zip"
                               if metadata == "strip"
                               else "gallery.zip"),
                extra_headers={"X-Missing-Count": str(len(skipped))})
        # ---- trash ----
        if sub == "/trash" and method == "GET":
            try:
                page = max(1, int(q1("page", "1")))
                page_size = min(200, max(1, int(q1("page_size", "50"))))
            except ValueError:
                return self.api_error(
                    "bad_request",
                    "page/page_size must be integers", 400)
            with INDEX_LOCK:
                cleanup_expired_trash()
                trashed = sorted(
                    (i for i in load_json(INDEX, [])
                     if i.get("deleted_at")),
                    key=lambda i: i["deleted_at"], reverse=True)
            now = time.time()
            def trash_image(i):
                out = self.api_image(i)
                out["deleted_at"] = i["deleted_at"]
                # same days-left rule as the web trash page
                out["days_left"] = max(0, TRASH_KEEP_DAYS - int(
                    (now - i["deleted_at"]) // 86400))
                return out
            total = len(trashed)
            chunk = trashed[(page - 1) * page_size: page * page_size]
            return self.send_json({
                "items": [trash_image(i) for i in chunk],
                "page": page, "page_size": page_size, "total": total,
                "total_pages": (total + page_size - 1) // page_size,
                "keep_days": TRASH_KEEP_DAYS})
        if sub == "/trash/empty" and method == "POST":
            self.read_body()
            with INDEX_LOCK:
                items = load_json(INDEX, [])
                keep, n = [], 0
                for i in items:
                    if i.get("deleted_at"):
                        purge_item(i); n += 1
                    else:
                        keep.append(i)
                if n: save_index(keep)
            return self.send_json({"ok": True, "purged": n})
        m = re.match(r"^/trash/([0-9a-f]+)/restore$", sub)
        if m and method == "POST":
            self.read_body()
            with INDEX_LOCK:
                items = load_json(INDEX, [])
                item = next((i for i in items if i["id"] == m.group(1)
                             and i.get("deleted_at")), None)
                if not item:
                    return self.api_error(
                        "not_found", "image not in trash", 404)
                if not restore_item(item):
                    return self.api_error(
                        "gone", "original file missing, cannot "
                                "restore", 422)
                save_index(items)
            return self.send_json({"ok": True,
                                   "item": self.api_image(item)})
        m = re.match(r"^/trash/([0-9a-f]+)$", sub)
        if m and method == "DELETE":
            with INDEX_LOCK:
                items = load_json(INDEX, [])
                item = next((i for i in items if i["id"] == m.group(1)
                             and i.get("deleted_at")), None)
                if not item:
                    return self.api_error(
                        "not_found", "image not in trash", 404)
                purge_item(item)
                save_index([i for i in items
                            if i["id"] != m.group(1)])
            return self.send_json({"ok": True, "purged": True,
                                   "id": m.group(1)})
        m = re.match(r"^/images/([0-9a-f]+)/file$", sub)
        if m and method == "GET":
            item = self.find_item(m.group(1))
            if not item or item.get("deleted_at"):
                return self.api_error("not_found", "image not found", 404)
            variant = q1("variant", "original")
            if variant not in ("thumb", "preview", "original"):
                return self.api_error(
                    "bad_request",
                    "variant must be thumb|preview|original", 400)
            metadata = q1("metadata", "keep")
            if metadata not in ("keep", "strip"):
                return self.api_error(
                    "bad_request",
                    "metadata must be keep|strip", 400)
            if metadata == "strip" and variant != "original":
                return self.api_error(
                    "bad_request",
                    "metadata=strip only applies to "
                    "variant=original", 400)
            fp = item_path(item)
            if variant == "thumb":
                if not os.path.isfile(fp):
                    try: fp = ensure_original_path(item) or fp
                    except Exception: pass
                if make_thumb(fp, item["id"]):
                    return self.serve_file(thumb_path(item["id"]),
                                           "image/jpeg",
                                           cache_control="no-store")
                return self.api_error("gone", "thumbnail unavailable", 404)
            if variant == "preview":
                if not os.path.isfile(fp) and not preview_file(item["id"]):
                    try: fp = ensure_original_path(item) or fp
                    except Exception: pass
                pv = make_preview(fp, item["id"])
                if pv:
                    return self.serve_file(
                        pv, "image/webp" if pv.endswith(".webp")
                        else "image/jpeg", cache_control="no-store")
                return self.api_error("gone", "preview unavailable", 404)
            try:
                fp = ensure_original_path(item)
            except LfsError as e:
                return self.api_error("upstream_error",
                                      "original fetch failed: %s" % e, 422)
            if not fp or not os.path.isfile(fp):
                return self.api_error("gone", "original unavailable", 404)
            ctype = CTYPE.get(os.path.splitext(fp)[1].lower(),
                              "application/octet-stream")
            if metadata == "strip":
                with open(fp, "rb") as f:
                    data = strip_export_metadata(f.read())
                return self.serve_bytes(
                    data, ctype,
                    download_name=clean_download_name(
                        item.get("original_name") or item["id"]))
            inline = is_video_item(item) and q1("download", "") != "1"
            return self.serve_file(
                fp, ctype,
                download_name=None if inline else item.get("original_name"),
                cache_control="no-store")
        if sub == "/categories" and method == "GET":
            counts = {}
            for i in items_all():
                counts[i.get("category", "")] = \
                    counts.get(i.get("category", ""), 0) + 1
            return self.send_json({"categories": [
                {"name": k, "count": v} for k, v in
                sorted(counts.items(), key=lambda x: -x[1])]})
        if sub == "/stats" and method == "GET":
            items = items_all()
            counts = {}
            for i in items:
                counts[i.get("category", "")] = \
                    counts.get(i.get("category", ""), 0) + 1
            st = storage_info()
            return self.send_json({
                "total_images": len(items),
                "favorites": sum(1 for i in items if i.get("favorite")),
                "rejected": sum(1 for i in items if i.get("rejected")),
                "categories": counts,
                "storage": {"total_bytes": st["total"],
                            "quota_bytes": st["quota"],
                            "percent": st["percent"],
                            "parts": st["parts"]}})
        if sub == "/refresh" and method == "POST":
            self.read_body()
            now = int(time.time())
            with REFRESH_LOCK:
                st = load_refresh(); pub = refresh_public(st)
                if pub["pending"] and not pub["stale"]:
                    return self.send_json({**pub, "deduped": True})
                if pub["cooldown_left"] > 0:
                    return self.send_json({**pub, "cooldown": True})
                st = {"status": "requested", "requested_at": now,
                      "started_at": 0, "finished_at": 0, "added": 0,
                      "sources": []}
                save_refresh(st)
            return self.send_json(refresh_public(st), 202)
        if sub == "/refresh/status" and method == "GET":
            with REFRESH_LOCK: st = load_refresh()
            return self.send_json(refresh_public(st))
        if sub == "/packages" and method == "GET":
            pkgs = sorted(load_json(PKG_INDEX, []),
                          key=lambda p: p["created_at"], reverse=True)
            return self.send_json(
                {"packages": [self.api_package(p) for p in pkgs]})
        if sub == "/packages" and method == "POST":
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            if not isinstance(d, dict):
                return self.api_error("bad_request", "invalid JSON", 400)
            ids = d.get("image_ids") or d.get("ids") or []
            if not isinstance(ids, list) or not ids:
                return self.api_error(
                    "bad_request", "image_ids (non-empty list) required",
                    400)
            with INDEX_LOCK:
                all_items = {i["id"]: i for i in items_all()}
                items = [all_items[i] for i in ids if i in all_items]
            if not items:
                return self.api_error("bad_request",
                                      "none of the images exist", 400)
            source, copy = "template", None
            if d.get("ai"):
                try:
                    copy = ai_copy(items); source = "ai"
                except RuntimeError as e:
                    return self.api_error("ai_failed", str(e), 422)
            if copy is None:
                copy = template_copy(items)
            pkg = {"id": secrets.token_hex(8),
                   "created_at": int(time.time()),
                   "image_ids": [i["id"] for i in items],
                   "status": "pending", "source": source, **copy}
            pkg["missing"] = len(ids) - len(items)
            with INDEX_LOCK:
                pkgs = load_json(PKG_INDEX, [])
                pkgs.append(pkg); save_packages(pkgs)
            return self.send_json({"package": self.api_package(pkg)}, 201)
        m = re.match(r"^/packages/([0-9a-f]+)/download$", sub)
        if m and method == "GET":
            pkg = next((p for p in load_json(PKG_INDEX, [])
                        if p["id"] == m.group(1)), None)
            if not pkg:
                return self.api_error("not_found", "package not found", 404)
            all_items = {i["id"]: i for i in items_all()}
            items = [all_items[i] for i in pkg["image_ids"]
                     if i in all_items]
            gone = len(pkg["image_ids"]) - len(items)
            if gone:
                return self.api_error(
                    "gone", "%d image(s) in package no longer exist" % gone,
                    422)
            kind = q1("kind", "all") or "all"
            if kind not in PKG_KINDS:
                return self.api_error(
                    "bad_request", "kind must be all|original|watermark|split", 400)
            if kind == "split" and not package_split_count(
                    pkg, {i["id"]: i for i in items}):
                return self.api_error(
                    "no_split", "package has no 16:9 split images", 422)
            fname = "douyin_%s_%s.zip" % (
                time.strftime("%Y%m%d_%H%M",
                              time.localtime(pkg["created_at"])), kind)
            return self.serve_package_download(pkg, items, fname, kind=kind)
        m = re.match(r"^/packages/([0-9a-f]+)/files/([0-9a-f]+)/download$", sub)
        if m and method == "GET":
            pkg, items, _gone = self.resolve_package(m.group(1))
            item = next((i for i in items if i["id"] == m.group(2)), None)
            if not pkg or not item:
                return self.api_error("not_found", "package/image not found", 404)
            kind = q1("kind", "original") or "original"
            if kind not in ("original", "watermark", "split"):
                return self.api_error(
                    "bad_request", "kind must be original|watermark|split", 400)
            fname, data, mime = package_single_file(item, kind, q1("side"))
            if fname is None:
                return self.api_error("no_file", data, 422)
            return self.serve_bytes(data, mime, fname)
        m = re.match(r"^/packages/([0-9a-f]+)/files/([0-9a-f]+)/direct$", sub)
        if m and method == "GET":
            pkg, items, _gone = self.resolve_package(m.group(1))
            item = next((i for i in items if i["id"] == m.group(2)), None)
            if not pkg or not item:
                return self.api_error("not_found", "package/image not found", 404)
            # GitHub holds only AES ciphertext; never hand out a raw
            # LFS link (unviewable .enc). Decrypt server-side instead.
            fname, data, mime = package_single_file(item, "original")
            if fname is None:
                return self.api_error("no_file", data, 422)
            return self.serve_bytes(data, mime, fname)
        # ---- prompt library + favorites ----
        if sub == "/prompts" and method == "GET":
            try:
                page = max(1, int(q1("page", "1")))
                page_size = min(200, max(1, int(q1("page_size", "50"))))
            except ValueError:
                return self.api_error(
                    "bad_request",
                    "page/page_size must be integers", 400)
            if q1("favorite") and q1("favorite") not in (
                    "1", "true", "yes"):
                return self.api_error(
                    "bad_request", "favorite must be 1", 400)
            favs = load_prompt_favs()
            fav_set = set(favs)
            agg = {}
            for i in items_all():
                text = (i.get("prompt") or "").strip()
                if not text:
                    continue
                e = agg.setdefault(text, {"text": text, "count": 0,
                                          "last_used": None})
                e["count"] += 1
                ts = i.get("uploaded_at")
                if isinstance(ts, (int, float)) and (
                        e["last_used"] is None or ts > e["last_used"]):
                    e["last_used"] = int(ts)
            # favorited prompts with no (remaining) image still show
            for text in favs:
                agg.setdefault(text, {"text": text, "count": 0,
                                      "last_used": None})
            entries = list(agg.values())
            for e in entries:
                e["favorite"] = e["text"] in fav_set
            needle = q1("q").strip().lower()
            if needle:
                entries = [e for e in entries
                           if needle in e["text"].lower()]
            if q1("favorite"):
                entries = [e for e in entries if e["favorite"]]
            entries.sort(key=lambda e: (-e["count"],
                                        -(e["last_used"] or 0),
                                        e["text"]))
            total = len(entries)
            chunk = entries[(page - 1) * page_size: page * page_size]
            return self.send_json({
                "items": chunk, "page": page, "page_size": page_size,
                "total": total,
                "total_pages": (total + page_size - 1) // page_size})
        if sub == "/prompt-favs" and method == "GET":
            favs = load_prompt_favs()
            return self.send_json({"favorites": favs,
                                   "total": len(favs)})
        if sub == "/prompt-favs" and method in ("POST", "DELETE"):
            raw = self.read_body()
            body = {}
            if raw:
                try: body = json.loads(raw)
                except Exception: body = None
                if not isinstance(body, dict):
                    return self.api_error(
                        "bad_request", "invalid JSON", 400)
            unknown = set(body) - {"prompt"}
            if unknown:
                return self.api_error(
                    "bad_request", "unknown field(s): %s"
                    % ", ".join(sorted(unknown)), 400)
            prompt = body.get("prompt")
            if method == "DELETE" and q1("prompt"):
                if prompt is not None and prompt != q1("prompt"):
                    return self.api_error(
                        "bad_request",
                        "prompt in body and query differ", 400)
                prompt = q1("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                return self.api_error(
                    "bad_request",
                    "prompt (non-empty string) required"
                    + (" in JSON body or ?prompt= query"
                       if method == "DELETE" else ""), 400)
            prompt = prompt.strip()
            if len(prompt) > 20000:
                return self.api_error(
                    "bad_request", "prompt too long", 400)
            with INDEX_LOCK:
                favs = load_prompt_favs()
                if method == "POST":
                    # explicit add (idempotent), unlike the web
                    # UI's toggle on the internal endpoint
                    created = prompt not in favs
                    if created:
                        favs.insert(0, prompt); save_prompt_favs(favs)
                    return self.send_json(
                        {"ok": True, "favorite": True,
                         "created": created, "favorites": favs},
                        201 if created else 200)
                if prompt not in favs:
                    return self.api_error(
                        "not_found", "prompt not favorited", 404)
                favs.remove(prompt); save_prompt_favs(favs)
            return self.send_json({"ok": True, "favorite": False,
                                   "favorites": favs})
        # ---- share links ----
        if sub == "/shares" and method == "GET":
            now = time.time()
            shares = sorted(load_shares(),
                            key=lambda x: x["created_at"],
                            reverse=True)
            return self.send_json({
                "shares": [self.api_share(x) for x in shares],
                "total": len(shares)})
        if sub == "/shares" and method == "POST":
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            if not isinstance(d, dict):
                return self.api_error("bad_request", "invalid JSON", 400)
            unknown = set(d) - {"image_id", "package_id", "image_ids",
                                "days", "allow_download"}
            if unknown:
                return self.api_error(
                    "bad_request", "unknown field(s): %s"
                    % ", ".join(sorted(unknown)), 400)
            image_id, package_id = d.get("image_id"), d.get("package_id")
            image_ids = d.get("image_ids")
            if sum(bool(x) for x in (image_id, package_id,
                                     image_ids)) != 1:
                return self.api_error(
                    "bad_request",
                    "exactly one of image_id / package_id / image_ids "
                    "required", 400)
            for name, val in (("image_id", image_id),
                              ("package_id", package_id)):
                if val is not None and (not isinstance(val, str)
                                        or not val.strip()):
                    return self.api_error(
                        "bad_request",
                        "%s must be a non-empty string" % name, 400)
            days = d.get("days", 7)
            if isinstance(days, bool) or days not in SHARE_DAYS:
                return self.api_error(
                    "bad_request", "days must be 1, 7 or 30", 400)
            allow_download = d.get("allow_download", False)
            if not isinstance(allow_download, bool):
                return self.api_error(
                    "bad_request",
                    "allow_download must be a boolean", 400)
            if image_ids:
                ids, err = validate_collection_ids(self, image_ids)
                if err:
                    return self.api_error(
                        "bad_request" if err[0] == 400 else "not_found",
                        err[1], err[0])
                kind, target = "collection", ids
            elif image_id:
                item = self.find_item(image_id)
                if not item or item.get("deleted_at"):
                    return self.api_error(
                        "not_found", "image not found", 404)
                kind, target = "image", item["id"]
            else:
                pkg, _items, _gone = self.resolve_package(package_id)
                if not pkg:
                    return self.api_error(
                        "not_found", "package not found", 404)
                kind, target = "package", pkg["id"]
            share, token = create_share(kind, target, days,
                                        allow_download)
            public = self.api_share(share, token)
            # plaintext token/url appear only in this response
            return self.send_json(
                {"ok": True, "share": public, "url": public["url"],
                 "token": token, "path": "s/" + token}, 201)
        m = re.match(r"^/shares/([0-9a-f]+)$", sub)
        if m and method == "DELETE":
            with SHARES_LOCK:
                shares = load_shares()
                keep = [x for x in shares if x["id"] != m.group(1)]
                if len(keep) == len(shares):
                    return self.api_error(
                        "not_found", "share not found", 404)
                save_shares(keep)
            return self.send_json({"ok": True, "revoked": True,
                                   "id": m.group(1)})
        # ---- package detail / status / delete / regenerate ----
        m = re.match(r"^/packages/([0-9a-f]+)/regenerate$", sub)
        if m and method == "POST":
            raw = self.read_body()
            d = {}
            if raw:
                try: d = json.loads(raw)
                except Exception: d = None
                if not isinstance(d, dict):
                    return self.api_error(
                        "bad_request", "invalid JSON", 400)
            unknown = set(d) - {"ai"}
            if unknown:
                return self.api_error(
                    "bad_request", "unknown field(s): %s"
                    % ", ".join(sorted(unknown)), 400)
            if "ai" in d and not isinstance(d["ai"], bool):
                return self.api_error(
                    "bad_request", "ai must be a boolean", 400)
            pkg, items, _gone = self.resolve_package(m.group(1))
            if not pkg:
                return self.api_error(
                    "not_found", "package not found", 404)
            if not items:
                return self.api_error(
                    "gone",
                    "no images in package exist anymore", 422)
            # same copy logic as POST /packages: template by
            # default, ai=true uses the configured AI server-side;
            # the AI key itself is never exposed
            source, copy = "template", None
            if d.get("ai"):
                try:
                    copy = ai_copy(items); source = "ai"
                except RuntimeError as e:
                    return self.api_error("ai_failed", str(e), 422)
            if copy is None:
                copy = template_copy(items)
            with INDEX_LOCK:
                pkgs = load_json(PKG_INDEX, [])
                pkg = next((p for p in pkgs
                            if p["id"] == m.group(1)), None)
                if not pkg:
                    return self.api_error(
                        "not_found", "package not found", 404)
                pkg.update(copy); pkg["source"] = source
                pkg["missing"] = len(pkg["image_ids"]) - len(items)
                drop_legacy_package_zip(pkg["id"])
                save_packages(pkgs)
            return self.send_json(
                {"ok": True, "package": self.api_package(pkg)})
        m = re.match(r"^/packages/([0-9a-f]+)$", sub)
        if m and method == "GET":
            pkg = next((p for p in load_json(PKG_INDEX, [])
                        if p["id"] == m.group(1)), None)
            if not pkg:
                return self.api_error(
                    "not_found", "package not found", 404)
            return self.send_json({"package": self.api_package(pkg)})
        if m and method == "PATCH":
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            if not isinstance(d, dict):
                return self.api_error("bad_request", "invalid JSON", 400)
            unknown = set(d) - {"status"}
            if unknown:
                return self.api_error(
                    "bad_request",
                    "only status can be patched; unknown field(s): %s"
                    % ", ".join(sorted(unknown)), 400)
            if d.get("status") not in ("pending", "published"):
                return self.api_error(
                    "bad_request",
                    "status must be pending or published", 400)
            with INDEX_LOCK:
                pkgs = load_json(PKG_INDEX, [])
                pkg = next((p for p in pkgs
                            if p["id"] == m.group(1)), None)
                if not pkg:
                    return self.api_error(
                        "not_found", "package not found", 404)
                # same semantics as the web UI package PATCH
                pkg["status"] = d["status"]
                if d["status"] == "published":
                    pkg["published_at"] = int(time.time())
                else:
                    pkg.pop("published_at", None)
                save_packages(pkgs)
            return self.send_json(
                {"ok": True, "package": self.api_package(pkg)})
        if m and method == "DELETE":
            with INDEX_LOCK:
                pkgs = load_json(PKG_INDEX, [])
                keep = [p for p in pkgs if p["id"] != m.group(1)]
                if len(keep) == len(pkgs):
                    return self.api_error(
                        "not_found", "package not found", 404)
                save_packages(keep)
                drop_legacy_package_zip(m.group(1))
            return self.send_json({"ok": True, "deleted": True,
                                   "id": m.group(1)})
        # ---- batch 3: changes / groups / status / quark ----
        if sub == "/images/changes" and method == "GET":
            def _nonneg(name):
                v = q1(name, "0")
                return int(v) if re.match(r"^\d+$", v or "") else None
            since, known = _nonneg("since"), _nonneg("total")
            if since is None or known is None:
                return self.api_error(
                    "bad_request",
                    "since/total must be non-negative integers", 400)
            items = sorted(items_all(),
                           key=lambda i: i["uploaded_at"], reverse=True)
            if since > 0:
                new = [i for i in items
                       if i["uploaded_at"] >= since][:100]
            else:
                new = items[:max(0, min(len(items) - known, 100))]
            return self.send_json({
                "total": len(items), "since": since,
                "latest": items[0]["uploaded_at"] if items else 0,
                "items": [self.api_image(i) for i in new]})
        # ---- favorite groups / collections ----
        if sub == "/favorite-groups" and method == "GET":
            return self.send_json(fav_groups_payload())
        if sub == "/favorite-groups" and method == "POST":
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            if not isinstance(d, dict):
                return self.api_error("bad_request", "invalid JSON", 400)
            unknown = set(d) - {"name"}
            if unknown:
                return self.api_error(
                    "bad_request", "unknown field(s): %s"
                    % ", ".join(sorted(unknown)), 400)
            group, err = create_favorite_group(d.get("name"))
            if err == "duplicate":
                return self.api_error(
                    "conflict", "a group with this name already "
                    "exists", 409)
            if err:
                return self.api_error(
                    "bad_request", "name must be 1-%d chars"
                    % FAV_GROUP_NAME_MAX, 400)
            return self.send_json(
                {"group": fav_group_public(group, [])}, 201)
        m = re.match(r"^/favorite-groups/([0-9a-f]+)$", sub)
        if m and method == "PATCH":
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            if not isinstance(d, dict):
                return self.api_error("bad_request", "invalid JSON", 400)
            unknown = set(d) - {"name", "order"}
            if unknown:
                return self.api_error(
                    "bad_request", "unknown field(s): %s"
                    % ", ".join(sorted(unknown)), 400)
            if "name" not in d and "order" not in d:
                return self.api_error(
                    "bad_request", "name and/or order required", 400)
            order = d.get("order")
            if "order" in d and (isinstance(order, bool)
                                 or not isinstance(order, int)):
                return self.api_error(
                    "bad_request", "order must be an integer", 400)
            group, err = rename_favorite_group(
                m.group(1), name=d.get("name") if "name" in d else None,
                order=order if "order" in d else None)
            if err == "duplicate":
                return self.api_error(
                    "conflict", "a group with this name already "
                    "exists", 409)
            if err:
                return self.api_error(
                    "bad_request", "name must be 1-%d chars"
                    % FAV_GROUP_NAME_MAX, 400)
            if not group:
                return self.api_error(
                    "not_found", "favorite group not found", 404)
            items = load_json(INDEX, [])
            return self.send_json(
                {"group": fav_group_public(group, items)})
        if m and method == "DELETE":
            self.read_body()
            removed = delete_favorite_group(m.group(1))
            if removed is None:
                return self.api_error(
                    "not_found", "favorite group not found", 404)
            return self.send_json({"ok": True, "deleted": True,
                                   "removed_from": removed})
        m = re.match(r"^/favorite-groups/([0-9a-f]+)/images$", sub)
        if m and method in ("POST", "DELETE"):
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            if not isinstance(d, dict):
                return self.api_error("bad_request", "invalid JSON", 400)
            unknown = set(d) - {"image_ids"}
            if unknown:
                return self.api_error(
                    "bad_request", "unknown field(s): %s"
                    % ", ".join(sorted(unknown)), 400)
            ids = d.get("image_ids")
            if not isinstance(ids, list) or not ids or \
                    not all(isinstance(i, str) and i.strip()
                            for i in ids):
                return self.api_error(
                    "bad_request",
                    "image_ids (non-empty list) required", 400)
            if len(ids) > API_BATCH_MAX_IDS:
                return self.api_error(
                    "bad_request", "at most %d ids per batch call"
                    % API_BATCH_MAX_IDS, 400)
            result = fav_group_batch_images(
                m.group(1), ids, add=(method == "POST"))
            if result is None:
                return self.api_error(
                    "not_found", "favorite group not found", 404)
            group, updated, changed, missing, items = result
            return self.send_json({
                "ok": True, "group": fav_group_public(group, items),
                "updated": len(updated), "ids": updated,
                "missing": missing})
        if sub == "/groups" and method == "GET":
            items = sorted(items_all(),
                           key=lambda i: i["uploaded_at"], reverse=True)
            groups, singles = group_images(items)
            return self.send_json({
                "total_images": len(items),
                "groups": [{
                    "count": len(g), "cover_id": g[0]["id"],
                    "prompt": g[0].get("prompt", ""),
                    "latest_at": max(i.get("uploaded_at") or 0
                                     for i in g),
                    "image_ids": [i["id"] for i in g]}
                    for g in groups],
                "singles_count": len(singles),
                "single_ids": [i["id"] for i in singles]})
        if sub == "/storage" and method == "GET":
            with INDEX_LOCK: cleanup_expired_trash()
            st = storage_info()
            return self.send_json({
                "parts": st["parts"], "total": st["total"],
                "quota": st["quota"], "percent": st["percent"],
                "backup": backup_status_public()})
        if sub == "/sources/status" and method == "GET":
            with INDEX_LOCK: sources = load_sources()
            return self.send_json(
                {"sources": [source_public(s) for s in sources]})
        if sub == "/backup/status" and method == "GET":
            return self.send_json({"backup": backup_status_public()})
        if sub == "/quark/status" and method == "GET":
            return self.send_json(qk_status_public())
        if sub == "/quark/sync/status" and method == "GET":
            st = qk_status_public()
            return self.send_json({
                "configured": st["configured"],
                "syncing": st["syncing"],
                "sync_job": st.get("sync_job"),
                "last_run_at": st["last_run_at"],
                "last_result": st["last_result"],
                "last_error": st["last_error"]})
        if sub in ("/quark/list", "/quark/mkdir", "/quark/sync") \
                and method == "POST":
            raw = self.read_body()
            if raw.strip():
                try: d = json.loads(raw)
                except Exception: d = None
            else:
                d = {}
            if not isinstance(d, dict):
                return self.api_error("bad_request", "invalid JSON", 400)
            if not qk_configured():
                return self.api_error(
                    "not_configured",
                    "quark backup is not configured (set it up in "
                    "the web settings first)", 409)
            if sub == "/quark/list":
                unknown = set(d) - {"path"}
                if unknown:
                    return self.api_error(
                        "bad_request", "unknown field(s): %s"
                        % ", ".join(sorted(unknown)), 400)
                path = d.get("path", "/")
                if not isinstance(path, str):
                    return self.api_error(
                        "bad_request", "path must be a string", 400)
                try:
                    qk_sanitize_remote_path(path, default="/")
                except LfsError as e:
                    return self.api_error("bad_request", str(e), 400)
                try:
                    # read-only browse: never creates remote folders
                    return self.send_json(
                        {"ok": True, **qk_list_folders(path)})
                except LfsError as e:
                    return self.api_error("upstream_error", str(e), 422)
            if sub == "/quark/mkdir":
                unknown = set(d) - {"path", "name"}
                if unknown:
                    return self.api_error(
                        "bad_request", "unknown field(s): %s"
                        % ", ".join(sorted(unknown)), 400)
                path, name = d.get("path"), d.get("name")
                if not isinstance(path, str) or not path.strip():
                    return self.api_error(
                        "bad_request", "path (string) required", 400)
                if name is not None and not isinstance(name, str):
                    return self.api_error(
                        "bad_request", "name must be a string", 400)
                try:
                    if name is None:
                        # {path} = full path of the folder to create
                        full = qk_sanitize_remote_path(path, default="/")
                        if full == "/":
                            raise LfsError("不能创建根目录")
                        path, name = full.rsplit("/", 1)
                        path = path or "/"
                    qk_sanitize_remote_path(path, default="/")
                    qk_validate_folder_name(name)
                except LfsError as e:
                    return self.api_error("bad_request", str(e), 400)
                try:
                    return self.send_json(
                        {"ok": True, **qk_mkdir(path, name)}, 201)
                except LfsError as e:
                    code = 409 if "已存在" in str(e) else 422
                    return self.api_error(
                        "conflict" if code == 409 else "upstream_error",
                        str(e), code)
            # POST /quark/sync (write scope enforced in handle_api_v1)
            unknown = set(d) - {"image_ids", "target_dir",
                                "date_subfolder"}
            if unknown:
                return self.api_error(
                    "bad_request", "unknown field(s): %s"
                    % ", ".join(sorted(unknown)), 400)
            ids = d.get("image_ids")
            if not isinstance(ids, list) or not ids:
                return self.api_error(
                    "bad_request",
                    "image_ids (non-empty list) required", 400)
            if len(ids) > 500:
                return self.api_error(
                    "bad_request",
                    "at most 500 images per sync; split the call", 400)
            if not all(isinstance(i, str) and re.match(
                    r"^[A-Za-z0-9_-]{1,64}$", i) for i in ids):
                return self.api_error(
                    "bad_request", "image_ids format invalid", 400)
            target_dir = d.get("target_dir")
            if target_dir is not None:
                if not isinstance(target_dir, str) \
                        or not target_dir.strip():
                    return self.api_error(
                        "bad_request",
                        "target_dir must be a non-empty string", 400)
                try:
                    target_dir = qk_sanitize_remote_path(
                        target_dir, default="/")
                except LfsError as e:
                    return self.api_error("bad_request", str(e), 400)
            date_sub = d.get("date_subfolder", True)
            if not isinstance(date_sub, bool):
                return self.api_error(
                    "bad_request",
                    "date_subfolder must be a boolean", 400)
            try:
                job_id = qk_sync_selected(
                    ids, target_dir=target_dir, date_subfolder=date_sub)
            except LfsError as e:
                return self.api_error("bad_request", str(e), 400)
            started = bool(job_id)
            st = qk_status_public()
            return self.send_json(
                {"ok": True, "started": started, "job_id": job_id,
                 "total": len(dict.fromkeys(ids)),
                 "target_dir": target_dir or st["default_dir"],
                 "date_subfolder": date_sub, "syncing": st["syncing"]
                 or started},
                202 if started else 200)
        # ---- AI 修图工具箱 + shared job contract ----
        if sub == "/edit/tools" and method == "GET":
            return self.send_json(edit_tools.tools_payload())
        if sub == "/edit/preflight" and method == "GET":
            tool = q1("tool")
            if tool not in edit_tools.TOOLS:
                return self.api_error("bad_request", "tool 不对", 400)
            params = {"tool": tool, "bg_mode": q1("bg_mode", "color")}
            if params["bg_mode"] not in edit_tools.BG_TEMPLATES:
                return self.api_error("bad_request", "bg_mode 不对", 400)
            try:
                source = edit_tools.pick_source(q1("source_id"))
                return self.send_json(
                    edit_tools.preflight(source, tool, params))
            except edit_tools.EditError as e:
                return self.api_error("edit_error", str(e), e.status)
        if sub == "/edit" and method == "POST":
            try:
                d = json.loads(self.read_body() or b"{}")
            except Exception:
                d = None
            try:
                job = edit_tools.submit(d)
            except edit_tools.EditError as e:
                body = {"error": {"code": "edit_error",
                                  "message": str(e)}}
                if e.missing: body["missing"] = e.missing
                return self.send_json(body, e.status)
            return self.send_json({"job": job}, 202)
        if sub == "/sync/jobs" and method == "GET":
            return self.send_json({"jobs": _sync_jobs_public()})
        m = re.match(r"^/sync/jobs/([0-9a-f]+)$", sub)
        if m and method == "GET":
            job = JOB_STORE.get(m.group(1))
            if not job or job.get("type") not in (
                    "quark_sync", "github_sync"):
                return self.api_error("not_found",
                                      "sync job not found", 404)
            return self.send_json({"job": job_public(job)})
        m = re.match(r"^/packages/([0-9a-f]+)/sync-quark$", sub)
        if m and method == "POST":
            # write scope enforced by handle_api_v1
            try:
                d = json.loads(self.read_body() or b"{}")
            except Exception:
                d = None
            if not isinstance(d, dict):
                return self.api_error("bad_request", "invalid JSON", 400)
            unknown = set(d) - {"target_dir", "date_subfolder"}
            if unknown:
                return self.api_error(
                    "bad_request", "unknown field(s): %s"
                    % ", ".join(sorted(unknown)), 400)
            if not qk_configured():
                return self.api_error(
                    "not_configured",
                    "quark backup is not configured (set it up in "
                    "the web settings first)", 409)
            pkg, items, _gone = self.resolve_package(m.group(1))
            if not pkg:
                return self.api_error("not_found",
                                      "package not found", 404)
            target_dir = d.get("target_dir")
            if target_dir is not None:
                if not isinstance(target_dir, str) \
                        or not target_dir.strip():
                    return self.api_error(
                        "bad_request",
                        "target_dir must be a non-empty string", 400)
                try:
                    target_dir = qk_sanitize_remote_path(
                        target_dir, default="/")
                except LfsError as e:
                    return self.api_error("bad_request", str(e), 400)
            date_sub = d.get("date_subfolder", True)
            if not isinstance(date_sub, bool):
                return self.api_error(
                    "bad_request",
                    "date_subfolder must be a boolean", 400)
            job_id = qk_sync_selected(
                [i["id"] for i in items], target_dir=target_dir,
                date_subfolder=date_sub, package_id=pkg["id"])
            return self.send_json(
                {"ok": True, "started": bool(job_id),
                 "job_id": job_id, "total": len(items)},
                202 if job_id else 200)
        if sub == "/jobs" and method == "GET":
            jobs = JOB_STORE.list(type=q1("type") or None,
                                  status=q1("status") or None,
                                  limit=100)
            return self.send_json(
                {"jobs": [job_public(j) for j in jobs]})
        if sub == "/jobs" and method == "POST":
            try: body = json.loads(self.read_body() or b"{}")
            except Exception: body = None
            if not isinstance(body, dict):
                return self.api_error("bad_request", "invalid JSON", 400)
            job_type = body.get("type")
            source_image_id = body.get("source_image_id") or \
                body.get("image_id")
            if job_type not in ("replicate", "variant"):
                return self.api_error(
                    "bad_request",
                    "type must be replicate or variant", 400)
            if not isinstance(source_image_id, str) or \
                    not source_image_id:
                return self.api_error(
                    "bad_request", "source_image_id required", 400)
            job, err, status = create_replicate_job(
                job_type, source_image_id, body)
            if err:
                return self.api_error("bad_request", err, status)
            return self.send_json({"job": job_public(job)}, status)
        m = re.match(r"^/jobs/([0-9a-f]+)$", sub)
        if m and method == "GET":
            job = JOB_STORE.get(m.group(1))
            if not job:
                return self.api_error("not_found", "job not found", 404)
            return self.send_json({"job": job_public(job)})
        m = re.match(r"^/jobs/([0-9a-f]+)/(cancel|retry)$", sub)
        if m and method == "POST":
            self.read_body()
            if m.group(2) == "cancel":
                job = cancel_job(m.group(1))
                if not job:
                    return self.api_error("not_found",
                                          "job not found", 404)
                return self.send_json({"job": job_public(job)})
            job, err, status = retry_job(m.group(1))
            if err:
                return self.api_error(
                    "conflict" if status == 409 else "not_found",
                    err, status)
            return self.send_json({"job": job_public(job)}, status)
        m = re.match(r"^/images/([0-9a-f]+)/(replicate|variant)$", sub)
        if m and method == "POST":
            try: body = json.loads(self.read_body() or b"{}")
            except Exception: body = None
            if not isinstance(body, dict):
                return self.api_error("bad_request", "invalid JSON", 400)
            job, err, status = create_replicate_job(
                m.group(2), m.group(1), body)
            if err:
                return self.api_error("bad_request", err, status)
            return self.send_json({"job": job_public(job)}, status)
        m = re.match(r"^/images/([0-9a-f]+)/ai-tag$", sub)
        if m and method == "POST":
            self.read_body()
            try:
                item, summary = ai_tag_one(m.group(1))
            except ai_tagging.AiTagError as e:
                code = 404 if str(e) == "图片不存在" else 422
                return self.api_error("ai_tag_failed", str(e), code)
            return self.send_json({"ok": True,
                                   "item": self.api_image(item),
                                   **summary})
        if sub == "/ai-tag/batch" and method == "POST":
            try:
                d = json.loads(self.read_body() or b"{}")
            except Exception:
                d = None
            if not isinstance(d, dict):
                return self.api_error("bad_request",
                                      "JSON object required", 400)
            ids, err = validate_batch_ids(d, ())
            if err:
                return self.api_error("bad_request", err, 400)
            if len(ids) > ai_tagging.BATCH_CAP:
                return self.api_error(
                    "bad_request",
                    "at most %d images per AI-tag batch; split the call"
                    % ai_tagging.BATCH_CAP, 400)
            if not ai_tagging.configured(ai_settings()):
                return self.api_error(
                    "ai_not_configured",
                    "AI provider not configured (Settings -> AI)", 422)
            job = ai_tag_batch_start(ids)
            return self.send_json({"ok": True, "job_id": job.get("id"),
                                   "total": len(ids)}, 202)
        m = re.match(r"^/ai-tag/batch/([0-9a-f]+)$", sub)
        if m and method == "GET":
            job = _job_get(m.group(1))
            if not job or job.get("type") not in ("tag", "ai_tag"):
                return self.api_error("not_found", "job not found", 404)
            return self.send_json({"ok": True, "job": {
                k: job.get(k) for k in
                ("id", "type", "status", "done", "total", "progress",
                 "result", "error")}})
        if sub == "/semantic/status" and method == "GET":
            return self.send_json({"ok": True, **semantic_status()})
        if sub == "/semantic/search" and method == "POST":
            try:
                d = json.loads(self.read_body() or b"{}")
            except Exception:
                d = None
            if not isinstance(d, dict):
                return self.api_error("bad_request",
                                      "JSON object required", 400)
            unknown = set(d) - {"query", "image_id", "limit"}
            if unknown:
                return self.api_error(
                    "bad_request", "unknown field(s): %s"
                    % ", ".join(sorted(unknown)), 400)
            query = d.get("query")
            image_id = d.get("image_id")
            if bool(isinstance(query, str) and query.strip()) == \
                    bool(isinstance(image_id, str) and image_id.strip()):
                return self.api_error(
                    "bad_request",
                    "exactly one of query / image_id required", 400)
            limit = d.get("limit", 60)
            if isinstance(limit, bool) or not isinstance(limit, int) \
                    or not 1 <= limit <= 200:
                return self.api_error(
                    "bad_request", "limit must be an integer 1-200", 400)
            try:
                hits = semantic_search(
                    query=query.strip() if isinstance(query, str) else None,
                    image_id=image_id, limit=limit)
            except semantic_mod.SemanticError as e:
                code = 404 if str(e) == "图片不存在" else 422
                return self.api_error("semantic_unavailable",
                                      str(e), code)
            return self.send_json({"ok": True, "results": [
                {"item": self.api_image(h["item"]),
                 "score": h["score"]} for h in hits]})
        if sub == "/semantic/rebuild" and method == "POST":
            self.read_body()
            if not semantic_provider().configured():
                return self.api_error(
                    "semantic_unavailable",
                    semantic_status()["hint"], 422)
            job, started = semantic_rebuild_start()
            return self.send_json(
                {"ok": True, "started": started,
                 "job_id": job.get("id") if job else None},
                202 if started else 200)
        return self.api_error("not_found", "unknown endpoint", 404)

    def do_GET(self):
        if self.handle_api_v1("GET"): return
        u = urllib.parse.urlparse(self.path); path = u.path
        if path in ("/", "/index.html"):
            body = page_html().encode()
            etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
            # no-cache + ETag: browsers must revalidate the shell on every
            # load, so a deployed update takes effect without hard refresh
            # (previously no cache headers -> heuristic caching served the
            # old page, incl. pre-autofill-fix search box, for hours).
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("ETag", etag); self.end_headers(); return
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("ETag", etag)
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path in PWA_FILES:
            fname, ctype, cache = PWA_FILES[path]
            fp = os.path.join(BASE, "static", fname)
            if os.path.isfile(fp):
                with open(fp, "rb") as f: body = f.read()
            elif fname.startswith("icon-") or fname == "apple-touch-icon.png":
                size = 512 if "512" in fname else 192
                body = icon_png_bytes(size)
                if not body: return self.send_json({"error": "not found"}, 404)
            else:
                return self.send_json({"error": "not found"}, 404)
            self.send_response(200); self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.end_headers(); self.wfile.write(body); return
        if path == "/api/version":
            # Public like /api/v1/health; lets the page detect a stale
            # backend process after a file-only update (see BUILD).
            return self.send_json({"build": BUILD})
        if path == "/api/images":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            with INDEX_LOCK:
                items = sorted((i for i in load_json(INDEX, []) if not i.get("deleted_at")),
                               key=lambda i: i["uploaded_at"], reverse=True)
            return self.send_json({"items": annotate_sync_state(items)})
        if path == "/api/images/changes":
            # lightweight live-refresh poll: client sends its newest
            # uploaded_at watermark + known total, server returns only
            # items at/after the watermark (client dedupes by id, so
            # same-second uploads are not missed). since=0 (empty
            # gallery) returns just the newest (total-known) items.
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            q = urllib.parse.parse_qs(u.query)
            def qint(name):
                try: return int(q.get(name, ["0"])[0])
                except ValueError: return 0
            since, known = qint("since"), qint("total")
            items = sorted((i for i in load_json(INDEX, [])
                            if not i.get("deleted_at")),
                           key=lambda i: i["uploaded_at"], reverse=True)
            if since > 0:
                new = [i for i in items if i["uploaded_at"] >= since][:100]
            else:
                new = items[:max(0, min(len(items) - known, 100))]
            return self.send_json({
                "total": len(items),
                "latest": items[0]["uploaded_at"] if items else 0,
                "items": annotate_sync_state(new)})
        if path == "/api/sync/jobs":
            if not self.read_auth_ok():
                return self.send_json({"error": "unauthorized"}, 401)
            return self.send_json({"jobs": _sync_jobs_public()})
        m = re.match(r"^/api/sync/jobs/([0-9a-f]+)$", path)
        if m:
            if not self.read_auth_ok():
                return self.send_json({"error": "unauthorized"}, 401)
            job = JOB_STORE.get(m.group(1))
            if not job or job.get("type") not in (
                    "quark_sync", "github_sync"):
                return self.send_json({"error": "not found"}, 404)
            return self.send_json({"job": job_public(job)})
        if path == "/api/jobs":
            if not self.read_auth_ok():
                return self.send_json({"error": "unauthorized"}, 401)
            q = urllib.parse.parse_qs(u.query)
            jobs = JOB_STORE.list(type=(q.get("type") or [None])[0],
                                  status=(q.get("status") or [None])[0],
                                  limit=100)
            return self.send_json({"jobs": [job_public(j) for j in jobs]})
        m = re.match(r"^/api/jobs/([0-9a-f]+)$", path)
        if m:
            if not self.read_auth_ok():
                return self.send_json({"error": "unauthorized"}, 401)
            job = JOB_STORE.get(m.group(1))
            if not job: return self.send_json({"error": "not found"}, 404)
            return self.send_json({"job": job_public(job)})
        if path == "/api/replicate/sources":
            if not self.read_auth_ok():
                return self.send_json({"error": "unauthorized"}, 401)
            sources = [src for src in load_sources()
                       if isinstance(src, dict)]
            def probe(src):
                online = replicate_mod.ComfyClient(
                    src.get("url") or "").online(timeout=2.5)
                return {"id": src.get("id", ""),
                        "name": src.get("name", ""),
                        "url": src.get("url", ""),
                        "enabled": bool(src.get("enabled", True)),
                        "online": online}
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=max(1, min(8, len(sources)))) as ex:
                out = list(ex.map(probe, sources)) if sources else []
            return self.send_json({"sources": out})
        m = re.match(r"^/api/images/([0-9a-f]+)/replicate-info$", path)
        if m:
            if not self.read_auth_ok():
                return self.send_json({"error": "unauthorized"}, 401)
            item = self.find_item(m.group(1))
            if not item or item.get("deleted_at"):
                return self.send_json({"error": "not found"}, 404)
            return self.send_json(replicate_info(item))
        if path == "/api/prompt-favs":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            return self.send_json({"favorites": load_prompt_favs()})
        if path == "/api/favorite-groups":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            return self.send_json(fav_groups_payload())
        if path == "/api/trash":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            with INDEX_LOCK:
                cleanup_expired_trash()
                items = sorted((i for i in load_json(INDEX, []) if i.get("deleted_at")),
                               key=lambda i: i["deleted_at"], reverse=True)
            return self.send_json({"items": items, "keep_days": TRASH_KEEP_DAYS})
        if path == "/api/storage":
            if not (self.authed() or self.token_ok()):
                return self.send_json({"error": "unauthorized"}, 401)
            with INDEX_LOCK: cleanup_expired_trash()
            return self.send_json(storage_info())
        if path == "/api/api-keys":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            return self.send_json({"keys": [api_key_public(k)
                                            for k in load_api_keys()]})
        if path == "/api/sessions":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            return self.send_json(
                {"sessions": session_list(self.session_token())})
        if path == "/api/github/status":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            return self.send_json(gh_status())
        if path in ("/api/filebase/status", "/api/tigris/status"):
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            return self.send_json(s3_status(path.split("/")[2]))
        if path == "/api/preferences":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            return self.send_json(load_preferences())
        if path == "/api/quark/status":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            return self.send_json(qk_status())
        if path == "/api/ai/settings":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            cfg = ai_settings(); key = cfg["api_key"]
            return self.send_json({"base_url": cfg["base_url"], "model": cfg["model"],
                                   "style": cfg["style"],
                                   "ai_auto_tag": cfg["ai_auto_tag"],
                                   "semantic_enabled": cfg["semantic_enabled"],
                                   "embedding_model": cfg["embedding_model"],
                                   "semantic_base_url": cfg["semantic_base_url"],
                                   "semantic_configured": bool(cfg["semantic_api_key"]),
                                   "configured": bool(key),
                                   "masked": ("••••" + key[-4:]) if len(key) >= 4 else ("••••" if key else "")})
        if path == "/api/semantic/status":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            return self.send_json({"ok": True, **semantic_status()})
        m = re.match(r"^/api/ai-tag/batch/([0-9a-f]+)$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            job = _job_get(m.group(1))
            if not job or job.get("type") not in ("tag", "ai_tag"):
                return self.send_json({"error": "not found"}, 404)
            return self.send_json({"ok": True, "job": {
                k: job.get(k) for k in
                ("id", "type", "status", "done", "total", "progress",
                 "result", "error")}})
        if path == "/api/sources/discover":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            q = urllib.parse.parse_qs(u.query)
            probe = (q.get("probe") or ["0"])[0] == "1"
            return self.send_json({"candidates": candidates_public(probe=probe)})
        if path == "/api/sources":
            # puller authenticates with the upload token; UI with session
            if not (self.authed() or self.token_ok()):
                return self.send_json({"error": "unauthorized"}, 401)
            with INDEX_LOCK: sources = load_sources()
            return self.send_json({"sources": sources})
        if path == "/api/refresh":
            # UI polls status; puller daemon polls for pending requests
            if not (self.authed() or self.token_ok()):
                return self.send_json({"error": "unauthorized"}, 401)
            with REFRESH_LOCK: st = load_refresh()
            return self.send_json(refresh_public(st))
        if path == "/api/packages":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            pkgs = sorted(load_json(PKG_INDEX, []), key=lambda p: p["created_at"], reverse=True)
            items_by_id = {i["id"]: i for i in load_json(INDEX, [])
                           if not i.get("deleted_at")}
            qk_synced = (_qk_load_state().get("synced") or {})
            for p in pkgs:
                p["split_count"] = package_split_count(p, items_by_id)
                p["quark_synced"] = sum(
                    1 for i in p["image_ids"] if i in qk_synced)
                p["rejected_count"] = sum(
                    1 for i in p["image_ids"]
                    if (items_by_id.get(i) or {}).get("rejected"))
            return self.send_json({"packages": pkgs})
        m = re.match(r"^/api/packages/([0-9a-f]+)/prepare$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            pkg, items, gone = self.resolve_package(m.group(1))
            if not pkg: return self.send_json({"error": "not found"}, 404)
            if gone:
                return self.send_json({"error": "发布包里有 %d 张图片已不在图库"
                                       "（可能已删除），无法打包下载" % gone}, 422)
            kind = (urllib.parse.parse_qs(u.query).get("kind")
                    or ["all"])[0]
            if kind not in PKG_KINDS:
                return self.send_json({"error": "kind 不对"}, 400)
            st = package_build_state(pkg, items, kind=kind)
            return self.send_json(package_build_public(st))
        m = re.match(r"^/api/packages/([0-9a-f]+)/files/([0-9a-f]+)/download$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            pkg, items, _gone = self.resolve_package(m.group(1))
            item = next((i for i in items if i["id"] == m.group(2)), None)
            if not pkg or not item:
                return self.send_json({"error": "not found"}, 404)
            q = urllib.parse.parse_qs(u.query)
            kind = (q.get("kind") or ["original"])[0]
            if kind not in ("original", "watermark", "split"):
                return self.send_json({"error": "kind 不对"}, 400)
            fname, data, mime = package_single_file(
                item, kind, (q.get("side") or [""])[0])
            if fname is None:
                return self.send_json({"error": data}, 422)
            return self.serve_bytes(data, mime, fname)
        m = re.match(r"^/api/packages/([0-9a-f]+)/download$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            pkg = next((p for p in load_json(PKG_INDEX, []) if p["id"] == m.group(1)), None)
            if not pkg: return self.send_json({"error": "not found"}, 404)
            all_items = {i["id"]: i for i in load_json(INDEX, [])
                         if not i.get("deleted_at")}
            items = [all_items[i] for i in pkg["image_ids"] if i in all_items]
            gone = len(pkg["image_ids"]) - len(items)
            if gone:
                return self.send_json({"error": "发布包里有 %d 张图片已不在图库"
                                       "（可能已删除），无法打包下载" % gone}, 422)
            kind = (urllib.parse.parse_qs(u.query).get("kind")
                    or ["all"])[0]
            if kind not in PKG_KINDS:
                return self.send_json({"error": "kind 不对"}, 400)
            if kind == "split" and not package_split_count(
                    pkg, {i["id"]: i for i in items}):
                return self.send_json(
                    {"error": "这个发布包没有 16:9 分割图"}, 422)
            drop_legacy_package_zip(pkg["id"])
            fname = "douyin_%s_%s.zip" % (
                time.strftime("%Y%m%d_%H%M",
                              time.localtime(pkg["created_at"])), kind)
            return self.serve_package_download(pkg, items, fname, kind=kind)
        m = re.match(r"^/api/packages/([0-9a-f]+)/direct-manifest$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            pkg, items, gone = self.resolve_package(m.group(1))
            if not pkg: return self.send_json({"error": "not found"}, 404)
            files = package_direct_files(pkg, items)
            return self.send_json({
                "package_id": pkg["id"], "files": files, "gone": gone,
                "github_count": sum(1 for f in files
                                    if f["source"] == "github"),
                "total_size": sum(f["size"] for f in files),
                "github_configured": gh_configured()})
        m = re.match(r"^/api/packages/([0-9a-f]+)/files/([0-9a-f]+)/direct$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            pkg, items, _gone = self.resolve_package(m.group(1))
            item = next((i for i in items if i["id"] == m.group(2)), None)
            if not pkg or not item:
                return self.send_json({"error": "not found"}, 404)
            # GitHub holds only AES ciphertext; never hand out a raw
            # LFS link (unviewable .enc). Decrypt server-side instead.
            fname, data, mime = package_single_file(item, "original")
            if fname is None:
                return self.send_json({"error": data}, 422)
            return self.serve_bytes(data, mime, fname)
        m = re.match(r"^/s/([A-Za-z0-9_-]+)(?:/(preview|download)"
                     r"(?:/(\d+))?)?$", path)
        if m:
            clean = (urllib.parse.parse_qs(u.query).get("clean")
                     or [""])[0] == "1"
            return self.serve_share(m.group(1), m.group(2), m.group(3),
                                    clean)
        if path == "/api/edit/tools":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            return self.send_json(edit_tools.tools_payload())
        if path == "/api/edit/preflight":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            q = urllib.parse.parse_qs(u.query)
            tool = (q.get("tool") or [""])[0]
            if tool not in edit_tools.TOOLS:
                return self.send_json({"error": "tool 不对"}, 400)
            params = {"tool": tool,
                      "bg_mode": (q.get("bg_mode") or ["color"])[0]}
            if params["bg_mode"] not in edit_tools.BG_TEMPLATES:
                return self.send_json({"error": "bg_mode 不对"}, 400)
            try:
                source = edit_tools.pick_source(
                    (q.get("source_id") or [""])[0])
                return self.send_json(
                    edit_tools.preflight(source, tool, params))
            except edit_tools.EditError as e:
                return self.send_json({"error": str(e)}, e.status)
        if path == "/api/shares":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            now = time.time()
            shares = sorted(load_shares(), key=lambda x: x["created_at"],
                            reverse=True)
            return self.send_json(
                {"shares": [share_public(x, now) for x in shares]})
        if path.startswith("/thumb/"):
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            iid = path[7:]
            item = self.find_item(iid)
            if not item: return self.send_json({"error": "not found"}, 404)
            fp = item_path(item)
            if not os.path.isfile(fp):
                try: fp = ensure_original_path(item) or fp
                except Exception: pass
            if make_thumb(fp, iid):
                return self.serve_file(thumb_path(iid), "image/jpeg")
            if not os.path.isfile(fp): return self.send_json({"error": "gone"}, 404)
            return self.serve_file(fp, CTYPE.get(os.path.splitext(fp)[1].lower(), "application/octet-stream"))
        if path.startswith("/preview/"):
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            iid = path[9:]
            item = self.find_item(iid)
            if not item: return self.send_json({"error": "not found"}, 404)
            fp = item_path(item)
            if not os.path.isfile(fp) and not preview_file(iid):
                try: fp = ensure_original_path(item) or fp
                except Exception: pass
            pv = make_preview(fp, iid)
            if pv:
                return self.serve_file(pv, "image/webp" if pv.endswith(".webp") else "image/jpeg")
            if not os.path.isfile(fp): return self.send_json({"error": "gone"}, 404)
            return self.serve_file(fp, CTYPE.get(os.path.splitext(fp)[1].lower(), "application/octet-stream"))
        if path.startswith("/img/"):
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            item = self.find_item(path[5:])
            if not item: return self.send_json({"error": "not found"}, 404)
            try: fp = ensure_original_path(item)
            except LfsError as e:
                return self.send_json({"error": "原图在 GitHub LFS，拉取失败：%s" % e}, 422)
            if not fp or not os.path.isfile(fp): return self.send_json({"error": "gone"}, 404)
            qs = urllib.parse.parse_qs(u.query)
            dl = item["original_name"] if "dl=1" in u.query else None
            ctype = CTYPE.get(os.path.splitext(fp)[1].lower(),
                              "application/octet-stream")
            if qs.get("clean", [""])[0] == "1":
                # metadata-stripped copy; stored original untouched
                with open(fp, "rb") as f:
                    data = strip_export_metadata(f.read())
                return self.serve_bytes(
                    data, ctype,
                    download_name=(clean_download_name(dl)
                                   if dl else None))
            return self.serve_file(fp, ctype, dl)
        self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        if self.handle_api_v1("POST"): return
        path = urllib.parse.urlparse(self.path).path
        m = re.match(r"^/s/([A-Za-z0-9_-]+)/prepare$", path)
        if m:
            # package share page polls build progress; the share token
            # itself is the credential, download permission required
            self.read_body()
            share = find_share(m.group(1))
            if (not share or share["expires_at"] <= time.time()
                    or share.get("kind") != "package"):
                return self.send_json({"error": "gone"}, 410)
            if not share.get("allow_download"):
                return self.send_json({"error": "forbidden"}, 403)
            pkg, items, gone = self.resolve_package(
                share.get("package_id"))
            if not pkg or not items or gone:
                return self.send_json({"error": "gone"}, 410)
            kind = (urllib.parse.parse_qs(u.query).get("kind")
                    or ["all"])[0]
            if kind not in PKG_KINDS:
                return self.send_json({"error": "kind 不对"}, 400)
            if kind == "split" and not package_split_count(
                    pkg, {i["id"]: i for i in items}):
                return self.send_json(
                    {"error": "这个发布包没有 16:9 分割图"}, 422)
            st = package_build_state(pkg, items, start=True, kind=kind)
            return self.send_json(package_build_public(st))
        job_write_path = bool(re.match(
            r"^/api/(jobs(/[^/]+/(cancel|retry))?|images/[^/]+/"
            r"(replicate|variant))$", path))
        if not self.csrf_ok() and not (
                job_write_path and self.write_auth_ok()
                and not self.authed()):
            return self.send_json({"error": "forbidden"}, 403)
        if path == "/api/login":
            ip = self.client_ip()
            remaining = login_lock_remaining(ip)
            if remaining > 0:
                return self.send_json(
                    {"error": "尝试次数过多，请 %d 分钟后再试"
                              % max(1, (remaining + 59) // 60)},
                    429, extra={"Retry-After": str(remaining)})
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            pw = d.get("password", "") if isinstance(d, dict) else ""
            if isinstance(pw, str) and pw and verify_password(pw):
                login_record_success(ip)
                tok = session_create(self.headers.get("User-Agent", ""))
                return self.send_json(
                    {"ok": True},
                    extra={"Set-Cookie": self.session_cookie(
                        tok, d.get("base", ""))})
            locked = login_record_failure(ip)
            # progressive delay blunts IP-rotation attacks; the error
            # stays generic either way
            time.sleep(1.0 if locked else 0.5)
            if locked:
                return self.send_json(
                    {"error": "尝试次数过多，请 %d 分钟后再试"
                              % max(1, (locked + 59) // 60)},
                    429, extra={"Retry-After": str(locked)})
            return self.send_json({"error": "密码不对"}, 401)
        if path == "/api/sessions/revoke-others":
            if not self.authed():
                return self.send_json({"error": "unauthorized"}, 401)
            self.read_body()
            n = session_revoke_others(self.session_token())
            return self.send_json({"ok": True, "revoked": n})
        if path == "/api/change-password":
            # Web-session only, by design: an API key (or the upload
            # token, which also bypasses csrf_ok) must never be able
            # to change the login password, so reject those headers
            # outright even alongside a valid session cookie. This
            # endpoint intentionally does not exist under /api/v1.
            if not self.authed():
                return self.send_json({"error": "unauthorized"}, 401)
            if (self.headers.get("Authorization")
                    or self.headers.get("X-API-Key")
                    or self.headers.get("X-Upload-Token")):
                return self.send_json(
                    {"error": "改密码只能在网页登录后操作"}, 403)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            if not isinstance(d, dict):
                return self.send_json({"error": "请求格式不对"}, 400)
            cur = d.get("current_password", "")
            new = d.get("new_password", "")
            confirm = d.get("confirm_password", "")
            if not all(isinstance(x, str)
                       for x in (cur, new, confirm)):
                return self.send_json({"error": "请求格式不对"}, 400)
            if len(new) < PASSWORD_MIN_LEN:
                return self.send_json(
                    {"error": "新密码至少 %d 位" % PASSWORD_MIN_LEN}, 400)
            if len(new) > PASSWORD_MAX_LEN:
                return self.send_json(
                    {"error": "新密码太长（最多 %d 位）"
                              % PASSWORD_MAX_LEN}, 400)
            if new != confirm:
                return self.send_json(
                    {"error": "两次输入的新密码不一致"}, 400)
            if new == cur:
                return self.send_json(
                    {"error": "新密码不能和当前密码相同"}, 400)
            # Wrong-current attempts count toward the same per-IP
            # login guard, so this cannot be used to brute-force the
            # password from a stolen session either.
            ip = self.client_ip()
            remaining = login_lock_remaining(ip)
            if remaining > 0:
                return self.send_json(
                    {"error": "尝试次数过多，请 %d 分钟后再试"
                              % max(1, (remaining + 59) // 60)},
                    429, extra={"Retry-After": str(remaining)})
            result = change_password(cur, new)
            if result == "wrong":
                locked = login_record_failure(ip)
                time.sleep(1.0 if locked else 0.5)
                if locked:
                    return self.send_json(
                        {"error": "尝试次数过多，请 %d 分钟后再试"
                                  % max(1, (locked + 59) // 60)},
                        429, extra={"Retry-After": str(locked)})
                return self.send_json({"error": "当前密码不对"}, 400)
            if result != "ok":
                return self.send_json(
                    {"error": "保存失败，密码未修改"}, 500)
            login_record_success(ip)
            # current session stays logged in; every other device is
            # signed out so a leaked session dies with the old password
            revoked = session_revoke_others(self.session_token())
            return self.send_json({"ok": True, "revoked": revoked})
        m = re.match(r"^/api/packages/([0-9a-f]+)/direct-session$", path)
        if m:
            # Legacy endpoint: decryption key and signed GitHub URLs
            # are no longer sent to the browser (ciphertext links are
            # unviewable). Downloads go through the server-decrypted
            # /direct and ZIP endpoints with login auth.
            if not self.authed():
                return self.send_json({"error": "unauthorized"}, 401)
            self.read_body()
            pkg, items, gone = self.resolve_package(m.group(1))
            if not pkg: return self.send_json({"error": "not found"}, 404)
            files = package_direct_files(pkg, items)
            return self.send_json({
                "package_id": pkg["id"], "files": files, "gone": gone,
                "copy_text": copy_text(pkg)},
                extra={"Cache-Control": "no-store"})
        m = re.match(r"^/api/packages/([0-9a-f]+)/sync-github$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            self.read_body()
            pkg, items, _gone = self.resolve_package(m.group(1))
            if not pkg: return self.send_json({"error": "not found"}, 404)
            if not gh_configured():
                return self.send_json(
                    {"error": "尚未配置 GitHub LFS（设置 → GitHub LFS）"}, 400)
            missing = [i["id"] for i in items
                       if not (i.get("lfs_status") == "done"
                               and (i.get("lfs") or {}).get("encrypted"))]
            job_id = enqueue_lfs(missing, package_id=pkg["id"]) \
                if missing else None
            return self.send_json({"ok": True,
                                   "queued": len(missing),
                                   "job_id": job_id})
        m = re.match(r"^/api/packages/([0-9a-f]+)/sync-quark$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            if not isinstance(d, dict): d = {}
            pkg, items, _gone = self.resolve_package(m.group(1))
            if not pkg: return self.send_json({"error": "not found"}, 404)
            if not qk_configured():
                return self.send_json(
                    {"error": "尚未配置夸克备份，请先去设置里填 OpenList",
                     "configured": False}, 409)
            target_dir = d.get("target_dir")
            if target_dir is not None and not isinstance(target_dir, str):
                return self.send_json({"error": "目标文件夹格式不对"}, 400)
            date_sub = d.get("date_subfolder", True)
            set_def = d.get("set_default", False)
            if not isinstance(date_sub, bool) or \
                    not isinstance(set_def, bool):
                return self.send_json({"error": "同步选项格式不对"}, 400)
            try:
                job_id = qk_sync_selected(
                    [i["id"] for i in items],
                    target_dir=target_dir or None,
                    date_subfolder=date_sub, set_default=set_def,
                    package_id=pkg["id"])
            except LfsError as e:
                return self.send_json({"error": str(e)}, 400)
            return self.send_json(
                {"ok": True, "started": bool(job_id),
                 "job_id": job_id, "total": len(items),
                 **qk_status()},
                202 if job_id else 200)
        m = re.match(r"^/api/packages/([0-9a-f]+)/prepare$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            self.read_body()
            pkg, items, gone = self.resolve_package(m.group(1))
            if not pkg: return self.send_json({"error": "not found"}, 404)
            if gone:
                return self.send_json({"error": "发布包里有 %d 张图片已不在图库"
                                       "（可能已删除），无法打包下载" % gone}, 422)
            kind = (urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query).get("kind")
                or ["all"])[0]
            if kind not in PKG_KINDS:
                return self.send_json({"error": "kind 不对"}, 400)
            if kind == "split" and not package_split_count(
                    pkg, {i["id"]: i for i in items}):
                return self.send_json(
                    {"error": "这个发布包没有 16:9 分割图"}, 422)
            st = package_build_state(pkg, items, start=True, kind=kind)
            return self.send_json(package_build_public(st))
        if path == "/api/shares":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            if not isinstance(d, dict):
                return self.send_json({"error": "请求格式不对"}, 400)
            days = d.get("days", 7)
            if isinstance(days, bool) or days not in SHARE_DAYS:
                return self.send_json(
                    {"error": "有效期只能选 1 / 7 / 30 天"}, 400)
            ids, err = validate_collection_ids(self, d.get("image_ids"))
            if err:
                return self.send_json({"error": err[1]}, err[0])
            share, token = create_share(
                "collection", ids, days, bool(d.get("allow_download")))
            return self.send_json(
                {"ok": True, "share": share_public(share),
                 "token": token, "path": "s/" + token})
        m = re.match(r"^/api/packages/([0-9a-f]+)/shares$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            if not isinstance(d, dict):
                return self.send_json({"error": "请求格式不对"}, 400)
            days = d.get("days", 7)
            if isinstance(days, bool) or days not in SHARE_DAYS:
                return self.send_json(
                    {"error": "有效期只能选 1 / 7 / 30 天"}, 400)
            pkg, items, gone = self.resolve_package(m.group(1))
            if not pkg:
                return self.send_json({"error": "发布包不存在"}, 404)
            token = secrets.token_urlsafe(32)
            now = int(time.time())
            share = {"id": secrets.token_hex(8),
                     "token_hash": share_token_hash(token),
                     "kind": "package", "package_id": pkg["id"],
                     "created_at": now,
                     "expires_at": now + int(days) * 86400,
                     "allow_download": bool(d.get("allow_download", False))}
            with SHARES_LOCK:
                shares = load_shares()
                while any(x["id"] == share["id"] for x in shares):
                    share["id"] = secrets.token_hex(8)
                shares.append(share); save_shares(shares)
            public = {k: share[k] for k in
                      ("id", "kind", "package_id", "created_at",
                       "expires_at", "allow_download")}
            return self.send_json({"ok": True, "share": public,
                                   "token": token, "path": "s/" + token})
        m = re.match(r"^/api/images/([^/]+)/shares$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            if not isinstance(d, dict):
                return self.send_json({"error": "请求格式不对"}, 400)
            days = d.get("days", 7)
            if isinstance(days, bool) or days not in SHARE_DAYS:
                return self.send_json(
                    {"error": "有效期只能选 1 / 7 / 30 天"}, 400)
            item = self.find_item(m.group(1))
            if not item or item.get("deleted_at"):
                return self.send_json({"error": "图片不存在"}, 404)
            token = secrets.token_urlsafe(32)
            now = int(time.time())
            share = {"id": secrets.token_hex(8),
                     "token_hash": share_token_hash(token),
                     "image_id": item["id"], "created_at": now,
                     "expires_at": now + int(days) * 86400,
                     "allow_download": bool(d.get("allow_download", False))}
            with SHARES_LOCK:
                shares = load_shares()
                while any(x["id"] == share["id"] for x in shares):
                    share["id"] = secrets.token_hex(8)
                shares.append(share); save_shares(shares)
            public = {k: share[k] for k in
                      ("id", "image_id", "created_at", "expires_at",
                       "allow_download")}
            # plaintext token appears only in this creation response
            return self.send_json({"ok": True, "share": public,
                                   "token": token, "path": "s/" + token})
        if path == "/api/api-keys":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            if not isinstance(d, dict): d = {}
            rec, plain = create_api_key(str(d.get("name", "")),
                                        d.get("scope", "read"))
            # plaintext key appears only in this creation response
            return self.send_json({"ok": True, "key": plain,
                                   "record": api_key_public(rec)})
        if path == "/api/prompt-favs":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            prompt = str(d.get("prompt", "")).strip()
            if not prompt: return self.send_json({"error": "empty"}, 400)
            with INDEX_LOCK:
                favs = load_prompt_favs()
                if prompt in favs: favs.remove(prompt); on = False
                else: favs.insert(0, prompt); on = True
                save_prompt_favs(favs)
            return self.send_json({"ok": True, "favorite": on, "favorites": favs})
        if path == "/api/favorite-groups":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            if not isinstance(d, dict):
                return self.send_json({"error": "请求格式不对"}, 400)
            group, err = create_favorite_group(d.get("name"))
            if err == "duplicate":
                return self.send_json({"error": "已有同名分组"}, 409)
            if err == "too_long":
                return self.send_json(
                    {"error": "分组名最多 %d 个字符"
                              % FAV_GROUP_NAME_MAX}, 400)
            if err:
                return self.send_json({"error": "分组名不能为空"}, 400)
            return self.send_json(
                {"ok": True, "group": fav_group_public(group, [])}, 201)
        m = re.match(r"^/api/favorite-groups/([0-9a-f]+)/images$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            if not isinstance(d, dict):
                return self.send_json({"error": "请求格式不对"}, 400)
            ids = d.get("image_ids")
            if not isinstance(ids, list) or not ids or \
                    not all(isinstance(i, str) and i.strip()
                            for i in ids):
                return self.send_json(
                    {"error": "image_ids 不能为空"}, 400)
            result = fav_group_batch_images(m.group(1), ids, add=True)
            if result is None:
                return self.send_json({"error": "分组不存在"}, 404)
            group, updated, changed, missing, items = result
            return self.send_json({
                "ok": True, "group": fav_group_public(group, items),
                "updated": len(updated), "ids": updated,
                "missing": missing})
        if path == "/api/logout":
            self.read_body()
            # server-side revocation: the cookie value is useless after
            # this even if copied; clear both entry-point paths
            session_revoke(self.session_token())
            secure = "; Secure" if self.request_is_https() else ""
            clear = ["gallery_session=; Path=%s; HttpOnly; SameSite=Lax; "
                     "Max-Age=0%s" % (p, secure) for p in ("/", "/gallery/")]
            return self.send_json({"ok": True},
                                  extra={"Set-Cookie": clear})
        if path in ("/api/batch/delete", "/api/batch/zip",
                    "/api/batch/patch"):
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try:
                _bd = json.loads(self.read_body() or b"{}")
                ids = _bd.get("ids", [])
                batch_clean = bool(_bd.get("clean"))
            except Exception:
                ids = []; batch_clean = False
            if path == "/api/batch/patch":
                # web batch favorite/rating (whitelist; same validation
                # and apply rules as single PATCH / API batch-patch)
                patch = {k: _bd[k] for k in ("favorite", "rating", "evaluation", "note", "rejected")
                         if k in _bd}
                if not patch:
                    return self.send_json(
                        {"error": "favorite, rating, evaluation, note or rejected required"}, 400)
                clean, err = validate_image_patch(patch)
                if err:
                    return self.send_json({"error": err}, 400)
                with INDEX_LOCK:
                    items = load_json(INDEX, [])
                    updated = 0
                    for i in items:
                        if i["id"] in ids and not i.get("deleted_at"):
                            apply_image_patch(i, clean); updated += 1
                    if updated: save_index(items)
                return self.send_json({"ok": True, "updated": updated})
            if path == "/api/batch/delete":
                with INDEX_LOCK:
                    items = load_json(INDEX, [])
                    removed = 0
                    for i in items:
                        if i["id"] in ids and trash_item(i): removed += 1
                    save_index(items)
                return self.send_json({"ok": True, "removed": removed, "trashed": True})
            items = [i for i in load_json(INDEX, []) if i["id"] in ids and not i.get("deleted_at")]
            buf = io.BytesIO(); used = {}
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
                for i in items:
                    try: fp = ensure_original_path(i)
                    except Exception: fp = None
                    if not fp or not os.path.isfile(fp): continue
                    name = i["original_name"] or (i["id"] + os.path.splitext(fp)[1])
                    if batch_clean:
                        name = clean_download_name(name)
                    if name in used:
                        stem, ext = os.path.splitext(name)
                        used[name] += 1; name = f"{stem}_{used[name]}{ext}"
                    else:
                        used[name] = 1
                    if batch_clean:
                        with open(fp, "rb") as _f:
                            z.writestr(name, strip_export_metadata(
                                _f.read()))
                    else:
                        z.write(fp, name)
            data = buf.getvalue()
            self.send_response(200); self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % (
                                 "gallery-clean.zip" if batch_clean
                                 else "gallery.zip"))
            self.end_headers(); self.wfile.write(data); return
        m = re.match(r"^/api/trash/([0-9a-f]+)/restore$", path)
        if m or path == "/api/trash/empty":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            self.read_body()
            with INDEX_LOCK:
                items = load_json(INDEX, [])
                if path == "/api/trash/empty":
                    n = 0; keep = []
                    for i in items:
                        if i.get("deleted_at"): purge_item(i); n += 1
                        else: keep.append(i)
                    save_index(keep)
                    return self.send_json({"ok": True, "purged": n})
                item = next((i for i in items if i["id"] == m.group(1)), None)
                if not item or not restore_item(item):
                    return self.send_json({"error": "not found"}, 404)
                save_index(items)
            return self.send_json({"ok": True, "item": item})
        if path == "/api/backup/status":
            if not self.token_ok(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            status = {"at": int(d.get("at") or time.time()),
                      "ok": bool(d.get("ok")), "files": int(d.get("files") or 0),
                      "bytes": int(d.get("bytes") or 0),
                      "error": str(d.get("error", ""))[:300]}
            tmp = BACKUP_STATUS + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f: json.dump(status, f)
            os.replace(tmp, BACKUP_STATUS)
            return self.send_json({"ok": True})
        if path == "/api/packages/cleanup-old":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            self.read_body()
            cutoff = time.time() - 30 * 86400
            with INDEX_LOCK:
                pkgs = load_json(PKG_INDEX, []); keep, n, freed = [], 0, 0
                for pkg in pkgs:
                    ts = pkg.get("published_at") or pkg.get("created_at", 0)
                    if pkg.get("status") == "published" and ts < cutoff:
                        zp = os.path.join(PACKAGES, pkg["id"] + ".zip")
                        try: freed += os.path.getsize(zp); os.remove(zp)
                        except OSError: pass
                        n += 1
                    else: keep.append(pkg)
                save_packages(keep)
            return self.send_json({"ok": True, "removed": n, "freed": freed})
        if path == "/api/refresh":
            # manual "pull new images now" from the UI (login + CSRF
            # already enforced by do_POST); dedupe + cooldown here
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            self.read_body()
            now = int(time.time())
            with REFRESH_LOCK:
                st = load_refresh()
                pub = refresh_public(st)
                if pub["pending"] and not pub["stale"]:
                    return self.send_json({**pub, "deduped": True})
                if pub["cooldown_left"] > 0:
                    return self.send_json({**pub, "cooldown": True})
                st = {"status": "requested", "requested_at": now,
                      "started_at": 0, "finished_at": 0, "added": 0,
                      "sources": []}
                save_refresh(st)
            return self.send_json(refresh_public(st))
        if path == "/api/refresh/report":
            # puller daemon reports running/done/error (upload token)
            if not self.token_ok():
                return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            now = int(time.time())
            with REFRESH_LOCK:
                st = load_refresh()
                status = d.get("status")
                if status == "running":
                    st["status"] = "running"; st["started_at"] = now
                elif status in ("done", "error"):
                    st["status"] = status; st["finished_at"] = now
                    try: st["added"] = max(0, int(d.get("added") or 0))
                    except Exception: st["added"] = 0
                    srcs = []
                    for x in (d.get("sources") or [])[:20]:
                        if isinstance(x, dict):
                            srcs.append({
                                "name": str(x.get("name") or "")[:60],
                                "status": "ok" if x.get("status") == "ok" else "error",
                                "added": max(0, int(x.get("added") or 0))
                                if str(x.get("added") or "0").isdigit() else 0})
                    st["sources"] = srcs
                save_refresh(st)
            return self.send_json(refresh_public(st))
        if path == "/api/sources/discover/dismiss":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            url = _candidate_url(d.get("url", ""))
            with INDEX_LOCK:
                cands = load_candidates()
                for c in cands:
                    if c.get("url") == url: c["dismissed"] = True
                save_candidates(cands)
            return self.send_json({"ok": True,
                                   "candidates": candidates_public()})
        if path == "/api/sources":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            url = normalize_source_url(d.get("url", ""))
            if not url:
                return self.send_json({"error": "链接格式不对，请粘贴完整的 notebook 链接"}, 400)
            with INDEX_LOCK:
                sources = load_sources()
                existing = next((s for s in sources if s["url"] == url), None)
                if existing:
                    return self.send_json({"ok": True, "existed": True, "source": existing})
                src = {"id": secrets.token_hex(6),
                       "name": (d.get("name") or "").strip() or default_source_name(url),
                       "url": url, "enabled": True, "status": "unknown",
                       "last_ok_at": None, "last_check_at": None, "last_error": "",
                       "pulled_count": 0, "created_at": int(time.time())}
                sources.append(src); save_sources(sources)
            return self.send_json({"ok": True, "source": src})
        if path == "/api/sources/status":
            # puller reports per-source connectivity after each cycle
            if not (self.authed() or self.token_ok()):
                return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            now = int(time.time())
            with INDEX_LOCK:
                sources = load_sources()
                for res in d.get("results", []):
                    src = next((s for s in sources
                                if s["id"] == res.get("id") or s["url"] == res.get("url")), None)
                    if not src: continue
                    src["last_check_at"] = int(res.get("checked_at") or now)
                    if res.get("status") == "ok":
                        src["status"] = "ok"; src["last_error"] = ""
                        src["last_ok_at"] = int(res.get("last_ok_at") or now)
                    elif res.get("status") == "error":
                        src["status"] = "error"
                        src["last_error"] = str(res.get("error", ""))[:200]
                    delta = res.get("pulled_delta") or 0
                    if isinstance(delta, int) and delta > 0:
                        src["pulled_count"] = src.get("pulled_count", 0) + delta
                save_sources(sources)
            return self.send_json({"ok": True, "sources": sources})
        if path in ("/api/github/settings", "/api/github/test",
                    "/api/github/migrate", "/api/github/cleanup-local"):
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            if path == "/api/github/settings":
                cur = gh_settings()
                owner = (d.get("owner") or cur["owner"]).strip()
                repo = (d.get("repo") or cur["repo"]).strip()
                branch = (d.get("branch") or cur["branch"]).strip() or "main"
                if d.get("clear_token"): token = ""
                elif (d.get("token") or "").strip(): token = d["token"].strip()
                else: token = cur["token"]
                if not re.match(r"^[A-Za-z0-9_.-]+$", owner) or not re.match(r"^[A-Za-z0-9_.-]+$", repo):
                    return self.send_json({"error": "owner/repo 格式不对"}, 400)
                save_gh_settings(owner, repo, branch, token)
                return self.send_json({"ok": True, **gh_status()})
            if not gh_configured():
                return self.send_json({"error": "尚未配置 GitHub LFS：请先填仓库和 PAT"}, 400)
            if path == "/api/github/test":
                cfg = gh_settings()
                try:
                    repo = gh_api("GET", "/repos/%s/%s" % (cfg["owner"], cfg["repo"]))
                except LfsError as e:
                    return self.send_json({"error": str(e)}, 422)
                return self.send_json({"ok": True, "private": bool(repo.get("private")),
                                       "default_branch": repo.get("default_branch", ""),
                                       "warning": "" if repo.get("private") else "警告：该仓库不是私有仓库，原图会公开！请改用私有仓库。"})
            if path == "/api/github/migrate":
                job_id = enqueue_lfs()
                return self.send_json({"ok": True,
                                       "started": bool(job_id),
                                       "job_id": job_id,
                                       **gh_status()})
            # cleanup-local: destructive, needs explicit confirmation
            if not d.get("confirm"):
                return self.send_json({"error": "清理本地原图需要二次确认"}, 400)
            n, freed = cleanup_local_originals()
            return self.send_json({"ok": True, "cleaned": n, "freed": freed, **gh_status()})
        if path in ("/api/filebase/settings", "/api/filebase/test",
                    "/api/filebase/sync", "/api/tigris/settings",
                    "/api/tigris/test", "/api/tigris/sync"):
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            prov = path.split("/")[2]
            label = S3_PROVIDERS[prov]["label"]
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            if path.endswith("/settings"):
                cur = s3_settings(prov)
                access = (d.get("access_key") or "").strip() or cur["access_key"]
                if d.get("clear_secret"): secret = ""
                elif (d.get("secret_key") or "").strip():
                    secret = d["secret_key"].strip()
                else: secret = cur["secret_key"]
                bucket = (d.get("bucket") or cur["bucket"]).strip()
                endpoint = (d.get("endpoint") or cur["endpoint"]).strip()
                if not re.match(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", bucket):
                    return self.send_json({"error": "bucket 名称格式不对"}, 400)
                if not re.match(r"^https://", endpoint):
                    return self.send_json({"error": "endpoint 需以 https:// 开头"}, 400)
                save_s3_settings(prov, access, secret, bucket, endpoint)
                return self.send_json({"ok": True, **s3_status(prov)})
            if not s3_configured(prov):
                return self.send_json(
                    {"error": "尚未配置 %s：请先填 Access Key 和 Secret Key" % label}, 400)
            if path.endswith("/test"):
                try: s3_test(prov)
                except LfsError as e:
                    return self.send_json({"error": str(e)}, 422)
                return self.send_json({"ok": True, **s3_status(prov)})
            if not gh_configured():
                return self.send_json(
                    {"error": "GitHub LFS 未配置，无法读取密文"}, 400)
            started = s3_sync_all(prov)
            return self.send_json({"ok": True, "started": started,
                                   **s3_status(prov)})
        if path in ("/api/quark/settings", "/api/quark/test",
                    "/api/quark/sync", "/api/quark/list",
                    "/api/quark/mkdir"):
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            if not isinstance(d, dict): d = {}
            if path == "/api/quark/settings":
                cur = qk_settings()
                base_url = (d.get("base_url") or cur["base_url"]).strip()
                username = (d.get("username") or cur["username"]).strip()
                if d.get("clear_secret"):
                    password, token = "", ""
                else:
                    password = (d.get("password") or "").strip() \
                        or cur["password"]
                    token = (d.get("token") or "").strip() or cur["token"]
                remote_dir = (d.get("remote_dir")
                              or cur["remote_dir"]).strip()
                try:
                    save_qk_settings(base_url, username, password,
                                     token, remote_dir)
                except LfsError as e:
                    return self.send_json({"error": str(e)}, 400)
                return self.send_json({"ok": True, **qk_status()})
            if not qk_configured():
                return self.send_json(
                    {"error": "尚未配置夸克备份：请先在设置里填 OpenList 地址和账号",
                     "configured": False}, 400)
            if path == "/api/quark/list":
                # read-only browsing for the destination picker
                try:
                    return self.send_json(
                        {"ok": True, **qk_list_folders(d.get("path"))})
                except LfsError as e:
                    msg = str(e)
                    code = 400 if ("格式" in msg or "不能包含" in msg
                                   or "太长" in msg) else 422
                    return self.send_json({"error": msg}, code)
            if path == "/api/quark/mkdir":
                # explicit user action in the picker only
                try:
                    # validate before any upstream write
                    qk_sanitize_remote_path(d.get("path"), default="/")
                    qk_validate_folder_name(d.get("name"))
                except LfsError as e:
                    return self.send_json({"error": str(e)}, 400)
                try:
                    return self.send_json(
                        {"ok": True, **qk_mkdir(d.get("path"),
                                                d.get("name"))})
                except LfsError as e:
                    return self.send_json({"error": str(e)}, 422)
            if path == "/api/quark/test":
                try: extra = qk_test()
                except LfsError as e:
                    return self.send_json({"error": str(e)}, 422)
                return self.send_json({"ok": True, **extra, **qk_status()})
            # manual sync of the multi-selected images only
            ids = d.get("image_ids") or d.get("ids") or []
            if not isinstance(ids, list) or not ids:
                return self.send_json(
                    {"error": "请先在图库里多选要同步的图片"}, 400)
            if len(ids) > 500:
                return self.send_json(
                    {"error": "一次最多同步 500 张，请分批选择"}, 400)
            if not all(isinstance(i, str) and re.match(
                    r"^[A-Za-z0-9_-]{1,64}$", i) for i in ids):
                return self.send_json({"error": "图片 id 格式不对"}, 400)
            target_dir = d.get("target_dir")
            if target_dir is not None and not isinstance(target_dir, str):
                return self.send_json({"error": "目标文件夹格式不对"}, 400)
            date_sub = d.get("date_subfolder", True)
            set_def = d.get("set_default", False)
            if not isinstance(date_sub, bool) or \
                    not isinstance(set_def, bool):
                return self.send_json({"error": "同步选项格式不对"}, 400)
            try:
                job_id = qk_sync_selected(
                    ids, target_dir=target_dir or None,
                    date_subfolder=date_sub, set_default=set_def,
                    package_id=(d.get("package_id")
                                if isinstance(d.get("package_id"), str)
                                else ""))
            except LfsError as e:
                return self.send_json({"error": str(e)}, 400)
            return self.send_json({"ok": True,
                                   "started": bool(job_id),
                                   "job_id": job_id,
                                   **qk_status()})
        if path == "/api/ai/settings":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            cur = ai_settings()
            base = (d.get("base_url") or cur["base_url"]).strip()
            model = (d.get("model") or cur["model"]).strip()
            if d.get("clear_key"): key = ""
            elif (d.get("api_key") or "").strip(): key = d["api_key"].strip()
            else: key = cur["api_key"]
            if base and not re.match(r"^https?://", base):
                return self.send_json({"error": "Base URL 需以 http(s):// 开头"}, 400)
            style = cur["style"]
            if isinstance(d.get("style"), dict):
                for k in DEFAULT_STYLE:
                    if isinstance(d["style"].get(k), str):
                        style[k] = d["style"][k][:1000]
            extra = {}
            for k in ("ai_auto_tag", "semantic_enabled"):
                if k in d:
                    if not isinstance(d[k], bool):
                        return self.send_json(
                            {"error": k + " 必须是布尔值"}, 400)
                    extra[k] = d[k]
            if "embedding_model" in d:
                if not isinstance(d["embedding_model"], str) or \
                        len(d["embedding_model"]) > 100:
                    return self.send_json(
                        {"error": "embedding_model 格式不对"}, 400)
                extra["embedding_model"] = d["embedding_model"]
            if "semantic_base_url" in d:
                if not isinstance(d["semantic_base_url"], str) or len(d["semantic_base_url"]) > 300:
                    return self.send_json({"error": "semantic_base_url 格式不对"}, 400)
                sb = d["semantic_base_url"].strip()
                if sb and not re.match(r"^https?://", sb):
                    return self.send_json({"error": "语义服务地址需以 http(s):// 开头"}, 400)
                extra["semantic_base_url"] = sb
            if isinstance(d.get("semantic_api_key"), str):
                extra["semantic_api_key"] = d["semantic_api_key"]
            if d.get("clear_semantic_key"):
                extra["clear_semantic_key"] = True
            save_ai_settings(base, model, key, style, extra)
            return self.send_json({"ok": True, "configured": bool(key)})
        m = re.match(r"^/api/packages/([0-9a-f]+)/candidates$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            self.read_body()
            with INDEX_LOCK:
                pkg = next((p for p in load_json(PKG_INDEX, [])
                            if p["id"] == m.group(1)), None)
                if not pkg: return self.send_json({"error": "not found"}, 404)
                all_items = {i["id"]: i for i in load_json(INDEX, [])
                             if not i.get("deleted_at")}
                items = [all_items[i] for i in pkg["image_ids"] if i in all_items]
                if not items: return self.send_json({"error": "所选图片不存在"}, 400)
            # AI call outside the lock; any failure (incl. no key) falls
            # back to 3 template candidates instead of erroring out
            try:
                candidates = ai_candidates(items)
                return self.send_json({"ok": True, "source": "ai",
                                       "note": "AI 已生成 3 篇候选文案",
                                       "candidates": candidates})
            except RuntimeError as e:
                return self.send_json({"ok": True, "source": "template",
                                       "note": "模板兜底：%s" % e,
                                       "candidates": template_candidates(items)})
        if path == "/api/packages" or re.match(r"^/api/packages/[0-9a-f]+/regenerate$", path):
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = {}
            use_template = bool(d.get("template"))
            regen_id = path.split("/")[3] if path.endswith("/regenerate") else None
            with INDEX_LOCK:
                pkgs = load_json(PKG_INDEX, [])
                if regen_id:
                    pkg = next((p for p in pkgs if p["id"] == regen_id), None)
                    if not pkg: return self.send_json({"error": "not found"}, 404)
                    ids = pkg["image_ids"]
                else:
                    ids = d.get("ids", [])
                    pkg = None
                all_items = {i["id"]: i for i in load_json(INDEX, []) if not i.get("deleted_at")}
                items = [all_items[i] for i in ids if i in all_items]
                if not items: return self.send_json({"error": "所选图片不存在"}, 400)
            # AI call outside the lock (can take seconds)
            source, copy = "template", None
            if not use_template:
                try:
                    copy = ai_copy(items); source = "ai"
                except RuntimeError as e:
                    # 422 not 502: Cloudflare replaces origin 502 bodies
                    return self.send_json({"error": str(e), "can_template": True}, 422)
            if copy is None: copy = template_copy(items)
            with INDEX_LOCK:
                pkgs = load_json(PKG_INDEX, [])
                if regen_id:
                    pkg = next((p for p in pkgs if p["id"] == regen_id), None)
                    if not pkg: return self.send_json({"error": "not found"}, 404)
                    pkg.update(copy); pkg["source"] = source
                else:
                    pkg = {"id": secrets.token_hex(8), "created_at": int(time.time()),
                           "image_ids": [i["id"] for i in items], "status": "pending",
                           "source": source, **copy}
                    pkgs.append(pkg)
                # lazy: store only refs + copy; ZIP is built on download
                pkg["missing"] = len(pkg["image_ids"]) - len(items)
                drop_legacy_package_zip(pkg["id"])
                save_packages(pkgs)
            return self.send_json({"ok": True, "package": pkg,
                                   "note": "模板文案（未用 AI）" if source == "template" else "AI 文案已生成"})
        if path == "/api/edit":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            try:
                return self.send_json({"job": edit_tools.submit(d)}, 202)
            except edit_tools.EditError as e:
                body = {"error": str(e)}
                if e.missing: body["missing"] = e.missing
                return self.send_json(body, e.status)
        if path == "/api/jobs" or re.match(
                r"^/api/images/[0-9a-f]+/(replicate|variant)$", path) or \
                re.match(r"^/api/jobs/[0-9a-f]+/(cancel|retry)$", path):
            if not self.write_auth_ok():
                # a read key gets 403, no credentials at all 401
                if self.api_key_record() is not None:
                    return self.send_json(
                        {"error": "只读 Key 不能提交任务"}, 403)
                return self.send_json({"error": "unauthorized"}, 401)
            m = re.match(r"^/api/jobs/([0-9a-f]+)/(cancel|retry)$", path)
            if m:
                self.read_body()
                if m.group(2) == "cancel":
                    job = cancel_job(m.group(1))
                    if not job:
                        return self.send_json({"error": "not found"}, 404)
                    return self.send_json({"job": job_public(job)})
                job, err, status = retry_job(m.group(1))
                if err: return self.send_json({"error": err}, status)
                return self.send_json({"job": job_public(job)}, status)
            try: body = json.loads(self.read_body() or b"{}")
            except Exception: body = None
            if not isinstance(body, dict):
                return self.send_json({"error": "invalid JSON"}, 400)
            m = re.match(r"^/api/images/([0-9a-f]+)/(replicate|variant)$",
                         path)
            if m:
                job_type, source_image_id = m.group(2), m.group(1)
            else:
                job_type = body.get("type")
                source_image_id = body.get("source_image_id") or \
                    body.get("image_id")
                if job_type not in ("replicate", "variant"):
                    return self.send_json(
                        {"error": "type 必须是 replicate 或 variant"}, 400)
                if not isinstance(source_image_id, str) or \
                        not source_image_id:
                    return self.send_json(
                        {"error": "source_image_id 必填"}, 400)
            job, err, status = create_replicate_job(
                job_type, source_image_id, body)
            if err: return self.send_json({"error": err}, status)
            return self.send_json({"job": job_public(job)}, status)
        m = re.match(r"^/api/images/([0-9a-f]+)/ai-tag$", path)
        if m:
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            self.read_body()
            try:
                item, summary = ai_tag_one(m.group(1))
            except ai_tagging.AiTagError as e:
                code = 404 if str(e) == "图片不存在" else 422
                return self.send_json({"error": str(e)}, code)
            return self.send_json({"ok": True, "item": item, **summary})
        if path == "/api/ai-tag/batch":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try:
                d = json.loads(self.read_body() or b"{}")
            except Exception:
                d = None
            if not isinstance(d, dict):
                return self.send_json({"error": "请求格式不对"}, 400)
            ids, err = validate_batch_ids(d, ())
            if err:
                return self.send_json({"error": err}, 400)
            if len(ids) > ai_tagging.BATCH_CAP:
                return self.send_json(
                    {"error": "一次最多 AI 打标 %d 张，请分批选择"
                     % ai_tagging.BATCH_CAP}, 400)
            if not ai_tagging.configured(ai_settings()):
                return self.send_json(
                    {"error": "尚未配置 AI 服务商，请先到设置 → "
                     "AI 文案里填写 Base URL、模型名和 API Key"}, 422)
            job = ai_tag_batch_start(ids)
            return self.send_json({"ok": True, "job_id": job.get("id"),
                                   "total": len(ids)}, 202)
        if path == "/api/semantic/search":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            try:
                d = json.loads(self.read_body() or b"{}")
            except Exception:
                d = None
            if not isinstance(d, dict):
                return self.send_json({"error": "请求格式不对"}, 400)
            query, image_id = d.get("query"), d.get("image_id")
            if bool(isinstance(query, str) and query.strip()) == \
                    bool(isinstance(image_id, str) and image_id.strip()):
                return self.send_json(
                    {"error": "query 和 image_id 需且只能填一个"}, 400)
            limit = d.get("limit", 60)
            if isinstance(limit, bool) or not isinstance(limit, int) \
                    or not 1 <= limit <= 200:
                return self.send_json(
                    {"error": "limit 必须是 1-200 的整数"}, 400)
            try:
                hits = semantic_search(
                    query=query.strip() if isinstance(query, str) else None,
                    image_id=image_id, limit=limit)
            except semantic_mod.SemanticError as e:
                code = 404 if str(e) == "图片不存在" else 422
                return self.send_json({"error": str(e)}, code)
            return self.send_json({"ok": True, "results": [
                {"item": h["item"], "score": h["score"]}
                for h in hits]})
        if path == "/api/semantic/rebuild":
            if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
            self.read_body()
            if not semantic_provider().configured():
                return self.send_json(
                    {"error": semantic_status()["hint"]}, 422)
            job, started = semantic_rebuild_start()
            return self.send_json(
                {"ok": True, "started": started,
                 "job_id": job.get("id") if job else None},
                202 if started else 200)
        if path == "/api/upload":
            body = self.read_body()
            fields, files = parse_multipart(body, self.headers.get("Content-Type", ""))
            if not (self.authed() or self.token_ok(fields.get("token", ""))):
                return self.send_json({"error": "unauthorized"}, 401)
            note_upload_origin(self, fields)
            if "file" not in files: return self.send_json({"error": "no file"}, 400)
            orig, data = files["file"]
            if not data: return self.send_json({"error": "empty"}, 400)
            item, dup, restored = ingest_image(orig, data, fields)
            if dup:
                return self.send_json({"ok": True, "duplicate": True,
                                       "restored_from_trash": restored,
                                       "item": item})
            return self.send_json({"ok": True, "item": item})
        self.send_json({"error": "not found"}, 404)

    def do_PUT(self):
        if not self.csrf_ok():
            return self.send_json({"error": "forbidden"}, 403)
        if not self.authed():
            return self.send_json({"error": "unauthorized"}, 401)
        path = urllib.parse.urlparse(self.path).path
        if path != "/api/preferences":
            return self.send_json({"error": "not found"}, 404)
        try: d = json.loads(self.read_body() or b"{}")
        except Exception: d = {}
        if not isinstance(d, dict): d = {}
        cur = load_preferences()
        theme = d.get("theme", cur["theme"] or "system")
        density = d.get("density", cur["density"] or "comfortable")
        try:
            return self.send_json(save_preferences(theme, density))
        except ValueError:
            return self.send_json({"error": "偏好值不对"}, 400)

    def do_DELETE(self):
        if self.handle_api_v1("DELETE"): return
        if not self.csrf_ok():
            return self.send_json({"error": "forbidden"}, 403)
        if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
        m = re.match(r"^/api/favorite-groups/([0-9a-f]+)/images$",
                     urllib.parse.urlparse(self.path).path)
        if m:
            try: d = json.loads(self.read_body() or b"{}")
            except Exception: d = None
            if not isinstance(d, dict):
                return self.send_json({"error": "请求格式不对"}, 400)
            ids = d.get("image_ids")
            if not isinstance(ids, list) or not ids or \
                    not all(isinstance(i, str) and i.strip()
                            for i in ids):
                return self.send_json(
                    {"error": "image_ids 不能为空"}, 400)
            result = fav_group_batch_images(m.group(1), ids, add=False)
            if result is None:
                return self.send_json({"error": "分组不存在"}, 404)
            group, updated, changed, missing, items = result
            return self.send_json({
                "ok": True, "group": fav_group_public(group, items),
                "updated": len(updated), "ids": updated,
                "missing": missing})
        m = re.match(r"^/api/favorite-groups/([0-9a-f]+)$",
                     urllib.parse.urlparse(self.path).path)
        if m:
            self.read_body()
            removed = delete_favorite_group(m.group(1))
            if removed is None:
                return self.send_json({"error": "分组不存在"}, 404)
            return self.send_json({"ok": True, "deleted": True,
                                   "removed_from": removed})
        m = re.match(r"^/api/api-keys/([0-9a-f]+)$", urllib.parse.urlparse(self.path).path)
        if m:
            with API_KEYS_LOCK:
                keys = load_api_keys()
                keep = [k for k in keys if k["id"] != m.group(1)]
                if len(keep) == len(keys):
                    return self.send_json({"error": "not found"}, 404)
                save_api_keys(keep)
            return self.send_json({"ok": True})
        m = re.match(r"^/api/shares/([0-9a-f]+)$", urllib.parse.urlparse(self.path).path)
        if m:
            with SHARES_LOCK:
                shares = load_shares()
                keep = [x for x in shares if x["id"] != m.group(1)]
                if len(keep) == len(shares):
                    return self.send_json({"error": "not found"}, 404)
                save_shares(keep)
            return self.send_json({"ok": True})
        m = re.match(r"^/api/sources/([0-9a-f]+)$", urllib.parse.urlparse(self.path).path)
        if m:
            with INDEX_LOCK:
                save_sources([s for s in load_sources() if s["id"] != m.group(1)])
            return self.send_json({"ok": True})
        m = re.match(r"^/api/packages/([0-9a-f]+)$", urllib.parse.urlparse(self.path).path)
        if m:
            with INDEX_LOCK:
                pkgs = load_json(PKG_INDEX, [])
                save_packages([p for p in pkgs if p["id"] != m.group(1)])
                try: os.remove(os.path.join(PACKAGES, m.group(1) + ".zip"))
                except OSError: pass
            return self.send_json({"ok": True})
        m = re.match(r"^/api/trash/([0-9a-f]+)$", urllib.parse.urlparse(self.path).path)
        if m:
            with INDEX_LOCK:
                items = load_json(INDEX, [])
                item = next((i for i in items if i["id"] == m.group(1) and i.get("deleted_at")), None)
                if item:
                    purge_item(item)
                    save_index([i for i in items if i["id"] != m.group(1)])
            return self.send_json({"ok": True, "purged": bool(item)})
        iid = urllib.parse.urlparse(self.path).path.replace("/api/images/", "")
        with INDEX_LOCK:
            items = load_json(INDEX, [])
            item = next((i for i in items if i["id"] == iid), None)
            if item and trash_item(item): save_index(items)
        self.send_json({"ok": True, "trashed": True})

    def do_PATCH(self):
        if self.handle_api_v1("PATCH"): return
        if not self.csrf_ok():
            return self.send_json({"error": "forbidden"}, 403)
        if not self.authed(): return self.send_json({"error": "unauthorized"}, 401)
        try: patch = json.loads(self.read_body() or b"{}")
        except Exception: patch = {}
        m = re.match(r"^/api/favorite-groups/([0-9a-f]+)$",
                     urllib.parse.urlparse(self.path).path)
        if m:
            if "name" not in patch and "order" not in patch:
                return self.send_json(
                    {"error": "需要 name 或 order"}, 400)
            order = patch.get("order")
            if "order" in patch and (isinstance(order, bool)
                                     or not isinstance(order, int)):
                return self.send_json(
                    {"error": "order 必须是整数"}, 400)
            group, err = rename_favorite_group(
                m.group(1),
                name=patch.get("name") if "name" in patch else None,
                order=order if "order" in patch else None)
            if err == "duplicate":
                return self.send_json({"error": "已有同名分组"}, 409)
            if err == "too_long":
                return self.send_json(
                    {"error": "分组名最多 %d 个字符"
                              % FAV_GROUP_NAME_MAX}, 400)
            if err:
                return self.send_json({"error": "分组名不能为空"}, 400)
            if not group:
                return self.send_json({"error": "分组不存在"}, 404)
            return self.send_json({
                "ok": True,
                "group": fav_group_public(group, load_json(INDEX, []))})
        m = re.match(r"^/api/sources/([0-9a-f]+)$", urllib.parse.urlparse(self.path).path)
        if m:
            with INDEX_LOCK:
                sources = load_sources()
                src = next((s for s in sources if s["id"] == m.group(1)), None)
                if not src: return self.send_json({"error": "not found"}, 404)
                url_changed = False
                if "url" in patch:
                    url = normalize_source_url(patch.get("url") or "")
                    if not url:
                        return self.send_json(
                            {"error": "链接格式不对，请粘贴完整的 notebook 链接"}, 400)
                    dup = next((x for x in sources
                                if x["id"] != src["id"] and x["url"] == url), None)
                    if dup:
                        return self.send_json(
                            {"error": "这个地址已经在了（" + dup.get("name", "") + "）"}, 409)
                    if url != src["url"]:
                        src["url"] = url; url_changed = True
                        # new address: connectivity unknown until puller checks;
                        # pulled_count is kept as historical stat
                        src["status"] = "unknown"; src["last_error"] = ""
                        src["last_check_at"] = None; src["last_ok_at"] = None
                if "enabled" in patch: src["enabled"] = bool(patch["enabled"])
                if isinstance(patch.get("name"), str):
                    src["name"] = patch["name"].strip() or default_source_name(src["url"])
                save_sources(sources)
                return self.send_json({"ok": True, "source": src,
                                       "url_changed": url_changed})
        m = re.match(r"^/api/packages/([0-9a-f]+)$", urllib.parse.urlparse(self.path).path)
        if m:
            with INDEX_LOCK:
                pkgs = load_json(PKG_INDEX, [])
                pkg = next((p for p in pkgs if p["id"] == m.group(1)), None)
                if not pkg: return self.send_json({"error": "not found"}, 404)
                copy_changed = False
                for f in ("title", "body"):
                    if f in patch and str(patch[f]) != pkg.get(f, ""):
                        pkg[f] = str(patch[f]); copy_changed = True
                if "hashtags" in patch:
                    tags = patch["hashtags"]
                    if isinstance(tags, str): tags = re.split(r"[\s,，]+", tags)
                    tags = [t if t.startswith("#") else "#" + t for t in (str(t).strip() for t in tags) if t]
                    if tags != pkg.get("hashtags"): pkg["hashtags"] = tags; copy_changed = True
                if "scheduled_date" in patch:
                    sd = str(patch.get("scheduled_date") or "").strip()
                    if sd and not re.match(r"^\d{4}-\d{2}-\d{2}$", sd):
                        return self.send_json({"error": "日期格式应为 YYYY-MM-DD"}, 400)
                    pkg["scheduled_date"] = sd
                if patch.get("status") in ("pending", "published"):
                    pkg["status"] = patch["status"]
                    if patch["status"] == "published":
                        pkg["published_at"] = int(time.time())
                    else:
                        pkg.pop("published_at", None)
                if copy_changed:
                    all_items = {i["id"]: i for i in load_json(INDEX, []) if not i.get("deleted_at")}
                    items = [all_items[i] for i in pkg["image_ids"] if i in all_items]
                    pkg["missing"] = len(pkg["image_ids"]) - len(items)
                    drop_legacy_package_zip(pkg["id"])
                    # applying a generated candidate records its real
                    # source; a plain manual edit stays "edited"
                    pkg["source"] = (patch["source"] if patch.get("source")
                                     in ("ai", "template", "edited") else "edited")
                save_packages(pkgs)
                return self.send_json({"ok": True, "package": pkg})
        iid = urllib.parse.urlparse(self.path).path.replace("/api/images/", "")
        if "rating" in patch and valid_rating(patch["rating"]) is None:
            return self.send_json(
                {"error": "rating must be an integer 0-5"}, 400)
        clean = {}
        if "tags" in patch: clean["tags"] = patch["tags"]
        if "favorite" in patch: clean["favorite"] = bool(patch["favorite"])
        if "rejected" in patch:
            _nc, _nerr = validate_image_patch(
                {"rejected": patch["rejected"]})
            if _nerr:
                return self.send_json({"error": _nerr}, 400)
            clean["rejected"] = _nc["rejected"]
        if "rating" in patch: clean["rating"] = patch["rating"]
        if "note" in patch:
            _nc, _nerr = validate_image_patch({"note": patch["note"]})
            if _nerr:
                return self.send_json({"error": _nerr}, 400)
            clean["note"] = _nc["note"]
        if "evaluation" in patch:
            _nc, _nerr = validate_image_patch(
                {"evaluation": patch["evaluation"]})
            if _nerr:
                return self.send_json({"error": _nerr}, 400)
            clean["evaluation"] = _nc["evaluation"]
        if "ai_note_suggestion" in patch:
            _nc, _nerr = validate_image_patch(
                {"ai_note_suggestion": patch["ai_note_suggestion"]})
            if _nerr:
                return self.send_json({"error": _nerr}, 400)
            clean["ai_note_suggestion"] = _nc["ai_note_suggestion"]
        if "group_ids" in patch:
            gids, gerr = validate_group_ids(patch["group_ids"])
            if gerr:
                return self.send_json(
                    {"error": "分组不存在或格式不对"}, 400)
            clean["group_ids"] = gids
        with INDEX_LOCK:
            items = load_json(INDEX, [])
            for item in items:
                if item["id"] == iid:
                    # apply_image_patch enforces the group rule:
                    # non-empty group_ids auto-favorites,
                    # favorite=false clears group_ids
                    apply_image_patch(item, clean)
                    newcat = patch.get("category", "").strip() if isinstance(patch.get("category"), str) else ""
                    if newcat and newcat != item["category"]:
                        ext = os.path.splitext(item["relpath"])[1]
                        rel = "/".join((newcat, item["date"], item["id"] + ext))
                        fp = os.path.join(DATA, rel); os.makedirs(os.path.dirname(fp), exist_ok=True)
                        try: os.replace(os.path.join(DATA, item["relpath"]), fp); item["relpath"] = rel
                        except OSError: pass
                        item["category"] = newcat
                    save_index(items); return self.send_json({"ok": True, "item": item})
        self.send_json({"error": "not found"}, 404)

def _startup_backfill():
    # seed ComfyUI sources + backfill content hashes off the request path
    try:
        with INDEX_LOCK:
            load_sources()
            if not os.path.isfile(SHARES_FILE): save_shares([])
            if not os.path.isfile(GITHUB_CONFIG): save_gh_settings("", "gallery-originals", "main", "")
            if not os.path.isfile(LFS_LEDGER): save_ledger(load_ledger())
            cleanup_expired_trash()
            sweep_legacy_package_zips()
            items = load_json(INDEX, [])
            _mig = migrate_evaluation(items)
            if ensure_hashes(items) or _mig: save_index(items)
        # gen-meta backfill reads image files: do it off-lock so requests
        # are not blocked, then merge by id under the lock
        def _needs_backfill(i):
            gen = i.get("gen")
            if not isinstance(gen, dict) or "lora_details" not in gen:
                return True
            # videos ingested before MP4 metadata parsing have no
            # model/prompt; re-parse from the local file
            if is_video_item(i) and (not gen.get("model")
                                     or not (i.get("prompt") or "").strip()):
                return True
            return False
        todo = [i for i in load_json(INDEX, []) if _needs_backfill(i)]
        if todo:
            parsed = {}
            for i in todo:
                try:
                    fp = item_path(i)
                    gen = extract_gen_meta_file(fp)
                    prompt = ""
                    if is_video_item(i) and not (i.get("prompt") or "").strip():
                        with open(fp, "rb") as f:
                            prompt = extract_prompt(f.read())
                    parsed[i["id"]] = (gen, prompt)
                except Exception:
                    parsed[i["id"]] = ({"model": "", "loras": [],
                                        "lora_details": [], "seed": None,
                                        "steps": None, "cfg": None,
                                        "sampler": "", "scheduler": ""}, "")
            with INDEX_LOCK:
                items = load_json(INDEX, []); changed = False
                for i in items:
                    if i["id"] not in parsed: continue
                    pgen, pprompt = parsed[i["id"]]
                    gen = i.get("gen")
                    if isinstance(gen, dict):
                        for k, v in pgen.items():
                            if v and not gen.get(k):
                                gen[k] = v; changed = True
                        if "lora_details" not in gen:
                            gen["lora_details"] = \
                                pgen.get("lora_details") or []
                            changed = True
                    else:
                        i["gen"] = pgen; changed = True
                    if pprompt and not (i.get("prompt") or "").strip():
                        i["prompt"] = pprompt; changed = True
                if changed: save_index(items)
    except Exception:
        pass

if __name__ == "__main__":
    # 旧备注->评价 migration before serving, so no request can read
    # or write an unmigrated item (idempotent; see migrate_evaluation)
    try:
        with INDEX_LOCK:
            _items = load_json(INDEX, [])
            if migrate_evaluation(_items): save_index(_items)
    except Exception:
        pass
    with _sessions_lock:
        _load_sessions(); _save_sessions(force=True)
    try:
        JOB_STORE.fail_stale("服务重启，任务中断。点重试可重新执行。")
    except Exception:
        pass
    threading.Thread(target=_startup_backfill, daemon=True).start()
    # Resume an interrupted S3 ciphertext backup (additive, HEAD-skip)
    def _resume_s3():
        time.sleep(5)
        for _prov in S3_PROVIDERS:
            try:
                if s3_configured(_prov) and gh_configured():
                    st = s3_status(_prov)
                    if st["synced"] < st["total"]:
                        s3_sync_all(_prov)
            except Exception:
                pass
    threading.Thread(target=_resume_s3, daemon=True).start()
    if gh_configured():
        try: encryption_key(create=True)
        except Exception: pass
        enqueue_lfs()  # retry queue + plaintext->encrypted migration
    host = os.environ.get("GALLERY_HOST", "127.0.0.1").strip()
    port = int(os.environ.get("GALLERY_PORT", "8090"))
    print("gallery listening on %s:%d" % (host, port), flush=True)
    ThreadingHTTPServer((host, port), H).serve_forever()
