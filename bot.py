import os, re, json, time, base64, shutil, asyncio, logging, hashlib, threading, uuid
import tempfile, subprocess, requests, sqlite3, imageio_ffmpeg
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, filters, ContextTypes
)
from fpdf import FPDF

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
log = logging.getLogger(__name__)

TOKEN = os.environ["TELEGRAM_TOKEN"]
GROQ = os.environ["GROQ_API_KEY"]
DEEPGRAM = os.environ["DEEPGRAM_API_KEY"]
GEMINI = os.environ["GEMINI_API_KEY"]
API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
ADMIN_ID = int(os.environ["ADMIN_ID"])

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
LLAMA_MODEL = os.environ.get("LLAMA_MODEL", "llama-3.3-70b-versatile")
DB_PATH = os.environ.get("DB_PATH", "almosoa.db")

MAX_SECONDS = 2 * 60 * 60
MAX_FILE_SIZE = 500 * 1024 * 1024
MAX_UPLOADS_PER_HOUR = 10
UPLOAD_COOLDOWN = 60
MAX_CONCURRENT_JOBS = 2

CHAT_TTL = 10 * 24 * 3600
RECORD_TTL = 2 * 24 * 3600
TRANSCRIPT_TTL = 7 * 24 * 3600

CHUNK_MINUTES = 15
CHUNK_SECONDS = CHUNK_MINUTES * 60
ENGINE_TIMEOUT = 300

SALAWAT = "اللهم صلي وسلم على سيدنا محمد وعلى اله وصحبه اجمعين"
FONT_FAMILY = "【entity-Amiri¦canonical_name=Amiri】"
FONT_URL_BASE = "https://raw.githubusercontent.com/google/fonts/main/ofl/amiri/"
FONT_CACHE_DIR = os.path.join(tempfile.gettempdir(), "almosoa_fonts")
_font_lock = threading.Lock()
FFMPEG = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()

users = {}
user_locks = {}
user_data_locks = {}
active_users = set()
job_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
_notify = {}

def redact(text):
    text = str(text)
    text = re.sub(r"(bot\d+:[A-Za-z0-9_-]+)", "[REDACTED_TOKEN]", text)
    text = re.sub(r"(Bearer\s+|Token\s+)[A-Za-z0-9._-]+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
    return text

def get_lock(uid):
    return user_locks.setdefault(uid, asyncio.Lock())

def get_data_lock(uid):
    return user_data_locks.setdefault(uid, threading.RLock())

def db():
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=30000")
    return c

def init_db():
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS user_data(user_id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS processed_recordings(sha256 TEXT PRIMARY KEY, user_id INTEGER, created_at REAL NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS upload_events(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, created_at REAL NOT NULL)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_upload_uid ON upload_events(user_id, created_at)")

def load_users():
    with db() as c:
        rows = c.execute("SELECT user_id, data FROM user_data").fetchall()
    loaded = {}
    for uid, raw in rows:
        try:
            loaded[uid] = json.loads(raw)
        except Exception:
            log.exception("load user %s", uid)
    users.clear()
    users.update(loaded)

def save_user(uid):
    with get_data_lock(uid):
        payload = json.dumps(users.get(uid, {}), ensure_ascii=False)
    with db() as c:
        c.execute("INSERT INTO user_data VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET data=excluded.data", (uid, payload))

def get_data(uid):
    with get_data_lock(uid):
        return users.setdefault(uid, {})

def file_hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()

def recording_exists(h):
    with db() as c:
        return c.execute("SELECT 1 FROM processed_recordings WHERE sha256=?", (h,)).fetchone() is not None

def save_hash(h, uid):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO processed_recordings VALUES(?,?,?)", (h, uid, time.time()))

def check_upload(uid):
    now = time.time()
    with db() as c:
        try:
            c.execute("BEGIN IMMEDIATE")
            last = c.execute("SELECT created_at FROM upload_events WHERE user_id=? ORDER BY created_at DESC LIMIT 1", (uid,)).fetchone()
            if last and now - last[0] < UPLOAD_COOLDOWN:
                c.execute("ROLLBACK")
                return False, f"استنى {int(UPLOAD_COOLDOWN - (now - last[0])) + 1} ثانية قبل رفع تسجيل جديد."
            c.execute("DELETE FROM upload_events WHERE created_at<?", (now - 3600,))
            count = c.execute("SELECT COUNT(*) FROM upload_events WHERE user_id=? AND created_at>?", (uid, now - 3600)).fetchone()[0]
            if count >= MAX_UPLOADS_PER_HOUR:
                c.execute("ROLLBACK")
                return False, f"وصلت للحد الأقصى: {MAX_UPLOADS_PER_HOUR} تسجيلات في الساعة."
            c.execute("INSERT INTO upload_events(user_id, created_at) VALUES(?,?)", (uid, now))
            c.execute("COMMIT")
        except Exception:
            try:
                c.execute("ROLLBACK")
            except Exception:
                pass
            raise
    return True, None

def purge(data, now=None):
    now = now or time.time()
    for mode in ("chat_gemini", "chat_llama"):
        k = "history_" + mode
        if data.get(k):
            kept = [i for i in data[k] if i.get("expires_at", 0) > now]
            if kept:
                data[k] = kept
            else:
                data.pop(k, None)
    if data.get("record_expires_at") and now >= data["record_expires_at"]:
        for k in ("file_id", "file_unique_id", "file_size", "chat_id", "message_id", "duration", "record_expires_at"):
            data.pop(k, None)
    if data.get("transcript_expires_at") and now >= data["transcript_expires_at"]:
        data.pop("transcript", None)
        data.pop("transcript_expires_at", None)
        data.pop("name", None)

def stamp(s):
    s = int(s)
    return f"{s // 60:02d}:{s % 60:02d}"

def strip_markdown(text):
    text = re.sub(r"```[\s\S]*?```", lambda m: m.group(0).strip("`"), text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\*\*([^\*]+)\*\*", r"\1", text)
    text = re.sub(r"__([^_]+)__", r"\1", text)
    text = re.sub(r"(?<!\*)\*([^\*\n]+)\*(?!\*)", r"\1", text)
    text = re.sub(r"(?<!_)_([^_\n]+)_(?!_)", r"\1", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^[\-\*\+]\s+", "• ", text, flags=re.MULTILINE)
    return text

async def cleanup_loop(app):
    while True:
        await asyncio.sleep(300)
        for uid, data in list(users.items()):
            with get_data_lock(uid):
                purge(data)
            try:
                await asyncio.to_thread(save_user, uid)
            except Exception:
                log.exception("cleanup save_user %s", uid)

def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎧 تفريغ محاضرة", callback_data="lecture")],
        [InlineKeyboardButton("💬 شات Gemini", callback_data="chat_gemini"),
         InlineKeyboardButton("💬 شات Llama", callback_data="chat_llama")],
    ])

def end_menu():
    return InlineKeyboardMarkup([[InlineKeyboardButton("⏹️ إنهاء الشات", callback_data="end_chat")]])

def lecture_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("❓ الأسئلة المهمة", callback_data="questions"),
         InlineKeyboardButton("📚 مذكرة الموسوعة", callback_data="notes")],
        [InlineKeyboardButton("🎧 مذكرة التفريغ الكاملة", callback_data="transcribe")],
        [InlineKeyboardButton("⬅️ القائمة الرئيسية", callback_data="back_main")],
    ])

async def notify_admin(context, error, source, uid):
    key = (source, uid)
    now = time.time()
    if now - _notify.get(key, 0) < 60:
        return
    _notify[key] = now
    try:
        await context.bot.send_message(chat_id=ADMIN_ID, text=f"مشكلة في {source}\nالمستخدم: {uid}\n{redact(error)[:1500]}")
    except Exception:
        log.exception("notify admin")

async def start(update, context):
    uid = update.effective_user.id
    data = get_data(uid)
    with get_data_lock(uid):
        purge(data)
        data.pop("mode", None)
    await asyncio.to_thread(save_user, uid)
    await update.message.reply_text(SALAWAT)
    await update.message.reply_text("أهلاً بيك في الموسوعة 📚\nاختار عايز تعمل إيه:", reply_markup=main_menu())

async def cancel(update, context):
    uid = update.effective_user.id
    data = get_data(uid)
    with get_data_lock(uid):
        data.pop("mode", None)
    await asyncio.to_thread(save_user, uid)
    await update.message.reply_text("تم الإلغاء ✅\nاختار من القائمة:", reply_markup=main_menu())

async def handle_audio(update, context):
    msg = update.message
    uid = msg.from_user.id
    audio = msg.audio or msg.voice or msg.document
    if not audio:
        return
    data = get_data(uid)
    with get_data_lock(uid):
        purge(data)
    if uid in active_users:
        await msg.reply_text("⏳ عندك مهمة شغالة بالفعل. استنى لما تخلص وبعدها ابعت تسجيل جديد.")
        return
    duration = getattr(audio, "duration", 0) or 0
    if duration > MAX_SECONDS:
        await msg.reply_text("مدة التسجيل لا يجب أن تتعدى ساعتين ⏰")
        return
    size = audio.file_size or 0
    if size > MAX_FILE_SIZE:
        await msg.reply_text("حجم التسجيل أكبر من الحد المسموح (500 ميجابايت).")
        return
    ok, reason = await asyncio.to_thread(check_upload, uid)
    if not ok:
        await msg.reply_text(reason)
        return
    with get_data_lock(uid):
        data.update({
            "file_id": audio.file_id,
            "file_unique_id": audio.file_unique_id,
            "file_size": size,
            "chat_id": msg.chat_id,
            "message_id": msg.message_id,
            "duration": duration,
            "transcript": None,
            "record_expires_at": None,
            "transcript_expires_at": None,
            "mode": None,
        })
        data.pop("name", None)
    await asyncio.to_thread(save_user, uid)
    await msg.reply_text("وصل التسجيل ✅\nاكتب اسم المحاضرة:")

def post_retry(url, retries=2, **kw):
    last = None
    for a in range(retries):
        try:
            r = requests.post(url, **kw)
            if r.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {r.status_code}", response=r)
            r.raise_for_status()
            return r
        except Exception as e:
            last = e
            if a < retries - 1:
                time.sleep(2 ** a)
    raise last

def extract_gemini_text(payload):
    candidates = payload.get("candidates") or []
    if not candidates:
        raise ValueError("Gemini لم يرجع أي candidates.")
    cand = candidates[0]
    parts = (cand.get("content") or {}).get("parts") or []
    texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
    text = "\n".join(texts).strip()
    if not text:
        raise ValueError(f"Gemini رجّع رد فارغ (finishReason={cand.get('finishReason', 'UNKNOWN')}).")
    return text

SYSTEM_PROMPT_AR = "أنت مساعد ذكي وصديق مذاكرة. رد بالعربي المصري البسيط، ولو السؤال بالإنجليزي رد بالإنجليزي. اشرح ببساطة ووضوح."

def ask_gemini_chat(history):
    contents = [{"role": "user" if i["role"] == "user" else "model", "parts": [{"text": i["text"]}]} for i in history[-20:]]
    r = post_retry(
        "https://generativelanguage.googleapis.com/v1beta/models/" + GEMINI_MODEL + ":generateContent",
        headers={"x-goog-api-key": GEMINI, "Content-Type": "application/json"},
        json={"systemInstruction": {"parts": [{"text": SYSTEM_PROMPT_AR}]}, "contents": contents,
              "generationConfig": {"temperature": 0.4, "maxOutputTokens": 8192}},
        timeout=ENGINE_TIMEOUT)
    return extract_gemini_text(r.json())

def ask_llama_chat(history):
    messages = [{"role": "system", "content": SYSTEM_PROMPT_AR}] + [{"role": i["role"], "content": i["text"]} for i in history[-20:]]
    r = post_retry("https://api.groq.com/openai/v1/chat/completions",
                   headers={"Authorization": "Bearer " + GROQ},
                   json={"model": LLAMA_MODEL, "messages": messages}, timeout=ENGINE_TIMEOUT)
    choices = r.json().get("choices") or []
    if not choices:
        raise ValueError("Llama لم يرجع أي choices.")
    content = ((choices[0].get("message") or {}).get("content") or "").strip()
    if not content:
        raise ValueError("Llama رجّع ردًا فارغًا.")
    return content

def split_tg(text, size=4000):
    chunks = []
    while len(text) > size:
        cut = text.rfind("\n\n", 0, size)
        if cut == -1:
            cut = text.rfind("\n", 0, size)
        if cut == -1:
            cut = text.rfind(" ", 0, size)
        if cut == -1:
            cut = size
        chunks.append(text[:cut])
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
    return chunks or ["..."]

async def send_long(message, text, markup=None):
    chunks = split_tg(text)
    for i, ch in enumerate(chunks):
        await message.reply_text(ch, reply_markup=markup if i == len(chunks) - 1 else None)

async def handle_text(update, context):
    msg = update.message
    uid = msg.from_user.id
    data = get_data(uid)
    with get_data_lock(uid):
        purge(data)
        mode = data.get("mode")
    if mode in ("chat_gemini", "chat_llama"):
        user_entry = {"role": "user", "text": msg.text, "expires_at": time.time() + CHAT_TTL}
        with get_data_lock(uid):
            history = data.setdefault("history_" + mode, [])
            history.append(user_entry)
            snapshot = list(history)
        try:
            fn = ask_gemini_chat if mode == "chat_gemini" else ask_llama_chat
            reply = await asyncio.to_thread(fn, snapshot)
        except Exception as e:
            with get_data_lock(uid):
                history = data.get("history_" + mode) or []
                if history and history[-1] is user_entry:
                    history.pop()
            await notify_admin(context, e, mode, uid)
            await msg.reply_text("حصلت مشكلة أثناء الرد. حاول تاني.", reply_markup=end_menu())
            return
        with get_data_lock(uid):
            data.setdefault("history_" + mode, []).append({"role": "assistant", "text": reply, "expires_at": time.time() + CHAT_TTL})
        await asyncio.to_thread(save_user, uid)
        await send_long(msg, reply, end_menu())
        return
    with get_data_lock(uid):
        has_file = "file_id" in data
        has_name = "name" in data
    if not has_file:
        await msg.reply_text("اختار الأول عايز تعمل إيه:", reply_markup=main_menu())
        return
    if not has_name:
        with get_data_lock(uid):
            data["name"] = msg.text.strip()
            lecture_name = data["name"]
        await asyncio.to_thread(save_user, uid)
        await msg.reply_text(SALAWAT)
        await msg.reply_text(f"المحاضرة: {lecture_name}\nاختار عايز تعمل إيه:", reply_markup=lecture_menu())
        return
    await msg.reply_text("اختار من الأزرار اللي فوق 👆")

async def handle_other(update, context):
    msg = update.message
    if not msg:
        return
    data = get_data(msg.from_user.id)
    with get_data_lock(msg.from_user.id):
        purge(data)
        mode = data.get("mode")
    if mode in ("chat_gemini", "chat_llama"):
        await msg.reply_text("ابعتلي كلام مكتوب عشان أقدر أرد عليك 🙏", reply_markup=end_menu())
    else:
        await msg.reply_text("مش فاهم ده 🤔\nاختار من القائمة:", reply_markup=main_menu())

def probe_duration(path):
    try:
        r = subprocess.run([FFMPEG, "-i", path], capture_output=True, text=True)
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+)", r.stderr or "")
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    except Exception:
        pass
    return 0

def make_chunks(path, minutes=CHUNK_MINUTES):
    out = tempfile.mkdtemp()
    pattern = os.path.join(out, "chunk_%03d.mp3")
    subprocess.run([FFMPEG, "-y", "-nostdin", "-i", path, "-vn", "-ac", "1", "-ar", "16000",
                    "-b:a", "32k", "-threads", "2", "-f", "segment",
                    "-segment_time", str(minutes * 60), pattern],
                   check=True, capture_output=True)
    chunks = [os.path.join(out, f) for f in sorted(os.listdir(out))]
    if not chunks:
        shutil.rmtree(out, ignore_errors=True)
        raise ValueError("لم يتم إنشاء أجزاء صوتية.")
    return out, chunks

def group_30(items, offset):
    buckets = {}
    for start, text in items:
        text = text.strip()
        if text:
            buckets.setdefault(int(start // 30) * 30, []).append(text)
    return [f"[{stamp(offset + k)}] {' '.join(buckets[k])}" for k in sorted(buckets)]

def chunk_gemini(chunk, offset):
    with open(chunk, "rb") as f:
        audio = base64.b64encode(f.read()).decode()
    prompt = (
        "فرّغ الصوت ده حرفياً زي ما اتقال بالظبط، من غير حذف ومن غير إضافة ومن غير شرح.\n"
        "قسم التفريغ سطر كل 30 ثانية، وكل سطر يبدأ بتوقيته من أول الحتة دي بالشكل ده:\n"
        "[00:00] كلام أول 30 ثانية\n"
        "[00:30] كلام الـ 30 ثانية اللي بعدها\n"
        "[01:00] وهكذا لحد آخر الحتة.\n"
        "خلي المصطلحات الإنجليزية بالإنجليزي زي ما اتقالت.\n"
        "متكتبش أي حاجة تانية غير سطور التفريغ."
    )
    r = post_retry(
        "https://generativelanguage.googleapis.com/v1beta/models/" + GEMINI_MODEL + ":generateContent",
        headers={"x-goog-api-key": GEMINI, "Content-Type": "application/json"},
        json={"contents": [{"parts": [{"text": prompt},
                                      {"inlineData": {"mimeType": "audio/mp3", "data": audio}}]}],
              "generationConfig": {"temperature": 0, "maxOutputTokens": 16384}},
        timeout=ENGINE_TIMEOUT)
    text = extract_gemini_text(r.json())
    items = []
    for line in text.split("\n"):
        m = re.match(r"\[(\d+):(\d{2})\]\s*(.*)", line.strip())
        if m:
            items.append((int(m.group(1)) * 60 + int(m.group(2)), m.group(3)))
        elif line.strip() and items:
            items[-1] = (items[-1][0], items[-1][1] + " " + line.strip())
    if not items:
        raise ValueError("Gemini لم يرجع تفريغًا بالتوقيتات المطلوبة.")
    return group_30(items, offset)

def chunk_groq(chunk, offset):
    with open(chunk, "rb") as f:
        payload = f.read()
    r = post_retry("https://api.groq.com/openai/v1/audio/transcriptions",
                   headers={"Authorization": "Bearer " + GROQ},
                   files={"file": ("chunk.mp3", payload, "audio/mpeg")},
                   data={"model": "whisper-large-v3-turbo", "response_format": "verbose_json"},
                   timeout=ENGINE_TIMEOUT)
    items = [(s["start"], s["text"]) for s in r.json().get("segments", [])]
    if not items:
        raise ValueError("Groq returned no segments.")
    return group_30(items, offset)

def chunk_deepgram(chunk, offset):
    with open(chunk, "rb") as f:
        payload = f.read()
    r = post_retry("https://api.deepgram.com/v1/listen",
                   params={"model": "nova-3", "language": "ar-EG", "smart_format": "true",
                           "punctuate": "true", "utterances": "true"},
                   headers={"Authorization": "Token " + DEEPGRAM, "Content-Type": "audio/mpeg"},
                   data=payload, timeout=ENGINE_TIMEOUT)
    result = r.json()
    items = [(i["start"], i["transcript"]) for i in result["results"].get("utterances", [])]
    if not items:
        t = result["results"]["channels"][0]["alternatives"][0]["transcript"]
        if t:
            items = [(0, t)]
    if not items:
        raise ValueError("Deepgram returned no transcript.")
    return group_30(items, offset)

def transcribe_smart(path, progress_cb=None):
    lines = []
    out, chunks = make_chunks(path, CHUNK_MINUTES)
    try:
        total = len(chunks)
        for idx, chunk in enumerate(chunks):
            last = None
            for engine in (chunk_gemini, chunk_groq, chunk_deepgram):
                try:
                    lines.extend(engine(chunk, idx * CHUNK_SECONDS))
                    last = None
                    break
                except Exception as e:
                    log.warning("Engine %s failed: %s", engine.__name__, redact(e))
                    last = e
            if last:
                raise last
            if progress_cb:
                try:
                    progress_cb(idx + 1, total)
                except Exception:
                    pass
    finally:
        shutil.rmtree(out, ignore_errors=True)
    return "\n".join(lines)

def ask_gemini(prompt):
    r = post_retry(
        "https://generativelanguage.googleapis.com/v1beta/models/" + GEMINI_MODEL + ":generateContent",
        headers={"x-goog-api-key": GEMINI, "Content-Type": "application/json"},
        json={"contents": [{"parts": [{"text": prompt}]}],
              "generationConfig": {"temperature": 0.2, "maxOutputTokens": 16384}},
        timeout=ENGINE_TIMEOUT)
    return extract_gemini_text(r.json())

def split_text(text, size=25000):
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) > size and cur:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    if cur:
        parts.append(cur)
    return parts or [text]

def make_notes(transcript, name):
    if not transcript.strip():
        raise ValueError("التفريغ فارغ.")
    parts = split_text(transcript)
    out = []
    for i, part in enumerate(parts, 1):
        out.append(ask_gemini(
            f"أنت بتعمل مذكرة اسمها مذكرة الموسوعة لمحاضرة: {name}\n"
            f"ده الجزء {i} من {len(parts)} من تفريغ كلام الدكتور.\n"
            "اشرح كلام الدكتور بأسلوب منظم وواضح بعناوين ونقط.\n"
            "ممنوع تحذف أي معلومة أو مصطلح أو نقطة قالها الدكتور.\n"
            "ممنوع تزود أي معلومة من عندك مش موجودة في التفريغ.\n"
            "خلي المصطلحات الإنجليزية زي ما هي بالإنجليزي.\n"
            "اكتب بالعربي المصري البسيط.\n\n"
            f"التفريغ:\n{part}"))
    return "\n\n".join(out)

def make_questions(transcript, name, lang="ar"):
    if not transcript.strip():
        raise ValueError("التفريغ فارغ.")
    language = "English" if lang == "en" else "العربية"
    parts = split_text(transcript)
    out = []
    for i, part in enumerate(parts, 1):
        out.append(ask_gemini(
            f"اعمل أسئلة مهمة من الجزء {i} من {len(parts)} من محاضرة: {name}\n"
            f"لغة الأسئلة والإجابات: {language}\n"
            "لازم الأسئلة تشمل 3 أنواع:\n"
            "1. Multiple choice questions: كل سؤال 4 اختيارات، وحط الإجابة الصح تحت السؤال مباشرة.\n"
            "2. List questions: أسئلة من نوع اذكر / عدّد، وحط الإجابة تحتها.\n"
            "3. Definitions: عرّف المصطلحات المهمة، وحط التعريف تحتها.\n"
            "غطي كل النقط المهمة، ومتزودش معلومة مش موجودة في التفريغ.\n\n"
            f"التفريغ:\n{part}"))
    return "\n\n".join(out)

def ensure_fonts():
    with _font_lock:
        os.makedirs(FONT_CACHE_DIR, exist_ok=True)
        regular = os.path.join(FONT_CACHE_DIR, "Amiri-Regular.ttf")
        bold = os.path.join(FONT_CACHE_DIR, "Amiri-Bold.ttf")
        for filename, path in [("Amiri-Regular.ttf", regular), ("Amiri-Bold.ttf", bold)]:
            if not os.path.exists(path) or os.path.getsize(path) < 10000:
                r = requests.get(FONT_URL_BASE + filename, timeout=120)
                r.raise_for_status()
                tmp = f"{path}.{uuid.uuid4().hex}.tmp"
                with open(tmp, "wb") as f:
                    f.write(r.content)
                os.replace(tmp, path)
        return regular, bold

class PDF(FPDF):
    def header(self):
        self.set_font(FONT_FAMILY, "B", 13)
        self.cell(0, 10, "الموسوعة", align="C", new_x="LMARGIN", new_y="NEXT")
        self.ln(2)
    def footer(self):
        self.set_y(-15)
        self.set_font(FONT_FAMILY, "", 11)
        self.cell(0, 8, SALAWAT, align="C")

def new_pdf(title, lecture):
    regular, bold = ensure_fonts()
    pdf = PDF()
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.add_font(FONT_FAMILY, "", regular)
    pdf.add_font(FONT_FAMILY, "B", bold)
    pdf.set_text_shaping(True)
    pdf.add_page()
    pdf.ln(55)
    pdf.set_font(FONT_FAMILY, "B", 26)
    pdf.multi_cell(0, 14, title, align="C")
    pdf.ln(10)
    pdf.set_font(FONT_FAMILY, "B", 22)
    pdf.multi_cell(0, 13, lecture, align="C")
    pdf.ln(18)
    pdf.set_font(FONT_FAMILY, "", 17)
    pdf.multi_cell(0, 11, "تم التفريغ بواسطة", align="C")
    pdf.set_font(FONT_FAMILY, "B", 20)
    pdf.multi_cell(0, 12, "الموسوعة", align="C")
    pdf.add_page()
    return pdf

def save_pdf(pdf, title, lecture):
    folder = tempfile.mkdtemp()
    safe = re.sub(r'[\\/*?:"<>|]', "_", f"{title} - {lecture}.pdf")
    path = os.path.join(folder, safe)
    pdf.output(path)
    return folder, path

def make_pdf(title, lecture, body, align="R"):
    body = strip_markdown(body)
    pdf = new_pdf(title, lecture)
    pdf.set_font(FONT_FAMILY, "", 14)
    for p in body.split("\n"):
        p = p.strip()
        if p:
            pdf.multi_cell(0, 9, p, align=align)
        else:
            pdf.ln(4)
    return save_pdf(pdf, title, lecture)

def make_transcript_pdf(lecture, transcript, duration):
    pdf = new_pdf("مذكرة التفريغ", lecture)
    words = len(re.sub(r"\[\d+:\d{2}\]", "", transcript).split())
    pdf.set_font(FONT_FAMILY, "", 12)
    pdf.set_text_color(120, 120, 120)
    pdf.multi_cell(0, 8, f"تفريغ حرفي • المدة {stamp(duration)} • {words} كلمة", align="C")
    pdf.ln(6)
    pdf.set_text_color(0, 0, 0)
    usable_w = pdf.w - pdf.l_margin - pdf.r_margin
    stamp_w, gap = 22, 3
    text_w = usable_w - stamp_w - gap
    for line in transcript.split("\n"):
        m = re.match(r"\[(\d+:\d{2})\]\s*(.*)", line.strip())
        if not m:
            continue
        if pdf.get_y() > pdf.h - 35:
            pdf.add_page()
        y = pdf.get_y()
        pdf.set_fill_color(232, 245, 240)
        pdf.set_font(FONT_FAMILY, "B", 11)
        pdf.set_xy(pdf.w - pdf.r_margin - stamp_w, y)
        pdf.cell(stamp_w, 7, m.group(1), align="C", fill=True)
        pdf.set_font(FONT_FAMILY, "", 14)
        pdf.set_xy(pdf.l_margin, y)
        pdf.multi_cell(text_w, 9, m.group(2), align="R")
        pdf.set_y(max(pdf.get_y(), y + 9) + 6)
    return save_pdf(pdf, "مذكرة التفريغ", lecture)

SESSION_WORKDIR = os.path.join(tempfile.gettempdir(), "almosoa_session")
os.makedirs(SESSION_WORKDIR, exist_ok=True)

async def download_large(chat_id, message_id, path):
    from pyrogram import Client
    session_name = f"almosoa_{uuid.uuid4().hex}"
    try:
        async with Client(session_name, api_id=API_ID, api_hash=API_HASH,
                          bot_token=TOKEN, workdir=SESSION_WORKDIR, in_memory=True) as client:
            message = await client.get_messages(chat_id, message_id)
            if not message or not message.media:
                raise ValueError("الرسالة الأصلية مش موجودة أو مش فيها ميديا.")
            downloaded = await client.download_media(message, file_name=path)
            if not downloaded or not os.path.exists(downloaded):
                raise ValueError("فشل تنزيل الملف الكبير.")
    finally:
        for ext in ("", ".session", ".session-journal"):
            p = os.path.join(SESSION_WORKDIR, session_name + ext)
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

async def get_transcript(context, data, uid, progress_cb=None):
    with get_data_lock(uid):
        purge(data)
        if data.get("transcript"):
            return data["transcript"]
        file_size = data.get("file_size", 0)
        chat_id = data.get("chat_id")
        message_id = data.get("message_id")
        file_id = data.get("file_id")
    folder = tempfile.mkdtemp()
    path = os.path.join(folder, "lecture.audio")
    try:
        if file_size > 20 * 1024 * 1024:
            await download_large(chat_id, message_id, path)
        else:
            tg_file = await context.bot.get_file(file_id)
            await tg_file.download_to_drive(path)
        real_duration = await asyncio.to_thread(probe_duration, path)
        if real_duration > MAX_SECONDS:
            raise ValueError("مدة التسجيل لا يجب أن تتعدى ساعتين ⏰")
        if real_duration:
            with get_data_lock(uid):
                data["duration"] = real_duration
        h = await asyncio.to_thread(file_hash, path)
        if recording_exists(h):
            raise ValueError("هذا التسجيل تم تفريغه من قبل ولا يمكن تكراره.")
        async with job_semaphore:
            transcript = await asyncio.to_thread(transcribe_smart, path, progress_cb)
        if not transcript.strip():
            raise ValueError("لم يتم استخراج أي نص من التسجيل.")
        save_hash(h, uid)
        done = time.time()
        with get_data_lock(uid):
            data["transcript"] = transcript
            data["transcript_expires_at"] = done + TRANSCRIPT_TTL
            data["record_expires_at"] = done + RECORD_TTL
        await asyncio.to_thread(save_user, uid)
        return transcript
    finally:
        shutil.rmtree(folder, ignore_errors=True)

async def send_pdf(message, folder, path, caption):
    try:
        with open(path, "rb") as f:
            await message.reply_document(f, caption=caption)
    finally:
        shutil.rmtree(folder, ignore_errors=True)

async def run_job(uid, query, context, choice):
    lock = get_lock(uid)
    if lock.locked() or uid in active_users:
        await query.message.reply_text("⏳ عندك مهمة شغالة بالفعل. استنى لما تخلص.")
        return
    async with lock:
        if uid in active_users:
            await query.message.reply_text("⏳ عندك مهمة شغالة بالفعل. استنى لما تخلص.")
            return
        active_users.add(uid)
        loop = asyncio.get_running_loop()
        try:
            data = get_data(uid)
            with get_data_lock(uid):
                purge(data)
                has_file = "file_id" in data
                has_transcript = bool(data.get("transcript"))
                lecture_name = data.get("name")
                duration = data.get("duration", 0)
            if not has_file and not has_transcript:
                await query.message.reply_text("ابعت التسجيل الأول 🎧")
                return
            if not lecture_name:
                await query.message.reply_text("اكتب اسم المحاضرة الأول ✍️")
                return
            status = await query.message.reply_text("⏳ جاري التفريغ...")
            last_progress = [0.0]
            def progress_cb(done, total):
                now = time.time()
                if now - last_progress[0] < 8 and done < total:
                    return
                last_progress[0] = now
                pct = int(done * 100 / total)
                try:
                    asyncio.run_coroutine_threadsafe(
                        status.edit_text(f"⏳ جاري التفريغ... ({done}/{total}) - {pct}%"), loop)
                except Exception:
                    pass
            try:
                transcript = await get_transcript(context, data, uid, progress_cb=progress_cb)
            except ValueError as e:
                await status.edit_text(f"⚠️ {e}")
                return
            except Exception as e:
                log.exception("Transcription error")
                await notify_admin(context, e, "transcribe", uid)
                await status.edit_text("حصلت مشكلة أثناء التفريغ. تم إبلاغ الأدمن.")
                return
            with get_data_lock(uid):
                duration = data.get("duration", duration)
            await status.edit_text("⏳ جاري تجهيز الملف...")
            try:
                if choice == "transcribe":
                    folder, path = await asyncio.to_thread(make_transcript_pdf, lecture_name, transcript, duration)
                    await send_pdf(query.message, folder, path, "مذكرة التفريغ الكاملة")
                elif choice == "notes":
                    notes = await asyncio.to_thread(make_notes, transcript, lecture_name)
                    folder, path = await asyncio.to_thread(make_pdf, "مذكرة الموسوعة", lecture_name, notes)
                    await send_pdf(query.message, folder, path, "مذكرة الموسوعة")
                elif choice == "questions":
                    questions = await asyncio.to_thread(make_questions, transcript, lecture_name, "ar")
                    folder, path = await asyncio.to_thread(make_pdf, "الأسئلة المهمة", lecture_name, questions)
                    await send_pdf(query.message, folder, path, "الأسئلة المهمة")
                await status.edit_text("✅ تمت المهمة بنجاح.")
            except Exception as e:
                log.exception("PDF generation error")
                await notify_admin(context, e, choice, uid)
                await status.edit_text("حصلت مشكلة أثناء تجهيز الملف. تم إبلاغ الأدمن.")
        finally:
            active_users.discard(uid)
            try:
                await asyncio.to_thread(save_user, uid)
            except Exception:
                log.exception("save_user after job")

async def button(update, context):
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    data = get_data(uid)
    with get_data_lock(uid):
        purge(data)
    choice = query.data
    if choice == "back_main":
        with get_data_lock(uid):
            data.pop("mode", None)
        await asyncio.to_thread(save_user, uid)
        await query.message.reply_text("القائمة الرئيسية:", reply_markup=main_menu())
        return
    if choice == "lecture":
        with get_data_lock(uid):
            data.pop("name", None)
            data.pop("mode", None)
        await asyncio.to_thread(save_user, uid)
        await query.message.reply_text("ابعت ريكورد المحاضرة، وآخره ساعتين 🎧")
        return
    if choice in ("chat_gemini", "chat_llama"):
        with get_data_lock(uid):
            data["mode"] = choice
            data.setdefault("history_" + choice, [])
        await asyncio.to_thread(save_user, uid)
        await query.message.reply_text("بدأ الشات ✅\nاكتب أي سؤال وهرد عليك.\nلإنهاء الشات اضغط الزرار.", reply_markup=end_menu())
        return
    if choice == "end_chat":
        with get_data_lock(uid):
            data.pop("mode", None)
        await asyncio.to_thread(save_user, uid)
        await query.message.reply_text("تم إنهاء الشات ✅", reply_markup=main_menu())
        return
    if choice in ("questions", "notes", "transcribe"):
        await run_job(uid, query, context, choice)
        return

async def post_init(application):
    init_db()
    load_users()
    asyncio.create_task(cleanup_loop(application))
    log.info("Almosoa bot started successfully.")

def main():
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(MessageHandler(filters.AUDIO | filters.VOICE | filters.Document.AUDIO, handle_audio))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.ALL & ~filters.TEXT & ~filters.AUDIO & ~filters.VOICE & ~filters.Document.AUDIO, handle_other))
    app.add_handler(CallbackQueryHandler(button))
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
