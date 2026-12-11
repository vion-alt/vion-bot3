import json, os, re, shutil, signal, sys, threading, time, traceback
import requests

import config
import logs
from engine import Engine, State, norm, fmt_ms
from menu import MENU

API = f"https://api.telegram.org/bot{config.BOT_TOKEN}/"
S = requests.Session()


def call(method, **p):
    try:
        r = S.post(API + method, json=p, timeout=40)
        return r.json()
    except Exception as e:
        print("telegram error:", e)
        return {}


def say(chat, text, **kw):
    for i in range(0, len(text), 4000):
        call("sendMessage", chat_id=chat, text=text[i:i + 4000], **kw)


def notify(text):
    say(config.OWNER_ID, text)


def notifier(chat):
    return lambda text: say(chat, text)


state = State()
accounts = {}                 # instagram user id -> Engine (one per hosted account)
awaiting = {}                 # chat_id -> "sid" | "busy"

def keyboard():
    kb = [row[:] for row in KEYBOARD["inline_keyboard"]]
    url = logs.link()
    if url:
        kb.append([{"text": "📜 Log bot", "url": url}])
    return {"inline_keyboard": kb}


KEYBOARD = {"inline_keyboard": [
    [{"text": "Add account", "callback_data": "login"}, {"text": "Accounts", "callback_data": "accounts"}],
    [{"text": "Status", "callback_data": "status"}, {"text": "Ping", "callback_data": "ping"}],
    [{"text": "Stop all", "callback_data": "stopall"}, {"text": "Attack texts", "callback_data": "attacks"}],
]}


def allowed(user):
    uid = user.get("id")
    if uid == config.OWNER_ID:
        return True
    if uid in state["tg_access"]:                 # granted with /access <userid>
        return True
    return bool(user.get("username")) and norm(user.get("username")) in [norm(a) for a in state["tg_admins"]]


def mine(uid):
    """Engines this Telegram user controls: the owner sees all, everyone else only the accounts they added."""
    if uid == config.OWNER_ID:
        return list(accounts.values())
    return [e for e in accounts.values() if e.tg_owner == uid]


START = time.time()


def tg_ping():
    t = time.perf_counter()
    r = call("getMe")
    return round((time.perf_counter() - t) * 1000) if r.get("ok") else None


def status(uid):
    es = mine(uid)
    results = {}

    def one(e):
        try:
            results[id(e)] = e.ping()
        except Exception:
            results[id(e)] = None
    threads = [threading.Thread(target=one, args=(e,), daemon=True) for e in es]
    for t in threads:
        t.start()
    tg = tg_ping()
    for t in threads:
        t.join(15)
    up = int(time.time() - START)
    h, r = divmod(up, 3600)
    out = (f"『 📊 𝗦𝗧𝗔𝗧𝗨𝗦 』\n━━━━━━━━━━━━\n"
           f"➤ ✈️ Telegram: {fmt_ms(tg)}\n"
           f"    ⏱ Uptime {h}h {r // 60}m · Delay {state['delay']}s · Admins {len(state['tg_admins'])}\n"
           f"➤ Hosted accounts: {len(es)}")
    for e in es:
        out += "\n" + e.status_text(ms=results.get(id(e)))
    if not es:
        out += "\n➤ 📡 No Instagram account hosted. Use /login."
    return out


def ping_text(uid):
    es = mine(uid)
    results = {}

    def one(e):                       # every account is measured at the same time, not one after another
        try:
            results[id(e)] = e.ping()
        except Exception:
            results[id(e)] = None
    threads = [threading.Thread(target=one, args=(e,), daemon=True) for e in es]
    for t in threads:
        t.start()
    tg = tg_ping()
    for t in threads:
        t.join(15)
    out = f"『 🏓 𝗣𝗢𝗡𝗚 』\n━━━━━━━━━━━━\n➤ ✈️ Telegram: {fmt_ms(tg)}"
    for e in es:
        out += f"\n➤ 📡 @{e.username}: {fmt_ms(results.get(id(e)))}"
    if not es:
        out += "\n➤ 📡 No Instagram account hosted. Use /login."
    return out


def accounts_text(uid):
    es = mine(uid)
    if not es:
        return "No Instagram accounts hosted. Use /login to add one."
    return "Hosted accounts:\n" + "\n".join(f"{i}. @{e.username}" for i, e in enumerate(es, 1))


def find(name, uid):
    n = norm(name)
    for e in mine(uid):
        if norm(e.username) == n:
            return e


def stop_all(uid):
    return sum(e.stopall() for e in mine(uid))


def start_login(chat):
    awaiting[chat] = "sid"
    say(chat, "Send the Instagram session ID (the sessionid cookie value) of the account to add, "
              "in one message.\nI'll delete the message right after reading it.")


def drop_account(eng):
    for k, v in list(accounts.items()):
        if v is eng:
            accounts.pop(k, None)


def do_session(chat, uid, sid):
    say(chat, "Logging in with the session ...")
    try:
        eng = Engine(notifier(chat), state)
        eng.tg_owner = uid
        eng.login_session(sid)
        old = accounts.get(eng.owner_pk)
        if old and old.tg_owner != uid and uid != config.OWNER_ID:
            eng.logout()
            return say(chat, "That Instagram account is already hosted by someone else.")
        if old:                                   # same account added again: replace it
            old.stopall()
            old.poll_gen += 1
        eng.on_dead = drop_account
        accounts[eng.owner_pk] = eng
        eng.log("logged in and hosted", "✅")
        say(chat, f"Logged in. @{eng.username} is now hosted and will stay hosted across restarts.\n"
                  f"Hosted accounts: {len(mine(uid))}")
    except Exception as e:
        logs.error(f"login failed (user {uid}): {e}", uid)
        say(chat, f"Session login failed: {e}")
    finally:
        awaiting.pop(chat, None)


def logout(chat, uid, name):
    if not name and len(mine(uid)) == 1:
        eng = mine(uid)[0]
    elif not name:
        return say(chat, "Several accounts are hosted. Use /logout @username\n\n" + accounts_text(uid))
    else:
        eng = find(name, uid)
    if not eng:
        return say(chat, "No hosted account with that username.\n\n" + accounts_text(uid))
    name = eng.username
    eng.log("logged out and removed", "👋")
    drop_account(eng)           # remove from the list first (logout() clears owner_pk)
    eng.logout()
    say(chat, f"@{name} logged out and removed.")


def grant_access(tid):
    if tid == config.OWNER_ID:
        return "That is the owner; it already has full access."
    if tid in state["tg_access"]:
        return f"{tid} already has access."
    state["tg_access"] = state["tg_access"] + [tid]
    logs.log(f"access granted to {tid}", icon="🔑")
    url = logs.link()
    say(tid, "You now have access to this bot. Send /menu, then /login to host your Instagram account."
        + (f"\n\n📜 Open the log bot and press Start to get your logs and errors: {url}" if url else ""))
    return f"Access granted to {tid}. They must open this bot and send /start once."


def revoke_access(tid):
    if tid not in state["tg_access"]:
        return f"{tid} has no access."
    state["tg_access"] = [t for t in state["tg_access"] if t != tid]
    logs.log(f"access removed from {tid}", icon="🔒")
    gone = [e for e in accounts.values() if e.tg_owner == tid]
    for e in gone:
        drop_account(e)
        e.logout()
    say(tid, "Your access to this bot was removed.")
    return f"Access removed from {tid}. Logged out and removed {len(gone)} of their account(s)."


def handle_command(chat, user, text):
    parts = text.split()
    cmd = parts[0][1:].split("@")[0].lower()
    args = parts[1:]
    uid = user.get("id")
    is_owner = uid == config.OWNER_ID
    if cmd in ("start", "menu"):
        say(chat, MENU, reply_markup=keyboard())
    elif cmd in ("login", "session"):
        start_login(chat)
    elif cmd == "accounts":
        say(chat, accounts_text(uid))
    elif cmd == "logout":
        logout(chat, uid, args[0] if args else "")
    elif cmd == "status":
        say(chat, status(uid))
    elif cmd == "ping":
        say(chat, ping_text(uid))
    elif cmd == "stopall":
        say(chat, f"Stopped everything ({stop_all(uid)}).")
    elif cmd == "logs":
        url = logs.link()
        say(chat, f"📜 Log bot: {url}\nOpen it and press Start once. You'll get events and errors for your accounts there."
            if url else "The log bot is not available right now.")
    elif cmd in ("restart", "stopbot"):
        if not is_owner:
            return say(chat, "Only the owner can restart or stop the bot.")
        if cmd == "restart":
            restart_bot()
        else:
            ack_current()           # so a platform that restarts the program doesn't stop it again
            go_offline()
    elif cmd in ("access", "daccess"):
        if not is_owner:
            return say(chat, "Only the owner can grant or remove access.")
        if not args or not args[0].isdigit():
            return say(chat, f"usage: /{cmd} <telegram userid>")
        say(chat, grant_access(int(args[0])) if cmd == "access" else revoke_access(int(args[0])))
    elif cmd == "setdelay":
        say(chat, state.set_delay(args[0] if args else ""))
    elif cmd == "attacks":
        a = state["attacks"]
        say(chat, "\n".join(f"{i+1}. {t}" for i, t in enumerate(a)) or "No attack texts saved.")
    elif cmd == "clear" and args[:1] == ["attacks"]:
        state["attacks"] = []
        say(chat, "Attack texts cleared.")
    elif cmd in ("add", "dis"):
        if args[:1] == ["attack"] and cmd == "add":
            t = text.split(None, 2)[2] if len(parts) > 2 else ""
            if not t:
                return say(chat, "usage: /add attack <text>")
            state["attacks"] = state["attacks"] + [t]
            say(chat, f"Saved attack text #{len(state['attacks'])}.")
        elif args and args[0].startswith("@"):
            es = mine(uid)
            if not es:
                return say(chat, "You have no hosted accounts. Use /login first.")
            # Instagram username: may now run ! commands on every account you host
            for e in es:
                state.set_admin(f"ig_admins:{e.owner_pk}", args[0], cmd == "add")
            say(chat, f"@{args[0].lstrip('@')} is {'now' if cmd == 'add' else 'no longer'} an Instagram admin on "
                      f"{len(es)} hosted account(s): " + ", ".join("@" + e.username for e in es))
        else:
            say(chat, f"usage: /{cmd} @username" + ("  or  /add attack <text>" if cmd == "add" else ""))
    else:
        say(chat, "Unknown command. Try /menu")


def on_message(msg):
    chat, user, text = msg["chat"]["id"], msg.get("from", {}), msg.get("text", "")
    if not allowed(user) or not text:
        return
    st = awaiting.get(chat)
    if st == "sid" and not text.startswith("/"):
        call("deleteMessage", chat_id=chat, message_id=msg["message_id"])
        awaiting[chat] = "busy"
        threading.Thread(target=do_session, args=(chat, user.get("id"), text.strip()), daemon=True).start()
        return
    if text.startswith("/"):
        handle_command(chat, user, text)


def on_callback(cb):
    chat, user, d = cb["message"]["chat"]["id"], cb["from"], cb["data"]
    call("answerCallbackQuery", callback_query_id=cb["id"])
    if not allowed(user):
        return
    if d == "login":
        start_login(chat)
    elif d == "accounts":
        say(chat, accounts_text(user["id"]))
    elif d == "status":
        say(chat, status(user["id"]))
    elif d == "ping":
        say(chat, ping_text(user["id"]))
    elif d == "stopall":
        say(chat, f"Stopped everything ({stop_all(user['id'])}).")
    elif d == "attacks":
        handle_command(chat, user, "/attacks")


def restore_accounts():
    # migrate the old single-account files, if any
    old = os.path.join(config.DATA_DIR, "creds.json")
    if os.path.exists(old):
        try:
            sid = json.load(open(old)).get("sessionid", "")
            pk = re.match(r"^\d+", sid).group()
            dst = os.path.join(config.ACCOUNTS_DIR, pk)
            os.makedirs(dst, exist_ok=True)
            shutil.move(old, os.path.join(dst, "creds.json"))
            s = os.path.join(config.DATA_DIR, "session.json")
            if os.path.exists(s):
                shutil.move(s, os.path.join(dst, "session.json"))
        except Exception:
            traceback.print_exc()
    names = []
    for d in sorted(os.listdir(config.ACCOUNTS_DIR)):
        path = os.path.join(config.ACCOUNTS_DIR, d)
        if not os.path.exists(os.path.join(path, "creds.json")):
            continue
        try:
            eng = Engine(notify, state)
            eng.restore(path)
            eng._notify = notifier(eng.tg_owner)
            eng.on_dead = drop_account
            accounts[eng.owner_pk] = eng
            names.append("@" + eng.username)
        except Exception as e:
            if "not valid" in str(e):       # session dead: delete it instead of keeping a ghost
                shutil.rmtree(path, ignore_errors=True)
            logs.error(f"could not restore account {d}: {e}", None)
            notify(f"Could not restore account {d}: {e}\nUse /login to add it again.")
    hosting = "\n➤ 📡 Hosting " + ", ".join(names) if names else "\n➤ 📡 No accounts yet. Send /login"
    notify("『 🟢 𝗢𝗡𝗟𝗜𝗡𝗘 』\n━━━━━━━━━━━━\n➤ ✈️ Bot is up and running" + hosting)


def go_offline(signum=None, frame=None):
    """Runs on a normal stop (Ctrl+C, redeploy, `kill`): tell the owner, then exit."""
    try:
        notify("『 🔴 𝗢𝗙𝗙𝗟𝗜𝗡𝗘 』\n━━━━━━━━━━━━\n➤ ✈️ Bot stopped\n➤ 📡 Hosted accounts are paused until it starts again")
    finally:
        os._exit(0)


NEXT_OFFSET = None             # update id after the one being handled right now


def ack_current():
    """Tell Telegram the current update (e.g. /restart) is done. Without this, the restarted process asks
    for updates again, receives /restart a second time and restarts forever."""
    if NEXT_OFFSET is not None:
        call("getUpdates", offset=NEXT_OFFSET, timeout=0)


def restart_bot():
    """Start the whole program again in the same process slot (it announces 🟢 ONLINE when it is back)."""
    ack_current()
    notify("🔄 Restarting ...")
    os.execv(sys.executable, [sys.executable] + sys.argv)


def main():
    signal.signal(signal.SIGTERM, go_offline)
    signal.signal(signal.SIGINT, go_offline)
    call("setMyCommands", commands=[
        {"command": c, "description": d} for c, d in [
            ("menu", "Show all commands"), ("login", "Add an Instagram account"), ("accounts", "List hosted accounts"), ("logout", "Remove an account"),
            ("status", "Show status"), ("ping", "pong! + ping"), ("setdelay", "Set reply delay"),
            ("add", "Add attack text / admin"), ("dis", "Remove admin"), ("logs", "Link to the log bot"), ("restart", "Restart the bot (owner)"), ("stopbot", "Stop the bot (owner)"), ("access", "Give a userid access (owner)"), ("daccess", "Remove a userid's access (owner)"), ("stopall", "Stop everything")]])
    logs.init(state)
    restore_accounts()
    logs.log("bot started", icon="🟢")
    offset = None
    print("Telegram bot running.")
    while True:
        r = call("getUpdates", offset=offset, timeout=30, allowed_updates=["message", "callback_query"])
        for u in r.get("result", []):
            offset = u["update_id"] + 1
            global NEXT_OFFSET
            NEXT_OFFSET = offset
            try:
                if "message" in u:
                    on_message(u["message"])
                elif "callback_query" in u:
                    on_callback(u["callback_query"])
            except Exception as ex:
                traceback.print_exc()
                logs.error(f"telegram handler error: {type(ex).__name__}: {ex}")
        if not r.get("ok", True) or "result" not in r:
            time.sleep(2)


if __name__ == "__main__":
    main()
