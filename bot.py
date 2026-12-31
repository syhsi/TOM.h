#!/usr/bin/env python3
# 🤖 GitHub Manager Bot
# Create repositories, upload files / folders (as .zip), delete files or repositories
# — all from Telegram. Open to everyone: each user logs in with their OWN GitHub token.
#
# Environment variables:
#   BOT_TOKEN       (required) token from @BotFather
#   PRIVATE_MODE    (optional) leave it UNSET and anyone can use the bot (default).
#                   Set it to 1 only if you want to restrict the bot to ALLOWED_USERS.
#   ALLOWED_USERS   (optional) your numeric Telegram ID(s), comma-separated.
#                   Used only when PRIVATE_MODE=1.
#   PORT            (optional) Render/Railway set it automatically (default 8080)
#   OWNER_ID        (optional) your numeric Telegram ID. Only this person can send /users
#                   to see everyone who uses the bot and turn each user ON or OFF.
#                   Default: 7866585679.
#   DATA_FILE       (optional) where the user list is saved (default: users.json next to bot.py).
#                   On Render/Railway the disk is wiped on redeploy unless you attach a volume
#                   and point DATA_FILE at it.
#
# Termux:   pkg install python -y && pip install -r requirements.txt && python bot.py
# Render:   Build = pip install -r requirements.txt   Start = python bot.py
# Railway:  deploys automatically from this folder (Procfile / Dockerfile included)
#
# GitHub token scopes: repo (+ delete_repo if you want to delete repositories)

import io
import json
import os
import signal
import sys
import threading
import time
import base64
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import quote

import requests

BOT_TOKEN = os.environ.get("BOT_TOKEN", "9130954844:AAHWHhoq6_EuaqmHlEqcuF1h3hBcNDmcqA0").strip()
PORT = int(os.environ.get("PORT", "8080"))  # Render / Railway give a PORT; Termux uses the default
# Public by default: everyone may use the bot (each person uses their own GitHub token).
# Restriction is opt-in only (PRIVATE_MODE=1), so an old ALLOWED_USERS value left on the
# host can no longer lock out normal users.
PRIVATE_MODE = os.environ.get("PRIVATE_MODE", "").strip().lower() in ("1", "true", "yes")
ALLOWED = {
    int(x)
    for x in os.environ.get("ALLOWED_USERS", "7866585679").replace(" ", "").split(",")
    if x.isdigit()
} if PRIVATE_MODE else set()
if not BOT_TOKEN:
    sys.exit("❌ Set BOT_TOKEN first (get one from @BotFather). See the top of bot.py.")
OWNER_ID = int(os.environ.get("OWNER_ID", "7866585679").strip() or 7866585679)
DATA_FILE = os.environ.get(
    "DATA_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "users.json")
).strip()

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
GH = "https://api.github.com"
SKIP_DIRS = {".git", "__pycache__", "node_modules"}
MAX_SIZE = 50 * 1024 * 1024  # 50 MB, GitHub API limit used by the Termux app
STATE = {}  # user_id -> session dict (kept in memory; /login again after a restart)

TOKEN_LINK = (
    "https://github.com/settings/tokens/new"
    "?description=GitHub%20Manager%20Bot&scopes=repo,delete_repo"
)

WELCOME = (
    "🫡 আসসালামু আলাইকুম!\n\n"
    "👋 Welcome to GitHub Manager Bot\n"
    "📦 Create repositories, upload files or folders, and delete files or repos — all from Telegram.\n\n"
    "🚀 How to start:\n"
    "1️⃣ Send /login\n"
    "2️⃣ Paste your GitHub token\n\n"
    "🔑 Get a token (one tap, scopes already selected):\n"
    f"{TOKEN_LINK}\n"
    "   • Press 'Generate token', then copy it\n"
    "   • Needs repo (and delete_repo if you want to delete repos)\n\n"
    "🧭 Commands: /menu  /login  /cancel  /help"
)


# ---------------------------------------------------------------- telegram

def tg(method, **params):
    for _ in range(5):
        try:
            r = requests.post(f"{TG}/{method}", json=params, timeout=70)
            data = r.json()
        except (requests.RequestException, ValueError):
            time.sleep(3)
            continue
        if data.get("ok"):
            return data.get("result")
        if r.status_code == 429:
            time.sleep(data.get("parameters", {}).get("retry_after", 3))
            continue
        print("Telegram error:", method, data.get("description"))
        return None
    return None


def say(chat, text):
    """Send text, split for Telegram's 4096-character limit. Returns last message_id."""
    mid = None
    while text:
        chunk, text = text[:3500], text[3500:]
        res = tg("sendMessage", chat_id=chat, text=chunk)
        mid = res["message_id"] if res else mid
    return mid


def edit(chat, mid, text):
    if mid:
        tg("editMessageText", chat_id=chat, message_id=mid, text=text[:4000])


class Progress:
    """One message that is edited as work goes on, so the chat stays clean."""

    def __init__(self, chat, header):
        self.chat, self.header, self.lines = chat, header, []
        self.mid = say(chat, header)

    def add(self, line):
        self.lines.append(line)
        edit(self.chat, self.mid, self.header + "\n\n" + "\n".join(self.lines[-12:]))


def tg_download(file_id):
    info = tg("getFile", file_id=file_id)
    if not info or "file_path" not in info:
        return None
    r = requests.get(f"{TG_FILE}/{info['file_path']}", timeout=120)
    return r.content if r.status_code == 200 else None


# ---------------------------------------------------------------- github

def gh(method, path, token, timeout=30, **kw):
    """GitHub request. Waits and retries when the internet drops."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    for attempt in range(5):
        try:
            return requests.request(method, GH + path, headers=headers, timeout=timeout, **kw)
        except requests.RequestException:
            time.sleep(min(5 * (attempt + 1), 20))
    return None


def get_user(token):
    r = gh("GET", "/user", token)
    if r is not None and r.status_code == 200:
        return r.json()["login"]
    return None


def list_repos(token):
    repos, page = [], 1
    while True:
        r = gh(
            "GET", "/user/repos", token,
            params={"per_page": 100, "page": page, "affiliation": "owner", "sort": "updated"},
        )
        if r is None or r.status_code != 200:
            break
        data = r.json()
        if not data:
            break
        repos += data
        page += 1
    return repos


def create_repo(token, name, private):
    r = gh("POST", "/user/repos", token,
           json={"name": name, "private": private, "auto_init": False})
    if r is None:
        return None, "Network problem, please try again. 🌐"
    if r.status_code == 201:
        return r.json(), ""
    if r.status_code == 422:
        return None, "A repository with this name already exists. 🔁"
    return None, f"Could not create repository: {r.status_code} {r.text[:200]}"


def upload_file(token, user, repo, branch, rel, raw):
    path = f"/repos/{user}/{repo}/contents/{quote(rel, safe='/')}"
    body = {"message": f"Add {rel}", "content": base64.b64encode(raw).decode()}
    if branch:
        body["branch"] = branch
    for _ in range(5):
        r = gh("PUT", path, token, timeout=120, json=body)
        if r is None:
            time.sleep(2)
            continue
        if r.status_code in (200, 201):
            return True, ""
        # file already exists -> fetch its sha and update it
        if r.status_code == 422 and "sha" in r.text:
            g = gh("GET", path, token, params={"ref": branch} if branch else None)
            if g is not None and g.status_code == 200:
                body["sha"] = g.json()["sha"]
                body["message"] = f"Update {rel}"
                continue
        if r.status_code in (409, 502, 503) or (r.status_code == 403 and "rate" in r.text.lower()):
            time.sleep(3)
            continue
        return False, f"{r.status_code}: {r.text[:150]}"
    return False, "gave up after retries"


def list_repo_files(token, user, repo, branch):
    r = gh("GET", f"/repos/{user}/{repo}/git/trees/{branch}", token,
           timeout=60, params={"recursive": "1"})
    if r is None or r.status_code != 200:
        return []
    return [t for t in r.json().get("tree", []) if t["type"] == "blob"]


def delete_file(token, user, repo, branch, path, sha):
    body = {"message": f"Delete {path}", "sha": sha, "branch": branch}
    for _ in range(5):
        r = gh("DELETE", f"/repos/{user}/{repo}/contents/{quote(path, safe='/')}",
               token, timeout=60, json=body)
        if r is None:
            time.sleep(2)
            continue
        if r.status_code == 200:
            return True, ""
        if r.status_code in (409, 502, 503):
            time.sleep(3)
            continue
        return False, f"{r.status_code}: {r.text[:150]}"
    return False, "gave up after retries"


def delete_repo(token, user, name):
    r = gh("DELETE", f"/repos/{user}/{name}", token)
    if r is None:
        return "🌐 Network problem, please try again."
    if r.status_code == 204:
        return f"✅ Repository deleted: {name} 🗑️"
    if r.status_code == 403:
        return "❌ Permission denied. Your token needs the 'delete_repo' scope. 🔑"
    return f"❌ Failed: {r.status_code} {r.text[:150]}"


# ---------------------------------------------------------------- file helpers

def clean_rel(name):
    parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".", "..")]
    return "/".join(parts) or "file"


def extract_zip(raw):
    out = []
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            parts = [p for p in info.filename.replace("\\", "/").split("/")
                     if p not in ("", ".", "..")]
            if not parts or any(p in SKIP_DIRS for p in parts[:-1]):
                continue
            out.append(("/".join(parts), z.read(info)))
    # if the zip has one top folder (MyProject/...), drop that folder name
    if out and all("/" in rel for rel, _ in out):
        if len({rel.split("/")[0] for rel, _ in out}) == 1:
            out = [(rel.split("/", 1)[1], raw_) for rel, raw_ in out]
    return out


def parse_selection(text, total):
    """Parse '1,3,5-8' into a sorted list of 1-based indexes."""
    out = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            if a.strip().isdigit() and b.strip().isdigit():
                for n in range(int(a), int(b) + 1):
                    if 1 <= n <= total:
                        out.add(n)
        elif part.isdigit() and 1 <= int(part) <= total:
            out.add(int(part))
    return sorted(out)


def repo_list_text(repos):
    lines = ["📚 Your repositories:"]
    for i, r in enumerate(repos, 1):
        icon = "🔒" if r["private"] else "🌍"
        lines.append(f"{i}. {icon} {r['name']}")
    lines.append("\n0️⃣ ⬅️ Back")
    return "\n".join(lines)


# ---------------------------------------------------------------- menus

def show_menu(chat, st):
    st["step"] = "menu"
    say(chat,
        "🏠 ━━━━ MAIN MENU ━━━━ 🏠\n"
        f"👤 Logged in as: {st['user']}\n\n"
        "1️⃣ ➕ Create new repository + upload\n"
        "2️⃣ 📂 Use existing repository (upload / delete files)\n"
        "3️⃣ 🗑️ Delete a repository\n"
        "0️⃣ 🚪 Logout")


def show_repo_menu(chat, st):
    st["step"] = "repo_menu"
    say(chat, f"📁 Selected: {st['repo']}\n\n"
              "1️⃣ ⬆️ Upload files here\n"
              "2️⃣ ✂️ Delete files from this repository\n"
              "0️⃣ ⬅️ Back")


def start_upload(chat, st, repo, branch):
    st.update(repo=repo, branch=branch, pending=[], step="upload")
    say(chat, "📤 Send your files here (several at once, or one .zip of your project folder).\n\n"
              "✅ Send /done when finished\n"
              "❌ Send /cancel to abort")


def take_upload(chat, st, msg):
    added = []
    if msg.get("document"):
        d = msg["document"]
        name = d.get("file_name") or f"file_{d['file_unique_id']}"
        raw = tg_download(d["file_id"])
        if raw is None:
            return say(chat, f"❌ Could not download {name}. (Bots can receive files up to 20MB.)")
        if name.lower().endswith(".zip"):
            try:
                added = extract_zip(raw)
            except zipfile.BadZipFile:
                return say(chat, f"❌ {name} is not a valid zip file.")
        else:
            added = [(clean_rel(name), raw)]
    elif msg.get("photo"):
        p = msg["photo"][-1]
        raw = tg_download(p["file_id"])
        if raw is None:
            return say(chat, "❌ Could not download the photo.")
        added = [(f"photo_{p['file_unique_id']}.jpg", raw)]

    for rel, raw in added:
        st["pending"] = [x for x in st["pending"] if x[0] != rel] + [(rel, raw)]
    say(chat, f"✅ Added {len(added)} file(s)\n"
              f"📦 Waiting to upload: {len(st['pending'])}\n\n"
              "➕ Send more, or ✅ /done to upload.")


def upload_all(chat, st, files):
    user, repo, branch = st["user"], st["repo"], st.get("branch")
    total = len(files)
    p = Progress(chat, f"🚀 Uploading {total} file(s) to {user}/{repo} ...")
    ok, failed = 0, []
    for i, (rel, raw) in enumerate(files, 1):
        if len(raw) > MAX_SIZE:
            p.add(f"⚠️ [{i}/{total}] skipped (over 50MB): {rel}")
            failed.append(rel)
            continue
        p.add(f"⬆️ [{i}/{total}] uploading: {rel}")
        done, err = upload_file(st["token"], user, repo, branch, rel, raw)
        if done:
            ok += 1
        else:
            failed.append(rel)
            p.add(f"   ❌ {err}")
    summary = f"🎉 Done!\n✅ Success: {ok}  |  ❌ Failed: {len(failed)}"
    if failed:
        summary += "\n\n⚠️ Failed files (send them again to retry):\n" + "\n".join("• " + f for f in failed)
    summary += (f"\n\n🔗 Link: https://github.com/{user}/{repo}"
                f"\n📎 Clone: https://github.com/{user}/{repo}.git")
    say(chat, summary)


def run_delete(chat, st):
    files, chosen, repo = st["files_list"], st["chosen"], st["repo"]
    branch = st.get("branch") or "main"
    p = Progress(chat, f"🗑️ Deleting {len(chosen)} file(s) from {repo} ...")
    ok = fail = 0
    for n in chosen:
        f = files[n - 1]
        p.add(f"🗑️ deleting: {f['path']}")
        done, err = delete_file(st["token"], st["user"], repo, branch, f["path"], f["sha"])
        if done:
            ok += 1
        else:
            fail += 1
            p.add(f"   ❌ {err}")
    say(chat, f"🎉 Done!\n✅ Deleted: {ok}  |  ❌ Failed: {fail}")


# ---------------------------------------------------------------- state handlers

def on_menu(chat, st, text):
    if text == "1":
        st["step"] = "new_name"
        return say(chat, "✏️ New repository name:")
    if text in ("2", "3"):
        repos = list_repos(st["token"])
        if not repos:
            say(chat, "⚠️ No repositories found.")
            return show_menu(chat, st)
        st["repos"] = repos
        st["step"] = "pick_repo" if text == "2" else "pick_delete_repo"
        return say(chat, repo_list_text(repos) + "\n\n👉 Select repository number:")
    if text == "0":
        st.update(token=None, user=None, step=None)
        return say(chat, "🚪 Logged out. 👋 Send /login to start again.")
    say(chat, "⚠️ Invalid choice.")
    show_menu(chat, st)


def on_pick_repo(chat, st, text):
    if text == "0":
        return show_menu(chat, st)
    if not (text.isdigit() and 1 <= int(text) <= len(st["repos"])):
        return say(chat, "⚠️ Invalid choice. 👉 Select repository number:")
    repo = st["repos"][int(text) - 1]
    st.update(repo=repo["name"], branch=repo.get("default_branch"))
    show_repo_menu(chat, st)


def on_repo_menu(chat, st, text):
    if text == "1":
        return start_upload(chat, st, st["repo"], st.get("branch"))
    if text == "2":
        files = list_repo_files(st["token"], st["user"], st["repo"], st.get("branch") or "main")
        if not files:
            say(chat, "⚠️ No files found in this repository (or it is empty).")
            return show_repo_menu(chat, st)
        st["files_list"] = files
        st["step"] = "del_select"
        listing = "\n".join(f"{i}. 📄 {f['path']}" for i, f in enumerate(files, 1))
        return say(chat, f"📂 Files in {st['repo']} ({len(files)}):\n{listing}\n\n"
                         "👉 Enter numbers to delete (example: 1,3,5-8)\n"
                         "🧹 Type 'all' for every file, or 0️⃣ to go back.")
    if text == "0":
        return show_menu(chat, st)
    say(chat, "⚠️ Invalid choice.")
    show_repo_menu(chat, st)


def on_del_select(chat, st, text):
    if text == "0":
        return show_repo_menu(chat, st)
    total = len(st["files_list"])
    chosen = list(range(1, total + 1)) if text.lower() == "all" else parse_selection(text, total)
    if not chosen:
        return say(chat, "⚠️ Nothing selected. Enter numbers, 'all', or 0.")
    st.update(chosen=chosen, step="del_confirm")
    say(chat, f"⚠️ You are about to delete {len(chosen)} file(s).\n"
              "✅ Type yes to confirm, anything else to cancel.")


def on_del_confirm(chat, st, text):
    if text.lower() == "yes":
        run_delete(chat, st)
    else:
        say(chat, "🙅 Cancelled.")
    show_repo_menu(chat, st)


def on_pick_delete_repo(chat, st, text):
    if text == "0":
        return show_menu(chat, st)
    if not (text.isdigit() and 1 <= int(text) <= len(st["repos"])):
        return say(chat, "⚠️ Invalid choice. 👉 Select repository number:")
    repo = st["repos"][int(text) - 1]
    st.update(del_repo=repo["name"], step="del_repo_name")
    say(chat, f"🚨 This will permanently delete: {st['user']}/{repo['name']}\n\n"
              f"✍️ Type the repository name ({repo['name']}) to confirm:")


def on_del_repo_name(chat, st, text):
    name = st["del_repo"]
    if text != name:
        say(chat, "🙅 Name did not match. Cancelled.")
    else:
        say(chat, delete_repo(st["token"], st["user"], name))
    show_menu(chat, st)


# ---------------------------------------------------------------- user control (owner)

USERS_PER_PAGE = 15
USERS = {}  # str(telegram_id) -> record; saved to DATA_FILE


def now_text():
    return time.strftime("%Y-%m-%d %H:%M")


def load_users():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_users():
    try:
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(USERS, f, ensure_ascii=False, indent=1)
        os.replace(tmp, DATA_FILE)
    except OSError as e:
        print("Could not save users:", e)


def display_name(rec):
    name = " ".join(x for x in (rec.get("first_name"), rec.get("last_name")) if x).strip()
    if name:
        return name
    return f"@{rec['username']}" if rec.get("username") else str(rec["id"])


def register_user(from_user):
    """Remember everyone who writes to the bot. Returns their record."""
    key = str(from_user["id"])
    rec = USERS.setdefault(key, {"id": from_user["id"], "enabled": True, "first_seen": now_text()})
    rec.update(
        first_name=from_user.get("first_name", ""),
        last_name=from_user.get("last_name", ""),
        username=from_user.get("username", ""),
        last_seen=now_text(),
    )
    save_users()
    return rec


def is_owner(uid):
    return uid == OWNER_ID


def is_enabled(uid):
    if is_owner(uid):
        return True
    rec = USERS.get(str(uid))
    return rec is None or rec.get("enabled", True)


def users_text(total):
    return (f"👥 Users: {total}\n"
            "🟢 = ON (can use the bot)   🔴 = OFF (blocked)\n\n"
            "👉 Tap a name to turn it on or off.")


def users_keyboard(page):
    ordered = sorted(USERS.values(), key=lambda r: r.get("last_seen", ""), reverse=True)
    pages = max(1, -(-len(ordered) // USERS_PER_PAGE))
    page = max(0, min(page, pages - 1))
    rows = []
    for rec in ordered[page * USERS_PER_PAGE:(page + 1) * USERS_PER_PAGE]:
        icon = "🟢" if rec.get("enabled", True) else "🔴"
        rows.append([{"text": f"{icon} {display_name(rec)}",
                      "callback_data": f"u:{rec['id']}:{page}"}])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append({"text": "◀️ Prev", "callback_data": f"p:{page - 1}"})
        nav.append({"text": f"{page + 1}/{pages}", "callback_data": f"p:{page}"})
        if page < pages - 1:
            nav.append({"text": "Next ▶️", "callback_data": f"p:{page + 1}"})
        rows.append(nav)
    return {"inline_keyboard": rows}, len(ordered)


def user_card(uid, page):
    back = [{"text": "⬅️ Back to list", "callback_data": f"p:{page}"}]
    rec = USERS.get(str(uid))
    if not rec:
        return "⚠️ User not found.", {"inline_keyboard": [back]}
    lines = [f"👤 {display_name(rec)}", f"🆔 {uid}"]
    if rec.get("username"):
        lines.append(f"🔗 @{rec['username']}")
    lines += [f"📅 First seen: {rec.get('first_seen', '-')}",
              f"🕒 Last seen: {rec.get('last_seen', '-')}", ""]
    if is_owner(uid):
        lines.append("👑 Owner — always on")
        return "\n".join(lines), {"inline_keyboard": [back]}
    if rec.get("enabled", True):
        lines.append("✅ Status: ON (can use the bot)")
        toggle = {"text": "🔴 Turn OFF", "callback_data": f"off:{uid}:{page}"}
    else:
        lines.append("🚫 Status: OFF (blocked)")
        toggle = {"text": "🟢 Turn ON", "callback_data": f"on:{uid}:{page}"}
    return "\n".join(lines), {"inline_keyboard": [[toggle], back]}


def on_callback(cq):
    """Handle taps on the inline buttons. Only the owner may use them."""
    cb_id = cq["id"]
    if not is_owner(cq["from"]["id"]):
        return tg("answerCallbackQuery", callback_query_id=cb_id,
                  text="🚫 Owner only.", show_alert=True)
    tg("answerCallbackQuery", callback_query_id=cb_id)
    chat = cq["message"]["chat"]["id"]
    mid = cq["message"]["message_id"]
    parts = (cq.get("data") or "").split(":")
    action = parts[0]

    if action == "p":  # show list page
        kb, total = users_keyboard(int(parts[1]))
        text = users_text(total)
    elif action == "u":  # open one user
        text, kb = user_card(int(parts[1]), int(parts[2]))
    elif action in ("on", "off"):  # switch one user on or off
        target, page = int(parts[1]), int(parts[2])
        rec = USERS.get(str(target))
        if rec and not is_owner(target):
            rec["enabled"] = action == "on"
            save_users()
        text, kb = user_card(target, page)
    else:
        return
    tg("editMessageText", chat_id=chat, message_id=mid, text=text, reply_markup=kb)


# ---------------------------------------------------------------- dispatcher

def handle(msg):
    chat = msg["chat"]["id"]
    uid = msg["from"]["id"]
    if PRIVATE_MODE and uid not in ALLOWED:
        return say(chat, f"🚫 This bot is private. Your Telegram ID is {uid}.")

    register_user(msg["from"])

    text = (msg.get("text") or "").strip()
    # In groups, only react to commands so the bot does not spam the chat.
    if msg["chat"].get("type") != "private" and not text.startswith("/"):
        if not (msg.get("document") or msg.get("photo")):
            return

    # Owner switched this person off -> they cannot use the bot at all.
    if not is_enabled(uid):
        return say(chat, "🚫 Your access to this bot has been turned off by the owner.")

    # Each person gets their own session (keyed by user), so groups work too.
    st = STATE.setdefault(uid, {"step": None})
    st.setdefault("pending", [])
    cmd = text.split()[0].lower().split("@")[0] if text else ""

    if cmd == "/users":
        if not is_owner(uid):
            return say(chat, "🚫 Owner only.")
        kb, total = users_keyboard(0)
        return tg("sendMessage", chat_id=chat, text=users_text(total), reply_markup=kb)

    if cmd in ("/start", "/menu", "/help"):
        return show_menu(chat, st) if st.get("token") else say(chat, WELCOME)

    if cmd == "/cancel":
        st.update(pending=[], chosen=None, step="menu")
        say(chat, "🙅 Cancelled.")
        return show_menu(chat, st) if st.get("token") else None

    if cmd == "/login":
        st["step"] = "token"
        parts = text.split(maxsplit=1)
        if len(parts) == 1:
            return say(chat, "🔑 Send your GitHub token now.\n"
                             "📜 Scopes: repo (+ delete_repo for deleting repositories).\n"
                             "🔒 I will delete your message right after reading it.")
        text = parts[1]

    if st["step"] == "token":
        if not text:
            return
        try:  # remove the token from the chat for safety
            tg("deleteMessage", chat_id=chat, message_id=msg["message_id"])
        except Exception:
            pass
        user = get_user(text)
        if not user:
            st["step"] = None
            return say(chat, "❌ Invalid token or token expired.\n🔁 Send /login to try again.")
        st.update(token=text, user=user)
        say(chat, f"✅ Logged in as: {user} 🎉")
        return show_menu(chat, st)

    if not st.get("token"):
        return say(chat, WELCOME)

    step = st["step"]
    if step == "upload":
        if cmd == "/done":
            files = st["pending"]
            if not files:
                return say(chat, "⚠️ No files received yet. 📤 Send some first.")
            st["pending"] = []
            upload_all(chat, st, files)
            return show_menu(chat, st)
        if msg.get("document") or msg.get("photo"):
            return take_upload(chat, st, msg)
        return say(chat, "📤 Send files or a .zip here.\n✅ /done to upload, ❌ /cancel to abort.")

    if step == "menu":
        return on_menu(chat, st, text)
    if step == "new_name":
        name = text.replace(" ", "-")
        if not name:
            return say(chat, "⚠️ Name required. ✏️ New repository name:")
        st.update(new_name=name, step="new_private")
        return say(chat, "🔒 Private? (y/n, default n):")
    if step == "new_private":
        info, err = create_repo(st["token"], st["new_name"], text.lower() == "y")
        if not info:
            say(chat, f"❌ {err}")
            return show_menu(chat, st)
        say(chat, f"🎉 Repository created: {st['new_name']}")
        return start_upload(chat, st, st["new_name"], None)
    if step == "pick_repo":
        return on_pick_repo(chat, st, text)
    if step == "repo_menu":
        return on_repo_menu(chat, st, text)
    if step == "del_select":
        return on_del_select(chat, st, text)
    if step == "del_confirm":
        return on_del_confirm(chat, st, text)
    if step == "pick_delete_repo":
        return on_pick_delete_repo(chat, st, text)
    if step == "del_repo_name":
        return on_del_repo_name(chat, st, text)

    show_menu(chat, st)


# ---------------------------------------------------------------- main loop

class _Health(BaseHTTPRequestHandler):
    """Tiny HTTP endpoint so Render/Railway web services see the app as alive."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"GitHub Manager Bot is running")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def start_health_server():
    try:
        srv = HTTPServer(("0.0.0.0", PORT), _Health)
    except OSError as e:
        print(f"Health server not started (port {PORT}): {e}")
        return
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"Health server on port {PORT}")


def stop_on_signal(signum, frame):
    # Render / Railway send SIGTERM on redeploy; exit cleanly.
    raise KeyboardInterrupt


def main():
    signal.signal(signal.SIGTERM, stop_on_signal)
    USERS.update(load_users())
    start_health_server()

    # Clear any old webhook so long polling works on every host.
    tg("deleteWebhook", drop_pending_updates=False)

    me = None
    while not me:  # keep retrying until Telegram is reachable
        me = tg("getMe")
        if not me:
            print("Waiting for Telegram...")
            time.sleep(10)
    print(f"✅ Bot running as @{me['username']}.")
    print("🌍 Public mode: anyone can use it." if not PRIVATE_MODE
          else f"🔒 Private mode: {len(ALLOWED)} allowed user(s).")
    print(f"👥 {len(USERS)} known user(s) loaded from {DATA_FILE}.")

    offset = None
    fails = 0
    while True:
        try:
            params = {"timeout": 30, "allowed_updates": ["message", "callback_query"]}
            if offset:
                params["offset"] = offset
            updates = tg("getUpdates", **params)
            if updates is None:
                fails += 1
                time.sleep(min(5 * fails, 60))
                continue
            fails = 0
            for u in updates:
                offset = u["update_id"] + 1
                msg = u.get("message")
                cq = u.get("callback_query")
                if not msg and not cq:
                    continue
                try:
                    if cq:
                        on_callback(cq)
                    else:
                        handle(msg)
                except Exception as e:
                    print("Error:", e)
                    if msg:
                        try:
                            say(msg["chat"]["id"], f"❌ Something went wrong: {e}\n🔁 Please try again or send /menu.")
                        except Exception:
                            pass
        except Exception as e:  # never let the loop die
            print("Loop error:", e)
            time.sleep(5)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n👋 Stopped.")
