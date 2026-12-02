# -*- coding: utf-8 -*-
"""
gateway.py — درگاه کارت‌به‌کارت (مبلغ یکتا + تایید خودکار از وب بلوبانک)
پنل مدیریت وب + API برای پذیرنده‌ها + صفحه‌ی پرداخت + وب‌هوک امضاشده

نصب:   pip install flask requests playwright waitress && playwright install chromium
اجرا:  python gateway.py   (پشت nginx با HTTPS؛ فقط یک پروسه!)
سرور باید ایرانی باشه و Chromium روش اجرا بشه.
"""
import hashlib, hmac, ipaddress, json, logging, os, queue, random, re, secrets, socket, sqlite3, threading, time
from datetime import datetime
from functools import wraps
from urllib.parse import urlparse, urlencode
from zoneinfo import ZoneInfo

import requests
from flask import Flask, request, session, redirect, jsonify, render_template, abort, Response, flash
from jinja2 import DictLoader
from werkzeug.middleware.proxy_fix import ProxyFix

# ============================ CONFIG (هاردکد) ============================
BASE_URL = "https://pay.example.com"       # آدرس عمومی درگاه (بدون / آخر)
HOST, PORT = "127.0.0.1", 8080
SECRET_KEY = "CHANGE-ME-random-long-string"
ADMIN_USER = "admin"
ADMIN_PASS = "CHANGE-ME-strong-password"
SITE_NAME = "درگاه کارت‌به‌کارت"

CARD_NUMBER = "6219-0000-0000-0000"
CARD_OWNER = "نام صاحب کارت"

EXPIRE_SEC = 900             # اعتبار پیش‌فرض پرداخت
GRACE_SEC = 300              # مهلت اضافه برای واریزهایی که دیر دیده می‌شن
SUFFIX_MAX = 999             # مبلغ یکتا = مبلغ + (۱ تا این عدد) تومان
SEEN_HOLD_SEC = 86400        # مبلغ واریزشده‌ی اخیر دوباره به کسی داده نمی‌شه
MIN_AMOUNT, MAX_AMOUNT = 10000, 50000000   # تومان

BLU_ENABLED = not os.environ.get("GW_NO_BLU")
BLU_USER, BLU_PASS = "username", "password"
BLU_URL = "https://app.blubank.com"
TX_URL = BLU_URL             # اگه صفحه‌ی تراکنش‌ها آدرس جدا داره
BLU_PROXY = None             # مثلا "http://127.0.0.1:8080"
PROFILE_DIR = "./blu_profile"    # نشست لاگین؛ مثل رمز محافظتش کن
CHECK_INTERVAL = 45
AMOUNT_IN_RIAL = True
INCOMING_RE = re.compile(r"دریافت|واریز|ورودی")
# سلکتورها — بعد از اولین اجرا با «اسکرین‌شات» و «ردیف‌ها» توی پنل تنظیم کن
SEL_USER = "input[type='text'], input[name='username']"
SEL_PASS = "input[type='password']"
SEL_SUBMIT = "button[type='submit']"
SEL_OTP = "input[autocomplete='one-time-code'], input[name='otp']"
SEL_OTP_SUBMIT = "button[type='submit']"
SEL_ROW = "[class*='transaction'], tr"

DB_FILE = "gateway.db"
TZ = ZoneInfo("Asia/Tehran")
WEBHOOK_RETRY = [10, 30, 60, 300, 1800, 21600]
WEBHOOK_MAX_ATTEMPTS = 12

# ---- override از config.json (نصب‌کننده و پنل ترمینال این فایل رو می‌سازن) ----
_CFG_PATH = os.environ.get("GW_CONFIG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"))
try:
    with open(_CFG_PATH, encoding="utf-8") as _f:
        _CFG = json.load(_f)
except FileNotFoundError:
    _CFG = {}
for _k, _v in _CFG.items():
    if _k in globals() and not _k.startswith("_"):
        if _k == "INCOMING_RE" and isinstance(_v, str):
            _v = re.compile(_v)
        elif _k == "TZ" and isinstance(_v, str):
            _v = ZoneInfo(_v)
        globals()[_k] = _v
BASE_URL = BASE_URL.rstrip("/")
# ========================================================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gw")
LOCK = threading.Lock()
FA = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

SCHEMA = """
CREATE TABLE IF NOT EXISTS merchants(
 id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, api_key TEXT UNIQUE, secret TEXT,
 callback_url TEXT, active INTEGER DEFAULT 1, created INTEGER);
CREATE TABLE IF NOT EXISTS payments(
 id TEXT PRIMARY KEY, merchant_id INTEGER, order_id TEXT, base INTEGER, pay INTEGER,
 status TEXT, created INTEGER, expires INTEGER, tx_id TEXT, paid_at INTEGER,
 callback_url TEXT, return_url TEXT, description TEXT);
CREATE INDEX IF NOT EXISTS ix_pay_status ON payments(status, pay);
CREATE INDEX IF NOT EXISTS ix_pay_merchant ON payments(merchant_id, order_id);
CREATE TABLE IF NOT EXISTS seen(tx_id TEXT PRIMARY KEY, amount INTEGER, ts INTEGER, matched TEXT);
CREATE TABLE IF NOT EXISTS webhooks(
 id INTEGER PRIMARY KEY AUTOINCREMENT, payment_id TEXT, url TEXT, secret TEXT, body TEXT,
 attempts INTEGER DEFAULT 0, next_try INTEGER, status TEXT DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


def db(sql, args=(), fetch=None):
    c = sqlite3.connect(DB_FILE, timeout=30)
    c.row_factory = sqlite3.Row
    try:
        cur = c.execute(sql, args)
        r = cur.fetchall() if fetch == "all" else cur.fetchone() if fetch == "one" else cur.lastrowid
        c.commit()
        return r
    finally:
        c.close()


def init_db():
    c = sqlite3.connect(DB_FILE)
    c.executescript(SCHEMA)
    c.execute("PRAGMA journal_mode=WAL")
    c.commit()
    c.close()


# ============================ منطق اصلی ============================
def safe_url(u):
    """جلوگیری از SSRF: فقط http(s) و IPهای عمومی"""
    try:
        p = urlparse(u)
        if p.scheme not in ("http", "https") or not p.hostname:
            return False
        for i in socket.getaddrinfo(p.hostname, None):
            ip = ipaddress.ip_address(i[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except Exception:
        return False


def create_payment(m, base, order_id, callback_url, return_url, expires_in, desc):
    with LOCK:
        now = int(time.time())
        used = {r["pay"] for r in db("SELECT pay FROM payments WHERE status='pending' AND expires+?>?",
                                     (GRACE_SEC, now), "all")}
        used |= {r["amount"] for r in db("SELECT amount FROM seen WHERE ts>?", (now - SEEN_HOLD_SEC,), "all")}
        cands = [base + k for k in range(1, SUFFIX_MAX + 1) if base + k not in used]
        if not cands:
            return None
        pay = random.choice(cands)
        pid = "pay_" + secrets.token_hex(8)
        db("INSERT INTO payments VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
           (pid, m["id"], order_id, base, pay, "pending", now, now + expires_in, None, None,
            callback_url, return_url, desc))
        return pid


def mark_paid(pid, tx_id):
    """باید داخل LOCK صدا زده بشه"""
    r = db("SELECT * FROM payments WHERE id=? AND status IN ('pending','expired')", (pid,), "one")
    if not r:
        return False
    now = int(time.time())
    db("UPDATE payments SET status='paid', tx_id=?, paid_at=? WHERE id=?", (tx_id, now, pid))
    m = db("SELECT * FROM merchants WHERE id=?", (r["merchant_id"],), "one")
    url = r["callback_url"] or (m["callback_url"] if m else None)
    if url and m:
        body = json.dumps({"event": "payment.paid", "payment_id": pid, "order_id": r["order_id"],
                           "amount": r["base"], "payable_amount": r["pay"], "tx_id": tx_id, "paid_at": now},
                          ensure_ascii=False, separators=(",", ":"))
        db("INSERT INTO webhooks(payment_id,url,secret,body,next_try) VALUES(?,?,?,?,?)",
           (pid, url, m["secret"], body, now))
    return True


def process_deposit(tx_id, amount):
    with LOCK:
        if db("SELECT 1 FROM seen WHERE tx_id=?", (tx_id,), "one"):
            return
        now = int(time.time())
        row = db("SELECT id FROM payments WHERE status='pending' AND pay=? AND expires+?>? "
                 "ORDER BY created LIMIT 1", (amount, GRACE_SEC, now), "one")
        db("INSERT INTO seen VALUES(?,?,?,?)", (tx_id, amount, now, row["id"] if row else None))
        if row:
            mark_paid(row["id"], tx_id)


def expire_old():
    db("UPDATE payments SET status='expired' WHERE status='pending' AND expires+?<=?",
       (GRACE_SEC, int(time.time())))


def webhook_loop():
    while True:
        try:
            for w in db("SELECT * FROM webhooks WHERE status='pending' AND next_try<=?",
                        (int(time.time()),), "all"):
                ok = False
                try:
                    if safe_url(w["url"]):
                        sig = hmac.new(w["secret"].encode(), w["body"].encode(), hashlib.sha256).hexdigest()
                        r = requests.post(w["url"], data=w["body"].encode(), timeout=10, allow_redirects=False,
                                          headers={"Content-Type": "application/json", "X-Signature": "sha256=" + sig})
                        ok = 200 <= r.status_code < 300
                except Exception:
                    pass
                att = w["attempts"] + 1
                if ok:
                    db("UPDATE webhooks SET status='done', attempts=? WHERE id=?", (att, w["id"]))
                elif att >= WEBHOOK_MAX_ATTEMPTS:
                    db("UPDATE webhooks SET status='failed', attempts=? WHERE id=?", (att, w["id"]))
                else:
                    nt = int(time.time()) + WEBHOOK_RETRY[min(att - 1, len(WEBHOOK_RETRY) - 1)]
                    db("UPDATE webhooks SET attempts=?, next_try=? WHERE id=?", (att, nt, w["id"]))
        except Exception:
            log.exception("webhook loop")
        time.sleep(5)


# ============================ بلوبانک ============================
def parse_row(text):
    if not INCOMING_RE.search(text):
        return None
    t = text.translate(FA)
    nums = [int(re.sub(r"\D", "", m)) for m in re.findall(r"\d[\d,٬،]*", t) if len(re.sub(r"\D", "", m)) >= 4]
    if not nums:
        return None
    return nums[0] // 10 if AMOUNT_IN_RIAL else nums[0]


class BluWorker(threading.Thread):
    """تمام کارهای Playwright فقط داخل همین thread انجام می‌شه."""

    def __init__(self):
        super().__init__(daemon=True)
        self.state, self.err = "starting", ""
        self.last_ok = 0
        self.otp_code = None
        self.cmds = queue.Queue()
        self.results = {}
        self.force = False
        self.page = None

    def call(self, kind, timeout=25):
        ev = threading.Event()
        self.cmds.put((kind, ev))
        ev.wait(timeout)
        return self.results.get(kind)

    def service(self):
        while not self.cmds.empty():
            kind, ev = self.cmds.get()
            try:
                if kind == "shot":
                    self.results["shot"] = self.page.screenshot()
                elif kind == "dump":
                    rows = [r.strip() for r in self.page.locator(SEL_ROW).all_inner_texts() if r.strip()]
                    self.results["dump"] = "\n---\n".join(
                        f"[{parse_row(r)}] " + r.replace("\n", " | ") for r in rows[:15]) or "ردیفی پیدا نشد"
                elif kind == "check":
                    self.force = True
            except Exception as e:
                self.results[kind] = None
                self.err = str(e)
            ev.set()

    def ensure_login(self):
        p = self.page
        p.goto(BLU_URL, wait_until="domcontentloaded")
        p.wait_for_timeout(3000)
        if p.locator(SEL_PASS).count() == 0:
            self.state = "ok"
            return
        p.locator(SEL_USER).first.fill(BLU_USER)
        p.locator(SEL_PASS).first.fill(BLU_PASS)
        p.locator(SEL_SUBMIT).first.click()
        p.wait_for_timeout(4000)
        if p.locator(SEL_OTP).count() > 0:
            self.state, self.otp_code = "otp_required", None
            for _ in range(180):
                self.service()
                if self.otp_code:
                    break
                time.sleep(1)
            if not self.otp_code:
                raise RuntimeError("کد OTP وارد نشد")
            p.locator(SEL_OTP).first.fill(self.otp_code)
            p.locator(SEL_OTP_SUBMIT).first.click()
            p.wait_for_timeout(4000)
        self.state = "ok" if p.locator(SEL_PASS).count() == 0 else "login_failed"
        if self.state != "ok":
            raise RuntimeError("لاگین ناموفق (یوزر/پسورد یا سلکتورها)")

    def cycle(self):
        self.ensure_login()
        p = self.page
        if TX_URL != BLU_URL:
            p.goto(TX_URL, wait_until="domcontentloaded")
        p.wait_for_timeout(3000)
        rows = [r.strip() for r in p.locator(SEL_ROW).all_inner_texts() if r.strip()]
        deps, cnt = [], {}
        for r in rows:
            amt = parse_row(r)
            if amt is None:
                continue
            h = hashlib.sha1(r.encode()).hexdigest()[:16]
            cnt[h] = cnt.get(h, 0) + 1
            deps.append((f"{h}-{cnt[h]}", amt))
        if not db("SELECT 1 FROM meta WHERE k='baseline'", fetch="one"):
            now = int(time.time())
            for tx, amt in deps:       # بار اول: واریزی‌های قدیمی فقط علامت می‌خورن
                db("INSERT OR IGNORE INTO seen VALUES(?,?,?,NULL)", (tx, amt, now - SEEN_HOLD_SEC - 1))
            db("INSERT INTO meta VALUES('baseline','1')")
        else:
            for tx, amt in reversed(deps):
                process_deposit(tx, amt)
        self.last_ok, self.err = int(time.time()), ""

    def run(self):
        from playwright.sync_api import sync_playwright
        last = 0
        with sync_playwright() as pw:
            kw = {"proxy": {"server": BLU_PROXY}} if BLU_PROXY else {}
            ctx = pw.chromium.launch_persistent_context(PROFILE_DIR, headless=True, locale="fa-IR", **kw)
            self.page = ctx.pages[0] if ctx.pages else ctx.new_page()
            while True:
                self.service()
                if self.force or time.time() - last >= CHECK_INTERVAL:
                    self.force = False
                    try:
                        expire_old()
                        self.cycle()
                    except Exception as e:
                        log.exception("blu cycle")
                        self.err = str(e)
                        if self.state == "ok":
                            self.state = "error"
                    last = time.time()
                time.sleep(1)


blu = BluWorker()


# ============================ Flask ============================
app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=BASE_URL.startswith("https"))
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
FAILS = {}


@app.template_filter("fmt")
def f_fmt(n):
    return f"{int(n or 0):,}"


@app.template_filter("dt")
def f_dt(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M") if ts else "-"


@app.context_processor
def ctx():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return {"csrf": session["csrf"], "site": SITE_NAME, "is_admin": bool(session.get("admin"))}


@app.before_request
def csrf_check():
    if request.path.startswith("/admin") and request.method == "POST" and request.endpoint != "login":
        if not hmac.compare_digest(request.form.get("csrf", ""), session.get("csrf", "x")):
            abort(400)


def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        if not session.get("admin"):
            return redirect("/admin/login")
        return f(*a, **k)
    return w


# ---------------- API پذیرنده ----------------
def err(msg, code=400):
    return jsonify({"ok": False, "error": msg}), code


def merchant():
    key = request.headers.get("X-API-Key") or (request.get_json(silent=True) or {}).get("api_key")
    return db("SELECT * FROM merchants WHERE api_key=? AND active=1", (key,), "one") if key else None


def pay_json(p):
    return {"id": p["id"], "order_id": p["order_id"], "amount": p["base"], "payable_amount": p["pay"],
            "status": p["status"], "card_number": CARD_NUMBER, "card_owner": CARD_OWNER,
            "expires_at": p["expires"], "paid_at": p["paid_at"], "tx_id": p["tx_id"],
            "pay_url": f"{BASE_URL}/pay/{p['id']}"}


@app.post("/api/v1/payments")
def api_create():
    m = merchant()
    if not m:
        return err("invalid api key", 401)
    d = request.get_json(silent=True) or {}
    try:
        amount = int(d.get("amount"))
        if str(d.get("unit", "toman")).lower() == "rial":
            if amount % 10:
                return err("rial amount must be multiple of 10")
            amount //= 10
    except (TypeError, ValueError):
        return err("amount is required (integer)")
    if not MIN_AMOUNT <= amount <= MAX_AMOUNT:
        return err(f"amount must be between {MIN_AMOUNT} and {MAX_AMOUNT} toman")
    order_id = str(d.get("order_id") or "")[:64] or None
    cb = d.get("callback_url") or None
    if cb and not safe_url(cb):
        return err("invalid callback_url")
    ret = d.get("return_url") or None
    if ret and urlparse(ret).scheme not in ("http", "https"):
        return err("invalid return_url")
    try:
        exp = max(120, min(int(d.get("expires_in", EXPIRE_SEC)), 3600))
    except (TypeError, ValueError):
        return err("invalid expires_in")
    now = int(time.time())
    if order_id:
        ex = db("SELECT * FROM payments WHERE merchant_id=? AND order_id=? ORDER BY created DESC LIMIT 1",
                (m["id"], order_id), "one")
        if ex and ex["status"] == "paid":
            return err("order already paid", 409)
        if ex and ex["status"] == "pending" and ex["expires"] > now:
            return jsonify({"ok": True, **pay_json(ex)})
    pid = create_payment(m, amount, order_id, cb, ret, exp, str(d.get("description") or "")[:200])
    if not pid:
        return err("capacity full, try again later", 503)
    return jsonify({"ok": True, **pay_json(db("SELECT * FROM payments WHERE id=?", (pid,), "one"))})


def own_payment(pid):
    m = merchant()
    if not m:
        return None, err("invalid api key", 401)
    p = db("SELECT * FROM payments WHERE id=? AND merchant_id=?", (pid, m["id"]), "one")
    return (p, None) if p else (None, err("not found", 404))


@app.get("/api/v1/payments/<pid>")
def api_get(pid):
    p, e = own_payment(pid)
    return e or jsonify({"ok": True, **pay_json(p)})


@app.post("/api/v1/payments/<pid>/cancel")
def api_cancel(pid):
    p, e = own_payment(pid)
    if e:
        return e
    with LOCK:
        db("UPDATE payments SET status='canceled' WHERE id=? AND status='pending'", (pid,))
    return jsonify({"ok": True, **pay_json(db("SELECT * FROM payments WHERE id=?", (pid,), "one"))})


# ---------------- صفحه‌ی پرداخت ----------------
@app.get("/pay/<pid>")
def pay_page(pid):
    p = db("SELECT p.*, m.name mname FROM payments p JOIN merchants m ON m.id=p.merchant_id WHERE p.id=?",
           (pid,), "one")
    if not p:
        abort(404)
    return render_template("pay.html", p=p, card=CARD_NUMBER, owner=CARD_OWNER)


@app.get("/pay/<pid>/status")
def pay_status(pid):
    p = db("SELECT * FROM payments WHERE id=?", (pid,), "one")
    if not p:
        abort(404)
    redirect_to = None
    if p["status"] == "paid" and p["return_url"]:
        sep = "&" if "?" in p["return_url"] else "?"
        redirect_to = p["return_url"] + sep + urlencode({"payment_id": p["id"], "order_id": p["order_id"] or "",
                                                         "status": "paid"})
    return jsonify({"status": p["status"], "remaining": max(0, p["expires"] - int(time.time())),
                    "redirect": redirect_to})


@app.get("/docs")
def docs():
    return render_template("docs.html")


@app.get("/")
def index():
    return redirect("/docs")


# ---------------- پنل ادمین ----------------
@app.route("/admin/login", methods=["GET", "POST"])
def login():
    ip = request.remote_addr
    fails = [t for t in FAILS.get(ip, []) if t > time.time() - 600]
    if request.method == "POST":
        if len(fails) >= 5:
            flash("تلاش زیاد؛ ۱۰ دقیقه بعد امتحان کن.")
        elif hmac.compare_digest(request.form.get("u", ""), ADMIN_USER) and \
                hmac.compare_digest(request.form.get("p", ""), ADMIN_PASS):
            session.clear()
            session["admin"] = True
            return redirect("/admin")
        else:
            fails.append(time.time())
            FAILS[ip] = fails
            flash("نام کاربری یا رمز اشتباه است.")
    return render_template("login.html")


@app.post("/admin/logout")
def logout():
    session.clear()
    return redirect("/admin/login")


@app.get("/admin")
@admin_required
def dash():
    day = int(datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    s = db("SELECT COUNT(*) c, COALESCE(SUM(base),0) s FROM payments WHERE status='paid' AND paid_at>=?",
           (day,), "one")
    st = {"paid_cnt": s["c"], "paid_sum": s["s"],
          "pending": db("SELECT COUNT(*) c FROM payments WHERE status='pending'", fetch="one")["c"],
          "merchants": db("SELECT COUNT(*) c FROM merchants", fetch="one")["c"],
          "orphans": db("SELECT COUNT(*) c FROM seen WHERE matched IS NULL AND ts>?", (int(time.time()) - 86400 * 7,),
                        "one")["c"],
          "hooks_failed": db("SELECT COUNT(*) c FROM webhooks WHERE status='failed'", fetch="one")["c"]}
    return render_template("dash.html", st=st, blu=blu, enabled=BLU_ENABLED, now=int(time.time()))


@app.post("/admin/blu/otp")
@admin_required
def blu_otp():
    blu.otp_code = request.form.get("code", "").strip().translate(FA)
    flash("کد ارسال شد.")
    return redirect("/admin")


@app.post("/admin/blu/check")
@admin_required
def blu_check():
    blu.cmds.put(("check", threading.Event()))
    flash("چک فوری درخواست شد.")
    return redirect("/admin")


@app.get("/admin/blu/shot")
@admin_required
def blu_shot():
    png = blu.call("shot")
    return Response(png, mimetype="image/png") if png else ("اسکرین‌شات در دسترس نیست", 503)


@app.get("/admin/blu/dump")
@admin_required
def blu_dump():
    t = blu.call("dump")
    return Response(t or "در دسترس نیست", mimetype="text/plain; charset=utf-8")


@app.get("/admin/payments")
@admin_required
def payments():
    st, mid = request.args.get("status", ""), request.args.get("m", "")
    try:
        page = max(1, int(request.args.get("p", 1)))
    except ValueError:
        page = 1
    rows = db("SELECT p.*, m.name mname FROM payments p LEFT JOIN merchants m ON m.id=p.merchant_id "
              "WHERE (?='' OR p.status=?) AND (?='' OR p.merchant_id=?) ORDER BY p.created DESC LIMIT 100 OFFSET ?",
              (st, st, mid, mid, (page - 1) * 100), "all")
    ms = db("SELECT id, name FROM merchants ORDER BY name", fetch="all")
    return render_template("payments.html", rows=rows, ms=ms, st=st, mid=mid, page=page)


@app.post("/admin/payments/<pid>/<act>")
@admin_required
def payment_act(pid, act):
    with LOCK:
        if act == "confirm":
            flash("تایید شد." if mark_paid(pid, "manual-" + secrets.token_hex(4)) else "قابل تایید نیست.")
        elif act == "cancel":
            db("UPDATE payments SET status='canceled' WHERE id=? AND status='pending'", (pid,))
            flash("لغو شد.")
    return redirect(request.referrer or "/admin/payments")


@app.get("/admin/deposits")
@admin_required
def deposits():
    rows = db("SELECT * FROM seen ORDER BY ts DESC LIMIT 200", fetch="all")
    return render_template("deposits.html", rows=rows)


@app.get("/admin/merchants")
@admin_required
def merchants():
    rows = db("SELECT m.*, (SELECT COUNT(*) FROM payments WHERE merchant_id=m.id AND status='paid') pc, "
              "(SELECT COALESCE(SUM(base),0) FROM payments WHERE merchant_id=m.id AND status='paid') ps "
              "FROM merchants m ORDER BY id DESC", fetch="all")
    return render_template("merchants.html", rows=rows)


@app.post("/admin/merchants/new")
@admin_required
def merchant_new():
    name, cb = request.form.get("name", "").strip(), request.form.get("callback_url", "").strip() or None
    if not name:
        flash("نام لازمه.")
    elif cb and not safe_url(cb):
        flash("آدرس وب‌هوک نامعتبره.")
    else:
        db("INSERT INTO merchants(name,api_key,secret,callback_url,created) VALUES(?,?,?,?,?)",
           (name, "gw_" + secrets.token_urlsafe(24), secrets.token_hex(24), cb, int(time.time())))
        flash("پذیرنده ساخته شد.")
    return redirect("/admin/merchants")


@app.post("/admin/merchants/<int:mid>/<act>")
@admin_required
def merchant_act(mid, act):
    if act == "toggle":
        db("UPDATE merchants SET active=1-active WHERE id=?", (mid,))
    elif act == "regen":
        db("UPDATE merchants SET api_key=?, secret=? WHERE id=?",
           ("gw_" + secrets.token_urlsafe(24), secrets.token_hex(24), mid))
        flash("کلید و secret جدید ساخته شد؛ قبلی‌ها باطل شدن.")
    elif act == "callback":
        cb = request.form.get("callback_url", "").strip() or None
        if cb and not safe_url(cb):
            flash("آدرس نامعتبره.")
        else:
            db("UPDATE merchants SET callback_url=? WHERE id=?", (cb, mid))
    return redirect("/admin/merchants")


# ============================ قالب‌ها ============================
BASE = """<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{% block title %}{{ site }}{% endblock %}</title>
<style>
:root{--bg:#f4f5f9;--card:#fff;--tx:#1b2030;--mut:#6a7186;--pri:#2563eb;--ok:#16a34a;--bad:#dc2626;--warn:#d97706;--bd:#e3e6ee}
@media(prefers-color-scheme:dark){:root{--bg:#0e111d;--card:#171b2c;--tx:#e8eaf3;--mut:#8d95ad;--bd:#2a3047}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.7 Vazirmatn,Tahoma,sans-serif}
a{color:var(--pri);text-decoration:none}.wrap{max-width:1100px;margin:0 auto;padding:16px}
nav{background:var(--card);border-bottom:1px solid var(--bd)}nav .wrap{display:flex;gap:16px;align-items:center;flex-wrap:wrap;padding:10px 16px}
nav b{margin-inline-end:auto}.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:16px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}.stat{font-size:22px;font-weight:700}.mut{color:var(--mut);font-size:13px}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{padding:8px;border-bottom:1px solid var(--bd);text-align:start;vertical-align:top}
.tw{overflow-x:auto}input,select,textarea{padding:8px 10px;border:1px solid var(--bd);border-radius:8px;background:var(--bg);color:var(--tx);font:inherit;max-width:100%}
button,.btn{background:var(--pri);color:#fff;border:0;border-radius:8px;padding:8px 14px;font:inherit;cursor:pointer;display:inline-block}
button.g{background:transparent;color:var(--pri);border:1px solid var(--bd)}button.r{background:var(--bad)}button.s{padding:3px 9px;font-size:12px}
.b{padding:2px 9px;border-radius:99px;font-size:12px;background:var(--bd)}.b.paid,.b.ok{background:#16a34a22;color:var(--ok)}
.b.pending,.b.otp_required{background:#d9770622;color:var(--warn)}.b.expired,.b.canceled,.b.error,.b.login_failed,.b.failed{background:#dc262622;color:var(--bad)}
.msg{background:#2563eb18;border:1px solid var(--pri);padding:8px 12px;border-radius:8px;margin-bottom:12px}
code,pre{direction:ltr;text-align:left;font-family:ui-monospace,Menlo,monospace;font-size:12.5px}pre{background:var(--bg);padding:12px;border-radius:8px;overflow-x:auto;white-space:pre}
form.i{display:inline}.ltr{direction:ltr;unicode-bidi:embed}
</style></head><body>
{% if is_admin %}<nav><div class="wrap"><b>{{ site }}</b><a href="/admin">داشبورد</a><a href="/admin/payments">پرداخت‌ها</a>
<a href="/admin/merchants">پذیرنده‌ها</a><a href="/admin/deposits">واریزها</a><a href="/docs">مستندات</a>
<form class="i" method="post" action="/admin/logout"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="g s">خروج</button></form></div></nav>{% endif %}
<div class="wrap">{% for m in get_flashed_messages() %}<div class="msg">{{ m }}</div>{% endfor %}{% block body %}{% endblock %}</div></body></html>"""

LOGIN = """{% extends 'base.html' %}{% block body %}<div class="card" style="max-width:360px;margin:60px auto">
<h3>ورود مدیر</h3><form method="post"><input type="hidden" name="csrf" value="{{ csrf }}">
<p><input name="u" placeholder="نام کاربری" style="width:100%" autofocus></p>
<p><input name="p" type="password" placeholder="رمز عبور" style="width:100%"></p><button style="width:100%">ورود</button></form></div>{% endblock %}"""

DASH = """{% extends 'base.html' %}{% block body %}
<div class="grid">
<div class="card"><div class="mut">پرداخت موفق امروز</div><div class="stat">{{ st.paid_cnt }}</div><div class="mut">{{ st.paid_sum|fmt }} تومان</div></div>
<div class="card"><div class="mut">پرداخت باز</div><div class="stat">{{ st.pending }}</div></div>
<div class="card"><div class="mut">پذیرنده‌ها</div><div class="stat">{{ st.merchants }}</div></div>
<div class="card"><div class="mut">واریز بدون سفارش (۷ روز)</div><div class="stat">{{ st.orphans }}</div></div>
<div class="card"><div class="mut">وب‌هوک ناموفق</div><div class="stat">{{ st.hooks_failed }}</div></div></div>
<div class="card"><h3>اتصال بلوبانک</h3>
{% if not enabled %}<p class="mut">غیرفعال است (BLU_ENABLED).</p>{% else %}
<p>وضعیت: <span class="b {{ blu.state }}">{{ blu.state }}</span>
{% if blu.last_ok %} · آخرین چک موفق: {{ blu.last_ok|dt }}{% endif %}</p>
{% if blu.err %}<p style="color:var(--bad)">{{ blu.err }}</p>{% endif %}
{% if blu.state == 'otp_required' %}<form method="post" action="/admin/blu/otp"><input type="hidden" name="csrf" value="{{ csrf }}">
<input name="code" class="ltr" placeholder="کد پیامکی بلو" autofocus> <button>ارسال کد</button></form><br>{% endif %}
<form class="i" method="post" action="/admin/blu/check"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="g">چک فوری</button></form>
<a class="btn g" href="/admin/blu/shot" target="_blank">اسکرین‌شات</a>
<a class="btn g" href="/admin/blu/dump" target="_blank">ردیف‌های خوانده‌شده</a>
<p class="mut">برای تنظیم سلکتورها (SEL_*) بالای فایل از این دو دکمه کمک بگیر.</p>{% endif %}</div>{% endblock %}"""

PAYMENTS = """{% extends 'base.html' %}{% block body %}<div class="card"><form method="get">
<select name="status"><option value="">همه وضعیت‌ها</option>{% for s in ['pending','paid','expired','canceled'] %}<option {{ 'selected' if s==st }}>{{ s }}</option>{% endfor %}</select>
<select name="m"><option value="">همه پذیرنده‌ها</option>{% for m in ms %}<option value="{{ m.id }}" {{ 'selected' if m.id|string==mid }}>{{ m.name }}</option>{% endfor %}</select>
<button>فیلتر</button></form></div>
<div class="card tw"><table><tr><th>شناسه</th><th>پذیرنده</th><th>سفارش</th><th>مبلغ</th><th>مبلغ واریزی</th><th>وضعیت</th><th>ساخت</th><th>پرداخت</th><th></th></tr>
{% for r in rows %}<tr><td><code>{{ r.id }}</code></td><td>{{ r.mname }}</td><td>{{ r.order_id or '-' }}</td><td>{{ r.base|fmt }}</td><td><b>{{ r.pay|fmt }}</b></td>
<td><span class="b {{ r.status }}">{{ r.status }}</span></td><td>{{ r.created|dt }}</td><td>{{ r.paid_at|dt }}</td><td>
{% if r.status in ['pending','expired'] %}<form class="i" method="post" action="/admin/payments/{{ r.id }}/confirm" onsubmit="return confirm('تایید دستی؟')"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="s">تایید</button></form>{% endif %}
{% if r.status == 'pending' %}<form class="i" method="post" action="/admin/payments/{{ r.id }}/cancel"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="s r">لغو</button></form>{% endif %}</td></tr>{% endfor %}</table>
<p>{% if page>1 %}<a href="?status={{ st }}&m={{ mid }}&p={{ page-1 }}">قبلی</a>{% endif %} {% if rows|length==100 %}<a href="?status={{ st }}&m={{ mid }}&p={{ page+1 }}">بعدی</a>{% endif %}</p></div>{% endblock %}"""

DEPOSITS = """{% extends 'base.html' %}{% block body %}<div class="card tw"><h3>واریزهای دیده‌شده در بلو</h3><table><tr><th>زمان</th><th>مبلغ (تومان)</th><th>سفارش مرتبط</th></tr>
{% for r in rows %}<tr><td>{{ r.ts|dt }}</td><td>{{ r.amount|fmt }}</td><td>{% if r.matched %}<code>{{ r.matched }}</code>{% else %}<span class="mut">بدون سفارش</span>{% endif %}</td></tr>{% endfor %}</table>
<p class="mut">اگه مشتری مبلغ رو اشتباه واریز کرده، از «پرداخت‌ها» سفارش رو دستی تایید کن.</p></div>{% endblock %}"""

MERCHANTS = """{% extends 'base.html' %}{% block body %}<div class="card"><h3>پذیرنده‌ی جدید</h3>
<form method="post" action="/admin/merchants/new"><input type="hidden" name="csrf" value="{{ csrf }}">
<input name="name" placeholder="نام"> <input name="callback_url" class="ltr" placeholder="وب‌هوک پیش‌فرض (اختیاری)" style="min-width:260px"> <button>ساخت</button></form></div>
{% for r in rows %}<div class="card"><b>{{ r.name }}</b> <span class="b {{ 'ok' if r.active else 'failed' }}">{{ 'فعال' if r.active else 'غیرفعال' }}</span>
<span class="mut"> · {{ r.pc }} پرداخت موفق · {{ r.ps|fmt }} تومان</span>
<p class="mut">API Key</p><pre>{{ r.api_key }}</pre><p class="mut">Webhook Secret</p><pre>{{ r.secret }}</pre>
<form class="i" method="post" action="/admin/merchants/{{ r.id }}/callback"><input type="hidden" name="csrf" value="{{ csrf }}">
<input name="callback_url" class="ltr" value="{{ r.callback_url or '' }}" placeholder="وب‌هوک پیش‌فرض" style="min-width:260px"> <button class="g s">ذخیره</button></form>
<form class="i" method="post" action="/admin/merchants/{{ r.id }}/toggle"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="g s">{{ 'غیرفعال' if r.active else 'فعال' }}‌سازی</button></form>
<form class="i" method="post" action="/admin/merchants/{{ r.id }}/regen" onsubmit="return confirm('کلید قبلی باطل می‌شه. مطمئنی؟')"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="r s">کلید جدید</button></form></div>{% endfor %}{% endblock %}"""

PAY = """{% extends 'base.html' %}{% block title %}پرداخت{% endblock %}{% block body %}
<div class="card" style="max-width:440px;margin:24px auto;text-align:center">
<div class="mut">پرداخت به {{ p.mname }}{% if p.description %} · {{ p.description }}{% endif %}</div>
<div id="live" {% if p.status != 'pending' %}style="display:none"{% endif %}>
<p>دقیقاً این مبلغ را کارت‌به‌کارت کنید:</p>
<div class="stat" style="font-size:30px">{{ p.pay|fmt }} <small>تومان</small></div>
<button class="g s" onclick="cp('{{ p.pay }}',this)">کپی مبلغ</button>
<p class="mut">مبلغ باید دقیقاً برابر همین عدد باشد، وگرنه تایید خودکار انجام نمی‌شود.</p><hr style="border:0;border-top:1px solid var(--bd)">
<div class="stat ltr" style="font-size:22px">{{ card }}</div><button class="g s" onclick="cp('{{ card|replace('-','') }}',this)">کپی شماره کارت</button>
<p>به نام {{ owner }}</p><p>زمان باقی‌مانده: <b id="t" class="ltr"></b></p><p class="mut">بعد از واریز این صفحه را باز نگه دارید؛ خودکار تایید می‌شود.</p></div>
<div id="res" style="display:none;font-size:18px;padding:20px"></div></div>
<script>
const ID={{ p.id|tojson }};let st={{ p.status|tojson }};
function cp(t,b){navigator.clipboard&&navigator.clipboard.writeText(t);b.textContent='کپی شد ✓'}
function show(s,red){document.getElementById('live').style.display='none';const r=document.getElementById('res');r.style.display='block';
r.innerHTML=s=='paid'?'<span style="color:var(--ok)">✅ پرداخت با موفقیت تایید شد</span>':'<span style="color:var(--bad)">'+(s=='expired'?'⏰ مهلت پرداخت تمام شد':'پرداخت لغو شد')+'</span>';
if(red)setTimeout(()=>location.href=red,2500)}
let rem=0;function tick(){const m=Math.floor(rem/60),s=rem%60;document.getElementById('t').textContent=m+':'+String(s).padStart(2,'0');if(rem>0)rem--}
async function poll(){try{const d=await (await fetch('/pay/'+ID+'/status')).json();rem=d.remaining;
if(d.status!='pending'){show(d.status,d.redirect);return}}catch(e){}setTimeout(poll,4000)}
if(st=='pending'){poll();setInterval(tick,1000)}else{show(st,null)}
</script>{% endblock %}"""

DOCS_TXT = """{% extends 'base.html' %}{% block title %}مستندات API{% endblock %}{% block body %}
<div class="card"><h2>مستندات API درگاه</h2>
<p>برای دریافت <b>API Key</b> و <b>Webhook Secret</b> با مدیر درگاه تماس بگیرید. همه درخواست‌ها باید از <b>بک‌اند</b> شما زده شود (نه مرورگر) و هدر <code>X-API-Key</code> داشته باشند.</p>
<h3>۱) ساخت پرداخت</h3>{% raw %}<pre>POST @@BASE@@/api/v1/payments
X-API-Key: gw_xxx
Content-Type: application/json

{"amount": 100000, "order_id": "order-42", "callback_url": "https://shop.com/hook",
 "return_url": "https://shop.com/thanks", "expires_in": 900, "description": "شارژ"}</pre>
<p>فیلد <code>amount</code> به تومان است (با <code>"unit":"rial"</code> ریال). فقط <code>amount</code> اجباری است. <code>callback_url</code> اگر نیاید از وب‌هوک پیش‌فرض شما استفاده می‌شود.</p>
<pre>{"ok": true, "id": "pay_9f3a...", "order_id": "order-42", "amount": 100000,
 "payable_amount": 100387, "status": "pending", "card_number": "6219-...",
 "expires_at": 1767000000, "pay_url": "@@BASE@@/pay/pay_9f3a..."}</pre>{% endraw %}
<p>مشتری را به <code>pay_url</code> بفرستید. <b>مبلغ واریزی مشتری <code>payable_amount</code> است</b>، ولی به شما <code>amount</code> اعتبار داده می‌شود. ارسال دوباره‌ی همان <code>order_id</code> تا قبل از انقضا، همان پرداخت را برمی‌گرداند.</p>
<h3>۲) وضعیت و لغو</h3>{% raw %}<pre>GET  @@BASE@@/api/v1/payments/{id}
POST @@BASE@@/api/v1/payments/{id}/cancel</pre>{% endraw %}
<p>وضعیت‌ها: <code>pending</code> · <code>paid</code> · <code>expired</code> · <code>canceled</code></p>
<h3>۳) وب‌هوک</h3><p>بعد از تایید، یک <code>POST</code> به <code>callback_url</code> می‌آید. پاسخ <code>2xx</code> یعنی دریافت شد؛ در غیر این صورت تا ۱۲ بار با فاصله‌ی افزایشی تکرار می‌شود (پس idempotent باشید).</p>
{% raw %}<pre>{"event":"payment.paid","payment_id":"pay_9f3a...","order_id":"order-42",
 "amount":100000,"payable_amount":100387,"tx_id":"...","paid_at":1767000300}</pre>
<p>امضا: هدر <code>X-Signature: sha256=&lt;hex&gt;</code> = HMAC-SHA256 بدنه‌ی خام با Webhook Secret شما.</p>
<pre># Python
import hmac, hashlib
def valid(raw_body: bytes, header: str, secret: str) -> bool:
    mac = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest("sha256=" + mac, header)

// PHP
$sig = 'sha256=' . hash_hmac('sha256', file_get_contents('php://input'), $secret);
if (!hash_equals($sig, $_SERVER['HTTP_X_SIGNATURE'] ?? '')) { http_response_code(403); exit; }</pre>{% endraw %}
<p class="mut">قبل از تحویل کالا حتماً امضا را بررسی کنید یا وضعیت را با GET بپرسید. پارامترهای <code>return_url</code> قابل جعل‌اند و برای تایید پرداخت کافی نیستند.</p></div>{% endblock %}"""
DOCS = DOCS_TXT.replace("@@BASE@@", BASE_URL)

app.jinja_loader = DictLoader({"base.html": BASE, "login.html": LOGIN, "dash.html": DASH, "payments.html": PAYMENTS,
                               "deposits.html": DEPOSITS, "merchants.html": MERCHANTS, "pay.html": PAY,
                               "docs.html": DOCS})


def boot():
    init_db()
    threading.Thread(target=webhook_loop, daemon=True).start()
    if BLU_ENABLED:
        blu.start()


if __name__ == "__main__":
    boot()
    try:
        from waitress import serve
        serve(app, host=HOST, port=PORT, threads=8)
    except ImportError:
        app.run(HOST, PORT, threaded=True)
