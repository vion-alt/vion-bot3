import itertools, json, random, os, re, shutil, threading, time, traceback
from datetime import datetime, timezone

from instagrapi import Client
from instagrapi.exceptions import (TwoFactorRequired, LoginRequired, ClientForbiddenError, ClientThrottledError,
                                   RateLimitError, PleaseWaitFewMinutes, FeedbackRequired)
from instagrapi.types import DirectMessage
from instagrapi.extractors import extract_direct_thread

import config
import logs
from menu import IG_MENU, SEP


class State:
    """Persistent settings (delay, attack texts, admins)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.data = {"delay": config.DEFAULT_DELAY, "attacks": [], "tg_admins": [], "ig_admins": [], "tg_access": [], "chat_delays": {}}
        if os.path.exists(config.STATE_FILE):
            try:
                self.data.update(json.load(open(config.STATE_FILE)))
            except Exception:
                pass

    def save(self):
        with self.lock:
            json.dump(self.data, open(config.STATE_FILE, "w"), indent=2)

    def __getitem__(self, k):
        return self.data[k]

    def __setitem__(self, k, v):
        self.data[k] = v
        self.save()

    def set_delay(self, val):
        try:
            d = float(val)
            if d < config.MIN_DELAY:
                raise ValueError
        except ValueError:
            return "usage: setdelay <seconds> e.g. 0.1"
        self["delay"] = d
        return f"delay set to {d}s"

    def set_admin(self, key, user, add):
        u = norm(user)
        if add and (not u or u == "username"):
            return "give a real username, e.g. !add @someone"
        lst = [a for a in self.data.get(key, []) if norm(a) != u]
        if add:
            lst.append(u)
        self[key] = lst
        return f"@{u} is {'now' if add else 'no longer'} an admin"


def norm(u):
    return (u or "").strip().lstrip("@").lower()


HOSTED_PKS = set()             # Instagram ids of every account this bot hosts (any user)

def fmt_ms(ms):
    """Latency with a traffic light: green under 300 ms, yellow under 800, red above, warning if no answer."""
    if ms is None:
        return "⚠️ no response"
    return f"{'🟢' if ms < 300 else '🟡' if ms < 800 else '🔴'} {ms} ms"


IG_COMMANDS = ("menu", "ping", "status", "stopall", "setdelay", "add", "dis", "swipe", "swipe1", "swipe2",
               "sreact", "react", "nclock", "nc", "attack", "kick")
DENIED = "⚠️ Access denied. You can't use this bot or its commands, you're not superior enough to vion."
LIMIT_ERRORS = (ClientThrottledError, RateLimitError, PleaseWaitFewMinutes, FeedbackRequired, ClientForbiddenError)
COOL_STEPS = (300, 600, 1200, 2400, 3600)   # seconds: 5, 10, 20, 40, 60 min; repeats at the cap
COOL_RESET = 6 * 3600                       # a quiet stretch this long resets the steps
DENIED_COOLDOWN = 0           # no limit: deny every time

STOP_KINDS = ("swipe", "swipe1", "swipe2", "attack", "nclock", "nc", "sreact", "react")
NC_HEARTS = ("🤍", "🩷", "🩶", "🖤")


class Engine:
    def __init__(self, notify, state):
        self._notify = notify         # notify(text) -> sends a Telegram message to the owner
        self.state = state            # shared settings (delay, attack texts, admins)
        self.dir = None               # this account's folder (session + creds)
        self.cl = None
        self.username = None
        self.owner_pk = None
        self.tg_owner = config.OWNER_ID   # Telegram user id that hosts/controls this account
        self.on_dead = None           # callback(engine) when Instagram logs the session out
        self.api = threading.RLock()  # instagrapi client is not thread-safe
        self.tasks = {}               # key -> Event
        self.nclocks = {}             # thread_id -> title
        self.swipe1 = {}              # (thread_id, user_pk) -> text
        self.denied_at = {}           # (thread_id, user_pk) -> last time we told them no
        self.swipe2 = {}              # thread_id -> text (reply to every new message from anyone)
        self.sreact = {}              # thread_id -> emoji (react to every new message sent by this account)
        self.react = {}               # (thread_id, user_pk) -> emoji (react to every new message from that person)
        self.latest = {}              # (thread_id, user_pk) -> newest DirectMessage
        self.seen = set()
        self.start_ts = time.time()
        self.poller = None
        self.last_rtt = 0
        self.started = time.time()
        self.poll_gen = 0
        self._cool_lock = threading.Lock()
        self.cool_until = 0           # epoch seconds; while in the future the account is cooling down
        self.cool_level = 0
        self.cool_last = 0

    def notify(self, text):
        self._notify(f"@{self.username}: {text}" if self.username else text)
        self.log(text, "⚠️")

    def log(self, text, icon="ℹ️"):
        """Send to the log bot: the owner always, plus the Telegram user who hosts this account."""
        logs.log(f"📡 @{self.username or '?'}\n{text}", self.tg_owner, icon)

    # ------------------------------------------------------------ login
    @property
    def logged_in(self):
        return self.cl is not None and self.owner_pk is not None

    def _session_client(self, sessionid, settings=None):
        """Build a client from the sessionid cookie without the library's fragile profile lookup."""
        sid = sessionid.strip().strip('"\'')
        m = re.match(r"^\d+", sid)
        if len(sid) < 30 or not m:
            raise RuntimeError("That doesn't look like a sessionid (it starts with digits then %3A).")
        cl = Client()
        if settings:
            cl.load_settings(settings)
        cl.settings["cookies"] = {"sessionid": sid}
        cl.init()
        pk = m.group()
        cl.authorization_data = {"ds_user_id": pk, "sessionid": sid, "should_use_header_over_cookies": True}
        cl.private.cookies.set("ds_user_id", pk)
        cl.private.headers.update(cl.base_headers)
        cl.private.headers.update({"Authorization": cl.authorization})
        try:                      # prove the session works (this is the call the bot depends on)
            cl.direct_threads(amount=1, thread_message_limit=1)
        except ClientForbiddenError:
            # Session is valid but Instagram is restricting the DM inbox (action block). Keep the
            # login; the poller retries slowly until the restriction lifts.
            self.notify("Warning: Instagram is blocking DM access for this account right now "
                        "(error 1404006). It is logged in and will retry slowly (5 min, then longer). "
                        "Stop sending for a few hours.")
        except LoginRequired:
            raise RuntimeError("Instagram says this session is not valid (expired, logged out, or "
                               "revoked). In the browser, log in again and copy a fresh sessionid.")
        try:
            cl.username = cl.user_info_v1(int(pk)).username
        except Exception:
            cl.username = f"id{pk}"
        return cl, sid

    def _save(self, cl, sid):
        self.dir = os.path.join(config.ACCOUNTS_DIR, str(cl.user_id))
        os.makedirs(self.dir, exist_ok=True)
        cl.dump_settings(os.path.join(self.dir, "session.json"))
        creds = os.path.join(self.dir, "creds.json")
        json.dump({"username": cl.username, "sessionid": sid, "tg_owner": self.tg_owner}, open(creds, "w"))
        os.chmod(creds, 0o600)

    def login_session(self, sessionid):
        cl, sid = self._session_client(sessionid)
        self._save(cl, sid)
        self._attach(cl, cl.username)

    def restore(self, path):
        """Re-login on restart from an account folder (creds.json + session.json)."""
        creds = json.load(open(os.path.join(path, "creds.json")))
        self.tg_owner = creds.get("tg_owner", config.OWNER_ID)
        sess = os.path.join(path, "session.json")
        cl, sid = self._session_client(creds["sessionid"], sess if os.path.exists(sess) else None)
        self._save(cl, sid)
        self._attach(cl, cl.username)

    @staticmethod
    def _clone(cl):
        c2 = Client(settings=cl.get_settings())
        c2.request_timeout = 0
        c2.authorization_data = dict(cl.authorization_data)
        c2.private.cookies.set("ds_user_id", str(cl.user_id))
        c2.private.headers.update(c2.base_headers)
        c2.private.headers.update({"Authorization": c2.authorization})
        c2.username = cl.username
        return c2

    def _attach(self, cl, username):
        self.stopall()
        # Separate connections: one for polling/admin calls, several for sending, so a slow
        # inbox poll never blocks a send and sends run in parallel.
        self.cl, self.username = self._clone(cl), username
        self.senders = [(self._clone(cl), threading.Lock()) for _ in range(config.SEND_WORKERS)]
        self._rr = itertools.count()
        self.ping_cl = self._clone(cl)       # dedicated connection so ping never queues behind polling/sending
        self.ping_lock = threading.Lock()
        self.owner_pk = str(cl.user_id)
        HOSTED_PKS.add(self.owner_pk)
        self.seen.clear()
        self.start_ts = time.time()
        self.started = time.time()
        self.poll_gen += 1
        self.poller = threading.Thread(target=self._poll, args=(self.poll_gen,), daemon=True)
        self.poller.start()

    def logout(self):
        self.stopall()
        self.poll_gen += 1
        if self.dir and os.path.isdir(self.dir):
            shutil.rmtree(self.dir, ignore_errors=True)
        HOSTED_PKS.discard(self.owner_pk)
        self.cl = self.owner_pk = None

    # ------------------------------------------------------------ helpers
    def delay(self, tid=None):
        """Reply delay: this chat's own setting (from !setdelay) if any, else the global default."""
        per = self.state.data.get("chat_delays", {}).get(f"{self.owner_pk}:{tid}")
        return float(per if per is not None else self.state["delay"])

    def set_chat_delay(self, tid, val):
        key = f"{self.owner_pk}:{tid}"
        cd = dict(self.state.data.get("chat_delays", {}))
        if str(val).lower() in ("reset", "default"):
            cd.pop(key, None)
            self.state["chat_delays"] = cd
            return f"this chat now uses the default delay ({self.state['delay']}s)"
        try:
            d = float(val)
            if d < config.MIN_DELAY:
                raise ValueError
        except ValueError:
            return "usage: !setdelay <seconds> (this chat only) or !setdelay reset"
        cd[key] = d
        self.state["chat_delays"] = cd
        return f"delay for this chat set to {d}s"

    def fast_threads(self, limit=4, msgs=5):
        """Small inbox request (the library's default asks for 20 threads and takes ~4s)."""
        cl = self.cl
        params = {
            **cl._direct_request_tracking_params(),
            "visual_message_return_type": "unseen",
            "thread_message_limit": msgs,
            "persistentBadging": "true",
            "limit": limit,
            "is_prefetching": "false",
            "fetch_reason": "initial_snapshot",
            "include_old_mrs": "false",
            "no_pending_badge": "true",
            "push_disabled": cl._bool_to_ig_string(cl.push_disabled),
        }
        res = cl.private_request("direct_v2/inbox/", params=params)
        return [extract_direct_thread(t) for t in res.get("inbox", {}).get("threads", [])]

    def ping(self):
        if not self.logged_in:
            return None
        with self.ping_lock:                 # own client: independent of the poller's lock and connection
            cl = self.ping_cl
            try:
                cl.private_request("direct_v2/get_presence/")   # warm-up: reuses/open the connection
            except Exception:
                pass
            t = time.perf_counter()
            cl.private_request("direct_v2/get_presence/")
            return round((time.perf_counter() - t) * 1000)

    @staticmethod
    def _chunks(text, limit=900):
        sep = SEP if SEP in text else "\n\n"
        out, cur = [], ""
        for block in text.split(sep):
            if cur and len(cur) + len(block) + len(sep) > limit:
                out.append(cur)
                cur = block
            else:
                cur = f"{cur}{sep}{block}" if cur else block
            while len(cur) > limit:
                out.append(cur[:limit])
                cur = cur[limit:]
        if cur:
            out.append(cur)
        return out

    # ------------------------------------------------------------ cooldown
    @property
    def cooling(self):
        return time.time() < self.cool_until

    def cool_left(self):
        return max(0, int(self.cool_until - time.time()))

    def _cool(self, err):
        """Instagram limited this account: stop everything and stay quiet until the wait is over, so the
        limit can clear instead of being extended by more requests."""
        with self._cool_lock:
            if self.cooling:
                return
            now = time.time()
            if now - self.cool_last > COOL_RESET:
                self.cool_level = 0
            wait = COOL_STEPS[min(self.cool_level, len(COOL_STEPS) - 1)]
            self.cool_level += 1
            self.cool_last = now
            self.cool_until = now + wait
            gen = self.poll_gen
        self.stopall()
        self.notify(f"🧊 Instagram limited this account ({type(err).__name__}). It is now cooling down for "
                    f"{wait // 60} min: everything is stopped and nothing is sent or polled until then. "
                    f"It resumes by itself.")

        def wake():
            while gen == self.poll_gen and self.cooling:
                time.sleep(2)
            if gen == self.poll_gen:
                self.notify("✅ Cooldown over, the account is active again. Start your tasks again.")
        threading.Thread(target=wake, daemon=True).start()

    def send(self, thread_id, text, reply_to=None, cancelled=None):
        """cancelled() is checked again right before the request goes out (after waiting for a free
        connection), so a stop command drops everything still queued instead of letting it send."""
        for part in (self._chunks(text) if len(text) > 900 else [text]):
            if part[:1] in ("!", "-"):
                # The account's own messages are read back by the poller. A message that starts with
                # ! or - (menu pieces like "!add @username") would be run as a command, so put an
                # invisible character in front.
                part = "\u200b" + part
            if cancelled and cancelled() or self.cooling:
                return
            cl, lk = self.senders[next(self._rr) % len(self.senders)]
            with lk:
                if cancelled and cancelled():
                    return
                try:
                    cl.direct_send(part, thread_ids=[int(thread_id)], reply_to_message=reply_to)
                except LIMIT_ERRORS as e:
                    self._cool(e)
                    return

    def ping_text(self):
        try:
            ms = self.ping()
        except Exception:
            ms = None
        return f"『 🏓 𝗣𝗢𝗡𝗚 』\n━━━━━━━━━━━━\n➤ 📡 @{self.username}: {fmt_ms(ms)}"

    def task_counts(self, tid=None):
        """What is running, as (label, count) pairs. tid=None counts every chat, otherwise just that chat."""
        def here(k):
            return tid is None or k == tid
        c = {
            "swipe": sum(1 for k in self.tasks if k[0] == "swipe" and here(k[1])),
            "attack": sum(1 for k in self.tasks if k[0] == "attack" and here(k[1])),
            "swipe1": sum(1 for k in self.swipe1 if here(k[0])),
            "swipe2": sum(1 for k in self.swipe2 if here(k)),
            "sreact": sum(1 for k in self.sreact if here(k)),
            "react": sum(1 for k in self.react if here(k[0])),
            "nclock": sum(1 for k in self.nclocks if here(k)),
            "nc": sum(1 for k in self.tasks if k[0] == "nc" and here(k[1])),
        }
        return [(n, v) for n, v in c.items() if v]

    def tasks_line(self, tid=None):
        t = self.task_counts(tid)
        return ", ".join(f"{n} ×{v}" for n, v in t) if t else "none running"

    def uptime_text(self):
        h, r = divmod(int(time.time() - self.started), 3600)
        return f"{h}h {r // 60}m"

    def status_text(self, tid=None, ms=...):
        """Block for one hosted account: ping, uptime, delay and what is running (this chat and overall)."""
        if not self.logged_in:
            return f"➤ 📡 @{self.username}: not logged in"
        if ms is ...:
            try:
                ms = self.ping()
            except Exception:
                ms = None
        if self.cooling:
            ms = None
        out = (f"➤ 📡 @{self.username}: " + (f"🧊 cooling down, {self.cool_left() // 60 + 1} min left" if self.cooling else fmt_ms(ms)) + "\n"
               f"    ⏱ Uptime {self.uptime_text()} · Delay {self.delay(tid)}s")
        if tid is not None:
            out += f"\n    ▸ This chat: {self.tasks_line(tid)}"
        out += f"\n    ▸ All chats: {self.tasks_line()}"
        return out

    def running(self):
        return {
            "tasks": [k for k in self.tasks],
            "nclocks": len(self.nclocks),
            "swipe1": len(self.swipe1),
            "swipe2": len(self.swipe2),
        }

    def stopall(self):
        n = len(self.tasks) + len(self.nclocks) + len(self.swipe1) + len(self.swipe2) + len(self.sreact) + len(self.react)
        for ev in list(self.tasks.values()):
            ev.set()
        self.tasks.clear()
        self.nclocks.clear()
        self.swipe1.clear()
        self.swipe2.clear()
        self.sreact.clear()
        self.react.clear()
        return n

    def stopchat(self, tid, kind=None, uid=None):
        """Stop running commands in ONE chat only. kind: swipe/swipe1/attack/nclock (None = all of them)."""
        n = 0
        for key in list(self.tasks):
            k, ktid = key[0], key[1]
            if ktid != tid or kind not in (None, k):
                continue
            if uid is not None and not (k == "attack" and key[2] == uid):
                continue
            self.tasks.pop(key).set()
            n += 1
        if kind in (None, "swipe1"):
            for key in list(self.swipe1):
                if key[0] == tid and uid in (None, key[1]):
                    del self.swipe1[key]
                    n += 1
        if kind in (None, "react"):
            for key in list(self.react):
                if key[0] == tid and uid in (None, key[1]):
                    del self.react[key]
                    n += 1
        if kind in (None, "sreact") and uid is None and self.sreact.pop(tid, None) is not None:
            n += 1
        if kind in (None, "swipe2") and uid is None and self.swipe2.pop(tid, None) is not None:
            n += 1
        if kind in (None, "nclock") and uid is None and self.nclocks.pop(tid, None) is not None:
            n += 1
        return n

    def _start(self, key, fn, workers=None):
        if key in self.tasks:
            self.tasks[key].set()
        ev = threading.Event()
        self.tasks[key] = ev
        n = workers or max(1, config.SEND_WORKERS)
        alive = [n]

        def run():
            try:
                fn(ev)
            except Exception as e:
                if not ev.is_set():
                    self.notify(f"Task {key} stopped on error: {e}")
                ev.set()
            finally:
                alive[0] -= 1
                if alive[0] == 0 and self.tasks.get(key) is ev:
                    self.tasks.pop(key, None)
        for _ in range(n):
            threading.Thread(target=run, daemon=True).start()

    # ------------------------------------------------------------ polling
    def _poll(self, gen):
        bad = 0
        blocked = 0
        # Spread accounts out so they don't all hit the CPU/network at the same instant.
        time.sleep(random.uniform(0, 1.0))
        while gen == self.poll_gen:
            if self.cooling:
                time.sleep(2)
                continue
            try:
                t0 = time.perf_counter()
                with self.api:
                    threads = self.fast_threads()
                self.last_rtt = round((time.perf_counter() - t0) * 1000)
                bad = 0
                if blocked:
                    self.notify("Instagram DM access is back. The account is working.")
                blocked = 0
                for th in threads:
                    self._thread(th)
            except (ClientThrottledError, RateLimitError, PleaseWaitFewMinutes):
                if gen == self.poll_gen:
                    self._cool(Exception("rate limited"))
            except ClientForbiddenError:
                if gen == self.poll_gen:
                    # restricted: back off 5, 10, 20, 40 min (cap 60) so retries don't prolong the block
                    blocked += 1
                    wait = min(300 * 2 ** (blocked - 1), 3600)
                    if blocked == 1:
                        self.notify("Instagram is still blocking DMs. I'll retry quietly with longer waits; "
                                    "you'll get a message once it works.")
                    end = time.time() + wait
                    while gen == self.poll_gen and time.time() < end:
                        time.sleep(5)
                    continue
            except LoginRequired:
                bad += 1
                if bad >= 3 and gen == self.poll_gen:   # session really logged out by Instagram
                    name = self.username
                    self.logout()                       # stops tasks, deletes saved session files
                    self.notify(f"@{name} was logged out by Instagram. It has been removed; use /login to add it again.")
                    if self.on_dead:
                        self.on_dead(self)
                    return
                time.sleep(5)
            except Exception as e:
                traceback.print_exc()
                self.log(f"poll error: {type(e).__name__}: {e}", "❌")
                time.sleep(5)
            time.sleep(config.POLL_INTERVAL)

    def _thread(self, th):
        tid = th.id
        msgs = sorted(th.messages, key=lambda m: m.timestamp.timestamp())
        users = {str(u.pk): u.username for u in th.users}
        for m in msgs:
            if m.user_id:
                self.latest[(tid, str(m.user_id))] = m
        new = [m for m in msgs if m.id not in self.seen]
        for m in msgs:
            self.seen.add(m.id)
        # name lock: react to changes only
        want = self.nclocks.get(tid)
        if want is not None and th.thread_title != want:
            try:
                with self.api:
                    self.cl.direct_thread_update_title(int(tid), want)
            except Exception as e:
                self.notify(f"Name lock failed: {e}")
        for m in new:
            if m.timestamp.timestamp() < self.start_ts - 2:
                continue
            self._message(th, m, users)

    def _react_async(self, tid, m, emoji, still_on):
        def go():
            try:
                if not still_on():
                    return
                cl, lk = self.senders[next(self._rr) % len(self.senders)]
                with lk:
                    if not still_on():
                        return
                    cl.direct_send_reaction(int(tid), m.id, emoji)
            except Exception as e:
                self.notify(f"react failed: {e}")
        threading.Thread(target=go, daemon=True).start()

    def _deny(self, tid, uid, m, word):
        """Tell a non-admin who tried a real command that they can't (not for random '!text')."""
        if word != "stop" and word not in IG_COMMANDS:
            return
        now = time.time()
        if now - self.denied_at.get((tid, uid), 0) < DENIED_COOLDOWN:
            return
        self.denied_at[(tid, uid)] = now
        self.log(f"blocked !{word} from non-admin {uid} in chat {tid}", "🚫")
        threading.Thread(target=lambda: self._safe_send(tid, DENIED, m), daemon=True).start()

    def _safe_send(self, tid, text, reply_to):
        try:
            self.send(tid, text, reply_to=reply_to)
        except Exception as e:
            self.notify(f"could not send denial: {e}")

    def _is_ig_admin(self, sender):
        return norm(sender) in [norm(a) for a in self.state.data.get(f"ig_admins:{self.owner_pk}", [])]

    def _message(self, th, m, users):
        tid, uid = th.id, str(m.user_id)
        text = (m.text or "").strip()
        sender = users.get(uid) or (self.username if uid == self.owner_pk else "")
        is_owner = uid == self.owner_pk or bool(m.is_sent_by_viewer)
        if text.startswith("!"):
            if is_owner or self._is_ig_admin(sender):
                self.log(f"{text[:200]}\nby @{sender or uid} in chat {tid}", "▶️")
                try:
                    self._command(th, m, text, users, is_owner)
                except Exception as e:
                    self.log(f"command failed: {text[:100]}\n{type(e).__name__}: {e}", "❌")
                    self.send(tid, f"error: {e}")
            else:
                self._deny(tid, uid, m, text[1:].split(" ")[0].lower())
            return
        if text.startswith("-") and text[1:].split(" ")[0].lower() in STOP_KINDS:
            if is_owner or self._is_ig_admin(sender):
                self.log(f"{text[:100]}\nby @{sender or uid} in chat {tid}", "⏹")
                try:
                    self._stop_command(th, text, users, m)
                except Exception as e:
                    self.log(f"command failed: {text[:100]}\n{type(e).__name__}: {e}", "❌")
                    self.send(tid, f"error: {e}")
            else:
                self._deny(tid, uid, m, "stop")
            return
        if is_owner and tid in self.sreact:
            self._react_async(tid, m, self.sreact[tid], lambda: tid in self.sreact)
        elif (tid, uid) in self.react and not is_owner:
            self._react_async(tid, m, self.react[(tid, uid)], lambda: (tid, uid) in self.react)
        if tid in self.swipe2 and not is_owner and uid not in HOSTED_PKS:   # never answer our own other accounts: no reply loops
            def go2(text=self.swipe2[tid], m=m):
                try:
                    self.send(tid, text, reply_to=m, cancelled=lambda: tid not in self.swipe2)
                except Exception as e:
                    self.notify(f"swipe2 failed: {e}")
            threading.Thread(target=go2, daemon=True).start()
        key = (tid, uid)
        if key in self.swipe1 and not is_owner:
            def go(text=self.swipe1[key], m=m):
                try:
                    self.send(tid, text, reply_to=m, cancelled=lambda: key not in self.swipe1)
                except Exception as e:
                    self.notify(f"swipe1 failed: {e}")
            threading.Thread(target=go, daemon=True).start()

    def _find_message(self, th, msg_id):
        """Full message object (with the client_context Instagram needs to thread a reply)."""
        for x in th.messages:
            if x.id == msg_id:
                return x
        try:
            with self.api:
                for x in self.cl.direct_messages(int(th.id), amount=40):
                    if x.id == msg_id:
                        return x
        except Exception:
            pass
        return self._ref(msg_id)

    @staticmethod
    def _ref(msg_id):
        return DirectMessage(id=str(msg_id), timestamp=datetime.now(timezone.utc))

    def _uid_of(self, users, name):
        n = norm(name)
        for pk, un in users.items():
            if norm(un) == n:
                return pk
        return None

    # ------------------------------------------------------------ commands
    def _command(self, th, m, text, users, is_owner):
        tid = th.id
        parts = text.split()
        cmd = parts[0][1:].lower()
        args = parts[1:]
        rest = text[len(parts[0]):].strip()

        def say(t):
            self.send(tid, t)

        if cmd == "menu":
            say(IG_MENU)
        elif cmd == "ping":
            say(self.ping_text())
        elif cmd == "status":
            say("『 📊 𝗦𝗧𝗔𝗧𝗨𝗦 』\n━━━━━━━━━━━━\n" + self.status_text(tid))
        elif cmd == "stopall":
            n = self.stopchat(tid)          # only this chat; Telegram /stopall stops everything
            say(f"stopped everything in this chat ({n})")
        elif cmd == "setdelay":
            say(self.set_chat_delay(tid, args[0] if args else ""))
        elif cmd in ("add", "dis"):
            if not is_owner:
                return say("owner only")
            if not args:
                return say(f"usage: !{cmd} @username")
            say(self.set_admin(f"ig_admins:{self.owner_pk}", args[0], cmd == "add"))
        elif cmd == "kick":
            if not args:
                return say("usage: !kick @username")
            uid = self._uid_of(users, args[0])
            if not uid:
                return say("user not found in this chat")
            if uid == self.owner_pk or uid in HOSTED_PKS:
                return say("can't kick a hosted account")
            with self.api:
                res = self.cl.private_request(
                    f"direct_v2/threads/{tid}/remove_users/",
                    data={"_uuid": self.cl.uuid, "user_ids": json.dumps([uid])},
                    with_signature=False)
            say(f"kicked {args[0]}" if res.get("status") == "ok" else f"could not kick {args[0]}")
        elif cmd == "swipe":
            if not rest:
                return say("usage: !swipe <text> (as a reply to a message)")
            if not m.reply:
                return say("reply to a message with !swipe <text>")
            target = self._find_message(th, m.reply.id)

            def loop(ev):
                while not ev.is_set():
                    self.send(tid, rest, reply_to=target, cancelled=ev.is_set)
                    ev.wait(self.delay(tid))
            self._start(("swipe", tid), loop)
        elif cmd == "swipe1":
            if len(args) < 2:
                return say("usage: !swipe1 @username <text>")
            uid = self._uid_of(users, args[0])
            if not uid:
                return say("user not found in this chat")
            self.swipe1[(tid, uid)] = text.split(None, 2)[2]
            say(f"auto-replying to {args[0]}")
        elif cmd == "swipe2":
            if not rest:
                return say("usage: !swipe2 <text>")
            self.swipe2[tid] = rest
            say("replying to every new message in this chat. Stop with -swipe2 or !stopall")
        elif cmd == "sreact":
            if not args:
                return say("usage: !sreact <emoji>")
            self.sreact[tid] = args[0]
            say(f"reacting {args[0]} to every new message sent from this account in this chat. Stop with -sreact")
        elif cmd == "react":
            if not args:
                return say("usage: !react <emoji> (as a reply to the person's message)")
            if not m.reply:
                return say("reply to that person's message with !react <emoji>")
            target = self._find_message(th, m.reply.id)
            uid = str(getattr(target, "user_id", "") or getattr(m.reply, "user_id", "") or "")
            if not uid or uid == "None":
                return say("could not tell who that message is from")
            self.react[(tid, uid)] = args[0]
            say(f"reacting {args[0]} to every new message from {users.get(uid, 'them')}. Stop with -react")
        elif cmd == "nclock":
            if not rest:
                return say("usage: !nclock <text>")
            if not th.is_group:
                return say("name lock works in group chats")
            if ("nc", tid) in self.tasks:            # a rename loop would fight the lock
                self.tasks.pop(("nc", tid)).set()
            self.nclocks[tid] = rest
            if th.thread_title != rest:
                with self.api:
                    self.cl.direct_thread_update_title(int(tid), rest)
        elif cmd == "nc":
            if not rest:
                return say("usage: !nc <text>")
            if not th.is_group:
                return say("name changer works in group chats")
            self.nclocks.pop(tid, None)               # the lock would fight the loop
            name_hearts = itertools.cycle(NC_HEARTS)

            def loop(ev):
                while not ev.is_set():
                    cl, lk = self.senders[next(self._rr) % len(self.senders)]
                    with lk:
                        if ev.is_set():
                            return
                        try:
                            cl.direct_thread_update_title(int(tid), f"{rest} {next(name_hearts)}")
                        except LIMIT_ERRORS as e:
                            self._cool(e)
                            return
                    ev.wait(self.delay(tid))
            self._start(("nc", tid), loop)      # all sender connections rename in parallel (was one)
            say("changing the group name in a loop. Stop with -nc or !stopall")
        elif cmd == "attack":
            if not args:
                return say("usage: !attack @username")
            uid = self._uid_of(users, args[0])
            if not uid:
                return say("user not found in this chat")
            if not self.state["attacks"]:
                return say("no attack texts saved. Use /add attack <text> in Telegram")

            counter = itertools.count()

            def loop(ev):
                while not ev.is_set():
                    texts = self.state["attacks"]
                    if not texts:
                        return
                    tgt = self.latest.get((tid, uid))
                    if tgt:
                        self.send(tid, texts[next(counter) % len(texts)], reply_to=tgt, cancelled=ev.is_set)
                    ev.wait(self.delay(tid))
            self._start(("attack", tid, uid), loop)
        else:
            say("unknown command. Try !menu")

    def _stop_command(self, th, text, users, m=None):
        """-swipe / -swipe1 [@user] / -attack [@user] / -nclock: stop one kind of command in this chat."""
        tid = th.id
        parts = text.split()
        kind = parts[0][1:].lower()
        uid = None
        if kind == "react" and len(parts) == 1 and m is not None and m.reply:
            t = self._find_message(th, m.reply.id)
            uid = str(getattr(t, "user_id", "") or "") or None
        elif len(parts) > 1 and kind in ("swipe1", "attack", "react"):
            uid = self._uid_of(users, parts[1])
            if not uid:
                return self.send(tid, "user not found in this chat")
        n = self.stopchat(tid, kind, uid)
        self.send(tid, f"stopped {kind}" + (" for that person" if uid else "") if n else f"no {kind} running in this chat")

    def set_delay(self, val):
        return self.state.set_delay(val)

    def set_admin(self, key, user, add):
        return self.state.set_admin(key, user, add)
