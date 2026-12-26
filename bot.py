import os, subprocess, requests, imageio_ffmpeg
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, MessageHandler, CommandHandler, CallbackQueryHandler, filters, ContextTypes
from fpdf import FPDF

TOKEN = os.environ["TELEGRAM_TOKEN"]
GROQ = os.environ["GROQ_API_KEY"]
MAX_SECONDS = 2*60*60 + 30*60
users = {}

async def start(update, context):
    await update.message.reply_text("ابعتلي ريكورد المحاضرة 🎧\nآخره 2 ساعة و30 دقيقة")

async def handle_audio(update, context):
    msg = update.message
    f = msg.audio or msg.voice or msg.document
    if (getattr(f, "duration", 0) or 0) > MAX_SECONDS:
        await msg.reply_text("مدة الريكورد يجب ألا تتعدى 2 ساعة و30 دقيقة")
        return
    users[msg.from_user.id] = {"file_id": f.file_id, "waiting_title": False, "mode": "", "lang": "ar"}
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("❓ الأسئلة المهمة", callback_data="questions"),
         InlineKeyboardButton("📚 مذكرة الموسوعة", callback_data="notes")],
        [InlineKeyboardButton("✍️ تفريغ حرفي دقيقة بدقيقة", callback_data="verbatim")],
    ])
    await msg.reply_text("🎧 وصل الريكورد. تحب تطلع منه إيه؟", reply_markup=kb)

def transcribe(path):
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    for x in os.listdir("/tmp"):
        if x.startswith("part_"): os.remove(f"/tmp/{x}")
    subprocess.run([ffmpeg, "-y", "-i", path, "-vn", "-ac", "1", "-ar", "16000",
                    "-b:a", "32k", "-f", "segment", "-segment_time", "600",
                    "/tmp/part_%03d.mp3"], check=True, capture_output=True)
    parts = sorted([f"/tmp/{x}" for x in os.listdir("/tmp") if x.startswith("part_")])
    minutes, full = {}, []
    for i, part in enumerate(parts):
        with open(part, "rb") as fh:
            r = requests.post("https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {GROQ}"}, files={"file": ("a.mp3", fh)},
                data={"model": "whisper-large-v3", "response_format": "verbose_json", "language": "ar"}, timeout=600)
        r.raise_for_status()
        for s in r.json().get("segments", []):
            m = int((s["start"] + i*600) // 60)
            minutes.setdefault(m, []).append(s["text"].strip())
            full.append(s["text"].strip())
        os.remove(part)
    return minutes, " ".join(full)

def ask_llm(system, text):
    out = []
    for i in range(0, len(text), 6000):
        r = requests.post("https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ}"},
            json={"model": "llama-3.3-70b-versatile", "temperature": 0.2, "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": text[i:i+6000]}]}, timeout=600)
        r.raise_for_status()
        out.append(r.json()["choices"][0]["message"]["content"])
    return "\n\n".join(out)

def make_notes(text):
    return ask_llm("حوّل كلام الدكتور لمذكرة منسقة بعناوين ونقط. ممنوع تنسى أي معلومة وممنوع تزود أي معلومة من عندك. التركة في الأسلوب والتنسيق فقط. خلي المصطلحات الإنجليزية زي ما هي.", text)

def make_questions(text, lang):
    language = "English only" if lang == "en" else "بالعربي، والمصطلحات الإنجليزية زي ما هي"
    return ask_llm(f"""اعمل مذكرة أسئلة من كلام الدكتور فقط، من غير ما تزود معلومة من عندك. اللغة: {language}.
قسّمها 3 أجزاء بالترتيب ده:
# اختيار من متعدد MCQ
أسئلة كتير بأفكار مختلفة تغطي كل سطر مهم، كل سؤال 4 اختيارات، وتحت كل سؤال على طول الإجابة والشرح.
# List
أسئلة الليست وإجابتها في نقط تحتها.
# Definitions
التعريفات المهمة وتعريف كل واحد زي ما الدكتور قاله.""", text)

def font(name, url):
    p = f"/tmp/{name}"
    if not os.path.exists(p):
        open(p, "wb").write(requests.get(url, timeout=60).content)
    return p

def make_pdf(title, body):
    reg = font("【entity-Amiri¦canonical_name=Amiri】.ttf", "https://github.com/google/fonts/raw/main/ofl/amiri/Amiri-Regular.ttf")
    bold = font("AmiriB.ttf", "https://github.com/google/fonts/raw/main/ofl/amiri/Amiri-Bold.ttf")
    pdf = FPDF(); pdf.set_auto_page_break(True, 20)
    pdf.add_font("【entity-amiri¦canonical_name=Amiri】", "", reg); pdf.add_font("【entity-amiri¦canonical_name=Amiri】", "B", bold)
    pdf.set_text_shaping(True); pdf.add_page(); pdf.ln(70)
    pdf.set_font("【entity-amiri¦canonical_name=Amiri】", "B", 28); pdf.multi_cell(0, 16, title, align="C"); pdf.ln(15)
    pdf.set_font("【entity-amiri¦canonical_name=Amiri】", "", 16); pdf.multi_cell(0, 10, "تم التفريغ بواسطة", align="C")
    pdf.set_font("【entity-amiri¦canonical_name=Amiri】", "B", 20); pdf.multi_cell(0, 12, "الموسوعة محمد إبراهيم", align="C")
    pdf.add_page()
    for line in body.split("\n"):
        line = line.strip()
        if not line:
            pdf.ln(4); continue
        if pdf.get_y() > 260: pdf.add_page()
        y = pdf.get_y()
        pdf.set_font("【entity-amiri¦canonical_name=Amiri】", "B", 11); pdf.set_y(10)
        pdf.multi_cell(0, 7, "الموسوعة محمد إبراهيم", align="C")
        pdf.set_y(max(y, 22))
        pdf.set_font("【entity-amiri¦canonical_name=Amiri】", "B" if line.startswith("#") else "", 15 if line.startswith("#") else 13)
        pdf.multi_cell(0, 9, line.lstrip("# ").strip(), align="R")
    pdf.output("/tmp/notes.pdf")
    return "/tmp/notes.pdf"

async def process(msg, uid):
    u = users[uid]
    await msg.reply_text("بفرّغ دلوقتي، استنى شوية ⏳")
    tg = await msg.get_bot().get_file(u["file_id"])
    await tg.download_to_drive("/tmp/audio.ogg")
    minutes, full = transcribe("/tmp/audio.ogg")
    if u["mode"] == "verbatim":
        buf = ""
        for m in sorted(minutes):
            buf += f"⏱ الدقيقة {m+1} ({m}:00 - {m+1}:00)\n{' '.join(minutes[m])}\n\n"
            if len(buf) > 3500:
                await msg.reply_text(buf); buf = ""
        if buf: await msg.reply_text(buf)
    else:
        await msg.reply_text("خلصت التفريغ، بعمل المذكرة دلوقتي 📚")
        body = make_notes(full) if u["mode"] == "notes" else make_questions(full, u["lang"])
        pdf = make_pdf(u["title"], body)
        await msg.reply_document(open(pdf, "rb"), filename=f"{u['title']}.pdf")

async def button(update, context):
    q = update.callback_query; await q.answer(); uid = q.from_user.id
    if q.data == "questions":
        users[uid]["mode"] = "questions"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("English", callback_data="lang_en"),
                                    InlineKeyboardButton("بالعربي", callback_data="lang_ar")]])
        await q.message.reply_text("عايز الأسئلة بالإنجليزي ولا بالعربي؟", reply_markup=kb)
    elif q.data in ("lang_en", "lang_ar"):
        users[uid]["lang"] = q.data[-2:]; users[uid]["waiting_title"] = True
        await q.message.reply_text("اسم المحاضرة إيه؟ اكتبه زي ما تحب يظهر على الغلاف")
    elif q.data == "notes":
        users[uid]["mode"] = "notes"; users[uid]["waiting_title"] = True
        await q.message.reply_text("اسم المحاضرة إيه؟ اكتبه زي ما تحب يظهر على الغلاف")
    else:
        users[uid]["mode"] = "verbatim"
        await process(q.message, uid)

async def text_msg(update, context):
    uid = update.message.from_user.id
    if users.get(uid, {}).get("waiting_title"):
        users[uid]["waiting_title"] = False
        users[uid]["title"] = update.message.text.strip()
        await process(update.message, uid)

app = Application.builder().token(TOKEN).build()
app.add_handler(CommandHandler("start", start))
app.add_handler(MessageHandler(filters.AUDIO | filters.VOICE | filters.Document.AUDIO, handle_audio))
app.add_handler(CallbackQueryHandler(button))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_msg))
app.run_polling()
