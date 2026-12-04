#!/usr/bin/env python3
"""
Habit.Yoga Auto Referral Bot — Firebase Edition
- Scans all panels first, then processes panel-by-panel
- 5-number chunks with parallel batch workers (default 5, configurable up to 10)
- Skips already registered numbers automatically
- Live updating blockquote progress tracker + Stop button
"""

import os, re, json, uuid, asyncio, logging, random, time, base64
from urllib.parse import urlparse, parse_qs
from typing import Optional, List, Dict, Tuple

import aiofiles
import aiohttp
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
)
from telegram.ext import (
    Application, CommandHandler, ConversationHandler,
    MessageHandler, CallbackQueryHandler, filters, ContextTypes,
)

# ════════════════════════════════════════════════════════════════════
# CONFIG
# ════════════════════════════════════════════════════════════════════
BOT_TOKEN = os.getenv(
    "BOT_TOKEN",
    "9138604591:AAE6I1RSTIrW9MY_KxAu-Pnnl0mhiURvAXQ"
).strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "1856777407"))
DATA_FILE = os.getenv("DATA_FILE", "habit_bot_data.json")

BATCH_SIZE = 5            # 5 numbers per batch
PARALLEL_BATCHES = 5      # 5 parallel batches (set to 10 if you want 10 parallel batches)
_BOT_USERNAME = ""

REGISTER_URL = "https://auth-service.habuild.in/public/user/v1/register-user"
LOGIN_URL    = "https://auth-service.habuild.in/public/auth/v1/login"
VERIFY_URL   = "https://auth-service.habuild.in/public/auth/v1/verify-otp"

HEADERS = {
    "accept": "application/json",
    "accept-language": "en-US,en;q=0.9",
    "content-type": "application/json",
    "origin": "https://habit.yoga",
    "referer": "https://habit.yoga/",
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "cross-site",
    "user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) "
                  "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 "
                  "Mobile/15E148 Safari/604.1",
}

# ════════════════════════════════════════════════════════════════════
# EMOJI IDS (tg-emoji, HTML parse mode)
# ════════════════════════════════════════════════════════════════════
E_CHECK = "6267008582294705964"
E_CROSS = "6267000941547885720"
E_PARTY = "6267117038808870117"
E_FIRE  = "6264785189394717307"
E_STAR  = "6267118537752450044"
E_BOLT  = "6267107057304868214"
E_HOUR  = "6267229004311303657"
E_ARROW = "6264699552041801361"
E_GEM   = "6264791387032523779"
E_WARN  = "6267039884016358504"

def em(i: str, fb: str = "•") -> str:
    return f'<tg-emoji emoji-id="{i}">{fb}</tg-emoji>'

# ════════════════════════════════════════════════════════════════════
# DATA & RUNTIME STATE
# ════════════════════════════════════════════════════════════════════
_data: dict = {
    "settings": {
        "global_panels": [],
        "fixed_refer_code": "",
        "force_fixed_code": False,
        "max_per_run": 0,          # 0 = all scanned numbers across panels
        "parallel_batches": PARALLEL_BATCHES,
        "otp_timeout": 45,
    },
    "users": {},
}
_lock = asyncio.Lock()
_stop_flags: Dict[int, asyncio.Event] = {}
_running_users: set = set()

async def load_data():
    global _data
    parent_dir = os.path.dirname(os.path.abspath(DATA_FILE))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    if os.path.exists(DATA_FILE):
        try:
            async with aiofiles.open(DATA_FILE, "r", encoding="utf-8") as f:
                loaded = json.loads(await f.read())
            if isinstance(loaded, dict):
                _data = loaded
        except Exception as e:
            logging.warning(f"load failed: {e}")
    s = _data.setdefault("settings", {})
    for k, v in {
        "global_panels": [], "fixed_refer_code": "",
        "force_fixed_code": False, "max_per_run": 0,
        "parallel_batches": PARALLEL_BATCHES, "otp_timeout": 45,
    }.items():
        s.setdefault(k, v)
    _data.setdefault("users", {})

async def save_data():
    async with _lock:
        try:
            parent_dir = os.path.dirname(os.path.abspath(DATA_FILE))
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            async with aiofiles.open(DATA_FILE, "w", encoding="utf-8") as f:
                await f.write(json.dumps(_data, indent=2, ensure_ascii=False))
        except Exception as e:
            logging.error(f"save failed: {e}")

def get_user(uid: int) -> dict:
    key = str(uid)
    if key not in _data["users"]:
        _data["users"][key] = {
            "name": "", "refer_code": "", "own_panels": [],
            "total_success": 0, "total_attempts": 0,
        }
    u = _data["users"][key]
    u.setdefault("refer_code", "")
    u.setdefault("own_panels", [])
    u.setdefault("total_success", 0)
    u.setdefault("total_attempts", 0)
    u.setdefault("name", "")
    return u

def setting(k, default=None):
    return _data["settings"].get(k, default)

def resolve_refer_code(uid: int) -> str:
    if setting("force_fixed_code") and setting("fixed_refer_code"):
        return setting("fixed_refer_code")
    return get_user(uid).get("refer_code", "")

def all_panels_for(uid: int) -> List[str]:
    u = get_user(uid)
    seen, out = set(), []
    for p in list(setting("global_panels", [])) + list(u.get("own_panels", [])):
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out

def fmt_phone(phone: str) -> str:
    p = re.sub(r"\D", "", phone or "")
    if len(p) == 10 and p[0] in "6789":
        return f"+91{p}"
    if len(p) == 12 and p.startswith("91"):
        return f"+{p}"
    return phone if str(phone).startswith("+") else f"+{p}" if p else phone

# ════════════════════════════════════════════════════════════════════
# HTTP
# ════════════════════════════════════════════════════════════════════
_session: Optional[aiohttp.ClientSession] = None

async def get_session():
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=250, limit_per_host=60, ssl=False),
            timeout=aiohttp.ClientTimeout(total=25, connect=10),
        )
    return _session

async def api_post(url, payload, extra_headers=None, retries=1):
    s = await get_session()
    h = {**HEADERS, **(extra_headers or {})}
    for attempt in range(retries + 1):
        try:
            async with s.post(url, json=payload, headers=h) as r:
                txt = await r.text()
                logging.info(f"POST {url} -> {r.status}: {txt[:180]}")
                if r.status in (200, 201):
                    try:
                        return json.loads(txt), None, r.status
                    except Exception:
                        return None, "invalid json", r.status
                if r.status == 429 and attempt < retries:
                    await asyncio.sleep(4)
                    continue
                return None, f"HTTP {r.status}: {txt[:140]}", r.status
        except asyncio.TimeoutError:
            if attempt < retries:
                await asyncio.sleep(2)
                continue
            return None, "timeout", 0
        except Exception as e:
            return None, str(e), 0

async def api_register(phone, code, name, did, sid):
    intl_phone = fmt_phone(phone)
    return await api_post(REGISTER_URL, {
        "name": name, "phoneNumber": intl_phone, "referredBy": code,
        "sourceData": {
            "type": "Referral",
            "refererurl": f"https://habit.yoga/{code}",
            "timezone": "Asia/Kolkata",
        },
        "experimentMetaInfo": {"deviceId": did, "sessionId": sid},
    }, {"authorization": "Bearer"})

async def api_send_otp(phone, did, sid):
    intl_phone = fmt_phone(phone)
    resp, err, _ = await api_post(LOGIN_URL, {
        "method": "phone_otp", "otpChannel": "sms", "phoneNumber": intl_phone,
        "sourceData": {"type": "portal", "utm_source": "web_app"},
        "experimentMetaInfo": {"deviceId": did, "sessionId": sid},
        "registerUser": False,
    })
    if err:
        return None, err
    if resp and resp.get("message") == "OTP sent to your phone":
        ref = resp.get("data", {}).get("refrence_code")
        if ref:
            return ref, None
    return None, (resp or {}).get("message", "no refrence_code")

async def api_verify_otp(phone, ref, otp, did, sid):
    intl_phone = fmt_phone(phone)
    resp, err, _ = await api_post(VERIFY_URL, {
        "phone": intl_phone, "reference_code": ref, "otp": otp,
        "experimentMetaInfo": {"deviceId": did, "sessionId": sid},
        "registerUser": False,
    })
    return resp, err

# ════════════════════════════════════════════════════════════════════
# FIREBASE
# ════════════════════════════════════════════════════════════════════
def parse_firebase_link(link: str) -> Optional[str]:
    link = (link or "").strip()
    if not link:
        return None
    if link.startswith(("http://", "https://")) and (
        "firebaseio.com" in link or "firebasedatabase.app" in link
    ):
        return link.rstrip("/") + "/"
    p = urlparse(link)
    qs = parse_qs(p.query)
    enc = qs.get("s", [None])[0]
    if not enc:
        return None
    try:
        enc += "=" * (-len(enc) % 4)
        dec = base64.b64decode(enc).decode("utf-8").split("|")[0].strip()
        if "firebaseio.com" not in dec and "firebasedatabase.app" not in dec:
            return None
        return dec.rstrip("/") + "/"
    except Exception:
        return None

def is_online(d) -> bool:
    if not isinstance(d, dict):
        return False
    for k in ("status", "state", "online", "isOnline", "connected", "isConnected"):
        v = d.get(k)
        if v is True or v == 1:
            return True
        if isinstance(v, str) and v.strip().lower() in {
            "true", "online", "connected", "active", "ready"
        }:
            return True
    return False

def extract_phone(dev_msgs) -> Optional[str]:
    if not isinstance(dev_msgs, dict):
        return None
    pats = [
        (re.compile(r"\b(?:\+91|91|0)?([6-9]\d{9})\b"), 10),
        (re.compile(r"\b(?:phone|mobile|number)[\s:]*([6-9]\d{9})\b", re.I), 15),
    ]
    counts = {}
    for m in dev_msgs.values():
        if not isinstance(m, dict):
            continue
        txt = str(m.get("body") or m.get("message") or m.get("text") or "")
        for pat, sc in pats:
            for n in pat.findall(txt):
                counts[n] = counts.get(n, 0) + sc
    if not counts:
        return None
    return max(counts, key=counts.get)

def extract_otp(dev_msgs, trigger_ms) -> Optional[str]:
    for mid in reversed(list(dev_msgs.keys())):
        data = dev_msgs[mid]
        if not isinstance(data, dict):
            continue
        try:
            if int(mid) < (trigger_ms - 30000):
                continue
        except Exception:
            pass
        body = (
            data.get("body") or data.get("message")
            or data.get("text") or data.get("sms") or ""
        )
        m = re.search(r"(?<!\d)(\d{4}|\d{6})(?!\d)", str(body))
        if m:
            return m.group(0)
    return None

async def fetch_online_phones(fb_url: str):
    s = await get_session()
    try:
        async with s.get(f"{fb_url.rstrip('/')}/clients.json", timeout=15) as r:
            clients = await r.json()
        async with s.get(f"{fb_url.rstrip('/')}/messages.json", timeout=15) as r:
            messages = await r.json()
    except Exception as e:
        logging.warning(f"firebase fetch {fb_url}: {e}")
        return []
    if not isinstance(clients, dict):
        return []
    out, seen = [], set()
    for cid, cdata in clients.items():
        if not is_online(cdata):
            continue
        dev = messages.get(str(cid), {}) if isinstance(messages, dict) else {}
        ph = extract_phone(dev)
        if ph and ph not in seen:
            seen.add(ph)
            out.append({"client_id": cid, "phone": ph})
    return out

async def poll_otp(fb_url, client_id, trigger_ms, timeout, stop_event: asyncio.Event):
    s = await get_session()
    steps = max(1, timeout // 2)
    for _ in range(steps):
        if stop_event.is_set():
            return None
        await asyncio.sleep(2)
        if stop_event.is_set():
            return None
        try:
            async with s.get(f"{fb_url}messages/{client_id}.json", timeout=10) as r:
                msgs = await r.json()
            if isinstance(msgs, dict):
                otp = extract_otp(msgs, trigger_ms)
                if otp:
                    return otp
        except Exception:
            continue
    return None

# ════════════════════════════════════════════════════════════════════
# UTILS
# ════════════════════════════════════════════════════════════════════
NAMES = [
    "Aarav", "Vivaan", "Aditya", "Vihaan", "Arjun", "Sai", "Shaurya", "Atharva",
    "Yash", "Dhruv", "Kabir", "Reyansh", "Krishna", "Advik", "Pranav", "Rudra",
    "Ishaan", "Dev", "Ansh", "Anaya", "Aaradhya", "Navya", "Myra", "Ananya",
    "Diya", "Sara", "Ishita", "Aadhya", "Riya", "Raj", "Priya", "Amit", "Neha",
]

def rand_id():
    return str(uuid.uuid4())

def rand_name():
    return random.choice(NAMES)

def extract_code(text: str) -> Optional[str]:
    text = (text or "").strip().rstrip("/")
    if "habit.yoga/" in text:
        text = text.split("habit.yoga/")[-1].split("?")[0].split("/")[0]
    if re.match(r"^[a-zA-Z0-9_]{3,50}$", text):
        return text
    return None

def is_already_registered(reg_resp: dict, err_msg: Optional[str]) -> bool:
    if isinstance(reg_resp, dict):
        try:
            acc = reg_resp.get("result", {}).get("data", {}).get("account", {})
            if acc.get("is_phone_number_verified"):
                return True
            if acc.get("id") and not acc.get("isNewUser", True):
                return True
        except Exception:
            pass
    combined = f"{json.dumps(reg_resp) if isinstance(reg_resp, dict) else ''} {err_msg or ''}".lower()
    return any(k in combined for k in ("already exist", "already registered", "user exists", "exists"))

# ════════════════════════════════════════════════════════════════════
# KEYBOARDS
# ════════════════════════════════════════════════════════════════════
BTN_RUN     = "🚀 Run Workflow"
BTN_STOP    = "🛑 Stop Workflow"
BTN_MYCODE  = "📝 Set Refer Code"
BTN_PANELS  = "📡 My Panels"
BTN_STATS   = "📊 My Stats"
BTN_HELP    = "💡 Help"
BTN_ADMIN   = "👑 Admin Panel"
ALL_BTNS    = [BTN_RUN, BTN_STOP, BTN_MYCODE, BTN_PANELS, BTN_STATS, BTN_HELP, BTN_ADMIN]

def main_menu(uid):
    rows = [
        [BTN_RUN, BTN_STOP],
        [BTN_MYCODE, BTN_PANELS],
        [BTN_STATS, BTN_HELP],
    ]
    if uid == ADMIN_ID:
        rows.append([BTN_ADMIN])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)

def kb_inline(*rows):
    return InlineKeyboardMarkup(rows)

def kb_stop_inline():
    return kb_inline([InlineKeyboardButton("🛑 Stop Workflow", callback_data="stop_workflow")])

def kb_cancel():
    return kb_inline([InlineKeyboardButton("❌ Cancel", callback_data="cancel")])

def kb_admin():
    return kb_inline(
        [InlineKeyboardButton("📡 Global Panels", callback_data="adm_panels")],
        [InlineKeyboardButton("🔒 Fixed Refer Code", callback_data="adm_code")],
        [InlineKeyboardButton("👥 Users", callback_data="adm_users")],
        [InlineKeyboardButton("📣 Broadcast", callback_data="adm_broadcast")],
        [InlineKeyboardButton("📊 Global Stats", callback_data="adm_stats")],
        [InlineKeyboardButton("❌ Close", callback_data="adm_close")],
    )

def kb_panels_mgmt(is_admin=False):
    prefix = "adm_" if is_admin else "usr_"
    return kb_inline(
        [InlineKeyboardButton("➕ Add Panel", callback_data=f"{prefix}panel_add")],
        [InlineKeyboardButton("🗑 Remove Panel", callback_data=f"{prefix}panel_rem")],
        [InlineKeyboardButton("📋 List", callback_data=f"{prefix}panel_list")],
        [InlineKeyboardButton("🔙 Back", callback_data=f"{prefix}back")],
    )

# ════════════════════════════════════════════════════════════════════
# STATES
# ════════════════════════════════════════════════════════════════════
(
    ASK_CODE, ASK_PANEL_ADD,
    ADM_ADD_PANEL, ADM_BROADCAST_MSG,
) = range(4)

# ════════════════════════════════════════════════════════════════════
# WORKFLOW CORE (Scan All -> Panel-by-Panel -> 5-Number Parallel Batches)
# ════════════════════════════════════════════════════════════════════
async def process_one(phone, fb_url, client_id, refer_code, otp_timeout, stop_event: asyncio.Event) -> Tuple[str, str]:
    """
    Returns status in {"ok", "skipped", "fail"} and detail string.
    """
    if stop_event.is_set():
        return "fail", "stopped"

    did, sid = rand_id(), rand_id()
    reg, err, _ = await api_register(phone, refer_code, rand_name(), did, sid)
    if is_already_registered(reg, err):
        return "skipped", "already registered"
    if err:
        return "fail", f"reg: {err}"

    if stop_event.is_set():
        return "fail", "stopped"

    trigger_ms = int(time.time() * 1000)
    otp_did, otp_sid = rand_id(), rand_id()
    ref, err = await api_send_otp(phone, otp_did, otp_sid)
    if err:
        return "fail", f"otp send: {err}"

    otp = await poll_otp(fb_url, client_id, trigger_ms, otp_timeout, stop_event)
    if stop_event.is_set():
        return "fail", "stopped"
    if not otp:
        return "fail", "otp timeout"

    _, err = await api_verify_otp(phone, ref, otp, otp_did, otp_sid)
    if err:
        return "fail", f"verify: {err}"
    return "ok", "verified"

async def run_workflow_bg(bot, chat_id, uid, refer_code, panels, progress_msg, stop_event: asyncio.Event):
    otp_timeout = int(setting("otp_timeout", 45))
    parallel_limit = max(1, min(10, int(setting("parallel_batches", PARALLEL_BATCHES) or PARALLEL_BATCHES)))
    max_per_run = int(setting("max_per_run", 0) or 0)

    ok = fail = skipped = processed = 0
    current_panel_label = "Scanning..."
    current_batch_info = "Idle"
    recent_lines: List[str] = []
    stopped = False
    last_edit = 0.0
    edit_lock = asyncio.Lock()

    def render_live_poll(final_title: Optional[str] = None) -> str:
        header = final_title or f"{em(E_BOLT)} <b>Live Referral Poll</b>"
        feed = "\n".join(recent_lines[-8:]) if recent_lines else "Waiting for batch updates..."
        return (
            f"{header}\n"
            f"<blockquote>"
            f"<b>Panel:</b> {current_panel_label}\n"
            f"<b>Mode:</b> {BATCH_SIZE} nums/batch × {parallel_limit} parallel\n"
            f"<b>Batch:</b> {current_batch_info}\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{em(E_CHECK)} Success: <b>{ok}</b>  |  "
            f"⏭ Skip: <b>{skipped}</b>  |  "
            f"{em(E_CROSS)} Fail: <b>{fail}</b>\n"
            f"🎯 Processed: <b>{processed}</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{feed}"
            f"</blockquote>"
        )

    async def push_live_update(force: bool = False, final_title: Optional[str] = None):
        nonlocal last_edit
        async with edit_lock:
            now = time.monotonic()
            if not force and (now - last_edit) < 1.8:
                return
            last_edit = now
            try:
                await progress_msg.edit_text(
                    render_live_poll(final_title=final_title),
                    parse_mode="HTML",
                    reply_markup=None if final_title else kb_stop_inline(),
                )
            except Exception:
                pass

    _running_users.add(uid)
    try:
        # Phase 1: Scan all panels first
        scanned_by_panel: List[Tuple[int, str, List[dict]]] = []
        total_scanned_phones = 0
        for idx, p_url in enumerate(panels, 1):
            if stop_event.is_set():
                stopped = True
                break
            current_panel_label = f"Scanning {idx}/{len(panels)}"
            current_batch_info = f"<code>{p_url[:36]}</code>"
            await push_live_update(force=True)
            phones = await fetch_online_phones(p_url)
            scanned_by_panel.append((idx, p_url, phones))
            total_scanned_phones += len(phones)
            recent_lines.append(f"🔍 Panel {idx}: {len(phones)} online phone(s)")

        if max_per_run > 0 and total_scanned_phones > max_per_run:
            remaining_cap = max_per_run
            trimmed: List[Tuple[int, str, List[dict]]] = []
            for idx, p_url, phones in scanned_by_panel:
                if remaining_cap <= 0:
                    trimmed.append((idx, p_url, []))
                else:
                    take = phones[:remaining_cap]
                    remaining_cap -= len(take)
                    trimmed.append((idx, p_url, take))
            scanned_by_panel = trimmed

        if not stopped and total_scanned_phones == 0:
            await progress_msg.edit_text(
                f"{em(E_CROSS)} Scanned {len(panels)} panel(s), koi online phone nahi mila.",
                parse_mode="HTML",
            )
            return

        # Phase 2: Process one panel at a time in 5-number chunks with parallel batch workers
        batch_sem = asyncio.Semaphore(parallel_limit)
        stats_lock = asyncio.Lock()

        async def run_five_number_batch(panel_no: int, batch_no: int, chunk: List[dict]):
            nonlocal ok, fail, skipped, processed, stopped
            if stop_event.is_set():
                stopped = True
                return

            async with batch_sem:
                if stop_event.is_set():
                    stopped = True
                    return

                for item in chunk:
                    if stop_event.is_set():
                        stopped = True
                        break

                    phone = item["phone"]
                    cid = item["client_id"]
                    panel_url = item["panel_url"]
                    status, detail = await process_one(
                        phone, panel_url, cid, refer_code, otp_timeout, stop_event
                    )

                    async with stats_lock:
                        processed += 1
                        if status == "ok":
                            ok += 1
                            recent_lines.append(f"✅ <code>{fmt_phone(phone)}</code> (P{panel_no}·B{batch_no}) — {detail}")
                        elif status == "skipped":
                            skipped += 1
                            recent_lines.append(f"⏭ <code>{fmt_phone(phone)}</code> (P{panel_no}·B{batch_no}) — skipped")
                        else:
                            fail += 1
                            recent_lines.append(f"❌ <code>{fmt_phone(phone)}</code> (P{panel_no}·B{batch_no}) — {detail}")

                    await push_live_update(force=False)
                    if stop_event.is_set():
                        stopped = True
                        break
                    await asyncio.sleep(random.uniform(1.0, 2.0))

        for panel_no, panel_url, phones in scanned_by_panel:
            if stop_event.is_set():
                stopped = True
                break
            if not phones:
                continue

            current_panel_label = f"<b>{panel_no}/{len(scanned_by_panel)}</b> (<code>{panel_url[:32]}</code>)"
            chunks = [
                [
                    {
                        "phone": item["phone"],
                        "client_id": item["client_id"],
                        "panel_url": panel_url,
                    }
                    for item in phones[i:i + BATCH_SIZE]
                ]
                for i in range(0, len(phones), BATCH_SIZE)
            ]

            current_batch_info = f"{len(chunks)} batch(es) of {BATCH_SIZE} ({len(phones)} phones)"
            await push_live_update(force=True)

            tasks = [
                asyncio.create_task(run_five_number_batch(panel_no, b_idx, ch))
                for b_idx, ch in enumerate(chunks, 1)
            ]
            await asyncio.gather(*tasks)

        u = get_user(uid)
        u["total_success"] = u.get("total_success", 0) + ok
        u["total_attempts"] = u.get("total_attempts", 0) + processed
        await save_data()

        final_heading = (
            f"{em(E_WARN)} <b>Live Poll Stopped</b>"
            if stopped else
            f"{em(E_PARTY)} <b>Live Poll Complete</b>"
        )
        current_batch_info = "Stopped" if stopped else "Finished"
        await push_live_update(force=True, final_title=final_heading)

    finally:
        _running_users.discard(uid)
        _stop_flags.pop(uid, None)

# ════════════════════════════════════════════════════════════════════
# MENU DISPLAY
# ════════════════════════════════════════════════════════════════════
async def send_menu(target, ctx, uid, edit=False):
    u = get_user(uid)
    name = u.get("name") or "Dost"
    rc = u.get("refer_code") or "—"
    panels = all_panels_for(uid)
    p_batches = max(1, min(10, int(setting("parallel_batches", PARALLEL_BATCHES) or PARALLEL_BATCHES)))
    text = (
        f"{em(E_FIRE)} <b>Habit.Yoga Auto Referral</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>{name}</b>\n"
        f"📝 Refer Code: <code>{rc}</code>\n"
        f"📡 Panels: <b>{len(panels)}</b>\n"
        f"⚡ Batch: <b>{BATCH_SIZE}</b> nums × <b>{p_batches}</b> parallel\n"
        f"{em(E_CHECK)} Success: <b>{u.get('total_success',0)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👇 Option choose karo:"
    )
    if edit and hasattr(target, "edit_text"):
        try:
            await target.edit_text(text, parse_mode="HTML")
        except Exception:
            pass
    elif isinstance(target, int):
        await ctx.bot.send_message(target, text, parse_mode="HTML", reply_markup=main_menu(uid))
    else:
        await target.reply_text(text, parse_mode="HTML", reply_markup=main_menu(uid))

# ════════════════════════════════════════════════════════════════════
# /start
# ════════════════════════════════════════════════════════════════════
async def start_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    u = get_user(uid)
    if not u["name"]:
        u["name"] = update.effective_user.first_name or ""
        await save_data()
    await send_menu(update.message, ctx, uid)
    return ConversationHandler.END

# ════════════════════════════════════════════════════════════════════
# BUTTON HANDLERS
# ════════════════════════════════════════════════════════════════════
async def btn_set_code(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"{em(E_ARROW)} Apna Habit.Yoga referral link ya code bhejo:\n\n"
        f"<code>https://habit.yoga/yourcode</code>\n"
        f"ya sirf: <code>yourcode</code>",
        parse_mode="HTML", reply_markup=kb_cancel(),
    )
    return ASK_CODE

async def receive_code(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    code = extract_code(update.message.text or "")
    if not code:
        await update.message.reply_text(
            f"{em(E_CROSS)} Invalid code. Dobara bhejo:\n"
            f"<code>https://habit.yoga/yourcode</code>",
            parse_mode="HTML", reply_markup=kb_cancel(),
        )
        return ASK_CODE
    u = get_user(uid)
    u["refer_code"] = code
    await save_data()
    await update.message.reply_text(
        f"{em(E_CHECK)} Refer code saved: <code>{code}</code>\n"
        f"{em(E_BOLT)} Ab {BTN_RUN} dabao!",
        parse_mode="HTML", reply_markup=main_menu(uid),
    )
    return ConversationHandler.END

async def btn_run(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid in _running_users:
        await update.message.reply_text(
            f"{em(E_WARN)} Workflow already chal raha hai. Rokne ke liye {BTN_STOP} dabao.",
            parse_mode="HTML", reply_markup=main_menu(uid),
        )
        return ConversationHandler.END

    code = resolve_refer_code(uid)
    if not code:
        await update.message.reply_text(
            f"{em(E_WARN)} Pehle refer code set karo — {BTN_MYCODE} dabao.",
            parse_mode="HTML", reply_markup=main_menu(uid),
        )
        return ConversationHandler.END

    panels = all_panels_for(uid)
    if not panels:
        await update.message.reply_text(
            f"{em(E_WARN)} Koi firebase panel nahi hai.\n"
            f"Admin se global panel add karwao ya {BTN_PANELS} se apna add karo.",
            parse_mode="HTML", reply_markup=main_menu(uid),
        )
        return ConversationHandler.END

    stop_ev = asyncio.Event()
    _stop_flags[uid] = stop_ev

    progress_msg = await update.message.reply_text(
        f"{em(E_BOLT)} <b>Live Referral Poll</b>\n"
        f"<blockquote>Scanning {len(panels)} panel(s)...</blockquote>",
        parse_mode="HTML",
        reply_markup=kb_stop_inline(),
    )
    asyncio.create_task(run_workflow_bg(
        ctx.bot, update.effective_chat.id, uid, code, panels, progress_msg, stop_ev,
    ))
    return ConversationHandler.END

async def btn_stop(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    ev = _stop_flags.get(uid)
    if uid in _running_users and ev:
        ev.set()
        await update.message.reply_text(
            f"{em(E_WARN)} Stop signal bhej diya gaya hai. Live poll ruk raha hai...",
            parse_mode="HTML", reply_markup=main_menu(uid),
        )
    else:
        await update.message.reply_text(
            "Koi workflow abhi chal nahi raha hai.",
            reply_markup=main_menu(uid),
        )
    return ConversationHandler.END

async def btn_my_panels(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    panels = get_user(update.effective_user.id).get("own_panels", [])
    lines = [f"{em(E_STAR)} <b>Your Panels ({len(panels)}):</b>\n"]
    if not panels:
        lines.append("<i>koi nahi</i>")
    else:
        for i, p in enumerate(panels, 1):
            lines.append(f"{i}. <code>{p}</code>")
    await update.message.reply_text(
        "\n".join(lines), parse_mode="HTML",
        reply_markup=kb_panels_mgmt(is_admin=False),
    )
    return ConversationHandler.END

async def btn_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    u = get_user(uid)
    text = (
        f"{em(E_STAR)} <b>Your Stats</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📝 Refer Code: <code>{u.get('refer_code','—') or '—'}</code>\n"
        f"📡 Panels: <b>{len(all_panels_for(uid))}</b>\n"
        f"{em(E_CHECK)} Success: <b>{u.get('total_success',0)}</b>\n"
        f"🎯 Attempts: <b>{u.get('total_attempts',0)}</b>"
    )
    await update.message.reply_text(
        text, parse_mode="HTML", reply_markup=main_menu(uid)
    )
    return ConversationHandler.END

async def btn_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = (
        f"{em(E_GEM)} <b>Help</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"1. {BTN_MYCODE} -> habit.yoga code save karo\n"
        f"2. {BTN_PANELS} -> 1 ya multiple Firebase panels add karo\n"
        f"3. {BTN_RUN} -> pehle sab panels scan honge, phir ek-ek panel ke 5-5 ke batches parallel chalenge\n"
        f"4. Already registered numbers auto-skip honge\n"
        f"5. {BTN_STOP} -> chalte live poll ko rokne ke liye"
    )
    await update.message.reply_text(
        text, parse_mode="HTML", reply_markup=main_menu(update.effective_user.id)
    )
    return ConversationHandler.END

# ════════════════════════════════════════════════════════════════════
# CALLBACKS
# ════════════════════════════════════════════════════════════════════
async def callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    uid = update.effective_user.id

    if data == "stop_workflow":
        ev = _stop_flags.get(uid)
        if uid in _running_users and ev:
            ev.set()
            try:
                await q.edit_message_text(
                    f"{em(E_WARN)} <b>Stopping workflow...</b>",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        else:
            try:
                await q.edit_message_text("Workflow already stopped.")
            except Exception:
                pass
        return ConversationHandler.END

    if data == "cancel":
        try:
            await q.edit_message_text("❌ Cancelled.")
        except Exception:
            pass
        await send_menu(q.message, ctx, uid, edit=False)
        return ConversationHandler.END

    if data == "usr_panel_add":
        await q.edit_message_text(
            f"{em(E_ARROW)} Firebase panel URL bhejo:\n"
            f"<code>https://xxx.firebaseio.com/</code>\n"
            f"ya short link with <code>?s=</code>\n\n"
            f"<i>(Ek saath multiple URLs bhi bhej sakte ho, line-by-line)</i>",
            parse_mode="HTML",
            reply_markup=kb_cancel(),
        )
        return ASK_PANEL_ADD

    if data == "usr_panel_rem":
        u = get_user(uid)
        panels = u.get("own_panels", [])
        if not panels:
            await q.edit_message_text("Koi panel nahi hai.")
            return ConversationHandler.END
        rows = [
            [InlineKeyboardButton(f"🗑 {i+1}. {p[:40]}", callback_data=f"usr_del_{i}")]
            for i, p in enumerate(panels)
        ]
        rows.append([InlineKeyboardButton("🔙 Back", callback_data="usr_back")])
        await q.edit_message_text("Kaunsa remove karna hai?", reply_markup=kb_inline(*rows))
        return ConversationHandler.END

    if data.startswith("usr_del_"):
        idx = int(data.split("_")[2])
        u = get_user(uid)
        panels = u.get("own_panels", [])
        if 0 <= idx < len(panels):
            removed = panels.pop(idx)
            await save_data()
            await q.edit_message_text(
                f"{em(E_CHECK)} Removed:\n<code>{removed}</code>",
                parse_mode="HTML",
            )
        return ConversationHandler.END

    if data == "usr_back":
        try:
            await q.edit_message_text("🔙 Back")
        except Exception:
            pass
        await send_menu(q.message, ctx, uid)
        return ConversationHandler.END

    if data == "usr_panel_list":
        panels = get_user(uid).get("own_panels", [])
        lines = [f"{em(E_STAR)} <b>Your Panels ({len(panels)}):</b>\n"]
        if not panels:
            lines.append("<i>empty</i>")
        for i, p in enumerate(panels, 1):
            lines.append(f"{i}. <code>{p}</code>")
        try:
            await q.edit_message_text(
                "\n".join(lines), parse_mode="HTML", reply_markup=kb_panels_mgmt()
            )
        except Exception:
            pass
        return ConversationHandler.END

    if uid != ADMIN_ID:
        return ConversationHandler.END

    if data == "adm_panels":
        await q.edit_message_text(
            f"{em(E_STAR)} <b>Global Panels</b>\n"
            f"Total: <b>{len(setting('global_panels', []))}</b>",
            parse_mode="HTML", reply_markup=kb_panels_mgmt(is_admin=True),
        )
        return ConversationHandler.END

    if data == "adm_panel_add":
        await q.edit_message_text(
            "Firebase panel URL bhejo (global):\n<i>(Multiple allowed)</i>",
            parse_mode="HTML",
            reply_markup=kb_cancel(),
        )
        return ADM_ADD_PANEL

    if data == "adm_panel_rem":
        gp = setting("global_panels", [])
        if not gp:
            await q.edit_message_text("Koi panel nahi.")
            return ConversationHandler.END
        rows = [
            [InlineKeyboardButton(f"🗑 {i+1}. {p[:40]}", callback_data=f"adm_del_{i}")]
            for i, p in enumerate(gp)
        ]
        rows.append([InlineKeyboardButton("🔙 Back", callback_data="adm_back")])
        await q.edit_message_text("Kaunsa remove?", reply_markup=kb_inline(*rows))
        return ConversationHandler.END

    if data.startswith("adm_del_"):
        idx = int(data.split("_")[2])
        gp = setting("global_panels", [])
        if 0 <= idx < len(gp):
            removed = gp.pop(idx)
            await save_data()
            await q.edit_message_text(
                f"{em(E_CHECK)} Removed: <code>{removed}</code>",
                parse_mode="HTML",
            )
        return ConversationHandler.END

    if data == "adm_panel_list":
        gp = setting("global_panels", [])
        lines = [f"{em(E_STAR)} <b>Global Panels ({len(gp)}):</b>\n"]
        for i, p in enumerate(gp, 1):
            lines.append(f"{i}. <code>{p}</code>")
        if not gp:
            lines.append("<i>empty</i>")
        try:
            await q.edit_message_text(
                "\n".join(lines), parse_mode="HTML",
                reply_markup=kb_panels_mgmt(is_admin=True),
            )
        except Exception:
            pass
        return ConversationHandler.END

    if data == "adm_back":
        await show_admin(q, uid)
        return ConversationHandler.END

    if data == "adm_code":
        cur = setting("fixed_refer_code", "") or "—"
        state = "🟢 ON" if setting("force_fixed_code") else "🔴 OFF"
        await q.edit_message_text(
            f"{em(E_WARN)} <b>Fixed Refer Code</b>\n"
            f"Status: <b>{state}</b>\n"
            f"Current: <code>{cur}</code>\n\n"
            f"Commands:\n"
            f"<code>/setcode yourcode</code> — set + enable\n"
            f"<code>/unforce</code> — disable (users use own)\n"
            f"<code>/clearcode</code> — clear",
            parse_mode="HTML",
            reply_markup=kb_inline([InlineKeyboardButton("🔙 Back", callback_data="adm_back")]),
        )
        return ConversationHandler.END

    if data == "adm_users":
        users = _data.get("users", {})
        lines = [f"{em(E_STAR)} <b>Users ({len(users)}):</b>\n"]
        for i, (uid_s, u) in enumerate(users.items(), 1):
            lines.append(
                f"{i}. <code>{uid_s}</code> "
                f"{u.get('name','?')[:15]} — "
                f"{em(E_CHECK)} {u.get('total_success',0)} | "
                f"code: <code>{u.get('refer_code','—')[:20]}</code>"
            )
            if i >= 50:
                lines.append("... +more")
                break
        txt = "\n".join(lines)
        try:
            await q.edit_message_text(
                txt[:4000], parse_mode="HTML",
                reply_markup=kb_inline([InlineKeyboardButton("🔙 Back", callback_data="adm_back")]),
            )
        except Exception as e:
            await q.edit_message_text(f"Error: {e}")
        return ConversationHandler.END

    if data == "adm_broadcast":
        await q.edit_message_text("Broadcast message bhejo:", reply_markup=kb_cancel())
        return ADM_BROADCAST_MSG

    if data == "adm_stats":
        users = _data.get("users", {})
        total_s = sum(u.get("total_success", 0) for u in users.values())
        total_a = sum(u.get("total_attempts", 0) for u in users.values())
        await q.edit_message_text(
            f"{em(E_STAR)} <b>Global Stats</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"👥 Users: <b>{len(users)}</b>\n"
            f"📡 Global Panels: <b>{len(setting('global_panels', []))}</b>\n"
            f"{em(E_CHECK)} Total Success: <b>{total_s}</b>\n"
            f"🎯 Total Attempts: <b>{total_a}</b>\n"
            f"🔒 Fixed Code: <b>{'ON' if setting('force_fixed_code') else 'OFF'}</b>",
            parse_mode="HTML",
            reply_markup=kb_inline([InlineKeyboardButton("🔙 Back", callback_data="adm_back")]),
        )
        return ConversationHandler.END

    if data == "adm_close":
        try:
            await q.edit_message_text("✅ Closed.")
        except Exception:
            pass
        return ConversationHandler.END

    return ConversationHandler.END

async def show_admin(q_or_msg, uid):
    users = _data.get("users", {})
    text = (
        f"{em(E_STAR)} <b>Admin Panel</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Users: <b>{len(users)}</b>\n"
        f"📡 Global Panels: <b>{len(setting('global_panels', []))}</b>\n"
        f"🔒 Fixed Code: <b>{'ON' if setting('force_fixed_code') else 'OFF'}</b>\n"
        f"📝 Code: <code>{setting('fixed_refer_code','') or '—'}</code>"
    )
    if hasattr(q_or_msg, "edit_message_text"):
        try:
            await q_or_msg.edit_message_text(text, parse_mode="HTML", reply_markup=kb_admin())
        except Exception:
            pass
    else:
        await q_or_msg.reply_text(text, parse_mode="HTML", reply_markup=kb_admin())

# ════════════════════════════════════════════════════════════════════
# ADMIN COMMANDS
# ════════════════════════════════════════════════════════════════════
async def admin_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("❌ Access denied.")
        return ConversationHandler.END
    await show_admin(update.message, update.effective_user.id)
    return ConversationHandler.END

async def btn_admin_panel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("❌ Access denied.")
        return ConversationHandler.END
    await show_admin(update.message, update.effective_user.id)
    return ConversationHandler.END

async def cmd_setcode(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    args = ctx.args or []
    if not args:
        await update.message.reply_text("Usage: /setcode yourcode")
        return
    code = extract_code(args[0])
    if not code:
        await update.message.reply_text("Invalid code")
        return
    _data["settings"]["fixed_refer_code"] = code
    _data["settings"]["force_fixed_code"] = True
    await save_data()
    await update.message.reply_text(
        f"{em(E_CHECK)} Fixed code ON: <code>{code}</code>\n"
        f"Ab sab users yahi code use karenge.",
        parse_mode="HTML",
    )

async def cmd_unforce(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    _data["settings"]["force_fixed_code"] = False
    await save_data()
    await update.message.reply_text(
        f"{em(E_CHECK)} Fixed mode OFF. Users apna code use karenge.",
        parse_mode="HTML",
    )

async def cmd_clearcode(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    _data["settings"]["fixed_refer_code"] = ""
    _data["settings"]["force_fixed_code"] = False
    await save_data()
    await update.message.reply_text("✅ Cleared.")

# ════════════════════════════════════════════════════════════════════
# PANEL INPUT HANDLERS (Bulk Support Added)
# ════════════════════════════════════════════════════════════════════
async def receive_panel_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    text = update.message.text or ""
    lines = text.split("\n")
    added = []
    u = get_user(uid)

    for line in lines:
        line = line.strip()
        if not line:
            continue
        url = parse_firebase_link(line)
        if url and url not in u.get("own_panels", []):
            u.setdefault("own_panels", []).append(url)
            added.append(url)

    if not added:
        await update.message.reply_text(
            f"{em(E_CROSS)} No valid new firebase URL(s) found. Dobara bhejo:",
            parse_mode="HTML",
            reply_markup=kb_cancel(),
        )
        return ASK_PANEL_ADD

    await save_data()
    await update.message.reply_text(
        f"{em(E_CHECK)} Added <b>{len(added)}</b> panel(s):\n" + "\n".join(added),
        parse_mode="HTML", reply_markup=main_menu(uid),
    )
    return ConversationHandler.END

async def adm_receive_add_panel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return ConversationHandler.END
    text = update.message.text or ""
    lines = text.split("\n")
    added = []
    gp = _data["settings"].setdefault("global_panels", [])

    for line in lines:
        line = line.strip()
        if not line:
            continue
        url = parse_firebase_link(line)
        if url and url not in gp:
            gp.append(url)
            added.append(url)

    if not added:
        await update.message.reply_text("❌ No valid new URL(s) found. Dobara:", reply_markup=kb_cancel())
        return ADM_ADD_PANEL

    await save_data()
    await update.message.reply_text(
        f"{em(E_CHECK)} Added <b>{len(added)}</b> Global panel(s):\n" + "\n".join(added),
        parse_mode="HTML",
    )
    return ConversationHandler.END

async def adm_receive_broadcast(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return ConversationHandler.END
    msg = update.message.text or ""
    users = list(_data.get("users", {}).keys())
    sent = fail = 0
    status = await update.message.reply_text(f"Sending to {len(users)} users...")
    for u_str in users:
        try:
            await ctx.bot.send_message(
                int(u_str), f"📣 <b>Admin:</b>\n\n{msg}", parse_mode="HTML"
            )
            sent += 1
            await asyncio.sleep(0.04)
        except Exception:
            fail += 1
    await status.edit_text(f"✅ Sent: {sent}  ❌ Fail: {fail}")
    return ConversationHandler.END

# ════════════════════════════════════════════════════════════════════
# CANCEL / UNKNOWN / ERROR
# ════════════════════════════════════════════════════════════════════
async def cancel_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "❌ Cancelled.", reply_markup=main_menu(update.effective_user.id)
    )
    return ConversationHandler.END

async def unknown(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👇 Button se select karo:", reply_markup=main_menu(update.effective_user.id)
    )

async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    logging.error(f"Exception while handling update: {context.error}")

# ════════════════════════════════════════════════════════════════════
# SETUP
# ════════════════════════════════════════════════════════════════════
NOT_BTN = filters.TEXT & ~filters.COMMAND & ~filters.Regex(
    "^(" + "|".join(re.escape(b) for b in ALL_BTNS) + ")$"
)

async def post_init(app):
    global _BOT_USERNAME
    await load_data()
    me = await app.bot.get_me()
    _BOT_USERNAME = me.username or ""
    logging.info(f"Bot @{_BOT_USERNAME} ready")

async def post_shutdown(app):
    global _session
    await save_data()
    if _session and not _session.closed:
        await _session.close()

def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .concurrent_updates(True)
        .connection_pool_size(128)
        .connect_timeout(10)
        .read_timeout(30)
        .write_timeout(30)
        .build()
    )

    conv = ConversationHandler(
        entry_points=[
            CommandHandler("start", start_cmd),
            CommandHandler("admin", admin_cmd),
            MessageHandler(filters.Regex(f"^{re.escape(BTN_RUN)}$"), btn_run),
            MessageHandler(filters.Regex(f"^{re.escape(BTN_STOP)}$"), btn_stop),
            MessageHandler(filters.Regex(f"^{re.escape(BTN_MYCODE)}$"), btn_set_code),
            MessageHandler(filters.Regex(f"^{re.escape(BTN_PANELS)}$"), btn_my_panels),
            MessageHandler(filters.Regex(f"^{re.escape(BTN_ADMIN)}$"), btn_admin_panel),
            CallbackQueryHandler(callback),
        ],
        states={
            ASK_CODE:          [MessageHandler(NOT_BTN, receive_code)],
            ASK_PANEL_ADD:     [MessageHandler(NOT_BTN, receive_panel_add)],
            ADM_ADD_PANEL:     [MessageHandler(NOT_BTN, adm_receive_add_panel)],
            ADM_BROADCAST_MSG: [MessageHandler(NOT_BTN, adm_receive_broadcast)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_cmd),
            CallbackQueryHandler(callback),
            MessageHandler(filters.Regex(f"^{re.escape(BTN_STOP)}$"), btn_stop),
            MessageHandler(filters.Regex(f"^{re.escape(BTN_STATS)}$"), btn_stats),
            MessageHandler(filters.Regex(f"^{re.escape(BTN_HELP)}$"), btn_help),
            MessageHandler(filters.Regex(f"^{re.escape(BTN_ADMIN)}$"), btn_admin_panel),
        ],
        per_user=True,
        per_chat=True,
        allow_reentry=True,
        conversation_timeout=600,
    )

    app.add_handler(conv)
    app.add_handler(CommandHandler("setcode", cmd_setcode))
    app.add_handler(CommandHandler("unforce", cmd_unforce))
    app.add_handler(CommandHandler("clearcode", cmd_clearcode))
    app.add_handler(MessageHandler(filters.Regex(f"^{re.escape(BTN_STOP)}$"), btn_stop))
    app.add_handler(MessageHandler(filters.Regex(f"^{re.escape(BTN_STATS)}$"), btn_stats))
    app.add_handler(MessageHandler(filters.Regex(f"^{re.escape(BTN_HELP)}$"), btn_help))
    app.add_handler(MessageHandler(filters.Regex(f"^{re.escape(BTN_ADMIN)}$"), btn_admin_panel))
    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, unknown))
    app.add_error_handler(on_error)

    print(f"🚀 Running. Admin ID: {ADMIN_ID}")
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
