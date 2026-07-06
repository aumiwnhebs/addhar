"""
Aadhaar Seva Bot
  /start → menu with 4 options:
    1. 📱 Download Aadhaar via Mobile  (auto captcha, full PDF)
    2. 📥 Download Aadhaar via EID      (auto captcha, full PDF)
    3. 💳 Add Credit
    4. 👤 My Account
  /admin  → admin panel (ADMIN_CHAT_ID only)
"""

import asyncio
import base64
import logging
import uuid
import warnings
from datetime import datetime, timedelta
from io import BytesIO

warnings.filterwarnings("ignore")

import requests as http_requests
from pymongo import MongoClient, ReturnDocument

# ─── Credentials ──────────────────────────────────────────────────────────────
BOT_TOKEN      = "8901287688:AAFMva8manJFDQg8tglJtM5GPUd-6fceb7o"
ADMIN_CHAT_ID  = 7972440762          # Only this ID can use /admin
PAYMENT_HANDLE = "@RAVIBHAI0P"       # Payment contact

# ─── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(format="%(asctime)s [%(levelname)s] %(message)s", level=logging.INFO)
for lib in ["telegram", "telegram.ext", "telegram.bot", "httpx", "httpcore", "urllib3", "httpx._client"]:
    logging.getLogger(lib).setLevel(logging.WARNING)

logger = logging.getLogger("aadhaar-bot")

# ══════════════════════════════════════════════════════════════════════════════
#  DATABASE — MongoDB Atlas
# ══════════════════════════════════════════════════════════════════════════════

MONGO_URI = "mongodb+srv://knandkk07_db_user:aWk1TK5hq55dlKqx@cluster0.kacitkb.mongodb.net/?appName=Cluster0"

_mongo_client: MongoClient | None = None

def _col():
    global _mongo_client
    if _mongo_client is None:
        _mongo_client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
    return _mongo_client["aadhaar_bot"]["users"]


def db_init():
    _col().create_index("chat_id", unique=True)
    logger.info("[DB] MongoDB connected ✅")


def db_get_user(chat_id: int) -> dict | None:
    return _col().find_one({"chat_id": chat_id}, {"_id": 0})


def db_ensure_user(chat_id: int, username: str = "") -> tuple[dict, bool]:
    """Get user, create with 1 free credit if new. Returns (user, is_new)."""
    existing = db_get_user(chat_id)
    if existing is None:
        doc = {
            "chat_id":         chat_id,
            "username":        username or "",
            "credits":         1,
            "unlimited_until": None,
            "created_at":      datetime.utcnow().isoformat(),
        }
        _col().insert_one(doc)
        logger.info(f"[DB] New user {chat_id} — 1 free credit granted")
        return db_get_user(chat_id), True
    if username and existing.get("username") != username:
        _col().update_one({"chat_id": chat_id}, {"$set": {"username": username}})
    return db_get_user(chat_id), False


def db_has_credit(chat_id: int) -> bool:
    user = db_get_user(chat_id)
    if not user:
        return False
    if user.get("unlimited_until"):
        try:
            until = datetime.fromisoformat(user["unlimited_until"])
            if datetime.utcnow() < until:
                return True
        except Exception:
            pass
    return (user.get("credits") or 0) >= 1


def db_deduct_credit(chat_id: int):
    """Deduct 1 credit. Skip if user has active unlimited plan."""
    user = db_get_user(chat_id)
    if not user:
        return
    if user.get("unlimited_until"):
        try:
            until = datetime.fromisoformat(user["unlimited_until"])
            if datetime.utcnow() < until:
                return
        except Exception:
            pass
    _col().update_one(
        {"chat_id": chat_id, "credits": {"$gt": 0}},
        {"$inc": {"credits": -1}},
    )
    logger.info(f"[DB] 1 credit deducted from {chat_id}")


def db_add_credits(chat_id: int, credits: int):
    _col().update_one(
        {"chat_id": chat_id},
        {"$inc": {"credits": credits}},
        upsert=True,
    )
    logger.info(f"[DB] +{credits} credits added to {chat_id}")


def db_set_unlimited(chat_id: int, days: int = 30):
    until = (datetime.utcnow() + timedelta(days=days)).isoformat()
    _col().update_one(
        {"chat_id": chat_id},
        {"$set": {"unlimited_until": until}},
        upsert=True,
    )
    logger.info(f"[DB] Unlimited plan set for {chat_id} until {until}")


def db_all_users() -> list[dict]:
    return list(_col().find({}, {"_id": 0}).sort("created_at", -1).limit(100))


# ══════════════════════════════════════════════════════════════════════════════
#  HTTP HEADERS
# ══════════════════════════════════════════════════════════════════════════════

def _headers(txn: str) -> dict:
    return {
        "x-request-id":       txn,
        "appid":              "MYAADHAAR",
        "sec-ch-ua-platform": '"Android"',
        "Accept-Language":    "en-IN,en-US;q=0.9,en;q=0.8",
        "sec-ch-ua":          '"Android WebView";v="149", "Chromium";v="149", "Not)A;Brand";v="24"',
        "sec-ch-ua-mobile":   "?1",
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android; K) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.6099.144 Mobile Safari/537.36"
        ),
        "Accept":           "application/json, text/plain, */*",
        "Content-Type":     "application/json",
        "Origin":           "https://myaadhaar.uidai.gov.in",
        "Referer":          "https://myaadhaar.uidai.gov.in/",
        "X-Requested-With": "in.gov.app",
        "Sec-Fetch-Site":   "same-site",
        "Sec-Fetch-Mode":   "cors",
        "Sec-Fetch-Dest":   "empty",
        "Accept-Encoding":  "gzip, deflate, br, zstd",
    }


# ══════════════════════════════════════════════════════════════════════════════
#  UIDAI API FUNCTIONS
# ══════════════════════════════════════════════════════════════════════════════

def api_get_captcha(txn: str) -> dict:
    url  = "https://tathya.uidai.gov.in/audioCaptchaService/api/captcha/v3/generation"
    body = {"captchaLength": "6", "captchaType": "2", "audioCaptchaRequired": True}
    last_err = None
    for attempt in range(3):
        try:
            current_txn = str(uuid.uuid4()) if attempt > 0 else txn
            logger.info(f"[CAPTCHA] Attempt {attempt+1}/3 — txn={current_txn[:8]}...")
            r = http_requests.post(url, json=body, headers=_headers(current_txn), timeout=40)
            logger.info(f"[CAPTCHA] HTTP {r.status_code} — size={len(r.content)} bytes")
            r.raise_for_status()
            data = r.json()
            if data.get("imageBase64"):
                logger.info(f"[CAPTCHA] ✅ Image received — txnId={data.get('transactionId','')[:12]}")
                return data
            else:
                logger.warning(f"[CAPTCHA] imageBase64 missing — response keys: {list(data.keys())}")
        except Exception as e:
            logger.error(f"[CAPTCHA] Attempt {attempt+1} fail: {type(e).__name__}: {e}")
            last_err = e
    raise last_err or Exception("Captcha fetch failed after 3 attempts")


def api_send_otp(eid: str, id_type: str, captcha_txn: str,
                 captcha: str, txn: str) -> dict:
    url  = "https://tathya.uidai.gov.in/unifiedAppAuthService/api/v2/generate/aadhaar/otp"
    body = {
        "eidNumber":     eid,
        "idType":        id_type,
        "captchaTxnId":  captcha_txn,
        "captchaValue":  captcha,
        "transactionId": txn,
        "resendOTP":     False,
    }
    logger.info(f"[OTP-DL] Sending OTP for EID={eid[:10]}...")
    r = http_requests.post(url, json=body, headers=_headers(txn), timeout=20)
    logger.info(f"[OTP-DL] HTTP {r.status_code} — {r.text[:200]}")
    r.raise_for_status()
    return r.json()


def api_download_aadhaar(eid: str, otp: str, otp_txn: str,
                          txn: str, mask: bool = False) -> dict:
    url     = "https://tathya.uidai.gov.in/downloadAadhaarService/api/aadhaar/download"
    headers = _headers(txn)
    headers["transactionId"] = txn
    body = {"eid": eid, "mask": mask, "otp": otp, "otpTxnId": otp_txn}
    logger.info(f"[DOWNLOAD] Downloading Aadhaar EID={eid[:10]} mask={mask}...")
    r = http_requests.post(url, json=body, headers=headers, timeout=60)
    logger.info(f"[DOWNLOAD] HTTP {r.status_code} — {r.text[:200]}")
    r.raise_for_status()
    return r.json()


def api_send_otp_uid(uid: str, captcha_txn: str, captcha: str, txn: str) -> dict:
    """Send OTP for Aadhaar Number based download."""
    url  = "https://tathya.uidai.gov.in/unifiedAppAuthService/api/v2/generate/aadhaar/otp"
    body = {
        "uidNumber":     uid,
        "captchaTxnId":  captcha_txn,
        "captchaValue":  captcha,
        "transactionId": txn,
        "resendOTP":     False,
    }
    logger.info(f"[OTP-UID] Sending OTP for UID={uid[:6]}...")
    r = http_requests.post(url, json=body, headers=_headers(txn), timeout=20)
    logger.info(f"[OTP-UID] HTTP {r.status_code} — {r.text[:200]}")
    r.raise_for_status()
    return r.json()


def api_download_aadhaar_uid(uid: str, otp: str, otp_txn: str,
                              txn: str, mask: bool = False) -> dict:
    """Download Aadhaar PDF using Aadhaar Number (UID)."""
    url     = "https://tathya.uidai.gov.in/downloadAadhaarService/api/aadhaar/download"
    headers = _headers(txn)
    headers["transactionId"] = txn
    body = {"uid": uid, "mask": mask, "otp": otp, "otpTxnId": otp_txn}
    logger.info(f"[DOWNLOAD-UID] Downloading Aadhaar UID={uid[:6]} mask={mask}...")
    r = http_requests.post(url, json=body, headers=headers, timeout=60)
    logger.info(f"[DOWNLOAD-UID] HTTP {r.status_code} — {r.text[:200]}")
    r.raise_for_status()
    return r.json()


def api_retrieve_eid(mobile: str, name: str, captcha_txn: str,
                     captcha: str, txn: str, otp: str = "",
                     otp_txn: str = "") -> dict:
    url  = "https://tathya.uidai.gov.in/retrieveEidUid/ext/v1/generic/retrieveuideid"
    body = {
        "mobileNumber": mobile,
        "name":         name,
        "option":       "EID",
        "captchaTxnId": captcha_txn,
        "captcha":      captcha,
        "resendOtp":    False,
    }
    if otp:
        body["otp"] = otp
    if otp_txn:
        body["otpTxnId"] = otp_txn
    step = "OTP-verify" if otp else "OTP-send"
    logger.info(f"[EID-{step}] mobile={mobile} name={name} captcha={captcha} otp_txn={otp_txn}")
    r = http_requests.post(url, json=body, headers=_headers(txn), timeout=20)
    logger.info(f"[EID-{step}] HTTP {r.status_code} — {r.text[:500]}")
    r.raise_for_status()
    return r.json()


# ══════════════════════════════════════════════════════════════════════════════
#  HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def clean_digits(text: str) -> str:
    return "".join(c for c in text if c.isdigit())


def _error_msg(result: dict) -> str:
    return (
        result.get("message")
        or result.get("errorDetails", {}).get("messageEnglish")
        or (result.get("responseData") or {}).get("message")
        or result.get("errorCode")
        or "Unknown error"
    )


_TECH_KEYWORDS = (
    "captcha", "txn", "uuid", "ConnectTimeout", "Max retries",
    "ConnectTimeoutError", "tathya.uidai", "HTTPSConnectionPool",
    "socket", "SSLError", "RemoteDisconnected", "ChunkedEncodingError",
)


def _safe_server_error(raw: str) -> str:
    low = raw.lower()
    if any(k.lower() in low for k in _TECH_KEYWORDS):
        return "Service temporarily unavailable. Please try again later."
    return raw[:300] if raw else "Unknown error."


def is_admin(update) -> bool:
    return update.effective_chat.id == ADMIN_CHAT_ID


def uidai_error_text(e: Exception) -> str:
    err = str(e)
    if any(x in err for x in ("tathya.uidai.gov.in", "ConnectTimeout", "Max retries", "ConnectTimeoutError")):
        return (
            "⚠️ *Connection Failed: UIDAI Server Unreachable*\n\n"
            "The UIDAI server is blocked from this location. "
            "It requires an Indian IP address to function.\n\n"
            "🔧 *Fix:* Run this bot on a server with an Indian IP.\n\n"
            "Type */cancel* to reset the session."
        )
    return f"❌ Error: `{err[:200]}`\n\nType */cancel* to reset the session."


def _credit_status_text(user: dict) -> str:
    """Build a human-readable account status line."""
    unlimited_until = user.get("unlimited_until")
    if unlimited_until:
        try:
            until = datetime.fromisoformat(unlimited_until)
            if datetime.utcnow() < until:
                remaining = (until - datetime.utcnow()).days
                return f"♾️ *Unlimited Plan* — expires in *{remaining} day(s)*"
        except Exception:
            pass
    credits = user.get("credits", 0)
    return f"💳 *Credits:* {credits}"


# ══════════════════════════════════════════════════════════════════════════════
#  AUTO-CAPTCHA SOLVER
# ══════════════════════════════════════════════════════════════════════════════

try:
    import ddddocr as _ddddocr
    _ocr = _ddddocr.DdddOcr(show_ad=False)
    logger.info("[OCR] ddddocr loaded ✅")
except Exception as _e:
    _ocr = None
    logger.warning(f"[OCR] ddddocr not available: {_e}")


def solve_captcha(image_b64: str) -> str:
    if _ocr is None:
        raise RuntimeError("ddddocr not installed — run: pip install ddddocr")
    img_bytes = base64.b64decode(image_b64)
    return _ocr.classification(img_bytes).strip()


def _sync_auto_retrieve_otp(mobile: str, name: str, max_retries: int = 10) -> dict:
    last_err = "Unknown"
    for attempt in range(max_retries):
        try:
            txn          = str(uuid.uuid4())
            captcha_data = api_get_captcha(txn)
            captcha_text = solve_captcha(captcha_data.get("imageBase64", ""))
            captcha_txn  = captcha_data.get("transactionId", "")
            logger.info(f"[AUTO-EID] Attempt {attempt+1}/{max_retries}: captcha='{captcha_text}'")

            result    = api_retrieve_eid(mobile, name, captcha_txn, captcha_text, txn)
            resp_data = result.get("responseData", {})
            otp_sent  = resp_data.get("otpSent", False)
            otp_txn   = resp_data.get("otpTxnId", "")

            if otp_sent and otp_txn:
                logger.info(f"[AUTO-EID] ✅ OTP sent on attempt {attempt+1}")
                return {
                    "success":     True,
                    "otp_txn":     otp_txn,
                    "txn":         txn,
                    "captcha_txn": captcha_txn,
                    "captcha":     captcha_text,
                }

            last_err = _error_msg(result) or str(result)[:300]
            logger.warning(f"[AUTO-EID] Attempt {attempt+1} fail: {last_err}")

        except Exception as e:
            if hasattr(e, "response") and e.response is not None:
                try:
                    res_json = e.response.json()
                    last_err = _error_msg(res_json) or str(res_json)[:300]
                except Exception:
                    last_err = f"{e.response.status_code}: {e.response.text[:200]}"
            else:
                last_err = str(e)
            logger.error(f"[AUTO-EID] Attempt {attempt+1} exception: {e}")

    return {"success": False, "error": last_err}


def _sync_auto_download_otp(eid: str, max_retries: int = 10) -> dict:
    last_err = "Unknown"
    for attempt in range(max_retries):
        try:
            txn          = str(uuid.uuid4())
            captcha_data = api_get_captcha(txn)
            captcha_text = solve_captcha(captcha_data.get("imageBase64", ""))
            captcha_txn  = captcha_data.get("transactionId", "")
            logger.info(f"[AUTO-DL] Attempt {attempt+1}/{max_retries}: captcha='{captcha_text}'")

            result     = api_send_otp(eid, "eid", captcha_txn, captcha_text, txn)
            status     = result.get("status", "")
            otp_txn    = result.get("txnId", "")
            error_code = result.get("errorCode", "")

            if otp_txn and not error_code and (not status or status.lower() == "success"):
                logger.info(f"[AUTO-DL] ✅ OTP sent on attempt {attempt+1}")
                return {"success": True, "otp_txn": otp_txn, "txn": txn}

            last_err = _error_msg(result)
            logger.warning(f"[AUTO-DL] Attempt {attempt+1} fail: {last_err}")

        except Exception as e:
            last_err = str(e)
            logger.error(f"[AUTO-DL] Attempt {attempt+1} exception: {e}")

    return {"success": False, "error": last_err}


def _sync_auto_download_otp_uid(uid: str, max_retries: int = 10) -> dict:
    """Auto-solve captcha and send PDF-download OTP using Aadhaar Number."""
    last_err = "Unknown"
    for attempt in range(max_retries):
        try:
            txn          = str(uuid.uuid4())
            captcha_data = api_get_captcha(txn)
            captcha_text = solve_captcha(captcha_data.get("imageBase64", ""))
            captcha_txn  = captcha_data.get("transactionId", "")
            logger.info(f"[AUTO-UID] Attempt {attempt+1}/{max_retries}: captcha='{captcha_text}'")

            result     = api_send_otp_uid(uid, captcha_txn, captcha_text, txn)
            status     = result.get("status", "")
            otp_txn    = result.get("txnId", "")
            error_code = result.get("errorCode", "")

            if otp_txn and not error_code and (not status or status.lower() == "success"):
                logger.info(f"[AUTO-UID] ✅ OTP sent on attempt {attempt+1}")
                return {"success": True, "otp_txn": otp_txn, "txn": txn}

            last_err = _error_msg(result)
            logger.warning(f"[AUTO-UID] Attempt {attempt+1} fail: {last_err}")

        except Exception as e:
            last_err = str(e)
            logger.error(f"[AUTO-UID] Attempt {attempt+1} exception: {e}")

    return {"success": False, "error": last_err}


def _send_pdf(pdf_b64: str, eid: str, cust_name: str = "") -> BytesIO:
    pdf_bytes    = base64.b64decode(pdf_b64)
    pdf_buf      = BytesIO(pdf_bytes)
    pdf_buf.name = "aadhaar.pdf"
    pdf_buf.seek(0)
    return pdf_buf


# ══════════════════════════════════════════════════════════════════════════════
#  CONVERSATION STATES
# ══════════════════════════════════════════════════════════════════════════════

DL_ASK_EID          = 0
DL_ASK_OTP          = 1
MOB_ASK_MOBILE      = 2
MOB_ASK_OTP1        = 3
MOB_ASK_OTP2        = 4
MENU                = 5
ADMIN_MENU          = 6
UID_ASK_UID         = 7   # Enter 12-digit Aadhaar number → auto captcha + OTP → wait for OTP
UID_ASK_OTP         = 8   # Enter OTP → download full PDF
MOB_ASK_NAME_CHOICE = 9
MOB_ASK_NAME_INPUT  = 10

sessions: dict = {}


# ══════════════════════════════════════════════════════════════════════════════
#  CREDIT PLANS UI HELPER
# ══════════════════════════════════════════════════════════════════════════════

PLANS = [
    ("💳 20 Credits — $5",          "PLAN_20"),
    ("💳 50 Credits — $10",         "PLAN_50"),
    ("💳 100 Credits — $17",        "PLAN_100"),
    ("♾️ 1 Month Unlimited — $50",  "PLAN_UNLIMITED"),
]


def _plans_text(username: str, chat_id: int) -> str:
    uname = f"@{username}" if username else f"ID: {chat_id}"
    return (
        "💳 *Add Credits*\n\n"
        "Choose a plan and tap to request it.\n"
        "Our team will contact you to complete payment.\n\n"
        f"📋 *Available Plans:*\n"
        "• 20 Credits — $5\n"
        "• 50 Credits — $10\n"
        "• 100 Credits — $17\n"
        "• 1 Month Unlimited — $50"
    )


# ══════════════════════════════════════════════════════════════════════════════
#  /start — Main Menu
# ══════════════════════════════════════════════════════════════════════════════

async def cmd_start(update, context) -> int:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.ext import ConversationHandler

    chat_id    = update.effective_chat.id
    username   = update.effective_user.username or ""
    first_name = update.effective_user.first_name or "User"

    user, is_new = db_ensure_user(chat_id, username)
    sessions.pop(chat_id, None)

    welcome = "🎁 *Welcome! You received 1 free credit to get started.*\n\n" if is_new else ""

    credits   = user.get("credits", 0)
    unl_until = user.get("unlimited_until")
    if unl_until:
        try:
            until = datetime.fromisoformat(unl_until)
            if datetime.utcnow() < until:
                credit_line = "♾️ Unlimited Plan active"
            else:
                credit_line = f"💳 Credits: *{credits}*"
        except Exception:
            credit_line = f"💳 Credits: *{credits}*"
    else:
        credit_line = f"💳 Credits: *{credits}*"

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📲  Number → Aadhaar",             callback_data="OPT_MOBILE")],
        [InlineKeyboardButton("🆔  EID → Aadhaar",               callback_data="OPT_DOWNLOAD")],
        [InlineKeyboardButton("🔏  Aadhaar Number → Full Aadhaar", callback_data="OPT_UID")],
        [InlineKeyboardButton("💳  Add Credit",                   callback_data="OPT_ADD_CREDIT")],
        [InlineKeyboardButton("👤  My Account",                   callback_data="OPT_ACCOUNT")],
    ])
    await update.message.reply_text(
        f"{welcome}👋 *Hello, {first_name}!*\n"
        f"{credit_line}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📋 Choose an option below:",
        reply_markup=kb,
        parse_mode="Markdown",
    )
    return MENU


async def got_menu(update, context) -> int:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.ext import ConversationHandler

    query    = update.callback_query
    await query.answer()
    chat_id  = query.message.chat_id
    username     = update.effective_user.username or ""
    user, _      = db_ensure_user(chat_id, username)
    sessions[chat_id] = {}

    # ── My Account ─────────────────────────────────────────────────────────
    if query.data == "OPT_ACCOUNT":
        first_name = update.effective_user.first_name or ""
        await query.edit_message_text(
            f"👤 *My Account*\n\n"
            f"🙍 Name: *{first_name}*\n"
            f"🆔 Chat ID: `{chat_id}`\n"
            f"{_credit_status_text(user)}\n\n"
            "Use /start to go back to the menu.",
            parse_mode="Markdown",
        )
        return ConversationHandler.END

    # ── Add Credit ──────────────────────────────────────────────────────────
    if query.data == "OPT_ADD_CREDIT":
        ravi_url = f"https://t.me/{PAYMENT_HANDLE.lstrip('@')}"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("💳 20 Credits — $5",         url=ravi_url)],
            [InlineKeyboardButton("💳 50 Credits — $10",        url=ravi_url)],
            [InlineKeyboardButton("💳 100 Credits — $17",       url=ravi_url)],
            [InlineKeyboardButton("♾️ 1 Month Unlimited — $50", url=ravi_url)],
            [InlineKeyboardButton("🔙 Back",                    callback_data="OPT_BACK")],
        ])
        await query.edit_message_text(
            _plans_text(username, chat_id),
            reply_markup=kb,
            parse_mode="Markdown",
        )
        return MENU

    # ── Back to main menu ───────────────────────────────────────────────────
    if query.data == "OPT_BACK":
        first_name = update.effective_user.first_name or "User"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📲  Number → Aadhaar",             callback_data="OPT_MOBILE")],
            [InlineKeyboardButton("🆔  EID → Aadhaar",               callback_data="OPT_DOWNLOAD")],
            [InlineKeyboardButton("🔏  Aadhaar Number → Full Aadhaar", callback_data="OPT_UID")],
            [InlineKeyboardButton("💳  Add Credit",                   callback_data="OPT_ADD_CREDIT")],
            [InlineKeyboardButton("👤  My Account",                   callback_data="OPT_ACCOUNT")],
        ])
        await query.edit_message_text(
            f"👋 *Hello, {first_name}!*\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📋 Choose an option below:",
            reply_markup=kb,
            parse_mode="Markdown",
        )
        return MENU

    # ── Download flows — credit check ─────────────────────────────────────
    if query.data in ("OPT_MOBILE", "OPT_DOWNLOAD", "OPT_UID"):
        if not db_has_credit(chat_id):
            await query.edit_message_text(
                "❌ *Insufficient Credits*\n\n"
                "You don't have any credits left.\n\n"
                "Tap *💳 Add Credit* from the main menu to buy a plan, "
                f"or contact {PAYMENT_HANDLE} directly.\n\n"
                "Use /start to go back.",
                parse_mode="Markdown",
            )
            return ConversationHandler.END

        if query.data == "OPT_MOBILE":
            await query.edit_message_text(
                "📲 *Number → Aadhaar — Step 1*\n\n"
                "Please enter the *10-digit mobile number* _(without +91)_:",
                parse_mode="Markdown",
            )
            return MOB_ASK_MOBILE

        if query.data == "OPT_UID":
            await query.edit_message_text(
                "🔏 *Aadhaar Number → Full Aadhaar — Step 1*\n\n"
                "Please enter the *12-digit Aadhaar Number*\n"
                "_(numbers only, no spaces or dashes)_:",
                parse_mode="Markdown",
            )
            return UID_ASK_UID

        await query.edit_message_text(
            "🆔 *EID → Aadhaar — Step 1*\n\n"
            "Please enter the *28-digit EID Number*\n"
            "_(numbers only, no spaces or slashes)_:",
            parse_mode="Markdown",
        )
        return DL_ASK_EID

    return ConversationHandler.END


# ══════════════════════════════════════════════════════════════════════════════
#  OPTION 2 — DOWNLOAD FLOW  (EID → auto captcha/OTP → OTP input → Full PDF)
# ══════════════════════════════════════════════════════════════════════════════

async def dl_got_eid(update, context) -> int:
    from telegram.ext import ConversationHandler

    chat_id = update.effective_chat.id
    eid     = clean_digits(update.message.text.strip())

    if len(eid) != 28:
        await update.message.reply_text(
            f"❌ Please enter exactly *28 digits*. You entered {len(eid)}.\nPlease try again:",
            parse_mode="Markdown",
        )
        return DL_ASK_EID

    sessions[chat_id]["eid"] = eid

    msg = await update.message.reply_text(
        "⏳ Processing... Please wait.",
        parse_mode="Markdown",
    )

    try:
        res = await asyncio.to_thread(_sync_auto_download_otp, eid)

        if not res["success"]:
            await msg.edit_text(
                f"❌ {_safe_server_error(res['error'])}",
                parse_mode="Markdown",
            )
            return ConversationHandler.END

        sessions[chat_id]["otp_txn"] = res["otp_txn"]
        sessions[chat_id]["txn"]     = res["txn"]

        await msg.edit_text(
            f"✅ *OTP sent to* `{eid}`*!*\n\n"
            "Enter the *6-digit OTP* below 👇",
            parse_mode="Markdown",
        )
        return DL_ASK_OTP

    except Exception as e:
        await msg.edit_text(uidai_error_text(e), parse_mode="Markdown")
        return ConversationHandler.END


async def dl_got_otp(update, context) -> int:
    from telegram.ext import ConversationHandler

    chat_id  = update.effective_chat.id
    otp_text = clean_digits(update.message.text.strip())

    if len(otp_text) != 6:
        await update.message.reply_text("❌ Please enter a valid *6-digit OTP*. Try again:", parse_mode="Markdown")
        return DL_ASK_OTP

    session = sessions.get(chat_id, {})
    eid     = session.get("eid", "")
    otp_txn = session.get("otp_txn", "")
    txn     = session.get("txn", str(uuid.uuid4()))

    if not eid or not otp_txn:
        await update.message.reply_text("❌ Session expired. Type */cancel* and restart with /start.", parse_mode="Markdown")
        return ConversationHandler.END

    msg = await update.message.reply_text("⏳ Processing... Please wait.")

    try:
        result     = await asyncio.to_thread(api_download_aadhaar, eid, otp_text, otp_txn, txn, False)
        error_code = result.get("errorCode", "")
        status     = result.get("status", "")

        if error_code or (status and status.lower() != "success"):
            await msg.delete()
            await update.message.reply_text(
                "❌ You have entered an invalid OTP or your session is expired. "
                "Please enter the correct 6-digit code sent to your phone to proceed. "
                "Please use /start and send OTP again.",
                parse_mode="Markdown",
            )
            return ConversationHandler.END

        pdf_b64 = result.get("data", {}).get("aadhaarPdf", "")
        if not pdf_b64:
            await msg.delete()
            await update.message.reply_text(
                f"❌ {_safe_server_error(_error_msg(result))}",
                parse_mode="Markdown",
            )
            return ConversationHandler.END

        pdf_buf = _send_pdf(pdf_b64, eid)
        await msg.delete()
        await update.message.reply_document(
            document   = pdf_buf,
            filename   = f"Aadhaar_{eid[:10]}.pdf",
            caption    = (
                f"✅ *Aadhaar Ready!*\n\n"
                f"🎫 EID: `{eid}`\n\n"
                "🔒 *This PDF is locked.*\n"
                "🔑 *Password:* First 4 letters of name _(CAPS)_ + Year of birth\n"
                "📌 *Example:* `SUNE1992`\n\n"
                "Type */start* for a new customer."
            ),
            parse_mode = "Markdown",
        )
        db_deduct_credit(chat_id)
        await update.message.reply_text(
            "✅ *Aadhaar generated successfully.*\n💳 1 credit deducted.",
            parse_mode="Markdown",
        )
        sessions.pop(chat_id, None)
        return ConversationHandler.END

    except Exception as e:
        await msg.delete()
        await update.message.reply_text(uidai_error_text(e), parse_mode="Markdown")
        return ConversationHandler.END


# ══════════════════════════════════════════════════════════════════════════════
#  OPTION 1 — MOBILE → PDF FLOW
# ══════════════════════════════════════════════════════════════════════════════

async def mob_got_mobile(update, context) -> int:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.ext import ConversationHandler

    chat_id = update.effective_chat.id
    mobile  = clean_digits(update.message.text.strip())

    if len(mobile) != 10 or mobile[0] not in "6789":
        await update.message.reply_text(
            "❌ Please enter a valid *10-digit mobile number* starting with 6-9. Try again:",
            parse_mode="Markdown",
        )
        return MOB_ASK_MOBILE

    sessions[chat_id]["mobile"] = mobile

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✍️ Enter Name", callback_data="MOB_CHOICE_NAME")],
        [InlineKeyboardButton("🤖 Detect Automatic", callback_data="MOB_CHOICE_AUTO")],
    ])

    await update.message.reply_text(
        "❓ *Do you know the name linked with this mobile number?*\n\n"
        "Choose an option below:",
        reply_markup=kb,
        parse_mode="Markdown",
    )
    return MOB_ASK_NAME_CHOICE


async def mob_name_choice_callback(update, context) -> int:
    from telegram.ext import ConversationHandler

    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    session = sessions.get(chat_id, {})

    if query.data == "MOB_CHOICE_NAME":
        await query.edit_message_text(
            "✍️ *Please enter the Name:*",
            parse_mode="Markdown",
        )
        return MOB_ASK_NAME_INPUT

    elif query.data == "MOB_CHOICE_AUTO":
        session["name"] = "MR"
        sessions[chat_id] = session
        return await start_otp_retrieval(query, chat_id, "MR")

    return ConversationHandler.END


async def mob_got_name_input(update, context) -> int:
    from telegram.ext import ConversationHandler

    chat_id = update.effective_chat.id
    name = update.message.text.strip()

    if not name:
        await update.message.reply_text(
            "❌ Name cannot be empty. Please enter a valid name:",
            parse_mode="Markdown",
        )
        return MOB_ASK_NAME_INPUT

    sessions[chat_id]["name"] = name
    return await start_otp_retrieval(update.message, chat_id, name)


async def start_otp_retrieval(query_or_message, chat_id: int, name: str) -> int:
    from telegram.ext import ConversationHandler

    is_query = hasattr(query_or_message, "edit_message_text")

    if is_query:
        msg = await query_or_message.edit_message_text(
            f"⏳ Processing with name *{name}*... Please wait.",
            parse_mode="Markdown",
        )
    else:
        msg = await query_or_message.reply_text(
            f"⏳ Processing with name *{name}*... Please wait.",
            parse_mode="Markdown",
        )

    session = sessions.get(chat_id, {})
    mobile  = session.get("mobile", "")

    try:
        res = await asyncio.to_thread(_sync_auto_retrieve_otp, mobile, name)

        if not res["success"]:
            err_msg = res.get("error", "Unknown error")
            await msg.edit_text(
                f"❌ *Server/Request Error:*\n`{err_msg}`",
                parse_mode="Markdown",
            )
            return ConversationHandler.END

        sessions[chat_id]["otp_txn1"]     = res["otp_txn"]
        sessions[chat_id]["txn1"]         = res["txn"]
        sessions[chat_id]["captcha_txn1"] = res.get("captcha_txn", "")
        sessions[chat_id]["captcha1"]     = res.get("captcha", "")

        await msg.edit_text(
            f"✅ *OTP sent to* `{mobile}` *with name* `{name}`*!*\n\n"
            "Enter the *6-digit OTP* below 👇",
            parse_mode="Markdown",
        )
        return MOB_ASK_OTP1

    except Exception as e:
        await msg.edit_text(uidai_error_text(e), parse_mode="Markdown")
        return ConversationHandler.END


async def mob_got_otp1(update, context) -> int:
    from telegram.ext import ConversationHandler

    chat_id  = update.effective_chat.id
    otp_text = clean_digits(update.message.text.strip())

    if len(otp_text) != 6:
        await update.message.reply_text("❌ Please enter a valid *6-digit OTP*. Try again:", parse_mode="Markdown")
        return MOB_ASK_OTP1

    session = sessions.get(chat_id, {})
    mobile  = session.get("mobile", "")
    otp_txn = session.get("otp_txn1", "")
    txn     = session.get("txn1", str(uuid.uuid4()))
    name    = session.get("name", "MR")

    msg = await update.message.reply_text("⏳ Verifying... Please wait.")

    try:
        captcha_txn = session.get("captcha_txn1", "")
        captcha     = session.get("captcha1", "")

        result = await asyncio.to_thread(
            api_retrieve_eid,
            mobile, name, captcha_txn, captcha, txn,
            otp_text, otp_txn,
        )
        logger.info(f"[MOB-OTP1] Full response: {result}")

        resp_data = result.get("responseData") or result.get("data") or result
        eid_num   = (
            resp_data.get("eidNumber") or resp_data.get("eid")
            or result.get("eidNumber") or ""
        )
        cust_name = resp_data.get("name", "")

        if not eid_num:
            err_text = _safe_server_error(_error_msg(result))
            await msg.edit_text(
                f"❌ {err_text}",
                parse_mode="Markdown",
            )
            return ConversationHandler.END

        session["eid"]       = eid_num
        session["cust_name"] = cust_name
        sessions[chat_id]    = session

        await msg.edit_text(
            "✅ *Name & EID Verified!*\n\n"
            "⏳ Sending second OTP for Aadhaar download...",
            parse_mode="Markdown",
        )

        res2 = await asyncio.to_thread(_sync_auto_download_otp, eid_num)

        if not res2["success"]:
            await update.message.reply_text(
                f"❌ {_safe_server_error(res2['error'])}",
                parse_mode="Markdown",
            )
            return ConversationHandler.END

        session["otp_txn2"] = res2["otp_txn"]
        session["txn2"]     = res2["txn"]
        sessions[chat_id]   = session

        mobile2 = session.get("mobile", "")
        await update.message.reply_text(
            f"✅ *Second OTP sent to* `{mobile2}`*!*\n\n"
            "Enter the *6-digit OTP* below 👇",
            parse_mode="Markdown",
        )
        return MOB_ASK_OTP2

    except Exception as e:
        await msg.edit_text(uidai_error_text(e), parse_mode="Markdown")
        return ConversationHandler.END


async def mob_got_otp2(update, context) -> int:
    from telegram.ext import ConversationHandler

    chat_id  = update.effective_chat.id
    otp_text = clean_digits(update.message.text.strip())

    if len(otp_text) != 6:
        await update.message.reply_text("❌ Please enter a valid *6-digit OTP*. Try again:", parse_mode="Markdown")
        return MOB_ASK_OTP2

    session   = sessions.get(chat_id, {})
    eid       = session.get("eid", "")
    otp_txn2  = session.get("otp_txn2", "")
    txn2      = session.get("txn2", str(uuid.uuid4()))
    cust_name = session.get("cust_name", "")

    if not eid or not otp_txn2:
        await update.message.reply_text("❌ Session expired. Type */cancel* and restart with /start.", parse_mode="Markdown")
        return ConversationHandler.END

    msg = await update.message.reply_text("⏳ Processing... Please wait.")

    try:
        result     = await asyncio.to_thread(api_download_aadhaar, eid, otp_text, otp_txn2, txn2, False)
        error_code = result.get("errorCode", "")
        status     = result.get("status", "")

        if error_code or (status and status.lower() != "success"):
            await msg.delete()
            await update.message.reply_text(
                "❌ You have entered an invalid OTP or your session is expired. "
                "Please enter the correct 6-digit code sent to your phone to proceed. "
                "Please use /start and send OTP again.",
                parse_mode="Markdown",
            )
            return ConversationHandler.END

        pdf_b64 = result.get("data", {}).get("aadhaarPdf", "")
        if not pdf_b64:
            await msg.delete()
            await update.message.reply_text(
                f"❌ {_safe_server_error(_error_msg(result))}",
                parse_mode="Markdown",
            )
            return ConversationHandler.END

        await msg.edit_text("⏳ Preparing document... Please wait.")

        import fitz
        pdf_bytes = base64.b64decode(pdf_b64)
        doc       = fitz.open(stream=pdf_bytes, filetype="pdf")

        if doc.is_encrypted:
            prefix   = cust_name[:4].upper().replace(" ", "")
            unlocked = False
            for year in range(1950, 2027):
                if doc.authenticate(f"{prefix}{year}"):
                    unlocked = True
                    break
            if not unlocked:
                doc.close()
                await msg.delete()
                await update.message.reply_text(
                    "❌ Unable to prepare document. Please try again.",
                    parse_mode="Markdown",
                )
                sessions.pop(chat_id, None)
                return ConversationHandler.END

        caption = (
            f"👤 *{cust_name}*\n🎫 `{eid}`\n\n"
            "🔓 *PDF Unlocked* — Images extracted successfully."
        )
        for i in range(min(2, len(doc))):
            pix  = doc[i].get_pixmap(dpi=200)
            buf  = BytesIO(pix.tobytes("png"))
            buf.name = f"page{i+1}.png"
            label = "Front" if i == 0 else "Back"
            await update.message.reply_photo(
                photo=buf,
                caption=f"📄 *{label}*\n\n{caption}" if i == 0 else f"📄 *{label}*",
                parse_mode="Markdown",
            )

        doc.close()
        await msg.delete()
        db_deduct_credit(chat_id)
        await update.message.reply_text(
            "✅ *Aadhaar generated successfully.*\n💳 1 credit deducted.",
            parse_mode="Markdown",
        )
        sessions.pop(chat_id, None)
        return ConversationHandler.END

    except Exception as e:
        await msg.delete()
        await update.message.reply_text(uidai_error_text(e), parse_mode="Markdown")
        return ConversationHandler.END


# ══════════════════════════════════════════════════════════════════════════════
#  FLOW 3 — Aadhaar Number → PDF
# ══════════════════════════════════════════════════════════════════════════════

async def uid_got_uid(update, context) -> int:
    from telegram.ext import ConversationHandler

    chat_id  = update.effective_chat.id
    uid_text = clean_digits(update.message.text.strip())

    if len(uid_text) != 12:
        await update.message.reply_text(
            "❌ Invalid Aadhaar Number. Please enter a valid *12-digit Aadhaar Number*:",
            parse_mode="Markdown",
        )
        return UID_ASK_UID

    msg = await update.message.reply_text(
        "🔄 Sending OTP to the registered mobile number...\n"
        "_(Auto-solving captcha — please wait)_",
        parse_mode="Markdown",
    )

    result = await asyncio.to_thread(_sync_auto_download_otp_uid, uid_text)

    if not result.get("success"):
        await msg.delete()
        await update.message.reply_text(
            f"❌ Could not send OTP after multiple attempts.\n\n"
            f"Reason: `{result.get('error', 'Unknown')}`\n\n"
            f"Type */cancel* to reset.",
            parse_mode="Markdown",
        )
        return ConversationHandler.END

    sessions[chat_id] = {
        "uid":     uid_text,
        "otp_txn": result["otp_txn"],
        "txn":     result["txn"],
    }

    await msg.edit_text(
        "✅ OTP sent to the mobile number linked with your Aadhaar!\n\n"
        "Please enter the *6-digit OTP*:",
        parse_mode="Markdown",
    )
    return UID_ASK_OTP


async def uid_got_otp(update, context) -> int:
    from telegram.ext import ConversationHandler

    chat_id  = update.effective_chat.id
    otp_text = clean_digits(update.message.text.strip())

    if len(otp_text) != 6:
        await update.message.reply_text("❌ Please enter a valid *6-digit OTP*. Try again:", parse_mode="Markdown")
        return UID_ASK_OTP

    session = sessions.get(chat_id, {})
    uid     = session.get("uid", "")
    otp_txn = session.get("otp_txn", "")
    txn     = session.get("txn", str(uuid.uuid4()))

    if not uid or not otp_txn:
        await update.message.reply_text("❌ Session expired. Type */cancel* and restart with /start.", parse_mode="Markdown")
        return ConversationHandler.END

    msg = await update.message.reply_text("⏳ Downloading Aadhaar PDF... Please wait.")

    try:
        result     = await asyncio.to_thread(api_download_aadhaar_uid, uid, otp_text, otp_txn, txn, False)
        error_code = result.get("errorCode", "")
        status     = result.get("status", "")

        if error_code or (status and status.lower() != "success"):
            await msg.delete()
            await update.message.reply_text(
                "❌ Invalid OTP or session expired.\n\n"
                "Please use /start and try again.",
                parse_mode="Markdown",
            )
            return ConversationHandler.END

        pdf_b64 = result.get("data", {}).get("aadhaarPdf", "")
        if not pdf_b64:
            await msg.delete()
            await update.message.reply_text(
                f"❌ {_safe_server_error(_error_msg(result))}",
                parse_mode="Markdown",
            )
            return ConversationHandler.END

        await msg.edit_text("⏳ Preparing document... Please wait.")

        pdf_bytes = base64.b64decode(pdf_b64)
        pdf_buf   = BytesIO(pdf_bytes)
        pdf_buf.name = "aadhaar.pdf"
        pdf_buf.seek(0)

        caption = (
            f"✅ *Aadhaar Ready!*\n\n"
            f"🪪 Aadhaar: `{uid}`\n\n"
            "🔒 *This PDF is locked.*\n"
            "🔑 *Password:* First 4 letters of name _(CAPS)_ + Year of birth\n"
            "📌 *Example:* `SUNE1992`\n\n"
            "Type */start* for a new download."
        )
        await update.message.reply_document(
            document=pdf_buf,
            filename=f"Aadhaar_{uid[:6]}.pdf",
            caption=caption,
            parse_mode="Markdown",
        )

        await msg.delete()
        db_deduct_credit(chat_id)
        await update.message.reply_text(
            "✅ *Aadhaar generated successfully.*\n💳 1 credit deducted.",
            parse_mode="Markdown",
        )
        sessions.pop(chat_id, None)
        return ConversationHandler.END

    except Exception as e:
        await msg.delete()
        await update.message.reply_text(uidai_error_text(e), parse_mode="Markdown")
        return ConversationHandler.END


# ══════════════════════════════════════════════════════════════════════════════
#  /cancel
# ══════════════════════════════════════════════════════════════════════════════

async def cmd_cancel(update, context) -> int:
    from telegram.ext import ConversationHandler

    sessions.pop(update.effective_chat.id, None)
    await update.message.reply_text(
        "🔴 Cancelled.\n\nType */start* for a new customer.",
        parse_mode="Markdown",
    )
    return ConversationHandler.END


# ══════════════════════════════════════════════════════════════════════════════
#  /admin  (ADMIN_CHAT_ID only)
# ══════════════════════════════════════════════════════════════════════════════

async def cmd_admin(update, context) -> int:
    from telegram.ext import ConversationHandler

    if not is_admin(update):
        await update.message.reply_text("🚫 Unauthorized access.")
        return ConversationHandler.END

    sessions[update.effective_chat.id] = {"admin": True}

    await update.message.reply_text(
        "🛠 *Admin Panel*\n\n"
        "Commands:\n"
        "• `add <chat_id> <credits>` — add credits\n"
        "• `unlimited <chat_id>` — grant 30-day unlimited\n"
        "• `check <chat_id>` — check user account\n"
        "• `list` — list all users\n\n"
        "Or type /cancel to exit.",
        parse_mode="Markdown",
    )
    return ADMIN_MENU


async def admin_got_command(update, context) -> int:
    from telegram.ext import ConversationHandler

    if not is_admin(update):
        return ConversationHandler.END

    text  = update.message.text.strip()
    parts = text.split()
    cmd   = parts[0].lower() if parts else ""

    # ── add <chat_id> <credits> ──────────────────────────────────────────────
    if cmd == "add" and len(parts) == 3:
        try:
            target_id = int(parts[1])
            amount    = int(parts[2])
            db_ensure_user(target_id)
            db_add_credits(target_id, amount)
            user = db_get_user(target_id)
            await update.message.reply_text(
                f"✅ Added *{amount}* credits to `{target_id}`.\n"
                f"New balance: *{user['credits']} credits*",
                parse_mode="Markdown",
            )
        except (ValueError, IndexError):
            await update.message.reply_text("❌ Usage: `add <chat_id> <credits>`", parse_mode="Markdown")
        return ADMIN_MENU

    # ── unlimited <chat_id> ──────────────────────────────────────────────────
    if cmd == "unlimited" and len(parts) == 2:
        try:
            target_id = int(parts[1])
            db_ensure_user(target_id)
            db_set_unlimited(target_id, days=30)
            await update.message.reply_text(
                f"✅ 30-day unlimited plan activated for `{target_id}`.",
                parse_mode="Markdown",
            )
        except (ValueError, IndexError):
            await update.message.reply_text("❌ Usage: `unlimited <chat_id>`", parse_mode="Markdown")
        return ADMIN_MENU

    # ── check <chat_id> ──────────────────────────────────────────────────────
    if cmd == "check" and len(parts) == 2:
        try:
            target_id = int(parts[1])
            user      = db_get_user(target_id)
            if not user:
                await update.message.reply_text(f"❌ User `{target_id}` not found.", parse_mode="Markdown")
            else:
                uname = f"@{user['username']}" if user.get("username") else "—"
                await update.message.reply_text(
                    f"👤 *User:* {uname}\n"
                    f"🆔 Chat ID: `{target_id}`\n"
                    f"💳 Credits: *{user['credits']}*\n"
                    f"♾️ Unlimited until: `{user.get('unlimited_until') or 'None'}`\n"
                    f"📅 Joined: `{user.get('created_at', '?')}`",
                    parse_mode="Markdown",
                )
        except (ValueError, IndexError):
            await update.message.reply_text("❌ Usage: `check <chat_id>`", parse_mode="Markdown")
        return ADMIN_MENU

    # ── list ─────────────────────────────────────────────────────────────────
    if cmd == "list":
        users = db_all_users()
        if not users:
            await update.message.reply_text("No users yet.")
            return ADMIN_MENU
        lines = []
        for u in users[:30]:
            uname = f"@{u['username']}" if u.get("username") else "—"
            unl   = "♾️" if u.get("unlimited_until") else ""
            lines.append(f"• `{u['chat_id']}` {uname} — {u['credits']} cr {unl}")
        await update.message.reply_text(
            f"👥 *Users ({len(users)} total):*\n\n" + "\n".join(lines),
            parse_mode="Markdown",
        )
        return ADMIN_MENU

    await update.message.reply_text(
        "❓ Unknown command.\n\nUse `add`, `unlimited`, `check`, or `list`.\nType /cancel to exit.",
        parse_mode="Markdown",
    )
    return ADMIN_MENU


# ══════════════════════════════════════════════════════════════════════════════
#  BOT STARTUP
# ══════════════════════════════════════════════════════════════════════════════

async def run_bot():
    from telegram.ext import (
        Application, CallbackQueryHandler, CommandHandler,
        ConversationHandler, MessageHandler, filters,
    )

    db_init()

    ptb = Application.builder().token(BOT_TOKEN).build()

    # ── Main conversation ────────────────────────────────────────────────────
    main_conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start, block=False)],
        states={
            MENU: [
                CallbackQueryHandler(
                    got_menu,
                    pattern="^(OPT_MOBILE|OPT_DOWNLOAD|OPT_UID|OPT_ADD_CREDIT|OPT_ACCOUNT|OPT_BACK)$",
                    block=False
                ),
            ],
            DL_ASK_EID: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, dl_got_eid, block=False),
            ],
            DL_ASK_OTP: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, dl_got_otp, block=False),
            ],
            MOB_ASK_MOBILE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, mob_got_mobile, block=False),
            ],
            MOB_ASK_NAME_CHOICE: [
                CallbackQueryHandler(
                    mob_name_choice_callback,
                    pattern="^(MOB_CHOICE_NAME|MOB_CHOICE_AUTO)$",
                    block=False
                ),
            ],
            MOB_ASK_NAME_INPUT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, mob_got_name_input, block=False),
            ],
            MOB_ASK_OTP1: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, mob_got_otp1, block=False),
            ],
            MOB_ASK_OTP2: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, mob_got_otp2, block=False),
            ],
            UID_ASK_UID: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, uid_got_uid, block=False),
            ],
            UID_ASK_OTP: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, uid_got_otp, block=False),
            ],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel, block=False)],
        allow_reentry=True,
    )

    # ── Admin conversation ───────────────────────────────────────────────────
    admin_conv = ConversationHandler(
        entry_points=[CommandHandler("admin", cmd_admin, block=False)],
        states={
            ADMIN_MENU: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, admin_got_command, block=False),
            ],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel, block=False)],
        allow_reentry=True,
    )

    ptb.add_handler(main_conv)
    ptb.add_handler(admin_conv)
    ptb.add_handler(CommandHandler("cancel", cmd_cancel, block=False))

    await ptb.initialize()
    await ptb.start()
    await ptb.updater.start_polling(allowed_updates=["message", "callback_query"])

    print("[INFO] Aadhaar Seva Bot is running - send /start on Telegram")
    print(f"   Admin Chat ID: {ADMIN_CHAT_ID}\n")

    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        await ptb.updater.stop()
        await ptb.stop()
        await ptb.shutdown()


if __name__ == "__main__":
    asyncio.run(run_bot())
