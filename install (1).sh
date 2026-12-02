#!/usr/bin/env bash
# =====================================================================
#  Card-to-card gateway - one-shot installer (Ubuntu / Debian)
#  Usage:  sudo bash install.sh
#          sudo bash install.sh --nginx-ssl   (only redo nginx + SSL)
#          sudo bash install.sh --chromium    (only (re)install Chromium)
#  Needs gateway.py next to this file (or set GW_RAW_URL below).
# =====================================================================
set -Eeuo pipefail

GW_RAW_URL="${GW_RAW_URL:-}"          # e.g. https://raw.githubusercontent.com/USER/REPO/main/gateway.py
APP_DIR="/opt/gateway"
SVC_USER="gateway"
SVC_NAME="gateway"
VENV="$APP_DIR/venv"
CFG="$APP_DIR/config.json"
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

C_B=$'\033[1m'; C_G=$'\033[32m'; C_R=$'\033[31m'; C_Y=$'\033[33m'; C_C=$'\033[36m'; C_N=$'\033[0m'
STEP=0; TOTAL=8
step()  { STEP=$((STEP+1)); echo; echo "${C_B}${C_C}[$STEP/$TOTAL] $*${C_N}"; }
ok()    { echo "  ${C_G}OK${C_N} $*"; }
warn()  { echo "  ${C_Y}!!${C_N} $*"; }
die()   { echo "${C_R}ERROR:${C_N} $*" >&2; exit 1; }
trap 'echo "${C_R}Failed at line $LINENO. Fix the problem and re-run: sudo bash install.sh${C_N}" >&2' ERR

[ "$(id -u)" -eq 0 ] || die "Run as root:  sudo bash install.sh"
if [ ! -t 0 ] && [ -r /dev/tty ]; then exec </dev/tty; fi

cfgget() { [ -f "$CFG" ] && python3 -c "import json,sys;print(json.load(open('$CFG')).get(sys.argv[1],''))" "$1" 2>/dev/null || true; }

ask() { # ask VAR "Label" "default" [secret]
  local var="$1" label="$2" def="${3:-}" secret="${4:-}" v shown="$3"
  [ -n "$secret" ] && [ -n "$def" ] && shown="******"
  if [ -n "$secret" ]; then read -r -s -p "  $label${shown:+ [$shown]}: " v; echo; else read -r -p "  $label${shown:+ [$shown]}: " v; fi
  printf -v "$var" '%s' "${v:-$def}"
}
yesno() { local a; read -r -p "  $1 [${2:-Y}/$([ "${2:-Y}" = Y ] && echo n || echo y)]: " a; a="${a:-${2:-Y}}"; [[ "$a" =~ ^[Yy] ]]; }
rand()  { python3 -c "import secrets,sys;print(secrets.token_urlsafe(int(sys.argv[1])))" "$1"; }

# ------------------------------------------------------------- nginx + SSL
do_nginx_ssl() {
  local base domain port email
  base="$(cfgget BASE_URL)"; port="$(cfgget PORT)"; port="${port:-8080}"; email="$(cfgget _EMAIL)"
  domain="$(python3 -c "from urllib.parse import urlparse;print(urlparse('$base').hostname or '')")"
  [ -n "$domain" ] || die "BASE_URL missing in $CFG"
  local server_name="$domain"
  [[ "$domain" =~ ^[0-9.]+$ ]] && server_name="_"
  cat > /etc/nginx/sites-available/$SVC_NAME <<NGX
server {
    listen 80;
    listen [::]:80;
    server_name $server_name;
    client_max_body_size 1m;
    location / {
        proxy_pass http://127.0.0.1:$port;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$remote_addr;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 60s;
    }
}
NGX
  ln -sf /etc/nginx/sites-available/$SVC_NAME /etc/nginx/sites-enabled/$SVC_NAME
  nginx -t
  systemctl enable --now nginx >/dev/null 2>&1 || true
  systemctl reload nginx
  ok "nginx site written for $domain"

  if [[ "$domain" =~ ^[0-9.]+$ ]]; then
    warn "BASE_URL is an IP address: HTTPS certificate skipped (Let's Encrypt needs a domain)."; return 0
  fi
  echo "  Requesting Let's Encrypt certificate for $domain ..."
  local args=(--nginx -d "$domain" --agree-tos --no-eff-email --redirect -n)
  if [ -n "$email" ]; then args+=(-m "$email"); else args+=(--register-unsafely-without-email); fi
  if certbot "${args[@]}"; then
    ok "SSL active. Auto-renewal is handled by the certbot systemd timer:"
    systemctl list-timers 2>/dev/null | grep -i certbot | sed 's/^/     /' || true
  else
    warn "Certificate was NOT issued. Common causes: DNS A-record of $domain doesn't point to this server, or port 80 is blocked."
    warn "Fix it, then run:  gw ssl   (the site works on http:// until then, but admin login needs https)"
  fi
}

if [ "${1:-}" = "--nginx-ssl" ]; then TOTAL=1; step "nginx + SSL"; do_nginx_ssl; exit 0; fi
if [ "${1:-}" = "--chromium" ]; then
  export PLAYWRIGHT_BROWSERS_PATH="$APP_DIR/browsers"
  "$VENV/bin/playwright" install --with-deps chromium && chown -R $SVC_USER:$SVC_USER "$APP_DIR/browsers"; exit 0
fi

# ------------------------------------------------------------- 1. preflight
step "Checking the server"
command -v apt-get >/dev/null || die "Only Debian/Ubuntu (apt) is supported."
. /etc/os-release 2>/dev/null || true
ok "OS: ${PRETTY_NAME:-unknown}"
SERVER_IP="$(curl -4 -fsS --max-time 6 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
ok "Server IP: ${SERVER_IP:-unknown}"
GW_SRC=""
if [ -f "$SELF_DIR/gateway.py" ]; then GW_SRC="$SELF_DIR/gateway.py"; ok "Found gateway.py next to installer"
elif [ -f "$APP_DIR/gateway.py" ]; then GW_SRC="$APP_DIR/gateway.py"; ok "Using existing $APP_DIR/gateway.py"
elif [ -n "$GW_RAW_URL" ]; then curl -fsSL "$GW_RAW_URL" -o /tmp/gateway.py && GW_SRC=/tmp/gateway.py && ok "Downloaded gateway.py"
else die "gateway.py not found next to install.sh. Put both files in the same folder."; fi

# ------------------------------------------------------------- 2. wizard
step "Settings (press Enter to accept the value in [brackets])"
echo "  ${C_B}-- Domain & admin --${C_N}"
cur_base="$(cfgget BASE_URL)"; cur_dom=""
[ -n "$cur_base" ] && cur_dom="$(python3 -c "from urllib.parse import urlparse;print(urlparse('$cur_base').hostname or '')")"
[ "$cur_dom" = "pay.example.com" ] && cur_dom=""
ask DOMAIN "Domain (A-record must point to $SERVER_IP; empty = use IP, no HTTPS)" "$cur_dom"
ask EMAIL  "Email for SSL certificate (expiry notices)" "$(cfgget _EMAIL)"
ask SITE_NAME "Site name" "$(cfgget SITE_NAME)"; SITE_NAME="${SITE_NAME:-Card Gateway}"
ask ADMIN_USER "Admin username" "$(cfgget ADMIN_USER)"; ADMIN_USER="${ADMIN_USER:-admin}"
def_pass="$(cfgget ADMIN_PASS)"; [ -n "$def_pass" ] && [ "$def_pass" != "CHANGE-ME-strong-password" ] || def_pass="$(rand 12)"
ask ADMIN_PASS "Admin password (Enter = keep/generated)" "$def_pass" secret
ask PORT "Internal app port" "$(cfgget PORT)"; PORT="${PORT:-8080}"
echo; echo "  ${C_B}-- Card shown to customers --${C_N}"
ask CARD_NUMBER "Card number (6219-xxxx-xxxx-xxxx)" "$(cfgget CARD_NUMBER)"
ask CARD_OWNER  "Card owner name" "$(cfgget CARD_OWNER)"
echo; echo "  ${C_B}-- Blu bank (auto-confirm). Use a separate low-balance account! --${C_N}"
if yesno "Enable Blu auto-confirm?" Y; then
  BLU_ENABLED=true
  ask BLU_USER "Blu username" "$(cfgget BLU_USER)"
  ask BLU_PASS "Blu password" "$(cfgget BLU_PASS)" secret
else BLU_ENABLED=false; BLU_USER=""; BLU_PASS=""; fi
echo; echo "  ${C_B}-- Optional: mirrors (for servers where downloads are blocked) --${C_N}"
ask PIP_MIRROR "pip index URL (empty = default)" ""
ask PW_HOST "Playwright download host (empty = default)" ""

step "Review"
echo "  Domain:      ${DOMAIN:-$SERVER_IP (http only)}"
echo "  Admin:       $ADMIN_USER / ******"
echo "  Card:        $CARD_NUMBER  ($CARD_OWNER)"
echo "  Blu enabled: $BLU_ENABLED   user: ${BLU_USER:-"-"}"
echo "  Install to:  $APP_DIR   service: $SVC_NAME   port: $PORT"
yesno "Start installation?" Y || die "Cancelled."
if [ -n "$DOMAIN" ]; then
  RES_IP="$(getent hosts "$DOMAIN" | awk '{print $1; exit}' || true)"
  if [ "$RES_IP" != "$SERVER_IP" ]; then
    warn "DNS: $DOMAIN -> ${RES_IP:-not resolving}, but this server is $SERVER_IP. SSL will fail until DNS is fixed."
    yesno "Continue anyway?" N || die "Fix the DNS A-record first, then re-run."
  else ok "DNS OK ($DOMAIN -> $RES_IP)"; fi
fi

# ------------------------------------------------------------- 4. packages
step "Installing system packages (apt)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y python3 python3-venv python3-pip nginx certbot python3-certbot-nginx curl sqlite3 openssl ca-certificates nano
ok "packages installed"

# ------------------------------------------------------------- 5. app
step "Creating app user, python venv and dependencies"
id "$SVC_USER" >/dev/null 2>&1 || useradd --system --home "$APP_DIR/data" --shell /usr/sbin/nologin "$SVC_USER"
mkdir -p "$APP_DIR/data" "$APP_DIR/browsers" "$APP_DIR/backups"
[ "$GW_SRC" = "$APP_DIR/gateway.py" ] || install -m 644 "$GW_SRC" "$APP_DIR/gateway.py"
[ "$SELF_DIR/install.sh" = "$APP_DIR/install.sh" ] || install -m 755 "${BASH_SOURCE[0]}" "$APP_DIR/install.sh"
[ -d "$VENV" ] || python3 -m venv "$VENV"
PIPARGS=(); [ -n "$PIP_MIRROR" ] && PIPARGS=(-i "$PIP_MIRROR")
"$VENV/bin/pip" install --upgrade pip "${PIPARGS[@]}" >/dev/null
"$VENV/bin/pip" install flask requests playwright waitress "${PIPARGS[@]}"
ok "python packages installed"
if [ "$BLU_ENABLED" = true ]; then
  echo "  Installing Chromium (large download, a few minutes) ..."
  export PLAYWRIGHT_BROWSERS_PATH="$APP_DIR/browsers"
  [ -n "$PW_HOST" ] && export PLAYWRIGHT_DOWNLOAD_HOST="$PW_HOST"
  "$VENV/bin/playwright" install --with-deps chromium || warn "Chromium install failed; retry later with: sudo bash $APP_DIR/install.sh --chromium"
fi

# ------------------------------------------------------------- 6. config + service
step "Writing config and systemd service"
if [ -n "$DOMAIN" ]; then BASE_URL="https://$DOMAIN"; else BASE_URL="http://$SERVER_IP"; fi
SECRET_KEY="$(cfgget SECRET_KEY)"; { [ -n "$SECRET_KEY" ] && [ "$SECRET_KEY" != "CHANGE-ME-random-long-string" ]; } || SECRET_KEY="$(rand 48)"
export GW_CFG="$CFG" GW_APP="$APP_DIR" BASE_URL SECRET_KEY SITE_NAME ADMIN_USER ADMIN_PASS PORT CARD_NUMBER CARD_OWNER BLU_ENABLED BLU_USER BLU_PASS EMAIL
python3 - <<'PY'
import json, os
p = os.environ["GW_CFG"]
try: c = json.load(open(p))
except Exception: c = {}
e = os.environ
c.update({
 "BASE_URL": e["BASE_URL"], "SECRET_KEY": e["SECRET_KEY"], "SITE_NAME": e["SITE_NAME"],
 "ADMIN_USER": e["ADMIN_USER"], "ADMIN_PASS": e["ADMIN_PASS"], "PORT": int(e["PORT"]), "HOST": "127.0.0.1",
 "CARD_NUMBER": e["CARD_NUMBER"], "CARD_OWNER": e["CARD_OWNER"],
 "BLU_ENABLED": e["BLU_ENABLED"] == "true", "BLU_USER": e["BLU_USER"], "BLU_PASS": e["BLU_PASS"],
 "DB_FILE": e["GW_APP"] + "/data/gateway.db", "PROFILE_DIR": e["GW_APP"] + "/data/blu_profile",
 "_EMAIL": e["EMAIL"],
})
json.dump(c, open(p, "w"), ensure_ascii=False, indent=2)
PY
chown -R "$SVC_USER:$SVC_USER" "$APP_DIR/data" "$APP_DIR/browsers" "$APP_DIR/backups" "$CFG"
chmod 600 "$CFG"; chmod 700 "$APP_DIR/data"
ok "config written: $CFG (chmod 600)"

cat > /etc/systemd/system/$SVC_NAME.service <<UNIT
[Unit]
Description=Card-to-card payment gateway
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
User=$SVC_USER
Group=$SVC_USER
WorkingDirectory=$APP_DIR/data
Environment=GW_CONFIG=$CFG
Environment=HOME=$APP_DIR/data
Environment=PLAYWRIGHT_BROWSERS_PATH=$APP_DIR/browsers
Environment=PYTHONUNBUFFERED=1
ExecStart=$VENV/bin/python $APP_DIR/gateway.py
Restart=always
RestartSec=5
TimeoutStopSec=20

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now $SVC_NAME
sleep 3
if systemctl is-active --quiet $SVC_NAME; then ok "service running"; else journalctl -u $SVC_NAME -n 30 --no-pager; die "service failed to start"; fi

# ------------------------------------------------------------- 7. nginx + ssl
step "nginx reverse proxy + automatic SSL"
do_nginx_ssl
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then ufw allow 'Nginx Full' >/dev/null && ok "ufw: opened 80/443"; fi

# ------------------------------------------------------------- 8. terminal panel
step "Installing the terminal panel (command: gw)"
cat > "$APP_DIR/gw_cli.py" <<'GW_CLI_EOF'
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gw - terminal control panel for the card-to-card gateway (stdlib only)."""
import getpass, http.client, json, os, re, shutil, sqlite3, subprocess, sys, time
from datetime import datetime
from urllib.parse import urlencode, urlparse

HOME = os.environ.get("GW_HOME", "/opt/gateway")
CFG_PATH = os.path.join(HOME, "config.json")
SERVICE = "gateway"
DEFAULTS = {"PORT": 8080, "DB_FILE": HOME + "/data/gateway.db", "PROFILE_DIR": HOME + "/data/blu_profile"}

# key, label, secret, kind(str|int|bool)
SETTINGS = [
    ("BASE_URL", "Public URL (https://domain)", False, "str"),
    ("SITE_NAME", "Site name", False, "str"),
    ("ADMIN_USER", "Admin username", False, "str"),
    ("ADMIN_PASS", "Admin password", True, "str"),
    ("CARD_NUMBER", "Card number", False, "str"),
    ("CARD_OWNER", "Card owner name", False, "str"),
    ("BLU_USER", "Blu username", False, "str"),
    ("BLU_PASS", "Blu password", True, "str"),
    ("BLU_URL", "Blu URL", False, "str"),
    ("TX_URL", "Blu transactions URL", False, "str"),
    ("BLU_PROXY", "Blu proxy (empty = none)", False, "str"),
    ("BLU_ENABLED", "Blu auto-confirm enabled (true/false)", False, "bool"),
    ("CHECK_INTERVAL", "Blu check interval (sec)", False, "int"),
    ("AMOUNT_IN_RIAL", "Blu amounts are in Rial (true/false)", False, "bool"),
    ("EXPIRE_SEC", "Payment expiry (sec)", False, "int"),
    ("GRACE_SEC", "Extra grace for late deposits (sec)", False, "int"),
    ("SUFFIX_MAX", "Unique amount suffix max (toman)", False, "int"),
    ("MIN_AMOUNT", "Min amount (toman)", False, "int"),
    ("MAX_AMOUNT", "Max amount (toman)", False, "int"),
    ("INCOMING_RE", "Regex for incoming rows", False, "str"),
    ("SEL_USER", "Selector: username input", False, "str"),
    ("SEL_PASS", "Selector: password input", False, "str"),
    ("SEL_SUBMIT", "Selector: login button", False, "str"),
    ("SEL_OTP", "Selector: OTP input", False, "str"),
    ("SEL_OTP_SUBMIT", "Selector: OTP button", False, "str"),
    ("SEL_ROW", "Selector: transaction rows", False, "str"),
]
SEL_KEYS = {"SEL_USER", "SEL_PASS", "SEL_SUBMIT", "SEL_OTP", "SEL_OTP_SUBMIT", "SEL_ROW", "INCOMING_RE"}

B, G, R, Y, D, N = "\033[1m", "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"
if not sys.stdout.isatty():
    B = G = R = Y = D = N = ""


# ---------------------------------------------------------------- helpers
def load_cfg():
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        sys.exit(f"{R}Config not found: {CFG_PATH} - run install.sh first.{N}")


def save_cfg(cfg):
    st = os.stat(CFG_PATH) if os.path.exists(CFG_PATH) else None
    tmp = CFG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    if st:
        os.chown(tmp, st.st_uid, st.st_gid)
    os.replace(tmp, CFG_PATH)


def get(cfg, k):
    return cfg.get(k, DEFAULTS.get(k))


def sh(cmd, check=False):
    r = subprocess.run(cmd, shell=True, text=True, capture_output=True)
    if check and r.returncode:
        print(R + (r.stderr or r.stdout) + N)
    return r


def ask(prompt, default=None, secret=False):
    d = f" [{'*' * 6 if secret and default else default}]" if default not in (None, "") else ""
    fn = getpass.getpass if secret else input
    v = fn(f"{prompt}{d}: ").strip()
    return v if v else (default if default is not None else "")


def yes(prompt, default=True):
    v = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not v else v in ("y", "yes")


def pause():
    input(f"\n{D}Enter to continue...{N}")


def fmt_ts(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"


def table(headers, rows):
    rows = [[str(c) for c in r] for r in rows]
    w = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    print(B + "  ".join(h.ljust(w[i]) for i, h in enumerate(headers)) + N)
    for r in rows:
        print("  ".join(c.ljust(w[i]) for i, c in enumerate(r)))
    if not rows:
        print(D + "(empty)" + N)


def query(cfg, sql, args=()):
    path = get(cfg, "DB_FILE")
    if not os.path.exists(path):
        return []
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


# ---------------------------------------------------------------- admin HTTP client
class Admin:
    """Logs in to the local web panel (no redirects, manual cookie: the cookie is Secure)."""

    def __init__(self, cfg):
        self.cfg, self.cookie, self.csrf = cfg, {}, ""
        self.host, self.port = "127.0.0.1", int(get(cfg, "PORT"))

    def req(self, method, path, data=None):
        c = http.client.HTTPConnection(self.host, self.port, timeout=40)
        h = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": urlparse(get(self.cfg, "BASE_URL")).netloc}
        if self.cookie:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookie.items())
        body = None
        if data is not None:
            body = urlencode(data)
            h["Content-Type"] = "application/x-www-form-urlencoded"
        c.request(method, path, body, h)
        r = c.getresponse()
        raw = r.read()
        for k, v in r.getheaders():
            if k.lower() == "set-cookie":
                nv = v.split(";")[0]
                if "=" in nv:
                    a, b = nv.split("=", 1)
                    self.cookie[a] = b
        return r.status, raw

    def login(self):
        try:
            self.req("GET", "/admin/login")
            s, _ = self.req("POST", "/admin/login", {"u": get(self.cfg, "ADMIN_USER"), "p": get(self.cfg, "ADMIN_PASS")})
            if s != 302:
                raise RuntimeError("login failed (wrong ADMIN_USER/ADMIN_PASS or rate-limited)")
            s, raw = self.req("GET", "/admin")
            m = re.search(r'name="csrf" value="([0-9a-f]+)"', raw.decode("utf-8", "ignore"))
            self.csrf = m.group(1) if m else ""
            self.dash = raw.decode("utf-8", "ignore")
        except (ConnectionError, OSError) as e:
            raise RuntimeError(f"service is not reachable on port {self.port} ({e}). Is it running?")
        return self

    def post(self, path, data=None):
        d = dict(data or {})
        d["csrf"] = self.csrf
        s, _ = self.req("POST", path, d)
        return s in (200, 302)

    def blu_state(self):
        t = self.dash
        i = t.find("اتصال بلوبانک")
        seg = t[i:] if i >= 0 else t
        m = re.search(r'<span class="b ([a-z_]+)">', seg)
        e = re.search(r'color:var\(--bad\)">([^<]+)<', seg)
        return (m.group(1) if m else "unknown"), (e.group(1) if e else "")


def admin():
    return Admin(load_cfg()).login()


# ---------------------------------------------------------------- screens
def svc(action):
    r = sh(f"systemctl {action} {SERVICE}")
    print((G + "done" + N) if r.returncode == 0 else R + (r.stderr or "failed") + N)


def status():
    cfg = load_cfg()
    act = sh(f"systemctl is-active {SERVICE}").stdout.strip()
    ng = sh("systemctl is-active nginx").stdout.strip()
    print(f"{B}Service{N}   {G if act == 'active' else R}{act}{N}    nginx: {G if ng == 'active' else R}{ng}{N}")
    base = get(cfg, "BASE_URL")
    print(f"{B}URL{N}       {base}   (admin: {base}/admin)")
    host = urlparse(base).hostname
    cert = f"/etc/letsencrypt/live/{host}/cert.pem"
    if os.path.exists(cert):
        end = sh(f"openssl x509 -enddate -noout -in {cert}").stdout.strip().replace("notAfter=", "")
        print(f"{B}SSL{N}       {G}active{N}, expires: {end}")
    else:
        print(f"{B}SSL{N}       {Y}no certificate (use SSL menu){N}")
    day = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    p = query(cfg, "SELECT COUNT(*) c, COALESCE(SUM(base),0) s FROM payments WHERE status='paid' AND paid_at>=?", (day,))
    pen = query(cfg, "SELECT COUNT(*) c FROM payments WHERE status='pending'")
    mer = query(cfg, "SELECT COUNT(*) c FROM merchants")
    if p:
        print(f"{B}Today{N}     paid: {p[0]['c']}  sum: {p[0]['s']:,} toman   pending: {pen[0]['c']}   merchants: {mer[0]['c']}")
    if act == "active":
        try:
            a = admin()
            st, er = a.blu_state()
            col = G if st == "ok" else Y if st in ("starting", "otp_required") else R
            print(f"{B}Blu{N}       {col}{st}{N} {er}")
            if st == "otp_required":
                print(f"{Y}  -> Blu needs an SMS code: use menu 'Blu bank' > Enter OTP{N}")
        except RuntimeError as e:
            print(f"{B}Blu{N}       {R}{e}{N}")


def merchants_menu():
    while True:
        cfg = load_cfg()
        rows = query(cfg, "SELECT m.*, (SELECT COUNT(*) FROM payments p WHERE p.merchant_id=m.id AND p.status='paid') pc FROM merchants m ORDER BY id")
        print(f"\n{B}Merchants{N}")
        table(["ID", "Name", "Active", "Paid", "Webhook"], [[r["id"], r["name"], "yes" if r["active"] else "no", r["pc"], r["callback_url"] or "-"] for r in rows])
        print("\n1) New   2) Show keys   3) Set default webhook   4) Enable/disable   5) Regenerate key   0) Back")
        c = input("> ").strip()
        try:
            if c == "0":
                return
            if c == "1":
                name = ask("Merchant name")
                cb = ask("Default webhook URL (optional)")
                if name:
                    ok = admin().post("/admin/merchants/new", {"name": name, "callback_url": cb})
                    print(G + "created" if ok else R + "failed (invalid webhook URL?)", N)
                    last = query(cfg, "SELECT * FROM merchants ORDER BY id DESC LIMIT 1")
                    if ok and last:
                        show_keys(last[0])
            elif c in ("2", "3", "4", "5"):
                mid = ask("Merchant ID")
                r = query(cfg, "SELECT * FROM merchants WHERE id=?", (mid,))
                if not r:
                    print(R + "not found" + N)
                    continue
                r = r[0]
                if c == "2":
                    show_keys(r)
                elif c == "3":
                    cb = ask("Webhook URL (empty to clear)", r["callback_url"] or "")
                    print(G + "saved" if admin().post(f"/admin/merchants/{mid}/callback", {"callback_url": cb}) else R + "failed (URL rejected?)", N)
                elif c == "4":
                    admin().post(f"/admin/merchants/{mid}/toggle")
                    print(G + "toggled" + N)
                elif c == "5" and yes("Old key will stop working. Continue?", False):
                    admin().post(f"/admin/merchants/{mid}/regen")
                    show_keys(query(cfg, "SELECT * FROM merchants WHERE id=?", (mid,))[0])
        except RuntimeError as e:
            print(R + str(e) + N)


def show_keys(r):
    print(f"\n{B}{r['name']}{N}\n  API Key:        {r['api_key']}\n  Webhook Secret: {r['secret']}")


def payments_menu():
    status_f = ""
    while True:
        cfg = load_cfg()
        sql = "SELECT p.*, m.name mname FROM payments p JOIN merchants m ON m.id=p.merchant_id"
        args = ()
        if status_f:
            sql += " WHERE p.status=?"
            args = (status_f,)
        rows = query(cfg, sql + " ORDER BY p.created DESC LIMIT 25", args)
        print(f"\n{B}Payments{N} (last 25, filter: {status_f or 'all'})")
        table(["ID", "Merchant", "Order", "Amount", "Pay", "Status", "Created"],
              [[r["id"], r["mname"], r["order_id"] or "-", f"{r['base']:,}", f"{r['pay']:,}", r["status"], fmt_ts(r["created"])] for r in rows])
        print("\n1) Filter   2) Manual confirm   3) Cancel   r) Refresh   0) Back")
        c = input("> ").strip()
        try:
            if c == "0":
                return
            if c == "1":
                status_f = ask("Status (pending/paid/expired/canceled, empty = all)")
            elif c in ("2", "3"):
                pid = ask("Payment ID")
                if c == "2" and yes(f"Mark {pid} as PAID and fire webhook?", False):
                    print(G + "ok" if admin().post(f"/admin/payments/{pid}/confirm") else R + "failed", N)
                elif c == "3":
                    print(G + "ok" if admin().post(f"/admin/payments/{pid}/cancel") else R + "failed", N)
        except RuntimeError as e:
            print(R + str(e) + N)


def deposits():
    rows = query(load_cfg(), "SELECT * FROM seen ORDER BY ts DESC LIMIT 30")
    table(["Time", "Amount (toman)", "Matched payment"], [[fmt_ts(r["ts"]), f"{r['amount']:,}", r["matched"] or "no order"] for r in rows])


def blu_menu():
    while True:
        try:
            a = admin()
        except RuntimeError as e:
            print(R + str(e) + N)
            return
        st, er = a.blu_state()
        print(f"\n{B}Blu bank{N}: {G if st == 'ok' else Y}{st}{N} {er}")
        print("1) Enter OTP code   2) Check now   3) Dump parsed rows   4) Save screenshot   5) Edit selectors   0) Back")
        c = input("> ").strip()
        try:
            if c == "0":
                return
            if c == "1":
                code = ask("SMS code")
                if code:
                    a.post("/admin/blu/otp", {"code": code})
                    print(G + "sent - wait ~10s then check status" + N)
            elif c == "2":
                a.post("/admin/blu/check")
                print(G + "check requested" + N)
            elif c == "3":
                s, raw = a.req("GET", "/admin/blu/dump")
                print(raw.decode("utf-8", "ignore"))
            elif c == "4":
                s, raw = a.req("GET", "/admin/blu/shot")
                if s == 200:
                    path = os.path.join(HOME, "blu_shot.png")
                    open(path, "wb").write(raw)
                    print(G + f"saved: {path}" + N + "\n(download: scp user@server:" + path + " .)")
                else:
                    print(R + "screenshot not available" + N)
            elif c == "5":
                settings_menu(only=SEL_KEYS)
        except RuntimeError as e:
            print(R + str(e) + N)


def settings_menu(only=None):
    items = [s for s in SETTINGS if not only or s[0] in only]
    changed = False
    while True:
        cfg = load_cfg()
        print(f"\n{B}Settings{N}  (number = edit, e = open config in nano, 0 = done)")
        for i, (k, label, secret, kind) in enumerate(items, 1):
            v = get(cfg, k)
            v = "******" if secret and v else ("" if v is None else v)
            print(f"{i:>3}) {label:<42} {D}{v}{N}")
        c = input("> ").strip()
        if c == "0":
            break
        if c == "e":
            os.system(f"${{EDITOR:-nano}} {CFG_PATH}")
            changed = True
            continue
        if not c.isdigit() or not 1 <= int(c) <= len(items):
            continue
        k, label, secret, kind = items[int(c) - 1]
        cur = get(cfg, k)
        raw = ask(label, str(cur) if cur not in (None,) else "", secret)
        try:
            val = int(raw) if kind == "int" else (raw.lower() in ("1", "true", "yes", "y")) if kind == "bool" else (raw or None if k == "BLU_PROXY" else raw)
            if k == "INCOMING_RE":
                re.compile(val)
        except (ValueError, re.error) as e:
            print(R + f"invalid: {e}" + N)
            continue
        cfg[k] = val
        save_cfg(cfg)
        changed = True
        print(G + "saved" + N)
        if k == "BASE_URL":
            print(Y + "Domain changed? Run SSL menu > 'Setup nginx + SSL' to apply it." + N)
    if changed and yes("Restart service to apply changes?"):
        svc("restart")


def ssl_menu():
    cfg = load_cfg()
    host = urlparse(get(cfg, "BASE_URL")).hostname
    print(f"\n{B}SSL / nginx{N}  domain: {host}\n1) Setup nginx + issue certificate   2) Renew now (dry-run test)   3) Certificate info   0) Back")
    c = input("> ").strip()
    if c == "1":
        email = ask("Email for Let's Encrypt", cfg.get("_EMAIL", ""))
        cfg["_EMAIL"] = email
        save_cfg(cfg)
        os.system(f"bash {HOME}/install.sh --nginx-ssl")
    elif c == "2":
        os.system("certbot renew --dry-run")
    elif c == "3":
        os.system("certbot certificates")
    pause()


def backup():
    cfg = load_cfg()
    d = os.path.join(HOME, "backups")
    os.makedirs(d, exist_ok=True)
    out = os.path.join(d, f"gateway-{datetime.now():%Y%m%d-%H%M%S}.db")
    src = sqlite3.connect(get(cfg, "DB_FILE"))
    dst = sqlite3.connect(out)
    src.backup(dst)
    dst.close()
    src.close()
    print(G + f"backup saved: {out}" + N)


def update_code():
    path = ask("Path to new gateway.py (or URL)")
    if not path:
        return
    tmp = "/tmp/gateway_new.py"
    if path.startswith("http"):
        r = sh(f"curl -fsSL '{path}' -o {tmp}")
        if r.returncode:
            return print(R + "download failed" + N)
    else:
        shutil.copy(path, tmp)
    if sh(f"python3 -m py_compile {tmp}").returncode:
        return print(R + "syntax error in the new file; aborted" + N)
    backup()
    shutil.copy(os.path.join(HOME, "gateway.py"), os.path.join(HOME, "gateway.py.bak"))
    shutil.copy(tmp, os.path.join(HOME, "gateway.py"))
    print(Y + "NOTE: a custom gateway.py needs the config.json loader block to honor this panel's settings." + N)
    svc("restart")


def uninstall():
    if input("Type DELETE to remove service, nginx site and /opt/gateway (database included): ").strip() != "DELETE":
        return print("aborted")
    host = urlparse(get(load_cfg(), "BASE_URL")).hostname
    sh(f"systemctl disable --now {SERVICE}; rm -f /etc/systemd/system/{SERVICE}.service; systemctl daemon-reload")
    sh(f"rm -f /etc/nginx/sites-enabled/{SERVICE} /etc/nginx/sites-available/{SERVICE}; systemctl reload nginx")
    sh(f"rm -rf {HOME} /usr/local/bin/gw")
    print(G + "removed. (certificate for " + str(host) + " kept; delete with: certbot delete)" + N)
    sys.exit(0)


def logs(follow=True):
    os.system(f"journalctl -u {SERVICE} -n 80 {'-f' if follow else '--no-pager'}")


def main_menu():
    while True:
        print(f"\n{B}=== Gateway control panel ==={N}")
        print(" 1) Status            6) Blu bank (OTP / selectors)")
        print(" 2) Merchants         7) Settings")
        print(" 3) Payments          8) SSL / nginx")
        print(" 4) Deposits          9) Logs (live, Ctrl+C to exit)")
        print(" 5) Start/Stop/Restart   b) Backup DB   u) Update gateway.py   x) Uninstall   0) Exit")
        c = input("> ").strip().lower()
        try:
            if c == "0":
                return
            elif c == "1":
                status(); pause()
            elif c == "2":
                merchants_menu()
            elif c == "3":
                payments_menu()
            elif c == "4":
                deposits(); pause()
            elif c == "5":
                a = ask("start / stop / restart", "restart")
                if a in ("start", "stop", "restart"):
                    svc(a)
            elif c == "6":
                blu_menu()
            elif c == "7":
                settings_menu()
            elif c == "8":
                ssl_menu()
            elif c == "9":
                try:
                    logs()
                except KeyboardInterrupt:
                    pass
            elif c == "b":
                backup(); pause()
            elif c == "u":
                update_code(); pause()
            elif c == "x":
                uninstall()
        except (KeyboardInterrupt, EOFError):
            print()
        except RuntimeError as e:
            print(R + str(e) + N); pause()


def main():
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", "-E", sys.executable] + sys.argv)
    a = sys.argv[1:]
    if not a:
        return main_menu()
    cmd = a[0]
    simple = {"status": status, "deposits": deposits, "backup": backup, "merchants": merchants_menu,
              "payments": payments_menu, "blu": blu_menu, "settings": settings_menu, "ssl": ssl_menu}
    if cmd in simple:
        simple[cmd]()
    elif cmd in ("start", "stop", "restart"):
        svc(cmd)
    elif cmd == "logs":
        logs()
    elif cmd == "otp" and len(a) > 1:
        print(G + "sent" + N if admin().post("/admin/blu/otp", {"code": a[1]}) else R + "failed" + N)
    else:
        print("usage: gw [status|restart|start|stop|logs|merchants|payments|deposits|blu|otp CODE|settings|ssl|backup]")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()

GW_CLI_EOF
chmod 755 "$APP_DIR/gw_cli.py"
cat > /usr/local/bin/gw <<WRAP
#!/usr/bin/env bash
exec $VENV/bin/python $APP_DIR/gw_cli.py "\$@"
WRAP
chmod 755 /usr/local/bin/gw
ok "type  gw  to open the panel"

echo
echo "${C_B}${C_G}==================== INSTALL COMPLETE ====================${C_N}"
echo "  Admin panel : $BASE_URL/admin"
echo "  Docs        : $BASE_URL/docs"
echo "  Admin login : $ADMIN_USER / $ADMIN_PASS"
echo "  Terminal    : gw"
echo
echo "  ${C_B}Next steps${C_N}"
echo "   1. Open ${C_B}gw${C_N} > Blu bank: if status is otp_required, enter the SMS code."
echo "   2. In Blu bank menu use 'Save screenshot' and 'Dump parsed rows', send me the output to fix SEL_* selectors."
echo "   3. gw > Merchants > New, give the API key/secret to your merchant."
echo "   Save the password above now; it is stored in $CFG (root-only)."
