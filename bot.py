import os, subprocess, requests, tempfile, asyncio, base64, re, math, shutil
import imageio_ffmpeg
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, filters, ContextTypes
from fpdf import FPDF

TOKEN = os.environ["TELEGRAM_TOKEN"]
GROQ = os.environ["GROQ_API_KEY"]
DEEPGRAM = os.environ["DEEPGRAM_API_KEY"]
GEMINI = os.environ["GEMINI_API_KEY"]
API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
LLAMA_MODEL = os.environ.get("LLAMA_MODEL", "llama-3.3-70b-versatile")
MAX_SECONDS = 2 * 60 * 60
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
users = {}
queue_lock = asyncio.Lock()
waiting = 0

def stamp(sec):
    sec = int(sec)
    return f"{sec//60:02d}:{sec%60:02d}"

def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎧 تفريغ محاضرة", callback_data="lecture")],
        [InlineKeyboardButton("🤖 شات Gemini", callback_data="chat_gemini"),
         InlineKeyboardButton("🦙 شات Llama", callback_data="chat_llama")],
    ])

def end_chat_menu():
    return InlineKeyboardMarkup([[InlineKeyboardButton("⏹️ إنهاء الشات", callback_data="end_chat")]])

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    users.setdefault(update.message.from_user.id, {})
    await update.message.reply_text("أهلاً بيك في الموسوعة 📚\nاختار عايز تعمل إيه:", reply_markup=main_menu())

async def handle_audio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    f = msg.audio or msg.voice or msg.document
    if not f:
        return
    duration = getattr(f, "duration", 0) or 0
    if duration > MAX_SECONDS:
        await msg.reply_text("مدة الريكورد يجب ألا تتعدى ساعتين ⏰")
        return
    users[msg.from_user.id] = {"file_id": f.file_id, "file_size": f.file_size or 0,
        "chat_id": msg.chat_id, "message_id": msg.message_id,
        "duration": duration, "transcript": None}
    await msg.reply_text("وصل الريكورد ✅\nاكتب اسم المحاضرة:")

def ask_gemini_chat(history):
    contents = []
    for role, text in history[-20:]:
        contents.append({"role": "user" if role == "user" else "model",
                         "parts": [{"text": text}]})
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": GEMINI, "Content-Type": "application/json"},
        json={"systemInstruction": {"parts": [{"text": "انت مساعد ذكي وصديق مذاكرة. رد بالعربي المصري البسيط، ولو السؤال بالإنجليزي رد بالإنجليزي. اشرح ببساطة ووضوح."}]},
              "contents": contents},
        timeout=300)
    r.raise_for_status()
    return r.json()["candidates"][0]["content"]["parts"][0]["text"]

def ask_llama_chat(history):
    messages = [{"role": "system", "content": "انت مساعد ذكي وصديق مذاكرة. رد بالعربي المصري البسيط، ولو السؤال بالإنجليزي رد بالإنجليزي. اشرح ببساطة ووضوح."}]
    for role, text in history[-20:]:
        messages.append({"role": role, "content": text})
    r = requests.post("https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {GROQ}", "Content-Type": "application/json"},
        json={"model": LLAMA_MODEL, "messages": messages},
        timeout=300)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]

async def send_long(msg, text, markup=None):
    chunks = [text[i:i+4000] for i in range(0, len(text), 4000)] or ["..."]
    for i, chunk in enumerate(chunks):
        await msg.reply_text(chunk, reply_markup=markup if i == len(chunks) - 1 else None)

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    data = users.setdefault(msg.from_user.id, {})
    mode = data.get("mode")
    if mode in ("chat_gemini", "chat_llama"):
        history = data.setdefault("history_" + mode, [])
        history.append(("user", msg.text))
        await msg.reply_text("بفكر... ⏳")
        try:
            if mode == "chat_gemini":
                reply = await asyncio.to_thread(ask_gemini_chat, history)
            else:
                reply = await asyncio.to_thread(ask_llama_chat, history)
        except Exception as e:
            await msg.reply_text(f"حصلت مشكلة 😔\n{e}", reply_markup=end_chat_menu())
            return
        history.append(("assistant", reply))
        await send_long(msg, reply, end_chat_menu())
        return
    if "file_id" not in data:
        await msg.reply_text("اختار الأول عايز تعمل إيه:", reply_markup=main_menu())
        return
    if "name" not in data:
        data["name"] = msg.text.strip()
        keyboard = [
            [InlineKeyboardButton("❓ الأسئلة المهمة", callback_data="questions"),
             InlineKeyboardButton("📚 مذكرة الموسوعة", callback_data="notes")],
            [InlineKeyboardButton("🎧 مذكرة التفريغ الكاملة", callback_data="transcribe")],
        ]
        await msg.reply_text(f"المحاضرة: {data['name']}\nاختار عايز إيه:", reply_markup=InlineKeyboardMarkup(keyboard))
        return
    await msg.reply_text("اختار من الزرارير اللي فوق 👆")

def make_chunks(path, minutes=15):
    outdir = tempfile.mkdtemp()
    pattern = os.path.join(outdir, "chunk_%03d.mp3")
    subprocess.run([FFMPEG, "-y", "-i", path, "-vn", "-ac", "1", "-ar", "16000",
                    "-b:a", "32k", "-f", "segment", "-segment_time", str(minutes * 60),
                    pattern], check=True, capture_output=True)
    return outdir, [os.path.join(outdir, x) for x in sorted(os.listdir(outdir))]

def group_30(items, offset):
    buckets = {}
    for start, text in items:
        text = text.strip()
        if not text:
            continue
        key = int(start // 30) * 30
        buckets.setdefault(key, []).append(text)
    return [f"[{stamp(offset + key)}] {' '.join(buckets[key])}" for key in sorted(buckets)]

def chunk_gemini(chunk, offset):
    audio = base64.b64encode(open(chunk, "rb").read()).decode()
    prompt = """فرّغ الصوت ده حرفياً زي ما اتقال بالظبط، من غير حذف ومن غير إضافة ومن غير شرح.
قسم التفريغ سطر كل 30 ثانية، وكل سطر يبدأ بتوقيته من أول الحتة دي بالشكل ده:
[00:00] كلام أول 30 ثانية
[00:30] كلام الـ 30 ثانية اللي بعدها
[01:00] وهكذا لحد آخر الحتة
خلي المصطلحات الإنجليزية بالإنجليزي زي ما اتقالت.
متكتبش أي حاجة تانية غير سطور التفريغ."""
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": GEMINI, "Content-Type": "application/json"},
        json={"contents": [{"parts": [{"text": prompt},
              {"inlineData": {"mimeType": "audio/mp3", "data": audio}}]}],
              "generationConfig": {"temperature": 0.0, "maxOutputTokens": 8192}},
        timeout=900)
    r.raise_for_status()
    text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
    items = []
    for line in text.split("\n"):
        m = re.match(r"\[(\d+):(\d{2})\]\s*(.*)", line.strip())
        if m:
            items.append((int(m.group(1)) * 60 + int(m.group(2)), m.group(3)))
        elif line.strip() and items:
            items[-1] = (items[-1][0], items[-1][1] + " " + line.strip())
    if not items:
        raise ValueError("Gemini did not return timestamps")
    return group_30(items, offset)

def chunk_groq(chunk, offset):
    with open(chunk, "rb") as fh:
        r = requests.post("https://api.groq.com/openai/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {GROQ}"},
            files={"file": ("chunk.mp3", fh, "audio/mpeg")},
            data={"model": "whisper-large-v3-turbo", "response_format": "verbose_json"},
            timeout=600)
    r.raise_for_status()
    items = [(seg["start"], seg["text"]) for seg in r.json().get("segments", [])]
    if not items:
        raise ValueError("Groq returned nothing")
    return group_30(items, offset)

def chunk_deepgram(chunk, offset):
    with open(chunk, "rb") as fh:
        r = requests.post("https://api.deepgram.com/v1/listen",
            params={"model": "nova-3", "language": "ar-EG", "smart_format": "true",
                    "punctuate": "true", "utterances": "true"},
            headers={"Authorization": f"Token {DEEPGRAM}", "Content-Type": "audio/mpeg"},
            data=fh.read(), timeout=900)
    r.raise_for_status()
    utterances = r.json()["results"].get("utterances", [])
    items = [(u["start"], u["transcript"]) for u in utterances]
    if not items:
        alt = r.json()["results"]["channels"][0]["alternatives"][0]
        items = [(0, alt["transcript"])]
    return group_30(items, offset)

def transcribe_smart(path):
    lines = []
    outdir, chunks = make_chunks(path, 15)
    try:
        for i, chunk in enumerate(chunks):
            offset = i * 900
            last_error = None
            for engine in (chunk_gemini, chunk_groq, chunk_deepgram):
                try:
                    lines.extend(engine(chunk, offset))
                    last_error = None
                    break
                except Exception as e:
                    last_error = e
            if last_error:
                raise last_error
    finally:
        shutil.rmtree(outdir, ignore_errors=True)
    return "\n".join(lines)

def ask_gemini(prompt):
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": GEMINI, "Content-Type": "application/json"},
        json={"contents": [{"parts": [{"text": prompt}]}],
              "generationConfig": {"temperature": 0.2, "maxOutputTokens": 8192}},
        timeout=900)
    r.raise_for_status()
    return r.json()["candidates"][0]["content"]["parts"][0]["text"]

def split_text(text, size=25000):
    parts, current = [], ""
    for line in text.split("\n"):
        if len(current) + len(line) > size and current:
            parts.append(current)
            current = ""
        current += line + "\n"
    if current:
        parts.append(current)
    return parts

def make_notes(transcript, name):
    out = []
    parts = split_text(transcript)
    for i, part in enumerate(parts, 1):
        prompt = f"""انت بتعمل مذكرة اسمها مذكرة الموسوعة لمحاضرة: {name}
ده الجزء {i} من {len(parts)} من تفريغ كلام الدكتور.
اشرح كلام الدكتور بأسلوب منظم وواضح بعناوين ونقط.
ممنوع تحذف أي معلومة أو مصطلح أو نقطة قالها الدكتور.
ممنوع تزود أي معلومة من عندك مش موجودة في التفريغ.
خلي المصطلحات الإنجليزية زي ما هي بالإنجليزي.
اكتب بالعربي المصري البسيط.
التفريغ:
{part}"""
        out.append(ask_gemini(prompt))
    return "\n\n".join(out)

def make_questions(transcript, name, lang):
    language = "English" if lang == "en" else "العربية"
    out = []
    parts = split_text(transcript)
    for i, part in enumerate(parts, 1):
        prompt = f"""اعمل أسئلة مهمة من الجزء {i} من {len(parts)} من محاضرة: {name}
لغة الأسئلة والإجابات: {language}
لازم الأسئلة تشمل 3 أنواع:
1) Multiple choice questions, كل سؤال 4 اختيارات، وحط الإجابة الصح تحت السؤال على طول.
2) List questions, أسئلة من نوع اذكر / عدّد، وحط الإجابة تحتها.
3) Definitions, عرّف المصطلحات المهمة، وحط التعريف تحتها.
غطي كل النقط المهمة، ومتزودش معلومة مش موجودة في التفريغ.
التفريغ:
{part}"""
        out.append(ask_gemini(prompt))
    return "\n\n".join(out)

def download_font():
    folder = tempfile.mkdtemp()
    regular = os.path.join(folder, "Amiri-Regular.ttf")
    bold = os.path.join(folder, "Amiri-Bold.ttf")
    base = "https://github.com/google/fonts/raw/main/ofl/amiri/"
    for name, path in [("Amiri-Regular.ttf", regular), ("Amiri-Bold.ttf", bold)]:
        r = requests.get(base + name, timeout=120)
        r.raise_for_status()
        open(path, "wb").write(r.content)
    return regular, bold

class PDF(FPDF):
    def header(self):
        self.set_font("Amiri", "B", 13)
        self.cell(0, 10, "الموسوعة محمد ابراهيم", align="C", new_x="LMARGIN", new_y="NEXT")
        self.ln(2)

def new_pdf(title, lecture_name):
    regular, bold = download_font()
    pdf = PDF()
    pdf.set_auto_page_break(True, 18)
    pdf.add_font("Amiri", "", regular)
    pdf.add_font("Amiri", "B", bold)
    pdf.set_text_shaping(True)
    pdf.add_page()
    pdf.ln(55)
    pdf.set_font("Amiri", "B", 26)
    pdf.multi_cell(0, 14, title, align="C")
    pdf.ln(10)
    pdf.set_font("Amiri", "B", 22)
    pdf.multi_cell(0, 13, lecture_name, align="C")
    pdf.ln(18)
    pdf.set_font("Amiri", "", 17)
    pdf.multi_cell(0, 11, "تم التفريغ بواسطة", align="C")
    pdf.set_font("Amiri", "B", 20)
    pdf.multi_cell(0, 12, "الموسوعة محمد ابراهيم", align="C")
    pdf.add_page()
    return pdf

def save_pdf(pdf, title, lecture_name):
    path = os.path.join(tempfile.mkdtemp(), f"{title} - {lecture_name}.pdf")
    pdf.output(path)
    return path

def make_pdf(title, lecture_name, body, align="R"):
    pdf = new_pdf(title, lecture_name)
    pdf.set_font("Amiri", "", 14)
    for paragraph in body.split("\n"):
        paragraph = paragraph.strip()
        if paragraph:
            pdf.multi_cell(0, 9, paragraph, align=align)
        else:
            pdf.ln(4)
    return save_pdf(pdf, title, lecture_name)

def make_transcript_pdf(lecture_name, transcript, duration):
    pdf = new_pdf("مذكرة التفريغ", lecture_name)
    words = len(re.sub(r"\[\d+:\d{2}\]", "", transcript).split())
    pdf.set_font("Amiri", "", 12)
    pdf.set_text_color(120, 120, 120)
    pdf.multi_cell(0, 8, f"تفريغ حرفي • المدة {stamp(duration)} • {words} كلمة", align="C")
    pdf.ln(6)
    pdf.set_text_color(0, 0, 0)
    for line in transcript.split("\n"):
        m = re.match(r"\[(\d+:\d{2})\]\s*(.*)", line.strip())
        if not m:
            continue
        time_text, body = m.group(1), m.group(2)
        pdf.set_font("Amiri", "", 14)
        width = pdf.get_string_width(body)
        lines_count = max(1, math.ceil(width / 145))
        block_height = lines_count * 9 + 6
        if pdf.get_y() + block_height > pdf.h - 20:
            pdf.add_page()
        y = pdf.get_y()
        pdf.set_fill_color(232, 245, 240)
        pdf.set_font("Amiri", "B", 11)
        pdf.set_xy(172, y)
        pdf.cell(20, 7, time_text, align="C", fill=True)
        pdf.set_font("Amiri", "", 14)
        pdf.set_xy(12, y)
        pdf.multi_cell(155, 9, body, align="R")
        pdf.set_y(max(pdf.get_y(), y + 9) + 6)
    return save_pdf(pdf, "مذكرة التفريغ", lecture_name)

async def download_large(chat_id, message_id, path):
    from pyrogram import Client
    async with Client("almosoa", api_id=API_ID, api_hash=API_HASH,
                      bot_token=TOKEN, in_memory=True) as client:
        message = await client.get_messages(chat_id, message_id)
        await client.download_media(message, file_name=path)

async def get_transcript(context, data):
    if data.get("transcript"):
        return data["transcript"]
    folder = tempfile.mkdtemp()
    path = os.path.join(folder, "lecture.audio")
    try:
        if data.get("file_size", 0) > 20 * 1024 * 1024:
            await download_large(data["chat_id"], data["message_id"], path)
        else:
            tg_file = await context.bot.get_file(data["file_id"])
            await tg_file.download_to_drive(path)
        text = await asyncio.to_thread(transcribe_smart, path)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    data["transcript"] = text
    return text

async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global waiting
    query = update.callback_query
    await query.answer()
    data = users.setdefault(query.from_user.id, {})
    choice = query.data
    if choice == "lecture":
        data.pop("mode", None)
        await query.message.reply_text("ابعت ريكورد المحاضرة، وآخره ساعتين 🎧")
        return
    if choice in ("chat_gemini", "chat_llama"):
        data["mode"] = choice
        data["history_" + choice] = []
        name = "Gemini 🤖" if choice == "chat_gemini" else "Llama بتاع ميتا 🦙"
        await query.message.reply_text(f"بدأ شات {name}\nاكتب أي سؤال، وهيفتكر كلامكم وانت بتكمل معاه.",
                                       reply_markup=end_chat_menu())
        return
    if choice == "end_chat":
        data.pop("mode", None)
        await query.message.reply_text("خلص الشات ✅\nاختار عايز تعمل إيه:", reply_markup=main_menu())
        return
    if "file_id" not in data:
        await query.message.reply_text("ابعت الريكورد من الأول 🎧", reply_markup=main_menu())
        return
    if choice == "questions":
        keyboard = [[InlineKeyboardButton("English", callback_data="q_en"),
                     InlineKeyboardButton("عربي", callback_data="q_ar")]]
        await query.message.reply_text("عايز الأسئلة بالإنجليزي ولا بالعربي؟",
                                       reply_markup=InlineKeyboardMarkup(keyboard))
        return
    if queue_lock.locked():
        waiting += 1
        number = waiting
        await query.message.reply_text(
            "صلى على سيدنا محمد وعلى اله وصحبه اجمعين\n"
            f"رقمك في الدور: {number} ⏳")
    else:
        number = 0
    async with queue_lock:
        if number:
            waiting -= 1
        try:
            if choice == "transcribe":
                await query.message.reply_text("بفرّغ وبجمع الريكورد كله في مذكرة PDF واحدة ⏳")
                text = await get_transcript(context, data)
                path = await asyncio.to_thread(make_transcript_pdf, data["name"], text, data.get("duration", 0))
                with open(path, "rb") as fh:
                    await query.message.reply_document(fh, caption="مذكرة التفريغ الكاملة جاهزة 📄")
            elif choice == "notes":
                await query.message.reply_text("بفرّغ وبعدين Gemini يعمل مذكرة الموسوعة، استنى شوية ⏳")
                text = await get_transcript(context, data)
                notes = await asyncio.to_thread(make_notes, text, data["name"])
                path = await asyncio.to_thread(make_pdf, "مذكرة الموسوعة", data["name"], notes, "R")
                with open(path, "rb") as fh:
                    await query.message.reply_document(fh, caption="مذكرة الموسوعة جاهزة 📚")
            elif choice in ("q_en", "q_ar"):
                lang = "en" if choice == "q_en" else "ar"
                await query.message.reply_text("بفرّغ وبعدين Gemini يعمل مذكرة الأسئلة، استنى شوية ⏳")
                text = await get_transcript(context, data)
                questions = await asyncio.to_thread(make_questions, text, data["name"], lang)
                align = "L" if lang == "en" else "R"
                path = await asyncio.to_thread(make_pdf, "مذكرة الأسئلة", data["name"], questions, align)
                with open(path, "rb") as fh:
                    await query.message.reply_document(fh, caption="مذكرة الأسئلة جاهزة ❓")
        except Exception as e:
            await query.message.reply_text(f"حصلت مشكلة 😔\n{e}")

def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.AUDIO | filters.VOICE | filters.Document.AUDIO, handle_audio))
    app.add_handler(CallbackQueryHandler(button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.run_polling()

if __name__ == "__main__":
    main()
