import os, time, random, sqlite3, threading, asyncio, secrets, hashlib, contextlib
import httpx
from fastapi.concurrency import run_in_threadpool
from fastapi import FastAPI, Request, Header
from fastapi.responses import JSONResponse, FileResponse, PlainTextResponse

DB = os.getenv("DB_PATH", "data.db")
START = int(os.getenv("START_COINS", "500"))
DAILY = int(os.getenv("DAILY_REWARD", "100"))
COOLDOWN = int(os.getenv("DAILY_COOLDOWN", "10800"))
ADMIN = os.getenv("ADMIN_TOKEN", "")
MAXBET = 150_000_000_000
lock = threading.RLock()
db = sqlite3.connect(DB, check_same_thread=False, isolation_level=None)
db.executescript("""
create table if not exists users(id text primary key, coins integer not null, daily_at real default 0);
create table if not exists licenses(key text primary key, uid text, owner text, created real, last_used real);
create table if not exists rounds(uid text, game text, bet integer, mult real, primary key(uid, game));
create table if not exists peers(uid text primary key, phone text, usernames text);""")
for col in ("owner text", "created real", "last_used real"):  # миграция старой базы
    try:
        db.execute("alter table licenses add column " + col)
    except Exception:
        pass
for k in os.getenv("LICENSES", "").replace(";", ",").split(","):
    if k.strip():
        db.execute("insert or ignore into licenses(key) values(?)", (k.strip().upper(),))

# шанс успеха шага и рост множителя для раундовых игр
ROUNDS = {"mines": (0.75, 1.25), "tower": (0.70, 1.30), "roc": (0.60, 1.50)}
RED = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}


class Err(Exception):
    def __init__(self, detail, code=400, **extra):
        self.detail, self.code, self.extra = detail, code, extra


@contextlib.asynccontextmanager
async def lifespan(_):
    cleanup()
    if BOT and PUBLIC:
        await run_in_threadpool(lambda: tg("setWebhook", url=f"{PUBLIC}/tg/{HOOK}", allowed_updates=["message"]))
    task = asyncio.create_task(cleaner())
    yield
    task.cancel()


app = FastAPI(title="OxyOstGram API", lifespan=lifespan)


@app.exception_handler(Err)
async def _err(_, e):
    return JSONResponse({"ok": False, "error": "API_ERROR", "detail": e.detail, **e.extra}, status_code=e.code)


async def jb(r):
    try:
        d = await r.json()
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def user(uid):
    uid = str(uid or "").strip()
    if not uid.isdigit():
        raise Err("Bad telegram id")
    db.execute("insert or ignore into users(id, coins) values(?,?)", (uid, START))
    return uid


def coins(u):
    return db.execute("select coins from users where id=?", (u,)).fetchone()[0]


def add(u, n):
    db.execute("update users set coins=coins+? where id=?", (n, u))


def auth(u, key):
    key = str(key or "").strip().upper()
    row = db.execute("select uid from licenses where key=?", (key,)).fetchone()
    if not row:
        raise Err("Invalid license key", 403)
    if row[0] is None:
        db.execute("update licenses set uid=? where key=?", (u, key))  # первая активация привязывает ключ
    elif row[0] != u:
        raise Err("License belongs to another account", 403)
    db.execute("update licenses set last_used=? where key=?", (time.time(), key))


def bet_of(d):
    try:
        b = int(d.get("amount"))
    except Exception:
        raise Err("Bad amount")
    if not 1 <= b <= MAXBET:
        raise Err("Bad amount")
    return b


def take(u, b):
    c = coins(u)
    if c < b:
        raise Err("Insufficient balance", 400, coins=c)
    add(u, -b)


def result(u, bet, payout, outcome, **extra):
    add(u, payout)
    return {"ok": True, "outcome": outcome, "bet": bet, "payout": payout,
            "net": payout - bet, "coins": coins(u), **extra}


async def ident(r, field="telegram_id", uid=None):
    d = await jb(r)
    u = user(uid if uid is not None else d.get(field))
    auth(u, d.get("key"))
    return d, u


# ───────── лицензия ─────────
@app.api_route("/licenses.txt", methods=["GET", "HEAD"], response_class=PlainTextResponse)
def licenses():
    with lock:
        return "\n".join(x[0] for x in db.execute("select key from licenses order by key"))


# ───────── кошелёк ─────────
@app.get("/balance/{uid}")
def balance(uid: str):
    with lock:
        return {"ok": True, "coins": coins(user(uid))}


@app.post("/daily/{uid}")
async def daily(uid: str, r: Request):
    with lock:
        d, u = await ident(r, uid=uid)
        last, now = db.execute("select daily_at from users where id=?", (u,)).fetchone()[0], time.time()
        if now - last < COOLDOWN:
            raise Err({"retry_after_seconds": int(COOLDOWN - (now - last))}, 429)
        add(u, DAILY)
        db.execute("update users set daily_at=? where id=?", (now, u))
        return {"ok": True, "reward": DAILY, "coins": coins(u), "cooldown_seconds": COOLDOWN}


@app.get("/top")
def top(limit: int = 10):
    with lock:
        rows = db.execute("select id, coins from users order by coins desc limit ?", (max(1, min(limit, 100)),)).fetchall()
        return {"ok": True, "top": [{"rank": i + 1, "telegram_id": x[0], "coins": x[1]} for i, x in enumerate(rows)]}


@app.get("/profile/{uid}")
def profile(uid: str):
    with lock:
        u = user(uid)
        c = coins(u)
        rank = db.execute("select count(*) from users where coins>?", (c,)).fetchone()[0] + 1
        return {"ok": True, "coins": c, "rank": rank}


@app.post("/transfer")
async def transfer(r: Request):
    with lock:
        d, s = await ident(r, "sender_id")
        t = user(d.get("recipient_id"))
        if s == t:
            raise Err("Cannot transfer to same account")
        try:
            n = int(d.get("amount"))
        except Exception:
            raise Err("Bad amount")
        if not 1 <= n <= 1_000_000_000:
            raise Err("Bad amount")
        take(s, n)
        add(t, n)
        return {"ok": True, "sender_balance": coins(s)}


# ───────── игры ─────────
@app.post("/game/start")
async def game_start(r: Request):
    with lock:
        d, u = await ident(r)
        g = str(d.get("game", "")).lower()
        if g not in ROUNDS:
            raise Err("Unknown game")
        if db.execute("select 1 from rounds where uid=? and game=?", (u, g)).fetchone():
            raise Err("Раунд уже идёт: сделай шаг или забери выплату")
        b = bet_of(d)
        take(u, b)
        db.execute("insert into rounds values(?,?,?,1.0)", (u, g, b))
        return {"ok": True, "game": g, "bet": b, "multiplier": 1.0}


def get_round(u, g):
    if g not in ROUNDS:
        raise Err("Unknown game")
    row = db.execute("select bet, mult from rounds where uid=? and game=?", (u, g)).fetchone()
    if not row:
        raise Err("Раунд не найден", 404)
    return row


@app.post("/game/step/{game}")
async def game_step(game: str, telegram_id: str, r: Request):
    with lock:
        d, u = await ident(r, uid=telegram_id)
        bet, mult = get_round(u, game)
        p, grow = ROUNDS[game]
        if random.random() < p:
            mult = round(mult * grow, 4)
            db.execute("update rounds set mult=? where uid=? and game=?", (mult, u, game))
            return {"ok": True, "multiplier": round(mult, 2), "cashout": int(bet * mult)}
        db.execute("delete from rounds where uid=? and game=?", (u, game))
        return {"ok": True, "outcome": "loss", "bet": bet, "coins": coins(u)}


@app.post("/game/cashout/{game}")
async def game_cashout(game: str, telegram_id: str, r: Request):
    with lock:
        d, u = await ident(r, uid=telegram_id)
        bet, mult = get_round(u, game)
        if mult <= 1:
            raise Err("Сначала сделай хотя бы один успешный шаг")
        db.execute("delete from rounds where uid=? and game=?", (u, game))
        return result(u, bet, int(bet * mult), "cashout", multiplier=round(mult, 2))


@app.post("/game/{game}")
async def game_simple(game: str, r: Request):
    with lock:
        d, u = await ident(r)
        if game not in ("fut", "bas", "casino"):
            raise Err("Unknown game")
        b = bet_of(d)
        take(u, b)
        x = random.random()
        if game == "fut":
            m, o = (1.9, "goal") if x < 0.5 else (0, "miss")
        elif game == "bas":
            m, o = (2.1, "score") if x < 0.45 else (0, "rim")
        else:
            m, o = (20, "jackpot") if x < 0.02 else (2, "win") if x < 0.30 else (0, "loss")
        return result(u, b, int(b * m), o)


@app.post("/roulette")
async def roulette(r: Request):
    with lock:
        d, u = await ident(r)
        b = bet_of(d)
        ch = str(d.get("choice", "")).lower()
        if not (ch in ("red", "black") or (ch.isdigit() and 0 <= int(ch) <= 36)):
            raise Err("Bad choice")
        take(u, b)
        n = random.randint(0, 36)
        color = "green" if n == 0 else "red" if n in RED else "black"
        won = (n == int(ch)) if ch.isdigit() else (color == ch)
        m = (36 if ch.isdigit() else 2) if won else 0
        res = result(u, b, b * m, "win" if won else "loss", number=n, color=color, won=won, multiplier=m)
        return res


# ───────── реестр профилей ─────────
@app.post("/peer/sync")
async def peer_sync(r: Request):
    with lock:
        d, u = await ident(r)
        phone = "".join(c for c in str(d.get("phone") or "") if c.isdigit())[:15]
        names = [str(x)[:64] for x in (d.get("usernames") or []) if x][:10]
        if phone or names:
            db.execute("insert or replace into peers values(?,?,?)", (u, phone, "\n".join(names)))
        else:
            db.execute("delete from peers where uid=?", (u,))
        return {"ok": True}


@app.post("/peer/lookup")
async def peer_lookup(r: Request):
    with lock:
        d, u = await ident(r)
        targets = {str(t) for t in (d.get("targets") or [])}
        rows = db.execute("select uid, phone, usernames from peers").fetchall()
        return {"ok": True, "peers": {x[0]: {"phone": x[1], "usernames": [n for n in x[2].split("\n") if n]}
                                      for x in rows if not targets or x[0] in targets}}


# ───────── админка (заголовок X-Admin-Token) ─────────
def adm(t):
    if not ADMIN or t != ADMIN:
        raise Err("Forbidden", 403)


@app.post("/admin/license")
async def admin_add(r: Request, x_admin_token: str = Header(None)):
    adm(x_admin_token)
    k = str((await jb(r)).get("key", "")).strip().upper()
    if not k:
        raise Err("No key")
    with lock:
        db.execute("insert or ignore into licenses(key) values(?)", (k,))
    return {"ok": True, "key": k}


@app.delete("/admin/license/{key}")
def admin_del(key: str, x_admin_token: str = Header(None)):
    adm(x_admin_token)
    with lock:
        db.execute("delete from licenses where key=?", (key.upper(),))
    return {"ok": True}


@app.post("/admin/coins")
async def admin_coins(r: Request, x_admin_token: str = Header(None)):
    adm(x_admin_token)
    d = await jb(r)
    with lock:
        u = user(d.get("telegram_id"))
        add(u, int(d.get("amount", 0)))
        return {"ok": True, "coins": coins(u)}


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return {"ok": True}


@app.api_route("/", methods=["GET", "HEAD"])
def index():
    return FileResponse(os.path.join(os.path.dirname(__file__), "index.html"))


# ───────── Telegram-бот: личные ключи ─────────
BOT = os.getenv("BOT_TOKEN", "")
PUBLIC = (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
HOOK = hashlib.sha256((BOT + "oxy").encode()).hexdigest()[:32]
KEY_TTL = float(os.getenv("KEY_TTL_HOURS", "24")) * 3600      # неиспользованный ключ удаляется через N часов
INACTIVE = float(os.getenv("INACTIVE_DAYS", "30")) * 86400    # ключ без активности удаляется через N дней


def tg(method, **p):
    try:
        return httpx.post(f"https://api.telegram.org/bot{BOT}/{method}", json=p, timeout=10).json()
    except Exception:
        return {}


def cleanup():
    now = time.time()
    with lock:
        db.execute("delete from licenses where owner is not null and "
                   "((last_used is null and created<?) or (last_used is not null and last_used<?))",
                   (now - KEY_TTL, now - INACTIVE))


async def cleaner():
    while True:
        await asyncio.sleep(600)
        await run_in_threadpool(cleanup)


def make_key(owner):
    k = "OXY-" + "-".join(secrets.token_hex(2).upper() for _ in range(4))
    db.execute("insert into licenses(key, uid, owner, created) values(?,?,?,?)", (k, owner, owner, time.time()))
    return k


def key_text(k, head):
    hrs = int(KEY_TTL // 3600)
    return (f"{head}\n\n<code>{k}</code>\n\nКлюч работает только на твоём Telegram-аккаунте. "
            f"Вставь его в плагине OxyOstGram. Если не активировать за {hrs} ч, он удалится.")


def handle(u):
    m = u.get("message") or {}
    chat, frm = m.get("chat") or {}, m.get("from") or {}
    if chat.get("type") != "private" or not frm.get("id") or not m.get("text"):
        return
    uid, cmd = str(frm["id"]), m["text"].split()[0].split("@")[0].lower()

    def say(t):
        tg("sendMessage", chat_id=chat["id"], text=t, parse_mode="HTML")

    with lock:
        cleanup()
        row = db.execute("select key, created, last_used from licenses where owner=?", (uid,)).fetchone()
        if cmd in ("/start", "/key"):
            say(key_text(row[0], "🔑 Твой ключ:") if row else key_text(make_key(uid), "✅ Ключ создан:"))
        elif cmd == "/newkey":
            db.execute("delete from licenses where owner=?", (uid,))
            say(key_text(make_key(uid), "🔄 Новый ключ (старый удалён):"))
        elif cmd == "/delkey":
            db.execute("delete from licenses where owner=?", (uid,))
            say("🗑 Ключ удалён." if row else "У тебя нет ключа.")
        elif cmd == "/status":
            if not row:
                say("Ключа нет. Создай: /key")
            elif row[2]:
                say("✅ Ключ активен, последний раз использовался " + time.strftime("%d.%m.%Y %H:%M", time.gmtime(row[2])) + " UTC.")
            else:
                left = max(0, int((row[1] + KEY_TTL - time.time()) // 60))
                say(f"⏳ Ключ ещё не использован. Удалится через {left // 60} ч {left % 60} мин.")
        else:
            say("Команды:\n/key — получить ключ\n/newkey — заменить ключ\n/delkey — удалить ключ\n/status — состояние ключа")


@app.post("/tg/{secret}")
async def tg_hook(secret: str, r: Request):
    if not BOT or secret != HOOK:
        raise Err("Forbidden", 403)
    await run_in_threadpool(handle, await jb(r))
    return {"ok": True}
