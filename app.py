#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
اپلیکیشنِ تحلیلِ SMC/ICT — محیطِ ساده‌ی وب (لوکال، فقط stdlib، بدونِ API key).

اجرا:
    python3 app.py                # روی http://127.0.0.1:8787
    python3 app.py --port 9000

فقط نامِ نماد را بنویس (XAUUSD, EURUSD, BTCUSDT, XAGUSD, ...) و سبک را انتخاب کن؛
کارتِ کاملِ معامله را با امتیاز، تایم‌فریمِ ورود، پلنِ عددی و درجه می‌دهد.

هستهٔ تحلیل همان confluence.py + smc_engine.py + macro_context.py است.
"""
import sys, os, json, argparse, traceback, threading, time, datetime, re, hashlib, subprocess, hmac
import math, tempfile, uuid, socket, ipaddress, ssl
from http.cookies import SimpleCookie
from typing import Any
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote, unquote

HOME = os.path.expanduser("~")
ALARMS_FILE = os.path.join(HOME, "pipfound", "alarms.json")
# وضعیتِ داده‌ی آخرین تحلیل‌ها — روی دیسک نگه داشته می‌شود چون خودِ اپ با هر تغییرِ
# کد ری‌استارتِ درجا می‌کند و اگر در حافظه بماند، چیپِ «سنِ داده» بعد از هر ادغام خالی می‌شود.
DATA_SEEN_FILE = os.path.join(HOME, "pipfound", "data_seen.json")
SHOTS_DIR = os.path.join(HOME, "pipfound", "screenshots")
_ALLOWED_IMG = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                "webp": "image/webp", "gif": "image/gif"}
_MAX_UPLOAD = 12 * 1024 * 1024  # 12MB
_MAX_IMPORT = 16 * 1024 * 1024  # 16MB — سقفِ فایلِ پشتیبانِ JSON (برون‌بری/درون‌بری)
_MAX_UPLOAD_BODY = 4 * ((_MAX_UPLOAD + 2) // 3) + 200000
_journal_lock = threading.RLock()
_autobackup_lock = threading.RLock()
_BG_SLOTS = threading.BoundedSemaphore(2)
_BG_LOCK = threading.Lock()
_BG_KEYS = set()
_HEAVY_SLOTS = threading.BoundedSemaphore(2)
_HEAVY_PATHS = {"/api/analyze", "/api/backtest", "/api/suggest-range", "/api/gap"}


class _BodyError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _origin_allowed(handler):
    origin = handler.headers.get("Origin")
    if not origin:
        return True
    try:
        parsed = urlparse(origin)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and parsed.netloc.lower() == (handler.headers.get("Host") or "").lower()


def _host_allowed(handler):
    host = handler.headers.get("Host")
    if not host:
        return handler.client_address[0] in ("127.0.0.1", "::1")
    try:
        name = urlparse("//" + host).hostname
    except ValueError:
        return False
    if name == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(name or "")
        return addr.is_loopback or bool(_ACCESS_TOKEN)
    except ValueError:
        return bool(_ACCESS_TOKEN) and name == socket.gethostname().lower()


def _request_guard(fn):
    def guarded(self):
        if not _host_allowed(self):
            return self._send(403, json.dumps({"error": "میزبانِ درخواست معتبر نیست"}, ensure_ascii=False))
        if self.command == "DELETE" and not _origin_allowed(self):
            return self._send(403, json.dumps({"error": "درخواستِ نوشتن از مبدأِ دیگری پذیرفته نیست"}, ensure_ascii=False))
        heavy = urlparse(self.path).path in _HEAVY_PATHS
        if heavy and not _HEAVY_SLOTS.acquire(blocking=False):
            return self._send(503, json.dumps({"error": "دو محاسبه در جریان است؛ کمی بعد دوباره تلاش کن"}, ensure_ascii=False))
        try:
            return fn(self)
        finally:
            if heavy:
                _HEAVY_SLOTS.release()
    return guarded


def _json_post(fn):
    def guarded(self):
        path = urlparse(self.path)
        if not _host_allowed(self) or not _origin_allowed(self):
            return self._send(403, json.dumps({"error": "مبدأِ درخواستِ نوشتن معتبر نیست"}, ensure_ascii=False))
        if _ACCESS_TOKEN and not _check_auth(self, parse_qs(path.query)):
            return self._send(401, json.dumps({"error": "دسترسی لازم است"}, ensure_ascii=False))
        cap = _MAX_UPLOAD_BODY if path.path == "/api/screenshot" else (_MAX_IMPORT if path.path == "/api/import" else 256 * 1024)
        try:
            self._post_doc = self._read_json(cap)
            return fn(self)
        except _BodyError as e:
            self.close_connection = True
            return self._send(e.status, json.dumps({"error": str(e)}, ensure_ascii=False))
    return guarded

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import confluence as C
import smc_engine as E
# موتورِ «پرسشِ تأییدِ شکافِ ارزش منصفانه» (FVG/IFVG): کاربر آدرسِ ناحیه + تایم‌فریم
# می‌دهد و همین‌جا نمرهٔ تأییدِ همان گپ و اتکاپذیریِ آن داوری می‌شود. محافظت‌شده تا
# اگر این ماژول به هر دلیلی بار نشد، کلِ اپ نیفتد (اندپوینت خودش پیامِ روشن می‌دهد).
try:
    import gap_query as G
except Exception:
    G = None
try:
    import backtest as BT
except Exception:
    BT = None
try:
    import macro_context as M
except Exception:
    M = None
try:
    import fundamental as FUND
except Exception:
    FUND = None
try:
    import risk as RK          # مدلِ ریسک: سایزِ پوزیشن، سقفِ روزانه، هم‌بستگی
except Exception:
    RK = None
try:
    import smt as SMT          # SMT دایورجنس: شکستِ همبستگیِ دو نمادِ همبسته
except Exception:
    SMT = None
try:
    import backup as BK        # برون‌بری/درون‌بریِ دادهٔ کاربر (ژورنال/آلارم/تنظیمات)
except Exception:
    BK = None
try:
    import autobackup as AB    # پشتیبانِ خودکارِ زمان‌بندی‌شده + نگه‌داشتِ چند نسخهٔ اخیر
except Exception:
    AB = None

# ماژولِ ژورنال: اول بستهٔ `deps/trade-journal` کنارِ همین اپ (چیدمانِ کپی/بکاپ)،
# بعد پوشهٔ همسایه‌ی trade-journal (چیدمانِ اصلیِ مهارت). بدونِ این ترتیب، نسخهٔ کپی
# بی‌صدا ماژولِ قدیمیِ بیرون از خودش را بار می‌کرد و رفتارش با نسخهٔ اصلی یکی نبود.
_HERE = os.path.dirname(os.path.abspath(__file__))
_JRN_CANDIDATES = [
    os.path.join(os.path.dirname(_HERE), "deps", "trade-journal", "scripts"),
    os.path.join(os.path.dirname(os.path.dirname(_HERE)), "trade-journal", "scripts"),
]
_JRN_DIR = next((p for p in _JRN_CANDIDATES
                 if os.path.isfile(os.path.join(p, "journal.py"))),
                _JRN_CANDIDATES[-1])
sys.path.insert(0, _JRN_DIR)
try:
    import journal as J
except Exception:
    J = None

# ── مسیرِ دفترِ معاملات (ژورنال): قابلِ تنظیم و بی‌نیاز از پوشه‌های محافظت‌شده ──
# ترتیبِ انتخاب: PIPFOUND_JOURNAL_CSV → PIPFOUND_JOURNAL_DIR/journal.csv → ~/pipfound/journal.csv
# چرا: جاب‌های launchd (مثلِ پیش‌نمایش) اجازه‌ی نوشتن در ~/Desktop و ~/Documents را
# ندارند (محدودیتِ TCC مک). مسیرِ پیش‌فرض بیرونِ آن‌هاست و دفترهای قدیمی هم یک‌بار،
# فقط با افزودنِ ردیف‌های غایب (بدونِ تغییر یا پاک‌کردنِ فایلِ قدیمی)، منتقل می‌شوند.
def _journal_path():
    f = os.environ.get("PIPFOUND_JOURNAL_CSV")
    if f:
        return os.path.expanduser(f)
    d = os.environ.get("PIPFOUND_JOURNAL_DIR")
    if d:
        return os.path.join(os.path.expanduser(d), "journal.csv")
    return os.path.join(HOME, "pipfound", "journal.csv")


_JR_FILE = _journal_path()
_JR_LEGACY = [os.path.join(HOME, "Desktop", "trading-journal", "journal.csv")]


# ستون‌های دفتر — همان‌های `trade-journal/scripts/journal.py` (در نوشتارگرِ داخلی به کار می‌روند)
_JR_FIELDS = ["id", "datetime", "symbol", "direction", "session", "tf", "htf_bias",
              "entry", "sl", "tp", "rr", "risk_pct", "setup", "poi", "reason",
              "status", "result", "exit", "realized_r", "mistake", "lesson", "notes"]


class _JournalFallback:
    """نوشتارگرِ داخلیِ ژورنال — فقط وقتی ماژولِ sibling پیدا نشود.

    قبلاً در آن حالت، ثبت در ژورنال بی‌صدا از کار می‌افتاد (پوشهٔ مهارت جابه‌جا شده بود،
    یا روی ماشینی دیگر). ستون‌ها و رفتارِ افزودن همان ماژولِ اصلی است تا رفت‌وبرگشت
    در هر دو حالت یکسان باشد و CI هم بتواند همین مسیر را واقعاً تست کند.
    """

    name = "fallback"
    FIELDS = _JR_FIELDS

    def _read(self, path):
        return _journal_rows(path) or []

    def cmd_add(self, a, emit=True):
        import csv as _csv
        import datetime as _dt
        rows = self._read(a.file)
        ids = [int(r["id"]) for r in rows if str(r.get("id", "")).isdigit()]
        nid = str(max(ids) + 1) if ids else "1"
        row = {f: "" for f in _JR_FIELDS}
        row.update({
            "id": nid,
            "datetime": getattr(a, "datetime", None) or _dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "symbol": str(getattr(a, "symbol", "") or "").upper(),
            "direction": getattr(a, "direction", "") or "",
            "session": getattr(a, "session", "") or "",
            "tf": getattr(a, "tf", "") or "",
            "htf_bias": getattr(a, "htf_bias", "") or "",
            "entry": getattr(a, "entry", "") or "",
            "sl": getattr(a, "sl", "") or "",
            "tp": getattr(a, "tp", "") or "",
            "rr": getattr(a, "rr", "") or "",
            "risk_pct": getattr(a, "risk_pct", "") or "",
            "setup": getattr(a, "setup", "") or "",
            "poi": getattr(a, "poi", "") or "",
            "reason": getattr(a, "reason", "") or "",
            "status": getattr(a, "status", "") or "open",
            "result": getattr(a, "result", None) or "",
            "exit": getattr(a, "exit", None) or "",
            "realized_r": getattr(a, "realized_r", None) or "",
            "mistake": getattr(a, "mistake", None) or "",
            "lesson": getattr(a, "lesson", None) or "",
            "notes": getattr(a, "notes", "") or "",
        })
        _journal_write(rows + [row], _JR_FIELDS, path=a.file)
        result = {"added": row["id"], "symbol": row["symbol"], "file": a.file}
        if emit:
            print(json.dumps(result, ensure_ascii=False))
        return result


_JR = J if J is not None else _JournalFallback()
_JR_IMPL = "ماژولِ trade-journal" if J is not None else "نوشتارگرِ داخلی"


def _journal_fields():
    return list(getattr(_JR, "FIELDS", None) or _JR_FIELDS)


def _journal_rows(path):
    """ردیف‌های یک دفترِ CSV — None اگر فایل نبود یا خوانده نشد."""
    import csv as _csv
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            return [r for r in _csv.DictReader(fh) if (r.get("symbol") or "").strip()]
    except Exception:
        return None


def _journal_migrate(path):
    """ردیف‌های دفترهای قدیمی (Desktop/Documents) را یک‌بار به فایلِ فعلی می‌آورد.

    بی‌خطر و تکرارپذیر: فایلِ قدیمی هیچ‌وقت پاک/عوض نمی‌شود، ردیفِ تکراری اضافه نمی‌شود
    و شناسه‌ی تازه با یادداشتِ شماره‌ی قبلی داده می‌شود. با env صریح، دست به هیچ فایلی نمی‌زند.
    """
    import csv as _csv
    if os.environ.get("PIPFOUND_JOURNAL_CSV"):
        return 0
    fields = _journal_fields()
    rows = _journal_rows(path) or []

    def key(r):
        return (r.get("datetime", ""), r.get("symbol", ""),
                r.get("direction", ""), str(r.get("entry", "")))

    have = {key(r) for r in rows}
    ids = [int(r["id"]) for r in rows if str(r.get("id", "")).isdigit()]
    nid = (max(ids) + 1) if ids else 1
    added = 0
    for lp in _JR_LEGACY:
        lp = os.path.expanduser(lp)
        if not os.path.exists(lp) or os.path.abspath(lp) == os.path.abspath(path):
            continue
        for r in (_journal_rows(lp) or []):
            k = key(r)
            if k in have:
                continue
            nr = {f: r.get(f, "") for f in fields}
            nr["id"] = str(nid)
            nid += 1
            nr["notes"] = (str(nr.get("notes", "")) +
                           f" · از دفترِ قدیمیِ {lp} (شماره‌ی قبلی {r.get('id', '?')})").strip(" ·")
            rows.append(nr)
            have.add(k)
            added += 1
    if added:
        d = os.path.dirname(path)
        if d and not os.path.exists(d):
            os.makedirs(d, exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = _csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            for r in rows:
                w.writerow({f: r.get(f, "") for f in fields})
    return added


def _journal_write(rows, fields=None, path=None):
    """بازنویسیِ اتمیکِ کلِ دفتر (temp + os.replace) — مسیرِ درون‌بری.

    چرا اتمیک: اگر وسطِ بازنویسی خطایی بخورد، دفترِ کاربر نباید بریده بمانَد؛
    فایلِ موقت کنارِ دفتر نوشته می‌شود و فقط در پایان `os.replace` جای اصلی را
    می‌گیرد (همان الگویی که `_save_alarms`/`save_settings` دارند).
    """
    import csv as _csv
    fields = list(fields or _journal_fields())
    path = path or _JR_FILE
    d = os.path.dirname(path)
    if d and not os.path.exists(d):
        os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".journal-", suffix=".tmp", dir=d or ".")
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as fh:
            w = _csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            for r in rows:
                w.writerow({f: (r.get(f, "") or "") for f in fields})
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return path


def _journal_add(a):
    """ثبتِ اتمیک و سری‌شده؛ stdout مشترکِ سرور هرگز جابه‌جا نمی‌شود."""
    with _journal_lock:
        if os.path.exists(a.file) and _journal_rows(a.file) is None:
            raise ValueError("دفتر خوانده نشد؛ برای حفظِ داده بازنویسی انجام نشد")
        writer = _JR if isinstance(_JR, _JournalFallback) else _JournalFallback()
        return writer.cmd_add(a, emit=False)


def _backup_bundle():
    """بستهٔ برون‌بری: ژورنال + آلارم‌ها + تنظیمات (آمادهٔ JSON)."""
    if BK is None:
        raise RuntimeError("ماژولِ پشتیبان بار نشد")
    with _journal_lock, _alarms_lock:
        return BK.build(_journal_rows(_JR_FILE) or [], _journal_fields(),
                        _load_alarms(), _risk_settings())


def _backup_by_name(name):
    """محتوای یک نسخهٔ پشتیبانِ ذخیره‌شده را با نامش برمی‌گرداند (یا None).

    نام با الگوی سختِ `AB.is_backup_name` سنجیده می‌شود تا `?file=../../…`
    هیچ‌وقت از پوشهٔ پشتیبان بیرون نزند — خواندنِ فایلِ دلخواهِ سیستم از راهِ
    همین پارامتر بدترین نوعِ شکاف است و این‌جا بسته می‌شود.
    """
    if AB is None or not AB.is_backup_name(name):
        return None
    p = os.path.join(AB.backup_dir(), name)
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _autobackup_record(res):
    """نتیجهٔ یک اسنپ‌شات را در حالت (state) ثبت می‌کند."""
    st = AB.load_state()
    return AB.save_state({
        "last_run": time.strftime("%Y-%m-%d %H:%M:%S"),
        "last_run_ts": time.time(),
        "last_file": res.get("name"),
        "last_bytes": res.get("bytes") or 0,
        "runs": int(st.get("runs") or 0) + 1,
        "last_error": None,
    })


def _autobackup_run_now():
    """یک اسنپ‌شاتِ فوری می‌گیرد و ثبت می‌کند — همان کاری که زمان‌بند می‌کند.

    بسته از همان `_backup_bundle()` می‌آید که `GET /api/export` می‌دهد؛ پس
    فایلِ پشتیبانِ خودکار **دقیقاً** همان چیزی است که `POST /api/import`
    می‌خوانَد و نسخهٔ خودکار هرگز به قالبِ ناسازگار تبدیل نمی‌شود.
    """
    if AB is None:
        raise RuntimeError("ماژولِ پشتیبانِ خودکار در دسترس نیست")
    with _autobackup_lock:
        res = AB.snapshot(_backup_bundle(), keep=AB.load_settings()["keep"])
        _autobackup_record(res)
        return res


def _autobackup_status():
    """وضعیتِ کاملِ پشتیبانِ خودکار (تنظیمات، نسخه‌ها، نوبتِ بعدی)."""
    cfg = AB.load_settings()
    st = AB.load_state()
    bks = AB.list_backups()
    now = time.time()
    last = AB.effective_last_run(st.get("last_run_ts"), bks)
    pending = AB.due(last, now, cfg["interval_h"], cfg["enabled"])
    nxt = None
    if cfg["enabled"]:
        if pending:
            nxt = 0.0
        elif last is not None:
            nxt = max(0.0, (last + cfg["interval_h"] * 3600.0 - now) / 3600.0)
    return {
        "ok": True, "settings": cfg, "state": st, "dir": AB.backup_dir(),
        "count": len(bks), "total_bytes": sum((b.get("bytes") or 0) for b in bks),
        "due_now": bool(pending),
        "next_in_h": None if nxt is None else round(nxt, 2),
        "backups": [{"name": b["name"], "at": b["at"], "bytes": b["bytes"],
                     "age_h": round((now - b["mtime"]) / 3600.0, 2)} for b in bks],
    }


def _autobackup_worker():
    """هر دقیقه می‌سنجد آیا نوبتِ نسخهٔ تازه است (بدونِ cron و ابزارِ بیرونی).

    چرا داخلِ همین پروسه: داده و تنظیمات همه این‌جاست و «هیچ‌وقت بی‌پشتیبان
    نماندن» نباید به نصبِ ابزارِ سیستمی گره بخورد. اگر حالت گم/خراب شود،
    سنِ تازه‌ترین فایلِ موجود ملاک است (`AB.effective_last_run`) تا با هر
    ری‌استارتِ اپ یک نسخهٔ اضافه ساخته نشود و نسخه‌های سالمِ قدیمی هرس نشوند.
    """
    while True:
        try:
            cfg = AB.load_settings()
            if cfg.get("enabled"):
                st = AB.load_state()
                last = AB.effective_last_run(st.get("last_run_ts"), AB.list_backups())
                if AB.due(last, time.time(), cfg["interval_h"], True):
                    res = _autobackup_run_now()
                    extra = (f" · {res['deleted']} نسخهٔ قدیمی هرس شد"
                             if res.get("deleted") else "")
                    print(f"📦 پشتیبانِ خودکار: {res['name']} "
                          f"({res['bytes']} بایت · نگه‌داشتِ {res['kept']} نسخه{extra})")
        except Exception as e:
            try:
                AB.save_state(dict(AB.load_state(), last_error=str(e)))
            except Exception:
                pass
            traceback.print_exc()
        time.sleep(60)


def start_autobackup_worker():
    t = threading.Thread(target=_autobackup_worker, daemon=True)
    t.start()
    return t


try:
    _JR_MOVED = _journal_migrate(_JR_FILE)
except Exception as _e:
    _JR_MOVED = 0
    print(f"📓 ژورنال: انتقالِ ردیف‌های قدیمی انجام نشد ({_e})")

# سبکِ معامله → تایم‌فریم‌ها (HTF اول). engine از این‌ها پشتیبانی می‌کند:
# 1m 5m 15m 30m 1h 4h 1d 1w
STYLES = {
    "scalp": {"label": "اسکالپ",   "tfs": ["1h", "30m", "15m", "5m"],  "entry_tf": "5m"},
    "day":   {"label": "روزانه",    "tfs": ["1d", "4h", "1h", "15m"],   "entry_tf": "15m"},
    "swing": {"label": "سوینگ",     "tfs": ["1w", "1d", "4h", "1h"],    "entry_tf": "1h"},
    # Silver Bullet نیویورک: اسکلپِ ۱ دقیقه‌ای که فقط در پنجره‌ی ۰۹:۰۰–۱۱:۰۰ ET
    # (اوجِ فعالیتِ اندازه‌گیری‌شده‌ی روز) معنا دارد. استکِ بایاسِ ۱۵m/۵m، ورود ۱m.
    "sb_ny": {"label": "سیلوربولت نیویورک", "tfs": ["15m", "5m", "1m"], "entry_tf": "1m"},
}

# انتخابِ سریعِ نماد — دسته‌بندیِ کارآمد در همان کادرِ جستجو.
# هر گروه = یک ردیفِ چیپ با برچسبِ فارسی؛ همین فهرست اتوکامپلیت را هم می‌سازد.
# عمداً فقط نمادهایی که مسیرِ دانلودشان تست شده: جفت‌ارزهای مهم، کامودیتی،
# اندیکس، و استاک (تکر‌های مگاکپ). کریپتو چیپ ندارد ولی با تایپ کار می‌کند.
SYMBOL_GROUPS = [
    ("جفت‌ارزهای مهم", ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD",
                          "USDCHF", "NZDUSD", "EURJPY", "GBPJPY"]),
    ("کامودیتی", ["XAUUSD", "XAGUSD", "WTI", "BRENT", "NATGAS", "COPPER"]),
    ("اندیکس", ["SPX500", "NAS100", "US30", "GER40", "UK100", "JP225"]),
    ("استاک", ["NVDA", "AAPL", "MSFT", "TSLA", "AMZN", "GOOGL", "META"]),
]

# نمادهای پیشنهادی برای اتوکامپلیت = همه‌ی چیپ‌ها + کریپتو (که چیپ ندارد)
SUGGESTIONS = ([s for _, syms in SYMBOL_GROUPS for s in syms]
               + ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"])


def _setup_statuses(r):
    """ارزیابیِ زنده‌ی سه ستاپِ اسکلپ از روی چک‌لیستِ گریدر — چراغِ سبز/زرد/قرمز.

      🟢 سبز  = تأییدِ قوی: شرط‌های کلیدیِ ستاپ همین حالا برقرارند.
      🟡 زرد  = انتظار: بایاس هست ولی قیمت هنوز به محل/تریگر نرسیده.
      🔴 قرمز = شرایطِ ستاپ نیست.

    این تابع قضاوت جدیدی نمی‌سازد؛ فقط همان ردیف‌های چک‌لیستِ confluence را
    به سه ستاپِ منوی اسکلپ ترجمه می‌کند (صفر تکرارِ منطق).
    """
    rows = {c["name"]: c["status"] for c in (r.get("checklist") or [])}
    bias   = rows.get("بایاسِ تایم‌فریم بالا واضح") == "✓"
    align  = rows.get("هم‌راستاییِ چند تایم‌فریم", "✗") in ("✓", "◐")
    zone   = rows.get("پریمیوم/دیسکانتِ درست") == "✓"
    ote_in = rows.get("ناحیه‌ی OTE (۰.۶۲–۰.۷۹ فیب)") == "✓"
    sweep  = rows.get("سوئیپِ لیکوئیدیتیِ تازه (تریگر)") == "✓"
    choch  = rows.get("چاکِ ساختاری روی LTF") == "✓"
    seqok  = rows.get("توالیِ سوئیپ→ام‌اس‌اس") != "✗"
    disp   = rows.get("دیسپلیسمنت (حرکتِ نهادی)") == "✓"
    poi    = rows.get("نقطه‌ی ورود (اردر بلاک/فیرولیوگپ)") == "✓"
    htconf = rows.get("کانفلوئنسِ POIِ تایم‌فریم بالا") == "✓"
    rr_ok  = rows.get("امکانِ RR ≥ ۱:۲") == "✓"

    out = []
    # ستاپ ۱ — پولبک به OTE در امتداد روند
    if bias and zone and ote_in and (sweep or choch) and disp and seqok and rr_ok:
        out.append({"state": "green", "why": "قیمت در OTE + تریگرِ سوئیپ/چاک + دیسپلیسمنت — همه‌ی شرط‌ها برقرار"})
    elif bias and (zone or ote_in):
        out.append({"state": "yellow",
                    "why": "روند هست ولی قیمت هنوز در OTE نیست یا تریگر نیامده — منتظرِ پولبک/سوئیپ بمان"})
    else:
        out.append({"state": "red", "why": "بایاسِ واضح یا موقعیتِ درستِ قیمت نیست — ستاپ فعلاً منتفی"})

    # ستاپ ۲ — سوئیپِ سشن → برگشت از زون HTF
    if htconf and (choch or disp) and sweep:
        out.append({"state": "green", "why": "قیمت در زونِ تایمِ بالا + سوئیپ و برگشتِ تأییدشده"})
    elif htconf or (bias and poi):
        out.append({"state": "yellow",
                    "why": "قیمت نزدیک/داخلِ زونِ HTF است — صبر برای میتیگیتِ ۳۰٪ و MSS"})
    else:
        out.append({"state": "red", "why": "قیمت به هیچ زونِ عرضه/تقاضای تایمِ بالا نچسبیده"})

    # ستاپ ۳ — ادامه‌دهنده پس از BOS
    if align and disp and poi:
        out.append({"state": "green", "why": "BOS هم‌جهت + دیسپلیسمنت + POIِ مبدأ آماده‌ی پولبک"})
    elif align and disp:
        out.append({"state": "yellow",
                    "why": "شکستِ ساختار انجام شد — منتظرِ پولبک به مبدأِ حرکت (اردربلاک/FVG)"})
    else:
        out.append({"state": "red", "why": "BOS دیسپلیسمنت‌دارِ تازه‌ای در جهتِ روند نیست"})

    # ستاپ ۴ — سوئیپ + SMT دایورجنس (ویدیوی Smart Risk 2026): از بلوکِ SMTِ
    # همان تحلیل می‌خواند؛ اگر جفتِ همبسته یا داده‌ای نبود، صادقانه زرد/قرمز.
    smt = (r.get("smt") or {}).get("checked") or {}
    if smt.get("diverged"):
        if smt.get("sweep"):
            out.append({"state": "green",
                        "why": smt.get("reason", "SMT تأیید شد") + " — سوئیپ هم روی همان نماد انجام شده"})
        else:
            out.append({"state": "yellow",
                        "why": (smt.get("reason", "SMT") ) + " — سوئیپِ تازه روی این نماد تأیید نشده؛ بدونِ تأییدِ مستقل وارد هیچ‌کدام نشو"})
    elif smt.get("available") is False:
        out.append({"state": "red",
                    "why": "این نماد جفتِ همبسته‌ی شناخته‌شده ندارد (جدولِ SMT) — ستاپ قابلِ ارزیابی نیست"})
    else:
        out.append({"state": "red",
                    "why": smt.get("reason") or "SMT دایورجنس بین دو جفتِ همبسته دیده نشد"})
    gate = r.get("execution_gate") or {}
    plan = r.get("plan") or {}
    reason = plan.get("blocked_reason") if plan.get("executable_now") is False else None
    if gate.get("allowed") is False:
        reason = gate.get("reason") or reason or "ورودِ فعلی تأیید نشده"
    if (r.get("macro") or {}).get("gate") in ("RED", "UNKNOWN"):
        reason = reason or "خبرِ نزدیک یا وضعیتِ نامعلومِ تقویم؛ ورود تأیید نشده"
    if (r.get("data") or {}).get("state") in ("closed", "delayed"):
        reason = reason or "دادهٔ تازه و بازارِ باز تأیید نشده"
    if reason:
        for item in out:
            if item["state"] == "green":
                item["state"] = "yellow"
                item["why"] = str(reason) + " — تأییدِ ساختاری، اجازهٔ ورودِ فعلی نیست"
    return out


def _risk_settings():
    """تنظیماتِ ریسکِ کاربر؛ اگر ماژول بار نشده باشد، پیش‌فرض‌های همان ماژول.

    مرجعِ واحدِ مسیر/پیش‌فرض‌ها خودِ `risk.py` است (نه یک کپیِ دوم در app) تا دو
    جای مختلف دو جوابِ متفاوت ندهند. مسیر با `PIPFOUND_RISK_FILE` قابلِ جابه‌جایی است.
    """
    if RK is None:
        return {"balance": 10000.0, "account_ccy": "USD", "risk_pct": 1.0,
                "daily_loss_limit_pct": 3.0, "max_open_risk_pct": 5.0,
                "usd_per_quote": {}}
    try:
        return RK.load_settings()
    except Exception:
        return RK.DEFAULTS


def _risk_block(symbol, r):
    """بلوکِ ریسک برای یک تحلیل + اعمالِ «گیتِ سقفِ ضررِ روزانه».

    عمداً در همین حلقه (app) و نه در `confluence.py` محاسبه می‌شود: این بلوک به
    تنظیماتِ کاربر و دفترِ معاملات نیاز دارد؛ اگر داخلِ گریدر برود، نتیجه‌ی
    بک‌تست هم عوض می‌شود در حالی که بک‌تست اصلاً سرمایه/دفتر ندارد.

    گیت: وقتی سقفِ ضررِ روزانه پر شده یا مجموعِ ریسکِ باز از سقف گذشته باشد،
    پلن دیگر «سیگنالِ ورود» نیست — مثلِ حالتِ «بازار بسته» درجه سقف می‌خورد و
    مهرِ ورود صادر نمی‌شود، ولی خودِ پلن برای آماده‌سازی می‌ماند.
    """
    if RK is None:
        return None
    try:
        st = RK.load_settings()
        rows = _journal_rows(_JR_FILE) or []
        blk = RK.evaluate(symbol, (r or {}).get("plan"), st, rows)
    except Exception:
        traceback.print_exc()
        return None
    plan = (r or {}).get("plan")
    if blk.get("blocked") and plan:
        reason = blk.get("block_reason") or "محدودیتِ ریسک"
        plan["executable_now"] = False
        plan["blocked_reason"] = reason
        plan["risk_blocked"] = True
        if r.get("grade") in ("A+", "A", "B"):
            r["grade"] = "C"
        r["verdict"] = ("⛔ " + reason +
                        " — طبقِ همین سقف، ورودِ جدید مجاز نیست. " +
                        (r.get("verdict") or ""))
        es = r.get("entry_stamp")
        if isinstance(es, dict):
            es["stamped"] = False
            rs = es.setdefault("reasons", [])
            if reason not in rs:
                rs.insert(0, reason)
    return blk


def _bg(fn, *a, **kw):
    """اجرای بی‌صدا در یک نخِ دیمن — برای «گرم‌کردنِ کش»، بدونِ بلوکه‌کردنِ پاسخ.

    چرا دیمن و نه ThreadPoolExecutor: یک استخرِ پروسه‌ای برای هر درخواست ساخته
    نمی‌شود (نخ‌های بی‌کارِ استخر تجمع می‌کنند) و نخِ دیمن نه خروجِ اپ را معطل
    می‌کند و نه خطای شبکه‌اش به کاربر می‌رسد؛ این کار فقط یک بهینه‌سازی است.
    """
    key = (fn, repr(a), repr(sorted(kw.items())))
    with _BG_LOCK:
        if key in _BG_KEYS or not _BG_SLOTS.acquire(blocking=False):
            return None
        _BG_KEYS.add(key)
    def _run():
        try:
            fn(*a, **kw)
        except Exception:
            pass
        finally:
            with _BG_LOCK:
                _BG_KEYS.discard(key)
            _BG_SLOTS.release()
    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t


def _feed_warm():
    """تقویمِ اقتصادی + ستونِ Actual را در پس‌زمینه گرم می‌کند.

    صفحهٔ فاندمنتال به همین دو منبع وابسته است؛ اگر لحظهٔ اولین کلیکِ کاربر
    تازه بخواهند بیایند، صفحه ثانیه‌ها بی‌محتوا می‌مانْد. با گرم‌شدنِ بوت (و هر
    تحلیل)، هم کشِ دیسک و هم حافظهٔ درون‌پروسه آماده است.
    """
    if M is None:
        return
    try:
        w = getattr(M, "warm", None)
        if callable(w):
            w()
        else:
            M.get_calendar()
    except Exception:
        pass


def _smt_partner_prefetch(symbol, tf, limit=200):
    """کندلِ نمادِ جفتِ SMT را از قبل می‌گیرد تا چکِ SMT منتظرِ دانلود نمانَد."""
    try:
        if SMT is None:
            return
        ps = SMT.partners((symbol or "").strip().upper()) or []
        if not ps:
            return
        E.fetch(ps[0], tf, limit)
    except Exception:
        pass


def analyze(symbol, style):
    """اجرای اسکنر برای یک نماد + سبک و برگرداندنِ دیکشنریِ کامل."""
    sty = STYLES.get(style, STYLES["day"])
    tfs = sty["tfs"]
    # ⚡ پیش‌گرمِ موازی: تا اسکنِ تایم‌فریم‌ها در جریان است، تقویم/Actual و
    # کندلِ نمادِ جفتِ SMT هم در پس‌زمینه گرفته می‌شوند — سه کارِ مستقلِ شبکه‌ای
    # که قبلاً پشتِ‌سرِهم اجرا می‌شدند و «تحلیل کن» را بی‌خروجی نگه می‌داشتند.
    _bg(_feed_warm)
    _bg(_smt_partner_prefetch, symbol, tfs[-1])
    r = C.score(symbol.strip().upper(), tfs)
    r["style"] = sty["label"]
    r["style_key"] = style if style in STYLES else "day"
    r["entry_tf"] = sty["entry_tf"]
    # گیتِ زمانیِ سیلوربولت: در حالتِ sb_ny اگر خارج از پنجره‌ی ۰۹:۰۰–۱۱:۰۰ ET باشیم،
    # هیچ پلنِ ورودی نباید نمایش داده شود (استراتژی فقط در این پنجره معتبر است).
    # این گیت جدا از منطقِ نمره است — فقط اجرای زنده را قفلِ زمانی می‌کند.
    if style == "sb_ny":
        try:
            _w = E.silver_bullet_window()
            if not _w.get("in_window"):
                r["plan"] = None
                if r.get("entry_stamp"):
                    r["entry_stamp"]["stamped"] = False
                    r["entry_stamp"].setdefault("reasons", []).insert(
                        0, "خارج از پنجره‌ی ۰۹:۰۰–۱۱:۰۰ ET — سیلوربولت فقط در این پنجره ورود می‌دهد")
                # verdict هم باید صادقانه بگوید چرا ورود ممنوع است، نه فقط درباره‌ی زون حرف بزند
                _h, _m = _w.get("et_hour", 0), _w.get("et_minute", 0)
                r["verdict"] = (
                    f"⏳ سیلوربولتِ نیویورک فقط بینِ ۰۹:۰۰ تا ۱۱:۰۰ به‌وقتِ نیویورک ورود می‌دهد. "
                    f"الان {_h:02d}:{_m:02d} ET است — خارج از پنجره؛ تحلیلِ ساختاری بالا فقط برای "
                    f"بایاس‌گیریِ قبل از پنجره است (روندِ روز + لیکوئیدیتی‌های هدف را علامت بزن) "
                    f"و نزدیکِ ۰۹:۰۰ برگرد و مراحلِ سوئیپ→ام‌اس‌اس→فیرولیوگپ را روی چارتِ ۱ دقیقه دنبال کن.")
        except Exception:
            pass
    # ── گیتِ ماکرو + SMT: هر دو «شبکه‌اند» و به هم وابسته نیستند → هم‌زمان ──
    # ریشهٔ «تحلیلِ کند»: این دو بلوک سری بودند و هر کدام منتظرِ شبکه می‌ماندند
    # (تقویمِ سرد تا ۲ تلاشِ ۱۲ ثانیه‌ای، و پس از آن دانلودِ نمادِ جفتِ SMT).
    # حالا هر دو در یک استخرِ دو‌نخی می‌روند؛ همان منطق، همان کلیدهای خروجی.
    _dir = 1 if (r.get("bias_by_tf") or {}).get(tfs[0]) == "صعودی" else (
        -1 if (r.get("bias_by_tf") or {}).get(tfs[0]) == "نزولی" else 0)

    def _macro_part():
        """بلوکِ ماکرو (اختیاری) — خطا/نبودِ منبع = None (نه شکستِ تحلیل)."""
        if M is None:
            return None
        try:
            b = M.build(symbol) if hasattr(M, "build") else None
        except Exception:
            return None
        if not isinstance(b, dict):
            return None
        out = {}
        g = b.get("news_gate") or {}
        out["gate"] = g.get("status")
        out["advice"] = g.get("advice")
        up = b.get("upcoming_high_impact_48h") or []
        titles = []
        for e in up[:5]:
            if isinstance(e, dict):
                t = e.get("title") or e.get("event")
                if t:
                    titles.append(t)
            elif isinstance(e, str):
                titles.append(e)
        if titles:
            out["upcoming"] = titles
        sess = b.get("active_sessions")
        if sess:
            out["sessions"] = sess
        return out

    def _smt_part():
        """SMT دایورجنس (ستاپِ چهارم): جفتِ همبستهٔ نماد روی تایم‌فریمِ ورودِ سبک.

        عمداً همین‌جاست نه در confluence: به دانلودِ نمادِ دوم نیاز دارد (شبکه)
        و بک‌تست نباید به‌خاطرِ SMT عوض شود. هر خطایی = بدونِ SMT، نه شکست.
        """
        if SMT is None:
            return {"available": False, "partners": [], "checked": None, "error": "ماژولِ واگرایی در دسترس نیست"}
        try:
            if _dir:
                def _smt_fetch(sym):
                    _src, _sym, _disp, _bars = E.fetch(sym, tfs[-1], 200)
                    return _bars
                return SMT.check_for(symbol.strip().upper(), _dir, fetch_fn=_smt_fetch)
            return {"available": bool(SMT.partners(symbol.strip().upper())),
                    "partners": SMT.partners(symbol.strip().upper()), "checked": None}
        except Exception as _e:
            return {"available": False, "partners": [], "checked": None,
                    "error": str(_e)}

    macro = None
    smt_block = None
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="pipfound-ana") as _ex:
        _fmacro = _ex.submit(_macro_part)
        _fsmt = _ex.submit(_smt_part)
        try:
            macro = _fmacro.result()
        except Exception:
            macro = None
        try:
            smt_block = _fsmt.result()
        except Exception as _e:
            smt_block = {"available": False, "partners": [], "checked": None,
                         "error": str(_e)}
    r["macro"] = macro
    r["smt"] = smt_block
    # چراغِ زنده‌ی چهار ستاپِ اسکلپ (سبز/زرد/قرمز) — از روی چک‌لیستِ همان تحلیل
    try:
        r["setup_statuses"] = _setup_statuses(r)
    except Exception:
        r["setup_statuses"] = None
    # پنجره‌ی Silver Bullet نیویورک (۰۹:۰۰–۱۱:۰۰ ET) — برای گیتِ زمانیِ استراتژیِ sb_ny
    # و نمایشِ تایمرِ آلارمِ ساعتِ ۹ در UI.
    try:
        r["sb_window"] = E.silver_bullet_window()
    except Exception:
        r["sb_window"] = None
    # ── مدلِ ریسک: سایزِ پوزیشن + سقفِ ضررِ روزانه + هشدارِ هم‌بستگی ──
    # بعد از همه‌ی گیت‌ها می‌آید تا پلنِ نهایی (و درجه‌ای که ممکن است سقف خورده
    # باشد) را ببیند؛ خودش هم می‌تواند درجه را سقف بزند.
    r["risk"] = _risk_block(symbol, r)
    r["setup_statuses"] = _setup_statuses(r)
    r["is_sb_mode"] = (style == "sb_ny")
    return r


# آخرین وضعیتِ داده‌ی هر نماد (از آخرین تحلیل) → برای اندپوینتِ /api/data_status.
# چرا: چیپِ «سنِ داده» باید ارزشپیش از هر تحلیلی هم چیزی بگوید، و نمی‌خواهیم برای
# هر بارِ لودِ صفحه چند تایم‌فریم را از نو دانلود کنیم (محدودیتِ نرخ).
_last_seen_lock = threading.Lock()


def _load_seen():
    """آخرین وضعیتِ داده‌ی تحلیل‌ها را از دیسک می‌خواند (خرابی/نبود ⇒ دیکشنریِ خالی)."""
    try:
        with open(DATA_SEEN_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


_LAST_SEEN = _load_seen()


def _save_seen():
    """نوشتنِ اتمیک؛ خطا نباید تحلیل را بشکند (این فقط یک نشانگر است)."""
    try:
        os.makedirs(os.path.dirname(DATA_SEEN_FILE), exist_ok=True)
        tmp = DATA_SEEN_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_LAST_SEEN, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DATA_SEEN_FILE)
    except Exception:
        pass


def _remember_analysis(symbol, style, r):
    """خلاصه‌ی بلوکِ داده‌ی یک تحلیلِ تازه را نگه می‌دارد (فقط برای /api/data_status)."""
    try:
        d = (r or {}).get("data") or {}
        if not d:
            return
        key = (symbol or "").strip().upper()
        with _last_seen_lock:
            _LAST_SEEN[key] = {
                "symbol": key, "style": style,
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "state": d.get("state"), "reason": d.get("reason"),
                "tf": d.get("tf"), "last_bar_ts": d.get("last_bar_ts"),
                "tf_seconds": d.get("bar_seconds"),
                "symbol_class": d.get("symbol_class"), "source": d.get("source"),
            }
            if len(_LAST_SEEN) > 40:
                for k in sorted(_LAST_SEEN, key=lambda k: _LAST_SEEN[k].get("at", ""))[:10]:
                    _LAST_SEEN.pop(k, None)
            _save_seen()
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════
#  سیستمِ آلارمِ زنده روی ناحیه‌ی OTE
# ═══════════════════════════════════════════════════════════════════
# نمادهای پشتیبانی‌شده برای آلارم (نقره/طلا/EURUSD/BTC + چند تای دیگر)
ALARM_SYMBOLS = ["XAUUSD", "XAGUSD", "EURUSD", "BTCUSDT", "GBPUSD", "ETHUSDT"]

_alarms_lock = threading.Lock()


def _load_alarms():
    try:
        with open(ALARMS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f, parse_constant=lambda _: None)
            return [a for a in data if isinstance(a, dict)] if isinstance(data, list) else []
    except Exception:
        return []


def _save_alarms(alarms):
    os.makedirs(os.path.dirname(ALARMS_FILE), exist_ok=True)
    tmp = ALARMS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(alarms, f, ensure_ascii=False, indent=2, allow_nan=False)
    os.replace(tmp, ALARMS_FILE)


def _live_price(symbol):
    """قیمتِ زنده‌ی نماد را از موتور می‌گیرد (آخرین کندلِ ۵m).

    `unclosed=True` مهم است: این‌جا برخلافِ تحلیل، **خودِ کندلِ در حالِ تشکیل**
    همان قیمتِ زنده است (آلارم باید ببیند «الان» قیمت کجاست، نه کلوزِ ۵ دقیقه پیش).
    """
    try:
        src, sym, disp, bars = E.fetch(symbol.strip().upper(), "5m", 3, unclosed=True)
        if bars:
            return float(bars[-1]["c"])
    except Exception:
        pass
    return None


def compute_ote_for(symbol, style):
    """ناحیه‌ی OTE + جهت + قیمتِ فعلی را برای یک نماد برمی‌گرداند (برای آلارم)."""
    sty = STYLES.get(style, STYLES["day"])
    r = C.score(symbol.strip().upper(), sty["tfs"])
    return {
        "symbol": symbol.strip().upper(),
        "direction": r.get("direction"),
        "grade": r.get("grade"),
        "last_price": r.get("last_price"),
        "ote": r.get("ote"),
    }


# ── دروازهٔ «خفه‌کردنِ نوتیفیکیشن» — چرا لازم شد ─────────────────────────────
# کارگرِ آلارمِ فاندمنتال **سرِ بوت و در همان اولین دور** خبرِ ۲۳–۲۵ ساعتِ آینده را
# می‌بیند و نوتیفِ *واقعیِ مک* می‌فرستد. هر نمونهٔ تستی که با HOMEِ تازه بالا می‌آید
# یعنی «فایلِ dedupe وجود ندارد» ⇒ هر تست و هر ری‌استارتِ execv دوباره نوتیف می‌زند،
# یعنی تست‌ها روی دسکتاپِ کاربر پشتِ‌سرِهم نوتیف می‌فرستادند (شکایتِ واقعیِ کاربر).
# قرارداد: پیش‌فرض روشن است؛ فقط با `PIPFOUND_NOTIFY=0` (یا off/false/no) خفه می‌شود
# و اپِ زنده دست‌نخورده می‌مانَد. قاعدهٔ نگهبان (selfcheck.notify_problems) هم قفل
# می‌کند که هیچ مسیرِ تستی/هارنسی این کلید را جا نگذارد.
_NOTIFY_OFF_VALUES = {"0", "off", "false", "no", "خاموش"}


def _notify_muted():
    """آیا نوتیفیکیشنِ نیتیوِ مک خفه شده است؟ (پیش‌فرض: روشن/فعال)."""
    try:
        return (os.environ.get("PIPFOUND_NOTIFY") or "").strip().lower() in _NOTIFY_OFF_VALUES
    except Exception:
        return False


def _notify_mac(title, message):
    """نوتیفیکیشنِ نیتیوِ مک (بدونِ وابستگی).

    اگر `PIPFOUND_NOTIFY` خاموش باشد، هیچ فرایندی spawn نمی‌شود (تست‌ها/هارنس‌ها).
    """
    if _notify_muted():
        return
    try:
        import subprocess
        t = json.dumps(str(title).replace("\n", " "), ensure_ascii=False)
        m = json.dumps(str(message).replace("\n", " "), ensure_ascii=False)
        subprocess.run(
            ["osascript", "-e",
             f'display notification {m} with title {t} sound name "Glass"'],
            capture_output=True, timeout=5)
    except Exception:
        pass


def _alarm_num(v):
    """عددِ آلارم را با تحملِ دادهٔ قدیمی برمی‌گرداند.

    مرزِ متنی/خالی (`"150.0"`، `null`) نباید وسطِ حلقهٔ کارگر استثنا بدهد — وگرنه
    یک آلارمِ بد، بررسیِ بقیهٔ آلارم‌ها را هم در همان دور می‌خوابانَد.
    """
    try:
        if isinstance(v, bool):
            return None
        n = float(v)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _alarm_once():
    """یک دور: قیمت یک‌بار برای هر نماد؛ ادغام روی فهرستِ فعلی، نه اسنپ‌شاتِ کهنه."""
    with _alarms_lock:
        alarms = _load_alarms()
    updates, prices = {}, {}
    identity = ("symbol", "mode", "target", "cross", "low", "high", "direction", "style")
    for a in alarms:
        if a.get("mode") not in ("price", "ote") or a.get("triggered") or not a.get("active", True):
            continue
        sym = str(a.get("symbol") or "").strip().upper()
        if not sym:
            continue
        if sym not in prices:
            prices[sym] = _alarm_num(_live_price(sym))
        px = prices[sym]
        if px is None:
            continue
        change = {"last_price": round(px, 5), "last_check": time.strftime("%Y-%m-%d %H:%M:%S")}
        hit_reason = None
        if a.get("mode") == "ote":
            lo, hi = _alarm_num(a.get("low")), _alarm_num(a.get("high"))
            if lo is not None and hi is not None and lo < hi and lo <= px <= hi:
                hit_reason = f"قیمت {round(px,5)} واردِ ناحیه‌ی OTE ({lo}–{hi}) شد؛ لمسِ ناحیه، تأییدِ ورود نیست"
        else:
            tgt = _alarm_num(a.get("target"))
            cross = a.get("cross", "any")
            if tgt is not None and ((cross == "above" and px >= tgt) or (cross == "below" and px <= tgt) or (cross == "any" and abs(px - tgt) <= abs(tgt) * 0.0003)):
                hit_reason = f"قیمت {round(px,5)} به هدفِ {tgt} رسید"
        if hit_reason:
            change.update(triggered=True, triggered_at=change["last_check"], hit_reason=hit_reason)
        updates[str(a.get("id"))] = (tuple(a.get(k) for k in identity), change)
    notices, changed = [], False
    with _alarms_lock:
        current = _load_alarms()
        for a in current:
            update = updates.get(str(a.get("id")))
            if not update or a.get("triggered") or not a.get("active", True):
                continue
            signature, change = update
            if tuple(a.get(k) for k in identity) != signature:
                continue
            a.update(change)
            changed = True
            if change.get("triggered"):
                notices.append((f"پیپ‌فاند — {a.get('symbol')} به هدف رسید", change["hit_reason"]))
        if changed:
            _save_alarms(current)
    for title, message in notices:
        _notify_mac(title, message)
    return {"updated": len(updates), "notified": len(notices), "symbols": len(prices)}


def _alarm_worker():
    """هر ۹۰ ثانیه آلارم‌های قیمت/ناحیه را بدونِ ازبین‌بردنِ ویرایشِ هم‌زمان می‌سنجد."""
    while True:
        try:
            _alarm_once()
        except Exception:
            traceback.print_exc()
        time.sleep(90)


# ═══════════════════════════════════════════════════════════════════
#  اسکرین‌شاتِ چارت — آپلود، فهرست، نمایش
# ═══════════════════════════════════════════════════════════════════
_shots_lock = threading.Lock()
# `/api/selfcheck` کلِ چک‌ها (شاملِ سینتکسِ JS با node) را اجرا می‌کند؛ بدونِ کش،
# هر درخواست چند ثانیه CPU می‌گیرد. نتیجه ۶۰ ثانیه معتبر است (فایل‌ها را خودِ اپ
# هنگامِ تغییر ری‌استارت می‌کند، پس این تأخیر کدِ کهنه را پنهان نمی‌کند).
_SC_CACHE: dict[str, Any] = {"rep": None, "ts": 0.0, "signature": None}
_SC_LOCK = threading.Lock()


def _shots_meta_file():
    return os.path.join(SHOTS_DIR, "index.json")


def _load_shots():
    try:
        with open(_shots_meta_file(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def _save_shots(shots):
    os.makedirs(SHOTS_DIR, exist_ok=True)
    tmp = _shots_meta_file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(shots, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _shots_meta_file())


def _tv_symbol(symbol):
    """نگاشتِ نمادِ داخلی به نمادِ ویجتِ TradingView."""
    s = (symbol or "").strip().upper()
    crypto = {"BTCUSDT": "BINANCE:BTCUSDT", "ETHUSDT": "BINANCE:ETHUSDT",
              "SOLUSDT": "BINANCE:SOLUSDT", "BNBUSDT": "BINANCE:BNBUSDT",
              "XRPUSDT": "BINANCE:XRPUSDT", "DOGEUSDT": "BINANCE:DOGEUSDT"}
    metals = {"XAUUSD": "OANDA:XAUUSD", "XAGUSD": "OANDA:XAGUSD",
              "XPTUSD": "OANDA:XPTUSD", "XPDUSD": "OANDA:XPDUSD",
              "GOLD": "OANDA:XAUUSD"}
    oil = {"WTI": "TVC:USOIL", "BRENT": "TVC:UKOIL"}
    if s in crypto:
        return crypto[s]
    if s in metals:
        return metals[s]
    if s in oil:
        return oil[s]
    # فارکسِ استاندارد ۶ حرفی → FX_IDC
    if len(s) == 6 and s.isalpha():
        return "FX_IDC:" + s
    return s


def start_alarm_worker():
    t = threading.Thread(target=_alarm_worker, daemon=True)
    t.start()
    return t


# ═══════════════════════════════════════════════════════════════════
#  آلارمِ فاندمنتال — نوتیفیکیشنِ نیتیو ~۲۴ ساعت پیش از هر خبرِ پرتأثیر (یک‌بار)
# ═══════════════════════════════════════════════════════════════════
_FUND_FIRED_FILE = os.path.join(HOME, "pipfound", "fund_alarms_fired.json")
_fund_lock = threading.Lock()


def _load_fired():
    try:
        with open(_FUND_FIRED_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def _save_fired(fired):
    try:
        os.makedirs(os.path.dirname(_FUND_FIRED_FILE), exist_ok=True)
        tmp = _FUND_FIRED_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sorted(fired), f)
        os.replace(tmp, _FUND_FIRED_FILE)
    except Exception:
        pass


def _fund_alarm_worker():
    """هر ۱۰ دقیقه اخبارِ پرتأثیر را می‌سنجد؛ برای خبری که بینِ ۲۳ تا ۲۵ ساعتِ آینده
    است، یک‌بار نوتیفیکیشنِ نیتیوِ مک می‌فرستد (ساعتِ اعلام به‌وقتِ تهران + جهتِ اثر)."""
    if FUND is None:
        return
    while True:
        try:
            with _fund_lock:
                fired = _load_fired()
            data = FUND.build(hours=48)
            changed = False
            for e in (data.get("events") or []):
                if e.get("impact") != "High":
                    continue
                h = e.get("in_hours", 999)
                key = e.get("iso", "") + "|" + (e.get("title") or "")
                if key in fired:
                    continue
                # پنجره‌ی ~۲۴ ساعت پیش از خبر (۲۳–۲۵ ساعت مانده)
                if 23 <= h <= 25:
                    a = e.get("analysis") or {}
                    ttl = e.get("title_fa") or e.get("title") or "خبرِ اقتصادی"
                    ccy = e.get("country_fa") or e.get("country") or ""
                    beat = (a.get("beat") or {})
                    gold = (beat.get("gold") or ["", "", ""])
                    msg = (f"{e.get('tehran','')} — {ccy}. "
                           f"عددِ قوی‌تر → {beat.get('ccy_dir','')}، "
                           f"طلا/نقره {gold[1]}. برای تحلیلِ کامل کلیدِ 📰 فاندمنتال را بزن.")
                    _notify_mac(f"📰 فردا: {ttl}", msg)
                    fired.add(key)
                    changed = True
            # پاک‌سازیِ کلیدهای قدیمی (خبرهایی که گذشته‌اند) تا فایل بی‌نهایت رشد نکند
            if changed:
                live = {e.get("iso", "") + "|" + (e.get("title") or "")
                        for e in (data.get("events") or [])}
                fired = {k for k in fired if k in live}
                with _fund_lock:
                    _save_fired(fired)
        except Exception:
            traceback.print_exc()
        time.sleep(600)


def start_fund_alarm_worker():
    t = threading.Thread(target=_fund_alarm_worker, daemon=True)
    t.start()
    return t


# ═══════════════════════════════════════════════════════════════════
#  گپ‌بان — هشدارِ خودکارِ «تولدِ گپِ قابلِ اتکا» (A+/A) روی نمادِ تحتِ نظارت
# ═══════════════════════════════════════════════════════════════════
# خواستهٔ کاربر: «وقتی روی نمادهای تحتِ نظارت یک گپِ تازه با نمرهٔ A+ یا A ساخته
# می‌شود هشدار بده، بدونِ اینکه خودم پرسشی بفرستم.» یعنی همان موتورِ پرسشِ گپ
# (`gap_query`) باید خودش دوره‌ای بپرسد و فقط تولدِ گپِ قابلِ اتکا را خبر دهد.
#
# چهار تصمیمِ مهم که این‌جا گرفته شده و در نگهبان/آزمون قفل می‌شوند:
#   ۱) درجه‌های هشدار از خودِ موتور خوانده می‌شوند (`RELIABLE_GRADES`)، نه یک
#      فهرستِ موازی — وگرنه روزی که مرزِ A+ عوض شود، گپ‌بان بی‌صدا از حکمِ اپ
#      جدا می‌افتد و برای گپِ «غیرقابلِ اتکا» هشدار می‌دهد.
#   ۲) دورِ اول **پایه‌گذاریِ بی‌صدا** است: گپ‌های موجودِ همان لحظه در `seen`
#      می‌نشینند و هیچ هشدار نمی‌دهند. وگرنه لحظهٔ ثبتِ نظارت، کاربر برای
#      گپ‌های ازپیش‌موجود سیلیِ نوتیف می‌گرفت — همان شکایتی که دروازهٔ
#      «خفه‌کردنِ نوتیفیکیشن» برایش ساخته شد.
#   ۳) هشدار فقط برای **تولد** است، نه ارتقای درجه: گپِ B که بعداً A+ می‌شود
#      خبر نمی‌دهد؛ چون گپِ تازه‌ای ساخته نشده (خواستهٔ کاربر «گپِ تازه» بود).
#   ۴) کلیدِ هویت (`born_ts`+نوع+کف+سقف) نمی‌گذارد یک گپ در هر دور دوباره
#      هشدار بدهد؛ و چون زمانِ تولد داخلِ کلید است، گپِ دیگری که روی همان قیمت
#      ساخته شود «تازه» شمرده می‌شود.
#
# منطقِ تصمیم **خالص** است (`gap_watch_decide`) و I/O جدا مانده تا بشود بدونِ
# شبکه آزمودش کرد.
GAP_WATCH_INTERVAL = 300      # ثانیه — پویشِ گپ‌بان (کارِ سنگین‌تر از آلارمِ قیمت)
GAP_WATCH_HITS_MAX = 20       # چند هشدارِ آخر در فایل نگه داشته شود


def _gapwatch_grades():
    """درجه‌هایی که هشدار می‌دهند — از خودِ موتور، نه یک فهرستِ موازی."""
    try:
        return tuple(G.RELIABLE_GRADES)
    except Exception:
        return ("A+", "A")


def _gap_key(gap):
    """هویتِ پایدارِ یک گپ — جلوگیری از هشدارِ تکراری در دورهای بعدی."""
    return "%s|%s|%s|%s" % (gap.get("born_ts"), gap.get("type"),
                            gap.get("bottom"), gap.get("top"))


def gap_watch_decide(seen, seeded, current_all, current_reliable):
    """تصمیمِ خالصِ گپ‌بان → (seenِ تازه، کلیدهای نیازمندِ هشدار، پایه‌گذاری‌شده؟).

    بدونِ هیچ I/O، تا همان «کی باید خبر بگیرد؟» بدونِ شبکه آزمون‌پذیر باشد؛
    کارگر فقط اجرا می‌کند.
    `current_all`: کلیدِ همهٔ گپ‌های پویش‌شده (برای هرس).
    `current_reliable`: کلیدِ زیرمجموعه‌ای که امروز A+/A است (برای هشدار).
    """
    seen = [k for k in (seen or []) if k]
    cur = [k for k in (current_all or []) if k]
    if not seeded:
        # دورِ اول = پایه‌گذاریِ بی‌صدا (تصمیمِ ۲ در بالای همین بخش).
        return (sorted(set(cur)), [], True)
    rel = [k for k in (current_reliable or []) if k]
    fresh = [k for k in rel if k not in set(seen)]
    merged = seen + fresh
    if cur:
        # هرس فقط وقتی پویش چیزی دیده باشد: پویشِ خالی یا خرابِ گذرا نباید `seen`
        # را پاک کند، وگرنه دورِ بعد برای همان گپ‌های قدیمی دوباره هشدار می‌رفت.
        keep = set(cur)
        merged = [k for k in merged if k in keep]
    return (sorted(set(merged)), fresh, True)


def _gap_watch_once(alarm):
    """یک دورِ پویشِ گپ‌بان برای یک نظارت → (وصلهٔ آلارم، هشدارهای تازه).

    داده **یک‌بار** خوانده می‌شود و هر گپِ بازِ همان تایم‌فریم با گامِ ۱۲بندیِ
    حکم نمره می‌گیرد؛ پس هزینهٔ هر دور یک fetch است، نه یک fetch به‌ازای هر گپ.
    """
    sym = str(alarm.get("symbol") or "").strip().upper()
    tf = str(alarm.get("tf") or "").strip().lower()
    if not sym or tf not in G.TF_LADDER:
        return None, []
    bars, d = G.load(sym, tf, 300)
    htf = G.tf_above(tf)
    d_htf = None
    if htf:
        try:
            _, d_htf = G.load(sym, htf, 300)
        except Exception:
            d_htf = None      # بی‌داده‌بودنِ تایم‌فریمِ بالا نباید پویش را بشکند
    grades = _gapwatch_grades()
    all_keys, reliable = [], []
    for f in (d.get("FVG_unfilled") or []):
        try:
            v = G.gap_verdict(bars, tf, f.get("bottom"), f.get("top"),
                              d=d, d_htf=d_htf, htf=htf, sym=sym)
        except Exception:
            continue
        if not v.get("ok") or not v.get("found"):
            continue
        key = _gap_key(v.get("gap") or f)
        all_keys.append(key)
        if v.get("grade") in grades:
            reliable.append((key, v))
    seen, fresh, seeded = gap_watch_decide(
        alarm.get("seen"), alarm.get("seeded"), all_keys, [k for k, _ in reliable])
    byk = dict(reliable)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    hits = []
    for k in fresh:
        v = byk.get(k) or {}
        gp = v.get("gap") or {}
        sc = v.get("score") or {}
        gp_fa = "صعودی" if gp.get("type") == "bullish" else "نزولی"
        hits.append({
            "at": now, "key": k, "symbol": sym, "tf": tf,
            "grade": v.get("grade"), "state_fa": v.get("state_fa"),
            "bottom": gp.get("bottom"), "top": gp.get("top"),
            "percent": sc.get("percent"),
            "why": ("%s %s · گپِ %s %s–%s · %s · امتیازِ تأیید %s٪"
                    % (sym, tf, gp_fa, gp.get("bottom"), gp.get("top"),
                       v.get("grade"), sc.get("percent"))),
        })
    patch = {
        "seen": seen, "seeded": seeded, "last_scan": now,
        "last_price": round(bars[-1]["c"], 5),
        "scanned": len(all_keys), "reliable_now": len(reliable),
        "alerts": int(alarm.get("alerts") or 0) + len(hits),
        "hits": (list(alarm.get("hits") or []) + hits)[-GAP_WATCH_HITS_MAX:],
    }
    return patch, hits


def _gap_watch_worker():
    """هر GAP_WATCH_INTERVAL ثانیه نظارت‌های گپ را می‌پوید و برای تولدِ گپِ
    قابلِ اتکا یک نوتیفیکیشنِ نیتیو می‌فرستد (یک‌بار به‌ازای هر گپ)."""
    while True:
        try:
            with _alarms_lock:
                alarms = _load_alarms()
            for a in [x for x in alarms
                      if x.get("mode") == "gap" and x.get("active", True)]:
                try:
                    patch, hits = _gap_watch_once(a)
                except Exception:
                    traceback.print_exc()
                    continue
                if not patch:
                    continue
                # اول ذخیره، بعد نوتیف: اگر پروسه بینِ این دو بمیرد، یک هشدارِ
                # گم‌شده بهتر از هشدارِ تکراریِ هر دور است. نوشتن با **بازخوانی و
                # ادغام بر اساسِ id** است تا ویرایشِ کاربر در همان فاصله (حذف یا
                # خاموش‌کردنِ نظارت) پاک نشود.
                with _alarms_lock:
                    cur = _load_alarms()
                    found = False
                    for x in cur:
                        if str(x.get("id")) == str(a.get("id")):
                            x.update(patch)
                            found = True
                            break
                    if not found:
                        continue     # کاربر همان‌موقع حذفش کرد — چیزی نمی‌نویسیم
                    _save_alarms(cur)
                for h in hits:
                    _notify_mac("🧩 گپِ قابلِ اتکا — %s %s" % (h["symbol"], h["tf"]),
                                h.get("why") or "")
        except Exception:
            traceback.print_exc()
        time.sleep(GAP_WATCH_INTERVAL)


def start_gap_watch_worker():
    t = threading.Thread(target=_gap_watch_worker, daemon=True)
    t.start()
    return t


# ── بازنگریِ کدِ در حالِ اجرا (revision) ──────────────────────────────────────
# چرا: پایتون کد را *لحظهٔ استارت* می‌خواند. اگر بعد از ادغام، همان پروسهٔ قدیمی
# سرو کند، رابطِ کهنه دیده می‌شود و دقیقاً شبیهِ «کلیدها گم شدند» به‌نظر می‌رسد،
# در حالی که کد سالم است. اینجا ثبت می‌کنیم چه کدی در حافظه بار شده و دیسک
# الان چه چیزی دارد تا «کهنه سرو شدن» بی‌درنگ قابلِ دیدن باشد.
REV_ROOT = os.path.dirname(os.path.abspath(__file__))
# فایل‌هایی که تعیین می‌کنند کدام رابط سرو می‌شود (نه داده‌های زمانِ اجرا)
REV_TRACKED = [
    "app.py", "selfcheck.py", "confluence.py", "smc_engine.py", "backtest.py",
    "macro_context.py", "fundamental.py", "sw.js", "manifest.webmanifest",
]


def _rev_track_imported():
    """هر ماژولِ هم‌پوشه‌ای که واقعاً import شده را به فهرستِ ردیابی اضافه می‌کند.

    چرا لازم شد: همین فهرستِ دستی یک بار ماژولِ تازه (`risk.py`) را از قلم
    انداخته بود؛ نتیجه‌اش این بود که ویرایشِ آن ماژول هیچ‌وقت ری‌استارتِ خودکار را
    تریگر نمی‌کرد و پروسه تا ابد نسخهٔ قدیمیِ آن ماژول را سرو می‌کرد — بی‌صدا،
    دقیقاً همان «کهنه سرو شدن»ی که این مکانیزم برای بستنش ساخته شد.
    """
    # BK/AB هم عمداً این‌جایند: ویرایشِ ماژولِ انتقال/پشتیبان باید مثلِ بقیه
    # ری‌استارتِ خودکار را تریگر کند، وگرنه پروسه نسخهٔ قدیمی را سرو می‌کند.
    for mod in (C, E, BT, M, FUND, RK, BK, AB):
        try:
            p = getattr(mod, "__file__", None)
            if not p:
                continue
            p = os.path.abspath(p)
            if os.path.dirname(p) != REV_ROOT:
                continue          # ماژولِ همسایه (مثلِ ژورنال) مسیرِ دیگری دارد
            name = os.path.basename(p)
            if name not in REV_TRACKED:
                REV_TRACKED.append(name)
        except Exception:
            pass


_rev_track_imported()
_BOOT_TS = time.time()
_BOOT_MONO = time.monotonic()
_PROC_PID = os.getpid()


def _rev_git(root):
    """SHA/شاخه/dirty را با git می‌خواند؛ بدونِ git یا بیرونِ ریپو → None."""
    import subprocess
    out = {"sha": None, "sha_full": None, "branch": None, "dirty": None}

    def _git(*args):
        try:
            r = subprocess.run(["git", "-C", root, *args],
                               capture_output=True, text=True, timeout=4)
            return r.stdout.strip() if r.returncode == 0 else None
        except Exception:
            return None

    full = _git("rev-parse", "HEAD")
    if full:
        out["sha_full"] = full
        out["sha"] = full[:7]
        out["branch"] = _git("rev-parse", "--abbrev-ref", "HEAD")
        st = _git("status", "--porcelain")
        out["dirty"] = bool(st) if st is not None else None
    return out


def _rev_mtimes():
    files = {}
    for name in REV_TRACKED:
        try:
            files[name] = os.path.getmtime(os.path.join(REV_ROOT, name))
        except OSError:
            files[name] = None
    return files


def _fmt_ts(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


# ── ری‌استارتِ خودکارِ «کهنه» ─────────────────────────────────────────────
# چرا: حتی با نشانگرِ بازنگری، کاربر باید خودش دخالت کند. اینجا سرور خودش می‌فهمد
# کدِ روی دیسک تازه‌تر از پروسهٔ خودش است، کدِ تازه را اول **اعتبارسنجی** می‌کند
# (تا هرگز پروسهٔ سالم را برای یک ویرایشِ خراب نکشد)، صبر می‌کند هیچ درخواستی
# در جریان نباشد، و بعد با `os.execv` خود را در همان PID از نو اجرا می‌کند.
# همان PID مهم است: جابِ launchd و ثبتِ پیش‌نمایش با همان شناسه معتبر می‌مانند.
def _env_float(name, default):
    try:
        return float(os.environ.get(name, "") or default)
    except Exception:
        return default


_REV_WATCH = {
    "enabled": (os.environ.get("PIPFOUND_AUTORESTART", "1").strip().lower()
                not in ("0", "false", "no", "off")),
    "interval": max(1.0, _env_float("PIPFOUND_AUTORESTART_INTERVAL", 5.0)),
    "settle": max(0.0, _env_float("PIPFOUND_AUTORESTART_SETTLE", 3.0)),
    "max_wait_idle": max(0.0, _env_float("PIPFOUND_AUTORESTART_MAXWAIT", 180.0)),
    "restarts": 0,
    "waiting": False,
    "blocked": None,        # کدِ تازه روی دیسک سالم نبود / exec نشد
    "blocked_mtime": None,
    "drift_pair": None,     # «loaded>disk» که در حالِ دیده‌شدن است (برای آرامشِ SHA)
    "drift_since": None,
}
_REV_LOCK = threading.Lock()

_REV_BOOT = {
    "boot_ts": _BOOT_TS,
    "boot_iso": _fmt_ts(_BOOT_TS),
    "pid": _PROC_PID,
    "files": _rev_mtimes(),
    "git": _rev_git(REV_ROOT),
}


def _rev_state_file():
    return os.path.join(HOME, "pipfound", "autorestart.json")


def _rev_state_read():
    """آخرین ری‌استارتِ خودکار — از فایل می‌خواند تا بعد از exec هم باقی بماند."""
    try:
        with open(_rev_state_file(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _rev_state_write(rec):
    fp = _rev_state_file()
    try:
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        tmp = fp + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, indent=2)
        os.replace(tmp, fp)
    except Exception as e:
        print("⚠️ ثبتِ وضعیتِ ری‌استارت ناموفق: %s" % e, flush=True)


# ── نامِ کشِ سرویس‌ورکر: جای‌گذارِ بازنگریِ کد (auto-versioning) ──────────────
# در `sw.js` نامِ کش به‌شکلِ `pipfound-__CACHE_REV__` نوشته شده و همین‌جا سرِ سرو
# با بازنگریِ کدِ روی دیسک پر می‌شود. چرا لازم است: نامِ دستیِ «v1» یعنی ارتقای
# کش به یادِ آدم وابسته است؛ اگر یادت برود، `activate` هیچ کشی را پاک نمی‌کند،
# پوستهٔ کهنه با تازه قاطی می‌شود و کاربرِ آفلاین هم نمی‌فهمد نسخهٔ تازه‌ای آمده.
CACHE_REV_TOKEN = "__CACHE_REV__"
_CACHE_REV_MEM: dict[str, str | None] = {"val": None}


def cache_rev():
    """بازنگریِ کوتاهِ کد برای نامِ کشِ سرویس‌ورکر.

    اول SHAِ گیتِ روی دیسک (همان چیزی که چیپِ بازنگری نشان می‌دهد، با نشانِ
    «-d» اگر درخت کثیف باشد)، و اگر گیت نبود هشِ محتوای فایل‌های رابط — تا در
    هیچ حالتی «یخ‌زده» نمانَد. یک‌بار در عمرِ پروسه حساب می‌شود؛ خودِ اپ موقعِ
    تغییرِ کد ری‌استارت می‌شود، پس مقدار در حافظه همیشه بازنگریِ همان کد است."""
    if _CACHE_REV_MEM["val"]:
        return _CACHE_REV_MEM["val"]
    rev = ""
    try:
        disk = code_rev().get("disk") or {}
        sha = (disk.get("sha") or "").strip()
        if sha:
            rev = sha[:7]
            if disk.get("dirty"):
                h = hashlib.sha256()
                for name in REV_TRACKED:
                    h.update(name.encode("utf-8") + b"\0")
                    try:
                        with open(os.path.join(REV_ROOT, name), "rb") as f:
                            h.update(f.read())
                    except OSError:
                        h.update(b"missing")
                rev += "-d-" + h.hexdigest()[:12]
    except Exception:
        rev = ""
    if not rev:                       # بدونِ گیت: هشِ محتوا (همیشه در دسترس)
        h = hashlib.sha1()
        for n in REV_TRACKED:
            try:
                with open(os.path.join(REV_ROOT, n), "rb") as f:
                    h.update(f.read())
            except Exception:
                continue
        rev = h.hexdigest()[:8]
    _CACHE_REV_MEM["val"] = rev
    return rev


def code_rev():
    """بازنگریِ کدِ بارشده در برابرِ دیسک + وضعیتِ ری‌استارتِ خودکار.

    stale=True یعنی چیزی روی دیسک تازه‌تر از استارتِ این پروسه است (یا SHA عوض
    شده)، پس نسخه‌ای که سرو می‌شود کهنه است.
    """
    now_files = _rev_mtimes()
    changed = []
    for name, mt in now_files.items():
        base = _REV_BOOT["files"].get(name)
        if mt is None:
            continue
        if base is None or mt > base + 1e-6:
            changed.append({"file": name, "mtime": _fmt_ts(mt), "mtime_epoch": mt})
    disk_git = _rev_git(REV_ROOT)
    loaded = _REV_BOOT["git"]
    sha_drift = (disk_git.get("sha") or None) != (loaded.get("sha") or None)
    stale = bool(changed) or sha_drift
    with _REV_LOCK:
        ar = {"enabled": _REV_WATCH["enabled"],
              "interval_s": _REV_WATCH["interval"],
              "settle_s": _REV_WATCH["settle"],
              "restarts": _REV_WATCH["restarts"],
              "waiting": _REV_WATCH["waiting"],
              "blocked": _REV_WATCH["blocked"]}
    ar["last"] = _rev_state_read()
    if not stale:
        note = "کدِ سروشده با دیسک یکی است"
    elif ar["blocked"]:
        note = "نسخه‌ی کهنه سرو می‌شود و کدِ تازه سالم نیست — ری‌استارت انجام نمی‌شود"
    elif ar["enabled"]:
        note = "نسخه‌ی کهنه سرو می‌شود — ری‌استارتِ خودکار به‌زودی انجام می‌شود"
    else:
        note = "نسخه‌ی کهنه سرو می‌شود — ری‌استارتِ خودکار خاموش است؛ اپ را از نو بالا بیاور"
    return {
        "ok": True,
        "stale": stale,
        "pid": _PROC_PID,
        "uptime_s": round(time.monotonic() - _BOOT_MONO, 1),
        "boot_ts": _REV_BOOT["boot_ts"],
        "boot_local": _REV_BOOT["boot_iso"],
        "loaded": loaded,
        "disk": disk_git,
        "sha_drift": sha_drift,
        "changed_files": changed,
        "tracked_files": [{"file": n, "mtime_epoch": m} for n, m in now_files.items()],
        "autorestart": ar,
        "note": note,
    }


def _rev_argv():
    """دستورِ خودِ همین پروسه برای اجرای دوباره (orig_argv پرچم‌هایی مثلِ -u را نگه می‌دارد)."""
    argv = getattr(sys, "orig_argv", None)
    if argv:
        return list(argv)
    return [sys.executable, "-u"] + list(sys.argv)


def _rev_validate():
    """کدِ تازه روی دیسک قبل از ری‌استارت اعتبارسنجی می‌شود.

    بدونِ این مرحله، یک ویرایشِ نیمه‌کاره/خراب سرورِ سالم را می‌کشت.

    **قوانینِ سنجش باید از خودِ دیسک بیایند، نه از حافظه.** اگر با همان
    `selfcheck`ی که موقعِ بوت import شده سنجیده شود، پروسه هرگز نمی‌تواند
    *اصلاحِ خودِ نگهبان* را بپذیرد: نسخهٔ کهنهٔ درونِ حافظه رکوردهای تازه را با
    قوانینِ قدیم قضاوت می‌کند و یک مثبتِ کاذبِ کهنه تا ابد «کدِ تازه خراب است»
    می‌دهد — قفلِ خودارجاعی که سرور را روی نسخهٔ قدیم زندانی می‌کند، درحالی‌که
    خودِ درخت روی دیسک سالم است. پس سنجش در یک **زیرفرایندِ جدا** با همان
    `selfcheck.py`ِ روی دیسک اجرا می‌شود (دقیقاً همان چیزی که CI اجرا می‌کند).
    اگر زیرفرایند ممکن نشد، به نسخهٔ بارشده برمی‌گردیم ولی همان را صریح در
    `detail` می‌گوییم تا «سبزِ» بی‌اعتبار شبیهِ سبزِ واقعی به‌نظر نرسد.
    """
    script = os.path.join(REV_ROOT, "selfcheck.py")
    if os.path.exists(script):
        try:
            p = subprocess.run([sys.executable, script, "--root", REV_ROOT, "--json"],
                               cwd=REV_ROOT, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=180)
            rep = json.loads((p.stdout or b"").decode("utf-8", "replace"))
            if rep.get("ok"):
                return True, "selfcheck ✅ (قوانینِ روی دیسک)"
            return False, (" | ".join(rep.get("problems") or [])[:400]
                           or "selfcheck ❌")
        except Exception as e:
            why = "اجرای زیرفرایندیِ selfcheck ممکن نشد: %s" % e
    else:
        why = "selfcheck.py روی دیسک نیست"
    try:
        import selfcheck as SC
        rep = SC.run_checks(REV_ROOT)
        if rep.get("ok"):
            return True, "selfcheck ✅ (نسخهٔ بارشده — %s)" % why
        return False, " | ".join(rep.get("problems") or [])[:400] or "selfcheck ❌"
    except Exception as e:
        return False, "selfcheck در دسترس نیست: %s (%s)" % (e, why)


def _rev_restart(rev, detail, guard_key=None):
    files = [c["file"] for c in (rev.get("changed_files") or [])]
    from_sha = (rev.get("loaded") or {}).get("sha")
    to_sha = (rev.get("disk") or {}).get("sha")
    if guard_key is None:
        guard_key = max([c["mtime_epoch"] for c in (rev.get("changed_files") or [])]
                        or [None])
    with _REV_LOCK:
        _REV_WATCH["restarts"] += 1
        _REV_WATCH["drift_pair"] = None
        _REV_WATCH["drift_since"] = None
    _rev_state_write({"at": _fmt_ts(time.time()), "from": from_sha, "to": to_sha,
                      "files": files, "detail": detail, "pid": _PROC_PID})
    print("♻️ کدِ تازه روی دیسک دیده شد (%s) — ری‌استارتِ خودکار [%s] · %s → %s"
          % (", ".join(files) or "فقط SHA عوض شده", detail,
             from_sha or "?", to_sha or "?"), flush=True)
    try:
        for h in (sys.stdout, sys.stderr):
            try:
                h.flush()
            except Exception:
                pass
        os.execv(sys.executable, _rev_argv())
    except Exception as e:
        with _REV_LOCK:
            _REV_WATCH["blocked"] = {"at": _fmt_ts(time.time()),
                                     "detail": "ری‌استارت انجام نشد: %s" % e}
            _REV_WATCH["blocked_mtime"] = guard_key
        print("⚠️ ری‌استارتِ خودکار ممکن نشد (%s) — روی همین نسخه ادامه می‌دهم."
              % e, flush=True)


def _rev_watch_once():
    """یک دورِ بررسی: کهنه است؟ کدِ تازه سالم است؟ درخواستی در جریان نیست؟ → ری‌استارت.

    دو نشانه‌ی مستقلِ «کهنه» هر دو باید محرک باشند:
      · mtimeِ فایل‌های تعیین‌کننده‌ی رابط تازه‌تر از استارتِ پروسه شده باشد؛
      · SHAِ HEAD روی دیسک با SHAِ بارشده فرق کند — کامیتی که هیچ‌کدام از آن
        فایل‌های فهرست‌شده را لمس نکرده (مستندات/CI/ابزار) هم پروسه را کهنه
        می‌کند. اگر این شاخه نادیده گرفته شود، چیپ تا ابد قرمز می‌ماند و می‌گوید
        «ری‌استارت در راه است» ولی هیچ‌وقت نمی‌آید — بی‌صدا نسخه‌ی کهنه سرو می‌شود.
    """
    if not _REV_WATCH["enabled"]:
        return False
    rev = code_rev()
    changed = rev.get("changed_files") or []
    drift = bool(rev.get("sha_drift"))
    if not changed and not drift:
        with _REV_LOCK:
            _REV_WATCH["blocked"] = None
            _REV_WATCH["blocked_mtime"] = None
            _REV_WATCH["drift_pair"] = None
            _REV_WATCH["drift_since"] = None
        return False

    if changed:
        settle_from = max(c["mtime_epoch"] for c in changed)
    else:
        # هیچ mtimeی برای مقایسه نداریم، پس خودِ «دیده‌شدنِ دریفت» مرجعِ آرامش است
        # تا وسطِ یک checkout/pullِ نیمه‌کاره ری‌استارت نکنیم.
        pair = "%s>%s" % ((rev.get("loaded") or {}).get("sha"),
                           (rev.get("disk") or {}).get("sha"))
        with _REV_LOCK:
            if _REV_WATCH["drift_pair"] != pair or _REV_WATCH["drift_since"] is None:
                _REV_WATCH["drift_pair"] = pair
                _REV_WATCH["drift_since"] = time.time()
            settle_from = _REV_WATCH["drift_since"]
    newest = settle_from
    # شاید همین حالا مشغولِ نوشتنِ فایل/گیت هستیم → کمی صبر کن
    if time.time() - settle_from < _REV_WATCH["settle"]:
        return False
    # همان فایلِ خرابی که قبلاً رد شده بود را دوباره اعتبارسنجی نکن (بی‌فایده و گران)
    with _REV_LOCK:
        if _REV_WATCH["blocked"] and _REV_WATCH["blocked_mtime"] == newest:
            return False
    ok, detail = _rev_validate()
    if not ok:
        with _REV_LOCK:
            fresh = _REV_WATCH["blocked"] is None
            _REV_WATCH["blocked"] = {"at": _fmt_ts(time.time()), "detail": detail}
            _REV_WATCH["blocked_mtime"] = newest
        if fresh:
            print("⚠️ کدِ تازه روی دیسک هست ولی سالم نیست (%s) — روی نسخه‌ی فعلی می‌مانم."
                  % detail, flush=True)
        return False
    # نسخهٔ تازه تأیید شد ⇒ وضعیتِ «متوقف» دیگر معنا ندارد و نباید در
    # /api/revision بمانَد (وگرنه چیپ دروغ می‌گوید «کدِ تازه خراب است»).
    with _REV_LOCK:
        _REV_WATCH["blocked"] = None
        _REV_WATCH["blocked_mtime"] = None
    # تمیز: تا هیچ درخواستی در جریان نباشد صبر کن (تا وسطِ یک تحلیل قطع نشود)
    with _REV_LOCK:
        _REV_WATCH["waiting"] = True
    try:
        waited = 0.0
        while not _REQ_IDLE.is_set() and waited < _REV_WATCH["max_wait_idle"]:
            time.sleep(0.2)
            waited += 0.2
    finally:
        with _REV_LOCK:
            _REV_WATCH["waiting"] = False
    _rev_restart(rev, detail, guard_key=newest)
    return True


def _rev_watch_worker():
    time.sleep(min(4.0, max(1.0, _REV_WATCH["interval"])))
    while True:
        time.sleep(max(1.0, _REV_WATCH["interval"]))
        try:
            _rev_watch_once()
        except Exception:
            traceback.print_exc()


import base64 as _i18n_b64, zlib as _i18n_zlib
_I18N_B64 = (
    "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"
)


_I18N_JSON_CACHE = [None]


def _i18n_json():
    """JSON آمادهٔ دیکشنریِ انگلیسی (فشرده و کش‌شده) برای تزریق در صفحه."""
    if _I18N_JSON_CACHE[0] is None:
        try:
            raw = _i18n_zlib.decompress(_i18n_b64.b64decode(_I18N_B64)).decode("utf-8")
            _I18N_JSON_CACHE[0] = (raw.replace("<", "\\u003c")
                                   .replace("\\u2028", "\\\\u2028")
                                   .replace("\\u2029", "\\\\u2029"))
        except Exception:
            _I18N_JSON_CACHE[0] = "{}"
    return _I18N_JSON_CACHE[0]


HTML = r"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>pipfound — تحلیلگرِ اسمارت‌مانی (SMC / ICT)</title>
<meta name="theme-color" content="#0b0f17">
<link rel="icon" href="/icon-192.png">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="pipfound">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" href="/icon-180.png">
<script>
/* نگهبانِ بوت: اگر اسکریپتِ اصلی به هر دلیلی از کار بیفتد، به‌جای صفحه‌ی مرده هشدار بده */
window.__pipfoundBooted = false;
function pipfoundBootWarn(){
  if(document.getElementById("bootWarn")) return;
  var b=document.body; if(!b){ setTimeout(pipfoundBootWarn, 120); return; }
  var d=document.createElement("div"); d.id="bootWarn";
  d.setAttribute("style","position:fixed;top:0;left:0;right:0;z-index:2147483647;background:#7f1d1d;"+
    "color:#fff;padding:10px 14px;font:13px/1.8 system-ui,Tahoma,sans-serif;text-align:center;"+
    "box-shadow:0 6px 24px rgba(0,0,0,.5)");
  d.textContent="⚠️ بخشی از کدِ این صفحه خطای نحوی دارد (دکمه‌ها بی‌اثر می‌شوند). اپ را ببند و دوباره باز کن؛ "+
    "نگهبانِ سلامت خودش نسخه‌ی سالمِ قبلی را برمی‌گرداند. بررسیِ دستی: python3 selfcheck.py";
  b.appendChild(d);
}
window.addEventListener("error", function(e){
  if(window.__pipfoundBooted) return;
  if(e && e.message && String(e.message).indexOf("Script error")>=0) return;
  pipfoundBootWarn();
});
setTimeout(function(){ if(!window.__pipfoundBooted) pipfoundBootWarn(); }, 3000);
</script>
<style>
:root{
  --bg:#0b0f17; --panel:#141a26; --panel2:#1b2333; --line:#28324a;
  --txt:#e8eefc; --muted:#8a97b3; --accent:#4da3ff; --accent2:#22d3a5;
  --good:#22c55e; --bad:#ef4444; --warn:#f59e0b; --half:#eab308;
  --grade-ap:#22d3a5; --grade-a:#4ade80; --grade-b:#facc15; --grade-c:#fb923c; --grade-no:#64748b;
}
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(1200px 600px at 80% -10%,#16223b 0%,var(--bg) 55%);
  color:var(--txt);font-family:-apple-system,BlinkMacSystemFont,"Vazirmatn","Segoe UI",Tahoma,sans-serif;
  min-height:100vh;padding:28px 16px}
.wrap{max-width:920px;margin:0 auto}
.header{display:flex;align-items:center;gap:12px;margin-bottom:6px}
h1{font-size:22px;margin:0;font-weight:700;letter-spacing:.2px;
  background:linear-gradient(135deg,var(--accent),var(--accent2));-webkit-background-clip:text;background-clip:text;color:transparent}
.sub{color:var(--muted);font-size:13px;margin:2px 0 22px}
.revchip{font-size:11px;color:var(--muted);border:1px solid var(--line);
  background:var(--panel2);border-radius:999px;padding:4px 10px;white-space:nowrap;cursor:default;
  font-family:ui-monospace,SFMono-Regular,Menlo,monospace;direction:ltr;transition:.15s}
.revchip.warn{color:var(--warn);border-color:#a16207;background:#2a1f05}
.revchip.bad{color:#fca5a5;border-color:#7f1d1d;background:#2a0a0a}
.chiprow{margin-left:auto;display:flex;gap:8px;align-items:center;flex-wrap:wrap;justify-content:flex-end}
/* بنرِ تازگیِ داده/بازار در کارتِ نتیجه — قبل از پلن خوانده می‌شود */
.datanote{margin:10px 0 4px;padding:9px 12px;border-radius:12px;font-size:12.5px;line-height:1.8;
  border:1px solid var(--line);background:var(--panel2);direction:rtl}
.datanote b{font-weight:700}
.datanote-why{margin-top:3px;font-size:12px;opacity:.92}
.datanote.data-ok{color:#4ade80;border-color:rgba(74,222,128,.35)}
.datanote.data-warn{color:var(--warn);border-color:#a16207;background:#2a1f05}
.datanote.data-closed{color:#fca5a5;border-color:#7f1d1d;background:#2a0a0a}
/* پنلِ ریسک — سرمایه/درصد/سقف‌ها + وضعیتِ امروز (ژورنال) */
.riskpanel{margin-top:12px;padding:0;overflow:hidden;border:1px solid var(--line);
  border-radius:14px;background:var(--panel2)}
.risktitle{font-size:12.5px;color:var(--muted);font-weight:700;margin-bottom:9px;line-height:1.8}
.riskrow{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.rinp{background:var(--panel);border:1px solid var(--line);border-radius:10px;color:var(--txt);
  font-size:14px;padding:8px 10px;outline:none;width:104px;direction:ltr;text-align:center;
  font-family:ui-monospace,SFMono-Regular,Menlo,monospace;transition:.15s}
.rinp:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(77,163,255,.18)}
.rinp.wide{width:132px}
.riskbtn{background:var(--accent);color:#04241b;border:0;border-radius:10px;padding:9px 16px;
  font-family:inherit;font-size:13px;font-weight:700;cursor:pointer}
.riskbtn:disabled{opacity:.5;cursor:default}
.riskstat{margin-top:9px;font-size:12px;color:var(--muted);line-height:1.9}
.riskstat b{color:var(--txt)}
.riskstat .bad{color:#fca5a5}
.riskstat .good{color:var(--good)}
.riskstat .warn{color:var(--warn)}
/* بنرِ هشدار/وضعیتِ ریسک در کارتِ نتیجه */
.riskwarn{margin:10px 0 4px;padding:9px 12px;border-radius:12px;font-size:12.5px;line-height:1.9;
  border:1px solid #7f1d1d;background:#2a0a0a;color:#fca5a5;direction:rtl}
.riskwarn.caution{border-color:#a16207;background:#2a1f05;color:var(--warn)}
.riskwarn.quiet{border-color:var(--line);background:var(--panel2);color:var(--muted)}
.riskwarn ul{margin:4px 0 0;padding-inline-start:18px}
/* سلول‌های سایزِ پوزیشن در کارتِ پلن */
.pcell.size{background:rgba(34,211,165,.10);border-color:rgba(34,211,165,.35)}
.pcell.size .v{color:var(--accent2)}
.sizenote{margin-top:8px;font-size:11.5px;color:var(--muted);line-height:1.85}
.card{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:20px;
  box-shadow:0 20px 50px rgba(0,0,0,.35)}
.searchrow{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.inp{flex:1;min-width:200px;background:var(--panel2);border:1px solid var(--line);border-radius:12px;
  color:var(--txt);font-size:16px;padding:14px 16px;outline:none;transition:.15s}
.inp:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(77,163,255,.18)}
.styles{display:flex;gap:6px;background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:4px}
.styles button{background:transparent;border:0;color:var(--muted);padding:10px 14px;border-radius:9px;
  cursor:pointer;font-size:14px;font-weight:600;transition:.15s}
.styles button.active{background:linear-gradient(135deg,var(--accent),var(--accent2));color:#04121f}
.go{background:linear-gradient(135deg,var(--accent),var(--accent2));border:0;color:#04121f;font-weight:800;
  font-size:16px;padding:14px 26px;border-radius:12px;cursor:pointer;transition:.15s}
.go:hover{filter:brightness(1.08)}
.go:disabled{opacity:.55;cursor:not-allowed}
/* دکمه‌ی خاصِ سیلوربولت — رنگِ متمایزِ بنفش/طلایی */
.sb-btn{background:linear-gradient(135deg,#a855f7,#f59e0b);border:0;color:#0b0f17;font-weight:800;
  font-size:15px;padding:14px 20px;border-radius:12px;cursor:pointer;transition:.15s;
  box-shadow:0 0 0 1px rgba(168,85,247,.4),0 4px 18px rgba(168,85,247,.25)}
.sb-btn:hover{filter:brightness(1.08)}
.sb-btn.active{outline:2px solid #f59e0b;outline-offset:2px}
/* کارتِ پنجره‌ی سیلوربولت */
.sbwin{margin-top:16px;background:linear-gradient(135deg,rgba(168,85,247,.10),rgba(245,158,11,.08));
  border:1px solid rgba(168,85,247,.4);border-radius:14px;padding:16px}
.sbwin h3{margin:0 0 10px;font-size:15px;color:#e8eefc}
.sbwin .sb-state{font-size:15px;font-weight:800;margin-bottom:8px}
.sbwin .sb-open{color:#22d3a5}
.sbwin .sb-shut{color:#f59e0b}
.sbwin .sb-timer{font-variant-numeric:tabular-nums;font-size:22px;font-weight:900;color:#f59e0b}
.sbwin .sb-steps{margin:12px 0 0;padding:0;list-style:none;font-size:13px;line-height:1.9;color:#c8d2ea}
.sbwin .sb-steps li{padding-right:20px;position:relative}
.sbwin .sb-steps li::before{content:"◆";position:absolute;right:0;color:#a855f7;font-size:11px;top:3px}
/* انتخابِ سریعِ نماد: در نمای اصلیِ صفحه **هیچ کلیدی** دیده نمی‌شود؛ این پنل فقط
   وقتی نشانگر یا فوکوس داخلِ کادرِ نماد می‌رود باز می‌شود (مثلِ یک کشویی زیرِ کادر). */
.chips{position:absolute;top:calc(100% + 6px);inset-inline:0;z-index:60;display:none;
  flex-direction:column;gap:9px;background:var(--panel);border:1px solid var(--line);
  border-radius:14px;padding:12px;box-shadow:0 18px 40px rgba(0,0,0,.55);
  max-height:min(430px,64vh);overflow:auto}
.chips.open{display:flex}
/* وقتی زیرِ کادر جا نیست (پنجره‌ی باریک)، پنل به بالای کادر برمی‌گردد */
.chips.above{top:auto;bottom:calc(100% + 6px)}
/* و اگر ردیفِ دکمه‌ها همان‌جا را گرفته باشد، پنل از زیرِ کلِ ردیفِ جستجو باز
   می‌شود (موقعیتش با JS ست می‌شود) تا هیچ کنترلی را نپوشاند. */
.chips.docked{position:fixed;inset:auto;z-index:70}
.chipgroup{display:flex;gap:7px;flex-wrap:wrap;align-items:center}
.chiplbl{color:var(--accent);font-size:11px;font-weight:700;background:var(--panel2);
  border:1px solid var(--line);border-radius:8px;padding:4px 9px;white-space:nowrap}
.chiphint{color:var(--muted);font-size:11px;opacity:.85;margin-top:-2px}
.symwrap{position:relative;flex:1;min-width:200px;display:flex}
/* پنلِ تنظیماتِ بک‌تست */
.btpanel{margin-top:14px}
.btrow{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.btlbl{color:var(--muted);font-size:13px;font-weight:600;white-space:nowrap}
.btinp{background:var(--panel2);border:1px solid var(--line);border-radius:10px;color:var(--txt);
  padding:9px 12px;font-size:14px;font-family:inherit;min-width:150px;direction:ltr;text-align:right}
.btinp:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(77,163,255,.18);outline:none}
.btinp.wide{min-width:260px;flex:1}
.btinp.narrow{min-width:90px;width:90px}
.bthint{color:var(--muted);font-size:11px;opacity:.8}
.sideseg{display:flex;gap:5px;background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:4px}
.sideseg button{background:transparent;border:0;color:var(--muted);padding:8px 14px;border-radius:8px;
  cursor:pointer;font-size:13px;font-weight:600;font-family:inherit;transition:.15s}
.sideseg button.active{background:linear-gradient(135deg,var(--accent),var(--accent2));color:#04121f}
/* راهنمای تقدم‌وتأخر: بعد از انتخابِ نماد، سبک و دکمه‌ی تحلیل چشمک بزنند */
.styles.awaiting{box-shadow:0 0 0 2px rgba(77,163,255,.35);border-radius:12px}
@keyframes gopulse{0%,100%{box-shadow:0 0 0 0 rgba(77,163,255,.0)}50%{box-shadow:0 0 0 4px rgba(77,163,255,.28)}}
.go.pulse{animation:gopulse 1.6s ease-in-out infinite}
.stephint{color:var(--muted);font-size:12px;margin-top:10px;line-height:1.7;
  border-inline-start:3px solid var(--accent);padding-inline-start:10px;opacity:.9}
.btsug{background:var(--panel2);border:1px solid var(--accent);color:var(--accent);
  padding:7px 12px;border-radius:9px;cursor:pointer;font-size:12px;font-weight:600;
  font-family:inherit;transition:.15s;white-space:nowrap}
.btsug:hover{background:var(--accent);color:#04121f}
.btsug:disabled{opacity:.5;cursor:default}
.btsughint{color:var(--muted);font-size:12px;line-height:1.7;margin:2px 0 4px;
  padding-inline-start:2px}
.btsughint.ok{color:var(--txt)}
.btsughint b{color:var(--accent)}
.sugpick{color:var(--accent);cursor:pointer;text-decoration:underline;font-weight:700}
.chip{background:var(--panel2);border:1px solid var(--line);color:var(--muted);font-size:12px;
  padding:6px 11px;border-radius:20px;cursor:pointer;transition:.15s}
.chip:hover{border-color:var(--accent);color:var(--txt)}
#result{margin-top:22px}
.hidden{display:none}
.status{color:var(--muted);text-align:center;padding:26px 0;font-size:15px}
/* نشانگرِ «در حالِ کار» در متنِ وضعیت: حلقه‌ی گرادیانی با دُمِ محو (نه کمانِ بریده‌ی
   border-top) و چرخشِ نرم — همان زبانِ بصریِ دکمه‌ی بروزرسانی. */
.spin{display:inline-block;width:15px;height:15px;border-radius:50%;vertical-align:-3px;
  margin-inline-start:8px;
  background-image:conic-gradient(from 0turn,rgba(77,163,255,0),rgba(77,163,255,.3) .42turn,
    var(--accent) .92turn,rgba(77,163,255,.9) 1turn),
    linear-gradient(rgba(77,163,255,.16),rgba(77,163,255,.16));
  -webkit-mask:radial-gradient(farthest-side,transparent calc(100% - 2px),#000 calc(100% - 2px));
  mask:radial-gradient(farthest-side,transparent calc(100% - 2px),#000 calc(100% - 2px));
  animation:sp .95s linear infinite}
@keyframes sp{to{transform:rotate(360deg)}}
.err{color:var(--bad);text-align:center;padding:20px;background:rgba(239,68,68,.08);border:1px solid rgba(239,68,68,.3);border-radius:12px}
.warn{color:#eab308;padding:10px 14px;background:rgba(234,179,8,.08);border:1px solid rgba(234,179,8,.35);border-radius:10px;font-size:13px;line-height:1.7}
.btbreak{display:flex;flex-wrap:wrap;gap:16px;margin-top:12px}
.btbcol{flex:1;min-width:220px}
.btbtitle{color:var(--muted);font-size:12px;font-weight:600;margin-bottom:4px}
.bttable.small{margin-top:0;font-size:11.5px}
/* result head */
.rhead{display:flex;flex-wrap:wrap;align-items:center;gap:14px;margin-bottom:16px}
.sym{font-size:26px;font-weight:800}
.dir{padding:5px 12px;border-radius:9px;font-weight:700;font-size:14px}
.dir.up{background:rgba(34,197,94,.15);color:var(--good);border:1px solid rgba(34,197,94,.35)}
.dir.down{background:rgba(239,68,68,.15);color:var(--bad);border:1px solid rgba(239,68,68,.35)}
.dir.flat{background:rgba(100,116,139,.15);color:var(--muted);border:1px solid rgba(100,116,139,.35)}
.price{color:var(--muted);font-size:15px}
.spacer{flex:1}
.grade{font-size:30px;font-weight:900;padding:8px 18px;border-radius:14px;color:#04121f;min-width:64px;text-align:center}
.metaline{color:var(--muted);font-size:13px;margin:-6px 0 14px;display:flex;flex-wrap:wrap;gap:14px}
.metaline b{color:var(--txt)}
/* score bar */
.scorebar{height:12px;background:var(--panel2);border-radius:10px;overflow:hidden;margin:6px 0 4px;border:1px solid var(--line)}
.scorefill{height:100%;border-radius:10px;transition:width .6s cubic-bezier(.2,.8,.2,1)}
.scoretxt{font-size:13px;color:var(--muted);margin-bottom:16px}
/* table */
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{padding:11px 10px;text-align:right;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:12px;background:var(--panel2)}
th:first-child,td:first-child{text-align:center;width:44px}
td.st{font-size:18px;font-weight:800}
td.pts{font-variant-numeric:tabular-nums;color:var(--muted);white-space:nowrap;text-align:center;width:74px}
.det{color:var(--muted);font-size:12.5px}
tr.on td{background:rgba(34,197,94,.05)}
/* plan */
.plan{margin-top:18px;background:var(--panel2);border:1px solid var(--line);border-radius:14px;padding:16px}
.plan h3{margin:0 0 12px;font-size:15px}
.pgrid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}
.pcell{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:11px 12px}
.bttable{width:100%;border-collapse:collapse;margin-top:14px;font-size:12.5px}
.bttable th,.bttable td{border:1px solid var(--line);padding:6px 8px;text-align:center}
.bttable th{background:var(--panel);color:var(--muted);font-weight:600}
.pcell .k{color:var(--muted);font-size:11px;margin-bottom:4px}
.pcell .v{font-size:17px;font-weight:800;font-variant-numeric:tabular-nums}
.pcell.rr .v{color:var(--accent2)}
.stamp{margin:0 0 12px;padding:10px 14px;border-radius:10px;font-size:14px;font-weight:700}
.stamp .stamp-why{font-size:11px;font-weight:400;color:var(--muted);margin-top:6px;line-height:1.6}
.stamp-ok{background:rgba(34,211,165,.12);border:1px solid rgba(34,211,165,.4);color:var(--grade-ap)}
.stamp-no{background:rgba(100,116,139,.12);border:1px solid rgba(100,116,139,.35);color:var(--muted)}
.verdict{margin-top:16px;background:rgba(77,163,255,.08);border-right:3px solid var(--accent);
  padding:12px 14px;border-radius:8px;font-size:14px;line-height:1.7}
/* منوی کرکره‌ایِ ستاپ‌های اسکلپ (آکاردئون) */
.acc{margin-top:16px;display:flex;flex-direction:column;gap:8px}
.acc-item{background:var(--panel2);border:1px solid var(--line);border-radius:12px;overflow:hidden}
.acc-head{width:100%;display:flex;align-items:center;gap:10px;padding:12px 14px;background:transparent;
  border:none;color:var(--txt);font-family:inherit;font-size:14px;font-weight:700;cursor:pointer;text-align:right}
.acc-head:hover{background:rgba(77,163,255,.06)}
.acc-head .arr{margin-right:auto;color:var(--muted);transition:.2s;font-size:12px}
.acc-item.open .acc-head .arr{transform:rotate(180deg)}
.acc-body{display:none;padding:0 14px 14px;font-size:13px;line-height:1.9;color:#c8d2ea;border-top:1px dashed var(--line)}
.acc-item.open .acc-body{display:block}
.acc-path{margin:10px 0;padding:10px 12px;background:rgba(168,85,247,.08);
  border-right:3px solid #a855f7;border-radius:8px;font-size:12.5px;line-height:2}
.acc-path b{color:#d8b4fe}
.acc-stats{display:flex;gap:14px;flex-wrap:wrap;margin-top:8px;font-size:12px;color:var(--muted)}
.acc-stats b{color:var(--accent2)}
/* چراغِ وضعیتِ زنده‌ی هر ستاپ */
/* دکمه و پنلِ ستاپ‌ها — همیشه بالای صفحه، مستقل از کارتِ نتیجه */
.setups-btn{background:linear-gradient(135deg,#059669,#65a30d);border:0;color:#04120b;font-weight:800;
  font-size:15px;padding:14px 18px;border-radius:12px;cursor:pointer;transition:.15s}
.setups-btn:hover{filter:brightness(1.08)}
.setups-btn.active{outline:2px solid #34d399;outline-offset:2px}
/* دکمه‌ی فاندمنتال — رنگِ متمایزِ آبیِ نفتی/فیروزه‌ای */
.fund-btn{background:linear-gradient(135deg,#0ea5e9,#6366f1);border:0;color:#04121f;font-weight:800;
  font-size:15px;padding:14px 20px;border-radius:12px;cursor:pointer;transition:.15s;
  box-shadow:0 0 0 1px rgba(14,165,233,.4),0 4px 18px rgba(99,102,241,.22)}
.fund-btn:hover{filter:brightness(1.08)}
/* دکمه‌های کم‌رنگِ نوارِ ابزار: ↻ بروزرسانی و 📁 آرشیو اقتصادی */
.rf-btn,.ab-btn{background:var(--panel2);border:1px solid var(--line);color:var(--txt);
  font-weight:700;font-size:14px;padding:12px 16px;border-radius:11px;cursor:pointer;
  font-family:inherit;transition:.15s;white-space:nowrap}
.rf-btn:hover,.ab-btn:hover{border-color:var(--accent);color:var(--accent)}
/* حالتِ «آمادهٔ نصبِ مستقیم»: دو تپشِ نرم روی حاشیه — همان زبانِ آرامِ بقیهٔ حالت‌ها */
@keyframes instpulse{0%,100%{box-shadow:0 0 0 0 rgba(77,163,255,0)}45%{box-shadow:0 0 0 6px rgba(77,163,255,.22)}}
.ab-btn.pulsing{border-color:var(--accent);color:var(--accent);animation:instpulse 1.6s ease-in-out 3}
/* پنلِ نصب (داخلِ مودالِ عمومی) */
.inst-h{font-size:13px;font-weight:800;color:var(--accent);margin:16px 0 8px}
.inst-h:first-child{margin-top:0}
.inst-url{background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:10px 14px;
  font-size:14px;font-weight:700;color:var(--txt);direction:ltr;text-align:left;
  user-select:all;overflow-x:auto;white-space:nowrap}
.inst-row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:10px}
.inst-cp{background:linear-gradient(135deg,var(--accent),var(--accent2));border:0;color:#04121f;
  font-weight:800;font-size:13px;padding:9px 16px;border-radius:10px;cursor:pointer;font-family:inherit}
.inst-note{color:var(--muted);font-size:12px;line-height:1.7;flex:1;min-width:200px}
.inst-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
@media(max-width:560px){.inst-grid{grid-template-columns:1fr}}
.inst-card{background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:12px 14px}
.inst-card .t{font-weight:800;font-size:13px;margin-bottom:8px}
.inst-card ol{margin:0;padding-inline-start:18px;color:var(--muted);font-size:12.5px;line-height:2}
.inst-status{margin-top:14px;font-size:12.5px;color:var(--good);font-weight:700}
.inst-warn{margin-top:10px;background:rgba(245,158,11,.08);border:1px solid rgba(245,158,11,.3);
  border-radius:10px;padding:10px 12px;font-size:12px;line-height:1.8;color:#f6d99a}
.rf-btn:disabled,.ab-btn:disabled{opacity:.5;cursor:default}
/* ── دکمه‌ی بروزرسانی: حالتِ «در حالِ انجام» به‌جای گلیفِ چرخانِ متنی ──
   همه‌ی سه حالت (گلیفِ آماده / نشانگرِ چرخان / تیکِ تأیید) در یک اسلاتِ ثابتِ ۱۸px
   روی هم می‌نشینند تا نه اندازه‌ی دکمه بتپد و نه متن جابه‌جا شود. */
/* ── دکمهی بروزرسانی: حالتِ «در حالِ انجام» ──
   همهی سه حالت (گلیفِ آماده / نشانگرِ چرخان / تیکِ تأیید) در یک اسلاتِ ثابتِ ۱۶px روی
   هم مینشینند تا نه اندازهی دکمه بتپد و نه متن جابهجا شود.
   اصلِ طراحی: حرکتِ کم و دقیق. حلقه با سرعتِ *ثابت* میچرخد و فقط دُمش نفس میکشد
   (چرخش با easing در هر دور تند-و-کند میشود و حسِ آماتوری میدهد).
   حالتِ کار با «وضعیتِ» خودِ دکمه دیده میشود (پسزمینه، حاشیه، هاله)، نه با افکت. */
.rf-btn{position:relative;overflow:hidden;display:inline-flex;align-items:center;gap:8px;
  transition:border-color .22s ease,background .22s ease,color .22s ease,box-shadow .3s ease}
.rf-btn.loading{cursor:progress}
.rf-slot{position:relative;width:16px;height:16px;flex:0 0 16px;display:inline-block}
.rf-ico,.rf-spin,.rf-check{position:absolute;inset:0;display:flex;align-items:center;
  justify-content:center;transition:opacity .2s ease,transform .2s ease}
.rf-ico svg,.rf-spin svg,.rf-check svg{width:16px;height:16px;display:block;overflow:visible}
.rf-ico svg path{fill:none;stroke:currentColor;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round}
.rf-spin,.rf-check{opacity:0;transform:scale(.72)}
.rf-spin svg circle{fill:none;stroke-width:2;stroke-linecap:round}
.rf-track{stroke:var(--accent);stroke-opacity:.16}
.rf-arc{stroke:var(--accent);transform-origin:50% 50%}
.rf-check svg path{fill:none;stroke:var(--good);stroke-width:2.6;stroke-linecap:round;stroke-linejoin:round}
.rf-live{position:absolute;width:1px;height:1px;margin:-1px;padding:0;overflow:hidden;
  clip:rect(0 0 0 0);white-space:nowrap;border:0}
/* هنگامِ کار: گلیف کنار می‌رود، حلقه‌ی بدونِ‌سر ظاهر می‌شود و نوارِ نازکِ پایین می‌خزد */
/* هنگامِ کار: گلیف کنار میرود و حلقه ظاهر میشود — چرخشِ خطی، دُمِ نفسکش.
   دکمه در این حالت disabled است؛ عمداً محو نمیشود تا وضعیتِ کار *روشن* دیده شود. */
.rf-btn.loading:disabled,.rf-btn.ok:disabled{opacity:1}
.rf-btn.loading{color:var(--txt);border-color:var(--accent);
  background:linear-gradient(180deg,rgba(77,163,255,.14),rgba(77,163,255,.05));
  box-shadow:0 0 0 1px rgba(77,163,255,.18),0 6px 20px rgba(77,163,255,.14)}
.rf-btn.loading .rf-ico{opacity:0;transform:scale(.72)}
.rf-btn.loading .rf-spin{opacity:1;transform:none}
.rf-btn.loading .rf-spin svg{animation:rfrot .9s linear infinite}
.rf-btn.loading .rf-arc{stroke-dasharray:8 49;animation:rfdash 1.5s ease-in-out infinite}
.rf-btn.loading .rf-lbl{opacity:.9}
/* تأییدِ پایان: تیک «کشیده» می‌شود (بدونِ پرشِ رنگ) */
/* تأییدِ پایان: تیک «کشیده» میشود و دکمه بهآرامی به رنگِ سالم میگراید */
.rf-btn.ok{border-color:var(--good);color:var(--good);
  background:linear-gradient(180deg,rgba(52,211,153,.16),rgba(52,211,153,.05));
  box-shadow:0 0 0 1px rgba(52,211,153,.2),0 6px 20px rgba(52,211,153,.16)}
.rf-btn.ok .rf-ico{opacity:0;transform:scale(.72)}
.rf-btn.ok .rf-spin{opacity:0;transform:scale(.72)}
.rf-btn.ok .rf-check{opacity:1;transform:none}
.rf-btn.ok .rf-check svg path{stroke-dasharray:24;stroke-dashoffset:24;animation:rfdraw .36s cubic-bezier(.2,.9,.3,1) .04s forwards}
/* «چیزی برای بروزرسانی نیست»: کلید لحظه‌ای نارنجی می‌شود تا کلیکِ بی‌واکنش بی‌پاسخ نمانَد */
.rf-btn.need{border-color:var(--warn);color:var(--warn);
  background:linear-gradient(180deg,rgba(245,158,11,.16),rgba(245,158,11,.05));
  box-shadow:0 0 0 1px rgba(245,158,11,.2),0 6px 20px rgba(245,158,11,.14)}
.rf-btn.need .rf-lbl{opacity:.95}
@keyframes rfrot{to{transform:rotate(360deg)}}
@keyframes rfdash{0%{stroke-dasharray:8 49;stroke-dashoffset:8}
  50%{stroke-dasharray:30 27;stroke-dashoffset:-8}
  100%{stroke-dasharray:8 49;stroke-dashoffset:-49}}
@keyframes rfdraw{to{stroke-dashoffset:0}}
/* احترام به کاهشِ حرکت (دسترسی‌پذیری): فقط یک تپشِ نرم، بدونِ چرخش و نور */
@media (prefers-reduced-motion: reduce){
  .rf-btn.loading .rf-spin svg,.rf-btn.loading .rf-arc{animation:none}
  .rf-btn.loading .rf-arc{stroke-dasharray:30 27}
  .spin,.rf-btn.loading .rf-spin{animation:rfsoft 1.6s ease-in-out infinite}
}
@keyframes rfsoft{0%,100%{opacity:.45}50%{opacity:1}}
/* مودالِ عمومی (پنجره‌ی آرشیو و …) */
.modal-overlay{position:fixed;inset:0;background:rgba(2,6,14,.72);display:flex;
  align-items:center;justify-content:center;z-index:120;padding:20px}
.modal-box{background:var(--panel);border:1px solid var(--line);border-radius:16px;
  width:100%;max-width:660px;max-height:82vh;overflow:auto;box-shadow:0 30px 80px rgba(0,0,0,.55)}
.modal-head{display:flex;align-items:center;justify-content:space-between;gap:10px;
  padding:14px 18px;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--panel)}
.modal-head h3{margin:0;font-size:16px}
.modal-close{background:transparent;border:1px solid var(--line);color:var(--muted);width:30px;height:30px;
  border-radius:8px;cursor:pointer;font-family:inherit;font-size:16px;line-height:1}
.modal-close:hover{border-color:var(--bad);color:var(--bad)}
.modal-content{padding:14px 18px;font-size:13.5px;line-height:1.9}
.arc-ev{background:var(--panel2);border:1px solid var(--line);border-radius:12px;
  padding:12px 14px;margin-bottom:10px}
.arc-t{font-weight:800;font-size:14.5px}
.arc-t .arc-en{color:var(--muted);font-size:12px;font-weight:600;margin-inline-start:6px}
.arc-m{color:var(--muted);font-size:12.5px;margin-top:4px}
.arc-i{margin-top:6px;color:var(--muted);font-size:12.5px}
.arc-v{margin-top:7px;font-size:13px;font-weight:800;padding:7px 10px;border-radius:9px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.arc-v.v-up{background:rgba(46,204,113,.14);color:#2ecc71;border:1px solid rgba(46,204,113,.35)}
.arc-v.v-dn{background:rgba(231,76,60,.14);color:#e74c3c;border:1px solid rgba(231,76,60,.35)}
.arc-v.v-fl{background:rgba(149,165,166,.14);color:#95a5a6;border:1px solid rgba(149,165,166,.35)}
.arc-v .arc-num{font-size:15px}
.arc-v .arc-vnote{font-weight:600;font-size:11.5px;color:var(--muted)}
.arc-note{color:var(--muted);font-size:12px;border-top:1px dashed var(--line);
  padding-top:10px;margin-top:8px;line-height:1.9}
.arc-empty{color:var(--muted);text-align:center;padding:18px;font-size:13px}
.setups-panel{display:none;margin-top:12px;background:var(--panel);border:1px solid var(--line);
  border-radius:14px;padding:14px}
.setups-panel.open{display:block}
.sp-head{font-size:14px;font-weight:800;margin-bottom:10px}
.lamp{font-size:12px;font-weight:700;padding:4px 10px;border-radius:8px;white-space:nowrap}
.lamp.g{background:rgba(34,197,94,.15);color:var(--good);border:1px solid rgba(34,197,94,.35)}
.lamp.y{background:rgba(245,158,11,.13);color:var(--warn);border:1px solid rgba(245,158,11,.32)}
.lamp.r{background:rgba(239,68,68,.12);color:var(--bad);border:1px solid rgba(239,68,68,.3)}
.acc-why{margin-top:10px;padding:8px 12px;background:rgba(77,163,255,.07);border-right:3px solid var(--accent);
  border-radius:6px;font-size:12.5px;color:#dbe6ff}
.badge{display:inline-block;font-size:12px;padding:4px 10px;border-radius:8px;margin:2px 4px 2px 0}
.badge.kz{background:rgba(245,158,11,.12);color:var(--warn);border:1px solid rgba(245,158,11,.3)}
.badge.g-green{background:rgba(34,197,94,.12);color:var(--good);border:1px solid rgba(34,197,94,.3)}
.badge.g-amber{background:rgba(245,158,11,.12);color:var(--warn);border:1px solid rgba(245,158,11,.3)}
.badge.g-red{background:rgba(239,68,68,.12);color:var(--bad);border:1px solid rgba(239,68,68,.3)}
.upcoming{color:var(--muted);font-size:12px;margin-top:8px}
.jrnrow{margin-top:16px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.jbtn{background:var(--accent2);color:#04241b;border:none;border-radius:10px;
  padding:10px 18px;font-size:14px;font-weight:700;cursor:pointer;font-family:inherit}
.jbtn:hover{filter:brightness(1.08)}
.jbtn:disabled{opacity:.5;cursor:default}
.jmsg{font-size:13px;color:var(--muted)}
.jmsg.good{color:var(--accent2)}
.jmsg.bad{color:#ff6b6b}
/* OTE panel */
.ote{margin-top:16px;border-radius:14px;padding:16px}
.ote.ote-in{background:rgba(34,197,94,.10);border:1px solid rgba(34,197,94,.4)}
.ote.ote-out{background:rgba(245,158,11,.10);border:1px solid rgba(245,158,11,.4)}
.ote-head{font-size:15px;font-weight:800;margin-bottom:6px}
.ote-body{font-size:14px;line-height:1.7;margin-bottom:10px}
.ote-nums{display:flex;gap:20px;flex-wrap:wrap;font-size:14px;margin-bottom:12px}
.ote-nums b{color:var(--txt);font-variant-numeric:tabular-nums}
.alarm-btn{background:var(--warn);color:#231600;border:none;border-radius:10px;
  padding:10px 18px;font-size:14px;font-weight:700;cursor:pointer;font-family:inherit}
.alarm-btn:hover{filter:brightness(1.08)}
.alarm-btn:disabled{opacity:.5;cursor:default}
/* alarms dock */
.alarms-dock{margin-top:22px;background:var(--panel);border:1px solid var(--line);
  border-radius:18px;padding:18px}
.alarms-dock h2{font-size:16px;margin:0;display:flex;align-items:center;gap:8px}
/* ── کرکره‌های نمای اصلی: آلارم‌ها · تنظیماتِ بک‌تست · مدیریتِ ریسک · پشتیبانِ داده ──
   خواستهٔ کاربر: هیچ‌کدام از این بخش‌های «نگهداری» در نمای اصلی همیشه‌باز نباشند؛
   هر کدام یک نوارِ کلیدپذیر است و بدنه‌اش فقط با کلیک باز می‌شود تا صفحه شلوغ و
   بچه‌گونه دیده نشود. الگو همان کرکره‌ی «ستاپ‌ها»ست. */
.fold-head{margin:0;font-size:16px}
.fold-toggle{width:100%;display:flex;align-items:center;gap:10px;padding:16px 18px;
  background:transparent;border:none;color:var(--txt);font-family:inherit;
  font-size:16px;font-weight:800;cursor:pointer;text-align:right;white-space:nowrap}
.fold-toggle:hover{background:rgba(77,163,255,.06)}
.fold-toggle .arr{margin-right:auto;color:var(--muted);transition:.2s;font-size:12px}
.fold.open .fold-toggle .arr{transform:rotate(180deg)}
.fold-st{margin-right:8px;font-weight:600;font-size:12px;color:var(--muted);
  min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fold-body{display:none}
.fold.open .fold-body{display:block}
.fold-note{color:var(--muted);font-size:12px;margin:10px 0 0;line-height:1.8}
/* پوستهٔ هر بخش: خودِ نوار پدینگ دارد، پس پوسته پدینگِ اضافه نمی‌گیرد */
.alarms-dock.fold{padding:0;overflow:hidden}
.alarms-body{padding:0 18px 18px}
.btpanel.fold{margin-top:14px}
/* ⚠ این بدنه عمداً flex نیست: یک قاعدهٔ نمایشی روی خودِ هر بدنه (مثلِ display:flex)
   با قاعدهٔ پنهان‌بودنِ پیش‌فرض هم‌ارزش می‌شود و ترتیبِ متن تعیین می‌کند — یعنی
   پنل می‌تواند همیشه‌باز بماند (همین در اجرای زنده لو رفت و حالا
   selfcheck.fold_panels_problems هم آن را می‌گیرد). فاصله‌ها با marginِ فرزندان. */
.bt-body{padding-top:12px;border-top:1px dashed var(--line)}
.bt-body > * + *{margin-top:10px}
.risk-body{padding:0 12px 10px}
.bk-dock{padding:0;overflow:hidden}
.bk-body{padding:0 18px 16px;border-top:1px dashed var(--line)}
/* ⚠ مثلِ بقیهٔ بدنه‌ها عمداً هیچ `display`ی روی `.gap-body` نیست — وگرنه
   پنهان‌بودنِ پیش‌فرضِ کرکره بی‌اثر می‌شود و پنل همیشه‌باز می‌مانَد
   (selfcheck.fold_panels_problems همین را می‌گیرد). */
.gap-body{padding:0 18px 16px;border-top:1px dashed var(--line)}
.gap-body > * + *{margin-top:10px}
.gap-grid{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.gap-ck{display:flex;align-items:flex-start;gap:8px;background:var(--panel2);
  border:1px solid var(--line);border-radius:10px;padding:8px 12px;margin-bottom:6px;font-size:13px}
.gap-ck.ok{border-color:rgba(34,197,94,.35)}
.gap-ck.no{border-color:rgba(239,68,68,.3)}
.gap-ck .gstw{color:var(--muted);font-variant-numeric:tabular-nums;white-space:nowrap}
.gap-lvl{display:flex;gap:14px;flex-wrap:wrap;font-size:13px;color:var(--muted);
  font-variant-numeric:tabular-nums;background:var(--panel2);border:1px solid var(--line);
  border-radius:10px;padding:9px 12px}
.gap-lvl b{color:var(--txt)}
.gap-near{font-size:12.5px;color:var(--muted);line-height:1.9;font-variant-numeric:tabular-nums}
.alarm-item{display:flex;align-items:center;gap:10px;flex-wrap:wrap;background:var(--panel2);
  border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-bottom:8px;font-size:13px}
.alarm-item.trig{border-color:rgba(34,197,94,.5);background:rgba(34,197,94,.08)}
.alarm-item .asym{font-weight:800;font-size:15px}
.alarm-item .arng{color:var(--muted);font-variant-numeric:tabular-nums}
.alarm-item .astat{margin-right:auto}
.alarm-item .apx{color:var(--muted);font-variant-numeric:tabular-nums}
.pill{font-size:11px;padding:3px 9px;border-radius:20px;font-weight:700}
.pill.waiting{background:rgba(245,158,11,.15);color:var(--warn)}
.pill.hit{background:rgba(34,197,94,.18);color:var(--good)}
.adel{background:transparent;border:1px solid var(--line);color:var(--muted);
  border-radius:8px;padding:5px 10px;cursor:pointer;font-family:inherit;font-size:12px}
.adel:hover{border-color:var(--bad);color:var(--bad)}
.aempty{color:var(--muted);font-size:13px;text-align:center;padding:14px}
/* live chart + screenshots */
.livewrap{margin-top:22px;background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:18px}
.livewrap h2{font-size:16px;margin:0 0 12px;display:flex;align-items:center;gap:8px}
.tv-box{position:relative;border-radius:12px;overflow:hidden;border:1px solid var(--line);height:420px;background:var(--panel2)}
.tv-box iframe{width:100%;height:100%;border:0;display:block}
.uprow{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:14px}
.upbtn{background:var(--accent);color:#04121f;border:none;border-radius:10px;padding:11px 18px;
  font-size:14px;font-weight:700;cursor:pointer;font-family:inherit}
.upbtn:hover{filter:brightness(1.08)}
.upbtn:disabled{opacity:.5;cursor:default}
.upnote{flex:1;min-width:180px;background:var(--panel2);border:1px solid var(--line);border-radius:10px;
  color:var(--txt);font-size:14px;padding:11px 14px;outline:none}
/* پشتیبانِ خودکار: زمان‌بندی + فهرستِ نسخه‌های نگه‌داشته‌شده */
input.abnum{flex:0 0 86px;min-width:86px;text-align:center;direction:ltr;
  font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.ablabel{display:flex;align-items:center;gap:7px;font-size:13px;color:var(--txt);cursor:pointer;
  background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:11px 14px}
.ablabel input{width:16px;height:16px;accent-color:var(--accent);cursor:pointer;margin:0}
#abList{margin-top:10px;display:flex;flex-direction:column;gap:6px}
.abrow{display:flex;gap:10px;align-items:center;flex-wrap:wrap;background:var(--panel2);
  border:1px solid var(--line);border-radius:10px;padding:8px 12px;font-size:12.5px}
.abrow .abname{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;direction:ltr;color:var(--txt)}
.abrow .abmeta{color:var(--muted);font-variant-numeric:tabular-nums}
.abrow .abrestore{margin-inline-start:auto;padding:6px 12px;font-size:12px}
.shotgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px;margin-top:14px}
.shot{background:var(--panel2);border:1px solid var(--line);border-radius:12px;overflow:hidden}
.shot img{width:100%;height:150px;object-fit:cover;cursor:pointer;display:block;background:#000}
.shot .meta{padding:8px 10px;font-size:12px;color:var(--muted)}
.shot .meta b{color:var(--txt)}
.shot .sdel{background:transparent;border:1px solid var(--line);color:var(--muted);border-radius:7px;
  padding:4px 9px;cursor:pointer;font-family:inherit;font-size:11px;margin-top:6px}
.shot .sdel:hover{border-color:var(--bad);color:var(--bad)}
.lightbox{position:fixed;inset:0;background:rgba(0,0,0,.85);display:none;align-items:center;justify-content:center;
  z-index:100;padding:24px;cursor:zoom-out}
.lightbox.on{display:flex}
.lightbox img{max-width:95%;max-height:95%;border-radius:10px;box-shadow:0 20px 60px rgba(0,0,0,.6)}
/* بنرِ «نسخهٔ تازه» — پیش‌فرض پنهان؛ فقط وقتی سرویس‌ورکرِ تازه در انتظار است
   با کلاسِ show دیده می‌شود (کاربرِ آفلاین نباید بی‌خبر بماند) */
.updbar{position:fixed;inset-inline:12px;bottom:14px;max-width:720px;margin-inline:auto;z-index:120;
  display:none;align-items:center;gap:10px;flex-wrap:wrap;padding:11px 14px;border-radius:14px;
  background:linear-gradient(135deg,#0ea5e9,#6366f1);color:#04121f;font-size:13px;font-weight:700;
  box-shadow:0 12px 34px rgba(0,0,0,.5)}
.updbar.show{display:flex}
.updbar.warn{background:linear-gradient(135deg,#f59e0b,#ef4444);color:#2a1206}
.updbar span{flex:1 1 190px;line-height:1.7}
.updbtn,.updlater{border:0;border-radius:9px;padding:7px 14px;cursor:pointer;font-family:inherit;
  font-size:12.5px;font-weight:700}
.updbtn{background:#04121f;color:#e6f6ff}
.updbtn:hover{filter:brightness(1.25)}
.updlater{background:rgba(4,18,31,.16);color:#04121f}
.updlater:hover{background:rgba(4,18,31,.3)}
.foot{color:var(--muted);font-size:11px;text-align:center;margin-top:22px;line-height:1.8}
@media(max-width:560px){.pgrid{grid-template-columns:repeat(2,1fr)}.styles{width:100%}.styles button{flex:1}}
/* i18n: LTR layout tweaks when English is active */
#langBtn{cursor:pointer;font-family:inherit}
html[dir="ltr"] .chiprow{margin-left:0;margin-right:auto;justify-content:flex-start}
html[dir="ltr"] .fold-toggle,html[dir="ltr"] .acc-head,html[dir="ltr"] th,html[dir="ltr"] td{text-align:left}
html[dir="ltr"] .fold-toggle .arr,html[dir="ltr"] .acc-head .arr,html[dir="ltr"] .alarm-item .astat{margin-right:0;margin-left:auto}
html[dir="ltr"] .fold-st{margin-right:0;margin-left:8px}
html[dir="ltr"] .verdict,html[dir="ltr"] .acc-why{border-right:0;border-left:3px solid var(--accent)}
html[dir="ltr"] .sbwin .sb-steps li{padding-right:0;padding-left:20px}
html[dir="ltr"] .sbwin .sb-steps li::before{right:auto;left:0}
html[dir="ltr"] .datanote,html[dir="ltr"] .riskwarn{direction:ltr}
html[dir="ltr"] .inp{direction:ltr;text-align:left}
html[dir="ltr"] .back{display:inline-block}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div>
      <h1>pipfound</h1>
    </div>
    <div class="chiprow">
      <button id="langBtn" class="revchip" type="button" title="Switch language / تغییر زبان">EN</button>
      <span id="dataChip" class="revchip" title="تازگیِ داده و باز/بسته بودنِ بازار — اگر آخرین کندلِ بسته کهنه باشد یا بازار بسته باشد، تحلیل «آماده‌سازی» است نه سیگنالِ ورود.">داده …</span>
      <span id="revChip" class="revchip" title="بازنگریِ کدِ در حالِ اجرا — SHA بارشده، زمانِ استارتِ پروسه، و اینکه کدِ سروشده با فایل‌های روی دیسک یکی است یا نه.">rev …</span>
    </div>
  </div>

  <div class="card">
    <div class="searchrow">
      <div class="symwrap">
        <input id="sym" class="inp" placeholder="نامِ نماد… مثل XAUUSD، EURUSD، WTI، SPX500، NVDA"
               title="نامِ نماد را این‌جا بنویس (طلا/نقره، جفت‌ارزهای مهم، کامودیتی، اندیکس، استاک و کریپتو). نشانگر را داخلِ همین کادر ببر (یا روی آن کلیک کن) تا فهرستِ نمادها زیرِ کادر باز شود و یکی را انتخاب کنی. با انتخاب/تایپِ نماد، سبک و دکمه‌ی تحلیل چشمک می‌زنند؛ هیچ‌چیز خودکار اجرا نمی‌شود."
               list="syms" autocomplete="off">
        <datalist id="syms"></datalist>
        <div class="chips" id="chips"></div>
      </div>
      <div class="styles" id="styles">
        <button data-k="scalp" title="سبکِ اسکالپ — تایم‌فریمِ پایین. فقط سبک را عوض می‌کند؛ تحلیل را خودکار اجرا نمی‌کند.">اسکالپ</button>
        <button data-k="day" class="active" title="سبکِ روزانه (پیش‌فرض). فقط سبک را عوض می‌کند؛ تحلیل را خودکار اجرا نمی‌کند.">روزانه</button>
        <button data-k="swing" title="سبکِ سوینگ — تایم‌فریمِ بالا. فقط سبک را عوض می‌کند؛ تحلیل را خودکار اجرا نمی‌کند.">سوینگ</button>
      </div>
      <button id="go" class="go" title="تحلیلِ زنده‌ی همین لحظه: امتیاز، تایم‌فریمِ ورود، پلنِ عددی و درجه را می‌دهد.">تحلیل کن</button>
      <button id="bt" class="go" style="background:#334155" title="بک‌تستِ walk-forward روی داده‌ی تاریخی؛ پنلِ تنظیماتِ بازه/تایم‌فریم/جهت را باز می‌کند.">بک‌تست</button>
      <button id="sbBtn" class="sb-btn" title="استراتژیِ سیلوربولتِ نیویورک روی تایمِ ۱ دقیقه — فقط در پنجره‌ی ۰۹:۰۰ تا ۱۱:۰۰ به‌وقتِ نیویورک معتبر است (اوجِ فعالیتِ روز). با کلیک، سبک روی این استراتژی می‌رود، تحلیلِ ۱m اجرا می‌شود و تایمرِ ساعتِ ۹ نمایش داده می‌شود.">🎯 سیلوربولت نیویورک</button>
      <button id="setupsBtn" class="setups-btn" title="چهار ستاپِ پیشنهادیِ اسکلپ با وضعیتِ زنده: 🟢 تأییدِ قوی · 🟡 منتظرِ شرایط · 🔴 شرایط نیست. چراغ‌ها از آخرین تحلیل به‌روز می‌شوند؛ با کلیک روی هر ردیف مسیرِ ستاپ باز می‌شود.">📚 ستاپ‌ها</button>
      <button id="fundBtn" class="fund-btn" title="اخبارِ اقتصادیِ پرتأثیر (GDP، تورم، اشتغال، نرخِ بهره) یک روز پیش از اعلام — ساعتِ دقیقِ اعلام به‌وقتِ نیویورک و تهران، به‌همراهِ تحلیلِ اثرِ هر خبر روی جفت‌ارزهای مهم و طلا/نقره. با کلیک، صفحه‌ی جداگانه‌ی فاندمنتال در تبِ نو باز می‌شود.">📰 فاندمنتال</button>
      <button id="refreshBtn" class="rf-btn" title="همان نمادِ آخرین تحلیل را دوباره با دیتای زنده می‌گیرد — بدونِ رفرشِ کلِ صفحه. از همان بارگذاری فعال است: اگر در این صفحه تحلیلی باشد همان را با دیتای زنده بازتازه می‌کند، وگرنه آخرین تحلیلِ ثبت‌شده را می‌گیرد؛ اگر چیزی نباشد فقط پیام می‌دهد — پنجره‌ای باز نمی‌کند.">
        <span class="rf-slot" aria-hidden="true">
          <span class="rf-ico"><svg viewBox="0 0 24 24"><path d="M23 4v6h-6"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg></span>
          <span class="rf-spin"><svg viewBox="0 0 24 24"><circle class="rf-track" cx="12" cy="12" r="9"/><circle class="rf-arc" cx="12" cy="12" r="9"/></svg></span>
          <span class="rf-check"><svg viewBox="0 0 24 24"><path d="M5 12.8l4.3 4.3L19 7.4"/></svg></span>
        </span>
        <span class="rf-lbl">بروزرسانی</span>
        <span class="rf-live" role="status" aria-live="polite"></span>
      </button>
      <button id="archiveBtn" class="ab-btn" title="اخبارِ اقتصادیِ پرتأثیرِ ۶ ساعتِ گذشته — هر خبر با ارز، ساعتِ اعلام، نتیجهٔ قطعیِ اعلام‌شده (عددِ Actual + صعودی/نزولی) و تأثیرِ همین نتیجه روی جفت‌ارزها و طلا/نقره؛ در همین صفحه به‌شکلِ پنجره باز می‌شود.">📁 آرشیو اقتصادی</button>
      <button id="installBtn" class="ab-btn" title="همین اپ را به‌شکلِ آیکونِ مستقل روی گوشی/تبلت/کامپیوتر نصب کن — آدرسِ قابل‌اشتراک و راهنمای هر دستگاه.">📲 نصب روی دستگاه</button>
    </div>
    <div id="setupsPanel" class="setups-panel">
      <div class="sp-head">📚 ستاپ‌های پیشنهادی <span class="jmsg" id="spState">— اول یک تحلیل بگیر تا چراغ‌ها روشن شوند</span></div>
      <div id="spList"></div>
    </div>
    <div id="btPanel" class="fold btpanel">
      <h2 class="fold-head"><button id="btToggle" class="fold-toggle" type="button"
            aria-expanded="false" aria-controls="btBody"
            title="تنظیماتِ بک‌تست: بازهٔ تاریخی، تایم‌فریم‌های دلخواه، جهتِ مجاز و عمقِ پیمایش. برای دیدنِ کادرها روی همین نوار کلیک کن.">
        🧪 تنظیماتِ بک‌تست <span class="arr" aria-hidden="true">▾</span>
      </button></h2>
      <div class="fold-body bt-body" id="btBody">
      <div class="btrow">
        <span class="btlbl">بازه‌ی بک‌تست (تاریخِ روی چارت):</span>
        <input id="btFrom" class="btinp" type="text" placeholder="از — مثل 2026-06-01" autocomplete="off"
               title="تاریخِ شروعِ بازه‌ی بک‌تست (روی چارت). خالی = خودکار (کندل‌های اخیر). قالب: 2026-06-01">
        <input id="btTo" class="btinp" type="text" placeholder="تا — مثل 2026-08-13" autocomplete="off"
               title="تاریخِ پایانِ بازه‌ی بک‌تست (روی چارت). خالی = خودکار (کندل‌های اخیر). قالب: 2026-08-13">
        <button id="btSuggest" class="btsug" type="button"
                title="بر اساسِ عمقِ پیمایش و دیتای در دسترس، حداقلِ تاریخِ معتبر را در کادرها پیشنهاد می‌دهد. اول نماد و سبک را انتخاب کن.">بازه‌ی پیشنهادی ↧</button>
      </div>
      <div class="btsughint" id="btSugHint"></div>
      <div class="btrow">
        <span class="btlbl">تایم‌فریمِ دلخواه (فرکتالی):</span>
        <input id="btTfs" class="btinp wide" type="text" placeholder="مثلاً 4h,1h,15m,5m — خالی = طبقِ سبک"
               title="تایم‌فریم‌های دلخواهِ فرکتالی، با کاما جدا: «4h,1h,15m,5m». اولی = بایاسِ بالا، آخری = ورود. بر سبک اولویت دارد؛ خالی = طبقِ سبک.">
      </div>
      <div class="btrow">
        <span class="btlbl">جهتِ مجاز:</span>
        <div class="sideseg" id="btSide">
          <button data-s="both" class="active" title="هر دو جهتِ خرید و فروش را بک‌تست کن (پیش‌فرض).">هر دو</button>
          <button data-s="long" title="فقط سیگنال‌های خرید (long) را بک‌تست کن.">فقط خرید</button>
          <button data-s="short" title="فقط سیگنال‌های فروش (short) را بک‌تست کن.">فقط فروش</button>
        </div>
        <span class="btlbl" style="margin-inline-start:14px">عمقِ پیمایش:</span>
        <input id="btWalk" class="btinp narrow" type="number" min="100" max="8000" step="100" value="2000"
               title="عمقِ پیمایشِ walk-forward = تعدادِ کندلِ ورودی که ماشین روی آن قدم‌به‌قدم جلو می‌رود. برای نمونه‌ی آماریِ معتبر ≥ ۲۰۰۰ توصیه می‌شود.">
      </div>
      </div>
    </div>
    <div class="riskpanel fold" id="riskPanel">
      <h2 class="fold-head"><button id="rkToggle" class="fold-toggle" type="button"
            aria-expanded="false" aria-controls="rkBody"
            title="مدیریتِ ریسک: سرمایه، درصدِ ریسکِ هر معامله و سقفِ ضررِ روزانه/ریسکِ باز — تا کنارِ هر پلن «سایزِ پوزیشن» و ریسکِ دلاری‌اش را بدهد. برای دیدنِ کادرها روی همین نوار کلیک کن.">
        💰 مدیریتِ ریسک <span class="fold-st jmsg" id="rkState">در حالِ خواندن…</span>
        <span class="arr" aria-hidden="true">▾</span>
      </button></h2>
      <div class="fold-body risk-body" id="rkBody">
      <div class="risktitle">سرمایه و درصدِ ریسکت را بده تا کنارِ هر پلن «سایزِ پوزیشن» و ریسکِ دلاری‌اش را بدهد، و سقفِ ضررِ روزانه/تمرکزِ معاملات را هم بپاید.</div>
      <div class="riskrow">
        <span class="btlbl">سرمایه</span>
        <input id="rkBalance" class="rinp wide" type="number" min="0" step="100" autocomplete="off"
               title="سرمایه‌ی حساب (به ارزِ حساب، پیش‌فرض دلار). سایزِ پوزیشن از همین عدد و درصدِ ریسک حساب می‌شود.">
        <span class="btlbl">ریسکِ هر معامله (٪)</span>
        <input id="rkRisk" class="rinp" type="number" min="0" max="100" step="0.1" autocomplete="off"
               title="درصدی از سرمایه که در هر معامله ریسک می‌کنی (پیش‌فرض ۱٪). سایز = (سرمایه × این درصد) ÷ فاصله‌ی استاپ.">
        <span class="btlbl">سقفِ ضررِ روزانه (٪)</span>
        <input id="rkDaily" class="rinp" type="number" min="0" max="100" step="0.5" autocomplete="off"
               title="اگر ضررِ محقق‌شده‌ی امروز به این درصد برسد، اپ ورودِ جدید را مسدود می‌کند، درجه را سقف C می‌زند و مهرِ ورود صادر نمی‌کند.">
        <span class="btlbl">سقفِ ریسکِ باز (٪)</span>
        <input id="rkOpen" class="rinp" type="number" min="0" max="100" step="0.5" autocomplete="off"
               title="مجموعِ ریسکِ معاملاتِ بازِ تو (از ژورنال). عبور از این سقف = تمرکزِ زیاد؛ اپ ورودِ جدید را مسدود می‌کند.">
        <button id="rkSave" class="riskbtn" title="تنظیماتِ ریسک را ذخیره کن. در ~/pipfound/risk.json می‌ماند و بعد از ری‌استارتِ خودکارِ اپ هم حفظ می‌شود.">ذخیره</button>
        <span id="rkMsg" class="jmsg"></span>
      </div>
      <div class="riskstat" id="rkStat">در حالِ خواندنِ وضعیتِ ریسک…</div>
      </div>
    </div>
  </div>

  <div id="result"></div>
  <div id="btresult"></div>

  <div class="alarms-dock fold" id="alarmsDock">
    <h2 class="fold-head"><button id="alarmsToggle" class="fold-toggle" type="button"
          aria-expanded="false" aria-controls="alarmsBody"
          title="آلارم‌های قیمتیِ تو — هر ۹۰ ثانیه بررسی می‌شوند و هنگامِ رسیدنِ قیمت خبر می‌دهند. برای دیدنِ فهرست روی همین نوار کلیک کن.">
      🔔 آلارم‌های فعال <span class="fold-st jmsg" id="alarmsState">…</span>
      <span class="arr" aria-hidden="true">▾</span>
    </button></h2>
    <div class="fold-body alarms-body" id="alarmsBody">
      <div id="alarmsList"><div class="aempty">هنوز آلارمی نگذاشته‌ای.</div></div>
    </div>
  </div>

  <div class="alarms-dock bk-dock fold" id="bkDock">
    <h2 class="fold-head">
      <button id="bkToggle" class="fold-toggle" type="button" aria-expanded="false" aria-controls="bkBody"
              title="پشتیبانِ داده و انتقالِ آن: برون‌بری/درون‌بریِ JSON، پشتیبانِ خودکارِ زمان‌بندی‌شده و برگرداندنِ نسخه‌ها. برای دیدنِ گزینه‌ها روی همین نوار کلیک کن.">
        📦 پشتیبان و انتقالِ داده
        <span class="fold-st jmsg" id="bkState">در حالِ خواندن…</span>
        <span class="arr" aria-hidden="true">▾</span>
      </button>
    </h2>
    <div class="fold-body bk-body" id="bkBody">
    <p class="fold-note">📁 ژورنال، آلارم‌ها و تنظیماتِ ریسک — همه در یک فایلِ JSON. این بخش جمع شده است تا نمای اصلی تمیز بماند؛ برای گزینه‌ها روی نوارِ بالا کلیک کن. پشتیبانِ خودکار هم بی‌سروصدا در پس‌زمینه کار می‌کند.</p>
    <div class="uprow">
      <input type="file" id="impFile" accept="application/json,.json" style="display:none">
      <button class="upbtn" id="expBtn" title="کلِ دادهٔ تو (ردیف‌های ژورنال، آلارم‌ها و تنظیماتِ ریسک) را به‌شکلِ یک فایلِ JSON برون‌بری می‌کند؛ همان فایل را روی دستگاهِ تازه درون‌بری کن تا از صفر شروع نکنی.">⬇️ برون‌بری (JSON)</button>
      <button class="upbtn" id="impBtn" title="یک فایلِ پشتیبانِ JSON را می‌خواند و بدونِ پاک‌کردنِ دادهٔ فعلی به آن اضافه می‌کند: ژورنال/آلارم‌های تکراری نادیده می‌روند (تکرارپذیر) و تنظیماتِ ریسک اعمال می‌شوند.">⬆️ درون‌بری (JSON)</button>
      <span id="bkMsg" class="jmsg"></span>
    </div>
    <div class="uprow" style="margin-top:10px">
      <label class="ablabel" for="abToggle" title="روشن باشد، خودِ اپ هر چند ساعت یک نسخهٔ کامل از ژورنال/آلارم‌ها/تنظیمات می‌سازد و فقط چند نسخهٔ آخر را نگه می‌دارد — پس حتی اگر یادت برود، پشتیبان داری.">
        <input type="checkbox" id="abToggle"> پشتیبانِ خودکار
      </label>
      <input class="upnote abnum" id="abEvery" type="number" min="1" max="720" step="1"
             title="هر چند ساعت یک نسخهٔ تازه ساخته شود (۱ تا ۷۲۰ ساعت).">
      <span class="jmsg">ساعت یک‌بار · نگه‌داشتِ</span>
      <input class="upnote abnum" id="abKeep" type="number" min="1" max="50" step="1"
             title="چند نسخهٔ آخر نگه داشته شود؛ قدیمی‌ترها خودکار هرس می‌شوند — فقط فایل‌های پشتیبانِ خودِ اپ، هیچ فایلِ دیگری در آن پوشه لمس نمی‌شود.">
      <span class="jmsg">نسخه</span>
      <button class="upbtn" id="abSave" title="تنظیماتِ زمان‌بندی را ذخیره کن؛ در ~/pipfound/autobackup.json می‌مانَد و بعد از ری‌استارتِ خودکارِ اپ هم حفظ می‌شود.">ذخیره</button>
      <button class="upbtn" id="abNow" title="همین حالا یک نسخه بساز، بدونِ انتظار برای نوبتِ زمان‌بند — دقیقاً همان بسته‌ای که با «برون‌بری» می‌گیری.">▶️ همین حالا نسخه بساز</button>
      <span id="abMsg" class="jmsg"></span>
    </div>
    <div class="riskstat" id="abStat">در حالِ خواندنِ وضعیتِ پشتیبانِ خودکار…</div>
    <div id="abList"></div>
    </div>
  </div>

  <!-- پرسشِ «تأییدِ شکافِ ارزش منصفانه»: کاربر آدرسِ گپ (کف/سقف) را در یک
       تایم‌فریم می‌دهد و اپ همان گپ را در دادهٔ زنده پیدا می‌کند و می‌گوید چقدر
       تأیید دارد و می‌شود به آن اتکا کرد یا نه — یک «پرسش» است، نه فهرستِ خام. -->
  <div class="alarms-dock fold" id="gapDock">
    <h2 class="fold-head"><button id="gapToggle" class="fold-toggle" type="button"
          aria-expanded="false" aria-controls="gapBody"
          title="پرسشِ تأییدِ شکافِ ارزش منصفانه (FVG): آدرسِ گپ را با کف و سقفِ ناحیه و تایم‌فریم بده تا اپ همان گپ را در دادهٔ زنده پیدا کند و بگوید چقدر تأیید دارد و قابلِ اتکاست یا نه. برای دیدنِ کادرها روی همین نوار کلیک کن.">
      🧩 تأییدِ شکافِ ارزش منصفانه <span class="fold-st jmsg" id="gapState">آماده</span>
      <span class="arr" aria-hidden="true">▾</span>
    </button></h2>
    <div class="fold-body gap-body" id="gapBody">
      <p class="fold-note">آدرسِ گپ را با «کف» و «سقف» بده (در همان تایم‌فریمی که روی چارت می‌بینی). اپ همان ناحیه را در دادهٔ زنده پیدا می‌کند و ۱۲ معیارِ تأیید — دیسپلیسمنتِ کندلِ میانی، تازگیِ گپ، هم‌سویی با بایاسِ تایم‌فریمِ بالا، POIِ تایم‌فریمِ بالا، توالیِ سوئیپ→MSS، سوئیپِ لیکوئیدیتی پیش از تولد، سمتِ پریمیوم/دیسکانت، کیل‌زون، اردر بلاکِ هم‌جهت، اندازهٔ معقولِ گپ و فاصلهٔ اجرایی — را نمره می‌دهد و درجه می‌دهد. اگر آدرس را نمی‌دانی، «گپ‌های همین تایم‌فریم» را بزن تا پرتأییدترین‌ها را ببینی.</p>
      <div class="gap-grid">
        <span class="btlbl">نماد</span>
        <input id="gapSym" class="btinp" type="text" placeholder="مثلاً XAUUSD" autocomplete="off"
               title="نمادی که گپ روی آن است — همان نمادِ چارت. با حروفِ بزرگ نوشته می‌شود.">
        <span class="btlbl">تایم‌فریم</span>
        <select id="gapTf" class="btinp" title="تایم‌فریمِ گپ — همان تایم‌فریمی که آدرس را از روی آن می‌دهی. تایم‌فریمِ بالاتر خودکار برای بایاس بررسی می‌شود.">
          <option>1m</option><option>5m</option><option>15m</option><option>30m</option>
          <option selected>1h</option><option>4h</option><option>1d</option><option>1w</option>
        </select>
      </div>
      <div class="gap-grid">
        <span class="btlbl">کفِ ناحیه</span>
        <input id="gapLo" class="btinp narrow" type="number" step="any" placeholder="مثلاً 2300" autocomplete="off"
               title="پایین‌ترین قیمتِ ناحیهٔ گپ (روی چارت). اگر جای کف/سقف را عوض کنی هم مهم نیست، خودش مرتب می‌کند.">
        <span class="btlbl">سقفِ ناحیه</span>
        <input id="gapHi" class="btinp narrow" type="number" step="any" placeholder="مثلاً 2312.5" autocomplete="off"
               title="بالاترین قیمتِ ناحیهٔ گپ (روی چارت).">
        <button id="gapGo" class="riskbtn" title="همین ناحیه را در دادهٔ زنده پیدا کن و بگو چقدر تأیید دارد و آیا می‌شود به آن اتکا کرد.">🔎 بررسیِ تأیید</button>
        <button id="gapList" class="btsug" title="اگر آدرس نداری: گپ‌های بازِ همین نماد و تایم‌فریم را از پرتأییدترین به کم‌تأییدترین نشان می‌دهد تا یکی را انتخاب کنی.">گپ‌های همین تایم‌فریم</button>
        <button id="gapWatch" class="btsug" title="گپ‌بان: همین نماد و تایم‌فریم را زیرِ نظارت بگذار. خودِ اپ هر ۵ دقیقه پویش می‌کند و به‌محضِ تولدِ گپِ تازه با نمرهٔ A+ یا A نوتیفیکیشنِ نیتیو می‌فرستد — لازم نیست پرسشی بفرستی. دورِ اول بی‌صدا پایه‌گذاری می‌شود تا برای گپ‌های ازپیش‌موجود سیلیِ اعلان نگیری.">🔔 گپ‌بان</button>
        <span id="gapMsg" class="jmsg"></span>
      </div>
      <div id="gapRes"></div>
    </div>
  </div>

  <div class="livewrap">
    <h2>📊 چارتِ زنده <span class="jmsg" id="tvSymLbl"></span></h2>
    <div class="tv-box" id="tvBox">
    <div class="aempty" style="padding:40px">یک نماد را تحلیل کن تا چارتِ زنده‌اش این‌جا بیاید.</div>
    </div>
  </div>

  <div class="livewrap">
    <h2>🖼️ اسکرین‌شاتِ چارت <span class="jmsg">(آپلود برای بایگانی و مرور)</span></h2>
    <div class="uprow">
      <input type="file" id="shotFile" accept="image/png,image/jpeg,image/webp,image/gif" style="display:none">
      <button class="upbtn" id="shotPick" title="یک تصویرِ چارت را از دستگاهت انتخاب کن (PNG/JPG/WebP/GIF) تا برای بایگانی و مرور آپلود شود.">📤 انتخابِ تصویر</button>
      <input class="upnote" id="shotNote" placeholder="یادداشت (اختیاری) — مثلاً «سوئیپِ لو + چاک روی ۱h»"
             title="یادداشتِ اختیاری روی این اسکرین‌شات؛ کنارِ تصویر ذخیره و نمایش داده می‌شود.">
      <span id="shotMsg" class="jmsg"></span>
    </div>
    <div class="shotgrid" id="shotGrid"></div>
  </div>

  <div class="lightbox" id="lightbox"><img id="lightboxImg" src="" alt=""></div>

  <!-- بنرِ «نسخهٔ تازه» — پیش‌فرض پنهان است و فقط وقتی سرویس‌ورکرِ تازه در حالتِ
       انتظار است با کلاسِ show دیده می‌شود (جانشینی فقط با تأییدِ کاربر). -->
  <div class="updbar" id="pfSwBanner" role="status" aria-live="polite">
    <span id="pfSwTxt">🔄 نسخهٔ تازهٔ اپ آماده است — همین‌حالا بگیرش</span>
    <button class="updbtn" id="pfSwBtn" type="button"
            title="صفحه با کدِ تازه دوباره بالا می‌آید؛ کشِ کهنه هم پاک می‌شود.">به‌روزرسانی</button>
    <button class="updlater" id="pfSwHide" type="button"
            title="بعداً؛ تا پایانِ همین بازدید دیگر پرسیده نمی‌شود و نسخهٔ تازه در صف می‌مانَد (در بازدیدِ بعد یادآوری می‌شود).">بعداً</button>
  </div>
</div>

<script>
// نمایشِ هر خطای JS روی خودِ صفحه — خطاها دیگر بی‌صدا گم نمی‌شوند
window.addEventListener("error", e=>{
  const r=document.getElementById("result");
  if(r && !r.innerHTML.trim()){
    r.innerHTML='<div class="err">خطای جاوااسکریپت: '+ (e.message||"نامشخص") +'</div>';
  }
});
const SUGGESTIONS = __SUGGESTIONS__;
const SYMBOL_GROUPS = __SYMBOL_GROUPS__;
let style = "day";

const $ = s => document.querySelector(s);
const symIn = $("#sym"), goBtn = $("#go"), res = $("#result");

// datalist + chips
const dl = $("#syms");
SUGGESTIONS.forEach(s=>{const o=document.createElement("option");o.value=s;dl.appendChild(o);});
const chips = $("#chips");
// انتخابِ سریعِ گروه‌بندی‌شده — جفت‌ارزهای مهم · کامودیتی · اندیکس · استاک.
// این‌ها در نمای اصلیِ صفحه دیده **نمی‌شوند**: پنل تا وقتی نشانگر/فوکوس داخلِ کادرِ
// نماد نیامده بسته است، پس صفحه تمیز می‌ماند و انتخاب همیشه در دسترس است.
const symWrap = symIn.closest(".symwrap") || symIn.parentElement;
SYMBOL_GROUPS.forEach(([label, syms])=>{
  const row=document.createElement("div"); row.className="chipgroup";
  const lb=document.createElement("span"); lb.className="chiplbl"; lb.textContent=label;
  row.appendChild(lb);
  syms.forEach(s=>{
    const c=document.createElement("button");c.type="button";c.className="chip";c.textContent=s;
    c.setAttribute("data-sym",s);   // تستِ بصریِ CI روی همین می‌چسبد (نباید بی‌صدا حذف شود)
    c.title="انتخابِ "+s+" — فقط کادرِ نماد را پُر می‌کند؛ اول سبک/بازه را انتخاب کن.";
    // فقط نماد را پُر کن؛ اجرا نکن. کاربر اول سبک و بازه را انتخاب می‌کند.
    c.onclick=()=>{ symIn.focus(); symIn.value=s; markReady(); closePick(); };
    row.appendChild(c);
  });
  chips.appendChild(row);
});
const hint=document.createElement("div");
 hint.className="chiphint"; hint.textContent="با تایپ هم می‌توانی نماد را بنویسی؛ این فهرست فقط انتخاب را سریع می‌کند.";
chips.appendChild(hint);

// باز/بسته شدنِ پنل: با ورودِ نشانگر یا فوکوس؛ بستن با خروجِ نشانگر، کلیکِ بیرون، Esc یا انتخاب
let pickTimer=null;
// ── پنلِ نمادها هرگز نباید روی کنترل‌های دیگر بنشیند (رفعِ «کلیدِ تحلیل کن کار نمی‌کند») ──
// در پنجره‌های باریک ردیفِ جستجو می‌شکند و دکمه‌ها (تحلیل کن/بک‌تست/بروزرسانی/…)
// زیرِ پنلِ کشویی می‌افتند؛ کلیکِ کاربر بی‌صدا به چیپِ نماد می‌رفت: نماد عوض
// می‌شد و هیچ تحلیلی اجرا نمی‌شد. راه‌حلِ ریشه‌ای: هنگامِ بازشدن، پنل خودش را
// با فضای خالیِ اطرافِ کادر اندازه می‌گیرد — زیرِ کادر جا بود همان‌جا با
// ارتفاعِ محدود؛ نبود، به بالای کادر برمی‌گردد — تا هیچ‌وقت چیزی را نپوشاند
// و هر کلیک به مقصدِ واقعی‌اش برسد.
const _pfRowBtns = Array.from(document.querySelectorAll(".searchrow button"))
  .filter(el => !chips.contains(el));   // خودِ چیپ‌ها هم «button»اند؛ نباید در سنجش بیایند
function _pfAvoidControls(){
  chips.style.maxHeight = "";
  chips.style.top = chips.style.left = chips.style.width = "";
  chips.classList.remove("above", "docked");
  const wr = symWrap.getBoundingClientRect();
  // فضای آزاد زیر/بالای کادر = کمترینِ فاصله تا دکمه‌های ردیف و لبه‌ی ویوپورت
  let below = innerHeight - wr.bottom, above = wr.top, rowBottom = wr.bottom;
  // فقط دکمه‌هایی که در *ستونِ افقیِ* کادر هستند می‌توانند زیرِ پنل بیفتند؛
  // دکمه‌های ستون‌های دیگر (ردیف‌های دیگرِ همان ردیفِ شکسته) مانعِ باز شدن نیستند.
  const _pfSameCol = (r) => !(r.right <= wr.left || r.left >= wr.right);
  for(const el of _pfRowBtns){
    const r = el.getBoundingClientRect();
    if(!r.width || !r.height) continue;
    rowBottom = Math.max(rowBottom, r.bottom);
    if(!_pfSameCol(r)) continue;
    if(r.top >= wr.bottom - 4) below = Math.min(below, r.top - wr.bottom);
    if(r.bottom <= wr.top + 4) above = Math.min(above, wr.top - r.bottom);
  }
  const gap = 14;                              // 6px فاصله‌ی پنل + 8px حاشیه‌ی امن
  const belowRoom = below - gap;
  // حالتِ ۱: زیرِ کادر جای کافی هست → همان کشوییِ همیشگی زیرِ کادر.
  if(belowRoom >= 200) return;
  // حالتِ ۲: دکمه‌های ردیف همان زیرِ کادر نشسته‌اند، پس نشستنِ پنل روی آن‌ها
  // کلیک را می‌دزدد. به‌جای پوشاندنِ دکمه‌ها (و به‌جای پریدنِ ناگهانی به بالای
  // صفحه)، پنل از *زیرِ کلِ ردیفِ جستجو* باز می‌شود: نه روی دکمه‌ها می‌نشیند،
  // نه از ویوپورت بیرون می‌زند، و ارتفاعش هم به فضای واقعیِ موجود قفل می‌شود.
  const room = innerHeight - (rowBottom + 10) - 12;
  if(room >= 150){
    const width = Math.min(Math.max(wr.width, 280), innerWidth - 16);
    // هم‌تراز با لبه‌ی راستِ کادرِ نماد (چیدمانِ RTL) و در هر حال داخلِ ویوپورت
    const left = Math.min(Math.max(wr.right - width, 8), Math.max(8, innerWidth - width - 8));
    chips.classList.add("docked");
    chips.style.top = Math.round(rowBottom + 10) + "px";
    chips.style.left = Math.round(left) + "px";
    chips.style.width = Math.round(width) + "px";
    chips.style.maxHeight = Math.min(430, Math.floor(room)) + "px";
    return;
  }
  // حالتِ ۳ (پنجره‌ی بسیار کم‌ارتفاع): ناچار بالای کادر، با ارتفاعِ قفل‌شده
  // به همان فضای کم — پنلِ اسکرول‌شونده بهتر از پنلی است که از صفحه بیرون بزند.
  const aboveRoom = above - gap;
  if(aboveRoom > belowRoom) chips.classList.add("above");
  const avail = chips.classList.contains("above") ? aboveRoom : belowRoom;
  if(isFinite(avail)) chips.style.maxHeight = Math.max(60, Math.floor(avail)) + "px";
}
function openPick(){ clearTimeout(pickTimer); chips.classList.add("open"); _pfAvoidControls(); }
function closePick(){ clearTimeout(pickTimer); chips.classList.remove("open"); }
// ── بستنِ نرم: پنل فقط وقتی بسته می‌شود که نشانگر واقعاً از «ناحیه‌ی امنِ» کادر
// بیرون رفته باشد (و کادر هم فوکوس نداشته باشد). رفعِ باگِ «با پایین‌آمدن روی
// کرکره، سریع بسته می‌شود و فرصتِ انتخابِ نماد نمی‌دهد»: پیش‌تر خروجِ لحظه‌ای
// نشانگر از کادرِ نماد — حتی برای عبور از همان ۶ پیکسلِ فاصله‌ی بین کادر و پنل —
// پنل را ۲۰۰ میلی‌ثانیه بعد می‌بست. حالا ناحیه‌ی امن = کادر + راهرو + خودِ پنل،
// با حاشیه‌ی ۲۴ پیکسل، و مهلتِ بستن هم بلندتر است تا انتخابِ آسوده ممکن شود. ──
let _pfX=-1, _pfY=-1;
function _pfInZone(){
  const wr = symWrap.getBoundingClientRect();
  let top=wr.top, bottom=wr.bottom, left=wr.left, right=wr.right;
  if(chips.classList.contains("open")){
    const pr = chips.getBoundingClientRect();
    if(pr.width && pr.height){
      top=Math.min(top,pr.top); bottom=Math.max(bottom,pr.bottom);
      left=Math.min(left,pr.left); right=Math.max(right,pr.right);
    }
  }
  const pad=24;   // فرصتِ عبورِ آزاد از راهرو/لبه‌ها، بدونِ بسته‌شدنِ ناخواسته
  return _pfX >= left-pad && _pfX <= right+pad && _pfY >= top-pad && _pfY <= bottom+pad;
}
function closePickSoon(){
  clearTimeout(pickTimer);
  pickTimer=setTimeout(()=>{
    if(_pfInZone()) return;                        // نشانگر برگشت/همان‌جاست
    if(document.activeElement===symIn) return;      // کاربر داخلِ کادر مشغول است
    closePick();
  }, 420);
}
function _pfIntent(e){
  _pfX=e.clientX; _pfY=e.clientY;
  if(!chips.classList.contains("open")) return;
  if(_pfInZone()) clearTimeout(pickTimer);          // هر حرکتِ داخلِ ناحیه = تمدیدِ مهلت
  else closePickSoon();
}
document.addEventListener("mousemove", _pfIntent, {passive:true});
chips.addEventListener("mouseenter", ()=>clearTimeout(pickTimer));
chips.addEventListener("mouseleave", closePickSoon);
symIn.addEventListener("focus", openPick);
symIn.addEventListener("click", openPick);
symWrap.addEventListener("mouseenter", openPick);
symWrap.addEventListener("mouseleave", closePickSoon);
symWrap.addEventListener("focusout", (e)=>{ if(!symWrap.contains(e.relatedTarget)) closePick(); });
symIn.addEventListener("keydown", (e)=>{ if(e.key==="Escape") closePick(); });
document.addEventListener("click", (e)=>{ if(!symWrap.contains(e.target)) closePick(); });
// پنلِ «زیرِ ردیف» با position:fixed ست می‌شود؛ پس با اسکرولِ صفحه (نه اسکرولِ
// داخلِ خودِ پنل) بسته می‌شود تا از کادرِ نماد جدا نیفتد.
window.addEventListener("scroll", (e)=>{
  if(e.target===document || e.target===document.documentElement) closePick();
}, {passive:true});

// وقتی نمادی انتخاب/تایپ شد، کاربر را به انتخابِ سبک/بازه هدایت کن (بدونِ اجرای خودکار)
function markReady(){
  const has = symIn.value.trim().length>0;
  $("#styles").classList.toggle("awaiting", has);
  goBtn.classList.toggle("pulse", has);
}
symIn.addEventListener("input", ()=>{ markReady();
  // وقتی کاربر دارد تایپ می‌کند، اتوکامپلیتِ خودِ مرورگر کار می‌کند و پنل بسته می‌شود؛
  // با خالی شدنِ کادر، پنل برمی‌گردد تا انتخابِ فهرستی همیشه یک قدم فاصله داشته باشد.
  if(symIn.value.trim()) closePick(); else openPick();
});

// style toggle — فقط سبک را عوض کن؛ تحلیل را خودکار اجرا نکن
$("#styles").addEventListener("click",e=>{
  const b=e.target.closest("button");if(!b)return;
  document.querySelectorAll("#styles button").forEach(x=>x.classList.remove("active"));
  $("#sbBtn").classList.remove("active");
  b.classList.add("active");style=b.dataset.k;
});

// دکمه‌ی خاصِ سیلوربولت نیویورک — سبک را روی sb_ny می‌گذارد و بلافاصله تحلیل می‌کند
$("#sbBtn").addEventListener("click",()=>{
  document.querySelectorAll("#styles button").forEach(x=>x.classList.remove("active"));
  $("#sbBtn").classList.add("active");
  style="sb_ny";
  if(symIn.value.trim()) run(); else symIn.focus();
});

// تایمرِ زنده‌ی پنجره‌ی سیلوربولت (شمارشِ معکوس تا ۰۹:۰۰ ET یا تا بسته‌شدن)
let _sbTimer=null;
function fmtDur(sec){
  sec=Math.max(0,sec|0);
  const h=Math.floor(sec/3600),m=Math.floor((sec%3600)/60),s=sec%60;
  const p=n=>String(n).padStart(2,"0");
  return (h>0? p(h)+":":"")+p(m)+":"+p(s);
}
function startSbTimer(win){
  if(_sbTimer){clearInterval(_sbTimer);_sbTimer=null;}
  if(!win) return;
  let toOpen=win.seconds_to_open|0, toClose=win.in_window?(win.seconds_to_close|0):0;
  const el=()=>document.getElementById("sbTimer");
  const stEl=()=>document.getElementById("sbState");
  const tick=()=>{
    const t=el(); if(!t){clearInterval(_sbTimer);_sbTimer=null;return;}
    if(win.in_window){
      toClose--; if(toClose<0)toClose=0;
      t.textContent=fmtDur(toClose);
      const s=stEl(); if(s){s.textContent="🟢 پنجره باز است — تا بسته‌شدن:";s.className="sb-state sb-open";}
    }else{
      toOpen--; if(toOpen<0)toOpen=0;
      t.textContent=fmtDur(toOpen);
      const s=stEl(); if(s){s.textContent="🟠 پنجره بسته است — تا بازشدنِ ۰۹:۰۰ ET:";s.className="sb-state sb-shut";}
    }
  };
  tick(); _sbTimer=setInterval(tick,1000);
}

goBtn.onclick=run;
symIn.addEventListener("keydown",e=>{if(e.key==="Enter")run();});

// دکمه‌ی بروزرسانی — همان تحلیلِ آخر را با دیتای تازه دوباره می‌گیرد (بدونِ رفرشِ صفحه).
// وضعیتِ کار با کلاسِ `.loading` روی خودِ دکمه نشان داده می‌شود (حلقه‌ی بدونِ‌سر +
// هالهٔ ملایم — بدونِ افکتِ تصویری) — متن و اندازه‌ی دکمه ثابت می‌ماند تا چیزی نپرد.
const refreshBtn=document.getElementById("refreshBtn");
if(refreshBtn){
  const rfLive=refreshBtn.querySelector(".rf-live");
  const rfIdleTitle=refreshBtn.getAttribute("title")||"";
  const rfSay=s=>{ if(rfLive) rfLive.textContent=s||""; };
  // دکمه از همان بارگذاری فعال می‌ماند: کلیکِ بی‌نماد باید پاسخِ روشن بدهد، نه سکوت.
  // (قبلاً دکمه disabled بود و کلیک هیچ واکنشی نداشت — به‌نظرِ «دکمهٔ خراب» می‌آمد.)
  // هیچ پنجره/فوکوسی را نمی‌قاپد: فقط پیام می‌دهد. (بازکردنِ فهرستِ نمادها روی کلیکِ
  // «بروزرسانی» خودِ تجربه را خراب می‌کرد — خواستهٔ کاربر: دکمه باید خودش کار کند.)
  // ⚠ اینجا یک بی‌صداییِ واقعی رفع شد: `.rf-live` عمداً sr-only است
  // (`width:1px` برای صفحه‌خوان)، پس پیامِ «چیزی برای بروزرسانی نیست» روی
  // نمایشگر *دیده نمی‌شد* — و در مسیری که کادرِ نتیجه از قبل محتوا داشت، هیچ
  // واکنشِ دیدنی‌ای نمی‌ماند و کلید «خراب» به‌نظر می‌رسید. الان پیامِ دیدنی
  // همیشه بالای کادرِ نتیجه می‌نشیند و خودِ کلید هم لحظه‌ای رنگِ هشدار می‌گیرد.
  const rfTell=()=>{
    const msg='چیزی برای بروزرسانی نیست: در این صفحه هنوز تحلیلی ثبت نشده و کادرِ نماد هم خالی است. یک نماد را در کادرِ بالا بنویس (یا از فهرست انتخاب کن) و بعد همین دکمه را بزن.';
    if(res){
      const prev=res.querySelector(".rf-hint"); if(prev) prev.remove();
      const st=document.createElement("div"); st.className="status rf-hint"; st.textContent=msg;
      res.insertBefore(st, res.firstChild);        // پیامِ دیدنی، بالای هر محتوای قبلی
      if(res.scrollIntoView) res.scrollIntoView({block:"nearest"});
    }
    rfSay("چیزی برای بروزرسانی نیست — اول یک نماد را انتخاب یا تحلیل کن.");
    refreshBtn.title="هنوز چیزی برای بروزرسانی نیست؛ اول یک نماد را تحلیل کن.";
    // پاسخِ دیدنی روی خودِ کلید (وگرنه کلیک بی‌واکنش به‌نظر می‌رسد)
    refreshBtn.classList.add("need");
    setTimeout(()=>refreshBtn.classList.remove("need"), 2200);
  };
  // اگر این صفحه تحلیلی ندارد، از حافظه‌ی سرور استفاده کن: آخرین تحلیلِ ثبت‌شده (حتی
  // از نشستِ قبلی) — پس «بروزرسانی» روی اپِ تازه‌باز هم کاری برای انجام دارد.
  const rfRemembered=async ()=>{
    let a=window._lastSeen||null;
    if(!a){
      try{ const r=await fetch("/api/data_status",{cache:"no-store"});
           a=((await r.json())||{}).analyzed||null; }catch(e){ a=null; }
    }
    return (a&&a.symbol)?a:null;
  };
  const rfSetStyle=k=>{
    if(!k) return;
    style=k;
    const b=document.querySelector('#styles button[data-k="'+k+'"]');
    if(b){
      document.querySelectorAll("#styles button").forEach(x=>x.classList.remove("active"));
      const sb=document.getElementById("sbBtn"); if(sb) sb.classList.remove("active");
      b.classList.add("active");
    }
  };
  refreshBtn.onclick=async ()=>{
    if(refreshBtn.classList.contains("loading")) return;       // یک درخواست در هر لحظه
    let sym=(window._last&&window._last.symbol)||symIn.value.trim();
    if(!sym){
      const a=await rfRemembered();
      if(a){ sym=a.symbol; rfSetStyle(a.style||a.style_key); }
    }
    if(!sym){ rfTell(); return; }
    symIn.value=sym;
    refreshBtn.disabled=true;
    refreshBtn.classList.remove("ok");
    refreshBtn.classList.add("loading");
    refreshBtn.setAttribute("aria-busy","true");
    refreshBtn.title="در حالِ بروزرسانیِ «"+sym+"» با دیتای زنده…";
    rfSay("در حالِ بروزرسانی…");
    let ok=false;
    try{
      ok=await run();
      if(!ok) throw new Error("تحلیل ناموفق بود");
      refreshBtn.classList.add("ok");
      refreshBtn.title="بروزرسانی شد — «"+sym+"» با دیتای تازه دوباره تحلیل شد.";
      rfSay("بروزرسانی شد");
      setTimeout(()=>refreshBtn.classList.remove("ok"), 1900);
    }catch(e){
      rfSay("بروزرسانی ناموفق بود");
    }finally{
      refreshBtn.classList.remove("loading");
      refreshBtn.disabled=false;
      refreshBtn.removeAttribute("aria-busy");
      if(!ok) refreshBtn.title=rfIdleTitle;
    }
  };
}

const btBtn = $("#bt"), btRes = $("#btresult");
btBtn.onclick = runBacktest;

// جهتِ مجاز (both/long/short)
let btSide = "both";
$("#btSide").addEventListener("click", e=>{
  const b=e.target.closest("button"); if(!b) return;
  document.querySelectorAll("#btSide button").forEach(x=>x.classList.remove("active"));
  b.classList.add("active"); btSide=b.dataset.s;
});

// دکمه‌ی «بازه‌ی پیشنهادی»: بر اساسِ عمقِ walk و دیتای در دسترس،
// حداقلِ تاریخِ معتبر را به کاربر پیشنهاد می‌دهد.
const btSug = $("#btSuggest"), btSugHint = $("#btSugHint");
btSug.onclick = async ()=>{
  const sym=symIn.value.trim();
  if(!sym){ symIn.focus(); btSugHint.textContent="اول یک نماد انتخاب کن."; return; }
  const tfs=$("#btTfs").value.trim();
  let walk=parseInt($("#btWalk").value,10); if(!walk||walk<100) walk=600;
  btSug.disabled=true; const old=btSug.textContent; btSug.textContent="در حالِ محاسبه…";
  try{
    const qs=new URLSearchParams({symbol:sym, style, walk:String(walk)});
    if(tfs) qs.set("tfs", tfs);
    const r=await fetch(`/api/suggest-range?${qs.toString()}`);
    const d=await r.json();
    if(d.error){ btSugHint.className="btsughint"; btSugHint.textContent="خطا: "+d.error; return; }
    // پیشنهاد را داخلِ کادرها بگذار + راهنمای قابلِ‌کلیک
    $("#btFrom").value=d.suggested_from;
    $("#btTo").value=d.suggested_to;
    btSugHint.className="btsughint ok";
    btSugHint.innerHTML=
      `برای عمقِ پیمایشِ <b>${d.walk}</b> کندلِ <b>${d.ltf}</b> (${d.timeframes.join(" ")})، `+
      `حداقلِ تاریخِ معتبر <b>${d.suggested_from}</b> است و تا <b>${d.suggested_to}</b> داده هست. `+
      `کهن‌ترین دیتای در دسترس: ${d.data_from}. `+
      `<span class="sugpick" id="pickFull">استفاده از کلِ دیتا (${d.data_from} → ${d.data_to})</span>`;
    const pf=document.getElementById("pickFull");
    if(pf) pf.onclick=()=>{ $("#btFrom").value=d.data_from; $("#btTo").value=d.data_to; };
  }catch(err){ btSugHint.className="btsughint"; btSugHint.textContent="ارتباط با سرور ناموفق بود: "+err; }
  finally{ btSug.disabled=false; btSug.textContent=old; }
};

async function runBacktest(){
  const sym=symIn.value.trim();
  if(!sym){symIn.focus();return;}
  // خواندنِ انتخاب‌های کاربر
  const from=$("#btFrom").value.trim();
  const to=$("#btTo").value.trim();
  const tfs=$("#btTfs").value.trim();
  let walk=parseInt($("#btWalk").value,10); if(!walk||walk<100) walk=600;
  btBtn.disabled=true;
  const scope = (from||to) ? `بازه‌ی ${from||"…"} تا ${to||"…"}` : "کندل‌های اخیر";
  const sideLbl = btSide==="long"?"فقط خرید":btSide==="short"?"فقط فروش":"هر دو جهت";
  btRes.innerHTML=`<div class="status">در حالِ بک‌تستِ walk-forward — ${scope} · ${sideLbl}${tfs?` · تایم‌فریم ${tfs}`:""}… <span class="spin"></span></div>`;
  try{
    const qs=new URLSearchParams({symbol:sym, style, walk:String(walk), side:btSide});
    if(from) qs.set("from", from);
    if(to)   qs.set("to", to);
    if(tfs)  qs.set("tfs", tfs);
    const r=await fetch(`/api/backtest?${qs.toString()}`);
    const d=await r.json();
    if(d.error){btRes.innerHTML=`<div class="err">خطا در بک‌تستِ «${sym}»: ${d.error}</div>`;return;}
    renderBacktest(d);
  }catch(err){
    btRes.innerHTML=`<div class="err">ارتباط با سرور ناموفق بود: ${err}</div>`;
  }finally{btBtn.disabled=false;}
}

function renderBacktest(d){
  d=pfSafeText(d);
  const wr = d.winrate_pct;
  const wrColor = wr>=55?"var(--good)":wr>=45?"var(--half)":"var(--bad)";
  const expColor = d.expectancy_R>0?"var(--good)":"var(--bad)";
  let rows="";
  (d.trade_log||[]).slice(-15).reverse().forEach(t=>{
    const win = t.result==="win";
    const label=({win:"برد",loss:"باخت",be:"سربه‌سر",open:"باز"})[t.result]||"نامعلوم";
    const color=t.result==="open"||t.result==="be"?"var(--muted)":(win?"var(--good)":"var(--bad)");
    rows+=`<tr>
      <td>${t.time}</td>
      <td>${t.dir}</td>
      <td>${t.entry_type==="market"?"بازار":"لیمیت OTE"}</td>
      <td>${t.entry}</td><td>${t.sl}</td><td>${t.tp}</td>
      <td style="color:${color}">${label}</td>
      <td style="color:${color}">${t.r==null?"—":((t.r>0?"+":"")+t.r+"R")}</td>
    </tr>`;
  });
  const empty = d.trades===0
    ? `<div class="err" style="margin-top:8px">هیچ سیگنالِ واجدِ شرایطی در این بازه پیدا نشد — معیارها سخت‌گیرند (درجه‌ی خوب + RR≥۱:۲ + پرشدنِ ورود). این خودش یعنی اپ کورکورانه ورود نمی‌سازد.</div>`
    : "";
  // برچسبِ تنظیماتِ به‌کاررفته
  const sideMap={both:"هر دو جهت",long:"فقط خرید",short:"فقط فروش"};
  const sideTxt=sideMap[d.side_used]||"هر دو جهت";
  const rangeTxt=(d.range_from||d.range_to)
    ? `بازه: ${d.range_from||"ابتدای داده"} تا ${d.range_to||"انتهای داده"}`
    : "بازه: کندل‌های اخیر (خودکار)";
  // بنرِ کفایتِ نمونه (مورد ۲) — وقتی معامله کم است هشدار بده
  let sampleBanner="";
  if(d.sample && !d.sample.ok){
    const cls = d.sample.level==="empty" ? "err" : "warn";
    sampleBanner=`<div class="${cls}" style="margin:8px 0">⚠️ ${d.sample.msg}</div>`;
  } else if(d.sample && d.sample.ok){
    sampleBanner=`<div style="color:var(--good);font-size:12px;margin:6px 0">✔️ ${d.sample.msg}</div>`;
  }
  // هشدارِ سبکِ کم‌سیگنال برای این نماد (مورد ۴)
  let styleWarn="";
  if(d.style_advice){
    styleWarn=`<div class="warn" style="margin:8px 0">💡 ${d.style_advice}</div>`;
  }
  // تفکیکِ وین‌ریت بر اساسِ نوعِ ورود و جهت (مورد ۳)
  function segTable(obj, labelMap){
    if(!obj||!Object.keys(obj).length) return "";
    let r="";
    for(const k of Object.keys(obj)){
      const s=obj[k];
      const c=s.winrate_pct>=55?"var(--good)":s.winrate_pct>=45?"var(--half)":"var(--bad)";
      r+=`<tr><td>${labelMap[k]||k}</td><td>${s.trades}</td>
        <td style="color:${c}">${s.winrate_pct}٪</td>
        <td>${s.total_R>0?"+":""}${s.total_R}R</td></tr>`;
    }
    return r;
  }
  const entLbl={market:"ورودِ بازار",limit_ote:"لیمیت OTE"};
  const dirLbl={"صعودی":"خرید (صعودی)","نزولی":"فروش (نزولی)"};
  const entRows=segTable(d.by_entry_type, entLbl);
  const dirRows=segTable(d.by_direction, dirLbl);
  const breakdown = d.trades>0 ? `
    <div class="btbreak">
      <div class="btbcol">
        <div class="btbtitle">تفکیک بر اساسِ نوعِ ورود</div>
        <table class="bttable small"><thead><tr><th>نوع</th><th>تعداد</th><th>وین‌ریت</th><th>مجموع R</th></tr></thead>
        <tbody>${entRows}</tbody></table>
      </div>
      <div class="btbcol">
        <div class="btbtitle">تفکیک بر اساسِ جهت</div>
        <table class="bttable small"><thead><tr><th>جهت</th><th>تعداد</th><th>وین‌ریت</th><th>مجموع R</th></tr></thead>
        <tbody>${dirRows}</tbody></table>
      </div>
    </div>` : "";
  btRes.innerHTML=`
  <div class="plan" style="margin-top:14px">
    <h3>🔬 نتیجه‌ی بک‌تست — ${d.symbol} · سبک ${d.style} · ${(d.timeframes||[]).join(" ")}</h3>
    <p style="color:var(--muted);font-size:13px;margin:4px 0 4px">
      این وین‌ریت از همان منطقِ ورودی‌ای می‌آید که اپ الان زنده پیشنهاد می‌دهد
      (walk-forward، بدونِ نگاه به آینده). سیگنال‌های هم‌پوشان حذف شده‌اند.</p>
    <p style="color:var(--muted);font-size:12px;margin:0 0 8px">🎯 ${sideTxt} · 📅 ${rangeTxt}</p>
    <div class="warn" style="margin:8px 0">محاسبه ناخالص است؛ هزینه‌های واقعیِ اسپرد، کمیسیون و سوآپِ کارگزار در این مدل نیست.
      ${d.news_coverage&&d.news_coverage.fully_news_filtered===true?"تقویمِ تاریخیِ معتبر در تصمیم‌ها اعمال شده است.":"تقویمِ تاریخیِ معتبر در دسترس نیست؛ این بازپخش ساختاری است، نه بک‌تستِ کاملِ خبر."}
      ${d.open_trades?` · ${d.open_trades} معامله باز مانده؛ آرِ محقق‌شدهٔ بخشِ باز ${d.open_booked_R||0} و آرِ نامحقق ${d.open_unrealized_R||0} جدا از آمارِ بسته‌هاست.`:""}
    </div>
    ${sampleBanner}
    ${styleWarn}
    <div class="pgrid">
      <div class="pcell"><span>تعدادِ معاملات</span><b>${d.trades}</b></div>
      <div class="pcell"><span>برد / باخت</span><b>${d.wins} / ${d.losses}</b></div>
      <div class="pcell"><span>وین‌ریتِ معاملاتِ بسته</span><b style="color:${wrColor}">${wr}٪</b></div>
      <div class="pcell"><span>مجموعِ آرِ معاملاتِ بسته</span><b>${d.total_R>0?"+":""}${d.total_R}</b></div>
      <div class="pcell"><span>میانگینِ R</span><b>${d.avg_R_per_trade}</b></div>
      <div class="pcell"><span>اکسپکتنسی</span><b style="color:${expColor}">${d.expectancy_R}R</b></div>
    </div>
    ${breakdown}
    ${empty}
    ${d.trades>0?`<table class="bttable"><thead><tr>
      <th>زمانِ سیگنال</th><th>جهت</th><th>نوعِ ورود</th><th>ورود</th><th>استاپ</th><th>هدف</th><th>نتیجه</th><th>R</th>
    </tr></thead><tbody>${rows}</tbody></table>`:""}
  </div>`;
}

const dirClass = d => d==="صعودی"?"up":d==="نزولی"?"down":"flat";
const gradeColor = g => ({"A+":"var(--grade-ap)","A":"var(--grade-a)","B":"var(--grade-b)","C":"var(--grade-c)"}[g]||"var(--grade-no)");
const stColor = s => s==="✓"?"var(--good)":s==="◐"?"var(--half)":s==="✗"?"var(--bad)":"var(--muted)";

// ⏱️ درخواستِ JSON با «ساعتِ زنده» + سقفِ زمانی.
// چرا: کلیکِ «تحلیل کن» چهار تایم‌فریم + تقویم را می‌خواند؛ اگر این میانه یک
// منبع کند/قطع باشد، کاربر پشتِ یک اسپینرِ بی‌پیام می‌مانْد و نمی‌دانست «در
// جریان است» یا «مرده» — دقیقاً حسِ «زمانِ طولانی بدونِ خروجی و نتیجه».
// حالا ثانیه‌ها شمرده می‌شود و پس از سقف، پیامِ صریح با راهِ ادامه می‌آید.
const ANALYZE_TIMEOUT_MS=180000;
async function jfetch(url, ms, onTick){
  const t0=Date.now();
  const AC=(typeof AbortController==="function")?new AbortController():null;
  const tick=onTick?setInterval(()=>onTick(Math.floor((Date.now()-t0)/1000)),500):null;
  const to=AC?setTimeout(()=>AC.abort(),ms):null;
  if(onTick) onTick(0);
  try{ const r=await fetch(url, AC?{signal:AC.signal}:undefined); return await r.json(); }
  finally{ if(tick)clearInterval(tick); if(to)clearTimeout(to); }
}

async function run(){
  const sym=symIn.value.trim();
  if(!sym){symIn.focus();
    res.innerHTML='<div class="err">اول نامِ نماد را وارد کن یا از فهرست انتخاب کن — مثلِ XAUUSD.</div>';
    return false;}
  goBtn.disabled=true;
  goBtn.textContent="در حال تحلیل…";
  const paint=s=>{
    const hint = s>=15 ? " — شبکه کند است؛ همان چهار تایم‌فریم موازی خوانده می‌شوند" : "";
    res.innerHTML=`<div class="status">در حالِ تحلیلِ دیتای زنده… ${s} ثانیه${hint} <span class="spin"></span></div>`;
  };
  try{
    const d=await jfetch(`/api/analyze?symbol=${encodeURIComponent(sym)}&style=${style}`,
                         ANALYZE_TIMEOUT_MS, paint);
    if(d.error){res.innerHTML=`<div class="err">خطا در تحلیلِ «${pfEscape(sym)}»: ${pfEscape(d.error)}</div>`;return false;}
    render(d);
    showLiveChart(d.symbol);
    return true;
  }catch(err){
    res.innerHTML = (err && err.name==="AbortError")
      ? `<div class="err">تحلیل بیش از ${Math.round(ANALYZE_TIMEOUT_MS/1000)} ثانیه طول کشید و قطع شد — یعنی شبکه‌ی همین لحظه کند است. یک‌بارِ دیگر بزن؛ داده‌ی خوانده‌شده حالا کش شده و همان کلیک دوم سریع است.</div>`
      : `<div class="err">ارتباط با سرور ناموفق بود: ${pfEscape(err)}</div>`;
    return false;
  }finally{goBtn.disabled=false;goBtn.textContent="تحلیل کن";}
}

function render(d){
  const rawD=d;
  d=pfSafeText(d);
  const pct = d.max_score ? Math.round(d.score/d.max_score*100) : 0;
  const rows = d.checklist.map(c=>{
    const on = (c.status==="✓"||c.status==="◐");
    return `<tr class="${on?'on':''}">
      <td class="st" style="color:${stColor(c.status)}">${c.status}</td>
      <td><div>${c.name}</div><div class="det">${c.detail||""}</div></td>
      <td class="pts">${c.got}/${c.weight}</td>
    </tr>`;
  }).join("");

  // بلوکِ تازگیِ داده + باز/بسته بودنِ بازار — پیش از پلن خوانده می‌شود تا پلنِ
  // بازارِ بسته اشتباه به‌شکلِ سیگنالِ ورود دیده نشود.
  let dataHtml="";
  const dd = d.data||{};
  if(dd.last_bar_utc){
    const st=dd.state;
    const cls = st==="open"?"data-ok" : st==="closed"?"data-closed" : "data-warn";
    const head = st==="open"?"🟢 داده تازه" : st==="closed"?"🔴 بازار بسته است" : "🟡 داده عقب‌تر از حدِ معمول";
    dataHtml=`<div class="datanote ${cls}">
      <b>${head}</b> — آخرین کندلِ بسته: <b>${dd.last_bar_utc} UTC</b> (${dd.tf}) · سنِ داده: <b>${dd.age_human}</b> · نیویورک: ${dd.et_now}
      ${st!=="open"?`<div class="datanote-why">${dd.reason||""} — پس این تحلیل «آماده‌سازی» است، نه سیگنالِ ورود؛ پلنِ زیر برای سشنِ بعدی است.</div>`:""}
    </div>`;
  }

  // بلوکِ SMT دایورجنس — بالای بلوکِ ریسک، چون زمینه‌ی حرفه‌ایِ جفت‌های همبسته است
  const smtBlk = d.smt || null;
  let smtHtml = "";
  if (smtBlk && smtBlk.checked) {
    const c = smtBlk.checked;
    const cls = c.diverged ? (c.sweep ? "data-ok" : "data-warn") : "data-closed";
    const ico = c.diverged ? (c.sweep ? "🟢" : "🟡") : "⚪";
    smtHtml = `<div class="datanote ${cls}">
      <b>${ico} SMT دایورجنس (${c.symbol} ↔ ${c.partner})</b> — ${c.reason}
      ${c.diverged && !c.sweep ? `<div class="datanote-why">سوئیپِ تازه روی این نماد تأیید نشده؛ جفتِ دیگر هم هنوز تأییدِ مستقل ندارد — فعلاً منتظر بمان.</div>` : ""}
    </div>`;
  } else if (smtBlk && smtBlk.available === false) {
    smtHtml = `<div class="datanote data-closed"><b>⚪ SMT</b> — این نماد در جدولِ جفت‌های همبسته نیست؛ ستاپِ SMT برایش ارزیابی نمی‌شود.</div>`;
  }

  // بلوکِ ریسک: سقفِ ضررِ روزانه + هشدارِ تمرکز/هم‌بستگی — پیش از پلن خوانده
  // می‌شود تا پلنی که با سقفِ روزانه مسدود شده اشتباه به‌شکلِ سیگنالِ ورود دیده نشود.
  const rk = d.risk || null;
  let riskHtml="";
  if(rk){
    const warns = rk.warnings || [];
    const day = rk.daily || {};
    // ضرایبِ هم‌بستگیِ به‌کاررفته — کاربر باید عددی که بر اساسش هشدار داده
    // شده را *ببیند* (BTC↔ETH ‎+۰٫۸۵، طلا↔دلارِکانادا ‎−۰٫۵۵، …).
    const corr = rk.correlation || {};
    const cp = corr.coef_pairs || [];
    const eff = corr.effective || {};
    const coefLine = cp.length
      ? `<div class="datanote-why">🧮 ضرایبِ هم‌بستگی: `
        + cp.map(x=>`${x.a}↔${x.b} ${x.coef>0?"+":""}${x.coef}`).join(" · ")
        + (eff.multiple>1?` — ریسکِ مؤثرِ این ورود ≈${eff.multiple}× یک پوزیشن`:"")
        + (eff.offset>0?` — ‎${eff.offset} از ریسک به‌خاطرِ هجِ هم‌بسته هدر می‌رود`:"")
        + `</div>`
      : "";
    if(warns.length){
      riskHtml = `<div class="riskwarn${rk.blocked?"":" caution"}">
        <b>${rk.blocked?"⛔ محدودیتِ ریسک — ورودِ جدید مجاز نیست":"⚠ هشدارِ ریسک"}</b>
        <ul>${warns.map(w=>`<li>${w}</li>`).join("")}</ul>${coefLine}
      </div>`;
    } else if(day.closed_today || day.open_count){
      riskHtml = `<div class="riskwarn quiet">
        <b>💰 وضعیتِ ریسکِ امروز</b> — ضررِ محقق‌شده: <b>${day.realized_pct}٪</b>
        (${day.realized_r}R · ${day.closed_today} معامله) · باقی‌مانده تا سقف: <b>${day.remaining_pct}٪</b>
        · ریسکِ باز: <b>${day.open_risk_pct}٪</b> از سقفِ ${day.open_risk_limit_pct}٪ (${day.open_count} پوزیشن)
      </div>`;
    }
  }

  let planHtml="";
  if(d.plan){
    const p=d.plan;
    const closed = (p.executable_now===false);
    const et = p.entry_type==="market"
      ? (closed
          ? `<span class="badge g-red">ورودِ بازار — ولی الان قابلِ اجرا نیست (بازار بسته/داده کهنه)</span>`
          : `<span class="badge g-green">ورودِ بازار (الان)</span>`)
      : (closed
          ? `<span class="badge g-amber">لیمیت در OTE — منتظرِ پولبک</span><span class="badge g-red">الان قابلِ اجرا نیست (بازار بسته)</span>`
          : `<span class="badge g-amber">لیمیت در OTE — منتظرِ پولبک</span>`);
    // مهرِ تاییدِ ورودِ اختیاری (مدلِ عرضه/تقاضا: نمره>۷۰٪ + نفوذِ ۳۰٪ + تاییدِ چرخشِ LTF)
    const es = d.entry_stamp || {};
    let stampHtml = "";
    if(es.stamped){
      stampHtml = `<div class="stamp stamp-ok" title="همه‌ی شرایطِ مدلِ عرضه/تقاضا برقرار است — مهرِ تاییدِ ورودِ اختیاری.">
        ✅ مهرِ تاییدِ ورود (نمره ${es.score_pct}٪ · نفوذِ زون ${es.penetration_pct}٪)
        <div class="stamp-why">${(es.reasons||[]).join(" · ")}</div></div>`;
    } else {
      stampHtml = `<div class="stamp stamp-no" title="یک یا چند شرطِ مدلِ عرضه/تقاضا برقرار نیست — ورود توصیه نمی‌شود.">
        ⛔ بدونِ مهرِ تایید — شرایطِ ورود کامل نیست
        <div class="stamp-why">${(es.reasons||[]).join(" · ")}</div></div>`;
    }
    // سایزِ پوزیشن برای همین پلن — از سرمایه/درصدِ ریسکِ پنلِ بالای صفحه
    const sz = (d.risk && d.risk.size) || {};
    let sizeHtml = "";
    if(sz.ok){
      const ccy = sz.account_ccy || "USD";
      const szNotes = (sz.notes||[]).length
        ? `<div class="sizenote">ℹ ${(sz.notes||[]).join(" · ")}</div>` : "";
      sizeHtml = `
      <div class="pgrid" style="margin-top:10px">
        <div class="pcell size"><div class="k">سایزِ پوزیشن${sz.approx?" (تقریبی — تنظیم‌پذیر)":""}</div><div class="v">${sz.size} ${sz.unit_fa}</div></div>
        <div class="pcell"><div class="k">ریسکِ این معامله</div><div class="v">${sz.actual_risk_amount} ${ccy}</div></div>
        <div class="pcell"><div class="k">سود در هدف (۱:${p.rr})</div><div class="v">${sz.reward_amount!=null?sz.reward_amount:"—"} ${ccy}</div></div>
        <div class="pcell"><div class="k">ارزشِ هر پوینت / فاصله‌ی استاپ</div><div class="v">${sz.value_per_point} ${ccy} · ${sz.stop_pips}p</div></div>
      </div>${szNotes}`;
    } else if(sz.reason){
      sizeHtml = `<div class="sizenote">💰 سایزِ پوزیشن محاسبه نشد: ${sz.reason}</div>`;
    }
    planHtml=`<div class="plan">
      <h3>📌 پلنِ پیشنهادی — تایم‌فریمِ ورود: <b>${d.entry_tf}</b> · سبک: ${d.style} &nbsp; ${et}</h3>
      ${stampHtml}
      <div class="pgrid">
        <div class="pcell"><div class="k">جهت</div><div class="v">${p.direction}</div></div>
        <div class="pcell"><div class="k">ورود</div><div class="v">${fmt(p.entry)}</div></div>
        <div class="pcell"><div class="k">حدِ ضرر</div><div class="v">${fmt(p.sl)}</div></div>
        <div class="pcell rr"><div class="k">ریسک به ریوارد</div><div class="v">۱:${p.rr}</div></div>
      </div>
      <div class="pgrid" style="margin-top:10px">
        <div class="pcell"><div class="k">هدف (حدِ سود · ۲ تا ۳R)</div><div class="v">${fmt(p.tp)}</div></div>
        ${p.liq_target && p.rr_to_liq && p.rr_to_liq>p.rr ? `<div class="pcell"><div class="k">کششِ رانر (لیکوئیدیتیِ بعدی)</div><div class="v">${fmt(p.liq_target)} <span style="color:var(--muted);font-size:12px">۱:${p.rr_to_liq}</span></div></div>` : ""}
      </div>
      ${sizeHtml}
    </div>`;
  }

  // بلوکِ ناحیه‌ی OTE (۰.۶۲–۰.۷۹ فیب)
  let oteHtml="";
  if(d.ote){
    const o=d.ote;
    const inside=o.inside;
    const cls=inside?"ote-in":"ote-out";
    const icon=inside?"✅":"⛔";
    const head=inside
      ? "قیمت داخلِ ناحیه‌ی موفقِ ورود (OTE) است — ورودِ باکیفیت"
      : "قیمت بیرونِ ناحیه‌ی موفق است — بهتر است منتظرِ پولبک بمانی";
    oteHtml=`<div class="ote ${cls}">
      <div class="ote-head">${icon} ناحیه‌ی OTE (۰.۶۲ تا ۰.۷۹ فیب)</div>
      <div class="ote-body">${head}</div>
      <div class="ote-nums">
        <span>محدوده‌ی موفقِ ورود: <b>${fmt(o.low)} – ${fmt(o.high)}</b></span>
        <span>قیمتِ فعلی: <b>${fmt(d.last_price)}</b> (فیبِ ${o.fib_pct}٪)</span>
      </div>
      <button class="alarm-btn" id="alarmBtn" title="روی این ناحیه‌ی OTE آلارم بگذار؛ هر ۹۰ ثانیه بررسی می‌شود و وقتی قیمت واردِ ناحیه شد خبر می‌دهد.">🔔 آلارم روی این ناحیه بگذار</button>
      <span id="alarmMsg" class="jmsg"></span>
    </div>`;
  }

  let badges="";
  if(d.killzone){badges+=`<span class="badge kz">🕐 ${kzFa(d.killzone)}</span>`;}
  if(d.macro && d.macro.gate){
    const g=d.macro.gate.toLowerCase();
    const cls=g.includes("red")?"g-red":g.includes("amber")?"g-amber":"g-green";
    badges+=`<span class="badge ${cls}">گیتِ خبر: ${gateFa(d.macro.gate)}</span>`;
  }

  let upcoming="";
  if(d.macro && d.macro.upcoming && d.macro.upcoming.length){
    upcoming=`<div class="upcoming">⚠️ اخبارِ مهمِ پیشِ رو (۴۸س): ${d.macro.upcoming.join(" · ")}</div>`;
  }

  const biasStrip = d.bias_by_tf ? Object.entries(d.bias_by_tf).map(([k,v])=>`${k}=${v}`).join(" · ") : "";

  // کارتِ پنجره‌ی سیلوربولت نیویورک — فقط در حالتِ sb_ny نمایش داده می‌شود
  let sbHtml="";
  if(d.is_sb_mode){
    const w=d.sb_window||{};
    const open=w.in_window;
    const stateTxt = open ? "🟢 پنجره باز است — تا بسته‌شدن:" : "🟠 پنجره بسته است — تا بازشدنِ ۰۹:۰۰ ET:";
    const stateCls = open ? "sb-open" : "sb-shut";
    const nowEt = (w.et_hour!=null) ? `${String(w.et_hour).padStart(2,"0")}:${String(w.et_minute||0).padStart(2,"0")} ET` : "—";
    const gate = open
      ? `<div style="color:#22d3a5;font-size:13px;margin-top:6px">✅ الان داخلِ پنجره‌ای — شرایطِ ورودِ زیر را روی چارتِ ۱ دقیقه دنبال کن.</div>`
      : `<div style="color:#f59e0b;font-size:13px;margin-top:6px">⏳ خارج از پنجره — سیگنالِ ورود فقط بینِ ۰۹:۰۰ تا ۱۱:۰۰ ET معتبر است. تایمرِ بالا تا بازشدن می‌شمارد.</div>`;
    sbHtml=`<div class="sbwin">
      <h3>🎯 سیلوربولت نیویورک — استراتژیِ ۱ دقیقه (پنجره‌ی ۰۹:۰۰–۱۱:۰۰ ET)</h3>
      <div id="sbState" class="sb-state ${stateCls}">${stateTxt}</div>
      <div class="sb-timer" id="sbTimer">—</div>
      <div style="color:var(--muted);font-size:12px;margin-top:4px">ساعتِ فعلیِ نیویورک: <b>${nowEt}</b></div>
      ${gate}
      <ol class="sb-steps">
        <li><b>بایاس (قبل از ۰۹:۰۰):</b> جهتِ روزت را از ۱۵m/۵m بگیر؛ فقط هم‌جهت معامله کن. سقف/کفِ سشنِ آسیا و لندن را به‌عنوانِ لیکوئیدیتیِ هدف علامت بزن.</li>
        <li><b>سوئیپ (جوداس):</b> صبر کن قیمت یک لیکوئیدیتیِ نزدیک را بزند (کفِ ساعتِ قبل برای خرید، سقف برای فروش) — تله‌ی استاپِ خردها.</li>
        <li><b>ام‌اس‌اس + دیسپلیسمنت:</b> بلافاصله بعدِ سوئیپ، یک کندلِ پرقدرت باید ساختارِ ۱m را خلافِ سوئیپ با <b>کلوز</b> بشکند (نه فتیله).</li>
        <li><b>فیرولیوگپ:</b> همان کندلِ دیسپلیسمنت یک FVGِ ۳کندلی می‌سازد — ناحیه‌ی ورودِ تو.</li>
        <li><b>ورود/استاپ/هدف:</b> لیمیت روی لبه‌ی FVG · استاپ پشتِ فتیله‌ی سوئیپ · هدف لیکوئیدیتیِ مقابل (سقف/کفِ آسیا/لندن)، با RR ۱:۲ تا ۱:۳.</li>
      </ol>
    </div>`;
  }

  res.innerHTML=`<div class="card">
    <div class="rhead">
      <div class="sym">${d.symbol}</div>
      <span class="dir ${dirClass(d.direction)}">${d.direction}</span>
      <span class="price" title="کلوزِ آخرین کندلِ بستهٔ تایم‌فریمِ ورود (نه قیمتِ لحظه‌ایِ کندلِ ناقص).">قیمت: ${fmt(d.last_price)}</span>
      <div class="spacer"></div>
      <div class="grade" style="background:${gradeColor(d.grade)}">${d.grade}</div>
    </div>
    <div class="metaline">
      <span>سبک: <b>${d.style}</b></span>
      <span>تایم‌فریم‌ها: <b>${(d.timeframes||[]).join(" ، ")}</b></span>
      ${biasStrip?`<span>بایاس: <b>${biasStrip}</b></span>`:""}
    </div>
    ${dataHtml}
    ${smtHtml}
    ${riskHtml}
    <div class="scorebar"><div class="scorefill" style="width:${pct}%;background:${gradeColor(d.grade)}"></div></div>
    <div class="scoretxt">امتیاز: <b style="color:var(--txt)">${d.score}</b> از ${d.max_score} (${pct}٪)</div>
    <table>
      <thead><tr><th>وضعیت</th><th>معیار / جزئیات</th><th>امتیاز</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
    ${planHtml}
    ${sbHtml}
    ${oteHtml}
    <div style="margin-top:14px">${badges}</div>
    ${upcoming}
    <div class="verdict">${d.verdict||""}</div>
    <div class="jrnrow">
      <button id="jbtn" class="jbtn" ${d.plan?"":"disabled"} title="این ستاپ را با پلنِ عددی‌اش در ژورنالِ معاملات ثبت کن. تا وقتی پلنِ معتبری نباشد غیرفعال است.">💾 ثبت در ژورنال</button>
      <span id="jmsg" class="jmsg"></span>
    </div>
  </div>`;
  window._last = rawD;
  if(refreshBtn) refreshBtn.disabled = false;
  const jb = document.getElementById("jbtn");
  if(jb) jb.onclick = saveJournal;
  const ab = document.getElementById("alarmBtn");
  if(ab) ab.onclick = setOteAlarm;
  // تایمرِ زنده‌ی سیلوربولت را استارت بزن (اگر در این حالت هستیم)
  if(d.is_sb_mode && d.sb_window){ startSbTimer(d.sb_window); }
  else if(_sbTimer){ clearInterval(_sbTimer); _sbTimer=null; }
  // چراغ‌های ستاپ‌ها بعد از هر تحلیل تازه شوند (اگر پنل باز است)
  renderSetups(d.setup_statuses);
  // چیپِ سنِ داده فوراً تازه شود (بدونِ انتظارِ ۳۰ ثانیه‌ی تایمر)
  loadData();
}

// ── پنلِ ستاپ‌ها: همیشه بالای صفحه، مستقل از کارتِ نتیجه ──────────────
// چهار ستاپ: سه ستاپِ بک‌تست‌شده (walk=1200–1500، جمعِ ۲۴ معامله: WR~۶۶٪، totalR +6.49)
// + ستاپِ چهارم از ویدیوی Smart Risk 2026 (سوئیپِ سشن + SMT دایورجنس + IFVG/Breaker).
// آمارِ ستاپ ۴ هنوز ادعایی ندارد (سورسِ عددیِ مستقل نداریم) — صادقانه «—» است.
const scalpSetups=[
  {t:"۱) پولبک به OTE در امتداد روند (ستاپِ اصلی)",
   wr:"۶۲–۷۰٪", r:"+4.5R (ETH · ۱۰ معامله)",
   path:["بایاس: روندِ 1h را بخوان (HH/HL صعودی یا LH/LL نزولی) — فقط هم‌جهت معامله کن",
         "صبر کن قیمت به ناحیه‌ی OTE (۰.۶۲–۰.۷۹ فیبِ آخرین پای ایمپالس) پولبک بزند",
         "روی 5m منتظر سوئیپِ لیکوئیدیتی بمان (فتیله زیرِ کف/بالای سقفِ قبلی + کلوزِ برگشتی)",
         "چاک/MSS هم‌جهت روی 15m تأیید شود + کندلِ دیسپلیسمنت (بدنه ≥ ۱.۵× میانگین)",
         "ورود: لیمیت روی لبه‌ی FVG یا گلدن‌پاکتِ ۰.۷۰۵ · استاپ پشتِ فتیله‌ی سوئیپ",
         "هدف: لیکوئیدیتیِ مقابل با RR حداقل ۱:۲ (سقفِ ۳R)"],
   note:"بیشترین تعداد سیگنال و پایدارترین آمار — ستاپِ پیش‌فرضِ اسکلپ."},
  {t:"۲) سوئیپِ سشن → برگشت از زونِ HTF (سبکِ طلای Smart Risk)",
   wr:"۶۷٪ (XAU)", r:"+1.6R (طلا · ۶ معامله)",
   path:["روی 30m زونِ عرضه/تقاضا (اردربلاک/FVGِ مبدأِ حرکتِ ایمپالسی) را علامت بزن — حداکثر ۳ کندل",
         "صبر کن قیمت وارد زون شود و حداقل ۳۰٪ آن را میتیگیت کند (اولین لمسِ سطحی = نه)",
         "برو روی 5m؛ سوئیپِ لیکوئیدیتیِ خلافِ جهتِ موردنظرت را تماشا کن (جوداس)",
         "MSS خلافِ سوئیپ با کلوزِ کندل تأیید شود",
         "ورود: لبه‌ی FVG یا اردربلاکِ 5m · استاپ پشتِ فتیله‌ی سوئیپ",
         "هدف: لیکوئیدیتیِ مقابل (EQH/EQL یا سقف/کفِ سشن) با RR ۱:۲ تا ۱:۳"],
   note:"بهترین ستاپ برای طلا و جفت‌های پرنوسانِ سشنِ نیویورک."},
  {t:"۳) ادامه‌دهنده پس از BOS (هم‌جهت با روندِ تازه‌شکسته)",
   wr:"۸۰٪ گریدِ B (BTC)", r:"+1.8R (BTC · ۵ معامله)",
   path:["روی 15m یک BOS تازه با کندلِ دیسپلیسمنت‌دار شناسایی کن (نه شکستِ بی‌جان)",
         "منتظر پولبکِ قیمت به مبدأِ حرکتِ شکست بمان (اردربلاکِ سازنده‌ی BOS)",
         "روی 5m ساختارِ کوچک هم‌جهت بسازد: HL بالاتر برای خرید / LH پایین‌تر برای فروش",
         "FVGِ داخلِ حرکتِ شکست پر نشده باشد = هدف و ورودِ هم‌زمان",
         "ورود: لیمیت در اردربلاک/FVG · استاپ زیرِ مبدأِ حرکت (پشتِ ساختار، نه درصدِ ثابت)",
         "هدف: اولین لیکوئیدیتیِ مقابل با کفِ RR ۱:۲"],
   note:"وین‌ریتِ بالا اما سیگنالِ کمتر — صبورانه، فقط BOSهای دیسپلیسمنت‌دار."},
  {t:"۴) سوئیپ + SMT دایورجنس بین جفت‌های همبسته (مدلِ Smart Risk 2026)",
   wr:"—", r:"— (آمارِ مستقل هنوز)",
   path:["در ساعتِ درستِ سشن (اوپنِ لندن/نیویورک — نه وسطِ رِنجِ آرام)، یکی از دو جفتِ همبسته به زونِ HTF (FVGِ پرنشده یا زونِ عرضه/تقاضای سشنِ قبل) می‌رسد یا لیکوئیدیتیِ سشنِ قبلی را سوئیپ می‌کند",
         "SMT را بین دو جفتِ درست ببین (EURUSD↔GBPUSD · SPX500↔NAS100 · XAUUSD↔XAGUSD · AUDUSD↔NZDUSD): یکی سقفِ بالاتر/کفِ پایین‌تر می‌زند و لیکوئیدیتی را می‌گیرد، دیگری رهایش می‌کند",
         "برو روی 1m؛ ورود: IFVG — فیرولیوگپی که خلافِ جهتِ سوئیپ نقض و معکوس شده، به‌عنوانِ مقاومت/حمایتِ جدید. روی 5m: بریکر یا میدیگشن بلاکِ بعد از حرکتِ دستکاری",
         "تأییدِ MSS هم‌جهت، در همان تایم‌فریمِ ورود، بعد از سوئیپ",
         "ورود: کلوزِ کندلِ بعد از IFVG، یا لیمیت روی مرزِ دورِ IFVG / پایینِ بریکر · استاپ پشتِ فتیله‌ی سوئیپ",
         "هدف: نزدیک‌ترین لیکوئیدیتیِ مقابل روی تایم‌فریمِ ورود، یا میدرِنج/کفِ سشنِ آسیا؛ یا RR ثابتِ ۲.۵–۳R. ورود را روی نمادِ **سوئیپ‌کننده** بگیر، نه هر دو"],
   note:"چراغِ سبز یعنی دایورجنس + سوئیپ با هم؛ اگر فقط دایورجنس باشد زرد است (ورود روی نمادِ سوئیپ‌کننده). ستاپِ مکملِ سه ستاپِ قبل — نه جایگزینشان."}
];
function renderSetups(statuses){
  const list=document.getElementById("spList");
  const state=document.getElementById("spState");
  if(!list) return;
  const st = statuses || [null,null,null,null];
  if(state){
    if(statuses){
      state.textContent=`— آخرین تحلیل: ${(window._last&&window._last.symbol)||""} · ${new Date().toLocaleTimeString("fa-IR")}`;
    }else{
      state.textContent="— اول یک تحلیل بگیر تا چراغ‌ها روشن شوند";
    }
  }
  const lamp = s => s==="green" ? `<span class="lamp g">🟢 تأییدِ قوی</span>`
                : s==="yellow" ? `<span class="lamp y">🟡 منتظرِ شرایط</span>`
                : s==="red" ? `<span class="lamp r">🔴 شرایط نیست</span>`
                : `<span class="lamp y">⚪ بی‌داده — تحلیل بگیر</span>`;
  list.innerHTML = scalpSetups.map((s,i)=>`
    <div class="acc-item${st[i]&&st[i].state==="green"?" open":""}">
      <button class="acc-head" data-i="${i}">
        <span>${s.t}</span>${lamp(st[i]&&st[i].state)}<span class="arr">▼</span>
      </button>
      <div class="acc-body">
        ${st[i] ? `<div class="acc-why">${st[i].why||""}</div>` : ""}
        <div class="acc-path"><b>مسیرِ ستاپ:</b><br>${s.path.map((p,j)=>`${j+1}. ${p}`).join("<br>")}</div>
        <div class="acc-stats"><span>📊 وین‌ریتِ بک‌تست: <b>${s.wr}</b></span><span>💰 بازده: <b>${s.r}</b></span></div>
        <div style="margin-top:8px;color:var(--muted);font-size:12px">💡 ${s.note}</div>
      </div>
    </div>`).join("");
  list.querySelectorAll(".acc-head").forEach(h=>{
    h.onclick=()=>{
      h.closest(".acc-item").classList.toggle("open");
    };
  });
}
// دکمه‌ی تاگلِ پنلِ ستاپ‌ها
const setupsBtn=document.getElementById("setupsBtn"), setupsPanel=document.getElementById("setupsPanel");
if(setupsBtn && setupsPanel){
  setupsBtn.onclick=()=>{
    const open=setupsPanel.classList.toggle("open");
    setupsBtn.classList.toggle("active",open);
    if(open) renderSetups(window._last && window._last.setup_statuses);
  };
}
// رندرِ اولیه: سه ستاپ با چراغِ «بی‌داده» از همان ابتدا دیده شوند
renderSetups(null);

// دکمه‌ی فاندمنتال — صفحه‌ی جداگانه‌ی اخبارِ اقتصادی را در تبِ نو باز می‌کند
// ⚠ تورِ ایمنیِ لازم (شکایتِ واقعیِ کاربر: «کلیدا از کار افتادن — مثلاً فاندمنتال»):
// در نصبِ PWA (حالتِ display-mode: standalone) و با پاپ‌آپ‌بلاکر، `window.open`
// **NULL** برمی‌گرداند و کلید بی‌صدا می‌مُرد (نه تبی، نه پیامی). پس اگر تبِ نو
// نیامد، همان تب به صفحه‌ی فاندمنتال می‌رود — «کلیدِ بی‌واکنش» ممنوع.
const fundBtn=document.getElementById("fundBtn");
if(fundBtn){
  fundBtn.onclick=()=>{
    let tab=null;
    try{ tab=window.open("/fundamental","_blank","noopener"); }catch(e){ tab=null; }
    if(!tab) location.assign("/fundamental");
  };
}

// دکمه‌ی 📲 نصب روی دستگاه — آدرسِ قابل‌اشتراک + راهنمای هر پلتفرم + رویدادِ نصب
(function(){
  const ib=document.getElementById("installBtn");
  if(!ib) return;
  let deferredPrompt=null, installed=false;
  window.addEventListener("beforeinstallprompt", (e)=>{
    e.preventDefault(); deferredPrompt=e;
    if(installed) return;
    ib.classList.add("pulsing");
    ib.title="✅ مرورگرِ این دستگاه نصبِ مستقیم را پیشنهاد می‌دهد — کلیک کن و «نصب» را بزن.";
  });
  window.addEventListener("appinstalled", ()=>{
    installed=true; deferredPrompt=null; ib.classList.remove("pulsing");
  });
  ib.onclick=async ()=>{
    if(deferredPrompt && !installed){
      try{
        deferredPrompt.prompt();
        const res=await deferredPrompt.userChoice;
        if(res && res.outcome==="accepted"){ installed=true; ib.classList.remove("pulsing"); return; }
        // رد کرد → پنجرهٔ راهنما را نشان بده (کاربر شاید توضیح می‌خواهد)
      }catch(e){}
    }
    let base="";
    try{
      const r=await fetch("/api/install",{cache:"no-store"});
      const j=await r.json();
      if(j && j.lan && j.lan.url) base=j.lan.url;
    }catch(e){}
    const own=base || location.origin;
    const open=own.replace(/\/$/, "") + "/";
    const sw=("serviceWorker" in navigator);
    const swTxt=sw ? "✅ سرویس‌ورکر ثبت شده — آفلاین هم باز می‌شود" : "⚠ سرویس‌ورکر در این مرورگر نیست — نصبِ PWA ممکن نیست";
    openModal("📲 نصبِ pipfound روی دستگاه", `
      <div class="inst-h">آدرسِ این اپ</div>
      <div class="inst-url" id="instUrl">${open}</div>
      <div class="inst-row">
        <button class="inst-cp" id="instCopy">📋 کپیِ آدرس</button>
        <span class="inst-note">این آدرس را در مرورگرِ هر دستگاهی که به همین شبکه است باز کن — روی گوشی از طریقِ Wi-Fiِ خانه.</span>
      </div>
      <div class="inst-h">راهنمای هر دستگاه</div>
      <div class="inst-grid">
        <div class="inst-card"><div class="t">🤖 اندروید (کروم)</div><ol><li>آدرس را باز کن</li><li>منوی ⋮ → «Add to Home screen / نصب برنامه»</li><li>«Install / نصب» را بزن</li></ol></div>
        <div class="inst-card"><div class="t">🍎 آیفون/آیپد (سافاری)</div><ol><li>آدرس را در سافاری باز کن</li><li>دکمهٔ اشتراک ⬆ → «Add to Home Screen»</li><li>«Add» را بزن</li></ol></div>
        <div class="inst-card"><div class="t">💻 ویندوز (کروم/اج)</div><ol><li>آدرس را باز کن</li><li>آیکونِ ⊕ در نوارِ آدرس (یا منوی ⋯ → Apps)</li><li>«Install» را بزن</li></ol></div>
        <div class="inst-card"><div class="t">💻 مک (کروم/اج)</div><ol><li>آدرس را باز کن</li><li>آیکونِ ⊕ در نوارِ آدرس</li><li>«Install» — اپ جدا از مرورگر باز می‌شود</li></ol></div>
      </div>
      <div class="inst-status">${swTxt}${(deferredPrompt||installed)?" · وضعیتِ نصبِ این مرورگر: "+(installed?"نصب شده":"آمادهٔ نصبِ مستقیم"):""}</div>
      <div class="inst-warn">نکتهٔ سافاریِ آیفون: اگر این سرور با HTTPSِ خودگواهی‌شده باز شده، اول یک بار هشدارِ گواهی را بپذیر و صفحه را کامل باز کن — بعد «Add to Home Screen» کار می‌کند.</div>
    `);
    const cp=document.getElementById("instCopy");
    if(cp){ cp.onclick=async ()=>{
      try{ await navigator.clipboard.writeText(open); cp.textContent="✅ کپی شد"; }
      catch(e){
        // فالبک بدونِ HTTPS: انتخابِ متن برای کپیِ دستی
        const u=document.getElementById("instUrl");
        if(u){ const rg=document.createRange(); rg.selectNodeContents(u);
               const s=getSelection(); s.removeAllRanges(); s.addRange(rg); }
        cp.textContent="متن انتخاب شد — ⌘C بزن";
      }
      setTimeout(()=>{ cp.textContent="📋 کپیِ آدرس"; }, 1800);
    }; }
  };
})();

// ── به‌روزرسانیِ اپ: نامِ کشِ سرویس‌ورکر به بازنگریِ کد گره خورده (سرور جایش
// می‌گذارد)، و جانشینیِ نسخهٔ تازه **با تأییدِ کاربر** انجام می‌شود. اگر تازه
// در حالتِ انتظار بماند، بنرِ #pfSwBanner دیده می‌شود (`pfWatchInstall` می‌گوید
// هر نسخهٔ در صفی — حتی یکی که خودِ همین بارگذاری راهش انداخته — دیده شود)؛
// دکمهٔ «به‌روزرسانی»
// پیامِ SKIP_WAITING را می‌فرستد و با controllerchange صفحه یک‌بار رفرش
// می‌شود. مهم: در نصبِ اول یا جانشینیِ خودسر هیچ بنری نشان داده نمی‌شود و هیچ
// رفرشی رخ نمی‌دهد (بنرِ اشتباهی = بی‌اعتبارشدنِ بنر).
let pfReg=null, pfAsked=false, pfReloading=false;
// «بعداً»ی کاربر تا پایانِ **همین بازدید** یادش می‌مانَد: بارگذاریِ دوباره/رفرش
// بنر را برنمی‌گرداند (کاربری که یک‌بار «بعداً» گفته نباید در هر بارگذاری
// دوباره بنر ببیند)، ولی با بستنِ تب فراموش می‌شود. عمداً `localStorage` نیست:
// آن تا ابد بنر را خفه می‌کرد و کاربر هیچ‌وقت خبرِ نسخهٔ تازه را نمی‌گرفت.
const PF_SW_LATER="pfSwLater";
function pfLaterSaid(){
  try{ return sessionStorage.getItem(PF_SW_LATER)==="1"; }catch(e){ return false; }
}
function pfMarkLater(){
  try{ sessionStorage.setItem(PF_SW_LATER,"1"); }catch(e){}
}
function pfForgetLater(){
  try{ sessionStorage.removeItem(PF_SW_LATER); }catch(e){}
}
function pfShowUpdate(){
  if(pfLaterSaid()) return;      // «بعداً» تا پایانِ همین بازدید احترام دارد
  const b=document.getElementById("pfSwBanner");
  if(b) b.classList.add("show");
}
// پرسشِ وضعیتِ سرویس‌ورکر: «پوستهٔ فعال سالم است؟ چند کشِ قبلی نگه داشته شده؟»
// در حالتِ «برگردانِ نسخه» (نسخهٔ تازه ناقص بوده) صفحه باید همین را به کاربر
// بگوید، وگرنه ارتقا بی‌صدا عقب می‌افتد و کاربر فکر می‌کند اپ خراب است.
function pfAskWho(){
  return new Promise((res)=>{
    const done=(v)=>{ try{ navigator.serviceWorker.removeEventListener("message", on); }
                      catch(e){} res(v); };
    const on=(ev)=>{ const d=ev.data||{}; if(d.type==="PF_WHO_ACK") done(d); };
    const ctrl=navigator.serviceWorker.controller;
    if(!ctrl) return done(null);
    navigator.serviceWorker.addEventListener("message", on);
    ctrl.postMessage({type:"PF_WHO"});
    setTimeout(()=>done(null), 4000);
  });
}
// مهم: پیامِ «برگردانِ نسخه» **عمداً** به یادِ «بعداً» گره نخورده است — اگر
// کاربر در همین بازدید «بعداً» گفته باشد هم این هشدار هر بار دیده می‌شود؛
// برگردان یعنی «نسخهٔ تازه ناقص بود»، و این خبر نباید بی‌صدا بمانَد.
function pfShowRollback(){
  const b=document.getElementById("pfSwBanner");
  if(!b || b.classList.contains("show")) return;   // بنرِ «نسخهٔ تازه» اولویت دارد
  const t=document.getElementById("pfSwTxt");
  if(t) t.textContent="⚠ نسخهٔ تازه ناقص بود — روی نسخهٔ سالمِ قبلی ماندی (کشِ قبلی نگه داشته شد)";
  const btn=document.getElementById("pfSwBtn");
  if(btn) btn.textContent="تلاشِ دوباره";
  b.classList.add("warn");
  b.classList.add("show");
}
function pfHideUpdate(){
  pfMarkLater();                 // تا پایانِ همین بازدید یادش می‌مانَد
  const b=document.getElementById("pfSwBanner");
  if(b) b.classList.remove("show");
}
// دیده‌بانیِ «نسخهٔ تازهٔ در صف» — و رفعِ شکافِ واقعیِ S10: ثبتِ خودِ همین صفحه
// (`register("/sw.js")` سرِ بارگذاری) هم می‌تواند یک نسخهٔ تازه راه بیندازد. قبلاً
// شنوندهٔ `updatefound` بعد از دو `await` وصل می‌شد؛ اگر نصب در همان فاصله تمام
// می‌شد، هم `reg.waiting` در چکِ قبلش `null` بود و هم رویداد پیش از وصل‌شدنِ
// شنونده رخ داده بود → کاربر روی کدِ کهنه می‌ماند **بدونِ این‌که بداند نسخهٔ تازه
// در صف است** (این حالت در ساختِ بندِ ۹.۲ زنده دیده شد). پس دو کار می‌کنیم:
// (۱) شنونده **پیش از هر awaitِ بعدی** وصل می‌شود، و (۲) وضعیتِ *کنونیِ* ثبت هم
// یک‌بار خوانده می‌شود (نه فقط انتظارِ رویداد) — با هر دو، هر دو حالتِ مسابقه
// پوشش داده می‌شود. بنرِ نصبِ اول نباید بیاید: تنها وقتی نشان می‌دهیم که نسخهٔ
// دیگری کنترلِ صفحه را داشته باشد.
function pfWatchInstall(reg){
  const pfNotice=(w)=>{
    if(!navigator.serviceWorker.controller) return;   // نصبِ اول: بی‌بنر
    if(reg.waiting || (w && w.state==="installed")) pfShowUpdate();
  };
  const pfTrack=(w)=>{
    if(!w) return false;
    w.addEventListener("statechange", ()=>pfNotice(w));   // مسیرِ عادیِ رویداد
    pfNotice(w);        // شاید همین حالا به installed رسیده باشد
    return true;
  };
  reg.addEventListener("updatefound", ()=>{ if(!pfTrack(reg.installing)) pfNotice(null); });
  if(!pfTrack(reg.installing)) pfNotice(null);   // رویداد از قبل رخ داده بود
}
function pfSwSetup(){
  if(!("serviceWorker" in navigator)) return;
  if(!(location.protocol==="http:" || location.protocol==="https:")) return;
  const btn=document.getElementById("pfSwBtn");
  if(btn) btn.onclick=()=>{
    if(pfReg && pfReg.waiting){
      pfAsked=true;
      pfForgetLater();           // کاربر پذیرفت: «بعداً»ی قبلی باطل شود تا نسخهٔ
                                 // بازهم‌تازه‌تر در همین بازدید بی‌صدا نمانَد
      pfReg.waiting.postMessage({type:"SKIP_WAITING"});
      // تورِ ایمنی: اگر جانشینی تا ۴ ثانیه رخ نداد، رفرشِ ساده (HTML از سرور
      // می‌آید و کشِ صفحه تازه می‌شود) — "دکمهٔ بی‌اثر" بدترین حالت است.
      setTimeout(()=>{ if(!pfReloading) location.reload(); }, 4000);
    } else location.reload();
  };
  const later=document.getElementById("pfSwHide");
  if(later) later.onclick=pfHideUpdate;
  navigator.serviceWorker.addEventListener("controllerchange", ()=>{
    // فقط جانشینیِ تازه‌ای که **خودمان** خواستیم باعثِ رفرش می‌شود؛ نصبِ اول
    // (clients.claim) نباید صفحه را وسطِ کار از نو بالا بیاورد.
    if(!pfAsked || pfReloading) return;
    pfReloading=true;
    location.reload();
  });
  window.addEventListener("load", async ()=>{
    try{
      const reg=await navigator.serviceWorker.register("/sw.js");
      pfReg=reg;
      pfWatchInstall(reg);   // پیش از هر awaitِ بعدی — وگرنه نصبِ سریع بی‌بنر می‌مانَد
      if(reg.waiting) pfShowUpdate();      // نسخهٔ تازه از قبل در صف بود
      else {
        // هیچ نسخهٔ در انتظاری نیست؛ تنها حالتِ دیگری که کاربر باید بداند،
        // «برگردانِ نسخه» است (پوستهٔ تازه ناقص بوده و کشِ قبلی نگه داشته شده).
        const st=await pfAskWho();
        if(st && (st.shell_ok===false || (st.kept|0)>0)) pfShowRollback();
      }
    }catch(e){ /* PWA اختیاری است؛ نبودش اپ را نمی‌شکند */ }
  });
}
pfSwSetup();

// پنجره‌ی عمومی (مودال) — بدونِ وابستگیِ بیرونی
function openModal(title, html){
  const old=document.getElementById("pipModal");
  if(old) old.remove();
  const ov=document.createElement("div");
  ov.className="modal-overlay"; ov.id="pipModal";
  ov.innerHTML=`<div class="modal-box">
    <div class="modal-head"><h3>${title}</h3>
      <button class="modal-close" title="بستن">×</button></div>
    <div class="modal-content">${html}</div>
  </div>`;
  ov.addEventListener("click", e=>{ if(e.target===ov) ov.remove(); });
  ov.querySelector(".modal-close").onclick=()=>ov.remove();
  document.body.appendChild(ov);
}

// دکمه‌ی 📁 آرشیو اقتصادی — اخبارِ ۶ ساعتِ گذشته + جهتِ موردانتظار، بدونِ رفرشِ صفحه
const archiveBtn=document.getElementById("archiveBtn");
if(archiveBtn){
  archiveBtn.onclick=async ()=>{
    archiveBtn.disabled=true;
    try{
      archiveBtn.textContent="⏳ در حالِ خواندنِ آرشیو…";
      // سقفِ زمانیِ همان درخواست (مثلِ فید): دکمه هیچ‌وقت در «در حالِ خواندن»
      // گیر نمی‌ماند — یا آرشیو می‌آید یا پیامِ روشن می‌گیریم.
      const data=pfSafeText(await jfetch("/api/fundamental-archive?hours=6", 60000));
      archiveBtn.textContent="📁 آرشیو اخبار ۶ ساعتِ گذشته";
      if(data.error){
        openModal("📁 آرشیو اقتصادی", `<div class="arc-empty">خطا: ${data.error}</div>`);
        return;
      }
      const evs=data.events||[];
      const rows = evs.length ? evs.map(e=>{
        const v=e.verdict||{}, ef=v.effect||{};
        let vd="";
        if(v.found){
          const cls = v.outcome==="صعودی"?"v-up":(v.outcome==="نزولی"?"v-dn":"v-fl");
          const arr = v.outcome==="صعودی"?"▲":(v.outcome==="نزولی"?"▼":"◆");
          const dd = v.outcome==="صعودی"?"صعودی":(v.outcome==="نزولی"?"نزولی":"خنثی");
          const ff = v.beat?` · ${v.beat}`:"";
          const dd2 = v.dir?` · ${e.country_fa||e.country||""} ${v.dir}`:"";
          vd = `<div class="arc-v ${cls}"><span>${arr}</span><span>نتیجه: <span class="arc-num">${v.actual}</span></span><span>${dd}${ff}${dd2}</span></div>`;
          // تأثیرِ همین نتیجه — نه دو گزارهٔ شرطیِ «اگر بالا/پایین شد»
          const arw = x=>String(x||"").replace("صعود","").replace("نزول","").trim();
          const pr = (ef.pairs||[]).map(x=>`${x[0]} ${arw(x[1])}`).join(" · ");
          const gd = ef.gold?`${ef.gold[0]} ${arw(ef.gold[1])}`:"";
          const imp = [pr, gd].filter(Boolean).join(" · ");
          if(imp){ vd += `<div class="arc-i">تأثیرِ همین نتیجه: ${imp}</div>`; }
        }else if(data.source_ok===false){
          vd = `<div class="arc-v v-fl">◇ نتیجهٔ اعلام‌شده در دسترس نبود (منبعِ پاسخ نداد)</div>`;
        }else{
          // سکوت بدترین حالت است: خبرِ بی‌عدد (سخنرانی/…)
          vd = `<div class="arc-v v-fl">◇ این خبر عددِ اعلام‌شده ندارد — نتیجه و تأثیری برای گفتن نیست</div>`;
        }
        return `<div class="arc-ev">
          <div class="arc-t">${e.icon||""} ${e.title_fa||e.title||""}<span class="arc-en">${e.title||""}</span></div>
          <div class="arc-m">${e.country_fa||e.country||""} · ${e.when_fa||""}${e.minutes_ago!=null?` · ${e.minutes_ago} دقیقه پیش`:""} · ${e.impact==="High"?"پرتأثیر":"متوسط"}</div>
          ${vd}
        </div>`;
      }).join("") : `<div class="arc-empty">در ۶ ساعتِ گذشته خبرِ پرتأثیری در تقویم نبود.</div>`;
      openModal(`📁 آرشیو اقتصادی — ۶ ساعتِ اخیر (${data.count||0} خبر)`,
        rows + `<div class="arc-note">در این پنجره فقط «نتیجه» می‌آید: عددِ اعلام‌شدهٔ واقعی (Actual) + جهتِ آن برای ارز، و بعد «تأثیرِ همین نتیجه» روی جفت‌ارزها/طلا — چون خبر اعلام شده، گزارهٔ شرطیِ «اگر بالاتر از انتظار شد → …» این‌جا جایی ندارد. اگر عددی نیاید یعنی منبعِ اعلام‌شده در دسترس نبوده یا این خبر عددی نداشته (سخنرانی و …).</div>`);
    }catch(err){
      const cut=(err && err.name==="AbortError");
      openModal("📁 آرشیو اقتصادی", `<div class="arc-empty">`+
        (cut ? "آرشیو در ۶۰ ثانیه برنگشت (منبع کند/در دسترس نیست) — یک‌بارِ دیگر بزن."
             : `ارتباط ناموفق: ${pfEscape(err)}`) + `</div>`);
    }finally{
      archiveBtn.disabled=false;
      archiveBtn.textContent="📁 آرشیو اخبار ۶ ساعتِ گذشته";
    }
  };
}

async function setOteAlarm(){
  const d = window._last;
  if(!d || !d.ote){return;}
  const ab = document.getElementById("alarmBtn");
  const am = document.getElementById("alarmMsg");
  ab.disabled = true; am.textContent = "در حالِ ثبتِ آلارم…"; am.className="jmsg";
  try{
    const r = await fetch("/api/alarm", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({
        symbol: d.symbol, mode:"ote",
        low: d.ote.low, high: d.ote.high,
        direction: d.direction, style: d.style_key||"day"
      })
    });
    const j = await r.json();
    if(j.error){am.textContent="خطا: "+j.error; am.className="jmsg bad"; ab.disabled=false;}
    else{am.textContent=`🔔 آلارم فعال شد — با رسیدنِ ${d.symbol} به ناحیه‌ی OTE هشدار می‌گیری`; am.className="jmsg good";}
  }catch(err){
    am.textContent="ارتباط ناموفق: "+err; am.className="jmsg bad"; ab.disabled=false;
  }
}

async function saveJournal(){
  const d = window._last;
  if(!d || !d.plan){return;}
  const jb = document.getElementById("jbtn");
  const jmsg = document.getElementById("jmsg");
  jb.disabled = true; jmsg.textContent = "در حالِ ثبت…"; jmsg.className = "jmsg";
  try{
    const r = await fetch("/api/journal", {
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body: JSON.stringify(d)
    });
    const j = await r.json();
    if(j.error){jmsg.textContent = "خطا: "+j.error; jmsg.className="jmsg bad"; jb.disabled=false;}
    else{
      // هشدارِ هم‌بستگی *در لحظهٔ ثبت* — اگر پوزیشن‌های باز با این معامله
      // هم‌بسته باشند (یا خلافِ جهتشان باشد) همان‌جا گوشزد می‌شود.
      const cw = (j.correlation && j.correlation.warnings) || [];
      if(cw.length){
        jmsg.textContent = `⚠ ثبت شد — معامله‌ی #${j.added} (${j.symbol}) · تذکرِ هم‌بستگی: ` + cw.join(" · ");
        jmsg.className="jmsg bad";
      }else{
        jmsg.textContent = `✅ ثبت شد — معامله‌ی #${j.added} (${j.symbol}) · تضادِ هم‌بستگی ندیدم`;
        jmsg.className="jmsg good";
      }
    }
  }catch(err){
    jmsg.textContent = "ارتباط ناموفق: "+err; jmsg.className="jmsg bad"; jb.disabled=false;
  }
}

function pfEscape(value){
  return String(value == null ? "" : value).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

function pfSafeText(value){
  if(typeof value === "string") return pfEscape(value);
  if(Array.isArray(value)) return value.map(pfSafeText);
  if(value && typeof value === "object") return Object.fromEntries(Object.entries(value).map(([key,v])=>[key,pfSafeText(v)]));
  return value;
}

function fmt(x){
  if(x==null)return "—";
  const a=Math.abs(x);
  if(a>=1000)return (+x).toFixed(1);
  if(a>=10)return (+x).toFixed(3);
  return (+x).toFixed(5);
}
function kzFa(k){
  if(!k)return "";
  const m={"London Open":"اوپنِ لندن","New York AM":"نیویورک صبح","London Close":"کلوزِ لندن",
    "New York PM":"نیویورک بعدازظهر","Asian Range":"رِنجِ آسیایی"};
  const labels=Object.entries(m).filter(([en,fa])=>k.includes(en)).map(([en,fa])=>fa);
  if(labels.length)return "کیل‌زونِ "+labels.join(" و ");
  return "خارج از کیل‌زونِ اصلی";
}
function gateFa(g){
  const s=(g||"").toUpperCase();
  if(s.includes("RED"))return "قرمز (ورود ممنوع)";
  if(s.includes("AMBER"))return "کهربایی (احتیاط)";
  if(s === "GREEN")return "سبز (عادی)";
  return "نامعلوم (تأیید خبری نداریم)";
}

// ── چارتِ زندهٔ TradingView ──
const TV_MAP = __TVMAP__;
function tvSymbol(sym){
  const s=(sym||"").trim().toUpperCase();
  if(TV_MAP[s]) return TV_MAP[s];
  if(s.length===6 && /^[A-Z]+$/.test(s)) return "FX_IDC:"+s;
  return s;
}
function tvInterval(){
  return ({scalp:"15",day:"60",swing:"240"})[style] || "60";
}
function showLiveChart(sym){
  const box=document.getElementById("tvBox");
  const lbl=document.getElementById("tvSymLbl");
  const tv=tvSymbol(sym);
  lbl.textContent = "— "+sym;
  const url="https://s.tradingview.com/widgetembed/?symbol="+encodeURIComponent(tv)
    +"&interval="+tvInterval()
    +"&theme=dark&style=1&timezone=Etc/UTC&hide_side_toolbar=0&withdateranges=1&hideideas=1&locale=fa";
  box.innerHTML=`<iframe src="${url}" allowtransparency="true" scrolling="no" allowfullscreen></iframe>`;
}

// ── آپلود و مرورِ اسکرین‌شات ──
const shotFile=document.getElementById("shotFile");
const shotPick=document.getElementById("shotPick");
const shotNote=document.getElementById("shotNote");
const shotMsg=document.getElementById("shotMsg");
shotPick.onclick=()=>shotFile.click();
shotFile.onchange=async()=>{
  const f=shotFile.files[0];
  if(!f)return;
  if(f.size>12*1024*1024){shotMsg.textContent="فایل بیش از ۱۲ مگابایت است.";shotMsg.className="jmsg bad";return;}
  shotMsg.textContent="در حالِ آپلود…";shotMsg.className="jmsg";shotPick.disabled=true;
  try{
    const dataurl=await new Promise((res,rej)=>{
      const rd=new FileReader();rd.onload=()=>res(rd.result);rd.onerror=rej;rd.readAsDataURL(f);
    });
    const r=await fetch("/api/screenshot",{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({symbol:symIn.value.trim(),note:shotNote.value.trim(),dataurl})
    });
    const j=await r.json();
    if(j.error){shotMsg.textContent="خطا: "+j.error;shotMsg.className="jmsg bad";}
    else{shotMsg.textContent="✅ آپلود شد.";shotMsg.className="jmsg good";shotNote.value="";loadShots();}
  }catch(err){shotMsg.textContent="آپلود ناموفق: "+err;shotMsg.className="jmsg bad";}
  finally{shotPick.disabled=false;shotFile.value="";}
};

async function loadShots(){
  try{
    const r=await fetch("/api/screenshots");
    const list=await r.json();
    const grid=document.getElementById("shotGrid");
    if(!list.length){grid.innerHTML='<div class="aempty">هنوز اسکرین‌شاتی آپلود نکرده‌ای.</div>';return;}
    grid.innerHTML=list.map(s=>{
      const src="/api/screenshot?id="+encodeURIComponent(s.id);
      const sym=s.symbol?`<b>${pfEscape(s.symbol)}</b> · `:"";
      const note=s.note?pfEscape(s.note):"بدونِ یادداشت";
      return `<div class="shot">
        <img src="${src}" data-full="${src}" alt="chart">
        <div class="meta">${sym}${note}<br>${pfEscape(s.created||"")}
          <br><button class="sdel" data-id="${pfEscape(s.id)}" title="این اسکرین‌شات را برای همیشه حذف کن.">حذف</button></div>
      </div>`;
    }).join("");
    grid.querySelectorAll("img").forEach(im=>{
      im.onclick=()=>{const lb=document.getElementById("lightbox");
        document.getElementById("lightboxImg").src=im.dataset.full;lb.classList.add("on");};
    });
    grid.querySelectorAll(".sdel").forEach(b=>{
      b.onclick=async()=>{await fetch("/api/screenshot?id="+encodeURIComponent(b.dataset.id),{method:"DELETE"});loadShots();};
    });
  }catch(e){}
}
document.getElementById("lightbox").onclick=function(){this.classList.remove("on");};
loadShots();

// ── رِندرِ آلارم‌ها + پولینگِ زنده ──
async function loadAlarms(){
  try{
    const r = await fetch("/api/alarms");
    const list = await r.json();
    const box = document.getElementById("alarmsList");
    const stEl = document.getElementById("alarmsState");
    const nGap = list.filter(a=>a.mode==="gap").length, nOte = list.length - nGap;
    if(stEl){
      if(!list.length) stEl.textContent = "· بدونِ آلارم";
      else if(nGap && !nOte) stEl.textContent = "· "+nGap+" گپ‌بانِ فعال";
      else if(nGap) stEl.textContent = "· "+nOte+" آلارمِ قیمت و "+nGap+" گپ‌بان";
      else stEl.textContent = "· "+nOte+" آلارمِ فعال";
    }
    if(!list.length){box.innerHTML='<div class="aempty">هنوز آلارمی نگذاشته‌ای.</div>';return;}
    box.innerHTML = list.map(a=>{
      const trig = a.triggered;
      // گپ‌بان‌ها ساختارِ دیگری دارند: آدرس ندارند، تایم‌فریم و وضعیتِ پویش و
      // آخرین هشدار دارند — جدا رندر می‌شوند تا مثلِ آلارمِ قیمتِ ناقص به‌نظر نرسند.
      if(a.mode==="gap"){
        const hits=a.hits||[], last=hits.length?hits[hits.length-1]:null;
        const seeded=a.seeded
          ? `پایه‌گذاری شد (${a.scanned||0} گپ دید · ${a.reliable_now||0} قابلِ اتکا)`
          : "دورِ اول: پایه‌گذاریِ بی‌صدا — هنوز هشداری ندارد";
        const scanline=a.last_scan ? `آخرین پویش: ${a.last_scan}` : "در انتظارِ اولین پویش (تا ۵ دقیقه)";
        const px=a.last_price!=null ? `<span class="apx">فعلی: ${fmt(a.last_price)}</span>` : "";
        return `<div class="alarm-item">
          <span class="asym">${pfEscape(a.symbol)}</span>
          <span class="arng">گپ‌بان · تایم‌فریم ${pfEscape(a.tf||"—")}</span>
          ${px}
          <span class="astat"><span class="pill waiting">👁 زیرِ نظارت</span></span>
          <button class="adel" data-id="${pfEscape(a.id)}" title="این نظارتِ گپ را حذف کن؛ دیگر پویش نمی‌شود.">حذف</button>
          <div class="arng" style="width:100%">${scanline} · ${seeded}${a.alerts?` · 🧩 هشدارها: ${a.alerts}`:""}</div>
          ${last?`<div class="arng" style="width:100%">🔔 آخرین گپِ قابلِ اتکا (${pfEscape(last.at||"")}): <b>${pfEscape(last.grade||"—")}</b> — ${pfEscape(last.why||"")}</div>`:""}
        </div>`;
      }
      const dirFa = (a.direction==="صعودی"||a.direction===1)?"خرید":((a.direction==="نزولی"||a.direction===-1)?"فروش":"—");
      const pill = trig
        ? `<span class="pill hit">✅ رسید!</span>`
        : `<span class="pill waiting">⏳ در انتظار</span>`;
      const reason = trig && a.hit_reason ? `<div class="arng" style="width:100%">${pfEscape(a.hit_reason)} · ${pfEscape(a.triggered_at||"")}</div>` : "";
      const px = a.last_price!=null ? `<span class="apx">فعلی: ${fmt(a.last_price)}</span>` : "";
      return `<div class="alarm-item ${trig?'trig':''}">
        <span class="asym">${pfEscape(a.symbol)}</span>
        <span class="arng">${dirFa} · OTE ${fmt(a.low)}–${fmt(a.high)}</span>
        ${px}
        <span class="astat">${pill}</span>
        <button class="adel" data-id="${pfEscape(a.id)}" title="این آلارم را حذف کن؛ دیگر بررسی نمی‌شود.">حذف</button>
        ${reason}
      </div>`;
    }).join("");
    box.querySelectorAll(".adel").forEach(b=>{
      b.onclick = async ()=>{
        await fetch("/api/alarm?id="+encodeURIComponent(b.dataset.id), {method:"DELETE"});
        loadAlarms();
      };
    });
  }catch(e){}
}
loadAlarms();
setInterval(loadAlarms, 30000);

// ── پشتیبان‌گیریِ داده: برون‌بری/درون‌بریِ JSON (ژورنال + آلارم‌ها + تنظیماتِ ریسک) ──
// برون‌بری یک اسنپ‌شاتِ کامل می‌سازد؛ درون‌بری ادغامِ بی‌خطر است (تکراری‌ها
// نادیده می‌روند و هیچ ردیفی پاک نمی‌شود)، پس اجرای دوباره هم بی‌خطر است.
function pfBkMsg(t, bad){
  const el=document.getElementById("bkMsg");
  if(!el) return;
  el.textContent=t;
  el.className = bad ? "jmsg bad" : "jmsg good";
}
async function pfExportData(){
  pfBkMsg("در حالِ آماده‌سازیِ پشتیبان…", false);
  try{
    const r=await fetch("/api/export",{cache:"no-store"});
    const j=await r.json();
    if(!r.ok || !j || j.kind!=="pipfound-backup") throw new Error((j&&j.error)||("HTTP "+r.status));
    const blob=new Blob([JSON.stringify(j,null,2)],{type:"application/json"});
    const a=document.createElement("a");
    a.href=URL.createObjectURL(blob);
    a.download="pipfound-backup-"+new Date().toISOString().slice(0,16).replace(/[:T]/g,"-")+".json";
    a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href),4000);
    const c=j.counts||{};
    pfBkMsg("✅ برون‌بری شد — ژورنال: "+(c.journal||0)+" ردیف · آلارم: "+(c.alarms||0), false);
  }catch(e){ pfBkMsg("⚠ برون‌بری نشد: "+e, true); }
}
async function pfImportData(){
  const inp=document.getElementById("impFile");
  const f=inp && inp.files && inp.files[0];
  if(!f) return;
  pfBkMsg("در حالِ درون‌بریِ «"+f.name+"»…", false);
  try{
    const txt=await f.text();
    try{ JSON.parse(txt); }catch(e){ throw new Error("فایلِ JSON خوانده نشد"); }
    const r=await fetch("/api/import",{method:"POST",headers:{"Content-Type":"application/json"},body:txt});
    const j=await r.json();
    if(!r.ok || !j || j.ok===false) throw new Error((j&&(j.error||(j.errors||[]).join(" · ")))||("HTTP "+r.status));
    pfBkMsg("✅ درون‌بری شد — ژورنال: "+j.journal_added+" تازه ("+j.journal_skipped+" تکراری) · آلارم: "+j.alarms_added+" · تنظیمات: "+(j.settings_applied?"اعمال شد":"—"), false);
    inp.value="";
    loadAlarms(); loadRisk();
  }catch(e){ pfBkMsg("⚠ درون‌بری نشد: "+e, true); }
}
// ── کرکره‌های نمای اصلی: آلارم‌ها · تنظیماتِ بک‌تست · مدیریتِ ریسک · پشتیبانِ داده ──
// خواستهٔ کاربر: هیچ‌کدام از این بخش‌های «نگهداری» در نمای اصلی همیشه‌باز نباشد؛
// نوار کلیدپذیر است و بدنه فقط با کلیک باز می‌شود. وضعیتِ هر بخش هم به‌شکلِ خلاصه
// روی همان نوار می‌آید تا جمع‌بودن به‌معنای «بی‌خبری» نباشد.
// خواستهٔ دومِ کاربر: هر بخش «همان‌طور که کاربر گذاشته» بماند — یعنی باز/بسته‌بودن
// بینِ بازدیدها یاد می‌ماند. عمداً localStorage است (نه sessionStorage) چون این یاد
// باید از بارگذاریِ بعدی هم بماند. خواندن/نوشتنِ حافظه داخلِ try است: در حالتِ
// حریمِخصوصی localStorage می‌پرت‌د و خرابیِ حافظه هرگز نباید صفحه یا کلید را ببرد.
// برعکس: نبودِ یاد = پیش‌فرضِ تمیز (همه بسته)، پس تمیزبودنِ نمای اول برنمی‌گردد
// مگر خودِ کاربر یک بخش را باز بگذارد.
const PF_FOLD_KEY="pf-folds-v1";
function pfFoldsRead(){
  try{
    const m=JSON.parse(window.localStorage.getItem(PF_FOLD_KEY)||"null");
    return (m && typeof m==="object")?m:{};
  }catch(e){ return {}; }
}
function pfFoldsWrite(m){
  try{ window.localStorage.setItem(PF_FOLD_KEY, JSON.stringify(m)); }catch(e){}
}
function pfFold(boxId, toggleId, bodyId){
  const box=document.getElementById(boxId), tgl=document.getElementById(toggleId),
        body=document.getElementById(bodyId);
  if(!box||!tgl||!body) return false;
  // یادِ بازدیدِ قبل: فقط «بازِ صریح» برمی‌گردد؛ هر مقدارِ دیگر یعنی بسته.
  if(pfFoldsRead()[boxId]===true) box.classList.add("open");
  const paint=()=>{
    const open=box.classList.contains("open");
    tgl.setAttribute("aria-expanded", open?"true":"false");
    body.setAttribute("aria-hidden", open?"false":"true");
  };
  tgl.onclick=()=>{
    box.classList.toggle("open");
    const m=pfFoldsRead(); m[boxId]=box.classList.contains("open"); pfFoldsWrite(m);
    paint();
  };
  paint();
  return true;
}
pfFold("alarmsDock","alarmsToggle","alarmsBody");
pfFold("btPanel","btToggle","btBody");
pfFold("riskPanel","rkToggle","rkBody");
pfFold("bkDock","bkToggle","bkBody");
pfFold("gapDock","gapToggle","gapBody");

// ── پرسشِ «تأییدِ شکافِ ارزش منصفانه» ────────────────────────────────────
// کاربر آدرسِ ناحیهٔ گپ (کف/سقف) را در یک تایم‌فریم می‌دهد و اپ همان گپ را در
// دادهٔ زنده پیدا می‌کند و ۱۲ معیارِ تأیید را نمره می‌دهد، درجه (A+..D) می‌دهد و
// می‌گوید قابلِ اتکاست یا نه. خروجی یک «داوری» است، نه فهرستِ خام. حالتِ دوم
// (بدونِ آدرس) گپ‌های بازِ همان تایم‌فریم را از پرتأییدترین می‌چیند.
const gapGradeColor=g=>({"A+":"var(--grade-ap)","A":"var(--grade-a)",
  "B":"var(--grade-b)","C":"var(--grade-c)"}[g]||"var(--grade-no)");
const gapVal=v=>(v===null||v===undefined||v==="")?"—":v;
function gapField(id){const el=document.getElementById(id);return el?el.value:"";}
function gapChecksHtml(checks){
  return (checks||[]).map(c=>{
    const ok=c.status==="✓";
    return `<div class="gap-ck ${ok?"ok":"no"}"><span>${c.status}</span>`
      +`<span style="flex:1">${c.name}`
      +(c.detail?` — <span class="jmsg">${c.detail}</span>`:"")+`</span>`
      +`<span class="gstw">${gapVal(c.got)}/${gapVal(c.weight)}</span></div>`;
  }).join("");
}
function gapCardHtml(g){
  if(!g) return "";
  g=pfSafeText(g);
  if(g.ok===false) return `<div class="err">${g.error||"خطای نامشخص"}</div>`;
  const q=g.query||{}, sc=g.score||{}, lv=g.levels||{};
  const lvl=(g.found&&lv.entry_low!=null)
    ? `<div class="gap-lvl">`
      +`<span>ورود (لیمیت): <b>${lv.entry_low} – ${lv.entry_high}</b></span>`
      +`<span>ابطال: <b>${gapVal(lv.invalidate)}</b></span>`
      +`<span>استاپ: <b>${gapVal(lv.stop)}</b></span>`
      +`<span>هدف: <b>${gapVal(lv.target)}</b></span>`
      +`<span>R:R ≈ <b>${gapVal(lv.rr)}</b></span></div>`
      +(lv.note?`<div class="gap-near">${lv.note}</div>`:"")
    : "";
  const near=(!g.found&&(g.nearest||[]).length)
    ? `<div class="gap-near"><b>نزدیک‌ترین گپ‌های همین تایم‌فریم به آدرسِ تو:</b><br>`
      + g.nearest.map(n=>`${n.bottom} – ${n.top} (${n.type==="bullish"?"صعودی":"نزولی"} · ${n.state_fa||""})`).join("<br>")
      + `</div>`
    : "";
  const caps=(g.capped&&g.cap)?`<div class="badge g-amber">سقفِ اعمال‌شده: ${g.cap}</div>`:"";
  const born=(g.gap&&g.gap.born_ts)
    ? `<span>تولدِ گپ: <b>${new Date(g.gap.born_ts*1000).toISOString().slice(0,16).replace("T"," ")} UTC</b></span>`
    : "";
  return `<div class="card">
    <div class="rhead">
      <div class="sym">${g.symbol} · ${g.tf}${g.htf?` <span class="jmsg">(بایاسِ ${g.htf})</span>`:""}</div>
      <span class="price">قیمت: ${gapVal(g.price)}</span>
      <div class="spacer"></div>
      <div class="grade" style="background:${gapGradeColor(g.grade)}">${g.grade||"—"}</div>
    </div>
    <div class="metaline">
      <span>آدرسِ پرسش: <b>${q.bottom} → ${q.top}</b></span>
      <span>وضعیتِ گپ: <b>${g.state_fa||gapVal(g.state)}</b></span>
      <span>هم‌پوشانیِ آدرس با گپِ واقعی: <b>${Math.round((g.overlap_pct||0)*100)}٪</b></span>
      ${born}
    </div>
    <div class="scorebar"><div class="scorefill" style="width:${sc.percent||0}%;background:${gapGradeColor(g.grade)}"></div></div>
    <div class="scoretxt">امتیازِ تأیید: <b>${sc.percent}٪</b> (${gapVal(sc.got)} از ${gapVal(sc.max)})`
      +`${(g.capped&&g.score&&g.score.grade_raw&&g.score.grade_raw!==g.grade)?` · درجهٔ خام: ${g.score.grade_raw}`:""}</div>
    ${g.reliable?`<div class="badge g-green">✅ تأییدِ ساختاریِ کافی — اجازهٔ ورود نیازمندِ گیتِ خبر و دادهٔ تازه است</div>`
      :`<div class="badge g-amber">⚠️ تأییدِ ناکافی — به‌تنهایی برای ورود کافی نیست</div>`}
    ${g.verdict?`<div class="verdict">${g.verdict}</div>`:""}
    <div style="margin-top:12px">${gapChecksHtml(g.checks)}</div>
    ${lvl}
    ${(g.invalidations&&g.invalidations.length)?`<div class="gap-near"><b>ابطال‌ها:</b><br>${g.invalidations.map(x=>"• "+x).join("<br>")}</div>`:""}
    ${caps}
    ${near}
  </div>`;
}
function gapStateSet(t){
  const el=document.getElementById("gapState"); if(el) el.textContent=t;
}
// ── گپ‌بان: نظارتِ پس‌زمینه روی یک نماد+تایم‌فریم ─────────────────────────
// خواستهٔ کاربر: «بدونِ اینکه پرسشی بفرستم، وقتی روی نمادِ تحتِ نظارت گپِ تازه
// با نمرهٔ A+/A ساخته شد خبرم کن.» این دکمه نظارت را می‌سازد و کارِ پویش دستِ
// سرور است (کارگرِ گپ‌بان) — صفحه لازم نیست باز بماند.
async function pfGapWatch(){
  const msg=document.getElementById("gapMsg"), wb=document.getElementById("gapWatch"),
        symIn=document.getElementById("gapSym");
  const sym=(gapField("gapSym")||"").trim().toUpperCase();
  const tf=(gapField("gapTf")||"").trim();
  if(!sym){ if(symIn) symIn.focus(); if(msg) msg.textContent="اول نماد را بده."; return; }
  if(wb) wb.disabled=true;
  if(msg){ msg.textContent="در حالِ ثبتِ نظارتِ گپ…"; msg.className="jmsg"; }
  try{
    const r=await fetch("/api/alarm",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({symbol:sym, mode:"gap", tf:tf})});
    const j=await r.json();
    if(j.error){ if(msg){ msg.textContent="خطا: "+j.error; msg.className="jmsg bad"; } }
    else{
      if(msg){
        msg.textContent=`👁 ${sym} ${tf} زیرِ نظارتِ گپ رفت — دورِ اول بی‌صدا پایه‌گذاری می‌شود و از این به بعد هر گپِ تازه با نمرهٔ A+ یا A نوتیف می‌دهد. (در بخشِ «آلارم‌های فعال» می‌بینی‌اش.)`;
        msg.className="jmsg good";
      }
      loadAlarms();
    }
  }catch(err){ if(msg){ msg.textContent="ارتباط ناموفق: "+err; msg.className="jmsg bad"; } }
  finally{ if(wb) wb.disabled=false; }
}
async function pfGapAsk(listMode){
  const res=document.getElementById("gapRes"), msg=document.getElementById("gapMsg"),
        go=document.getElementById("gapGo"), ls=document.getElementById("gapList"),
        symIn=document.getElementById("gapSym");
  const sym=(gapField("gapSym")||"").trim().toUpperCase();
  const tf=(gapField("gapTf")||"").trim();
  const lo=(gapField("gapLo")||"").trim(), hi=(gapField("gapHi")||"").trim();
  if(!sym){ if(symIn) symIn.focus(); if(msg) msg.textContent="اول نماد را بده."; return; }
  if(!listMode&&(!lo||!hi)){
    if(msg) msg.textContent="کف و سقفِ ناحیه را بده، یا «گپ‌های همین تایم‌فریم» را بزن.";
    return;
  }
  if(go) go.disabled=true; if(ls) ls.disabled=true;
  if(msg) msg.textContent="در حالِ بررسی…";
  if(res) res.innerHTML='<div class="status">گپ را در دادهٔ زنده می‌جوییم و معیارها را نمره می‌دهیم… <span class="spin"></span></div>';
  try{
    const qs=new URLSearchParams({symbol:sym, tf:tf});
    if(!listMode){ qs.set("lo", lo); qs.set("hi", hi); }
    const r=await fetch(`/api/gap?${qs.toString()}`,{cache:"no-store"});
    const d=await r.json();
    if(msg) msg.textContent="";
    if(d.ok===false){
      gapStateSet(d.error||"پرسش انجام نشد");
      if(res) res.innerHTML=`<div class="err">${pfEscape(d.error||"پرسش انجام نشد")}</div>`;
      return;
    }
    if(d.mode==="list"){
      const gs=d.gaps||[];
      gapStateSet(gs.length?`${d.symbol} ${d.tf}: ${gs.length} گپِ باز`
                          :`${d.symbol} ${d.tf}: گپِ بازی نیست`);
      if(res) res.innerHTML = gs.length
        ? `<div class="gap-near">${pfEscape(d.summary||"")}</div>`+gs.map(gapCardHtml).join("")
        : `<div class="err">در ${pfEscape(d.tf)} گپِ بازی برای ${pfEscape(d.symbol)} پیدا نشد — این تایم‌فریم ایمبالانسِ بازِ کمی دارد.</div>`;
    }else{
      gapStateSet(d.found?`${d.symbol} ${d.tf}: ${d.grade||"—"} ${d.score&&d.score.percent!=null?d.score.percent+"%":""}`
                          :`${d.symbol} ${d.tf}: گپ پیدا نشد`);
      if(res) res.innerHTML=gapCardHtml(d);
    }
  }catch(err){
    gapStateSet("ارتباط با سرور قطع شد");
    if(res) res.innerHTML=`<div class="err">ارتباط با سرور ناموفق بود: ${pfEscape(err)}</div>`;
  }finally{ if(go) go.disabled=false; if(ls) ls.disabled=false; }
}
(function(){
  const go=document.getElementById("gapGo"), ls=document.getElementById("gapList"),
        wb=document.getElementById("gapWatch"), sym=document.getElementById("gapSym");
  if(go) go.onclick=()=>pfGapAsk(false);
  if(ls) ls.onclick=()=>pfGapAsk(true);
  if(wb) wb.onclick=pfGapWatch;
  // راحتیِ کاربر: اگر کادرِ نماد خالی بود، روی فوکوس نمادِ اصلیِ صفحه را پیش‌پر کن.
  if(sym) sym.addEventListener("focus",()=>{
    if(!sym.value.trim()){
      const main=document.getElementById("sym");
      if(main&&main.value) sym.value=main.value;
    }
  });
})();
const expBtn=document.getElementById("expBtn"), impBtn=document.getElementById("impBtn"), impFile=document.getElementById("impFile");
if(expBtn) expBtn.onclick=pfExportData;
if(impBtn&&impFile) impBtn.onclick=()=>impFile.click();
if(impFile) impFile.onchange=pfImportData;

// ── پشتیبانِ خودکار: زمان‌بندی + نگه‌داشتِ چند نسخهٔ اخیر ──
// برگرداندنِ هر نسخه از همان مسیرِ درون‌بری می‌رود؛ یعنی ادغامِ بی‌خطر:
// فقط چیزهای تازه اضافه می‌شوند و هیچ ردیفِ فعلی پاک نمی‌شود (تکرارپذیر).
function pfAbMsg(t, bad){
  const el=document.getElementById("abMsg");
  if(!el) return;
  el.textContent=t;
  el.className = bad ? "jmsg bad" : "jmsg good";
}
function pfAbBytes(n){
  n=Number(n)||0;
  if(n<1024) return n+" بایت";
  if(n<1048576) return (n/1024).toFixed(1)+" کیلوبایت";
  return (n/1048576).toFixed(2)+" مگابایت";
}
async function loadAutobackup(){
  const st=document.getElementById("abStat");
  try{
    const r=await fetch("/api/autobackup",{cache:"no-store"});
    const j=await r.json();
    if(!r.ok||!j||j.ok===false) throw new Error((j&&j.error)||("HTTP "+r.status));
    const cf=j.settings||{};
    const tg=document.getElementById("abToggle"), ev=document.getElementById("abEvery"), kp=document.getElementById("abKeep");
    if(tg) tg.checked=!!cf.enabled;
    if(ev&&document.activeElement!==ev) ev.value=cf.interval_h;
    if(kp&&document.activeElement!==kp) kp.value=cf.keep;
    if(st){
      const when = !cf.enabled ? "خاموش است"
        : (j.due_now ? "نوبتِ نسخهٔ تازه رسیده"
           : (j.next_in_h==null ? "—" : "نسخهٔ بعدی تا ~"+j.next_in_h+" ساعتِ دیگر"));
      st.textContent="📦 "+j.count+" نسخه ("+pfAbBytes(j.total_bytes)+") · نگه‌داشتِ "+cf.keep
        +" نسخه · هر "+cf.interval_h+" ساعت · "+when+" · پوشه: "+j.dir;
    }
    const bs=document.getElementById("bkState");
    if(bs) bs.textContent = cf.enabled
      ? "· پشتیبانِ خودکار روشن · هر "+cf.interval_h+" ساعت · "+j.count+" نسخه"
      : "· پشتیبانِ خودکار خاموش";
    const list=document.getElementById("abList");
    if(list){
      const rows=(j.backups||[]).map(b=>
        '<div class="abrow"><span class="abname">'+b.name+'</span>'
        +'<span class="abmeta">'+b.at+" · "+pfAbBytes(b.bytes)+"</span>"
        +'<button class="upbtn abrestore" data-name="'+b.name+'" title="این نسخه را برگردان. مثلِ درون‌بری است: فقط چیزهای تازه اضافه می‌شود و هیچ ردیفِ فعلی پاک نمی‌شود.">↩️ برگرداندن</button></div>'
      ).join("");
      list.innerHTML = rows || '<div class="aempty">هنوز نسخه‌ای ساخته نشده.</div>';
      list.querySelectorAll(".abrestore").forEach(b=>{ b.onclick=()=>pfAbRestore(b.dataset.name); });
    }
  }catch(e){
    if(st) st.textContent="⚠ وضعیتِ پشتیبانِ خودکار خوانده نشد: "+e;
    const bs=document.getElementById("bkState");
    if(bs) bs.textContent="· ⚠ خوانده نشد";
  }
}
async function pfAbSave(){
  const tg=document.getElementById("abToggle"), ev=document.getElementById("abEvery"), kp=document.getElementById("abKeep");
  pfAbMsg("در حالِ ذخیره…", false);
  try{
    const body={enabled:!!(tg&&tg.checked), interval_h:Number((ev&&ev.value)||24), keep:Number((kp&&kp.value)||7)};
    const r=await fetch("/api/autobackup",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
    const j=await r.json();
    if(!r.ok||j.ok===false) throw new Error((j&&(j.error||(j.errors||[]).join(" · ")))||("HTTP "+r.status));
    pfAbMsg("✅ ذخیره شد", false);
    loadAutobackup();
  }catch(e){ pfAbMsg("⚠ ذخیره نشد: "+e, true); }
}
async function pfAbNow(){
  pfAbMsg("در حالِ ساختِ نسخه…", false);
  try{
    const r=await fetch("/api/autobackup",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({run_now:true})});
    const j=await r.json();
    if(!r.ok||j.ok===false) throw new Error((j&&(j.error||(j.errors||[]).join(" · ")))||("HTTP "+r.status));
    const made=j.ran||{};
    pfAbMsg("✅ نسخه ساخته شد: "+made.name+" ("+pfAbBytes(made.bytes)+(made.deleted?(" · "+made.deleted+" نسخهٔ قدیمی هرس شد"):"")+")", false);
    loadAutobackup();
  }catch(e){ pfAbMsg("⚠ نسخه ساخته نشد: "+e, true); }
}
async function pfAbRestore(name){
  pfAbMsg("در حالِ برگرداندنِ «"+name+"»…", false);
  try{
    const r=await fetch("/api/autobackup?file="+encodeURIComponent(name),{cache:"no-store"});
    const doc=await r.json();
    if(!r.ok) throw new Error((doc&&doc.error)||("HTTP "+r.status));
    const ir=await fetch("/api/import",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(doc)});
    const ij=await ir.json();
    if(!ir.ok||ij.ok===false) throw new Error((ij&&(ij.error||(ij.errors||[]).join(" · ")))||("HTTP "+ir.status));
    pfAbMsg("✅ برگردانده شد — ژورنال: "+ij.journal_added+" تازه ("+ij.journal_skipped+" تکراری) · آلارم: "+ij.alarms_added, false);
    loadAlarms(); loadRisk(); loadAutobackup();
  }catch(e){ pfAbMsg("⚠ برگرداندن نشد: "+e, true); }
}
const abToggle=document.getElementById("abToggle"), abSave=document.getElementById("abSave"), abNow=document.getElementById("abNow");
if(abSave) abSave.onclick=pfAbSave;
if(abNow) abNow.onclick=pfAbNow;
if(abToggle) abToggle.onchange=pfAbSave;
loadAutobackup();
setInterval(loadAutobackup, 60000);

// ثبتِ service worker تا اپ مثلِ یک اپِ نصب‌پذیر بالا بیاید (فقط روی http/https)
  // ثبتِ سرویس‌ورکر + بنرِ «نسخهٔ تازه» در pfSwSetup() انجام می‌شود (بالاتر در همین اسکریپت).

// نشانگرِ بازنگریِ کد + وضعیتِ ری‌استارتِ خودکارِ «کهنه»
let revFirst=null, revRetry=null;
async function loadRev(){
  const el=document.getElementById("revChip"); if(!el) return;
  try{
    const r=await fetch("/api/revision",{cache:"no-store"});
    const j=await r.json();
    if(revRetry){ clearTimeout(revRetry); revRetry=null; }
    const ar=j.autorestart||{}, blocked=ar.blocked;
    const sha=(j.loaded&&j.loaded.sha)||"?";
    const up=Math.round(j.uptime_s||0);
    const upTxt=up<90 ? up+"s" : (up<5400 ? Math.round(up/60)+"m" : Math.round(up/3600)+"h");
    const extra=[];
    if(j.loaded&&j.loaded.dirty) extra.push("±dirty");
    if(j.sha_drift) extra.push("disk:"+((j.disk&&j.disk.sha)||"?"));
    if(revFirst===null) revFirst=sha;
    const pageOld=(revFirst!==sha);
    let cls="revchip", head="";
    if(pageOld){ cls+=" warn"; head="⟳ صفحه قدیمی است — رفرش کن · "; }
    else if(j.stale && blocked){ cls+=" bad"; head="⚠ کدِ تازه خراب است · "; }
    else if(j.stale && ar.enabled){ cls+=" warn"; head="♻ در حالِ ری‌استارت · "; }
    else if(j.stale){ cls+=" bad"; head="⚠ کهنه · "; }
    el.textContent=head+sha+" · "+upTxt+(extra.length ? " · "+extra.join(" ") : "");
    el.className=cls;
    const p=[];
    p.push(pageOld
      ? "این صفحه با بازنگریِ "+revFirst+" بار شده و سرور الان "+sha+" را سرو می‌کند — برای دیدنِ رابطِ تازه صفحه را رفرش کن."
      : "کدِ سروشده با دیسک یکی است.");
    p.push("ری‌استارتِ خودکارِ کهنه: "+(ar.enabled ? "روشن (هر "+(ar.interval_s||5)+" ثانیه بررسی می‌شود)" : "خاموش"));
    if(ar.last && ar.last.at) p.push("آخرین ری‌استارت: "+ar.last.at+" (از "+(ar.last.from||"?")+" به "+(ar.last.to||"?")+") · فایل‌ها: "+((ar.last.files||[]).join(", ")||"—"));
    if(blocked) p.push("⚠ کدِ تازه روی دیسک سالم نیست، پس ری‌استارت انجام نمی‌شود: "+blocked.detail);
    const chg=(j.changed_files||[]).map(c=>c.file).join(", ");
    if(j.stale && chg) p.push("فایل‌های تازه‌تر از استارتِ پروسه: "+chg);
    p.push("pid "+(j.pid||"")+" · استارتِ پروسه: "+(j.boot_local||""));
    el.title=p.join(" · ");
  }catch(e){
    // سرور ممکن است همین الان خودش را از نو اجرا کرده باشد → زودتر دوباره بپرس
    el.textContent="♻ در حالِ ری‌استارت…";
    el.className="revchip warn";
    el.title="ارتباط با سرور قطع بود (ری‌استارتِ خودکار؟): "+e;
    if(!revRetry) revRetry=setTimeout(loadRev, 3000);
  }
}
loadRev();
setInterval(loadRev, 30000);

// چیپِ «سنِ داده / باز-بستهٔ بازار» — مستقل از چیپِ کد و بدونِ هزینه‌ی شبکه‌ی سنگین:
// اندپوینت فقط وضعیتِ آخرین تحلیل را می‌خواند و سنِ داده را همین‌حالا بازمحاسبه می‌کند.
async function loadData(){
  const el=document.getElementById("dataChip"); if(!el) return;
  try{
    const r=await fetch("/api/data_status",{cache:"no-store"});
    const j=await r.json();
    const f=j.fresh||{}, a=j.analyzed||{};
    window._lastSeen=(a&&a.symbol)?a:null;   // حافظهٔ آخرین تحلیل (برای دکمه‌ی بروزرسانی)
    const st=f.state||a.state;
    const icon = st==="open"?"🟢" : st==="closed"?"🔴" : st?"🟡":"⚪";
    const label = st==="open"?"داده زنده" : st==="closed"?"بازار بسته" : st==="thin"?"سشنِ نازک" : st==="delayed"?"داده عقب" : "داده؟";
    const shortAge = f.age_human && st==="open" ? " · "+f.age_human : "";
    el.textContent = icon+" "+label+shortAge;
    el.className = "revchip"+(st==="closed"?" bad" : (st&&st!=="open"?" warn" : ""));
    const p=[];
    if(!st) p.push("هنوز هیچ تحلیلی ثبت نشده — بعد از اولین تحلیل، سنِ داده همین‌جا می‌آید.");
    else p.push((f.reason||a.reason||"")+(!f.reason&&a.reason?" (واحد در زمانِ تحلیل)":""));
    if(a.symbol) p.push("آخرین تحلیل: "+a.symbol+(a.tf?" · "+a.tf:"")+(a.style?" · سبکِ "+a.style:"")+(a.at?" · "+a.at:""));
    if(f.last_bar_ts) p.push("آخرین کندلِ بسته: "+(f.last_bar_utc||"?")+" UTC · سنِ داده: "+(f.age_human||"—"));
    p.push("ساعتِ نیویورک: "+(f.et_now||j.et_now||"—"));
    if(j.killzone) p.push("کیل‌زون: "+j.killzone);
    if(st && st!=="open") p.push("⚠ در این حالت پلن «الان قابلِ اجرا» نیست — فقط آماده‌سازیِ سناریو.");
    el.title=p.join(" · ");
  }catch(e){
    el.textContent="⚪ داده؟";
    el.className="revchip";
    el.title="وضعیتِ داده در دسترس نیست: "+e;
  }
}
loadData();
setInterval(loadData, 30000);

// ── پنلِ ریسک: سرمایه/درصد/سقف‌ها + وضعیتِ امروز (از ژورنال) ──────────
// عناصر با `getElementById` صریح گرفته می‌شوند (نه هِلپِرِ غیرمستقیم) تا نگهبانِ
// سلامت هم بتواند سیم‌کشی‌شان را ببیند و اگر روزی قطع شد، کامیت/CI رد شود.
const rkBalanceEl = document.getElementById("rkBalance");
const rkRiskEl    = document.getElementById("rkRisk");
const rkDailyEl   = document.getElementById("rkDaily");
const rkOpenEl    = document.getElementById("rkOpen");
const rkStatEl    = document.getElementById("rkStat");
const rkSaveEl    = document.getElementById("rkSave");
const rkMsgEl     = document.getElementById("rkMsg");
// مقدار را فقط وقتی می‌گذاریم که کاربر در حالِ تایپ در همان کادر نباشد
function _rkSet(el, v){ if(!el) return; if(document.activeElement===el) return; el.value=(v==null?"":v); }
function rkSetState(t){
  const el=document.getElementById("rkState"); if(el) el.textContent=t;
}
function rkRenderStat(j){
  const el=rkStatEl; if(!el) return;
  const s=(j&&j.settings)||{}, d=(j&&j.daily)||{};
  const ccy=s.account_ccy||"USD";
  const bal=Number(s.balance||0), rp=Number(s.risk_pct||0), rpct=Number(d.realized_pct||0);
  const perTrade=(bal>0&&rp>0)?(bal*rp/100):0;
  const cls = d.breached ? "bad" : (rpct<0 ? "warn" : "good");
  const parts=[];
  parts.push("سرمایه: <b>"+(s.balance!=null?Number(s.balance).toLocaleString():"—")+" "+ccy+"</b>");
  parts.push("ریسکِ هر معامله: <b>"+(s.risk_pct!=null?s.risk_pct:"—")+"٪</b>"+(perTrade?" (= <b>"+perTrade.toFixed(2)+" "+ccy+"</b>)":""));
  parts.push("امروز: <b class=\""+cls+"\">"+(rpct>0?"+":"")+rpct+"٪</b> ("+Number(d.realized_r||0)+"R · "+(d.closed_today||0)+" معاملهٔ بسته)");
  if(d.remaining_pct!=null) parts.push("باقی‌مانده تا سقفِ "+d.limit_pct+"٪: <b>"+d.remaining_pct+"٪</b>"+(d.remaining_amount!=null?" ("+d.remaining_amount+" "+ccy+")":""));
  parts.push("ریسکِ باز: <b class=\""+(d.open_breached?"bad":"")+"\">"+Number(d.open_risk_pct||0)+"٪</b> از سقفِ "+d.open_risk_limit_pct+"٪ ("+(d.open_count||0)+" پوزیشن)");
  if(d.breached) parts.push("<span class=\"bad\">⛔ سقفِ ضررِ روزانه پر شده — امروز ورودِ جدید مجاز نیست.</span>");
  else if(d.open_breached) parts.push("<span class=\"bad\">⛔ سقفِ ریسکِ باز پر شده — اول یک پوزیشنِ باز را ببند.</span>");
  el.innerHTML = parts.join(" · ");
  rkSetState("· امروز "+(rpct>0?"+":"")+rpct+"٪ · ریسکِ باز "+Number(d.open_risk_pct||0)+"٪");
}
async function loadRisk(){
  try{
    const r = await fetch("/api/risk",{cache:"no-store"});
    const j = await r.json();
    if(!j || j.ok===false){
      if(rkStatEl) rkStatEl.textContent = "ماژولِ ریسک در دسترس نیست: "+((j&&j.error)||"؟");
      rkSetState("· در دسترس نیست");
      return;
    }
    const s=j.settings||{};
    _rkSet(rkBalanceEl, s.balance);
    _rkSet(rkRiskEl,    s.risk_pct);
    _rkSet(rkDailyEl,   s.daily_loss_limit_pct);
    _rkSet(rkOpenEl,    s.max_open_risk_pct);
    rkRenderStat(j);
  }catch(e){
    if(rkStatEl) rkStatEl.textContent = "وضعیتِ ریسک در دسترس نیست: "+e;
    rkSetState("· در دسترس نیست");
  }
}
async function saveRisk(){
  const btn=rkSaveEl, msg=rkMsgEl;
  const num = (el) => { const v=((el||{}).value||"").trim(); return v===""?null:Number(v); };
  btn.disabled=true; msg.textContent="در حالِ ذخیره…"; msg.className="jmsg";
  try{
    const r = await fetch("/api/risk",{
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({balance:num(rkBalanceEl), risk_pct:num(rkRiskEl),
                            daily_loss_limit_pct:num(rkDailyEl), max_open_risk_pct:num(rkOpenEl)})
    });
    const j = await r.json();
    if(j.error){ msg.textContent="خطا: "+j.error; msg.className="jmsg bad"; return; }
    msg.textContent="✅ ذخیره شد"; msg.className="jmsg good";
    rkRenderStat(j);
    // اگر تحلیلی روی صفحه است، سایزِ پوزیشن را فوراً با تنظیماتِ تازه دوباره بگیر
    const l = window._last;
    if(l && l.symbol){
      const rr = await fetch("/api/analyze?symbol="+encodeURIComponent(l.symbol)+"&style="+(l.style_key||"day"));
      const nd = await rr.json();
      if(!nd.error) render(nd);
    }
  }catch(e){
    msg.textContent="ارتباط ناموفق: "+e; msg.className="jmsg bad";
  }finally{
    btn.disabled=false;
    setTimeout(()=>{ if(msg.textContent==="✅ ذخیره شد") msg.textContent=""; }, 4000);
  }
}
if(rkSaveEl) rkSaveEl.onclick = saveRisk;
[rkBalanceEl, rkRiskEl, rkDailyEl, rkOpenEl].forEach(el=>{
  if(el) el.addEventListener("keydown", e=>{ if(e.key==="Enter") saveRisk(); });
});
loadRisk();

// علامتِ پایانِ بوت — اگر این خط اجرا نشود، هشدارِ قرمزِ نگهبانِ بوت بالای صفحه می‌آید
window.__pipfoundBooted = true;
</script>
<script>window.__PF_I18N_EN__ = __I18N_EN__;</script>
<script>
/* i18n: English on demand; Persian stays the default. */
(function(){
  var KEY = "pf_lang";
  var EN = (window.__PF_I18N_EN__ && typeof window.__PF_I18N_EN__ === "object") ? window.__PF_I18N_EN__ : {};
  var FA = /[\u0600-\u06FF]/;
  var FA_LETTER = /[\u0621-\u064A\u066E-\u06D5\u06FA-\u06FF]/;
  var FA_MAP = {"۰":"0","۱":"1","۲":"2","۳":"3","۴":"4","۵":"5","۶":"6","۷":"7","۸":"8","۹":"9","٠":"0","١":"1","٢":"2","٣":"3","٤":"4","٥":"5","٦":"6","٧":"7","٨":"8","٩":"9","٪":"%","،":",","؛":";","؟":"?"};
  var PH = /(\$\{[^{}]*\}|\{[^{}]*\}|%\([^)]*\)[sdrf]|%[-+0-9.#]*[sdrfdx])/;
  var ATTRS = ["title", "placeholder", "aria-label", "alt"];
  var SKIP = {SCRIPT:1, STYLE:1, NOSCRIPT:1, TEXTAREA:1, CODE:1};
  var exact = Object.create(null);
  var pats = [];
  var subs = [];
  var store = (typeof WeakMap === "function") ? new WeakMap() : null;
  var obs = null;
  var lang = "fa";
  function norm(s){ return String(s).replace(/\s+/g, " ").trim(); }
  function escRe(s){ return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }
  function compile(fa, out){
    var parts = fa.split(PH);
    if (parts.length < 3) return null;
    var src = "", toks = [], seen = {}, i;
    for (i = 0; i < parts.length; i++){
      if (i % 2 === 0){ src += escRe(parts[i]); }
      else { toks.push(parts[i]); src += "(.*?)"; }
    }
    for (i = 0; i < toks.length; i++){ if (seen[toks[i]] == null) seen[toks[i]] = i + 1; }
    var rep = out;
    for (i = 0; i < toks.length; i++){
      var t = toks[i], n = seen[t];
      if (t) rep = rep.split(t).join("{{" + n + "}}");
    }
    var rx, rxu;
    try { rx = new RegExp("^" + src + "$"); rxu = new RegExp(src); } catch(e){ return null; }
    return { rx: rx, rxu: rxu, rep: rep };
  }
  (function build(){
    var keys = Object.keys(EN).sort(function(a, b){ return b.length - a.length; });
    for (var i = 0; i < keys.length; i++){
      var k = keys[i], v = EN[k];
      if (!k || !v) continue;
      var nk = norm(k);
      if (PH.test(nk)){
        var p = compile(nk, v);
        if (p) pats.push(p);
      } else if (exact[nk] == null){
        exact[nk] = v;
      }
    }
    var ek = Object.keys(exact).sort(function(a, b){ return b.length - a.length; });
    for (var j = 0; j < ek.length; j++){
      if (ek[j].length >= 2) subs.push([ek[j], exact[ek[j]]]);
    }
  })();
  function applyPat(p, m){
    return p.rep.replace(/\{\{(\d+)\}\}/g, function(_, d){
      var v = m[+d];
      return v == null ? "" : v;
    });
  }
  function fixPunct(s){
    return s.replace(/[٠-٩۰-۹٪،؛؟]/g, function(ch){ return FA_MAP[ch] || ch; });
  }
  function trOne(s){
    if (!s || !FA.test(s)) return null;
    var n = norm(s);
    var hit = exact[n];
    if (hit != null) return fixPunct(hit);
    var i, m, out = n;
    // ۱) first try pure phrase replacement (safe, no wildcards)
    for (i = 0; i < subs.length; i++){
      if (subs[i][0].length >= 2 && out.indexOf(subs[i][0]) >= 0){
        out = out.split(subs[i][0]).join(subs[i][1]);
      }
    }
    out = fixPunct(out);
    if (out !== n && !FA_LETTER.test(out)) return out;
    // ۲) then wildcard templates (full or partial), then phrases again
    out = n;
    for (i = 0; i < pats.length; i++){
      m = out.match(pats[i].rx);
      if (m){ out = applyPat(pats[i], m); break; }
    }
    for (var round = 0; round < 12; round++){
      var progressed = false;
      for (i = 0; i < pats.length; i++){
        m = out.match(pats[i].rxu);
        if (m && m[0]){
          var rep = applyPat(pats[i], m);
          if (rep !== m[0]){
            out = out.slice(0, m.index) + rep + out.slice(m.index + m[0].length);
            progressed = true;
            break;
          }
        }
      }
      if (!progressed){
        for (var j = 0; j < subs.length; j++){
          if (subs[j][0].length >= 2 && out.indexOf(subs[j][0]) >= 0){
            out = out.split(subs[j][0]).join(subs[j][1]);
            progressed = true;
          }
        }
      }
      if (!progressed) break;
    }
    out = fixPunct(out);
    if (out !== s && !FA_LETTER.test(out)) return out;
    return null;
  }
  function skipParent(node){
    var p = node && node.parentNode;
    return !!(p && p.nodeType === 1 && (SKIP[p.nodeName] || p.id === "langBtn"));
  }
  function trTextNode(node){
    try{
      if (!node || node.nodeType !== 3) return;
      if (skipParent(node)) return;
      var cur = node.nodeValue;
      var rec = store ? store.get(node) : null;
      if (rec && cur === rec.en) return;
      var t = trOne(cur);
      if (t == null){
        var mm = /^([\s\S]*?)([\u0600-\u06FF][\s\S]*)$/.exec(cur);
        if (mm && mm[1]){
          var t2 = trOne(mm[2]);
          if (t2 != null) t = mm[1] + t2;
        }
      }
      if (t == null) return;
      var lead = cur.match(/^\s*/)[0], trail = cur.match(/\s*$/)[0];
      var enVal = lead + t + trail;
      if (store) store.set(node, {fa: cur, en: enVal});
      node.nodeValue = enVal;
    }catch(e){}
  }
  function trAttr(el, name){
    try{
      if (!el || el.nodeType !== 1 || !el.getAttribute) return;
      var cur = el.getAttribute(name);
      if (cur == null || !FA.test(cur)) return;
      var prevEn = el.getAttribute("data-i18n-en-" + name);
      if (prevEn != null && cur === prevEn) return;
      var t = trOne(cur);
      if (t == null) return;
      el.setAttribute("data-i18n-fa-" + name, cur);
      el.setAttribute("data-i18n-en-" + name, t);
      el.setAttribute(name, t);
    }catch(e){}
  }
  function trTree(root){
    try{
      if (!root) return;
      if (root.nodeType === 3){ trTextNode(root); return; }
      if (root.nodeType !== 1 && root.nodeType !== 9 && root.nodeType !== 11) return;
      if (root.nodeType === 1){
        if (SKIP[root.nodeName]) return;
        for (var a = 0; a < ATTRS.length; a++) trAttr(root, ATTRS[a]);
      }
      var w = document.createTreeWalker(root, 5, null, false), n;
      while ((n = w.nextNode())){
        if (n.nodeType === 3){ trTextNode(n); }
        else if (n.nodeType === 1){
          if (SKIP[n.nodeName]) continue;
          for (var b = 0; b < ATTRS.length; b++) trAttr(n, ATTRS[b]);
        }
      }
    }catch(e){}
  }
  function startObs(){
    if (obs || typeof MutationObserver !== "function") return;
    obs = new MutationObserver(function(muts){
      if (lang !== "en") return;
      for (var i = 0; i < muts.length; i++){
        var m = muts[i];
        if (m.type === "childList"){
          for (var j = 0; j < m.addedNodes.length; j++) trTree(m.addedNodes[j]);
        } else if (m.type === "characterData"){
          trTextNode(m.target);
        } else if (m.type === "attributes"){
          trAttr(m.target, m.attributeName);
        }
      }
    });
    obs.observe(document.documentElement, {subtree:true, childList:true, characterData:true, attributes:true, attributeFilter:ATTRS});
  }
  function restoreFa(){
    try{
      var i, a, el;
      var sel = [];
      for (i = 0; i < ATTRS.length; i++) sel.push("[data-i18n-fa-" + ATTRS[i] + "]");
      var els = document.querySelectorAll(sel.join(","));
      for (i = 0; i < els.length; i++){
        el = els[i];
        for (a = 0; a < ATTRS.length; a++){
          var orig = el.getAttribute("data-i18n-fa-" + ATTRS[a]);
          if (orig != null) el.setAttribute(ATTRS[a], orig);
          el.removeAttribute("data-i18n-fa-" + ATTRS[a]);
          el.removeAttribute("data-i18n-en-" + ATTRS[a]);
        }
      }
      if (document.body){
        var w = document.createTreeWalker(document.body, 4, null, false), n;
        while ((n = w.nextNode())){
          var rec = store ? store.get(n) : null;
          if (rec && n.nodeValue === rec.en) n.nodeValue = rec.fa;
        }
      }
    }catch(e){}
  }
  function updateBtn(){
    var b = document.getElementById("langBtn");
    if (!b) return;
    b.textContent = lang === "en" ? "فارسی" : "EN";
    var tt = lang === "en" ? "Switch to Persian" : "Switch to English / تغییر زبان";
    b.setAttribute("title", tt);
    b.setAttribute("aria-label", tt);
  }
  var FA_TITLE = document.title || "";
  function applyLang(v){
    lang = (v === "en") ? "en" : "fa";
    var de = document.documentElement;
    if (lang === "en"){
      de.setAttribute("lang", "en");
      de.setAttribute("dir", "ltr");
      try{ document.title = trOne(FA_TITLE); }catch(e){}
      trTree(document.body);
      startObs();
    } else {
      if (obs){ obs.disconnect(); obs = null; }
      de.setAttribute("lang", "fa");
      de.setAttribute("dir", "rtl");
      try{ document.title = FA_TITLE; }catch(e){}
      restoreFa();
    }
    updateBtn();
  }
  function saveLang(v){
    try { window.localStorage.setItem(KEY, v); } catch(e){}
  }
  var lb = document.getElementById("langBtn");
  if (lb && !lb.getAttribute("data-i18n-ready")){
    lb.setAttribute("data-i18n-ready", "1");
    lb.addEventListener("click", function(){
      applyLang(lang === "en" ? "fa" : "en");
      saveLang(lang);
    });
  }
  var qm = /[?&]lang=(en|fa)/.exec(window.location.search);
  var saved = null;
  try { saved = window.localStorage.getItem(KEY); } catch(e){}
  var want = qm ? qm[1] : (saved === "en" ? "en" : "fa");
  if (want === "en"){
    if (qm) saveLang("en");
    applyLang("en");
  } else updateBtn();
})();
</script>
</body>
</html>
"""


# ═══════════════════════════════════════════════════════════════════
#  صفحه‌ی جداگانه‌ی فاندمنتال — تقویمِ اقتصادی + تحلیلِ اثرِ خبرها
# ═══════════════════════════════════════════════════════════════════
FUND_PAGE = r"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>pipfound — فاندمنتال (اخبارِ اقتصادی)</title>
<style>
:root{
  --bg:#0b0f17; --panel:#141a26; --panel2:#1b2333; --line:#28324a;
  --txt:#e8eefc; --muted:#8a97b3; --accent:#0ea5e9; --accent2:#6366f1;
  --good:#22c55e; --bad:#ef4444; --warn:#f59e0b;
}
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(1200px 600px at 80% -10%,#16223b 0%,var(--bg) 55%);
  color:var(--txt);font-family:-apple-system,BlinkMacSystemFont,"Vazirmatn","Segoe UI",Tahoma,sans-serif;
  min-height:100vh;padding:28px 16px}
.wrap{max-width:960px;margin:0 auto}
h1{font-size:22px;margin:0 0 4px;font-weight:800;
  background:linear-gradient(135deg,var(--accent),var(--accent2));-webkit-background-clip:text;background-clip:text;color:transparent}
.sub{color:var(--muted);font-size:13px;margin:0 0 18px}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:16px}
.toolbar .seg{display:flex;gap:4px;background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:4px}
.toolbar .seg button{background:transparent;border:0;color:var(--muted);padding:9px 14px;border-radius:9px;
  cursor:pointer;font-size:13px;font-weight:700;font-family:inherit;transition:.15s}
.toolbar .seg button.active{background:linear-gradient(135deg,var(--accent),var(--accent2));color:#04121f}
.toolbar .refresh{margin-inline-start:auto;background:var(--panel2);border:1px solid var(--line);color:var(--txt);
  border-radius:10px;padding:9px 16px;font-size:13px;font-weight:700;cursor:pointer;font-family:inherit}
.toolbar .refresh:hover{border-color:var(--accent)}
.gen{color:var(--muted);font-size:12px;margin-bottom:14px}
.note{background:rgba(245,158,11,.08);border:1px solid rgba(245,158,11,.3);border-radius:12px;
  padding:12px 16px;font-size:13px;line-height:1.8;color:#f6d99a;margin-bottom:18px}
.next{background:linear-gradient(135deg,rgba(14,165,233,.12),rgba(99,102,241,.10));
  border:1px solid rgba(14,165,233,.4);border-radius:14px;padding:16px;margin-bottom:20px}
.next .lbl{font-size:12px;color:var(--muted);margin-bottom:4px}
.next .ttl{font-size:17px;font-weight:800}
.next .cd{font-variant-numeric:tabular-nums;color:var(--accent);font-weight:800}
.ev{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:0;margin-bottom:14px;overflow:hidden}
.ev-head{display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:16px 18px;cursor:pointer}
.ev-head:hover{background:var(--panel2)}
.ev-icon{font-size:22px}
.ev-main{flex:1;min-width:200px}
.ev-title{font-size:15.5px;font-weight:800;line-height:1.4}
.ev-title .en{color:var(--muted);font-size:12.5px;font-weight:600}
.ev-meta{color:var(--muted);font-size:12.5px;margin-top:4px;line-height:1.7}
.imp{font-size:11px;padding:4px 10px;border-radius:8px;font-weight:800;white-space:nowrap}
.imp.High{background:rgba(239,68,68,.14);color:#fca5a5;border:1px solid rgba(239,68,68,.4)}
.imp.Medium{background:rgba(245,158,11,.13);color:#fcd34d;border:1px solid rgba(245,158,11,.35)}
.ccy{font-size:12px;padding:4px 10px;border-radius:8px;background:var(--panel2);border:1px solid var(--line);
  font-weight:800;white-space:nowrap}
.cd-badge{font-size:12px;padding:4px 10px;border-radius:8px;background:rgba(14,165,233,.12);
  color:#7dd3fc;border:1px solid rgba(14,165,233,.35);font-weight:800;white-space:nowrap}
.chev{color:var(--muted);font-size:13px;transition:.2s}
.ev.open .chev{transform:rotate(180deg)}
.ev-body{display:none;padding:0 18px 18px;border-top:1px solid var(--line)}
.ev.open .ev-body{display:block}
.times{display:flex;gap:20px;flex-wrap:wrap;font-size:13px;margin:14px 0;color:#cdd8ef}
.times b{color:var(--txt)}
.fc{display:flex;gap:20px;flex-wrap:wrap;font-size:13px;margin-bottom:14px}
.fc .box{background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:8px 14px}
.fc .box .k{color:var(--muted);font-size:11px}
.fc .box .v{font-weight:800;font-variant-numeric:tabular-nums}
.why{background:rgba(99,102,241,.08);border-right:3px solid var(--accent2);border-radius:8px;
  padding:10px 14px;font-size:13px;line-height:1.85;color:#dbe0ff;margin-bottom:14px}
.scen{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media(max-width:640px){.scen{grid-template-columns:1fr}}
.scard{border-radius:12px;padding:14px}
.scard.beat{background:rgba(34,197,94,.07);border:1px solid rgba(34,197,94,.3)}
.scard.miss{background:rgba(239,68,68,.06);border:1px solid rgba(239,68,68,.28)}
.scard .sh{font-size:13px;font-weight:800;margin-bottom:6px}
.scard.beat .sh{color:#86efac}
.scard.miss .sh{color:#fca5a5}
.scard.res{background:rgba(148,163,184,.07);border:1px solid rgba(148,163,184,.28)}
.scard.res .sh{color:#cbd5e1}
.res-num{font-size:13.5px;font-weight:800;display:flex;gap:8px;flex-wrap:wrap;align-items:baseline}
.res-num b{font-variant-numeric:tabular-nums;font-size:17px}
.res-imp{margin-top:10px;font-size:12.5px;line-height:1.75;color:#dbe0ff;
  background:rgba(99,102,241,.08);border:1px solid rgba(99,102,241,.25);border-radius:8px;padding:9px 12px}
.res-wait{font-size:13px;color:var(--muted);line-height:1.8}
.cd-badge.past{background:rgba(34,197,94,.12);color:#86efac;border-color:rgba(34,197,94,.35)}
.scard .cd-dir{font-size:13px;font-weight:800;margin-bottom:10px;color:var(--txt)}
.pairtbl{width:100%;border-collapse:collapse;font-size:13px}
.pairtbl td{padding:5px 4px;border-bottom:1px dashed var(--line)}
.pairtbl td:first-child{font-weight:700;font-variant-numeric:tabular-nums}
.pairtbl td:last-child{text-align:left;font-weight:800}
.dir-up{color:var(--good)}
.dir-dn{color:var(--bad)}
.dir-neu{color:var(--muted)}
.gold{margin-top:10px;font-size:12.5px;line-height:1.75;color:#e9d9a6;
  background:rgba(245,158,11,.08);border:1px solid rgba(245,158,11,.25);border-radius:8px;padding:9px 12px}
.gold .g-dir{font-weight:800}
.empty{text-align:center;color:var(--muted);padding:40px;font-size:14px}
.err{background:rgba(239,68,68,.1);border:1px solid rgba(239,68,68,.35);color:#fca5a5;
  border-radius:12px;padding:16px;font-size:14px}
.back{display:inline-block;margin-bottom:16px;color:var(--accent);text-decoration:none;font-size:13px;font-weight:700}
.back:hover{text-decoration:underline}
/* i18n: LTR layout tweaks when English is active */
#langBtn{cursor:pointer;font-family:inherit}
html[dir="ltr"] .chiprow{margin-left:0;margin-right:auto;justify-content:flex-start}
html[dir="ltr"] .fold-toggle,html[dir="ltr"] .acc-head,html[dir="ltr"] th,html[dir="ltr"] td{text-align:left}
html[dir="ltr"] .fold-toggle .arr,html[dir="ltr"] .acc-head .arr,html[dir="ltr"] .alarm-item .astat{margin-right:0;margin-left:auto}
html[dir="ltr"] .fold-st{margin-right:0;margin-left:8px}
html[dir="ltr"] .verdict,html[dir="ltr"] .acc-why{border-right:0;border-left:3px solid var(--accent)}
html[dir="ltr"] .sbwin .sb-steps li{padding-right:0;padding-left:20px}
html[dir="ltr"] .sbwin .sb-steps li::before{right:auto;left:0}
html[dir="ltr"] .datanote,html[dir="ltr"] .riskwarn{direction:ltr}
html[dir="ltr"] .inp{direction:ltr;text-align:left}
html[dir="ltr"] .back{display:inline-block}
</style>
</head>
<body>
<div class="wrap">
  <a class="back" href="/">← بازگشت به تحلیلگر</a>
  <h1>📰 فاندمنتال — اخبارِ اقتصادی</h1>
  <p class="sub">اخبارِ پرتأثیرِ پیشِ‌رو (GDP، تورم، اشتغال، نرخِ بهره) با ساعتِ دقیقِ اعلام و تحلیلِ اثر روی جفت‌ارزهای مهم و طلا/نقره.</p>

  <div class="toolbar">
    <div class="seg" id="impSeg">
      <button data-imp="high" class="active">فقط پرتأثیر (High)</button>
      <button data-imp="all">همه (High + Medium)</button>
    </div>
    <div class="seg" id="horSeg">
      <button data-h="48">۴۸ ساعت</button>
      <button data-h="120" class="active">۵ روز</button>
      <button data-h="180">هفتگی</button>
    </div>
    <div class="seg" id="pastSeg" title="چند ساعت از خبرهای اعلام‌شده در فید بماند">
      <button data-p="6" class="active">گذشته: ۶ ساعت</button>
      <button data-p="12">۱۲ ساعت</button>
      <button data-p="24">۲۴ ساعت</button>
    </div>
    <button class="refresh" id="refresh">↻ به‌روزرسانی</button>
    <button class="refresh" id="langBtn" type="button" title="Switch language / تغییر زبان">EN</button>
  </div>

  <div class="gen" id="gen"></div>
  <div class="note" id="note"></div>
  <div id="nextWrap"></div>
  <div id="list"><div class="empty">در حالِ بارگذاریِ تقویم…</div></div>
</div>

<script>
let impMode="high", horHours=120, DATA=null;
// `pastHours` پنجرهٔ گذشتهٔ فید (۶/۱۲/۲۴ ساعت) است و به سرور می‌رود.
// `T0` لحظهٔ خواندنِ فید و `openKeys` کارت‌های بازِ کاربر را نگه می‌دارد تا
// بازخوانیِ ۶۰ثانیه‌ای فهرست، کارتِ باز را نبندد و صفحه «رفرش» به‌نظر نرسد.
let pastHours=6, T0=Date.now(), openKeys=new Set();
const $=s=>document.querySelector(s);
const evKey=e=>`${e.iso}|${e.title}`;

function pfEscape(value){
  return String(value == null ? "" : value).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

function pfSafeText(value){
  if(typeof value === "string") return pfEscape(value);
  if(Array.isArray(value)) return value.map(pfSafeText);
  if(value && typeof value === "object") return Object.fromEntries(Object.entries(value).map(([key,v])=>[key,pfSafeText(v)]));
  return value;
}

function dirClass(d){ if(d.includes("صعود"))return "dir-up"; if(d.includes("نزول"))return "dir-dn"; return "dir-neu"; }

function pairRows(pairs){
  return pairs.map(p=>`<tr><td>${p[0]}</td><td class="${dirClass(p[1])}">${p[1]}</td></tr>`).join("");
}

function scenCard(cls, s){
  s=pfSafeText(s);
  const g=s.gold||["طلا و نقره", "نامعلوم", "دادهٔ کافی برای تفسیرِ جهت نداریم"];
  return `<div class="scard ${cls}">
    <div class="sh">${s.label}</div>
    <div class="cd-dir">${s.ccy_dir}</div>
    <table class="pairtbl"><tbody>${pairRows(s.pairs)}</tbody></table>
    <div class="gold">🥇 <span class="g-dir ${dirClass(g[1])}">${g[0]}: ${g[1]}</span><br>${g[2]}</div>
  </div>`;
}

function resCard(e, v){
  v=pfSafeText(v);
  if(!v.found){
    const txt = (DATA && DATA.source_ok === false)
      ? "◇ منبعِ نتیجه پاسخ نداد — نتیجه و تأثیری برای گفتن نیست"
      : "⏳ تازه اعلام شد — عددِ اعلام‌شده هنوز از منبع نرسیده";
    return `<div class="scard res"><div class="sh">نتیجه</div><div class="res-wait">${txt}</div></div>`;
  }
  const arr = v.outcome==="صعودی"?"▲":(v.outcome==="نزولی"?"▼":"◆");
  const dd = v.outcome==="صعودی"?"صعودی":(v.outcome==="نزولی"?"نزولی":"خنثی");
  const ff = v.beat?` · ${v.beat}`:"";
  const dd2 = v.dir?` · ${pfEscape(e.country_fa||"")} ${v.dir}`:"";
  const ef = v.effect||{};
  const arw = x=>String(x||"").replace("صعود","").replace("نزول","").trim();
  const pr = (ef.pairs||[]).map(x=>`${x[0]} ${arw(x[1])}`).join(" · ");
  const gd = ef.gold?`${ef.gold[0]} ${arw(ef.gold[1])}`:"";
  const imp = [pr, gd].filter(Boolean).join(" · ");
  return `<div class="scard res">
    <div class="sh">نتیجهٔ اعلام‌شده</div>
    <div class="res-num"><span>${arr}</span><span>نتیجه: <b>${v.actual}</b></span><span>${dd}${ff}${dd2}</span></div>
    ${imp?`<div class="res-imp">تأثیرِ همین نتیجه: ${imp}</div>`:""}
  </div>`;
}

function evCard(e,idx){
  const a=e.analysis||{};
  const v=e.verdict||{};
  const past=!!e.passed;
  const fcBox = e.forecast?`<div class="box"><div class="k">پیش‌بینی</div><div class="v">${pfEscape(e.forecast)}</div></div>`:"";
  const prBox = e.previous?`<div class="box"><div class="k">قبلی</div><div class="v">${pfEscape(e.previous)}</div></div>`:"";
  const enTtl = e.title_fa? `<div class="en">${pfEscape(e.title)}</div>` : "";
  const faTtl = pfEscape(e.title_fa || e.title);
  const badge = past
    ? (v.found?`✅ اعلام شد${e.minutes_ago!=null?` · ${e.minutes_ago} دقیقه پیش`:""}`:"⏳ نتیجه به‌زودی")
    : `⏳ ${pfEscape(e.countdown)}`;
  // سوییچِ فید: رویدادِ اعلام‌شده «نتیجه + تأثیرِ محقق» را می‌گیرد، نه دو سناریوی
  // شرطی — بارِ این رویدادها عمداً `analysis` ندارد (تحلیلِ شرطی فقط برای پیشِ‌رو).
  const body = past
    ? resCard(e, v)
    : `<div class="why">💡 ${pfEscape(a.why)}</div>
      <div class="scen">
        ${scenCard("beat", a.beat)}
        ${scenCard("miss", a.miss)}
      </div>`;
  return `<div class="ev${openKeys.has(evKey(e))?" open":""}" data-i="${idx}" data-key="${pfEscape(evKey(e))}">
    <div class="ev-head">
      <span class="ev-icon">${pfEscape(a.icon||e.icon||"")}</span>
      <div class="ev-main">
        <div class="ev-title">${faTtl}${enTtl}</div>
        <div class="ev-meta">${pfEscape(a.cat||e.cat||"")} · ${pfEscape(e.et)}<br>${pfEscape(e.tehran)}</div>
      </div>
      <span class="ccy">${pfEscape(e.country_fa)} (${pfEscape(e.country)})</span>
      <span class="imp ${pfEscape(e.impact)}">${e.impact==="High"?"پرتأثیر":"متوسط"}</span>
      <span class="cd-badge${past?" past":""}"${past&&v.found&&e.minutes_ago!=null?` data-m="${e.minutes_ago}" data-t0="${T0}"`:``}${!past&&e.in_s!=null?` data-in-s="${e.in_s}"`:``}>${badge}</span>
      <span class="chev">▾</span>
    </div>
    <div class="ev-body">
      <div class="times">
        <span>🗽 <b>${pfEscape(e.et)}</b></span>
        <span>🇮🇷 <b>${pfEscape(e.tehran)}</b></span>
      </div>
      <div class="fc">${fcBox}${prBox}</div>
      ${body}
    </div>
  </div>`;
}

function render(){
  if(!DATA) return;
  if(DATA.error){ $("#list").innerHTML=`<div class="err">خطا: ${pfEscape(DATA.error)}</div>`; return; }
  $("#gen").textContent="تولیدِ گزارش: "+(DATA.generated_tehran||"");
  $("#note").textContent="⚠️ "+(DATA.note||"");
  let evs=DATA.events||[];
  if(impMode==="high") evs=evs.filter(e=>e.impact==="High");
  renderNext();
  if(!evs.length){ $("#list").innerHTML='<div class="empty">در این بازه خبری با این سطحِ تأثیر پیدا نشد.</div>'; return; }
  $("#list").innerHTML=evs.map((e,i)=>evCard(e,i)).join("");
  bindHeads($("#list"));
}

// کادرِ «نزدیک‌ترین خبرِ پرتأثیر» جدا شد تا بعد از سوییچِ لحظه‌ایِ یک خبر،
// فقط همین کادر تازه شود (نه کلِ فهرست).
function renderNext(){
  const nh=DATA && DATA.next_high;
  $("#nextWrap").innerHTML = (nh && nh.analysis) ? `<div class="next">
    <div class="lbl">نزدیک‌ترین خبرِ پرتأثیر</div>
    <div class="ttl">${pfEscape(nh.analysis.icon)} ${pfEscape(nh.title_fa||nh.title)} — ${pfEscape(nh.country_fa)}</div>
    <div class="ev-meta" style="margin-top:6px">${pfEscape(nh.et)} · 🇮🇷 ${pfEscape(nh.tehran)}</div>
    <div style="margin-top:6px">تا اعلام: <span class="cd">${pfEscape(nh.countdown)}</span></div>
  </div>` : "";
}

// هندلرِ باز/بستهٔ کارت‌ها — هم بعد از رندرِ کامل، هم بعد از سوییچِ تک‌کارت.
function bindHeads(root){
  root.querySelectorAll(".ev-head").forEach(h=>{
    h.onclick=()=>{
      const c=h.closest(".ev"), k=c.dataset.key;
      // کلیدِ کارتِ باز نگه داشته می‌شود تا رندرِ بعدیِ فهرست (هر ۶۰ ثانیه)
      // کارِ بازِ کاربر را نبندد.
      if(c.classList.toggle("open")) openKeys.add(k); else openKeys.delete(k);
    };
  });
}

// بجِ «N دقیقه پیش» هر ۳۰ ثانیه زنده می‌شود — نه با رفرشِ صفحه، نه با
// درخواستِ تازه، نه با رندرِ دوبارهٔ فهرست. مبنا `data-m`ِ سرور (`minutes_ago`
// در لحظهٔ خواندنِ فید) + زمانِ سپری‌شده از همان لحظه است؛ پس ساعتِ دستگاهِ
// کاربر هیچ نقشی ندارد و عقب/جلو بودنِ ساعت هم عدد را خراب نمی‌کند.
function tickBadges(){
  const ms=Date.now()-T0, mins=Math.floor(ms/60000);
  document.querySelectorAll("#list .cd-badge.past[data-m]").forEach(b=>{
    // مبنای هر بج لحظهٔ رسیدنِ *همان* داده است (کارتِ سوییچ‌شده بعد از T0
    // آمده؛ وگرنه چند دقیقهٔ اضافه به عددش می‌خورد).
    const t0=parseInt(b.dataset.t0,10);
    const m=(parseInt(b.dataset.m,10)||0)+Math.floor((isFinite(t0)?(Date.now()-t0):ms)/60000);
    b.textContent=`✅ اعلام شد · ${m} دقیقه پیش`;
  });
  // لحظهٔ اعلام: هر کارتِ پیش‌رویی که شمارشِ معکوسش به صفر رسیده، همین‌جا
  // سوییچ می‌شود (بدونِ بازخوانیِ کلِ فهرست و بدونِ انتظار برای پنجرهٔ ۶۰ثانیه‌ای).
  document.querySelectorAll("#list .cd-badge[data-in-s]").forEach(b=>{
    // توجه: `data-in-s` در dataset به `inS` می‌رود (نه `in_s`)؛ با کلیدِ
    // اشتباه عدد `undefined` می‌شد و همهٔ کارت‌های پیشِ‌رو فوراً "رسیده" حساب
    // می‌شدند ⇒ خواندن با `getAttribute` صریح است.
    const left=(parseInt(b.getAttribute("data-in-s"),10)||0)-Math.floor(ms/1000);
    const c=b.closest(".ev");
    if(left<=0 && c && !c.dataset.flip) flipEvent(c.dataset.key);
  });
}

async function load(){
  // فقط بارِ اول جای‌گیرِ بارگذاری می‌گذارد؛ بازخوانیِ دوره‌ای نباید فهرستِ
  // کاربر را یک لحظه خالی کند (همان چیزی که مثلِ «رفرشِ صفحه» حس می‌شود).
  const paint=s=>{ if(!DATA) $("#list").innerHTML=`<div class="empty">در حالِ بارگذاریِ تقویم… ${s} ثانیه</div>`; };
  if(!DATA) paint(0);
  try{
    DATA=await jget("/api/fundamental?hours="+horHours+"&past="+pastHours, paint);
    T0=Date.now();
    render();
  }catch(err){
    const msg=(err && err.name==="AbortError")
      ? `فید در ${Math.round(FEED_TIMEOUT_MS/1000)} ثانیه برنگشت (منبع کند/در دسترس نیست).`
      : `ارتباط ناموفق: ${err}`;
    $("#list").innerHTML=`<div class="err">${msg} <button type="button" onclick="load()">تلاشِ دوباره</button></div>`;
  }
}

// ⏱️ درخواستِ JSON با ساعتِ زنده + سقفِ زمانی (۹۰ ثانیه).
// چرا: تقویم/ستونِ Actual در حالتِ سرد چند ثانیه‌ای می‌آیند؛ اگر آن میانه شبکه
// کند باشد، صفحهٔ فاندمنتال بی‌نهایت «در حالِ بارگذاری» می‌مانْد و کاربر فقط
// انتظار و اسپینرِ بی‌پیام می‌دید. حالا ثانیه‌ها شمرده می‌شود و پس از سقف، پیامِ
// روشن + دکمهٔ تلاشِ دوباره می‌آید (اعلام وابستگی به تعریفِ تابع ندارد —
// `jget` declaration است و در همین اسکوپ hoist می‌شود).
const FEED_TIMEOUT_MS=90000;
async function jget(url, onTick){
  const t0=Date.now();
  const AC=(typeof AbortController==="function")?new AbortController():null;
  const tick=onTick?setInterval(()=>onTick(Math.floor((Date.now()-t0)/1000)),500):null;
  const to=AC?setTimeout(()=>AC.abort(),FEED_TIMEOUT_MS):null;
  if(onTick) onTick(0);
  try{ const r=await fetch(url, AC?{signal:AC.signal}:undefined); return await r.json(); }
  finally{ if(tick)clearInterval(tick); if(to)clearTimeout(to); }
}

// ⏱️ سوییچِ لحظه‌ایِ اعلام: کارتِ پیشِ‌رو درست وقتی شمارشِ معکوسش به صفر
// می‌رسد، از سرور فقط «همین یک رویداد» را می‌پرسد و اگر عدد اعلام شده باشد
// همان‌جا «نتیجه + تأثیرِ محقق» می‌گیرد — بدونِ بازخوانیِ کلِ فهرست و بدونِ
// انتظار برای پنجرهٔ ۶۰ثانیه‌ای. اگر عدد هنوز از منبع نرسیده باشد، ردیفِ
// صادقِ انتظار می‌مانَد و با یک سقفِ مشخص (نه چرخهٔ بی‌پایان) دوباره پرسیده
// می‌شود؛ و اگر ساعتِ ما کمی جلوتر از سرور باشد، کارت دست‌نخورده می‌مانَد.
const FLIP_RETRY_MS=60000, FLIP_RETRY_MAX=8, flipTries={};
const findCard=k=>Array.from(document.querySelectorAll("#list .ev")).find(x=>x.dataset.key===k);

async function flipEvent(key){
  const iso=String(key||"").split("|")[0];
  const card=findCard(key);
  if(!iso || !card) return;
  card.dataset.flip="1";
  try{
    const d=await jget(`/api/fundamental?event=${encodeURIComponent(iso)}&hours=${horHours}&past=${pastHours}`);
    const ev=(d && d.event)||null;
    if(!ev || ev.passed!==true){
      // سرور می‌گوید هنوز اعلام نشده (یا رویداد از پنجره بیرون رفته) ⇒ هیچ
      // ادعایی ساخته نمی‌شود؛ کارت همان‌طور می‌مانَد و تیکِ بعدی دوباره می‌سنجد.
      delete card.dataset.flip;
      return;
    }
    const nk=evKey(ev);   // عنوانِ همین رویداد ممکن است در منبع عوض شده باشد
    patchEvent(ev, key);
    DATA.next_high=(d && d.next_high)||null;
    renderNext();
    if(!((ev.verdict||{}).found)){
      // اعلام شد ولی عددش هنوز نرسیده: صادقانه منتظر می‌مانیم و با سقف
      // دوباره می‌پرسیم (وقتی عدد رسید، همین مسیر کارت را کامل می‌کند).
      const n=(flipTries[key]||0)+1; flipTries[key]=n;
      if(n<=FLIP_RETRY_MAX) setTimeout(()=>flipEvent(nk), FLIP_RETRY_MS);
    }else{
      delete flipTries[key];
    }
  }catch(err){
    const c=findCard(key); if(c) delete c.dataset.flip;
  }
}

// فقط کارتِ همان رویداد درجا جایگزین می‌شود (نه بازسازیِ کلِ فهرست) و حالِ
// باز/بستهٔ کاربر حفظ می‌شود؛ سطرِ همان رویداد در DATA هم به‌روز می‌شود تا
// رندرِ بعدی همان تصویر را نشان دهد.
function patchEvent(ev, key){
  // کلیدِ کارت از (زمان | عنوان) ساخته می‌شود؛ اگر منبع عنوانِ همان رویداد را
  // عوض کرده باشد سرور کلیدِ تازه می‌دهد. در آن حالت سطرِ DATA جایگزین می‌شود
  // (نه اضافه) و کارت با کلیدِ تازه پیدا می‌شود — وگرنه یک سطرِ تکراری
  // می‌مانْد و کارتِ سوییچ‌شده گم می‌شد.
  const nk=evKey(ev);
  if(DATA && Array.isArray(DATA.events)){
    const i=DATA.events.findIndex(x=>evKey(x)===key);
    if(i>=0) DATA.events[i]=ev; else DATA.events.push(ev);
  }
  const card=findCard(key);
  if(!card) return;
  const wasOpen=card.classList.contains("open") || openKeys.has(key);
  const idx=parseInt(card.dataset.i,10)||0;
  card.outerHTML=evCard(ev, idx);
  const nc=findCard(nk);
  if(!nc) return;
  bindHeads(nc);
  if(nk!==key) openKeys.delete(key);
  if(wasOpen){ openKeys.add(nk); nc.classList.add("open"); }
  // عددِ «دقیقه پیش»ِ همین کارت از لحظهٔ همین سوییچ شمرده می‌شود، نه از T0ِ
  // خواندنِ قبلیِ فید — وگرنه عددِ بج چند دقیقه جلو می‌زند.
  const nb=nc.querySelector(".cd-badge[data-m]");
  if(nb) nb.setAttribute("data-t0", String(Date.now()));
}

$("#impSeg").addEventListener("click",e=>{
  const b=e.target.closest("button"); if(!b)return;
  document.querySelectorAll("#impSeg button").forEach(x=>x.classList.remove("active"));
  b.classList.add("active"); impMode=b.dataset.imp; render();
});
$("#horSeg").addEventListener("click",e=>{
  const b=e.target.closest("button"); if(!b)return;
  document.querySelectorAll("#horSeg button").forEach(x=>x.classList.remove("active"));
  b.classList.add("active"); horHours=parseInt(b.dataset.h,10); load();
});
$("#pastSeg").addEventListener("click",e=>{
  const b=e.target.closest("button"); if(!b)return;
  document.querySelectorAll("#pastSeg button").forEach(x=>x.classList.remove("active"));
  b.classList.add("active"); pastHours=parseInt(b.dataset.p,10); load();
});
$("#refresh").onclick=load;
load();
// بجِ «N دقیقه پیش» هر ۳۰ ثانیه زنده می‌شود و فهرست هر ۶۰ ثانیه از سرور
// تازه می‌شود؛ هیچ‌کدام رفرشِ صفحه یا بستنِ کارتِ باز نیستند.
setInterval(tickBadges, 30000);
setInterval(load, 60000);
</script>
<script>window.__PF_I18N_EN__ = __I18N_EN__;</script>
<script>
/* i18n: English on demand; Persian stays the default. */
(function(){
  var KEY = "pf_lang";
  var EN = (window.__PF_I18N_EN__ && typeof window.__PF_I18N_EN__ === "object") ? window.__PF_I18N_EN__ : {};
  var FA = /[\u0600-\u06FF]/;
  var FA_LETTER = /[\u0621-\u064A\u066E-\u06D5\u06FA-\u06FF]/;
  var FA_MAP = {"۰":"0","۱":"1","۲":"2","۳":"3","۴":"4","۵":"5","۶":"6","۷":"7","۸":"8","۹":"9","٠":"0","١":"1","٢":"2","٣":"3","٤":"4","٥":"5","٦":"6","٧":"7","٨":"8","٩":"9","٪":"%","،":",","؛":";","؟":"?"};
  var PH = /(\$\{[^{}]*\}|\{[^{}]*\}|%\([^)]*\)[sdrf]|%[-+0-9.#]*[sdrfdx])/;
  var ATTRS = ["title", "placeholder", "aria-label", "alt"];
  var SKIP = {SCRIPT:1, STYLE:1, NOSCRIPT:1, TEXTAREA:1, CODE:1};
  var exact = Object.create(null);
  var pats = [];
  var subs = [];
  var store = (typeof WeakMap === "function") ? new WeakMap() : null;
  var obs = null;
  var lang = "fa";
  function norm(s){ return String(s).replace(/\s+/g, " ").trim(); }
  function escRe(s){ return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }
  function compile(fa, out){
    var parts = fa.split(PH);
    if (parts.length < 3) return null;
    var src = "", toks = [], seen = {}, i;
    for (i = 0; i < parts.length; i++){
      if (i % 2 === 0){ src += escRe(parts[i]); }
      else { toks.push(parts[i]); src += "(.*?)"; }
    }
    for (i = 0; i < toks.length; i++){ if (seen[toks[i]] == null) seen[toks[i]] = i + 1; }
    var rep = out;
    for (i = 0; i < toks.length; i++){
      var t = toks[i], n = seen[t];
      if (t) rep = rep.split(t).join("{{" + n + "}}");
    }
    var rx, rxu;
    try { rx = new RegExp("^" + src + "$"); rxu = new RegExp(src); } catch(e){ return null; }
    return { rx: rx, rxu: rxu, rep: rep };
  }
  (function build(){
    var keys = Object.keys(EN).sort(function(a, b){ return b.length - a.length; });
    for (var i = 0; i < keys.length; i++){
      var k = keys[i], v = EN[k];
      if (!k || !v) continue;
      var nk = norm(k);
      if (PH.test(nk)){
        var p = compile(nk, v);
        if (p) pats.push(p);
      } else if (exact[nk] == null){
        exact[nk] = v;
      }
    }
    var ek = Object.keys(exact).sort(function(a, b){ return b.length - a.length; });
    for (var j = 0; j < ek.length; j++){
      if (ek[j].length >= 2) subs.push([ek[j], exact[ek[j]]]);
    }
  })();
  function applyPat(p, m){
    return p.rep.replace(/\{\{(\d+)\}\}/g, function(_, d){
      var v = m[+d];
      return v == null ? "" : v;
    });
  }
  function fixPunct(s){
    return s.replace(/[٠-٩۰-۹٪،؛؟]/g, function(ch){ return FA_MAP[ch] || ch; });
  }
  function trOne(s){
    if (!s || !FA.test(s)) return null;
    var n = norm(s);
    var hit = exact[n];
    if (hit != null) return fixPunct(hit);
    var i, m, out = n;
    // ۱) first try pure phrase replacement (safe, no wildcards)
    for (i = 0; i < subs.length; i++){
      if (subs[i][0].length >= 2 && out.indexOf(subs[i][0]) >= 0){
        out = out.split(subs[i][0]).join(subs[i][1]);
      }
    }
    out = fixPunct(out);
    if (out !== n && !FA_LETTER.test(out)) return out;
    // ۲) then wildcard templates (full or partial), then phrases again
    out = n;
    for (i = 0; i < pats.length; i++){
      m = out.match(pats[i].rx);
      if (m){ out = applyPat(pats[i], m); break; }
    }
    for (var round = 0; round < 12; round++){
      var progressed = false;
      for (i = 0; i < pats.length; i++){
        m = out.match(pats[i].rxu);
        if (m && m[0]){
          var rep = applyPat(pats[i], m);
          if (rep !== m[0]){
            out = out.slice(0, m.index) + rep + out.slice(m.index + m[0].length);
            progressed = true;
            break;
          }
        }
      }
      if (!progressed){
        for (var j = 0; j < subs.length; j++){
          if (subs[j][0].length >= 2 && out.indexOf(subs[j][0]) >= 0){
            out = out.split(subs[j][0]).join(subs[j][1]);
            progressed = true;
          }
        }
      }
      if (!progressed) break;
    }
    out = fixPunct(out);
    if (out !== s && !FA_LETTER.test(out)) return out;
    return null;
  }
  function skipParent(node){
    var p = node && node.parentNode;
    return !!(p && p.nodeType === 1 && (SKIP[p.nodeName] || p.id === "langBtn"));
  }
  function trTextNode(node){
    try{
      if (!node || node.nodeType !== 3) return;
      if (skipParent(node)) return;
      var cur = node.nodeValue;
      var rec = store ? store.get(node) : null;
      if (rec && cur === rec.en) return;
      var t = trOne(cur);
      if (t == null){
        var mm = /^([\s\S]*?)([\u0600-\u06FF][\s\S]*)$/.exec(cur);
        if (mm && mm[1]){
          var t2 = trOne(mm[2]);
          if (t2 != null) t = mm[1] + t2;
        }
      }
      if (t == null) return;
      var lead = cur.match(/^\s*/)[0], trail = cur.match(/\s*$/)[0];
      var enVal = lead + t + trail;
      if (store) store.set(node, {fa: cur, en: enVal});
      node.nodeValue = enVal;
    }catch(e){}
  }
  function trAttr(el, name){
    try{
      if (!el || el.nodeType !== 1 || !el.getAttribute) return;
      var cur = el.getAttribute(name);
      if (cur == null || !FA.test(cur)) return;
      var prevEn = el.getAttribute("data-i18n-en-" + name);
      if (prevEn != null && cur === prevEn) return;
      var t = trOne(cur);
      if (t == null) return;
      el.setAttribute("data-i18n-fa-" + name, cur);
      el.setAttribute("data-i18n-en-" + name, t);
      el.setAttribute(name, t);
    }catch(e){}
  }
  function trTree(root){
    try{
      if (!root) return;
      if (root.nodeType === 3){ trTextNode(root); return; }
      if (root.nodeType !== 1 && root.nodeType !== 9 && root.nodeType !== 11) return;
      if (root.nodeType === 1){
        if (SKIP[root.nodeName]) return;
        for (var a = 0; a < ATTRS.length; a++) trAttr(root, ATTRS[a]);
      }
      var w = document.createTreeWalker(root, 5, null, false), n;
      while ((n = w.nextNode())){
        if (n.nodeType === 3){ trTextNode(n); }
        else if (n.nodeType === 1){
          if (SKIP[n.nodeName]) continue;
          for (var b = 0; b < ATTRS.length; b++) trAttr(n, ATTRS[b]);
        }
      }
    }catch(e){}
  }
  function startObs(){
    if (obs || typeof MutationObserver !== "function") return;
    obs = new MutationObserver(function(muts){
      if (lang !== "en") return;
      for (var i = 0; i < muts.length; i++){
        var m = muts[i];
        if (m.type === "childList"){
          for (var j = 0; j < m.addedNodes.length; j++) trTree(m.addedNodes[j]);
        } else if (m.type === "characterData"){
          trTextNode(m.target);
        } else if (m.type === "attributes"){
          trAttr(m.target, m.attributeName);
        }
      }
    });
    obs.observe(document.documentElement, {subtree:true, childList:true, characterData:true, attributes:true, attributeFilter:ATTRS});
  }
  function restoreFa(){
    try{
      var i, a, el;
      var sel = [];
      for (i = 0; i < ATTRS.length; i++) sel.push("[data-i18n-fa-" + ATTRS[i] + "]");
      var els = document.querySelectorAll(sel.join(","));
      for (i = 0; i < els.length; i++){
        el = els[i];
        for (a = 0; a < ATTRS.length; a++){
          var orig = el.getAttribute("data-i18n-fa-" + ATTRS[a]);
          if (orig != null) el.setAttribute(ATTRS[a], orig);
          el.removeAttribute("data-i18n-fa-" + ATTRS[a]);
          el.removeAttribute("data-i18n-en-" + ATTRS[a]);
        }
      }
      if (document.body){
        var w = document.createTreeWalker(document.body, 4, null, false), n;
        while ((n = w.nextNode())){
          var rec = store ? store.get(n) : null;
          if (rec && n.nodeValue === rec.en) n.nodeValue = rec.fa;
        }
      }
    }catch(e){}
  }
  function updateBtn(){
    var b = document.getElementById("langBtn");
    if (!b) return;
    b.textContent = lang === "en" ? "فارسی" : "EN";
    var tt = lang === "en" ? "Switch to Persian" : "Switch to English / تغییر زبان";
    b.setAttribute("title", tt);
    b.setAttribute("aria-label", tt);
  }
  var FA_TITLE = document.title || "";
  function applyLang(v){
    lang = (v === "en") ? "en" : "fa";
    var de = document.documentElement;
    if (lang === "en"){
      de.setAttribute("lang", "en");
      de.setAttribute("dir", "ltr");
      try{ document.title = trOne(FA_TITLE); }catch(e){}
      trTree(document.body);
      startObs();
    } else {
      if (obs){ obs.disconnect(); obs = null; }
      de.setAttribute("lang", "fa");
      de.setAttribute("dir", "rtl");
      try{ document.title = FA_TITLE; }catch(e){}
      restoreFa();
    }
    updateBtn();
  }
  function saveLang(v){
    try { window.localStorage.setItem(KEY, v); } catch(e){}
  }
  var lb = document.getElementById("langBtn");
  if (lb && !lb.getAttribute("data-i18n-ready")){
    lb.setAttribute("data-i18n-ready", "1");
    lb.addEventListener("click", function(){
      applyLang(lang === "en" ? "fa" : "en");
      saveLang(lang);
    });
  }
  var qm = /[?&]lang=(en|fa)/.exec(window.location.search);
  var saved = null;
  try { saved = window.localStorage.getItem(KEY); } catch(e){}
  var want = qm ? qm[1] : (saved === "en" ? "en" : "fa");
  if (want === "en"){
    if (qm) saveLang("en");
    applyLang("en");
  } else updateBtn();
})();
</script>
</body>
</html>
"""


# شمارشِ درخواست‌های در جریان — ری‌استارتِ خودکار فقط وقتی انجام می‌شود که
# هیچ درخواستی وسطِ کار نباشد (مثلاً وسطِ یک بک‌تستِ چنددقیقه‌ای قطع نشود).
_REQ_ACTIVE = [0]
_REQ_LOCK = threading.Lock()
_REQ_IDLE = threading.Event()
_REQ_IDLE.set()


def _req_enter():
    with _REQ_LOCK:
        _REQ_ACTIVE[0] += 1
        _REQ_IDLE.clear()


def _req_leave():
    with _REQ_LOCK:
        _REQ_ACTIVE[0] = max(0, _REQ_ACTIVE[0] - 1)
        if _REQ_ACTIVE[0] == 0:
            _REQ_IDLE.set()


# ── نصب روی دستگاه (PWA روی LAN) ─────────────────────────────────
# host=0.0.0.0 یعنی «باز برای شبکه»؛ در آن حالت بدونِ گیتِ توکن، هر دستگاهی
# داخلِ شبکه هم می‌تواند ببیند و هم در ژورنال بنویسد. --lan خودش یک توکنِ
# تصادفی می‌سازد و HTTPSِ خودگواهی‌شده می‌آورد (نصبِ PWA روی سافاری فقط روی
# https کار می‌کند) و یک پورتِ HTTPِ محلی برای «راه‌اندازیِ اولیه» باز می‌کند.
_ACCESS_TOKEN = ""      # خالی = بدونِ گیت (فقط host 127.0.0.1)
_ACCESS_COOKIE = "pf_tok"
_TLS_CERT = None        # مسیرِ گواهیِ موقت در حالتِ --lan
_TLS_KEY = None
_TLS_PORT = None        # پورتِ HTTPS واقعی (وقتی بوت‌استرپِ HTTP فعال است)
lan_open = False        # host=0.0.0.0 بدونِ TLS (فقط برای گزارشِ /api/install)
CURRENT_PORT = 8787     # در main() ست می‌شود؛ برای گزارشِ /api/install


def _install_info():
    """اطلاعاتِ اتصال برای پنلِ نصب: آدرسِ LAN و آدرس‌های هر اینترفیس."""
    import socket
    addrs = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in addrs and not ip.startswith("127."):
                addrs.append(ip)
    except Exception:
        pass
    lan_port = _TLS_PORT or CURRENT_PORT
    scheme = "https" if _TLS_PORT else "http"
    lan_url = f"{scheme}://<ip-of-this-mac>:{lan_port}" if not addrs else \
              f"{scheme}://{addrs[0]}:{lan_port}"
    return {
        "ok": True,
        "lan": {"enabled": bool(_TLS_PORT or _ACCESS_TOKEN or lan_open),
                "url": lan_url, "port": lan_port, "scheme": scheme,
                "https": bool(_TLS_PORT), "token_required": bool(_ACCESS_TOKEN),
                "addresses": addrs},
        "local": f"http://127.0.0.1:{CURRENT_PORT}",
    }


def _make_self_signed_cert():
    """گواهیِ خودگواهی‌شده با opensslِ سیستم (stdlib گواهی نمی‌سازد).
    مسیرِ فایل‌ها در ~/pipfound/tls تا بینِ ری‌استارت‌ها ثابت بماند."""
    import subprocess
    d = os.path.join(HOME, "pipfound", "tls")
    os.makedirs(d, exist_ok=True)
    cert, key = os.path.join(d, "cert.pem"), os.path.join(d, "key.pem")
    if not (os.path.isfile(cert) and os.path.isfile(key)):
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-keyout", key, "-out", cert, "-days", "825",
             "-subj", "/CN=pipfound-local",
             "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
            check=True, capture_output=True, timeout=60)
    return cert, key


def _check_auth(self, qs):
    """گیتِ توکن: کوکیِ معتبر یا ?token= یا هدرِ Authorization.
    مسیرهای آزاد: ورود (?token=) و سلامتِ سرور."""
    if not _ACCESS_TOKEN:
        return True
    def _same(a):
        """مقایسهٔ ثابت‌زمان (`==` روی رشته زودتر برمی‌گردد و زمانِ پاسخ لو می‌دهد)."""
        return hmac.compare_digest(str(a or "").encode("utf-8"), str(_ACCESS_TOKEN).encode("utf-8"))

    cookies = (self.headers.get("Cookie") or "")
    try:
        parsed = SimpleCookie()
        parsed.load(cookies)
        if _ACCESS_COOKIE in parsed and _same(unquote(parsed[_ACCESS_COOKIE].value)):
            return True
    except Exception:
        pass
    if _same(qs.get("token", [""])[0]):
        return True
    auth = self.headers.get("Authorization") or ""
    if auth.startswith("Bearer ") and _same(auth[7:]):
        return True
    return False


def _auth_page(self, tried=False):
    """صفحهٔ ورودِ توکن — بعد از ورود، کوکیِ یک‌ساله ست می‌شود."""
    html = ("<!doctype html><html lang=\"fa\" dir=\"rtl\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>pipfound — ورود</title>"
            "<style>body{margin:0;background:#0b0f17;color:#e8eefc;min-height:100vh;"
            "display:grid;place-items:center;font-family:-apple-system,Vazirmatn,Tahoma,sans-serif}"
            ".c{background:#141a26;border:1px solid #28324a;border-radius:16px;padding:28px;"
            "max-width:360px;width:calc(100% - 40px);text-align:center}"
            "h1{font-size:19px;margin:0 0 6px}p{color:#8a97b3;font-size:13px;margin:0 0 18px}"
            "input{width:100%;padding:12px;border-radius:10px;border:1px solid #28324a;"
            "background:#1b2333;color:#e8eefc;font-size:15px;direction:ltr;text-align:center}"
            "button{margin-top:12px;width:100%;padding:12px;border:0;border-radius:10px;"
            "background:linear-gradient(135deg,#0ea5e9,#6366f1);color:#04121f;font-weight:800;"
            "font-size:14px;cursor:pointer}.err{color:#fca5a5;font-size:13px;margin-top:10px}</style></head>"
            "<body><div class=\"c\"><h1>🔐 ورود به pipfound</h1>"
            "<p>این سرور روی شبکهٔ خانه باز است؛ توکنِ دسترسی که هنگامِ بالا آمدن در ترمینال چاپ شده را وارد کن.</p>"
            "<form method=\"GET\" action=\"/\"><input name=\"token\" placeholder=\"توکنِ دسترسی\" autofocus>"
            "<button>ورود</button></form>"
            "<div class=\"err\">" + ("توکن درست نیست — دوباره تلاش کن" if tried else "") + "</div>"
            "</div></body></html>")
    return self._send(200, html, "text/html; charset=utf-8")


class BoundedHTTPServer(ThreadingHTTPServer):
    """سقفِ ثابتِ نخ و مهلتِ خواندن؛ مشتریِ کند نمی‌تواند نخِ بی‌مرز بسازد."""
    daemon_threads = True
    request_queue_size = 16
    max_workers = 16
    socket_timeout = 10
    tls_context: ssl.SSLContext | None

    def __init__(self, *args, **kwargs):
        self._http_slots = threading.BoundedSemaphore(self.max_workers)
        self.tls_context = None
        super().__init__(*args, **kwargs)

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(self.socket_timeout)
        if self.tls_context is not None:
            request = self.tls_context.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
        return request, address

    def process_request(self, request: Any, client_address):
        if not self._http_slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._http_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._http_slots.release()


class Handler(BaseHTTPRequestHandler):
    _post_doc: dict[str, Any]
    def setup(self):
        super().setup()
        self.connection.settimeout(getattr(self.server, "socket_timeout", 10))

    def _read_json(self, cap):
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding"):
            raise _BodyError(400, "کدگذاریِ بدنه پشتیبانی نمی‌شود")
        if not lengths:
            raise _BodyError(411, "طولِ بدنهٔ درخواست مشخص نشده است")
        if len(lengths) > 1 or (lengths and not re.fullmatch(r"[0-9]+", lengths[0])):
            raise _BodyError(400, "طولِ بدنه نامعتبر است")
        if lengths and len(lengths[0]) > 9:
            raise _BodyError(413, "بدنهٔ درخواست از سقفِ مجاز بزرگ‌تر است")
        length = int(lengths[0]) if lengths else 0
        if length > cap:
            raise _BodyError(413, "بدنهٔ درخواست از سقفِ مجاز بزرگ‌تر است")
        if length == 0:
            return {}
        if (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json":
            raise _BodyError(415, "بدنه باید از نوعِ جی‌سان باشد")
        try:
            body = self.rfile.read(length)
        except (TimeoutError, OSError):
            raise _BodyError(408, "مهلتِ دریافتِ بدنه پایان یافت")
        if len(body) != length:
            raise _BodyError(400, "بدنه ناقص دریافت شد")
        def finite_float(value):
            n = float(value)
            if not math.isfinite(n):
                raise ValueError("عددِ نامتناهی")
            return n
        def no_constant(value):
            raise ValueError("عددِ نامعتبر")
        try:
            doc = json.loads(body.decode("utf-8"), parse_float=finite_float, parse_constant=no_constant)
        except (ValueError, UnicodeError, RecursionError):
            raise _BodyError(400, "بدنهٔ جی‌سان خوانده نشد یا عددِ نامعتبر دارد")
        if not isinstance(doc, dict):
            raise _BodyError(400, "بدنهٔ جی‌سان باید یک شیء باشد")
        return doc
    def log_message(self, *a):
        pass  # سکوت

    def handle_one_request(self):
        _req_enter()
        try:
            return super().handle_one_request()
        finally:
            _req_leave()

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            path = urlparse(self.path).path
            if path == "/sw.js":
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Service-Worker-Allowed", "/")
            elif path.startswith("/api/") or ctype.startswith("text/html"):
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            # کلاینت وسطِ محاسبه‌ی سنگین اتصال را بست (تایم‌اوت/رفرش) — بی‌صدا رد کن
            pass

    @_request_guard
    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        # گیتِ توکن فقط وقتی فعال است که سرور روی شبکه باز باشد (--lan / --token)
        # فقط /api/health و /api/install آزادند (وضعیتِ اتصال برای پنلِ نصب لازم است)
        if _ACCESS_TOKEN and u.path not in ("/api/health", "/api/install"):
            if (qs.get("token", [""])[0]) == _ACCESS_TOKEN and u.path == "/":
                # ورود موفق → کوکی بده و بدونِ token در URL برو (توکن در هیستوری نمی‌ماند)
                self.send_response(302)
                self.send_header("Location", "/")
                _sec = "; Secure" if isinstance(self.connection, ssl.SSLSocket) else ""
                self.send_header("Set-Cookie",
                                 f"{_ACCESS_COOKIE}={quote(str(_ACCESS_TOKEN), safe='')}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax{_sec}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not _check_auth(self, qs):
                return _auth_page(self, bool((qs.get("token") or [""])[0]))
        if u.path in ("/", "/index.html"):
            tvmap = {
                "BTCUSDT": "BINANCE:BTCUSDT", "ETHUSDT": "BINANCE:ETHUSDT",
                "SOLUSDT": "BINANCE:SOLUSDT", "BNBUSDT": "BINANCE:BNBUSDT",
                "XRPUSDT": "BINANCE:XRPUSDT", "DOGEUSDT": "BINANCE:DOGEUSDT",
                "XAUUSD": "OANDA:XAUUSD", "XAGUSD": "OANDA:XAGUSD",
                "XPTUSD": "OANDA:XPTUSD", "XPDUSD": "OANDA:XPDUSD",
                "GOLD": "OANDA:XAUUSD", "WTI": "TVC:USOIL", "BRENT": "TVC:UKOIL",
                # ثروتِ بخشِ تازه: اندیکس‌ها و کامودیتی‌های غیرفلزی و استاک‌ها
                "SPX500": "SP:SPX", "NAS100": "NASDAQ:NDX", "US30": "DJ:DJI",
                "GER40": "XETR:DAX", "UK100": "TVC:UKX", "JP225": "TVC:NI225",
                "NATGAS": "NYMEX:NG1!", "COPPER": "COMEX:HG1!",
                "NVDA": "NASDAQ:NVDA", "AAPL": "NASDAQ:AAPL", "MSFT": "NASDAQ:MSFT",
                "TSLA": "NASDAQ:TSLA", "AMZN": "NASDAQ:AMZN",
                "GOOGL": "NASDAQ:GOOGL", "META": "NASDAQ:META",
            }
            page = (HTML
                    .replace("__SUGGESTIONS__", json.dumps(SUGGESTIONS))
                    .replace("__SYMBOL_GROUPS__", json.dumps(SYMBOL_GROUPS,
                                                              ensure_ascii=False))
                    .replace("__TVMAP__", json.dumps(tvmap))
                    .replace("__I18N_EN__", _i18n_json()))
            return self._send(200, page, "text/html; charset=utf-8")
        if u.path == "/api/analyze":
            q = parse_qs(u.query)
            sym = (q.get("symbol", [""])[0]).strip()
            style = (q.get("style", ["day"])[0]).strip()
            if not sym:
                return self._send(400, json.dumps({"error": "نماد وارد نشده"}, ensure_ascii=False))
            try:
                r = analyze(sym, style)
                _remember_analysis(sym, style, r)
                return self._send(200, json.dumps(r, ensure_ascii=False))
            except Exception as e:
                traceback.print_exc()
                return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False))
        # پرسشِ «تأییدِ شکافِ ارزش منصفانه»: کاربر کف/سقفِ ناحیه و تایم‌فریم را
        # می‌دهد و اپ همان گپ را در دادهٔ زنده پیدا می‌کند و می‌گوید چقدر تأیید دارد
        # و می‌شود به آن اتکا کرد یا نه. بدونِ آدرس (lo/hi) حالتِ فهرست است:
        # گپ‌های بازِ همان تایم‌فریم از پرتأییدترین به کم‌تأییدترین.
        if u.path == "/api/gap":
            q = parse_qs(u.query)
            sym = (q.get("symbol", [""])[0]).strip()
            tf = (q.get("tf", [""])[0]).strip()
            lo_raw = (q.get("lo", [""])[0]).strip()
            hi_raw = (q.get("hi", [""])[0]).strip()
            if not sym:
                return self._send(200, json.dumps(
                    {"ok": False, "error": "نماد وارد نشده"}, ensure_ascii=False))
            if G is None:
                return self._send(200, json.dumps(
                    {"ok": False, "error": "موتورِ گپ در دسترس نیست"},
                    ensure_ascii=False))
            try:
                lo = float(lo_raw) if lo_raw else None
                hi = float(hi_raw) if hi_raw else None
                return self._send(200, json.dumps(
                    G.query(sym, tf, lo, hi), ensure_ascii=False))
            except Exception as e:
                traceback.print_exc()
                return self._send(200, json.dumps(
                    {"ok": False, "error": str(e)}, ensure_ascii=False))
        if u.path == "/api/health":
            return self._send(200, json.dumps({"ok": True}))
        # اطلاعاتِ نصب روی دستگاه: آدرسِ LAN و وضعیتِ HTTPS/توکن — ارزان و محلی
        if u.path == "/api/install":
            return self._send(200, json.dumps(_install_info(), ensure_ascii=False))
        # وضعیتِ داده: ساعتِ سرور/نیویورک، کیل‌زونِ فعلی، و سنِ آخرین تحلیل.
        # عمداً فقط محاسبه‌ی محلی (بدونِ شبکه) تا این اندپوینت هر ۳۰ ثانیه ارزان باشد.
        if u.path == "/api/data_status":
            q = parse_qs(u.query)
            sym = (q.get("symbol", [""])[0]).strip().upper()
            now = time.time()
            with _last_seen_lock:
                seen = dict(_LAST_SEEN)
            item = None
            if sym:
                # نمادِ تحلیل‌نشده نباید «دادهٔ نمادِ دیگر» بگیرد: سنِ یک نماد به
                # اسمِ نمادِ دیگر، گمراه‌کننده و خطرناک است. صریح خالی برمی‌گردد.
                item = seen.get(sym)
            elif seen:
                item = max(seen.values(), key=lambda x: x.get("at", ""))
            out = {
                "ok": True,
                "requested": sym or None,
                "found": item is not None,
                "server_utc": datetime.datetime.fromtimestamp(
                    now, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                "et_now": E.et_of(now).strftime("%Y-%m-%d %H:%M"),
                "killzone": E.killzone_now(),
                "silver_bullet": E.silver_bullet_window(),
                "analyzed": item,
            }
            if item and item.get("last_bar_ts") is not None:
                # سنِ داده **همین حالا** دوباره حساب می‌شود (نه مقدارِ یخ‌زده‌ی تحلیلِ قبل)
                out["fresh"] = E.freshness_from(
                    item["last_bar_ts"], item.get("tf") or "15m",
                    item.get("symbol") or sym,
                    src=item.get("source") or "yahoo", now=now)
            return self._send(200, json.dumps(out, ensure_ascii=False))
        # وضعیتِ ریسک: تنظیماتِ کاربر + ضررِ محقق‌شده‌ی امروز + ریسکِ بازِ فعلی.
        # محاسبه‌ی صددرصد محلی (بدونِ شبکه) — مثلِ /api/data_status ارزان است.
        if u.path == "/api/risk":
            try:
                st = _risk_settings()
                rows = _journal_rows(_JR_FILE) or []
                day = RK.daily_state(rows, st) if RK is not None else {}
                return self._send(200, json.dumps({
                    "ok": RK is not None,
                    "settings": st,
                    "daily": day,
                    "journal_file": _JR_FILE,
                    "settings_file": (RK.settings_path() if RK is not None else None),
                }, ensure_ascii=False))
            except Exception as e:
                traceback.print_exc()
                return self._send(200, json.dumps(
                    {"ok": False, "error": str(e)}, ensure_ascii=False))
        # نشانگرِ بازنگری: چه کدی بار شده، دیسک چه دارد، و آیا پروسه کهنه است
        if u.path == "/api/revision":
            try:
                return self._send(200, json.dumps(code_rev(), ensure_ascii=False))
            except Exception as e:
                traceback.print_exc()
                return self._send(200, json.dumps(
                    {"ok": False, "error": str(e)}, ensure_ascii=False))
        if u.path == "/api/fundamental":
            if FUND is None:
                return self._send(200, json.dumps(
                    {"error": "موتورِ فاندمنتال در دسترس نیست"}, ensure_ascii=False))
            try:
                hours = int(parse_qs(u.query).get("hours", ["180"])[0])
            except Exception:
                hours = 180
            # سقف/کفِ سخت: hoursِ بزرگ افقِ بی‌مرز و hoursِ منفی فیدِ خالی می‌ساخت.
            hours = max(1, min(hours, 720))
            # پنجرهٔ گذشتهٔ فید (۶/۱۲/۲۴ ساعت) — `FUND.past_window` هر ورودیِ
            # دیگری را به نزدیک‌ترین مقدارِ مجاز قطعی می‌کند (کوئری در دستِ کاربر).
            try:
                past_hours = int(parse_qs(u.query).get("past", ["6"])[0])
            except Exception:
                past_hours = 6
            # `?event=<iso>`: فقط همین یک رویداد (+ نزدیک‌ترین خبرِ پرتأثیر) —
            # برای سوییچِ لحظه‌ایِ کارتِ پیشِ‌رو، رابط لازم نیست فهرستِ کل را
            # دوباره بخواند.
            ev_iso = (parse_qs(u.query).get("event", [""])[0] or "").strip()
            try:
                if ev_iso:
                    return self._send(200, json.dumps(
                        FUND.one_event(ev_iso, hours=hours, past_hours=past_hours),
                        ensure_ascii=False))
                return self._send(200, json.dumps(
                    FUND.build(hours=hours, past_hours=past_hours), ensure_ascii=False))
            except Exception as e:
                traceback.print_exc()
                return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False))
        if u.path == "/fundamental":
            return self._send(200, FUND_PAGE.replace("__I18N_EN__", _i18n_json()), "text/html; charset=utf-8")
        if u.path == "/api/backtest":
            q = parse_qs(u.query)
            sym = (q.get("symbol", [""])[0]).strip()
            style = (q.get("style", ["day"])[0]).strip()
            grades = (q.get("grades", ["A+,A,B"])[0]).strip()
            side = (q.get("side", ["both"])[0]).strip() or "both"
            # tfs دلخواهِ کاربر (فرکتالی): "4h,1h,15m,5m" — بر style اولویت دارد
            tfs_raw = (q.get("tfs", [""])[0]).strip()
            user_tfs = [t.strip() for t in tfs_raw.split(",") if t.strip()] or None
            # بازه‌ی تاریخیِ انتخابیِ کاربر روی چارت (epoch ثانیه یا رشته‌ی تاریخ)
            df_raw = (q.get("from", [""])[0]).strip()
            dt_raw = (q.get("to", [""])[0]).strip()
            try:
                walk = int(q.get("walk", ["2000"])[0])
            except Exception:
                walk = 2000
            # سقفِ سخت: walkِ بزرگ = پیمایشِ کلِ تاریخ روی یک تردِ سرور (دقیقه‌ها)،
            # و walkِ منفی = «۰ معامله»ی گمراه‌کننده به‌جای خطا. سقف = پیش‌فرضِ
            # مستندِ همین اندپوینت (۲۰۰۰) تا درخواستِ بیمارگونه ممکن نباشد.
            walk = max(100, min(walk, 2000))
            if not sym:
                return self._send(400, json.dumps({"error": "نماد وارد نشده"}, ensure_ascii=False))
            if BT is None:
                return self._send(200, json.dumps({"error": "موتورِ بک‌تست در دسترس نیست"}, ensure_ascii=False))
            try:
                # فقط درجه‌های شناخته‌شده: ورودیِ نامعتبر نباید به «۰ معامله»ی
                # بی‌صدا تبدیل شود (کاربر فکر می‌کند استراتژی سود ندارد).
                gr = tuple(g.strip().upper() for g in grades.split(",")
                           if g.strip().upper() in ("A+", "A", "B", "C"))
                if not gr:
                    gr = ("A+", "A", "B")
                if side not in ("both", "long", "short"):
                    side = "both"
                try:
                    date_from = BT._parse_when(df_raw) if df_raw else None
                    date_to = BT._parse_when(dt_raw) if dt_raw else None
                except ValueError as ex:
                    return self._send(200, json.dumps({"error": str(ex)}, ensure_ascii=False))
                res = BT.backtest(sym.upper(), style=style, grades=gr,
                                  walk=walk, fill_window=48, max_hold=400,
                                  side=side, tfs=user_tfs,
                                  date_from=date_from, date_to=date_to)
                # بازتابِ تنظیماتِ به‌کاررفته برای نمایش در UI
                if isinstance(res, dict) and "error" not in res:
                    res.setdefault("side_used", side)
                    res.setdefault("tfs_used", user_tfs or BT.__dict__.get("tf_map", {}))
                    res["range_from"] = df_raw or None
                    res["range_to"] = dt_raw or None
                    # مورد ۴: اگر نمونه کم بود و کاربر تایم‌فریمِ دلخواه نداده،
                    # سبک‌های دیگر را سریع بسنج و بهترین را پیشنهاد بده.
                    try:
                        smp = res.get("sample") or {}
                        if (not smp.get("ok")) and not user_tfs and not df_raw and not dt_raw:
                            alts = [s for s in ("scalp", "day", "swing") if s != style]
                            best = None
                            for st in alts:
                                a = BT.backtest(sym.upper(), style=st, grades=gr,
                                                walk=walk, fill_window=48,
                                                max_hold=400, side=side)
                                if isinstance(a, dict) and "error" not in a \
                                        and a.get("trades", 0) >= 5 \
                                        and a.get("expectancy_R", -9) > 0:
                                    # اولویت: بیشترین تعدادِ معامله، سپس اکسپکتنسی
                                    cand = (a["trades"], a["expectancy_R"], st)
                                    if best is None or (cand[0], cand[1]) > (best[0], best[1]):
                                        best = cand
                            if best:
                                st_fa = {"scalp": "اسکالپ", "day": "روزانه",
                                         "swing": "سوینگ", "sb_ny": "سیلوربولت نیویورک"}.get(best[2], best[2])
                                res["style_advice"] = (
                                    f"سبکِ «{style}» روی {sym.upper()} کم‌سیگنال است. "
                                    f"سبکِ «{st_fa}» برای همین نماد نمونه‌ی بهتری می‌دهد "
                                    f"({best[0]} معامله، اکسپکتنسی {best[1]}R) — امتحانش کن.")
                    except Exception:
                        pass
                return self._send(200, json.dumps(res, ensure_ascii=False))
            except Exception as e:
                traceback.print_exc()
                return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False))

        if u.path == "/api/suggest-range":
            # بر اساسِ عمقِ walk و دیتای در دسترس، بازه‌ی پیشنهادیِ معتبر بده
            q = parse_qs(u.query)
            sym = (q.get("symbol", [""])[0]).strip()
            style = (q.get("style", ["day"])[0]).strip()
            tfs_raw = (q.get("tfs", [""])[0]).strip()
            user_tfs = [t.strip() for t in tfs_raw.split(",") if t.strip()] or None
            try:
                walk = int(q.get("walk", ["600"])[0])
            except Exception:
                walk = 600
            walk = max(100, min(walk, 2000))   # همان سقفِ /api/backtest
            if not sym:
                return self._send(400, json.dumps({"error": "نماد وارد نشده"}, ensure_ascii=False))
            if BT is None or not hasattr(BT, "suggest_range"):
                return self._send(200, json.dumps({"error": "موتورِ بک‌تست در دسترس نیست"}, ensure_ascii=False))
            try:
                res = BT.suggest_range(sym.upper(), style=style, tfs=user_tfs, walk=walk)
                return self._send(200, json.dumps(res, ensure_ascii=False))
            except Exception as e:
                traceback.print_exc()
                return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False))
        if u.path == "/api/alarms":
            with _alarms_lock:
                return self._send(200, json.dumps(_load_alarms(), ensure_ascii=False))
        if u.path == "/api/export":
            # برون‌بریِ کلِ دادهٔ کاربر در یک فایلِ JSON (ژورنال + آلارم‌ها + تنظیمات)
            try:
                return self._send(200, json.dumps(_backup_bundle(), ensure_ascii=False))
            except Exception as e:
                traceback.print_exc()
                return self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False))
        if u.path == "/api/autobackup":
            # وضعیتِ پشتیبانِ خودکار، یا محتوای یک نسخهٔ ذخیره‌شده با ?file=نام
            if AB is None:
                return self._send(500, json.dumps(
                    {"error": "ماژولِ پشتیبانِ خودکار بار نشد"}, ensure_ascii=False))
            name = (parse_qs(u.query).get("file", [""])[0] or "").strip()
            if name:
                doc = _backup_by_name(name)
                if doc is None:
                    return self._send(400, json.dumps(
                        {"error": "نامِ پشتیبان نامعتبر است یا فایل وجود ندارد"},
                        ensure_ascii=False))
                return self._send(200, json.dumps(doc, ensure_ascii=False))
            return self._send(200, json.dumps(_autobackup_status(), ensure_ascii=False))
        if u.path == "/api/screenshots":
            with _shots_lock:
                return self._send(200, json.dumps(_load_shots(), ensure_ascii=False))
        if u.path == "/api/screenshot":
            sid = (parse_qs(u.query).get("id", [""])[0])
            with _shots_lock:
                shot = next((s for s in _load_shots() if str(s.get("id")) == str(sid)), None)
            if not shot:
                return self._send(404, json.dumps({"error": "not found"}))
            fp = os.path.join(SHOTS_DIR, shot["file"])
            if not os.path.isfile(fp):
                return self._send(404, json.dumps({"error": "file missing"}))
            try:
                with open(fp, "rb") as f:
                    data = f.read()
                return self._send(200, data, shot.get("ctype", "image/png"))
            except Exception as e:
                return self._send(500, json.dumps({"error": str(e)}))
        # 🩺 سلامتِ اپ: سینتکس + قراردادِ «هیچ کلیدی گم نشود» + وجودِ اسنپ‌شات
        if u.path == "/api/selfcheck":
            with _SC_LOCK:
                _now = time.time()
                signature = tuple(sorted(_rev_mtimes().items()))
                if _SC_CACHE["rep"] is not None and _now - _SC_CACHE["ts"] < 60 and _SC_CACHE["signature"] == signature:
                    rep = _SC_CACHE["rep"]
                else:
                    try:
                        import selfcheck as SC
                        _root = os.path.dirname(os.path.abspath(__file__))
                        rep = SC.run_checks(_root)
                        rep["snapshot_available"] = os.path.isdir(SC.GOOD)
                        rep["log"] = SC.LOG
                    except Exception as e:
                        rep = {"ok": False, "problems": [f"selfcheck در دسترس نیست: {e}"]}
                    _SC_CACHE.update(rep=rep, ts=_now, signature=signature)
            return self._send(200, json.dumps(rep, ensure_ascii=False))
        # PWA: مانیفست، سرویس‌ورکر و آیکون‌ها — از روی دیسک، بدونِ وابستگیِ بیرونی
        if u.path in ("/manifest.webmanifest", "/sw.js", "/icon-180.png",
                      "/icon-192.png", "/icon-192-mask.png",
                      "/icon-512.png", "/icon-512-mask.png"):
            ext = os.path.splitext(u.path)[1]
            wctype = {".webmanifest": "application/manifest+json; charset=utf-8",
                      ".js": "application/javascript; charset=utf-8",
                      ".png": "image/png"}.get(ext, "application/octet-stream")
            fp = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              os.path.basename(u.path))
            if os.path.isfile(fp):
                try:
                    if u.path == "/sw.js":
                        # نامِ کش = بازنگریِ کد؛ پس محتوای سرو‌شده‌ی sw.js با هر
                        # کامیت عوض می‌شود و مرورگر نسخه‌ی تازه را می‌بیند.
                        with open(fp, encoding="utf-8") as f:
                            body = f.read().replace(CACHE_REV_TOKEN,
                                                    cache_rev()).encode("utf-8")
                        return self._send(200, body, wctype)
                    with open(fp, "rb") as f:
                        return self._send(200, f.read(), wctype)
                except Exception as e:
                    return self._send(500, json.dumps({"error": str(e)}))
            return self._send(404, json.dumps({"error": "not found"}))
        # آرشیوِ اخبارِ اعلام‌شده‌ی N ساعتِ گذشته (پیش‌فرض ۶ ساعت)
        if u.path == "/api/fundamental-archive":
            if FUND is None:
                return self._send(200, json.dumps(
                    {"error": "موتورِ فاندمنتال در دسترس نیست"}, ensure_ascii=False))
            try:
                hours = abs(int(parse_qs(u.query).get("hours", ["6"])[0]))
            except Exception:
                hours = 6
            hours = max(1, min(hours, 720))   # آرشیو هم سقف دارد (۳۰ روز)
            try:
                if hasattr(FUND, "archive"):
                    res = FUND.archive(hours=hours)
                else:
                    res = {"ok": False, "error": "archive در موتورِ فاندمنتال نیست", "events": []}
                return self._send(200, json.dumps(res, ensure_ascii=False))
            except Exception as e:
                traceback.print_exc()
                return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False))
        return self._send(404, json.dumps({"error": "not found"}))

    @_request_guard
    def do_DELETE(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if _ACCESS_TOKEN and not _check_auth(self, qs):
            return self._send(401, json.dumps({"error": "دسترسی لازم است"}, ensure_ascii=False))
        if u.path == "/api/alarm":
            aid = (parse_qs(u.query).get("id", [""])[0])
            with _alarms_lock:
                alarms = [a for a in _load_alarms() if str(a.get("id")) != str(aid)]
                _save_alarms(alarms)
            return self._send(200, json.dumps({"deleted": aid}))
        if u.path == "/api/screenshot":
            sid = (parse_qs(u.query).get("id", [""])[0])
            with _shots_lock:
                shots = _load_shots()
                gone = next((s for s in shots if str(s.get("id")) == str(sid)), None)
                shots = [s for s in shots if str(s.get("id")) != str(sid)]
                _save_shots(shots)
            if gone:
                try:
                    os.remove(os.path.join(SHOTS_DIR, gone["file"]))
                except Exception:
                    pass
            return self._send(200, json.dumps({"deleted": sid}))
        return self._send(404, json.dumps({"error": "not found"}))


    def _handle_upload(self):
        """آپلودِ اسکرین‌شات به‌صورتِ JSON: {symbol, note, dataurl}
        که dataurl یک data:image/...;base64,... است. فقط stdlib."""
        import base64, re as _re
        try:
            d = self._post_doc
            dataurl = d.get("dataurl", "")
            m = _re.match(r"data:image/(png|jpe?g|webp|gif);base64,(.+)$", dataurl, _re.S)
            if not m:
                return self._send(200, json.dumps({"error": "فرمتِ تصویر نامعتبر است (فقط png/jpg/webp/gif)"}, ensure_ascii=False))
            ext = m.group(1).lower()
            ext = "jpg" if ext in ("jpeg", "jpg") else ext
            raw = base64.b64decode(m.group(2), validate=True)
            if len(raw) > _MAX_UPLOAD:
                return self._send(200, json.dumps({"error": "فایل خیلی بزرگ است (سقف ۱۲ مگابایت)"}, ensure_ascii=False))
            os.makedirs(SHOTS_DIR, exist_ok=True)
            # شناسهٔ یکتا: دو آپلود در یک میلی‌ثانیه نباید فایل/متادیتای هم را
            # بازنویسی کنند (همان درسی که در آلارم‌ها با پسوندِ یکتا حل شد).
            sid = uuid.uuid4().hex
            fname = f"{sid}.{ext}"
            with open(os.path.join(SHOTS_DIR, fname), "xb") as f:
                f.write(raw)
            shot = {
                "id": sid,
                "file": fname,
                "ctype": _ALLOWED_IMG.get(ext, "image/png"),
                "symbol": str(d.get("symbol", "")).strip().upper(),
                "note": str(d.get("note", "")).strip()[:500],
                "size": len(raw),
                "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            with _shots_lock:
                shots = _load_shots()
                shots.insert(0, shot)
                _save_shots(shots)
            return self._send(200, json.dumps({"added": sid, "file": fname}, ensure_ascii=False))
        except Exception as e:
            traceback.print_exc()
            return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False))

    def _handle_import(self, doc):
        """درون‌بریِ بستهٔ پشتیبان — اعتبارسنجیِ **کامل پیش از هر نوشتن**.

        ترتیب عمدی است: اول `BK.validate` (خالص، بدونِ I/O) و فقط اگر صفر خطا
        داد، ادغام و نوشتن‌های اتمیک. پس بدنهٔ خراب هیچ‌وقت دفترِ کاربر را لمس
        نمی‌کند و اجرای دوبارهٔ همان بسته «۰ افزوده» می‌دهد (تکرارپذیر).
        """
        if BK is None:
            return self._send(500, json.dumps({"error": "ماژولِ پشتیبان بار نشد"},
                                              ensure_ascii=False))
        probs = BK.validate(doc, _journal_fields())
        if probs:
            return self._send(400, json.dumps({"ok": False, "errors": probs},
                                              ensure_ascii=False))
        with _journal_lock:
            rows, j_add, j_skip = BK.merge_journal(_journal_rows(_JR_FILE) or [],
                                                   doc.get("journal") or [],
                                                   _journal_fields())
            if j_add:
                _journal_write(rows)
        with _alarms_lock:
            alarms, a_add, a_skip = BK.merge_alarms(_load_alarms(),
                                                    doc.get("alarms") or [])
            if a_add:
                _save_alarms(alarms)
        s_applied = False
        if RK is not None and isinstance(doc.get("settings"), dict) and doc["settings"]:
            RK.save_settings(BK.merge_settings(RK.load_settings(), doc["settings"]))
            s_applied = True
        return self._send(200, json.dumps({
            "ok": True, "journal_added": j_add, "journal_skipped": j_skip,
            "alarms_added": a_add, "alarms_skipped": a_skip,
            "settings_applied": s_applied, "journal_file": _JR_FILE,
        }, ensure_ascii=False))

    @_json_post
    def do_POST(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if _ACCESS_TOKEN and u.path != "/api/health" and not _check_auth(self, qs):
            return self._send(401, json.dumps({"error": "برای نوشتن باید وارد شوی: صفحه را با توکن باز کن"},
                                              ensure_ascii=False))
        # ذخیره‌ی تنظیماتِ ریسک (سرمایه/درصد/سقف‌ها) — تا در دفترِ ریسک بماند و
        # بعد از هر ری‌استارتِ خودکارِ اپ دوباره از دست نرود.
        if u.path == "/api/risk":
            try:
                if RK is None:
                    return self._send(200, json.dumps(
                        {"error": "ماژولِ ریسک بار نشد"}, ensure_ascii=False))
                d = self._post_doc
                cur = RK.load_settings()
                for k in ("balance", "risk_pct", "daily_loss_limit_pct",
                          "max_open_risk_pct"):
                    if d.get(k) is not None and str(d.get(k)).strip() != "":
                        cur[k] = d[k]
                if d.get("account_ccy"):
                    cur["account_ccy"] = str(d["account_ccy"]).upper()[:3]
                if isinstance(d.get("usd_per_quote"), dict):
                    cur["usd_per_quote"] = dict(cur.get("usd_per_quote") or {}, **d["usd_per_quote"])
                RK.save_settings(cur)
                st = RK.load_settings()
                rows = _journal_rows(_JR_FILE) or []
                return self._send(200, json.dumps({
                    "ok": True, "settings": st,
                    "daily": RK.daily_state(rows, st),
                    "settings_file": RK.settings_path(),
                }, ensure_ascii=False))
            except Exception as e:
                traceback.print_exc()
                return self._send(200, json.dumps(
                    {"error": str(e)}, ensure_ascii=False))
        if u.path == "/api/import":
            # بستهٔ برون‌بریِ خودِ اپ را بده؛ اعتبارسنجی کامل پیش از هر نوشتن
            return self._handle_import(self._post_doc)
        if u.path == "/api/autobackup":
            # تنظیماتِ زمان‌بندی (+ اجرای فوری با run_now) — اعتبارسنجی پیش از ذخیره
            if AB is None:
                return self._send(500, json.dumps(
                    {"error": "ماژولِ پشتیبانِ خودکار بار نشد"}, ensure_ascii=False))
            d = self._post_doc
            probs = AB.validate_settings(d)
            if probs:
                return self._send(400, json.dumps({"ok": False, "errors": probs},
                                                  ensure_ascii=False))
            cur = AB.load_settings()
            for k in ("enabled", "interval_h", "keep"):
                if k in d:
                    cur[k] = d[k]
            AB.save_settings(cur)
            ran = None
            if isinstance(d, dict) and d.get("run_now"):
                res = _autobackup_run_now()
                ran = {"name": res["name"], "bytes": res["bytes"],
                       "kept": res["kept"], "deleted": res["deleted"]}
            out = _autobackup_status()
            out["ran"] = ran
            return self._send(200, json.dumps(out, ensure_ascii=False))
        if u.path == "/api/screenshot":
            return self._handle_upload()
        if u.path == "/api/alarm":
            try:
                d = self._post_doc
                sym = str(d.get("symbol", "")).strip().upper()
                if not sym:
                    return self._send(200, json.dumps({"error": "نماد خالی است"}, ensure_ascii=False))
                mode = str(d.get("mode") or "ote").strip().lower()
                if mode not in ("ote", "price", "gap"):
                    return self._send(200, json.dumps(
                        {"error": "نوعِ آلارم نامعتبر است — معتبرها: ote، price، gap"},
                        ensure_ascii=False))
                alarm = {
                    "id": "",   # پایین‌تر، داخلِ قفل و یکتا پر می‌شود
                    "symbol": sym,
                    "mode": mode,
                    "direction": d.get("direction"),
                    "style": d.get("style", "day"),
                    "active": True,
                    "triggered": False,
                    "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "last_price": None,
                }
                if mode == "ote":
                    # عددی‌سازی سخت‌گیرانه: مرزِ متنی در کارگر با قیمت مقایسه می‌شد
                    # و TypeError می‌داد (کلِ حلقهٔ آلارم‌ها می‌خوابید).
                    lo, hi = _alarm_num(d.get("low")), _alarm_num(d.get("high"))
                    if lo is None or hi is None:
                        return self._send(200, json.dumps(
                            {"error": "محدوده‌ی OTE نامعتبر است — کف و سقف باید عدد باشند"},
                            ensure_ascii=False))
                    if lo > hi:
                        lo, hi = hi, lo
                    if lo == hi:
                        return self._send(200, json.dumps(
                            {"error": "کف و سقفِ ناحیه‌ی OTE یکی است — ناحیه‌ی معتبر بده"},
                            ensure_ascii=False))
                    alarm["low"], alarm["high"] = lo, hi
                elif mode == "price":
                    tgt = _alarm_num(d.get("target"))
                    if tgt is None:
                        return self._send(200, json.dumps(
                            {"error": "قیمتِ هدفِ آلارم نامعتبر است — یک عدد بده"},
                            ensure_ascii=False))
                    cross = str(d.get("cross") or "any").strip().lower()
                    alarm["target"] = tgt
                    alarm["cross"] = cross if cross in ("any", "above", "below") else "any"
                elif mode == "gap":
                    # نظارتِ گپ‌بان: نماد + تایم‌فریم، بدونِ آدرس. هر ۵ دقیقه خودش
                    # پویش می‌کند و برای «تولدِ گپِ A+/A» هشدار می‌دهد.
                    if G is None:
                        return self._send(200, json.dumps(
                            {"error": "موتورِ گپ بار نشد — نظارتِ گپ ممکن نیست"}, ensure_ascii=False))
                    tf = str(d.get("tf") or "").strip().lower()
                    if tf not in G.TF_LADDER:
                        return self._send(200, json.dumps(
                            {"error": "تایم‌فریمِ نامعتبر برای گپ‌بان: %s — معتبرها: %s"
                                       % (tf or "(خالی)", "، ".join(G.TF_LADDER.keys()))},
                            ensure_ascii=False))
                    alarm["tf"] = tf
                    # درجه‌های هشدار همان `RELIABLE_GRADES`ِ موتور است (A+/A).
                    # عمداً کلیدِ «درجهٔ دلخواه» گذاشته نشد تا تنظیمی نداشته باشیم
                    # که کاری نکند یا مرزِ «قابلِ اتکا» را از حکمِ اپ جدا کند.
                    alarm["seeded"] = False   # دورِ اول بی‌صدا پایه‌گذاری می‌کند
                    alarm["seen"] = []
                    alarm["hits"] = []
                    alarm["alerts"] = 0
                    alarm["triggered"] = False   # گپ‌بان یک‌بارمصرف نیست
                with _alarms_lock:
                    alarms = _load_alarms()
                    if mode == "gap":
                        # دو نظارتِ یکسان روی یک نماد/تایم‌فریم یعنی دو نوتیفِ
                        # تکراری برای هر گپِ تازه؛ کاربر هم یک بار این را خواسته.
                        dup = [x for x in alarms
                               if x.get("mode") == "gap" and x.get("active", True)
                               and str(x.get("symbol")) == sym
                               and str(x.get("tf")) == alarm.get("tf")]
                        if dup:
                            return self._send(200, json.dumps(
                                {"error": "%s %s از قبل زیرِ نظارتِ گپ است"
                                          % (sym, alarm.get("tf"))}, ensure_ascii=False))
                    # شناسهٔ یکتا: time.time()×۱۰۰۰ برای دو آلارمِ پشت‌سرهم می‌تواند
                    # یکی باشد — آن‌وقت حذفِ یکی هر دو را می‌برد و انتقالِ داده هم
                    # آنها را «تکراری» می‌دید. پس در برخورد، پسوندِ یکتا می‌گیرد.
                    seen = {str(a.get("id")) for a in alarms}
                    base = str(int(time.time() * 1000))
                    aid, n = base, 1
                    while aid in seen:
                        aid = base + "-" + str(n)
                        n += 1
                    alarm["id"] = aid
                    alarms.append(alarm)
                    _save_alarms(alarms)
                return self._send(200, json.dumps({"added": alarm["id"], "symbol": sym}, ensure_ascii=False))
            except Exception as e:
                traceback.print_exc()
                return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False))
        if u.path != "/api/journal":
            return self._send(404, json.dumps({"error": "not found"}))
        try:
            d = self._post_doc
            p = d.get("plan") or {}
            if not p:
                return self._send(200, json.dumps(
                    {"error": "پلنی برای ثبت نیست"}, ensure_ascii=False))
            # هشدارِ هم‌بستگی *پیش از* افزودن حساب می‌شود تا پوزیشنِ تازه با خودش
            # مقایسه نشود (جدولِ ضرایب در risk.py). خرابیِ این مرحله هرگز نباید
            # ثبتِ معامله را بشکند؛ پس در try/except و بی‌اثر روی مسیرِ اصلی.
            corr_before = None
            if RK is not None:
                try:
                    _sign = RK.dir_sign(p.get("direction"))
                    _day = RK.daily_state(_journal_rows(_JR_FILE) or [], _risk_settings())
                    corr_before = RK.correlation(str(d.get("symbol", "")), _sign,
                                                _day.get("open_positions"))
                except Exception:
                    corr_before = None
            # ساختِ آرگومان‌ها مثل namespace برای journal.cmd_add
            bias = d.get("bias_by_tf") or {}
            bias_txt = " · ".join(f"{k}={v}" for k, v in bias.items())
            tfs = d.get("timeframes") or []
            kz = d.get("killzone") or ""
            ns = argparse.Namespace(
                file=_JR_FILE,
                symbol=str(d.get("symbol", "")),
                direction="long" if "صعود" in str(p.get("direction", "")) else "short",
                session=kz,
                tf=str(d.get("entry_tf", "")),
                htf_bias=bias_txt,
                entry=str(p.get("entry", "")),
                sl=str(p.get("sl", "")),
                tp=str(p.get("tp", "")),
                rr=str(p.get("rr", "")),
                risk_pct=str((_risk_settings().get("risk_pct", 1.0))),
                setup=f"{d.get('style','')} · درجه {d.get('grade','')} · "
                      f"امتیاز {d.get('score','')}/{d.get('max_score','')}",
                poi=(p.get("poi") or ""),
                reason=(d.get("verdict") or "")[:300],
                status="open",
                result=None, exit=None, realized_r=None,
                mistake=None, lesson=None, notes="ثبت‌شده از اپلیکیشن pipfound",
                datetime=None,
            )
            out = _journal_add(ns)
            if corr_before is not None and not out.get("error"):
                # همین حالا که معامله ثبت شد، اگر با پوزیشن‌های بازِ قبلی
                # هم‌بسته/متضاد باشد گوشزد می‌شود (نشان در رابط).
                out["correlation"] = corr_before
            return self._send(200, json.dumps(out, ensure_ascii=False))
        except Exception as e:
            traceback.print_exc()
            return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False))


def main():
    global _ACCESS_TOKEN, _TLS_CERT, _TLS_KEY, _TLS_PORT, lan_open, CURRENT_PORT
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("PIPFOUND_PORT", "8787")))
    ap.add_argument("--host", default=os.environ.get("PIPFOUND_HOST", "127.0.0.1"),
                    help="127.0.0.1 = فقط همین دستگاه · 0.0.0.0 = باز برای LAN (برای نصب روی موبایل/دستگاه‌های دیگر)")
    ap.add_argument("--no-autorestart", action="store_true",
                    help="ری‌استارتِ خودکارِ «کدِ کهنه» را خاموش کن (پیش‌فرض: روشن)")
    ap.add_argument("--lan", action="store_true",
                    help="میان‌برِ میزبانیِ شبکه‌ی خانگی: host=0.0.0.0 + HTTPSِ خودگواهی‌شده + توکنِ دسترسی (اگر PIPFOUND_TOKEN ست نباشد یکی می‌سازد)")
    ap.add_argument("--token", default=os.environ.get("PIPFOUND_TOKEN", ""),
                    help="توکنِ دسترسی برای میزبانیِ LAN (بدونِ توکن، هر دستگاهِ داخلِ شبکه می‌تواند همه‌چیز را ببیند و ژورنال را بنویسد)")
    a = ap.parse_args()
    if a.lan:
        a.host = "0.0.0.0"
        if not a.token:
            import secrets
            a.token = secrets.token_urlsafe(12)
    _ACCESS_TOKEN = a.token
    CURRENT_PORT = a.port
    lan_open = (a.host == "0.0.0.0")
    if a.no_autorestart:
        _REV_WATCH["enabled"] = False
    # بدونِ -u خروجیِ ریدایرکتشده به فایل بافر می‌شود و لاگ‌ها (از جمله خطِ
    # ری‌استارت) دیر یا هرگز نمی‌رسند. پس خودِ اپ خط‌بافر می‌کند.
    try:
        if not sys.stdout.isatty():
            sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    # 🩺 نگهبانِ سلامتِ کد — پیش از سرو کردنِ صفحه
    _root = os.path.dirname(os.path.abspath(__file__))
    try:
        import selfcheck as SC
        _rep = SC.run_checks(_root)
        if _rep.get("ok"):
            SC.save_snapshot(_root, _rep)
            print("🩺 سلامتِ کد: ✅ تأیید شد (سینتکس + کلیدها)")
        else:
            print("🩺 سلامتِ کد: ❌ " + " | ".join(_rep.get("problems") or [])[:300])
            _healed = SC.guard(_root)
            if _healed.get("ok"):
                print("♻️ نسخه‌ی سالمِ قبلی برگردانده شد — سرور را دوباره اجرا کن (pipfound.app).")
            else:
                print("   ترمیمِ خودکار نتیجه نداد. بررسی: python3 selfcheck.py")
            return 2
    except Exception as _e:
        print(f"🩺 سلامتِ کد: بررسی نشد ({_e})")

    _moved = f" (+{_JR_MOVED} ردیفِ قدیمی)" if _JR_MOVED else ""
    print(f"   📓 دفترِ معاملات: {_JR_FILE}{_moved}  [{_JR_IMPL}]")
    if _REV_WATCH["enabled"]:
        threading.Thread(target=_rev_watch_worker, daemon=True).start()
        print("   ♻️ ری‌استارتِ خودکارِ کهنه: روشن (بررسیِ هر %.0f ثانیه، بدونِ قطعِ درخواستِ در جریان)"
              % _REV_WATCH["interval"])
    else:
        print("   ♻️ ری‌استارتِ خودکارِ کهنه: خاموش")
    srv = BoundedHTTPServer((a.host, a.port), Handler)
    CURRENT_PORT = srv.server_port
    a.port = srv.server_port
    url = f"http://{a.host}:{a.port}"
    # حالتِ LAN: HTTPSِ خودگواهی‌شده برای نصبِ PWA (سافاریِ iOS فقط روی https نصب می‌کند)
    if a.lan:
        try:
            import ssl as _ssl
            _TLS_CERT, _TLS_KEY = _make_self_signed_cert()
            _TLS_PORT = a.port
            ctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(_TLS_CERT, _TLS_KEY)
            srv.tls_context = ctx
            url = f"https://{a.host}:{a.port}  (گواهیِ خودگواهی‌شده — اولین باز، هشدارِ مرورگر را بپذیر)"
            # بوت‌استرپ: یک پورتِ HTTPِ محلی برای «راه‌اندازیِ اولیه» — توکن را بدونِ
            # قبولِ گواهی می‌شود وارد کرد، بعد بقیه از HTTPS می‌رود.
            try:
                bs = BoundedHTTPServer(("127.0.0.1", a.port + 1), Handler)
                threading.Thread(target=bs.serve_forever, daemon=True).start()
                print(f"   🚪 ورودِ آسان: http://127.0.0.1:{a.port + 1}  (فقط همین دستگاه — بعد از ورود، آدرسِ https را به دستگاه‌های دیگر بده)")
            except (OSError, OverflowError):
                pass
        except FileNotFoundError:
            print("⚠️ openssl پیدا نشد — بدونِ HTTPS ادامه می‌دهم (نصب روی سافاریِ iOS کار نمی‌کند)")
            _TLS_PORT = None
        except Exception as e:
            print(f"⚠️ HTTPS برپا نشد ({e}) — بدونِ TLS ادامه می‌دهم")
            _TLS_PORT = None
    start_alarm_worker()
    start_fund_alarm_worker()
    start_gap_watch_worker()
    start_autobackup_worker()
    # 🔥 پیش‌گرمِ بوت: تقویمِ اقتصادی و ستونِ Actual در پس‌زمینه — تا اولین کلیکِ
    # «فاندمنتال»/«تحلیل کن» بعد از هر بالا‌آوردن (یا ری‌استارتِ خودکارِ کد)
    # هزینهٔ شبکه را ندهد. خطا/نبودِ شبکه بی‌صدا نادیده گرفته می‌شود.
    _bg(_feed_warm)
    print(f"✅ pipfound روی {url} بالا آمد.")
    if a.lan:
        info = _install_info()
        print("   📲 نصب روی دستگاه‌های دیگر (همان Wi-Fi):")
        for ip in (info["lan"]["addresses"] or ["<ip-of-this-mac>"]):
            print(f"        {info['lan']['scheme']}://{ip}:{_TLS_PORT or a.port}")
        print(f"   🔑 توکنِ دسترسی: {a.token}")
        print("      (در هر دستگاه یک بار با ?token=… باز کن؛ بعد از آن کوکی به یاد می‌سپارد)")
    print("   نمادها: XAUUSD, XAGUSD, EURUSD, BTCUSDT, ... — Ctrl+C برای توقف.")
    print("   🔔 موتورِ آلارم فعال شد (بررسیِ هر ۹۰ ثانیه).")
    print("   📰 آلارمِ فاندمنتال فعال شد (هشدارِ ~۲۴ ساعت پیش از هر خبرِ پرتأثیر).")
    if _notify_muted():
        print("   🔕 نوتیفیکیشنِ دسکتاپ خفه است (PIPFOUND_NOTIFY=0) — حالتِ تست/هارنس.")
    if AB is not None:
        _abc = AB.load_settings()
        if _abc.get("enabled"):
            print(f"   📦 پشتیبانِ خودکار فعال شد (هر {_abc.get('interval_h')} ساعت · "
                  f"نگه‌داشتِ {_abc.get('keep')} نسخه در {AB.backup_dir()}).")
        else:
            print("   📦 پشتیبانِ خودکار خاموش است (از پنلِ «پشتیبان و انتقالِ داده» روشنش کن).")
    else:
        print("   📦 پشتیبانِ خودکار: ماژولِ autobackup بار نشد.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 خاموش شد.")
        srv.shutdown()
    finally:
        srv.server_close()


if __name__ == "__main__":
    sys.exit(main() or 0)
