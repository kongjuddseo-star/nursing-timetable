"""간호학과 시간표 배치 — 로그인한 사람만 쓰는 작은 웹 서버.

화면(static/app.html)이 시간표 계산을 모두 브라우저에서 하고,
서버는 로그인·계정과 시간표 데이터(저장본) 보관만 맡는다.
데이터는 DATA_DIR(Railway Volume, /data)의 SQLite 파일에 있다.
"""
import json
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Flask, g, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(BASE, "data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "timetable.db")
KST = timezone(timedelta(hours=9))
KEEP_VERSIONS = 200  # 저장본은 최근 200개까지 보관


def _secret_key():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    path = os.path.join(DATA_DIR, "secret_key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


app = Flask(__name__, static_folder=None)
app.secret_key = _secret_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("RAILWAY_ENVIRONMENT")),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    MAX_CONTENT_LENGTH=20 * 1024 * 1024,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, login_id TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  role TEXT NOT NULL, pw_hash TEXT NOT NULL, must_change INTEGER NOT NULL DEFAULT 1,
  init_pw INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS versions(
  id INTEGER PRIMARY KEY, state TEXT NOT NULL, saved_by TEXT NOT NULL, saved_at TEXT NOT NULL, note TEXT, term TEXT);
"""
FIRST_TERM = "2026-2"  # 학기 선택 기능 전에 저장한 데이터는 이 학기로 옮김


def term_label(term):
    y, h = term.split("-")
    return f"{y}학년도 {h}학기"


def valid_term(term):
    import re
    return bool(re.fullmatch(r"20\d\d-[12]", term or ""))


def migrate_state(st):
    """직원 의견(2026-12-01) 반영: 시뮬레이션실습은 4시간으로 배치(1~4 또는 6~9교시, 수·금)."""
    if st.get("schema", 1) >= 2:
        return st, False
    for c in st.get("courses", []):
        if "시뮬레이션실습" in c.get("name", "") and c.get("place") == "제외(배치 불필요)":
            c.update(place="배치", blocks="4", startAt=["1", "6"], days=c.get("days") or ["수", "금"],
                     weeks=c.get("weeks") or "1~" + str(st.get("settings", {}).get("weeks", 15)),
                     need=c.get("need") or "시뮬레이션실습실")
    st["schema"] = 2
    return st, True
ROLES = ("관리자", "직원")


def now():
    return datetime.now(KST).isoformat(timespec="seconds")


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=10)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def _close(_exc):
    con = g.pop("db", None)
    if con is not None:
        con.close()


def init_db():
    """처음 실행할 때 표를 만들고, 계정과 처음 시간표(seed_state.json)를 넣는다.

    INIT_ACCOUNTS = "아이디|직위|이름;아이디|직위|이름" (직위: 관리자 또는 직원)
    INIT_PASSWORD = 처음 비밀번호(모두 같음, 처음 로그인하면 각자 바꿈)
    RESET_PASSWORD_FOR = "아이디,아이디" → 그 계정 비밀번호를 INIT_PASSWORD로 한 번 초기화
    """
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.executescript(SCHEMA)
    cols = [r[1] for r in con.execute("PRAGMA table_info(versions)")]
    if "term" not in cols:
        con.execute("ALTER TABLE versions ADD COLUMN term TEXT")
    con.execute("UPDATE versions SET term=? WHERE term IS NULL", (FIRST_TERM,))
    pw = os.environ.get("INIT_PASSWORD")
    if con.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0 and pw:
        for part in (os.environ.get("INIT_ACCOUNTS") or "").split(";"):
            bits = [x.strip() for x in part.split("|")]
            if len(bits) != 3 or not bits[0]:
                continue
            login, role, name = bits
            role = role if role in ROLES else "직원"
            con.execute("INSERT OR IGNORE INTO users(login_id,name,role,pw_hash,must_change,init_pw,created_at) VALUES(?,?,?,?,1,1,?)",
                        (login, name, role, generate_password_hash(pw), now()))
    if pw:
        # 처음 비밀번호를 아직 안 바꾼 계정은 지금의 INIT_PASSWORD를 따른다
        for uid, h in con.execute("SELECT id,pw_hash FROM users WHERE init_pw=1").fetchall():
            if not check_password_hash(h, pw):
                con.execute("UPDATE users SET pw_hash=?,must_change=1 WHERE id=?", (generate_password_hash(pw), uid))
        reset = (os.environ.get("RESET_PASSWORD_FOR") or "").strip()
        marker = os.path.join(DATA_DIR, "reset_done")
        done = open(marker).read() if os.path.exists(marker) else ""
        if reset and reset != done:
            for login in [x.strip() for x in reset.split(",") if x.strip()]:
                con.execute("UPDATE users SET pw_hash=?,must_change=1,init_pw=1 WHERE login_id=?", (generate_password_hash(pw), login))
            with open(marker, "w") as f:
                f.write(reset)
    if con.execute("SELECT COUNT(*) FROM versions").fetchone()[0] == 0:
        seed = os.path.join(BASE, "seed_state.json")
        if os.path.exists(seed):
            with open(seed, encoding="utf-8") as f:
                con.execute("INSERT INTO versions(state,saved_by,saved_at,note,term) VALUES(?,?,?,?,?)",
                            (f.read(), "처음 데이터", now(), "2026-11-27 가안", FIRST_TERM))
    # 학기마다 최신 저장본을 새 형식으로 (한 번만)
    for (term,) in con.execute("SELECT DISTINCT term FROM versions").fetchall():
        row = con.execute("SELECT state FROM versions WHERE term=? ORDER BY id DESC LIMIT 1", (term,)).fetchone()
        st, changed = migrate_state(json.loads(row[0]))
        if changed:
            con.execute("INSERT INTO versions(state,saved_by,saved_at,note,term) VALUES(?,?,?,?,?)",
                        (json.dumps(st, ensure_ascii=False), "자동 변환", now(), "직원 의견 반영(시뮬레이션 4시간 배치) — 자동 배치를 다시 실행하세요", term))
    con.commit()
    con.close()


init_db()


def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    return db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def login_required(api=False):
    def deco(f):
        @wraps(f)
        def wrapper(*a, **kw):
            u = current_user()
            if not u:
                return (jsonify(error="login"), 401) if api else redirect(url_for("login_page"))
            if u["must_change"] and not api and request.endpoint not in ("account", "account_post", "logout"):
                return redirect(url_for("account"))
            if u["must_change"] and api:
                return jsonify(error="password"), 403
            g.user = u
            return f(*a, **kw)
        return wrapper
    return deco


@app.after_request
def _headers(resp):
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    if request.path.startswith("/api/") or request.path == "/":
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/healthz")
def healthz():
    return "ok"


# ---------- 로그인 ----------
@app.get("/login")
def login_page():
    return render_template("login.html", error=None)


_fails = {}


@app.post("/login")
def login_post():
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    t, n = _fails.get(ip, (datetime.now(), 0))
    if n >= 10 and datetime.now() - t < timedelta(minutes=10):
        return render_template("login.html", error="여러 번 틀렸습니다. 10분 뒤에 다시 해 주세요."), 429
    login = (request.form.get("login_id") or "").strip()
    pw = request.form.get("password") or ""
    u = db().execute("SELECT * FROM users WHERE login_id=?", (login,)).fetchone()
    if not u or not check_password_hash(u["pw_hash"], pw):
        _fails[ip] = (datetime.now(), n + 1)
        return render_template("login.html", error="아이디 또는 비밀번호가 맞지 않습니다."), 401
    _fails.pop(ip, None)
    session.clear()
    session.permanent = True
    session["uid"] = u["id"]
    return redirect(url_for("account") if u["must_change"] else url_for("index"))


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login_page"))


# ---------- 계정 ----------
def _users():
    return db().execute("SELECT id,login_id,name,role,must_change,created_at FROM users ORDER BY id").fetchall()


@app.get("/account")
@login_required()
def account():
    return render_template("account.html", me=g.user, users=_users() if g.user["role"] == "관리자" else [], msg=None, err=None, roles=ROLES)


@app.post("/account")
@login_required()
def account_post():
    me, f, con = g.user, request.form, db()
    action = f.get("action")
    msg = err = None
    if action == "password":
        cur, new, new2 = f.get("current") or "", f.get("new") or "", f.get("new2") or ""
        if not check_password_hash(me["pw_hash"], cur):
            err = "지금 비밀번호가 맞지 않습니다."
        elif len(new) < 8:
            err = "새 비밀번호는 8자 이상이어야 합니다."
        elif new != new2:
            err = "새 비밀번호 두 칸이 다릅니다."
        elif new == cur:
            err = "지금과 다른 비밀번호를 정해 주세요."
        else:
            con.execute("UPDATE users SET pw_hash=?,must_change=0,init_pw=0 WHERE id=?", (generate_password_hash(new), me["id"]))
            con.commit()
            return redirect(url_for("index"))
    elif me["must_change"]:
        err = "먼저 비밀번호를 바꿔 주세요."
    elif me["role"] != "관리자":
        err = "계정 관리는 관리자만 할 수 있습니다."
    elif action == "add":
        login, name, role, pw = (f.get("login_id") or "").strip(), (f.get("name") or "").strip(), f.get("role"), f.get("password") or ""
        if not login or not name or len(pw) < 8:
            err = "아이디·이름을 적고, 처음 비밀번호는 8자 이상으로 해 주세요."
        elif con.execute("SELECT 1 FROM users WHERE login_id=?", (login,)).fetchone():
            err = "이미 있는 아이디입니다."
        else:
            con.execute("INSERT INTO users(login_id,name,role,pw_hash,must_change,created_at) VALUES(?,?,?,?,1,?)",
                        (login, name, role if role in ROLES else "직원", generate_password_hash(pw), now()))
            con.commit()
            msg = f"{name} 계정을 만들었습니다. 처음 로그인하면 비밀번호를 바꾸게 됩니다."
    elif action in ("reset", "delete", "rename"):
        uid = int(f.get("uid") or 0)
        u = con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not u:
            err = "계정을 찾을 수 없습니다."
        elif action == "delete":
            if u["id"] == me["id"]:
                err = "자기 계정은 지울 수 없습니다."
            else:
                con.execute("DELETE FROM users WHERE id=?", (uid,))
                con.commit()
                msg = f"{u['name']} 계정을 지웠습니다."
        elif action == "reset":
            pw = f.get("password") or ""
            if len(pw) < 8:
                err = "임시 비밀번호는 8자 이상이어야 합니다."
            else:
                con.execute("UPDATE users SET pw_hash=?,must_change=1 WHERE id=?", (generate_password_hash(pw), uid))
                con.commit()
                msg = f"{u['name']} 계정 비밀번호를 초기화했습니다. 다음 로그인 때 바꾸게 됩니다."
        else:
            name, role = (f.get("name") or "").strip(), f.get("role")
            if not name:
                err = "이름을 적어 주세요."
            elif u["id"] == me["id"] and role != "관리자":
                err = "자기 계정의 관리자 권한은 뺄 수 없습니다."
            else:
                con.execute("UPDATE users SET name=?,role=? WHERE id=?", (name, role if role in ROLES else "직원", uid))
                con.commit()
                msg = "고쳤습니다."
    me = con.execute("SELECT * FROM users WHERE id=?", (me["id"],)).fetchone()
    return render_template("account.html", me=me, users=_users() if me["role"] == "관리자" else [], msg=msg, err=err, roles=ROLES)


# ---------- 화면과 데이터 ----------
@app.get("/")
@login_required()
def index():
    return send_from_directory(os.path.join(BASE, "static"), "app.html")


@app.get("/api/me")
@login_required(api=True)
def api_me():
    t = session.get("term")
    return jsonify(login_id=g.user["login_id"], name=g.user["name"], role=g.user["role"], term=t, termLabel=term_label(t) if t else None)


@app.get("/api/terms")
@login_required(api=True)
def api_terms():
    rows = db().execute("""SELECT v.term, v.saved_at, v.saved_by FROM versions v
        JOIN (SELECT term, MAX(id) mid FROM versions GROUP BY term) m ON v.id = m.mid ORDER BY v.term DESC""").fetchall()
    return jsonify([dict(term=r["term"], label=term_label(r["term"]), savedAt=r["saved_at"], savedBy=r["saved_by"]) for r in rows])


@app.post("/api/term")
@login_required(api=True)
def api_pick_term():
    t = (request.get_json(silent=True) or {}).get("term")
    if t is None:
        session.pop("term", None)
        return jsonify(ok=True)
    if not valid_term(t) or not db().execute("SELECT 1 FROM versions WHERE term=?", (t,)).fetchone():
        return jsonify(error="none"), 404
    session["term"] = t
    return jsonify(ok=True)


COPY_BASE = ("settings", "classes", "profs", "conds", "rooms", "blocked", "rules", "ruleOpts", "extra")
COPY_ALL = COPY_BASE + ("courses", "team", "online")


@app.post("/api/terms")
@login_required(api=True)
def api_new_term():
    b = request.get_json(silent=True) or {}
    t, src, mode = b.get("term"), b.get("copyFrom"), b.get("mode", "base")
    con = db()
    if not valid_term(t):
        return jsonify(error="bad"), 400
    if con.execute("SELECT 1 FROM versions WHERE term=?", (t,)).fetchone():
        return jsonify(error="exists"), 409
    base = con.execute("SELECT state FROM versions WHERE term=? ORDER BY id DESC LIMIT 1", (src,)).fetchone() if src else None
    old = json.loads(base["state"]) if base else json.loads(con.execute("SELECT state FROM versions ORDER BY id DESC LIMIT 1").fetchone()["state"])
    keys = COPY_ALL if mode == "all" else (COPY_BASE if mode == "base" else ("settings", "classes", "ruleOpts"))
    st = {k: old.get(k) for k in keys if k in old}
    for k in ("courses", "team", "online", "extra", "profs", "conds", "rooms", "blocked", "rules", "classes"):
        st.setdefault(k, [])
    st["settings"] = dict(old.get("settings", {}), semester=term_label(t))
    st.update(locked={}, result=None, schema=2)
    note = f"새 학기 — {term_label(src) if base else '기본'}에서 " + {"all": "전부", "base": "교수·강의실·설정"}.get(mode, "설정만") + " 가져옴"
    con.execute("INSERT INTO versions(state,saved_by,saved_at,note,term) VALUES(?,?,?,?,?)",
                (json.dumps(st, ensure_ascii=False), g.user["name"], now(), note, t))
    con.commit()
    session["term"] = t
    return jsonify(ok=True)


def _term():
    return session.get("term")


def _latest():
    return db().execute("SELECT * FROM versions WHERE term=? ORDER BY id DESC LIMIT 1", (_term(),)).fetchone()


@app.get("/api/state")
@login_required(api=True)
def api_state():
    v = _latest()
    if not v:
        return jsonify(error="term"), 409
    state = json.loads(v["state"])
    state["savedAt"] = v["saved_at"]
    return jsonify(state=state, version=v["id"], savedBy=v["saved_by"], savedAt=v["saved_at"], term=_term(), termLabel=term_label(_term()))


@app.put("/api/state")
@login_required(api=True)
def api_save():
    body = request.get_json(silent=True) or {}
    state = body.get("state")
    if not _term():
        return jsonify(error="term"), 409
    if not isinstance(state, dict) or "courses" not in state:
        return jsonify(error="bad"), 400
    con = db()
    con.execute("BEGIN IMMEDIATE")
    v = _latest()
    if body.get("base") is not None and v and int(body["base"]) != v["id"]:
        con.rollback()
        return jsonify(error="conflict", savedBy=v["saved_by"], savedAt=v["saved_at"]), 409
    t = now()
    state["savedAt"] = t
    cur = con.execute("INSERT INTO versions(state,saved_by,saved_at,term) VALUES(?,?,?,?)",
                      (json.dumps(state, ensure_ascii=False), g.user["name"], t, _term()))
    con.execute("DELETE FROM versions WHERE term=? AND id NOT IN (SELECT id FROM versions WHERE term=? ORDER BY id DESC LIMIT ?)", (_term(), _term(), KEEP_VERSIONS))
    con.commit()
    return jsonify(version=cur.lastrowid, savedAt=t)


@app.get("/api/versions")
@login_required(api=True)
def api_versions():
    rows = db().execute("SELECT id,saved_by,saved_at,note FROM versions WHERE term=? ORDER BY id DESC LIMIT 50", (_term(),)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/versions/<int:vid>/restore")
@login_required(api=True)
def api_restore(vid):
    con = db()
    v = con.execute("SELECT * FROM versions WHERE id=? AND term=?", (vid, _term())).fetchone()
    if not v:
        return jsonify(error="none"), 404
    t = now()
    cur = con.execute("INSERT INTO versions(state,saved_by,saved_at,note,term) VALUES(?,?,?,?,?)",
                      (v["state"], g.user["name"], t, f"{v['saved_at']} 저장본으로 되돌림", _term()))
    con.commit()
    return jsonify(version=cur.lastrowid)
