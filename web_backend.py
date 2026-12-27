import os
import re
import json
import time
import sqlite3
import secrets
import string
import threading
import subprocess
import sys
import requests
from pathlib import Path
from datetime import datetime
from functools import wraps

from flask import Flask, request, jsonify, session, redirect, render_template
from flask_socketio import SocketIO, join_room

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DIABLO_DATA_DIR", BASE_DIR / "data")).resolve()
USERS_DIR = DATA_DIR / "users"
DB_PATH = DATA_DIR / "users.db"
DATA_DIR.mkdir(parents=True, exist_ok=True)
USERS_DIR.mkdir(parents=True, exist_ok=True)

def persistent_secret():
    configured = os.environ.get("SECRET_KEY")
    if configured:
        return configured
    path = DATA_DIR / "secret_key.txt"
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    value = secrets.token_hex(48)
    path.write_text(value, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return value


app = Flask(__name__, template_folder=str(BASE_DIR / "templates"))
app.config.update(
    SECRET_KEY=persistent_secret(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 7,
)
socketio = SocketIO(app, cors_allowed_origins=[], async_mode="threading", logger=False, engineio_logger=False)

processes = {}
process_lock = threading.RLock()
monitor_started = False


def db():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    return con


def now_text():
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          username TEXT NOT NULL UNIQUE COLLATE NOCASE,
          password_hash TEXT NOT NULL,
          role TEXT NOT NULL DEFAULT 'user',
          credits INTEGER NOT NULL DEFAULT 4,
          device_hash TEXT UNIQUE,
          bot_name TEXT DEFAULT '',
          remaining_seconds INTEGER NOT NULL DEFAULT 0,
          expires_at REAL NOT NULL DEFAULT 0,
          started_at REAL NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS logs(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER NOT NULL,
          message TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_logs_user ON logs(user_id,id);
        CREATE TABLE IF NOT EXISTS coupons(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          code TEXT NOT NULL UNIQUE,
          credits INTEGER NOT NULL,
          max_uses INTEGER NOT NULL DEFAULT 1,
          used_count INTEGER NOT NULL DEFAULT 0,
          active INTEGER NOT NULL DEFAULT 1,
          redeemed_by TEXT DEFAULT '',
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS audits(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          admin_user TEXT NOT NULL,
          target_user_id INTEGER NOT NULL,
          username TEXT DEFAULT '',
          amount INTEGER NOT NULL DEFAULT 0,
          note TEXT DEFAULT '',
          created_at TEXT NOT NULL
        );
        """)
        con.commit()


def ensure_admin():
    username = os.environ.get("ADMIN_USERNAME", "diablo").strip() or "diablo"
    password = os.environ.get("ADMIN_PASSWORD")
    cred_file = DATA_DIR / "admin_credentials.txt"
    if not password:
        if cred_file.exists():
            try:
                values = dict(line.split("=", 1) for line in cred_file.read_text().splitlines() if "=" in line)
                username = values.get("admin_username", username)
                password = values.get("admin_password", "")
            except Exception:
                password = ""
        if not password:
            password = secrets.token_urlsafe(18)
            cred_file.write_text(f"admin_username={username}\nadmin_password={password}\n", encoding="utf-8")
            try:
                os.chmod(cred_file, 0o600)
            except OSError:
                pass
            print(f"[DIABLO ADMIN] First-run login: username={username} password={password}", flush=True)
    from werkzeug.security import generate_password_hash
    with db() as con:
        row = con.execute("SELECT id FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone()
        if row:
            con.execute("UPDATE users SET role='admin', password_hash=? WHERE id=?",
                        (generate_password_hash(password), row["id"]))
        else:
            con.execute(
                "INSERT INTO users(username,password_hash,role,credits,created_at) VALUES(?,?,?,?,?)",
                (username, generate_password_hash(password), "admin", 0, now_text())
            )
        con.commit()


def user_dir(user_id):
    path = USERS_DIR / str(int(user_id))
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def account_file(user_id):
    return user_dir(user_id) / "bot.txt"


def read_account(user_id):
    path = account_file(user_id)
    if not path.exists():
        return None
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip().lower()] = value.strip()
    uid = values.get("bot_uid", "")
    password = values.get("bot_password", "")
    if not uid or not password:
        return None
    return {"bot_uid": uid, "bot_password": password}


def write_account(user_id, uid, password, name="DIABLO BOT"):
    uid = str(uid or "").strip()
    # Do not trim a supplied password: spaces may be part of the credential.
    password = "" if password is None else str(password)
    if not uid.isdigit() or not password or not password.strip() or len(password) > 512:
        raise ValueError("Enter a valid numeric bot UID and a non-empty bot password.")
    target_id = int(user_id)
    for folder in USERS_DIR.iterdir():
        if folder.is_dir() and folder.name.isdigit() and int(folder.name) != target_id:
            other = read_account(int(folder.name))
            if other and other["bot_uid"] == uid:
                raise ValueError("This bot UID is already assigned to another user.")

    path = account_file(target_id)
    payload = f"bot_uid={uid}\\nbot_password={password}\\n"
    temp_path = path.with_name("bot.txt.tmp")
    try:
        temp_path.write_text(payload, encoding="utf-8")
        try:
            os.chmod(temp_path, 0o600)
        except OSError:
            pass
        os.replace(temp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        saved = read_account(target_id)
        if not saved or saved["bot_uid"] != uid or saved["bot_password"] != password.strip():
            raise OSError("Credential file verification failed. Check DIABLO_DATA_DIR storage permissions.")
    finally:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:
            pass

    with db() as con:
        con.execute("UPDATE users SET bot_name=? WHERE id=?", (str(name or "DIABLO BOT")[:40], target_id))
        con.commit()


def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    with db() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        return dict(row) if row else None


def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not current_user():
            return jsonify(status="error", message="Please sign in."), 401
        return fn(*args, **kwargs)
    return wrapped


def admin_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user or user.get("role") != "admin":
            return jsonify(status="error", message="Admin access required."), 403
        return fn(*args, **kwargs)
    return wrapped


def emit_log(user_id, message):
    message = str(message).replace("\x00", "")[:2000]
    stamp = now_text()
    with db() as con:
        con.execute("INSERT INTO logs(user_id,message,created_at) VALUES(?,?,?)",
                    (int(user_id), message, stamp))
        con.commit()
        row = con.execute("SELECT username,bot_name FROM users WHERE id=?", (int(user_id),)).fetchone()
    payload = {"user": (row["bot_name"] or row["username"]) if row else str(user_id),
               "user_id": int(user_id), "data": message, "created_at": stamp}
    socketio.emit("new_log", payload, room=f"user_{int(user_id)}")
    socketio.emit("new_log", payload, room="admins")


def process_running(user_id):
    with process_lock:
        proc = processes.get(int(user_id))
        return bool(proc and proc.poll() is None)


def stop_process(user_id, force=False):
    with process_lock:
        proc = processes.get(int(user_id))
        if not proc:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass
        processes.pop(int(user_id), None)


def start_process(user_id):
    cfg = account_file(user_id)
    if not read_account(user_id):
        raise ValueError("Bot account is not configured. Save bot_uid and bot_password first.")
    with process_lock:
        old = processes.get(int(user_id))
        if old and old.poll() is None:
            return False
        env = os.environ.copy()
        env.update({
            "DIABLO_WORKER": "1",
            "BOT_CONFIG_PATH": str(cfg),
            "DIABLO_DATA_DIR": str(user_dir(user_id) / "runtime"),
            "PYTHONUNBUFFERED": "1",
        })
        Path(env["DIABLO_DATA_DIR"]).mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(
            [sys.executable, str(BASE_DIR / "main.py")],
            cwd=str(BASE_DIR), env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1
        )
        processes[int(user_id)] = proc
    emit_log(user_id, f"Bot worker started (PID {proc.pid}).")
    threading.Thread(target=read_worker_output, args=(int(user_id), proc), daemon=True).start()
    return True


def read_worker_output(user_id, proc):
    try:
        if proc.stdout:
            for line in proc.stdout:
                line = line.strip()
                if line:
                    emit_log(user_id, line)
    except Exception as exc:
        emit_log(user_id, f"Log reader error: {exc}")
    finally:
        try:
            proc.wait(timeout=1)
        except Exception:
            pass
        with process_lock:
            if processes.get(user_id) is proc:
                processes.pop(user_id, None)
        with db() as con:
            row = con.execute("SELECT expires_at FROM users WHERE id=?", (user_id,)).fetchone()
            if row and row["expires_at"]:
                remaining = max(0, int(row["expires_at"] - time.time()))
                con.execute("UPDATE users SET remaining_seconds=?,expires_at=0,started_at=0 WHERE id=?",
                            (remaining, user_id))
                con.commit()
        emit_log(user_id, "Bot worker stopped.")


def control_status(user_id):
    with db() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
    if not row:
        return {"running": False, "rem_sec": 0, "expires_at": 0, "started_at": 0}
    running = process_running(user_id)
    expires = float(row["expires_at"] or 0)
    rem = max(0, int(expires - time.time())) if running and expires else int(row["remaining_seconds"] or 0)
    return {"running": running, "started_at": float(row["started_at"] or 0),
            "expires_at": expires if running else 0, "rem_sec": rem}


def monitor():
    while True:
        time.sleep(2)
        with db() as con:
            rows = con.execute("SELECT id,expires_at FROM users WHERE expires_at>0").fetchall()
        for row in rows:
            uid, expiry = int(row["id"]), float(row["expires_at"])
            if expiry <= time.time():
                stop_process(uid, force=True)
                with db() as con:
                    con.execute("UPDATE users SET remaining_seconds=0,expires_at=0,started_at=0 WHERE id=?", (uid,))
                    con.commit()
                emit_log(uid, "Runtime expired. Bot stopped automatically.")


def start_monitor():
    global monitor_started
    if not monitor_started:
        monitor_started = True
        threading.Thread(target=monitor, daemon=True).start()


@socketio.on("connect")
def socket_connect():
    user = current_user()
    if not user:
        return False
    if user["role"] == "admin":
        join_room("admins")
    else:
        join_room(f"user_{user['id']}")
    with db() as con:
        count = con.execute("SELECT COUNT(*) AS n FROM users WHERE role!=?", ("admin",)).fetchone()["n"]
    socketio.emit("user_count", {"count": count}, room="admins")


@app.get("/")
def home():
    user = current_user()
    if not user:
        return redirect("/login")
    if user["role"] == "admin":
        return redirect("/admin")
    return render_template("index.html")


@app.get("/login")
def login_page():
    return redirect("/") if current_user() else render_template("login.html")


@app.get("/register")
def register_page():
    return render_template("register.html")


@app.get("/logout")
def logout_page():
    session.clear()
    return redirect("/login")


@app.get("/admin-login")
def admin_login_page():
    user = current_user()
    if user and user["role"] == "admin":
        return redirect("/admin")
    return render_template("admin_login.html")


@app.get("/admin")
def admin_page():
    user = current_user()
    if not user or user["role"] != "admin":
        return redirect("/admin-login")
    return render_template("admin.html")


@app.post("/api/register")
def api_register():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))
    device = str(data.get("device_fingerprint", "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,24}", username):
        return jsonify(status="error", message="Username must be 3–24 valid characters."), 400
    if len(password) < 8 or len(password) > 128:
        return jsonify(status="error", message="Password must be 8–128 characters."), 400
    from werkzeug.security import generate_password_hash
    device_hash = __import__("hashlib").sha256(device.encode()).hexdigest() if device else None
    try:
        with db() as con:
            con.execute("INSERT INTO users(username,password_hash,role,credits,device_hash,created_at) VALUES(?,?,?,?,?,?)",
                        (username, generate_password_hash(password), "user", 4, device_hash, now_text()))
            con.commit()
        return jsonify(status="success", message="Account created.")
    except sqlite3.IntegrityError:
        return jsonify(status="error", message="Username or device is already registered."), 409


@app.post("/api/login_auth")
def api_login():
    data = request.get_json(silent=True) or {}
    username, password = str(data.get("username", "")).strip(), str(data.get("password", ""))
    from werkzeug.security import check_password_hash
    with db() as con:
        row = con.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone()
    if not row or not check_password_hash(row["password_hash"], password):
        return jsonify(status="error", message="Invalid username or password."), 401
    session.clear()
    session["user_id"] = row["id"]
    session.permanent = True
    return jsonify(status="success")


@app.post("/api/logout")
def api_logout():
    session.clear()
    return jsonify(status="success")


@app.get("/api/me")
@login_required
def api_me():
    user = current_user()
    return jsonify(status="success", username=user["username"], credits=user["credits"], role=user["role"])


@app.route("/api/account", methods=["GET", "POST"])
@login_required
def api_account():
    user = current_user()
    if request.method == "GET":
        account = read_account(user["id"])
        return jsonify(status="success", configured=bool(account),
                       name=user.get("bot_name") or "DIABLO BOT",
                       uid=account["bot_uid"] if account else "",
                       password_saved=bool(account))
    data = request.get_json(silent=True) or request.form.to_dict()
    uid = data.get("uid") or data.get("bot_uid")
    password = data.get("password")
    if password is None:
        password = data.get("pw")
    if password is None:
        password = data.get("bot_password")
    try:
        write_account(user["id"], uid, password, data.get("name") or "DIABLO BOT")
        saved = read_account(user["id"])
        if not saved:
            raise OSError("Credential save verification failed.")
        emit_log(user["id"], "Bot account configuration saved and verified.")
        return jsonify(status="success", configured=True, password_saved=True,
                       message="Bot UID and password saved securely.")
    except (ValueError, OSError) as exc:
        app.logger.exception("Bot account save failed")
        return jsonify(status="error", message=str(exc)), 400


@app.post("/api/control")
@login_required
def api_control():
    user = current_user()
    data = request.get_json(silent=True) or {}
    action = str(data.get("action", "")).lower()
    uid = int(user["id"])
    if action in ("start", "restart"):
        try:
            if not read_account(uid):
                return jsonify(status="error", message="Save your bot_uid and bot_password first."), 400
            if process_running(uid) and action == "start":
                st = control_status(uid)
                return jsonify(status="success", message="Bot is already running.", **st)
            with db() as con:
                row = con.execute("SELECT credits,remaining_seconds,expires_at FROM users WHERE id=?", (uid,)).fetchone()
                remaining = max(0, int(row["expires_at"] - time.time())) if row["expires_at"] else int(row["remaining_seconds"] or 0)
                credits = int(row["credits"])
            if action == "restart":
                stop_process(uid, force=True)
            if remaining <= 0:
                if credits <= 0:
                    return jsonify(status="error", message="No credits remaining. Contact admin."), 403
                credits -= 1
                remaining = 7200
            expiry = time.time() + remaining
            with db() as con:
                con.execute("UPDATE users SET credits=?,remaining_seconds=?,expires_at=?,started_at=? WHERE id=?", (credits, remaining, expiry, time.time(), uid))
                con.commit()
            start_process(uid)
            st = control_status(uid)
            emit_log(uid, f"Bot {action} requested.")
            return jsonify(status="success", message=f"Bot {action} successful.", **st)
        except Exception as exc:
            return jsonify(status="error", message=str(exc)), 400
    if action in ("stop", "force_kill", "force-kill"):
        st = control_status(uid)
        remaining = st["rem_sec"] if st["running"] else st["rem_sec"]
        stop_process(uid, force=True)
        with db() as con:
            con.execute("UPDATE users SET remaining_seconds=?,expires_at=0,started_at=0 WHERE id=?",
                        (max(0, int(remaining)), uid))
            con.commit()
        emit_log(uid, "Bot stopped by user.")
        return jsonify(status="success", message="Bot stopped.", **control_status(uid))
    if action == "clear":
        with db() as con:
            con.execute("DELETE FROM logs WHERE user_id=?", (uid,))
            con.commit()
        return jsonify(status="success", message="Console cleared.", **control_status(uid))
    return jsonify(status="error", message="Unknown control action."), 400


@app.get("/api/control/status")
@login_required
def api_control_status():
    return jsonify(status="success", **control_status(current_user()["id"]))


@app.get("/api/user/logs")
@login_required
def api_user_logs():
    user = current_user()
    limit = max(1, min(500, request.args.get("limit", 300, type=int)))
    with db() as con:
        rows = con.execute("SELECT message,created_at FROM logs WHERE user_id=? ORDER BY id DESC LIMIT ?",
                           (user["id"], limit)).fetchall()
    return jsonify(status="success", logs=[dict(x) for x in reversed(rows)])


@app.post("/api/admin")
def api_admin_login():
    data = request.get_json(silent=True) or {}
    if data.get("action") == "login":
        username, password = str(data.get("username", os.environ.get("ADMIN_USERNAME", "diablo"))), str(data.get("password", ""))
        from werkzeug.security import check_password_hash
        with db() as con:
            row = con.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE AND role='admin'", (username,)).fetchone()
        if not row or not check_password_hash(row["password_hash"], password):
            return jsonify(status="error", message="Invalid admin credentials."), 401
        session.clear()
        session["user_id"] = row["id"]
        session.permanent = True
        return jsonify(status="success", users=admin_users())
    user = current_user()
    if not user or user["role"] != "admin":
        return jsonify(status="error", message="Admin access required."), 403
    return jsonify(status="success", users=admin_users())


def admin_users():
    with db() as con:
        rows = con.execute("SELECT id,username,role,credits,bot_name,created_at FROM users ORDER BY id").fetchall()
    result = []
    for row in rows:
        d = dict(row)
        d["account_configured"] = bool(read_account(d["id"]))
        d["running"] = process_running(d["id"])
        st = control_status(d["id"])
        d["rem_min"] = int(st["rem_sec"] // 60)
        result.append(d)
    return result


@app.post("/api/admin/assign-account")
@admin_required
def api_admin_assign_account():
    data = request.get_json(silent=True) or {}
    user_id = int(data.get("user_id", 0))
    with db() as con:
        target = con.execute("SELECT role FROM users WHERE id=?", (user_id,)).fetchone()
    if not target or target["role"] == "admin":
        return jsonify(status="error", message="User not found or protected."), 404
    try:
        write_account(user_id, data.get("uid"), data.get("password"), data.get("name", "DIABLO BOT"))
        emit_log(user_id, "Bot account assigned by admin.")
        return jsonify(status="success", message="Bot account assigned.")
    except Exception as exc:
        return jsonify(status="error", message=str(exc)), 400



@app.post("/api/admin/control")
@admin_required
def api_admin_control():
    data = request.get_json(silent=True) or {}
    user_id = int(data.get("user_id", 0))
    action = str(data.get("action", "")).lower()
    with db() as con:
        target = con.execute("SELECT id,role,credits,remaining_seconds,expires_at FROM users WHERE id=?", (user_id,)).fetchone()
    if not target or target["role"] == "admin":
        return jsonify(status="error", message="User not found or protected."), 404
    try:
        if action == "stop":
            st = control_status(user_id)
            stop_process(user_id, force=True)
            with db() as con:
                con.execute("UPDATE users SET remaining_seconds=?,expires_at=0,started_at=0 WHERE id=?", (st["rem_sec"], user_id))
                con.commit()
        elif action in ("start", "restart"):
            if not read_account(user_id):
                return jsonify(status="error", message="User has no assigned bot account."), 400
            remaining = max(0, int(target["expires_at"] - time.time())) if target["expires_at"] else int(target["remaining_seconds"] or 0)
            credits = int(target["credits"])
            if action == "restart":
                stop_process(user_id, force=True)
            if remaining <= 0:
                if credits <= 0:
                    return jsonify(status="error", message="User has no credits remaining."), 403
                credits -= 1
                remaining = 7200
            with db() as con:
                con.execute("UPDATE users SET credits=?,remaining_seconds=?,expires_at=?,started_at=? WHERE id=?", (credits,remaining,time.time()+remaining,time.time(),user_id))
                con.commit()
            start_process(user_id)
        else:
            return jsonify(status="error", message="Unknown control action."), 400
        emit_log(user_id, f"Bot {action} requested by admin.")
        return jsonify(status="success", message=f"User bot {action} complete.", **control_status(user_id))
    except Exception as exc:
        return jsonify(status="error", message=str(exc)), 400

@app.get("/api/admin/user-logs")
@admin_required
def api_admin_user_logs():
    user_id = request.args.get("user_id", type=int)
    if not user_id:
        return jsonify(status="error", message="Select a user."), 400
    limit = max(1, min(500, request.args.get("limit", 400, type=int)))
    with db() as con:
        user = con.execute("SELECT id,username FROM users WHERE id=?", (user_id,)).fetchone()
        rows = con.execute("SELECT message,created_at FROM logs WHERE user_id=? ORDER BY id DESC LIMIT ?",
                           (user_id, limit)).fetchall()
    if not user:
        return jsonify(status="error", message="User not found."), 404
    return jsonify(status="success", user=dict(user),
                   logs=[{"message":x["message"],"created_at":x["created_at"],"session_name":"bot"} for x in reversed(rows)])


@app.post("/api/admin/credit")
@admin_required
def api_admin_credit():
    data = request.get_json(silent=True) or {}
    action = str(data.get("action", "overview"))
    admin = current_user()
    with db() as con:
        if action == "overview":
            users = admin_users()
            coupons = [dict(x) for x in con.execute("SELECT * FROM coupons ORDER BY id DESC")]
            audits = [dict(x) for x in con.execute("SELECT * FROM audits ORDER BY id DESC LIMIT 200")]
            logs = [dict(x) for x in con.execute("SELECT l.created_at,l.message,u.username,l.user_id FROM logs l JOIN users u ON u.id=l.user_id ORDER BY l.id DESC LIMIT 100")]
            for x in logs:
                x["status"], x["event"] = "INFO", "BOT"
            return jsonify(status="success", users=users, coupons=coupons, audits=audits,
                           activity=logs, credit_service={"configured":False})
        if action in ("grant", "adjust"):
            user_id = int(data.get("user_id", 0))
            amount = int(data.get("amount", 0))
            if action == "adjust":
                amount = int(data.get("amount", 0))
            if amount == 0 or abs(amount) > 100000:
                return jsonify(status="error", message="Invalid credit amount."), 400
            row = con.execute("SELECT username,role FROM users WHERE id=?", (user_id,)).fetchone()
            if not row or row["role"] == "admin":
                return jsonify(status="error", message="User cannot be updated."), 400
            con.execute("UPDATE users SET credits=MAX(0,credits+?) WHERE id=?", (amount, user_id))
            con.execute("INSERT INTO audits(admin_user,target_user_id,username,amount,note,created_at) VALUES(?,?,?,?,?,?)",
                        (admin["username"], user_id, row["username"], amount, str(data.get("note",""))[:200], now_text()))
            con.commit()
            return jsonify(status="success", message="User credits updated.")
        if action == "reset_password":
            from werkzeug.security import generate_password_hash
            user_id, new_password = int(data.get("user_id", 0)), str(data.get("new_password", ""))
            if not 8 <= len(new_password) <= 128:
                return jsonify(status="error", message="Password must be 8–128 characters."), 400
            con.execute("UPDATE users SET password_hash=? WHERE id=? AND role!='admin'",
                        (generate_password_hash(new_password), user_id))
            con.commit()
            return jsonify(status="success", message="Password reset.")
        if action == "delete_user":
            user_id = int(data.get("user_id", 0))
            row = con.execute("SELECT role FROM users WHERE id=?", (user_id,)).fetchone()
            if not row or row["role"] == "admin":
                return jsonify(status="error", message="Cannot delete this user."), 400
            stop_process(user_id, force=True)
            con.execute("DELETE FROM users WHERE id=?", (user_id,))
            con.execute("DELETE FROM logs WHERE user_id=?", (user_id,))
            con.commit()
            import shutil
            shutil.rmtree(user_dir(user_id), ignore_errors=True)
            return jsonify(status="success", message="User deleted.")
        if action in ("generate_coupons", "import_coupons"):
            credits = max(1, min(100000, int(data.get("credits", 4))))
            codes = []
            if action == "generate_coupons":
                count = max(1, min(100, int(data.get("count", 1))))
                for _ in range(count):
                    code = "DIA-" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(10))
                    con.execute("INSERT INTO coupons(code,credits,max_uses,created_at) VALUES(?,?,1,?)", (code,credits,now_text()))
                    codes.append({"code":code,"short_url":""})
                con.commit()
                return jsonify(status="success", message=f"Generated {len(codes)} coupons.", generated=codes)
            raw = str(data.get("codes",""))
            added, duplicates, invalid = 0, [], []
            for line in raw.splitlines():
                code = line.strip().upper()
                if not code: continue
                if not re.fullmatch(r"[A-Z0-9_-]{4,40}", code):
                    invalid.append(code); continue
                try:
                    con.execute("INSERT INTO coupons(code,credits,max_uses,created_at) VALUES(?,?,1,?)",(code,credits,now_text()))
                    added += 1
                except sqlite3.IntegrityError:
                    duplicates.append(code)
            con.commit()
            return jsonify(status="success", message="Coupon import complete.", added=added,duplicates=duplicates,invalid=invalid,failed=[])
        if action == "edit_coupon":
            con.execute("UPDATE coupons SET credits=?,max_uses=? WHERE id=?",
                        (max(1,int(data.get("credits",1))),max(1,int(data.get("max_uses",1))),int(data.get("coupon_id",0))))
            con.commit()
            return jsonify(status="success", message="Coupon updated.")
        if action == "toggle_coupon":
            con.execute("UPDATE coupons SET active=CASE active WHEN 1 THEN 0 ELSE 1 END WHERE id=?", (int(data.get("coupon_id",0)),))
            con.commit()
            return jsonify(status="success", message="Coupon status changed.")
        if action == "delete_coupon":
            con.execute("DELETE FROM coupons WHERE id=? AND used_count=0", (int(data.get("coupon_id",0)),))
            con.commit()
            return jsonify(status="success", message="Coupon deleted if unused.")
    return jsonify(status="error", message="Unknown admin action."), 400


@app.post("/api/coupon/redeem")
@login_required
def api_coupon_redeem():
    code = str((request.get_json(silent=True) or {}).get("code","")).strip().upper()
    user = current_user()
    with db() as con:
        row = con.execute("SELECT * FROM coupons WHERE code=? AND active=1", (code,)).fetchone()
        if not row or row["used_count"] >= row["max_uses"]:
            return jsonify(status="error", message="Coupon is invalid or already used."), 400
        con.execute("UPDATE coupons SET used_count=used_count+1,redeemed_by=? WHERE id=?", (user["username"],row["id"]))
        con.execute("UPDATE users SET credits=credits+? WHERE id=?", (row["credits"],user["id"]))
        con.commit()
        credits = con.execute("SELECT credits FROM users WHERE id=?", (user["id"],)).fetchone()["credits"]
    return jsonify(status="success", message="Coupon redeemed.", credits=credits)




@app.get("/api/friend")
@login_required
def api_friend():
    user = current_user()
    account = read_account(user["id"])
    if not account:
        return jsonify(success=False, message="Save your bot account first."), 400
    action = request.args.get("action", "list").lower()
    params = {"uid": account["bot_uid"], "password": account["bot_password"]}
    if action == "add":
        friend_uid = request.args.get("friend_uid", "").strip()
        if not friend_uid.isdigit():
            return jsonify(success=False, message="Enter a valid target UID."), 400
        params["friend_uid"] = friend_uid
        endpoint = "https://danger-advanced-friend-web.vercel.app/adding_friend"
    elif action == "list":
        endpoint = "https://danger-advanced-friend-web.vercel.app/get_friends_list"
    else:
        return jsonify(success=False, message="Unknown friend action."), 400
    try:
        response = requests.get(endpoint, params=params, timeout=25)
        response.raise_for_status()
        return jsonify(response.json())
    except Exception:
        return jsonify(success=False, message="Friend service is temporarily unavailable."), 502


@app.post("/api/admin/broadcast")
@admin_required
def api_admin_broadcast():
    data = request.get_json(silent=True) or {}
    message = str(data.get("message", ""))[:1000]
    socketio.emit("broadcast_msg", {"message": message})
    return jsonify(status="success", message="Broadcast sent.")

@app.get("/api/admin/task-links")
@admin_required
def api_admin_task_links():
    return jsonify(status="success", links=[])


@app.post("/api/admin/task-approve")
@admin_required
def api_admin_task_approve():
    return jsonify(status="error", message="Task-link integration is not configured."), 501


@app.get("/api/task/current")
@login_required
def api_task_current():
    return jsonify(status="success", task=None)


@app.post("/api/task/get")
@login_required
def api_task_get():
    return jsonify(status="error", message="Task-link service is not configured."), 503


@app.post("/api/credit-link")
@login_required
def api_credit_link():
    return jsonify(status="error", message="Credit-link service is not configured. Ask admin for a coupon."), 503


@app.get("/api/proxy_guild")
@login_required
def api_proxy_guild():
    return jsonify(success=False, message="Guild proxy is not configured on this backend."), 503


def safe_repo_path(name):
    name = str(name or "").replace("\\", "/").lstrip("/")
    if not name or ".." in Path(name).parts or name.startswith("."):
        raise ValueError("Invalid file path.")
    blocked = {"bot.txt", "users.db", "admin_credentials.txt", ".env"}
    if Path(name).name in blocked or name.startswith("data/"):
        raise ValueError("This file is private and cannot be opened here.")
    path = (BASE_DIR / name).resolve()
    if BASE_DIR not in path.parents or not path.is_file():
        raise ValueError("File not found.")
    if path.suffix.lower() not in {".py",".html",".css",".js",".json",".txt",".md",".yml",".yaml",".toml"}:
        raise ValueError("File type is not supported.")
    return path


@app.post("/api/admin/action")
@admin_required
def api_admin_action():
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    if action == "broadcast":
        message = str(data.get("message",""))[:1000]
        socketio.emit("broadcast_msg", {"message":message}, room="admins")
        return jsonify(status="success", message="Broadcast recorded.")
    if action == "list_files":
        files = []
        for p in BASE_DIR.rglob("*"):
            if len(files) >= 250: break
            rel = p.relative_to(BASE_DIR).as_posix()
            if p.is_file() and ".git" not in p.parts and "data" not in p.parts and p.name not in {"bot.txt",".env","users.db","admin_credentials.txt"} and p.suffix.lower() in {".py",".html",".css",".js",".json",".txt",".md",".yml",".yaml",".toml"}:
                files.append(rel)
        return jsonify(status="success", files=sorted(files))
    try:
        path = safe_repo_path(data.get("filename"))
        if action == "read":
            content = path.read_text(encoding="utf-8")
            return jsonify(status="success", content=content)
        if action == "write":
            content = str(data.get("content",""))
            if len(content) > 1_000_000:
                return jsonify(status="error", message="File is too large."), 413
            path.write_text(content, encoding="utf-8")
            return jsonify(status="success", message="File saved.")
    except Exception as exc:
        return jsonify(status="error", message=str(exc)), 400
    return jsonify(status="error", message="Unknown file action."), 400


@app.post("/api/admin/files")
@admin_required
def api_admin_files():
    data = request.get_json(silent=True) or {}
    data.setdefault("action", "read")
    return api_admin_action()


@app.get("/api/admin/files")
@admin_required
def api_admin_files_list():
    return jsonify(status="success", files=[])


def reconcile_runtime():
    # Preserve the unused part of a paid run window across a web redeploy.
    with db() as con:
        rows = con.execute("SELECT id,expires_at FROM users WHERE expires_at>0").fetchall()
        for row in rows:
            remaining = max(0, int(float(row["expires_at"]) - time.time()))
            con.execute("UPDATE users SET remaining_seconds=?,expires_at=0,started_at=0 WHERE id=?",
                        (remaining, row["id"]))
        con.commit()


def startup():
    init_db()
    ensure_admin()
    reconcile_runtime()
    start_monitor()


startup()
