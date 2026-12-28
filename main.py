import os
import threading
import logging
import json
import re
import time
import uuid
import hmac
import hashlib
from functools import wraps
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl
import asyncio

from flask import (
    Flask, send_from_directory, jsonify, request, abort,
    session, redirect, url_for
)
from werkzeug.security import generate_password_hash, check_password_hash
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters
import psycopg2
from psycopg2.extras import RealDictCursor
from apscheduler.schedulers.background import BackgroundScheduler
import pytz

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = os.environ["WEBAPP_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]
ADMIN_SECRET = os.environ.get("ADMIN_SECRET", "zamira2024")
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "zamira2024")
SESSION_SECRET = os.environ.get("SESSION_SECRET", ADMIN_SECRET + "_session")
TASHKENT_TZ = pytz.timezone("Asia/Tashkent")

DEFAULT_REMINDER_TEXT = (
    "📚 Bugungi darsni o'tdingizmi?\n\n"
    "Har kuni 10 daqiqa — va ruscha gaplashishga yaqinlashasiz!"
)

# --- R2 (Cloudflare object storage) ---
R2_ACCOUNT_ID = os.environ.get("R2_ACCOUNT_ID", "")
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
R2_BUCKET = os.environ.get("R2_BUCKET", "")
R2_PUBLIC_URL = os.environ.get("R2_PUBLIC_URL", "").rstrip("/")

AUDIO_SLOTS = {"audirov": "Audirovaniye", "shadowing": "Shadowing", "taqlid": "Taqlid",
               "audio1": "1-audio", "audio2": "2-audio", "audio3": "3-audio"}
AUDIO_CTYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".ogg": "audio/ogg",
                ".oga": "audio/ogg", ".wav": "audio/wav", ".aac": "audio/aac"}

# --- Interfeys matnlari (default qiymatlar) ---
DEFAULT_UI = {
    "ui_welcome_title": "Rus tili",
    "ui_welcome_sub": "har kuni",
    "ui_welcome_desc": "Har kuni 30 daqiqa shug'ullanib 1 oyda begona odam bilan ruscha gapirib boshlang",
    "ui_course_label": "A1 — A2",
    "ui_course_desc": "Bilaman lekin gapira olmayman",
    "label_vocab": "Lug'at",
    "label_audio": "Audio mashq",
    "label_speaking": "Gapirish",
    "label_grammar": "Grammatika",
    "label_text": "Matn",
    "label_formula": "Nutq formulalari",
    "link_teacher": "zamira_russian",
    "link_ai_bot": "zamira_suhbatdosh_bot",
    "link_admin": "zamira_russian",
    "text_invite": "Men «Zamira Russian» ilovasida ruscha o'rganyapman 🇷🇺 Sen ham qo'shil!",
    "text_share": "",
    "bot_welcome": "Salom, {ism}! 👋\n\n*Zamira Russian* — ruscha gapirish kursi.\n\nKursga kirish uchun o'qituvchiga murojaat qiling va shu ID ni yuboring:\n🆔 `{id}`",
    "grant_msg": "🎉 Tabriklaymiz! Sizga kursga dostup berildi.\n\nEndi darslardan bemalol foydalanishingiz mumkin. O'qishlaringizga omad! 📚",
}

def r2_configured():
    return all([R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET, R2_PUBLIC_URL])

_r2_client = None
def get_r2_client():
    global _r2_client
    if _r2_client is None:
        import boto3
        from botocore.config import Config
        _r2_client = boto3.client(
            "s3",
            endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
            aws_access_key_id=R2_ACCESS_KEY_ID,
            aws_secret_access_key=R2_SECRET_ACCESS_KEY,
            region_name="auto",
            config=Config(signature_version="s3v4"),
        )
    return _r2_client

def upload_audio_to_r2(file_storage, level, day, slot):
    import time
    ext = os.path.splitext(file_storage.filename or "")[1].lower() or ".mp3"
    ctype = AUDIO_CTYPES.get(ext, "application/octet-stream")
    key = f"audio/{level}/{day}/{slot}{ext}"
    data = file_storage.read()
    get_r2_client().put_object(Bucket=R2_BUCKET, Key=key, Body=data,
                               ContentType=ctype, CacheControl="public, max-age=31536000")
    return f"{R2_PUBLIC_URL}/{key}?v={int(time.time())}"

def upload_pdf_to_r2(data, level, day):
    import time
    key = f"pdfs/{level}/{day}.pdf"
    get_r2_client().put_object(Bucket=R2_BUCKET, Key=key, Body=data, ContentType="application/pdf")
    return f"{R2_PUBLIC_URL}/{key}?v={int(time.time())}"

def upload_material_to_r2(data, level, day, section, slot=1):
    import time
    key = f"materials/{level}/{day}/{section}_{int(slot)}.pdf"
    get_r2_client().put_object(Bucket=R2_BUCKET, Key=key, Body=data, ContentType="application/pdf")
    return f"{R2_PUBLIC_URL}/{key}?v={int(time.time())}"

def save_lesson_file(level, day, filename, url):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""INSERT INTO lesson_files (level, day, filename, url, uploaded_at)
        VALUES (%s,%s,%s,%s, NOW())
        ON CONFLICT (level, day) DO UPDATE SET filename=EXCLUDED.filename, url=EXCLUDED.url, uploaded_at=NOW()""",
        (level, day, filename, url))
    conn.commit(); cur.close(); conn.close()

def get_lesson_files():
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT level, day, filename, url, uploaded_at FROM lesson_files ORDER BY level, day")
    rows = cur.fetchall(); cur.close(); conn.close(); return rows

def delete_lesson_file(level, day):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM lesson_files WHERE level=%s AND day=%s", (level, int(day)))
    conn.commit(); cur.close(); conn.close()

def save_material(level, day, section, slot, filename, url):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""INSERT INTO materials (level, day, section, slot, filename, url, uploaded_at)
        VALUES (%s,%s,%s,%s,%s,%s, NOW())
        ON CONFLICT (level, day, section, slot) DO UPDATE SET filename=EXCLUDED.filename, url=EXCLUDED.url, uploaded_at=NOW()""",
        (level, int(day), section, int(slot), filename, url))
    conn.commit(); cur.close(); conn.close()

def get_materials(level, day):
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT section, slot, filename, url FROM materials WHERE level=%s AND day=%s ORDER BY section, slot", (level, int(day)))
    rows = cur.fetchall(); cur.close(); conn.close()
    out = {}
    for r in rows:
        out.setdefault(r["section"], []).append({"slot": r.get("slot") or 1, "url": r["url"], "filename": r["filename"]})
    return out

def delete_material(level, day, section, slot):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM materials WHERE level=%s AND day=%s AND section=%s AND slot=%s", (level, int(day), section, int(slot)))
    conn.commit(); cur.close(); conn.close()

def get_videos(section=None):
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    if section:
        cur.execute("SELECT * FROM video_lessons WHERE section=%s ORDER BY sort_order, id", (section,))
    else:
        cur.execute("SELECT * FROM video_lessons ORDER BY section, sort_order, id")
    rows = cur.fetchall(); cur.close(); conn.close(); return rows

def add_video(section):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT COALESCE(MAX(sort_order),0)+1 FROM video_lessons WHERE section=%s", (section,))
    so = cur.fetchone()[0]
    cur.execute("INSERT INTO video_lessons (section, title, sort_order) VALUES (%s,%s,%s) RETURNING id",
                (section, "Yangi dars", so))
    vid = cur.fetchone()[0]; conn.commit(); cur.close(); conn.close(); return vid

def save_videos(lessons):
    conn = get_conn(); cur = conn.cursor()
    for i, l in enumerate(lessons):
        try:
            vid = int(l.get("id"))
        except Exception:
            continue
        cur.execute("""UPDATE video_lessons SET title=%s, descr=%s, youtube_url=%s, sort_order=%s WHERE id=%s""",
                    (l.get("title"), l.get("descr"), l.get("youtube_url"), i, vid))
    conn.commit(); cur.close(); conn.close()

def delete_video(vid):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM video_lessons WHERE id=%s", (vid,))
    conn.commit(); cur.close(); conn.close()

def set_video_task(vid, url, name=None):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE video_lessons SET task_pdf_url=%s, task_pdf_name=%s WHERE id=%s", (url, name, vid))
    conn.commit(); cur.close(); conn.close()

def upload_video_task_to_r2(data, vid):
    import time
    key = f"vidtasks/{vid}.pdf"
    get_r2_client().put_object(Bucket=R2_BUCKET, Key=key, Body=data, ContentType="application/pdf")
    return f"{R2_PUBLIC_URL}/{key}?v={int(time.time())}"

# --- AI (Claude API) bilan dars to'ldirish ---
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
AI_MODEL = os.environ.get("AI_MODEL", "claude-sonnet-4-6")

def ai_configured():
    return bool(ANTHROPIC_API_KEY)

AI_SYSTEM = (
    "O'zbekcha matnlarni FAQAT LOTIN alifbosida yoz (masalan: bo'sh joylar, to'g'ri javobni tanlang) - kirill alifbosida o'zbekcha YOZMA. Rus tilidagi matnlar esa kirill alifbosida qoladi. "
    "Sen rus tili kursi uchun dars kontentini tayyorlovchi yordamchisan. "
    "Foydalanuvchi bergan PDF matnidan dars mazmunini ajratib, QAT'IY faqat JSON qaytar. "
    "Hech qanday izoh, markdown belgisi yoki ortiqcha matn YO'Q. uz maydonlari — o'zbekcha tarjima. "
    "So'zlar va matnlarni PDF dan ol. Lekin lug'at uchun urg'u (stress, masalan приве́т), "
    "sinonim (sin), antonim (ant) va fe'l aspektlarini (НСВ/СВ) o'zing rus tili bilimingga tayanib to'ldir. "
    "Agar PDF da misol bo'lmasa, sodda tabiiy misollar (ex1/ex2) o'zing yoz. "
    "Formulalar uchun ham 2 tadan misol (ex1ru/ex1uz/ex2ru/ex2uz) o'zing tuz. "
    "writing_tasks — PDF dagi HAR BIR yozma topshiriq (ЗАДАНИЕ / Письмо bo'limi) uchun alohida obyekt; PDF da nechta topshiriq bo'lsa shuncha (bittasini emas, hammasini ol). "
    "Har biri: ru — topshiriq matni RUS tilida (PDF dagidek, tarjima qilma), uz — o'sha topshiriqning o'zbekcha tarjimasi, "
    "sample — shu topshiriqqa darajaga mos namuna javob (rus tilida; PDF da tayyor javob/образец bo'lsa o'shani ol, bo'lmasa o'zing yoz). "
    "speaking_questions: title — PDF dagi savol (rus tilida); answer — PDF da shu savolga berilgan namunaviy javob (rus tilida); "
    "agar PDF da tayyor javob bo'lsa o'shani ol, bo'lmasa darajaga mos qisqa (2-3 gap) namuna javob yoz; desc — kerak bo'lsa qisqa izoh (uz), aks holda bo'sh. "
    "audio_questions — audio matniga oid 7 ta tushunish savoli; har biriga 3-4 ta variant (options) va correct (to'g'ri variantning tartib raqami, 1 dan boshlab). "
    "formulas — darsga mos ANIQ 10 ta tayyor ibora/formula ber. Agar PDF da kam bo'lsa, o'sha dars mavzusiga mos qo'shimcha iboralar o'ylab topib 10 taga yetkaz (kam ham, ko'p ham emas — roppa-rosa 10 ta). "
    "reading_tasks — o'qish matniga oid 4-6 ta Правда/Не правда gapi (rus tilida); har biriga answer: '1' = Правда, '0' = Не правда. "
    "dialog — mavzu bo'yicha qisqa tabiiy suhbat (6-10 qator); har qator: sp — 'A' yoki 'B', ru — ruscha gap, uz — o'zbekcha tarjima. "
    "MUHIM: agar PDF da 'Активная лексика' va 'Пассивная лексика' deb ikkita alohida ro'yxat bo'lsa, "
    "IKKALASIDAN HAM barcha so'zlarni ol — hech birini tashlab ketma. So'zlar (Существительные, "
    "Прилагательные, Глаголы) vocab ga, iboralar (Фразы) esa formulas ga tushadi. "
    "Shunday PDF da vocab da ~50 ta, formulas da ~20 ta element bo'ladi; bunday holda formulas uchun "
    "'roppa-rosa 10 ta' qoidasi QO'LLANMAYDI — PDF dagi hamma iborani ol. "
    "grammar — HAR BIR ПРАВИЛО uchun alohida element. Qoidani BITTA UZUN MATNGA tiqishtirma, "
    "PDF dagi tuzilishni saqla: intro — qoidaning kirish izohi (1-2 jumla, rus tilida); "
    "table — PDF dagi jadval: {\"head\":[ustun nomlari], \"rows\":[[katak, katak, ...], ...]}; "
    "note — «ВНИМАНИЕ» / «ВАЖНО» / «ЗАПОМНИТЕ» izohi; example — misollar. "
    "Jadval bo'lmasa table ni null qoldir. Har katakni alohida yoz, matnlarni bir-biriga yopishtirma. "
    "«Речь на уровень выше» bo'limi — bu IBORA EMAS, QOIDA. Undagi har bir mavzuni "
    "(masalan Числительные 0-100, «Который», Союзы И/А/НО) grammar ga ALOHIDA element qilib qo'sh, "
    "asosiy qoidalardan KEYIN, va ularga \"high\": true qo'y. Asosiy ПРАВИЛО 1/2/3 larga \"high\": false. "
    "title — mavzu nomi, sub — qisqa izoh, res — qoida/jadval mazmuni, example — misollar. "
    "Bu mavzularning mashqlari (Упражнение 8, 9, 10) ham shu qoidalarga bog'lanadi. "
    "audio_scripts — audirovanie kuni uchun: PDF dagi HAR BIR audio (Аудио 1, Аудио 2, Аудио 3) "
    "uchun alohida element, tartib bilan: "
    "[{\"slot\":1,\"title\":\"1-audio · mavzu\",\"ru\":\"skript matni\",\"uz\":\"tarjimasi\"}]. "
    "slot — audio raqami (1, 2, 3). ru — skriptni PDF dagidek to'liq yoz. "
    "Boshqa kunlarda bo'sh [] qoldir. "
    "HAR BIR vocab elementiga ikki maydon qo'sh: \"pos\" — so'z turkumi: \"ot\" (существительное), "
    "\"sifat\" (прилагательное) yoki \"fel\" (глагол); va \"passive\" — true (Пассивная лексика "
    "ro'yxatidan) yoki false (Активная лексика ro'yxatidan). "
    "HAR BIR formulas elementiga \"passive\" maydonini qo'sh: Пассивная лексика ichidagi «Фразы» "
    "dan olingan bo'lsa true, Активная лексика ichidagi «Фразы» dan bo'lsa false. "
    "HAR BIR grammar elementiga \"high\" maydonini qo'sh: «Речь на уровень выше» dan bo'lsa true, "
    "asosiy ПРАВИЛО bo'lsa false. "
    "phonetics — PDF da «Фонетика» / «Звуки» bo'limi bo'lsa: title (mavzu nomi), intro (izoh, uz), "
    "pairs (taqqoslanadigan juft so'zlar: a, a_uz, b, b_uz), note (ЗАПОМНИТЕ izohi, uz). "
    "Bo'lmasa bo'sh [] qoldir. "
    "mistakes — «Xatolar daftari» / «Типичные ошибки» jadvali: har qatori wrong (noto'g'ri variant, rus), "
    "right (to'g'ri variant, rus), why (nega, o'zbekcha). Bo'lmasa []. "
    "can_do — «После урока вы умеете» ro'yxati: har bandi o'zbekcha bitta qator matn. Bo'lmasa []. "
    "sin/ant/nsv/sv mos kelmasa bo'sh qoldir. Bo'lim umuman bo'lmasa bo'sh ro'yxat [] qoldir. "
    "Agar daraja B1 bo'lsa, har lug'at so'ziga kontekst mashqi qo'sh: kx_q — so'z ishlatilgan tabiiy rus gapi, "
    "lekin o'sha so'z o'rniga ___ (uchta pastki chiziq) qo'yilgan; kx_a — bo'sh joyga to'g'ri keladigan so'z (gapdagi shakli); "
    "kx — 3 ta yaqin, lekin noto'g'ri variant (rus tilida, bir xil turkum). A1 uchun kx_q/kx_a ni bo'sh, kx ni [] qoldir. JSON sxemasi:\n"
    '{"title":"dars nomi","razgovor_start":"",'
    '"vocab":[{"ru":"","stress":"","uz":"","pos":"ot","passive":false,"ex1ru":"","ex1uz":"","ex2ru":"","ex2uz":"","sin":"","ant":"","nsv":"","sv":"","kx_q":"","kx_a":"","kx":[]}],'
    '"formulas":[{"ru":"","uz":"","passive":false,"ex1ru":"","ex1uz":"","ex2ru":"","ex2uz":""}],'
    '"audio_scripts":[{"slot":1,"title":"","ru":"","uz":""}],'
    '"exam_questions":[{"q":"","options":["",""],"correct":"1"}],'
    '"reading_texts":[{"level":"","ru":"","uz":""}],'
    '"grammar":[{"title":"","sub":"","intro":"","table":{"head":["",""],"rows":[["",""]]},"note":"","base":"","res":"","example":"","high":false}],'
    '"phonetics":[{"title":"","intro":"","pairs":[{"a":"","a_uz":"","b":"","b_uz":""}],"note":""}],'
    '"mistakes":[{"wrong":"","right":"","why":""}],'
    '"can_do":[""],'
    '"speaking_questions":[{"title":"","desc":"","format":"","answer":""}],'
    '"audio_questions":[{"q":"","options":["",""],"correct":"1"}],'
    '"writing_tasks":[{"ru":"","uz":"","sample":""}],'
    '"reading_tasks":[{"q":"","answer":"1"}],'
    '"dialog":[{"sp":"A","ru":"","uz":""}]}'
)


# ============ AI QUVURI: BO'LAKLARGA AJRATILGAN CHAQIRUVLAR ============
# Sabab: bitta ulkan JSON (58 so'z + 22 ibora + 7 jadval + matnlar) 16k token
# chegarasidan oshib ketadi va yarmida uzilib qoladi. Shuning uchun har bo'lim
# alohida, o'z byudjeti bilan so'raladi va parallel ishlaydi. Bittasi yiqilsa
# qolganlari saqlanib qoladi.

AI_RULES_COMMON = (
    "O'zbekcha matnlarni FAQAT LOTIN alifbosida yoz — kirill alifbosida o'zbekcha YOZMA. "
    "Rus tilidagi matnlar kirill alifbosida qoladi. "
    "QAT'IY faqat JSON qaytar: izoh, markdown belgisi yoki ortiqcha matn YO'Q. "
    "uz maydonlari — o'zbekcha tarjima. "
)

AI_PART_SYSTEM = {
 "vocab": AI_RULES_COMMON + (
    "Sen PDF dan rus tili darsining LUG'ATINI ajratasan. Iboralarni (Фразы) OLMA — ular alohida so'raladi.\n"
    "PDF da «Активная лексика» va «Пассивная лексика» deb ikkita ro'yxat bo'lsa, IKKALASIDAN HAM "
    "barcha so'zlarni ol — bittasini ham tashlab ketma.\n"
    "So'zlar (Существительные, Прилагательные, Глаголы) -> vocab.\n"
    "HAR BIR vocab elementi uchun MAJBURIY:\n"
    "  ru — so'z PDF dagidek (urg'usiz);\n"
    "  stress — AYNAN o'sha so'z, urg'u belgisi bilan (вне́шность, хара́ктер). Bo'sh QOLDIRMA;\n"
    "  uz — o'zbekcha tarjima;\n"
    "  pos — \"ot\", \"sifat\" yoki \"fel\";\n"
    "  passive — true (Пассивная) yoki false (Активная);\n"
    "  ex1ru — so'z ishlatilgan sodda ruscha gap (PDF da bo'lsa o'shani ol);\n"
    "  ex1uz — AYNAN o'sha gapning o'zbekcha tarjimasi. Bo'sh QOLDIRMA.\n"

    "ex2ru/ex2uz — ixtiyoriy. sin/ant/nsv/sv — mos kelmasa bo'sh.\n"
    "Daraja B1 bo'lsa har so'zga kontekst mashqi: kx_q (so'z o'rniga ___ qo'yilgan ruscha gap), "
    "kx_a (bo'sh joyga tushadigan shakl), kx (3 ta noto'g'ri variant). A1 uchun bo'sh qoldir.\n"
    'JSON: {"title":"dars nomi","vocab":[{"ru":"","stress":"","uz":"","pos":"ot","passive":false,'
    '"ex1ru":"","ex1uz":"","ex2ru":"","ex2uz":"","sin":"","ant":"","nsv":"","sv":"","kx_q":"","kx_a":"","kx":[]}]}'
 ),
 "formulas": AI_RULES_COMMON + (
    "Sen PDF dan NUTQ FORMULALARINI (Фразы / Речевые формулы) ajratasan. Boshqa hech narsa qaytarma.\n"
    "PDF da «Фразы» ro'yxati aktiv va passiv qismlarga bo'lingan bo'lishi mumkin — IKKALASIDAN HAM "
    "barcha iboralarni ol, bittasini ham tashlab ketma. Odatda 20-22 ta ibora bo'ladi.\n"
    "HAR BIR element uchun MAJBURIY:\n"
    "  ru — ibora PDF dagidek;\n"
    "  uz — o'zbekcha tarjimasi;\n"
    "  passive — true (passiv ro'yxatdan) yoki false (aktiv);\n"
    "  ex1ru — ibora ishlatilgan ruscha gap (PDF da bo'lsa o'shani ol);\n"
    "  ex1uz — AYNAN o'sha gapning o'zbekcha tarjimasi. Bo'sh QOLDIRMA.\n"
    "ex2ru/ex2uz — ixtiyoriy.\n"
    'JSON: {"title":"dars nomi","formulas":[{"ru":"","uz":"","passive":false,'
    '"ex1ru":"","ex1uz":"","ex2ru":"","ex2uz":""}]}'
 ),
 "grammar": AI_RULES_COMMON + (
    "Sen PDF dan GRAMMATIKA qoidalarini ajratasan. Boshqa hech narsa qaytarma.\n"
    "HAR BIR ПРАВИЛО uchun alohida element. Qoidani bitta uzun matnga tiqishtirma — "
    "PDF dagi tuzilishni saqla:\n"
    "  title — qoida nomi (rus tilida, «ПРАВИЛО 1 ·» prefiksisiz);\n"
    "  intro — kirish izohi (1-2 jumla);\n"
    "  table — PDF dagi JADVAL: {\"head\":[ustunlar],\"rows\":[[katak,katak],...]}. "
    "Har katakni alohida yoz, yopishtirma. PDF da jadval bo'lsa uni ALBATTA to'ldir — "
    "jadvalsiz qoida qabul qilinmaydi. Jadval umuman bo'lmasa table: null;\n"
    "  note — «ВНИМАНИЕ» / «ВАЖНО» / «ЗАПОМНИТЕ» / «ИСКЛЮЧЕНИЯ» izohlari TO'LIQ. "
    "PDF dagi istisnolar ro'yxatini ham shu yerga kirit. Bo'sh qoldirma;\n"
    "  example — misollar bitta qatorda, « · » bilan ajratilgan;\n"
    "  high — «Речь на уровень выше» bo'limidan bo'lsa true, asosiy ПРАВИЛО bo'lsa false.\n"
    "«Речь на уровень выше» — bu IBORA EMAS, QOIDA. Undagi har mavzuni alohida element qilib, "
    "asosiy qoidalardan KEYIN qo'sh va high: true qo'y.\n"
    "phonetics — «Фонетика» bo'limi bo'lsa: title, intro (uz), pairs ({a,a_uz,b,b_uz}), note (uz).\n"
    "mistakes — «Xatolar daftari» / «Типичные ошибки»: wrong (rus), right (rus), why (uz). "
    "PDF da nechta bo'lsa shuncha.\n"
    "can_do — «После урока вы умеете» ro'yxati: har bandi o'zbekcha bitta qator. "
    "PDF da nechta bo'lsa shuncha.\n"
    'JSON: {"title":"dars nomi","grammar":[{"title":"","sub":"","intro":"",'
    '"table":{"head":[""],"rows":[[""]]},"note":"","example":"","high":false}],'
    '"phonetics":[{"title":"","intro":"","pairs":[{"a":"","a_uz":"","b":"","b_uz":""}],"note":""}],'
    '"mistakes":[{"wrong":"","right":"","why":""}],"can_do":[""]}'
 ),
 "audio": AI_RULES_COMMON + (
    "Sen PDF dan AUDIO skriptlarini va audio test savollarini ajratasan. Boshqa hech narsa qaytarma.\n"
    "PDF dagi HAR BIR audio (Аудио 1, Аудио 2, Аудио 3) uchun alohida element, tartib bilan:\n"
    "  slot — audio raqami (1, 2, 3);\n"
    "  title — RUS tilida: \"1-audio · «Nom»\" ko'rinishida. O'zbekchaga tarjima QILMA;\n"
    "  ru — skript matni PDF dagidek TO'LIQ. DIALOG bo'lsa har replikani ALOHIDA QATORGA yoz "
    "(qator boshida «— »). Replikalarni bir qatorga yopishtirma;\n"
    "  uz — tarjimasi, AYNAN shu qator tuzilishi bilan (ruscha nechta qator bo'lsa, o'zbekchasi ham shuncha).\n"
    "audio_questions — har audio uchun 5-7 tadan tushunish savoli: q (rus), options (3-4 variant), "
    "correct (to'g'ri variant tartib raqami, 1 dan), ref (audio raqami-1).\n"
    'JSON: {"title":"dars nomi","audio_scripts":[{"slot":1,"title":"","ru":"","uz":""}],'
    '"audio_questions":[{"q":"","options":["",""],"correct":"1","ref":0}]}'
 ),
 "reading": AI_RULES_COMMON + (
    "Sen PDF dan O'QISH matnlarini ajratasan. Boshqa hech narsa qaytarma.\n"
    "HAR BIR matn uchun alohida element:\n"
    "  level — matn sarlavhasi RUS tilida, PDF dagidek: \"Текст 1 · «Nom» (обязательный)\". "
    "Bo'sh QOLDIRMA;\n"
    "  ru — matn PDF dagidek TO'LIQ. Abzatslarni saqla. DIALOG yoki savol-javob bo'lsa "
    "har replikani ALOHIDA QATORGA yoz (qator boshida «— »), bir qatorga ikkita replika yozma;\n"
    "  uz — tarjimasi, AYNAN shu qator va abzats tuzilishi bilan.\n"
    "reading_tasks — matnlarga oid 5-6 ta Верно/Неверно gapi (rus tilida), "
    "har biriga answer: \"1\" = Верно, \"0\" = Неверно.\n"
    "DIQQAT: «Shadowing» / «Таqlid» bo'limini OLMA — u kursdan butunlay chiqarilgan.\n"
    'JSON: {"title":"dars nomi","reading_texts":[{"level":"","ru":"","uz":""}],'
    '"reading_tasks":[{"q":"","answer":"1"}]}'
 ),
 "speaking": AI_RULES_COMMON + (
    "Sen PDF dan OG'ZAKI va YOZMA topshiriqlarni ajratasan. Boshqa hech narsa qaytarma.\n"
    "speaking_questions — PDF dagi og'zaki savollar: title (savol, rus tilida), "
    "answer (namunaviy javob rus tilida; PDF da bo'lsa o'shani ol, bo'lmasa 2-3 gap yoz), desc (uz izoh yoki bo'sh).\n"
    "writing_tasks — PDF dagi HAR BIR yozma topshiriq (ЗАДАНИЕ / Письмо): "
    "ru (topshiriq matni rus tilida), uz (tarjimasi), sample (namuna javob rus tilida; "
    "PDF da ОБРАЗЕЦ bo'lsa o'shani to'liq ol). PDF da nechta bo'lsa shuncha.\n"
    "exam_questions — PDF imtihon kuniniki bo'lsa: q, options, correct. Aks holda [].\n"
    'JSON: {"title":"dars nomi","speaking_questions":[{"title":"","desc":"","answer":""}],'
    '"writing_tasks":[{"ru":"","uz":"","sample":""}],'
    '"exam_questions":[{"q":"","options":["",""],"correct":"1"}]}'
 ),
}

# Qaysi kunda qaysi bo'laklar so'raladi
KIND_PARTS = {
    "dars":  ["vocab", "formulas", "grammar", "speaking"],
    "audio": ["audio", "speaking"],
    "matn":  ["reading", "speaking"],
    "exam":  ["speaking"],
    "old":   ["vocab", "formulas", "grammar", "audio", "reading", "speaking"],
}

PART_EMPTY = {
    "vocab":    {"vocab": []},
    "formulas": {"formulas": []},
    "grammar":  {"grammar": [], "phonetics": [], "mistakes": [], "can_do": []},
    "audio":    {"audio_scripts": [], "audio_questions": []},
    "reading":  {"reading_texts": [], "reading_tasks": []},
    "speaking": {"speaking_questions": [], "writing_tasks": [], "exam_questions": []},
}

def _ai_json(system, user, max_tokens=16000):
    """Bitta AI chaqiruvi -> JSON. Buzuq bo'lsa bir marta tuzattiramiz."""
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    msg = client.messages.create(model=AI_MODEL, max_tokens=max_tokens,
                                 system=system, messages=[{"role": "user", "content": user}])
    text = "".join(getattr(b, "text", "") for b in msg.content).strip()
    raw = _extract_json(text)
    data = _try_json(raw)
    if data is not None:
        return data
    if not raw:
        raise ValueError("AI bo'sh javob qaytardi")
    rep = client.messages.create(
        model=AI_MODEL, max_tokens=max_tokens,
        system="Sen JSON tuzatuvchisan. Faqat to'g'ri, to'liq JSON qaytar. Izoh yoki ``` yozma.",
        messages=[{"role": "user", "content":
                   "Quyidagi JSON buzuq yoki to'liq emas. To'g'rila va FAQAT to'g'ri JSON qaytar:\n\n" + raw}])
    rtext = "".join(getattr(b, "text", "") for b in rep.content).strip()
    data = _try_json(_extract_json(rtext))
    if data is None:
        raise ValueError("AI to'g'ri JSON qaytarmadi")
    return data

def ai_generate_part(pdf_text, level, day, part):
    sysmsg = AI_PART_SYSTEM[part]
    user = (f"Daraja: {level}, {day}-kun ({day_kind(day)} kuni). "
            f"FAQAT to'g'ri va to'liq JSON qaytar (ortiqcha vergulsiz, ``` belgisisiz, izohsiz). "
            f"Quyidagi dars matnidan faqat o'z bo'liminni ajrat:\n\n{pdf_text[:60000]}")
    return _ai_json(sysmsg, user)

def ai_generate_lesson_parts(pdf_text, level, day, on_step=None):
    """Bo'laklarni PARALLEL so'raydi va bitta dars obyektiga yig'adi.
    Bir bo'lak yiqilsa, qolganlari saqlanadi; yiqilgani ogohlantirishga tushadi."""
    kind = day_kind(day)
    parts = KIND_PARTS.get(kind) or KIND_PARTS["old"]
    out, errs, box = {}, [], {}

    def run(p):
        try:
            box[p] = ai_generate_part(pdf_text, level, day, p)
        except Exception as e:
            box[p] = None
            logger.exception("AI bo'lak xato: %s", p)
            errs.append(f"{p} bo'limi olinmadi ({e})")

    ths = [threading.Thread(target=run, args=(p,), daemon=True) for p in parts]
    for t in ths:
        t.start()
    for t in ths:
        t.join()

    for p in parts:
        got = box.get(p)
        base = dict(PART_EMPTY[p])
        if isinstance(got, dict):
            for k in base:
                if got.get(k) not in (None, ""):
                    base[k] = got[k]
            if (got.get("title") or "").strip() and not (out.get("title") or "").strip():
                out["title"] = got["title"].strip()
        out.update(base)

    # so'ralmagan bo'limlar bo'sh bo'lib qolsin
    for p, empty in PART_EMPTY.items():
        for k, v in empty.items():
            out.setdefault(k, v)
    out.setdefault("title", "")
    out.setdefault("razgovor_start", "")
    out.setdefault("dialog", [])
    return out, errs


# ============ FORMATLASH: AI dan qat'i nazar bir xil ko'rinish ============

_REPLICA_RE = re.compile(r"([?!.\u2026])\s+\u2014\s")

def split_replicas(s):
    """Dialogda har replika alohida qatorga tushsin."""
    if not isinstance(s, str) or "\u2014" not in s:
        return s
    return "\n".join(_REPLICA_RE.sub("\\1\n\u2014 ", line) for line in s.split("\n"))

_SAMPLE_PATS = [
    (re.compile(r"(?<=[.!?\u2026])\s+(?=[АБAB]\s*:)"), "\n"),      # A: / Б: replikalari
    (re.compile(r"(?<=[.!?\u2026])\s+(?=\d{1,2}\.\s)"), "\n"),      # 1. 2. 3. ro'yxati
]

def split_numbered(s, min_hits=3):
    """Bitta abzatsga yopishgan ro'yxat yoki dialogni qatorlarga ajratadi."""
    if not isinstance(s, str) or "\n" in s or len(s) < 80:
        return s
    for pat, rep in _SAMPLE_PATS:
        if len(pat.findall(s)) >= min_hits - 1:
            return pat.sub(rep, s)
    return s

def polish_lesson(data, day):
    """AI natijasini bir xil ko'rinishga keltiradi: dialoglar qator-qator,
    matn sarlavhalari joyida, uzun namunalar bo'lingan."""
    if not isinstance(data, dict):
        return data

    for t in (data.get("reading_texts") or []):
        if not isinstance(t, dict):
            continue
        t["ru"] = split_replicas(split_numbered(t.get("ru") or ""))
        t["uz"] = split_replicas(split_numbered(t.get("uz") or ""))

    for i, a in enumerate(data.get("audio_scripts") or []):
        if not isinstance(a, dict):
            continue
        a["ru"] = split_replicas(split_numbered(a.get("ru") or ""))
        a["uz"] = split_replicas(split_numbered(a.get("uz") or ""))
        if not (a.get("title") or "").strip():
            a["title"] = f"{int(a.get('slot') or (i + 1))}-audio"

    # shadowing kursdan chiqarilgan — AI qaytarsa ham tashlab yuboramiz
    data["shadowing_ru"] = ""
    data["shadowing_uz"] = ""

    for w in (data.get("writing_tasks") or []):
        if isinstance(w, dict):
            w["sample"] = split_numbered(w.get("sample") or "")

    for q in (data.get("speaking_questions") or []):
        if isinstance(q, dict):
            q["answer"] = split_numbered(q.get("answer") or "")

    return data

def fill_reading_titles(data, text):
    """Matn sarlavhasi bo'sh qolsa PDF dan «Текст N · «Nom»» ni topib qo'yamiz."""
    rts = data.get("reading_texts") or []
    if not rts:
        return data
    found = re.findall(r"(Т\s*Е\s*К\s*С\s*Т|Текст)\s*(\d)\s*[\u00b7\u2014\-:]?\s*(\u00ab[^\u00bb]{2,70}\u00bb)",
                       text or "", re.I)
    for i, t in enumerate(rts):
        if not isinstance(t, dict) or (t.get("level") or "").strip():
            continue
        if i < len(found):
            t["level"] = f"Текст {found[i][1]} \u00b7 {found[i][2]}"
        else:
            t["level"] = f"Текст {i + 1}"
    return data

def fill_stress(data, level, day):
    """Lug'atda urg'u tushib qolgan bo'lsa, faqat urg'u uchun alohida qisqa so'rov."""
    voc = data.get("vocab") or []
    miss = [v for v in voc if isinstance(v, dict) and (v.get("ru") or "")
            and not (v.get("stress") or "").strip()]
    if not miss:
        return data, None
    words = [v["ru"] for v in miss][:120]
    try:
        res = _ai_json(
            "Sen rus tilida urg'u qo'yuvchisan. Har so'zni AYNAN o'zini qaytarib, "
            "urg'uli unliga U+0301 belgisini qo'y (вне́шность). Boshqa hech narsa o'zgartirma. "
            "QAT'IY faqat JSON qaytar.\n"
            'JSON: {"stress":[{"ru":"","stress":""}]}',
            "Quyidagi so'zlarga urg'u qo'y:\n" + "\n".join(words), max_tokens=6000)
        m = {(x.get("ru") or ""): (x.get("stress") or "")
             for x in (res.get("stress") or []) if isinstance(x, dict)}
        for v in miss:
            st = m.get(v["ru"]) or ""
            if st:
                v["stress"] = st
    except Exception as e:
        logger.exception("Urg'u to'ldirish xato")
        return data, f"urg'ular to'ldirilmadi ({e})"
    left = [v for v in voc if isinstance(v, dict) and not (v.get("stress") or "").strip()]
    return data, (f"{len(left)} ta so'zda urg'u yo'q" if left else None)

def fill_uz_examples(data):
    """ex1uz tushib qolgan so'zlar uchun alohida qisqa tarjima so'rovi."""
    voc = data.get("vocab") or []
    miss = [v for v in voc if isinstance(v, dict) and (v.get("ex1ru") or "")
            and not (v.get("ex1uz") or "").strip()]
    if not miss:
        return data, None
    try:
        res = _ai_json(
            "Sen ruschadan o'zbekchaga tarjimonsan. O'zbekchani FAQAT LOTIN alifbosida yoz. "
            "Har gapni tarjima qil, tartibini saqla. QAT'IY faqat JSON qaytar.\n"
            'JSON: {"tr":[{"ru":"","uz":""}]}',
            "Tarjima qil:\n" + "\n".join(v["ex1ru"] for v in miss[:120]), max_tokens=8000)
        m = {(x.get("ru") or ""): (x.get("uz") or "")
             for x in (res.get("tr") or []) if isinstance(x, dict)}
        for v in miss:
            uz = m.get(v["ex1ru"]) or ""
            if uz:
                v["ex1uz"] = uz
    except Exception as e:
        logger.exception("Misol tarjimasi xato")
        return data, f"misol tarjimalari to'ldirilmadi ({e})"
    return data, None


def extract_pdf_text_bytes(data):
    import io
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((p.extract_text() or "") for p in reader.pages)

def extract_pdf_text(file_storage):
    return extract_pdf_text_bytes(file_storage.read())

def _extract_json(text):
    import re
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*", "", t).rsplit("```", 1)[0].strip()
    a = t.find("{"); z = t.rfind("}")
    if a >= 0 and z > a:
        t = t[a:z + 1]
    return t

def _try_json(text):
    import re
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    fixed = re.sub(r",(\s*[}\]])", r"\1", text)  # ortiqcha vergullar
    try:
        return json.loads(fixed)
    except Exception:
        return None

def ai_generate_lesson(pdf_text, level, day):
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    msg = client.messages.create(
        model=AI_MODEL, max_tokens=16000, system=AI_SYSTEM,
        messages=[{"role": "user",
                   "content": f"Daraja: {level}, {day}-kun. {DAY_KIND_BRIEF.get(day_kind(day), '')} "
                              f"FAQAT to'liq va to'g'ri JSON qaytar "
                              f"(ortiqcha vergulsiz, ``` belgisisiz, izohsiz). "
                              f"Quyidagi matndan darsni tayyorla:\n\n{pdf_text[:60000]}"}]
    )
    text = "".join(getattr(b, "text", "") for b in msg.content).strip()
    raw = _extract_json(text)
    data = _try_json(raw)
    if data is not None:
        return data
    # Buzuq JSON — AI ga to'g'rilashni so'raymiz (bir marta)
    rep = client.messages.create(
        model=AI_MODEL, max_tokens=16000,
        system="Sen JSON tuzatuvchisan. Faqat to'g'ri, to'liq JSON qaytar. Izoh yoki ``` yozma.",
        messages=[{"role": "user", "content": "Quyidagi JSON buzuq yoki to'liq emas. To'g'rila va FAQAT to'g'ri JSON qaytar:\n\n" + raw}]
    )
    rtext = "".join(getattr(b, "text", "") for b in rep.content).strip()
    data = _try_json(_extract_json(rtext))
    if data is not None:
        return data
    raise ValueError("AI to'g'ri JSON qaytarmadi. Qayta urinib ko'ring (yoki PDF ni soddalashtiring).")

AI_TASKS_SYSTEM = (
    "O'zbekcha matnlarni FAQAT LOTIN alifbosida yoz (masalan: bo'sh joylar, to'g'ri javobni tanlang) - kirill alifbosida o'zbekcha YOZMA. Rus tilidagi matnlar esa kirill alifbosida qoladi. "
    "Sen rus tili darsidagi MASHQLARNI ajratib oluvchi yordamchisan. "
    "PDF matnidan BARCHA topshiriq va mashqlarni topib, QAT'IY faqat JSON qaytar. "
    "Izoh, markdown belgisi yoki ortiqcha matn YO'Q.\n"
    "Har mashq quyidagi 6 turdan biriga tushadi. Mazmuniga qarab eng mos turni tanla:\n"
    "1) fill — bo'sh joyni to'ldirish (Заполни пропуски, Вставь, Поставь в правильную форму, Подстановка). "
    "{\"type\":\"fill\",\"title\":\"\",\"desc\":\"\",\"hint\":\"variantlar vergul bilan yoki bo'sh\","
    "\"items\":[[\"gap matni ___ bilan\",\"to'g'ri javob\"]]} "
    "MUHIM: har gapda ANIQ bitta ___ bo'lsin; PDF da bir gapda bir nechta tushirilgan joy bo'lsa, alohida item qil.\n"
    "2) choose — variantlardan tanlash (Выбери правильный вариант). "
    "{\"type\":\"choose\",\"title\":\"\",\"items\":[[\"savol yoki gap\",[\"variant1\",\"variant2\"],0]]} "
    "oxirgi raqam — to'g'ri variant indeksi (0 dan).\n"
    "3) truefalse — Верно/Неверно, Правда/Не правда. "
    "{\"type\":\"truefalse\",\"title\":\"\",\"items\":[[\"gap\",\"1\"]]} "
    "\"1\" = Верно, \"0\" = Неверно.\n"
    "4) match — juftlash (Соедини, ism bilan ma'lumotni ulash, so'z bilan tarjimani ulash). "
    "{\"type\":\"match\",\"title\":\"\",\"items\":[[\"chap\",\"o'ng\"]]}\n"
    "5) sort — ustunlarga ajratish (Распредели по колонкам, Определи род). "
    "{\"type\":\"sort\",\"title\":\"\",\"cols\":[\"он\",\"она\",\"оно\"],\"items\":[[\"so'z\",0]]} "
    "raqam — so'z qaysi ustunga tegishli (0 dan).\n"
    "6) write — yozma javob (Ответь на вопросы, Соедини предложения, Напиши текст, "
    "Найди в тексте и выпиши, Составь предложения, og'zaki topshiriqlar). "
    "{\"type\":\"write\",\"title\":\"\",\"prompts\":[\"savol yoki topshiriq\"],"
    "\"sample\":\"namuna javob (rus tilida)\",\"minSent\":3,\"minChars\":80}\n"
    "QOIDALAR:\n"
    "- section — mashq qaysi bo'limga tegishli: \"grammar\" (grammatika qoidasiga doir), "
    "\"reading\" (o'qish matniga doir), \"audio\" (audio/eshitishga doir), \"vocab\" (lug'atga doir), "
    "\"speaking\" (og'zaki/ovozli topshiriq), \"other\" (aralash yoki yakuniy). "
    "Mashq matniga qarab aniqla: \"Прослушай аудио\" bo'lsa audio, matnga oid bo'lsa reading, "
    "qoida mashqi bo'lsa grammar, og'zaki/голосовое bo'lsa speaking.\n"
    "- title — o'zbekcha qisqa nom (masalan: Bo'sh joyni to'ldir, Verno / Neverno, Juftini top).\n"
    "- desc — o'zbekcha bir qatorlik izoh; kerak bo'lmasa bo'sh qoldir.\n"
    "- Mashq matnlari RUS tilida, PDF dagidek qoladi — tarjima qilma.\n"
    "- Javob PDF da ko'rsatilmagan bo'lsa, rus tili bilimingga tayanib O'ZING to'g'ri javobni yoz.\n"
    "- Barcha rus so'zlariga urg'u qo'y (masalan: чита́ю, вре́мя) — ham gaplarda, ham javoblarda.\n"
    "- Har write mashqiga darajaga mos namuna javob (sample) yoz; PDF da tayyor namuna bo'lsa o'shani ol.\n"
    "- PDF dagi HAMMA mashqni ol, tartibini saqla, bittasini ham tashlab ketma.\n"
    "- Grammatika qoidasi ostidagi kichik mashqlar (1.1, 2.2, 4.3 kabi) ham mashq — ularni ham ol.\n"
    "- Audio yoki matn skriptining o'zi mashq emas; faqat topshiriqlarni ol.\n"
    "- ref — mashq AYNAN qaysi qoida / audio / matnga tegishli ekanini ko'rsatadi (0 dan boshlab). "
    "Masalan 1-grammatika qoidasi ostidagi mashq: section=grammar, ref=0; 2-qoidaniki ref=1. "
    "«Аудио 1» mashqi: section=audio, ref=0; «Аудио 2» niki ref=1. ""«Фонетика» bo'limidagi mashq: section=phonetics (ref yo'q). "
    "1-matn mashqi: section=reading, ref=0. "
    "Agar mashq aniq bir qoida/audio/matnga bog'liq bo'lmasa (umumiy yoki yakuniy), ref ni "
    "umuman yozma.\n"
    "Har mashq obyektida \"section\" maydoni ham bo'lsin.\n"
    "JSON sxemasi: {\"urok_title\":\"urok nomi\",\"tasks\":[ ... ]}"
)

def ai_generate_tasks(pdf_text, level, day):
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    msg = client.messages.create(
        model=AI_MODEL, max_tokens=16000, system=AI_TASKS_SYSTEM,
        messages=[{"role": "user",
                   "content": f"Daraja: {level}, {day}-kun. {DAY_KIND_BRIEF.get(day_kind(day), '')} "
                              f"FAQAT to'g'ri va to'liq JSON qaytar "
                              f"(ortiqcha vergulsiz, ``` belgisisiz, izohsiz). "
                              f"Quyidagi dars matnidan barcha mashqlarni ajrat:\n\n{pdf_text[:60000]}"}]
    )
    text = "".join(getattr(b, "text", "") for b in msg.content).strip()
    raw = _extract_json(text)
    data = _try_json(raw)
    if data is None:
        rep = client.messages.create(
            model=AI_MODEL, max_tokens=16000,
            system="Sen JSON tuzatuvchisan. Faqat to'g'ri, to'liq JSON qaytar. Izoh yoki ``` yozma.",
            messages=[{"role": "user", "content": "Quyidagi JSON buzuq yoki to'liq emas. To'g'rila va FAQAT to'g'ri JSON qaytar:\n\n" + raw}]
        )
        rtext = "".join(getattr(b, "text", "") for b in rep.content).strip()
        data = _try_json(_extract_json(rtext))
    if data is None:
        raise ValueError("AI to'g'ri JSON qaytarmadi. Qayta urinib ko'ring.")
    return _clean_tasks(data)


# ============ MASHQLAR: QAYTA URINISH VA FORMATLASH ============

def polish_tasks(tasks):
    """Mashqlarni bir xil ko'rinishga keltiradi:
    - gapirish mashqlarida ref bo'lmaydi (aks holda ilovada ko'rinmaydi);
    - bitta abzatsga yopishgan uzun topshiriq matni qatorlarga ajratiladi;
    - namuna javoblardagi dialog/ro'yxat qatorlarga ajratiladi."""
    out = []
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        if (t.get("section") or "") == "speaking":
            t.pop("ref", None)
        ps = t.get("prompts")
        if isinstance(ps, list):
            new_ps = []
            for p in ps:
                p = split_numbered(split_replicas(p if isinstance(p, str) else ""))
                if isinstance(p, str) and "\n" not in p and len(p) > 190:
                    # uzun bir abzats: ikki nuqtadan keyin sarlavha + tana qilib ajratamiz
                    m = re.match(r"([^:]{3,60}:)\s*(.+)", p, re.S)
                    if m:
                        p = m.group(1).rstrip(":").upper() + "\n" + m.group(2)
                new_ps.append(p)
            t["prompts"] = new_ps
        if isinstance(t.get("sample"), str):
            t["sample"] = split_numbered(split_replicas(t["sample"]))
        out.append(t)
    return out

def ai_generate_tasks_retry(pdf_text, level, day):
    """Mashqlarni ajratadi. Bo'sh chiqsa — bir marta qayta, qat'iyroq so'rov bilan."""
    try:
        res = ai_generate_tasks(pdf_text, level, day)
    except Exception:
        logger.exception("Mashq ajratish 1-urinish xato")
        res = {}
    if (res or {}).get("tasks"):
        res["tasks"] = polish_tasks(res["tasks"])
        return res
    # 2-urinish: faqat mashqlar bo'limiga diqqat
    try:
        res2 = _ai_json(
            AI_TASKS_SYSTEM + "\nDIQQAT: oldingi urinishda hech qanday mashq topilmadi. "
            "PDF da «УПРАЖНЕНИЕ», «ЗАДАНИЕ», «Упражнение 1», «Задание 2» kabi sarlavhalar bor. "
            "HAR BIRINI alohida mashq qilib ol — bittasini ham tashlab ketma. "
            "Javoblar PDF ning «ОТВЕТЫ» bo'limida bo'lishi mumkin, o'shandan ol.",
            f"Daraja: {level}, {day}-kun. FAQAT to'g'ri JSON qaytar. "
            f"Quyidagi matndan BARCHA mashqlarni ajrat:\n\n{pdf_text[:60000]}")
        res2 = _clean_tasks(res2)
        if (res2 or {}).get("tasks"):
            res2["tasks"] = polish_tasks(res2["tasks"])
            return res2
    except Exception:
        logger.exception("Mashq ajratish 2-urinish xato")
    return res or {"tasks": [], "urok_title": ""}


# ============ AI NATIJASINI TEKSHIRISH VA TUZATISH ============

def _ru(t):
    """Matnda kirill harfi bormi."""
    return any("Ѐ" <= c <= "ӿ" for c in str(t or ""))

LAT2CYR = {"a": "а", "c": "с", "e": "е", "o": "о", "p": "р", "x": "х", "y": "у",
           "l": "л", "i": "и", "k": "к", "m": "м", "t": "т", "n": "п", "b": "ь",
           "A": "А", "B": "В", "C": "С", "E": "Е", "H": "Н", "K": "К", "M": "М",
           "O": "О", "P": "Р", "T": "Т", "X": "Х", "y": "у", "N": "П", "U": "И"}

def fix_mixed(t):
    """Kirill so'z ichiga tushib qolgan lotin harfini tuzatadi (Диlором -> Дилором)."""
    if not t or not isinstance(t, str):
        return t
    out = []
    for w in re.split(r"(\s+)", t):
        if _ru(w) and any(("a" <= c <= "z") or ("A" <= c <= "Z") for c in w):
            w = "".join(LAT2CYR.get(c, c) if (("a" <= c <= "z") or ("A" <= c <= "Z")) else c for c in w)
        out.append(w)
    return "".join(out)

def _deep_fix_mixed(obj):
    if isinstance(obj, str):
        return fix_mixed(obj)
    if isinstance(obj, list):
        return [_deep_fix_mixed(x) for x in obj]
    if isinstance(obj, dict):
        return {k: (v if k in ("uz", "desc", "format") else _deep_fix_mixed(v)) for k, v in obj.items()}
    return obj

# ===== AI SIZ ANIQLANADIGAN BELGILAR (tezlik uchun) =====

_ADJ_END = ("ый", "ий", "ой", "ая", "яя", "ое", "ее", "ые", "ие")
# -ть / -чь bilan tugaydigan, lekin fe'l BO'LMAGAN keng tarqalgan otlar
_NOUN_SOFT = {"мать", "дочь", "ночь", "печь", "речь", "вещь", "мышь", "помощь",
              "любовь", "кровать", "площадь", "лошадь", "медведь", "гость",
              "путь", "тетрадь", "новость", "молодость", "радость", "скорость"}
_VOWELS = "аеиоуыэюя"

def guess_pos(ru):
    """Rus so'zining turkumini oxirgi harflari bo'yicha aniqlaydi."""
    w = (ru or "").strip().lower().replace("ё", "е")
    for sep in ("(", "·", ",", "/"):
        w = w.split(sep)[0]
    w = w.strip(" .!?—-")
    if not w or " " in w.strip():
        w = w.strip().split()[0] if w.strip() else ""
    if not w:
        return ""
    if w in _NOUN_SOFT:
        return "ot"
    if w.endswith(("ться", "тись", "ти")):
        return "fel"
    if w.endswith("ть") and len(w) > 2 and w[-3] in _VOWELS:
        return "fel"
    if w.endswith(("чься", "чь")) and len(w) > 2 and w[-3] in _VOWELS:
        return "fel"
    if w.endswith(_ADJ_END):
        return "sifat"
    return "ot"

def _collapse(t):
    return re.sub(r"\s+", "", t or "")

def _lex_regions(text):
    """PDF matnini Активная / Пассивная лексика qismlariga ajratadi."""
    pas = re.search(r"Пассивн\w*\s*лексик\w*", text or "", re.I)
    if not pas:
        return None, None
    act = re.search(r"Активн\w*\s*лексик\w*", text or "", re.I)
    a_reg = text[act.end():pas.start()] if act else ""
    rest = text[pas.end():]
    m = re.search(r"\n\s*\d+\s*(Основн|Грамматик|Речь)", rest)
    p_reg = rest[:m.start()] if m else rest
    return a_reg, p_reg

def _toks(t):
    """Matnni so'zlarga ajratadi (tinish belgilarisiz)."""
    t = (t or "").lower().replace("ё", "е")
    return [w for w in re.split(r"[^а-яa-z0-9ʼ'\u2019-]+", t) if w]

def _starts_in(region, term):
    """Shu bo'limda term so'zlari bilan BOSHLANADIGAN qator bormi."""
    tt = _toks(term)
    if not tt or len("".join(tt)) < 3:
        return False
    for line in (region or "").split("\n"):
        lt = _toks(line)
        if len(lt) >= len(tt) and lt[:len(tt)] == tt:
            return True
    return False

def enrich_lesson(data, text, day):
    """pos / passive / high maydonlarini AI siz, PDF va qoidalar asosida to'ldiradi.
    AI allaqachon to'g'ri qo'ygan qiymatlarga tegmaydi."""
    if not isinstance(data, dict):
        return data
    a_reg, p_reg = _lex_regions(text or "")

    for v in (data.get("vocab") or []):
        if not isinstance(v, dict):
            continue
        if (v.get("pos") or "") not in ("ot", "sifat", "fel"):
            g = guess_pos(v.get("ru") or v.get("stress") or "")
            if g:
                v["pos"] = g
        if "passive" not in v and p_reg is not None:
            ru = (v.get("ru") or "").split("(")[0].split("·")[0]
            v["passive"] = bool(_starts_in(p_reg, ru) and not _starts_in(a_reg, ru))

    for f in (data.get("formulas") or []):
        if not isinstance(f, dict):
            continue
        if "passive" not in f and p_reg is not None:
            ru = f.get("ru") or ""
            f["passive"] = bool(_starts_in(p_reg, ru) and not _starts_in(a_reg, ru))

    gr = data.get("grammar") or []
    if gr and not any(isinstance(g, dict) and g.get("high") for g in gr):
        hi = re.search(r"Речь\s*на\s*уровень\s*выше", text or "", re.I)
        if hi:
            tail = text[hi.end():]
            n = len(set(re.findall(r"\n\s*4\.5\.(\d)", tail)))
            if not n:
                n = min(3, len(gr) // 2)
            for g in gr:
                if isinstance(g, dict):
                    g.setdefault("high", False)
            for g in gr[len(gr) - n:] if 0 < n < len(gr) else []:
                if isinstance(g, dict):
                    g["high"] = True
    return data

def title_from_pdf(text):
    """PDF dagi «ТЕМА» qatoridan dars nomini oladi."""
    t = text or ""
    m = re.search(r"Т\s*Е\s*М\s*А\s+(.{3,90})", t)
    if not m:
        m = re.search(r"\nТема[:\s]+(.{3,90})", t, re.I)
    if not m:
        return ""
    line = m.group(1).split("\n")[0]
    line = re.sub(r"\s+", " ", line).strip(" .·—-")
    line = re.sub(r"\s+([,.!?])", r"\1", line)
    return line[:90]

def serious_problems(problems):
    """Faqat jiddiy kamchiliklar uchun AI ga tuzatish so'rovi yuboramiz."""
    return [p for p in problems
            if ("bo'sh" in p) or ("olinmagan" in p) or ("tarjima yo'q" in p)]

def check_lesson(data, day):
    """AI to'ldirgan darsni tekshiradi. Muammolar ro'yxatini (o'zbekcha) qaytaradi."""
    p = []
    if not isinstance(data, dict):
        return ["AI javobi noto'g'ri formatda"]
    kind = day_kind(day)
    voc = data.get("vocab") or []
    frm = data.get("formulas") or []
    gr = data.get("grammar") or []
    rt = data.get("reading_texts") or []
    asc = data.get("audio_scripts") or []
    sq = data.get("speaking_questions") or []

    if kind in ("dars", "old"):
        if not voc:
            p.append("vocab bo'sh — lug'at so'zlari olinmagan")
        no_pos = [v for v in voc if (v.get("pos") or "") not in ("ot", "sifat", "fel")]
        if voc and no_pos:
            p.append("%d ta so'zda pos yo'q yoki noto'g'ri (ot/sifat/fel bo'lishi kerak)" % len(no_pos))
        if voc and not any(v.get("passive") for v in voc):
            p.append("hech bir so'zda passive:true yo'q — Пассивная лексика ro'yxati olinmagan bo'lishi mumkin")
        if voc and all(v.get("passive") for v in voc):
            p.append("hamma so'z passive:true — Активная лексика ro'yxati olinmagan")
        if not frm:
            p.append("formulas bo'sh — nutq formulalari olinmagan")
        if not gr:
            p.append("grammar bo'sh — grammatika qoidalari olinmagan")
        if gr and not any(g.get("high") for g in gr):
            p.append("grammar da high:true yo'q — «Речь на уровень выше» mavzulari olinmagan bo'lishi mumkin")
        if frm and not any(f.get("passive") for f in frm):
            p.append("formulas da passive:true yo'q — Пассивная лексика ichidagi «Фразы» olinmagan")
    if kind == "audio":
        if not asc:
            p.append("audio_scripts bo'sh — audio skriptlari olinmagan")
        else:
            slots = [a.get("slot") for a in asc]
            if len(asc) < 2:
                p.append("audio_scripts da faqat %d ta audio bor (odatda 3 ta bo'ladi)" % len(asc))
            if len(set(slots)) != len(slots):
                p.append("audio_scripts da slot raqamlari takrorlanmoqda")
            for a in asc:
                if not (a.get("ru") or "").strip():
                    p.append("%s-audio skripti (ru) bo'sh" % a.get("slot"))
    if kind == "matn" and not rt:
        p.append("reading_texts bo'sh — o'qish matnlari olinmagan")
    if kind in ("dars", "audio", "matn") and not sq:
        p.append("speaking_questions bo'sh — gapirish savollari olinmagan")

    for ph in data.get("phonetics") or []:
        if not (ph.get("pairs") or []):
            p.append("phonetics da juft so'zlar (pairs) bo'sh")
    for m in data.get("mistakes") or []:
        if not (m.get("wrong") or "").strip() or not (m.get("right") or "").strip():
            p.append("mistakes jadvalida bo'sh qator bor")
            break

    # til tekshiruvi
    mixed = []
    for v in voc:
        for k in ("ru", "stress", "ex1ru", "ex2ru"):
            t = v.get(k) or ""
            if _ru(t) and any(("a" <= c <= "z") or ("A" <= c <= "Z") for c in t):
                mixed.append(t)
    if mixed:
        p.append("kirill so'z ichida lotin harfi bor: " + ", ".join(mixed[:3]))
    bad_ru = [v.get("ru") for v in voc if v.get("ru") and not _ru(v["ru"])][:3]
    if bad_ru:
        p.append("ba'zi so'zlar rus tilida emas: " + ", ".join(str(x) for x in bad_ru))
    no_uz = [v for v in voc if not (v.get("uz") or "").strip()]
    if no_uz:
        p.append("%d ta so'zda o'zbekcha tarjima yo'q" % len(no_uz))
    for a in data.get("audio_questions") or []:
        try:
            c = int(a.get("correct"))
            if c < 1 or c > len(a.get("options") or []):
                p.append("audio_questions da correct raqami variantlar sonidan tashqarida")
                break
        except Exception:
            p.append("audio_questions da correct raqam emas")
            break
    for r in data.get("reading_tasks") or []:
        if str(r.get("answer")) not in ("0", "1"):
            p.append("reading_tasks da answer 0 yoki 1 bo'lishi kerak")
            break
    return p

AI_FIX_SYSTEM = (
    "Sen rus tili darsi JSON ini TUZATUVCHISAN. Senga PDF matni, AI to'ldirgan JSON va "
    "topilgan xatolar ro'yxati beriladi. Vazifang: FAQAT sanab o'tilgan xatolarni tuzatish. "
    "To'g'ri qismlarni O'ZGARTIRMA — ular qanday bo'lsa shundayligicha qaytar. "
    "Yo'q maydonlarni PDF dan qaytadan ol: pos (ot/sifat/fel), passive (Пассивная лексика -> true, "
    "Активная лексика -> false), high (Речь на уровень выше -> true), audio_scripts (har audio alohida, slot 1/2/3). "
    "Rus tilidagi matnlarni FAQAT kirill harflarda yoz, lotin harfini aralashtirma. "
    "Har so'zga o'zbekcha tarjima (uz) bo'lishi shart. "
    "QAT'IY faqat to'liq JSON qaytar — izoh, markdown yoki ``` belgisisiz. "
    "Kirish JSON dagi barcha kalitlarni saqlab qol."
)

def ai_fix_lesson(pdf_text, data, problems, level, day):
    """Topilgan xatolarni AI ga ko'rsatib, bitta tuzatish chaqiruvi qiladi."""
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    msg = client.messages.create(
        model=AI_MODEL, max_tokens=12000, system=AI_FIX_SYSTEM,
        messages=[{"role": "user",
                   "content": "Daraja: %s, %s-kun.\n\nTOPILGAN XATOLAR:\n- %s\n\nDARS MATNI (PDF):\n%s\n\nTUZATILISHI KERAK BO'LGAN JSON:\n%s"
                              % (level, day, "\n- ".join(problems), pdf_text[:20000],
                                 json.dumps(data, ensure_ascii=False))}]
    )
    text = "".join(getattr(b, "text", "") for b in msg.content).strip()
    fixed = _try_json(_extract_json(text))
    if not isinstance(fixed, dict):
        raise ValueError("Tuzatuvchi AI to'g'ri JSON qaytarmadi")
    return fixed

ALLOWED_TASK_TYPES = ("fill", "choose", "truefalse", "match", "sort", "write")

def fix_task_sections(tasks, day):
    """Mashq bo'limlarini kun turiga moslaydi.
    - phonetics: Talaffuz kartasi kursdan olib tashlangan -> speaking
    - other (Письмо): faqat audio kunida bo'ladi, qolgan kunlarda -> speaking
    Speaking mashqida ref bo'lsa ilovada ko'rinmaydi, shuning uchun olib tashlanadi."""
    try:
        kind = day_kind(int(day))
    except Exception:
        kind = ""
    out = []
    for t in (tasks or []):
        if not isinstance(t, dict):
            continue
        sec = str(t.get("section", "") or "").strip().lower()
        if sec == "phonetics" or (sec == "other" and kind != "audio"):
            t = dict(t)
            t["section"] = "speaking"
            t.pop("ref", None)
        out.append(t)
    return out


def _clean_tasks(data):
    """AI javobini tekshirib, faqat to'g'ri tuzilgan mashqlarni qoldiradi."""
    out = []
    for t in (data.get("tasks") or []):
        if not isinstance(t, dict):
            continue
        ty = str(t.get("type", "")).strip().lower()
        if ty not in ALLOWED_TASK_TYPES:
            continue
        sec = str(t.get("section", "") or "").strip().lower()
        if sec not in ("grammar", "reading", "audio", "vocab", "speaking", "phonetics", "other"):
            sec = "other"
        ref = t.get("ref", None)
        try:
            ref = int(ref) if ref is not None and str(ref).strip() != "" else None
        except Exception:
            ref = None
        task = {"type": ty, "section": sec,
                "title": str(t.get("title", "") or "").strip(),
                "desc": str(t.get("desc", "") or "").strip()}
        if ref is not None and ref >= 0:
            task["ref"] = ref
        if ty == "write":
            pr = [str(p).strip() for p in (t.get("prompts") or []) if str(p).strip()]
            if not pr:
                continue
            task["prompts"] = pr
            task["sample"] = str(t.get("sample", "") or "").strip()
            try:
                task["minSent"] = max(1, int(t.get("minSent") or len(pr)))
            except Exception:
                task["minSent"] = len(pr)
            try:
                task["minChars"] = max(20, int(t.get("minChars") or 60))
            except Exception:
                task["minChars"] = 60
            out.append(task); continue
        items = t.get("items") or []
        clean = []
        for it in items:
            if ty == "fill":
                if isinstance(it, (list, tuple)) and len(it) >= 2 and str(it[0]).strip() and str(it[1]).strip():
                    q = str(it[0]).strip()
                    if "___" not in q:
                        q = q + " ___"
                    clean.append([q, str(it[1]).strip()])
            elif ty == "choose":
                if (isinstance(it, (list, tuple)) and len(it) >= 3
                        and isinstance(it[1], (list, tuple)) and len(it[1]) >= 2):
                    opts = [str(o).strip() for o in it[1] if str(o).strip()]
                    try:
                        ci = int(it[2])
                    except Exception:
                        ci = 0
                    if 0 <= ci < len(opts) and len(opts) >= 2:
                        clean.append([str(it[0]).strip(), opts, ci])
            elif ty == "truefalse":
                if isinstance(it, (list, tuple)) and len(it) >= 2 and str(it[0]).strip():
                    ans = "1" if str(it[1]).strip() in ("1", "true", "True", "Верно", "да") else "0"
                    clean.append([str(it[0]).strip(), ans])
            elif ty == "match":
                if isinstance(it, (list, tuple)) and len(it) >= 2 and str(it[0]).strip() and str(it[1]).strip():
                    clean.append([str(it[0]).strip(), str(it[1]).strip()])
            elif ty == "sort":
                if isinstance(it, (list, tuple)) and len(it) >= 2 and str(it[0]).strip():
                    try:
                        ci = int(it[1])
                    except Exception:
                        continue
                    clean.append([str(it[0]).strip(), ci])
        if ty == "sort":
            cols = [str(c).strip() for c in (t.get("cols") or []) if str(c).strip()]
            if len(cols) < 2:
                continue
            task["cols"] = cols
            clean = [c for c in clean if 0 <= c[1] < len(cols)]
        if ty == "fill":
            task["hint"] = str(t.get("hint", "") or "").strip()
        if len(clean) < 2:
            continue
        task["items"] = clean
        out.append(task)
    return {"urok_title": str(data.get("urok_title", "") or "").strip(), "tasks": out}

def save_tasks(level, day, tasks, urok_title=""):
    """Faqat tasks/urok_title ustunlarini yozadi — boshqa kontentga tegmaydi.
    Avval UPDATE; qator yo'q bo'lsagina INSERT (eski NOT NULL ustunlar to'ldiriladi)."""
    js = json.dumps(tasks, ensure_ascii=False)
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE content SET tasks=%s::jsonb, urok_title=%s WHERE level=%s AND day=%s",
                (js, urok_title or "", level, int(day)))
    if cur.rowcount == 0:
        cur.execute("""
            INSERT INTO content (level, day, shadowing_ru, shadowing_uz, razgovor_start,
                                 vocab, tasks, urok_title)
            VALUES (%s,%s,'','','','[]'::jsonb,%s::jsonb,%s)
            ON CONFLICT (level, day) DO UPDATE SET
                tasks=EXCLUDED.tasks, urok_title=EXCLUDED.urok_title;
        """, (level, int(day), js, urok_title or ""))
    conn.commit(); cur.close(); conn.close()

def day_kind(day):
    """7 kunlik sikl, har haftada takrorlanadi:
    1/4 dars, 2/5 audio, 3/6 matn, 7 imtihon. 8-kun = yangi haftaning 1-kuni (dars)."""
    try:
        d = int(day)
    except Exception:
        return "old"
    if d < 1:
        return "old"
    p = ((d - 1) % 7) + 1
    if p == 7:
        return "exam"
    if p in (1, 4):
        return "dars"
    if p in (2, 5):
        return "audio"
    return "matn"


DAY_KIND_BRIEF = {
    "dars": ("Bu DARS kuni. Kerak: vocab (aktiv va passiv so'zlar, pos va passive bilan), "
             "formulas (Фразы — aktiv va passiv, passive bilan), grammar (asosiy ПРАВИЛО lar high:false, "
             "«Речь на уровень выше» mavzulari high:true), phonetics (Фонетика bo'limi bo'lsa), "
             "mistakes (Xatolar daftari), can_do (nimani o'rgandingiz), speaking_questions. "
             "Mashqlarda: har ПРАВИЛО va «Речь» mavzusining mashqi shu qoidaga bog'lanadi "
             "(section=grammar, ref=qoidaning tartib raqami-1). "
             "reading_texts, audio_questions ni BO'SH [] qoldir."),
    "audio": ("Bu AUDIROVANIE kuni. Odatda 3 ta audio bo'ladi. Kerak: audio_scripts "
              "(har audio uchun alohida skript, slot=1,2,3) va speaking_questions. "
              "Har audio ostidagi mashqlar section=audio, ref=audio raqami-1 (1-audio uchun ref=0). "
              "vocab, formulas, grammar, reading_texts ni BO'SH [] qoldir."),
    "matn": ("Bu O'QISH kuni. Kerak: reading_texts (matnlar), reading_tasks "
             "va speaking_questions. Shadowing / taqlid OLINMAYDI. "
             "vocab, formulas, grammar, audio_questions ni BO'SH [] qoldir."),
    "exam": "Bu IMTIHON kuni. Kerak: exam_questions. Qolgan bo'limlarni BO'SH [] qoldir.",
}

def get_stored_pdf_text(level, day):
    if not r2_configured():
        return None
    import io
    from pypdf import PdfReader
    key = f"pdfs/{level}/{int(day)}.pdf"
    try:
        obj = get_r2_client().get_object(Bucket=R2_BUCKET, Key=key)
        data = obj["Body"].read()
        reader = PdfReader(io.BytesIO(data))
        txt = "\n".join((p.extract_text() or "") for p in reader.pages)
        return txt if txt.strip() else None
    except Exception:
        return None

def get_section_pdf_texts(level, day, section):
    """Har PDF (slot) matnini alohida qaytaradi: [(slot, text), ...]"""
    if not r2_configured():
        return []
    import io
    from pypdf import PdfReader
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT slot FROM materials WHERE level=%s AND day=%s AND section=%s ORDER BY slot",
                    (level, int(day), section))
        slots = [r[0] for r in cur.fetchall()]
        cur.close(); conn.close()
    except Exception:
        slots = []
    out = []
    for slot in slots:
        key = f"materials/{level}/{day}/{section}_{int(slot)}.pdf"
        try:
            obj = get_r2_client().get_object(Bucket=R2_BUCKET, Key=key)
            reader = PdfReader(io.BytesIO(obj["Body"].read()))
            t = "\n".join((p.extract_text() or "") for p in reader.pages)
            if t.strip():
                out.append((slot, t))
        except Exception:
            pass
    return out

def get_section_pdf_text(level, day, section):
    """Muayyan bo'lim (masalan 'grammar') materiallaridagi barcha PDF matnini oladi."""
    if not r2_configured():
        return None
    import io
    from pypdf import PdfReader
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT slot FROM materials WHERE level=%s AND day=%s AND section=%s ORDER BY slot",
                    (level, int(day), section))
        slots = [r[0] for r in cur.fetchall()]
        cur.close(); conn.close()
    except Exception:
        slots = []
    texts = []
    for slot in slots:
        key = f"materials/{level}/{day}/{section}_{int(slot)}.pdf"
        try:
            obj = get_r2_client().get_object(Bucket=R2_BUCKET, Key=key)
            reader = PdfReader(io.BytesIO(obj["Body"].read()))
            t = "\n".join((p.extract_text() or "") for p in reader.pages)
            if t.strip():
                texts.append(t)
        except Exception:
            pass
    return "\n\n".join(texts) if texts else None

AI_TOPUP_SYSTEM = (
    "O'zbekcha matnlarni FAQAT LOTIN alifbosida yoz (masalan: bo'sh joylar, to'g'ri javobni tanlang) - kirill alifbosida o'zbekcha YOZMA. Rus tilidagi matnlar esa kirill alifbosida qoladi. "
    "Sen rus tili darsligini boyituvchisan. Berilgan PDF matnidan IKKI narsani ALOHIDA ajratib JSON qaytar.\n"
    "1) dialog — PDF dagi «Диалог» jadvali (Реплика/Перевод ustunlari) yoki suhbat qatorlari. "
    "HAR bir replika alohida qator bo'lsin. sp — navbatma-navbat 'A' va 'B' (1-qator A, 2-qator B, 3-qator A...). "
    "ru — replikaning ruscha matni (boshidagi «—» chiziqchasiz), uz — shu qatorning o'zbekcha tarjimasi. "
    "Suhbat/dialog qatorlarini FAQAT shu 'dialog' ro'yxatiga qo'y — formulaga MUTLAQO qo'yma.\n"
    "2) formulas — dars mavzusiga oid tayyor IBORALAR / nutq formulalari, ANIQ 10 ta. "
    "Bular suhbat replikasi EMAS — alohida, qayta ishlatiladigan foydali iboralar. "
    "Har biri: ru (ruscha ibora), uz (o'zbekcha tarjima), ex1ru (qisqa misol gap), ex1uz (misol tarjimasi). "
    "PDF da 10 ta formula bo'lmasa, mavzuga mos iboralar o'ylab topib roppa-rosa 10 taga yetkaz.\n"
    "reading_texts — PDF dagi «Чтение» / «Текст» qismini ol; har biri: level (qisqa sarlavha yoki daraja, mas. 'A1'), ru (ruscha matn PDF dagidek), uz (o'zbekcha tarjima). "
    "reading_tasks — o'sha o'qish matniga oid 4-6 ta Правда/Не правда gapi (rus tilida); har biri: q (gap), answer ('1'=Правда, '0'=Не правда). "
    "grammar — PDF dagi grammatika qoidalari / formulalar / jadvallar. Har biri: title (qoida yoki mavzu nomi), sub (qisqa izoh, o'zbekcha), base (asos shakl, agar bo'lsa), res (natija yoki hosila shakl, agar bo'lsa), example (ruscha misol gap). Jadval bo'lsa HAR bir qatorini alohida konstruksiya qil. Grammatika bo'lmasa bo'sh ro'yxat qaytar.\n"
    "Faqat to'g'ri JSON qaytar (``` yoki izohsiz). Sxema:\n"
    "grammar_topic — bu PDF dagi asosiy grammatika MAVZUSI nomi (qisqa, ruscha yoki o'zbekcha, masalan 'Род' yoki 'Ko'plik shakli').\n"
    "Faqat to'g'ri JSON qaytar (``` yoki izohsiz). Sxema:\n"
    '{"dialog":[{"sp":"A","ru":"","uz":""}],"formulas":[{"ru":"","uz":"","ex1ru":"","ex1uz":""}],'
    '"reading_texts":[{"level":"","ru":"","uz":""}],"reading_tasks":[{"q":"","answer":"1"}],'
    '"grammar_topic":"","grammar":[{"title":"","sub":"","base":"","res":"","example":""}]}'
)
def ai_topup(pdf_text, level, day):
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    msg = client.messages.create(
        model=AI_MODEL, max_tokens=4000, system=AI_TOPUP_SYSTEM,
        messages=[{"role": "user",
                   "content": f"Daraja: {level}, {day}-kun. Shu matndan 10 ta formula va dialog tayyorla. FAQAT JSON:\n\n{pdf_text[:40000]}"}]
    )
    text = "".join(getattr(b, "text", "") for b in msg.content).strip()
    data = _try_json(_extract_json(text))
    if data is None:
        raise ValueError("AI to'g'ri JSON qaytarmadi.")
    return data

# --- DATABASE (connection pool) ---
_db_pool = None

AI_SHADOWING_SYSTEM = (
    "O'zbekcha matnlarni FAQAT LOTIN alifbosida yoz (masalan: bo'sh joylar, to'g'ri javobni tanlang) - kirill alifbosida o'zbekcha YOZMA. Rus tilidagi matnlar esa kirill alifbosida qoladi. "
    "Sen tajribali rus tili o'qituvchisisan. Foydalanuvchi PDF matni, DARAJA va KUN raqamini beradi.\n"
    "PDF ichida turli DARAJA va KUNLAR aralash bo'lishi mumkin (masalan 'A1 1-kun', 'A1 23-kun', 'B1 5-kun', 'A1 · День 23'). "
    "Berilgan DARAJA va KUN ikkalasiga MOS bo'lgan bo'limni PDF ichidan aniq top (masalan DARAJA=A1, KUN=23 bo'lsa — 'A1 23-kun' qismini). "
    "Boshqa daraja yoki boshqa kun matnini OLMA. Shu bo'lim uchun shadowing matnini tayyorla.\n"
    "DARAJA QOIDASI (juda muhim, e'tibor ber):\n"
    "- A1: 4-5 ta qisqa, oddiy gap. Lekin BOLALARCHA emas — tabiiy, kundalik hayotdan.\n"
    "- B1: 6-8 ta gap. Tabiiy, real hayotiy, biroz murakkabroq (bog'lovchilar, o'tgan zamon, sabab-natija).\n"
    "Matn ravon va ovoz chiqarib takrorlashga (shadowing) qulay bo'lsin. Juda sodda bo'lib qolmasin.\n"
    "shadowing_ru — ruscha matn (agar PDF'da urg'u belgilari bo'lsa, saqla).\n"
    "shadowing_uz — o'zbekcha tabiiy tarjima.\n"
    "Agar PDF'da o'sha kun uchun aniq matn bo'lmasa, o'sha kun/hafta mavzusiga mos darajali matn yarat.\n"
    "Faqat toza JSON qaytar (izohsiz, ``` siz): {\"shadowing_ru\":\"\",\"shadowing_uz\":\"\"}"
)

def ai_shadowing(pdf_text, level, day):
    import anthropic, json as _j
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    msg = client.messages.create(
        model=AI_MODEL, max_tokens=2000, system=AI_SHADOWING_SYSTEM,
        messages=[{"role": "user", "content": f"DARAJA: {level}\nKUN: {day}\n\nPDF matni:\n{pdf_text[:14000]}"}]
    )
    txt = "".join(getattr(b, "text", "") for b in msg.content).strip()
    if txt.startswith("```"):
        txt = txt.strip("`")
        if txt.lower().startswith("json"):
            txt = txt[4:]
        txt = txt.strip()
    return _j.loads(txt)
def _get_pool():
    global _db_pool
    if _db_pool is None:
        from psycopg2.pool import ThreadedConnectionPool
        _db_pool = ThreadedConnectionPool(1, 15, DATABASE_URL, sslmode="require")
    return _db_pool

class _PooledConn:
    """get_conn()/conn.close() eski kod o'zgarmasin uchun:
    close() ulanishni YOPMAYDI, balki pulga QAYTARADI."""
    def __init__(self, pool, conn):
        self._pool = pool
        self._conn = conn
        self._returned = False
    def cursor(self, *a, **k):
        return self._conn.cursor(*a, **k)
    def commit(self):
        return self._conn.commit()
    def rollback(self):
        return self._conn.rollback()
    def close(self):
        if self._returned:
            return
        self._returned = True
        try:
            self._conn.rollback()
        except Exception:
            pass
        try:
            self._pool.putconn(self._conn)
        except Exception:
            try:
                self._conn.close()
            except Exception:
                pass
    def __getattr__(self, name):
        return getattr(self._conn, name)

def get_conn():
    pool = _get_pool()
    return _PooledConn(pool, pool.getconn())

def init_db():
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id BIGINT PRIMARY KEY,
            first_name TEXT, username TEXT,
            level TEXT DEFAULT NULL, current_day INTEGER DEFAULT 1,
            joined_at TIMESTAMP DEFAULT NOW(), last_active TIMESTAMP DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS content (
            id SERIAL PRIMARY KEY,
            level TEXT NOT NULL, day INTEGER NOT NULL,
            shadowing_ru TEXT NOT NULL DEFAULT '', shadowing_uz TEXT NOT NULL DEFAULT '',
            vocab JSONB NOT NULL DEFAULT '[]', razgovor_start TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMP DEFAULT NOW(), UNIQUE(level, day)
        );
        CREATE TABLE IF NOT EXISTS task_answers (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL, level TEXT NOT NULL, day INTEGER NOT NULL,
            idx INTEGER NOT NULL, task_title TEXT DEFAULT '',
            answer TEXT NOT NULL, ai_json JSONB, teacher_note TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS task_answers_ld ON task_answers(level, day, created_at DESC);
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS audios (
            level TEXT NOT NULL, day INTEGER NOT NULL, slot TEXT NOT NULL,
            url TEXT NOT NULL, updated_at TIMESTAMP DEFAULT NOW(),
            PRIMARY KEY (level, day, slot)
        );
        CREATE TABLE IF NOT EXISTS admins (
            username TEXT PRIMARY KEY,
            pwd_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'teacher',
            created_at TIMESTAMP DEFAULT NOW()
        );
        ALTER TABLE users ADD COLUMN IF NOT EXISTS trial_start TIMESTAMP;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS allowed_sections TEXT DEFAULT '';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS sub_until TIMESTAMP;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS permanent BOOLEAN DEFAULT FALSE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS blocked BOOLEAN DEFAULT FALSE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS bot_blocked BOOLEAN DEFAULT FALSE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS user_label TEXT;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS curator_name TEXT DEFAULT '';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS lesson_days TEXT DEFAULT '';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS lesson_time TEXT DEFAULT '';
        ALTER TABLE video_lessons ADD COLUMN IF NOT EXISTS task_pdf_name TEXT;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS streak INTEGER DEFAULT 0;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS last_seen DATE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS teacher_username TEXT DEFAULT '';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS jur_hide BOOLEAN DEFAULT FALSE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS name_locked BOOLEAN DEFAULT FALSE;
        ALTER TABLE admins ADD COLUMN IF NOT EXISTS full_name TEXT DEFAULT '';
        ALTER TABLE admins ADD COLUMN IF NOT EXISTS phone TEXT DEFAULT '';
        ALTER TABLE admins ADD COLUMN IF NOT EXISTS tg TEXT DEFAULT '';
        ALTER TABLE admins ADD COLUMN IF NOT EXISTS note TEXT DEFAULT '';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS student_status TEXT DEFAULT 'active';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS course_start DATE;
        CREATE TABLE IF NOT EXISTS groups (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            level TEXT DEFAULT 'A1',
            curator TEXT DEFAULT '',
            paket INTEGER DEFAULT 12,
            max_students INTEGER DEFAULT 8,
            start_date DATE,
            status TEXT DEFAULT 'active',
            created_at TIMESTAMP DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS group_schedule (
            id SERIAL PRIMARY KEY,
            group_id INTEGER NOT NULL,
            dow INTEGER NOT NULL,
            time_str TEXT DEFAULT '',
            duration INTEGER DEFAULT 60
        );
        CREATE TABLE IF NOT EXISTS group_members (
            group_id INTEGER NOT NULL,
            user_id BIGINT NOT NULL,
            joined_at DATE DEFAULT CURRENT_DATE,
            left_at DATE,
            PRIMARY KEY (group_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS payments (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            month_no INTEGER DEFAULT 1,
            period TEXT DEFAULT '',
            due_date DATE,
            paid_date DATE,
            status TEXT DEFAULT 'pending',
            amount TEXT DEFAULT '',
            note TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS status_history (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            kind TEXT, old_val TEXT, new_val TEXT,
            reason TEXT DEFAULT '', by_user TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT NOW()
        );
        ALTER TABLE lessons ADD COLUMN IF NOT EXISTS group_id INTEGER;
        CREATE INDEX IF NOT EXISTS idx_lessons_group ON lessons(group_id);
        CREATE INDEX IF NOT EXISTS idx_lessons_date ON lessons(lesson_date);
        CREATE INDEX IF NOT EXISTS idx_gm_user ON group_members(user_id);
        CREATE TABLE IF NOT EXISTS lesson_files (
            level TEXT NOT NULL, day INTEGER NOT NULL,
            filename TEXT, url TEXT, uploaded_at TIMESTAMP DEFAULT NOW(),
            PRIMARY KEY (level, day)
        );
        CREATE TABLE IF NOT EXISTS materials (
            level TEXT NOT NULL, day INTEGER NOT NULL, section TEXT NOT NULL,
            filename TEXT, url TEXT, uploaded_at TIMESTAMP DEFAULT NOW(),
            PRIMARY KEY (level, day, section)
        );
        CREATE TABLE IF NOT EXISTS user_activity (
            user_id BIGINT NOT NULL, d DATE NOT NULL,
            PRIMARY KEY (user_id, d)
        );
        CREATE TABLE IF NOT EXISTS user_completions (
            user_id BIGINT NOT NULL, level TEXT NOT NULL, day INTEGER NOT NULL,
            done_at TIMESTAMP DEFAULT NOW(),
            PRIMARY KEY (user_id, level, day)
        );
        CREATE TABLE IF NOT EXISTS messages (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            direction TEXT NOT NULL,
            text TEXT,
            created_at TIMESTAMP DEFAULT NOW(),
            is_read BOOLEAN DEFAULT FALSE
        );
        CREATE TABLE IF NOT EXISTS exercise_completions (
            user_id BIGINT NOT NULL, level TEXT NOT NULL, day INTEGER NOT NULL,
            exercise TEXT NOT NULL, done_at TIMESTAMP DEFAULT NOW(),
            PRIMARY KEY (user_id, level, day, exercise)
        );
        CREATE TABLE IF NOT EXISTS lessons (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            lesson_date DATE,
            status TEXT DEFAULT 'done',
            topic TEXT DEFAULT '',
            note TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS video_lessons (
            id SERIAL PRIMARY KEY,
            section TEXT NOT NULL,
            title TEXT, descr TEXT,
            youtube_url TEXT, task_pdf_url TEXT, task_text TEXT,
            sort_order INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS scheduled_messages (
            id SERIAL PRIMARY KEY,
            text TEXT, btns TEXT,
            send_at TIMESTAMP, sent BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT NOW()
        );
    """)
    # Yangi kontent ustunlari (mavjud bazaga ham xavfsiz qo'shiladi)
    for col in ["title TEXT DEFAULT ''", "formulas JSONB DEFAULT '[]'",
                "grammar JSONB DEFAULT '[]'", "reading_texts JSONB DEFAULT '[]'",
                "audio_questions JSONB DEFAULT '[]'", "speaking_questions JSONB DEFAULT '[]'",
                "enabled_tasks JSONB", "grammar_video TEXT DEFAULT ''",
                "writing_task TEXT DEFAULT ''", "writing_sample TEXT DEFAULT ''",
                "taqlid_video TEXT DEFAULT ''", "taqlid_type TEXT DEFAULT ''",
                "writing_tasks JSONB DEFAULT '[]'", "reading_tasks JSONB DEFAULT '[]'",
                "dialog JSONB DEFAULT '[]'", "exam_questions JSONB DEFAULT '[]'",
                "tasks JSONB DEFAULT '[]'", "urok_title TEXT DEFAULT ''",
                "audio_scripts JSONB DEFAULT '[]'",
                "phonetics JSONB DEFAULT '[]'", "mistakes JSONB DEFAULT '[]'",
                "can_do JSONB DEFAULT '[]'"]:
        cur.execute(f"ALTER TABLE content ADD COLUMN IF NOT EXISTS {col};")
    try:
        cur.execute("ALTER TABLE materials ADD COLUMN IF NOT EXISTS slot INTEGER DEFAULT 1;")
        cur.execute("ALTER TABLE materials DROP CONSTRAINT IF EXISTS materials_pkey;")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS materials_uniq ON materials(level, day, section, slot);")
    except Exception as _e:
        print("materials migration:", _e)
    cur.execute("INSERT INTO settings (key, value) VALUES ('reminder_hour','9') ON CONFLICT (key) DO NOTHING;")
    cur.execute("INSERT INTO settings (key, value) VALUES ('reminder_text',%s) ON CONFLICT (key) DO NOTHING;",
                (DEFAULT_REMINDER_TEXT,))
    cur.execute("""
        INSERT INTO content (level, day, title, shadowing_ru, shadowing_uz, vocab, razgovor_start)
        VALUES ('A1', 1, 'Tanishuv',
            '— Как дела? — Нормально, спасибо!', '— Ishlar qanday? — Yaxshi, rahmat!',
            '[{"ru":"привет","uz":"salom","ex":"Привет, как дела?"},{"ru":"спасибо","uz":"rahmat","ex":"Спасибо большое!"}]',
            'Привет! Как тебя зовут?')
        ON CONFLICT DO NOTHING;
    """)
    cur.execute("SELECT COUNT(*) FROM video_lessons")
    if cur.fetchone()[0] == 0:
        seed = [
            ("talaffuz", "1-dars — Unlilar", "а, е, ё, и, о, у, ы, э, ю, я"),
            ("talaffuz", "2-dars — Undoshlar", "Qiyin undoshlar: ж, ш, щ, ч, ц"),
            ("talaffuz", "3-dars — Urg'u", "So'zlarda urg'u qoidalari"),
            ("talaffuz", "4-dars — Intonatsiya", "Gap intonatsiyasi"),
            ("fundament", "Rod (jinsi)", "Erkak, ayol va o'rta jins"),
            ("fundament", "Zamonlar", "O'tgan, hozirgi, kelasi zamon"),
            ("fundament", "Padejlar", "6 ta padej — asosiy tushuncha"),
            ("fundament", "Kelishiklar", "So'z o'zgarishi qoidalari"),
            ("fundament", "Fe'l tuslanishi", "1-chi va 2-chi tuslash"),
            ("fundament", "Olmoshlar", "Men, sen, u, biz, siz, ular"),
            ("fundament", "Sifat moslashuvi", "Sifatning jins va kelishikka moslashuvi"),
        ]
        for i, (sec, t, d) in enumerate(seed):
            cur.execute("INSERT INTO video_lessons (section, title, descr, sort_order) VALUES (%s,%s,%s,%s)",
                        (sec, t, d, i))
    conn.commit(); cur.close(); conn.close()
    logger.info("Database tayyor")

def save_user(user_id, first_name, username):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""INSERT INTO users (user_id, first_name, username) VALUES (%s,%s,%s)
        ON CONFLICT (user_id) DO UPDATE SET last_active=NOW(),
            first_name=CASE WHEN COALESCE(users.name_locked, FALSE)
                            THEN users.first_name ELSE EXCLUDED.first_name END;""",
        (user_id, first_name, username))
    conn.commit(); cur.close(); conn.close()

def set_user_level(user_id, level):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE users SET level=%s WHERE user_id=%s", (level, user_id))
    conn.commit(); cur.close(); conn.close()

def get_all_users():
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT *, (SELECT MAX(day) FROM user_completions uc WHERE uc.user_id=users.user_id) AS app_day FROM users ORDER BY joined_at DESC")
    rows = cur.fetchall(); cur.close(); conn.close(); return rows

def get_broadcast_users(audience=None):
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    q = "SELECT * FROM users WHERE COALESCE(bot_blocked, FALSE)=FALSE"
    if audience == "a1":
        q += " AND allowed_sections LIKE '%a1%'"
    elif audience == "b1":
        q += " AND allowed_sections LIKE '%b1%'"
    q += " ORDER BY joined_at DESC"
    cur.execute(q)
    rows = cur.fetchall(); cur.close(); conn.close(); return rows

def mark_bot_blocked(uid):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE users SET bot_blocked=TRUE WHERE user_id=%s", (uid,))
    conn.commit(); cur.close(); conn.close()

def get_stats():
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT COUNT(*) as total FROM users"); total = cur.fetchone()["total"]
    cur.execute("SELECT COUNT(*) as active FROM users WHERE last_active > NOW() - INTERVAL '1 day'")
    active = cur.fetchone()["active"]
    cur.close(); conn.close()
    return {"total": total, "active_today": active}

SECTIONS = ["talaffuz", "fundament", "a1", "b1"]

# Taqlid videolari — alohida bo'lim (A1 va B1). Dostupi faol bo'lgan hammaga ochiq,
# shuning uchun users.allowed_sections ga yozilmaydi, runtime'da qo'shiladi.
TAQLID_SECTIONS = ["taqlid_a1", "taqlid_b1"]


def with_taqlid(secs):
    out = list(secs)
    for s in TAQLID_SECTIONS:
        if s not in out:
            out.append(s)
    return out

def trial_days():
    try:
        return int(get_setting("trial_days") or 3)
    except Exception:
        return 3

def get_user(uid):
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM users WHERE user_id=%s", (uid,))
    row = cur.fetchone(); cur.close(); conn.close(); return row

def ensure_user_trial(uid, first_name, username):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM users WHERE user_id=%s", (uid,))
    created = cur.fetchone() is None
    cur.execute("""INSERT INTO users (user_id, first_name, username)
        VALUES (%s,%s,%s)
        ON CONFLICT (user_id) DO UPDATE SET last_active=NOW(),
            first_name=CASE WHEN COALESCE(users.name_locked, FALSE)
                            THEN users.first_name
                            ELSE COALESCE(EXCLUDED.first_name, users.first_name) END,
            username=COALESCE(EXCLUDED.username, users.username)""",
        (uid, first_name, username))
    conn.commit(); cur.close(); conn.close()
    return created

def bump_streak(uid):
    today = datetime.now(pytz.timezone("Asia/Tashkent")).date()
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT streak, last_seen FROM users WHERE user_id=%s", (uid,))
    row = cur.fetchone()
    streak = (row[0] or 0) if row else 0
    last = row[1] if row else None
    if last == today:
        pass
    elif last == today - timedelta(days=1):
        streak += 1
    else:
        streak = 1
    cur.execute("UPDATE users SET streak=%s, last_seen=%s WHERE user_id=%s", (streak, today, uid))
    cur.execute("INSERT INTO user_activity (user_id, d) VALUES (%s,%s) ON CONFLICT DO NOTHING", (uid, today))
    conn.commit(); cur.close(); conn.close()
    return streak

def mark_day_complete(uid, level, day):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("INSERT INTO user_completions (user_id, level, day) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                (uid, level, int(day)))
    conn.commit(); cur.close(); conn.close()

def get_completed_days(uid, level):
    lv = "B1" if str(level).upper().startswith("B") else "A1"
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT day FROM user_completions WHERE user_id=%s AND level=%s ORDER BY day", (uid, lv))
    days = [int(r[0]) for r in cur.fetchall()]
    cur.close(); conn.close()
    return days

def get_profile_stats(uid):
    tz = pytz.timezone("Asia/Tashkent")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM user_completions WHERE user_id=%s", (uid,))
    completed_days = cur.fetchone()[0] or 0
    cur.execute("""SELECT COALESCE(SUM(COALESCE(jsonb_array_length(c.vocab),0)),0)
        FROM user_completions uc JOIN content c ON c.level=uc.level AND c.day=uc.day
        WHERE uc.user_id=%s""", (uid,))
    learned_words = int(cur.fetchone()[0] or 0)
    cur.execute("SELECT joined_at FROM users WHERE user_id=%s", (uid,))
    r = cur.fetchone()
    total_days = 1
    if r and r[0]:
        try:
            total_days = (datetime.now(tz).date() - r[0].date()).days + 1
        except Exception:
            total_days = 1
    cur.execute("SELECT d FROM user_activity WHERE user_id=%s ORDER BY d", (uid,))
    active_dates = [str(x[0]) for x in cur.fetchall()]
    cur.execute("SELECT level, COUNT(*) FROM user_completions WHERE user_id=%s GROUP BY level", (uid,))
    per = {row[0]: row[1] for row in cur.fetchall()}
    cur.execute("SELECT curator_name, lesson_days, lesson_time FROM users WHERE user_id=%s", (uid,))
    _sch = cur.fetchone()
    cur.close(); conn.close()
    return {"completed_days": completed_days, "learned_words": learned_words,
            "total_days": max(total_days, 1), "active_dates": active_dates,
            "completed_a1": per.get("A1", 0), "completed_b1": per.get("B1", 0),
            "curator_name": (_sch[0] if _sch else "") or "",
            "lesson_days": (_sch[1] if _sch else "") or "",
            "lesson_time": (_sch[2] if _sch else "") or ""}

_BOT_USERNAME = None
def get_bot_username():
    global _BOT_USERNAME
    if _BOT_USERNAME is None:
        try:
            import urllib.request, json as _j
            with urllib.request.urlopen("https://api.telegram.org/bot" + BOT_TOKEN + "/getMe", timeout=5) as resp:
                _BOT_USERNAME = _j.load(resp)["result"]["username"]
        except Exception:
            _BOT_USERNAME = ""
    return _BOT_USERNAME

def store_message(uid, direction, text):
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("INSERT INTO messages (user_id, direction, text, is_read) VALUES (%s,%s,%s,%s)",
                    (uid, direction, text, direction == "out"))
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print("store_message:", e)

async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        if update.message and update.message.text and update.effective_user:
            store_message(update.effective_user.id, "in", update.message.text)
    except Exception as e:
        print("on_message:", e)

def send_welcome(uid, first_name):
    try:
        import urllib.request, urllib.parse, json as _j
        ui = get_ui()
        tpl = ui.get("bot_welcome") or DEFAULT_UI["bot_welcome"]
        adm = (ui.get("link_admin") or "zamira_russian").lstrip("@").strip()
        text = tpl.replace("{ism}", first_name or "").replace("{id}", str(uid))
        kb = {"inline_keyboard": [[{"text": "\u270D\uFE0F Adminga yozish", "url": "https://t.me/" + adm}]]}
        data = urllib.parse.urlencode({"chat_id": uid, "text": text, "parse_mode": "Markdown",
                                       "reply_markup": _j.dumps(kb)}).encode()
        urllib.request.urlopen("https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage", data=data, timeout=5)
    except Exception as e:
        print("send_welcome error:", e)

def get_available_days(level):
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT day, title FROM content WHERE level=%s AND (
        COALESCE(jsonb_array_length(vocab),0)>0 OR
        COALESCE(jsonb_array_length(grammar),0)>0 OR
        COALESCE(jsonb_array_length(reading_texts),0)>0 OR
        COALESCE(jsonb_array_length(formulas),0)>0 OR
        COALESCE(jsonb_array_length(speaking_questions),0)>0 OR
        COALESCE(jsonb_array_length(audio_questions),0)>0 OR
        COALESCE(title,'')<>'' OR COALESCE(shadowing_ru,'')<>''
    ) ORDER BY day""", (level,))
    days = {r["day"]: (r["title"] or "") for r in cur.fetchall()}
    cur.execute("SELECT DISTINCT day FROM audios WHERE level=%s", (level,))
    for r in cur.fetchall():
        days.setdefault(r["day"], "")
    for ed in range(7, 105, 7):
        wk_start = ed - 6
        if any((wk_start + i) in days for i in range(6)):
            days.setdefault(ed, "Imtihon")
    cur.close(); conn.close()
    return [{"day": d, "title": days[d]} for d in sorted(days)]

def drip_enabled():
    return (get_setting("drip_enabled") or "1") != "0"


def drip_mode():
    """week -> har hafta 7 kun; day -> har kuni 1 kun."""
    return (get_setting("drip_mode") or "week").strip() or "week"


def drip_max_day(row):
    """Foydalanuvchiga nechanchi kungacha ochilgan.
    None -> cheklov yo'q (eski foydalanuvchilar, course_start bo'sh bo'lsa)."""
    if not drip_enabled() or not row:
        return None
    cs = row.get("course_start")
    if not cs:
        return None
    try:
        if hasattr(cs, "date"):
            cs = cs.date()
        bugun = datetime.now(TASHKENT_TZ).date()
        otgan = (bugun - cs).days
        if otgan < 0:
            otgan = 0
        if drip_mode() == "day":
            return otgan + 1
        # Hafta rejimi: har hafta yangi 7 kun ochiladi, lekin eng kamida 2 hafta
        # (1-14 kun) ochiq turadi — yangi qo'shilgan o'quvchi birinchi haftada
        # qamalib qolmasin. Sozlamadan o'zgartirsa bo'ladi: drip_min_hafta.
        try:
            min_hafta = max(1, int(get_setting("drip_min_hafta") or 2))
        except Exception:
            min_hafta = 2
        return max(min_hafta * 7, (otgan // 7 + 1) * 7)
    except Exception:
        return None


def compute_access(row):
    if get_setting("access_enabled") == "0":
        return {"sections": with_taqlid(SECTIONS), "status": "open", "days_left": None}
    now = datetime.utcnow()
    if not row:
        return {"sections": [], "status": "expired", "days_left": 0}
    if row.get("blocked"):
        return {"sections": [], "status": "blocked", "days_left": 0}
    ts = row.get("trial_start")
    if ts:
        end = ts + timedelta(days=trial_days())
        if now < end:
            return {"sections": with_taqlid(SECTIONS), "status": "trial",
                    "days_left": (end - now).days + 1}
    permanent = bool(row.get("permanent"))
    su = row.get("sub_until")
    sub_active = permanent or (su and now < su)
    allowed = [s for s in (row.get("allowed_sections") or "").split(",") if s]
    if sub_active and allowed:
        return {"sections": with_taqlid(allowed),
                "status": "permanent" if permanent else "paid",
                "days_left": None if permanent else ((su - now).days + 1)}
    return {"sections": [], "status": "expired", "days_left": 0}

def verify_init_data(init_data):
    if not init_data:
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    except Exception:
        return None
    recv = parsed.pop("hash", None)
    if not recv:
        return None
    dcs = "\n".join("%s=%s" % (k, parsed[k]) for k in sorted(parsed))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, recv):
        return None
    user = {}
    if parsed.get("user"):
        try:
            user = json.loads(parsed["user"])
        except Exception:
            user = {}
    return user

def set_user_access(uid, sections, mode, until):
    secs = ",".join(s for s in sections if s in SECTIONS)
    conn = get_conn(); cur = conn.cursor()
    if mode != "none":
        # Kunlar birinchi kundan boshlab ochilsin: dostup berilgan sana belgilanadi.
        cur.execute("UPDATE users SET course_start=COALESCE(course_start, CURRENT_DATE) WHERE user_id=%s", (uid,))
    if mode == "permanent":
        cur.execute("UPDATE users SET allowed_sections=%s, permanent=TRUE, sub_until=NULL, trial_start=NULL, blocked=FALSE WHERE user_id=%s", (secs, uid))
    elif mode == "dated":
        cur.execute("UPDATE users SET allowed_sections=%s, permanent=FALSE, sub_until=%s, trial_start=NULL, blocked=FALSE WHERE user_id=%s", (secs, until, uid))
    elif mode == "none":
        cur.execute("UPDATE users SET allowed_sections='', permanent=FALSE, sub_until=NULL, trial_start=NULL, blocked=FALSE WHERE user_id=%s", (uid,))
    else:
        cur.execute("UPDATE users SET allowed_sections=%s, permanent=FALSE, sub_until=NULL, trial_start=NOW(), blocked=FALSE WHERE user_id=%s", (secs, uid))
    conn.commit(); cur.close(); conn.close()

def set_user_blocked(uid, blocked):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE users SET blocked=%s WHERE user_id=%s", (bool(blocked), uid))
    conn.commit(); cur.close(); conn.close()

def extend_trial(uid, days):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE users SET trial_start = NOW() - (%s || ' days')::interval, blocked=FALSE WHERE user_id=%s",
                (str(trial_days() - int(days)), uid))
    conn.commit(); cur.close(); conn.close()

def get_content(level, day):
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM content WHERE level=%s AND day=%s", (level, int(day)))
    row = cur.fetchone(); cur.close(); conn.close(); return row

def get_all_content():
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT level, day, title FROM content ORDER BY level, day")
    rows = cur.fetchall(); cur.close(); conn.close()
    have = {(r["level"], r["day"]) for r in rows}
    for lvl in ("A1", "B1"):
        wk_days = {r["day"] for r in rows if r["level"] == lvl}
        for ed in range(7, 105, 7):
            if (lvl, ed) not in have and any((ed - 6 + i) in wk_days for i in range(6)):
                rows.append({"level": lvl, "day": ed, "title": "🎓 Imtihon kuni"})
    rows.sort(key=lambda r: (r["level"], r["day"]))
    return rows

def get_lessons_status():
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT level, day, title,
        COALESCE(jsonb_array_length(vocab),0) as nvocab,
        COALESCE(jsonb_array_length(grammar),0) as ngrammar
        FROM content ORDER BY level, day""")
    rows = cur.fetchall()
    cur.execute("SELECT DISTINCT level, day FROM audios")
    auds = set((r["level"], r["day"]) for r in cur.fetchall())
    cur.close(); conn.close()
    for r in rows:
        r["has_audio"] = (r["level"], r["day"]) in auds
    have = {(r["level"], r["day"]) for r in rows}
    for lvl in ("A1", "B1"):
        wk_days = {r["day"] for r in rows if r["level"] == lvl}
        for ed in range(7, 105, 7):
            if (lvl, ed) not in have and any((ed - 6 + i) in wk_days for i in range(6)):
                rows.append({"level": lvl, "day": ed, "title": "🎓 Imtihon kuni",
                             "nvocab": 0, "ngrammar": 0, "has_audio": False})
    rows.sort(key=lambda r: (r["level"], r["day"]))
    return rows

def save_content_full(level, day, d):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO content (level, day, title, shadowing_ru, shadowing_uz, razgovor_start,
            vocab, formulas, grammar, reading_texts, audio_questions, speaking_questions, enabled_tasks,
            grammar_video, writing_task, writing_sample, taqlid_video, taqlid_type, writing_tasks, reading_tasks, dialog, exam_questions, audio_scripts, phonetics, mistakes, can_do)
        VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb)
        ON CONFLICT (level, day) DO UPDATE SET
            title=EXCLUDED.title, shadowing_ru=EXCLUDED.shadowing_ru, shadowing_uz=EXCLUDED.shadowing_uz,
            razgovor_start=EXCLUDED.razgovor_start, vocab=EXCLUDED.vocab, formulas=EXCLUDED.formulas,
            grammar=EXCLUDED.grammar, reading_texts=EXCLUDED.reading_texts,
            audio_questions=EXCLUDED.audio_questions, speaking_questions=EXCLUDED.speaking_questions,
            enabled_tasks=EXCLUDED.enabled_tasks, grammar_video=EXCLUDED.grammar_video,
            writing_task=EXCLUDED.writing_task, writing_sample=EXCLUDED.writing_sample,
            taqlid_video=EXCLUDED.taqlid_video, taqlid_type=EXCLUDED.taqlid_type,
            writing_tasks=EXCLUDED.writing_tasks, reading_tasks=EXCLUDED.reading_tasks, dialog=EXCLUDED.dialog, exam_questions=EXCLUDED.exam_questions, audio_scripts=EXCLUDED.audio_scripts,
            phonetics=EXCLUDED.phonetics, mistakes=EXCLUDED.mistakes, can_do=EXCLUDED.can_do;
    """, (level, int(day), d.get("title", ""), d.get("shadowing_ru", ""), d.get("shadowing_uz", ""),
          d.get("razgovor_start", ""),
          json.dumps(d.get("vocab", []), ensure_ascii=False),
          json.dumps(d.get("formulas", []), ensure_ascii=False),
          json.dumps(d.get("grammar", []), ensure_ascii=False),
          json.dumps(d.get("reading_texts", []), ensure_ascii=False),
          json.dumps(d.get("audio_questions", []), ensure_ascii=False),
          json.dumps(d.get("speaking_questions", []), ensure_ascii=False),
          json.dumps(d.get("enabled_tasks"), ensure_ascii=False),
          d.get("grammar_video", "") or "", d.get("writing_task", "") or "", d.get("writing_sample", "") or "",
          d.get("taqlid_video", "") or "", d.get("taqlid_type", "") or "",
          json.dumps(d.get("writing_tasks", []), ensure_ascii=False),
          json.dumps(d.get("reading_tasks", []), ensure_ascii=False),
          json.dumps(d.get("dialog", []), ensure_ascii=False),
          json.dumps(d.get("exam_questions", []), ensure_ascii=False),
          json.dumps(d.get("audio_scripts", []), ensure_ascii=False),
          json.dumps(d.get("phonetics", []), ensure_ascii=False),
          json.dumps(d.get("mistakes", []), ensure_ascii=False),
          json.dumps(d.get("can_do", []), ensure_ascii=False)))
    conn.commit(); cur.close(); conn.close()

def delete_content(level, day):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM content WHERE level=%s AND day=%s", (level, int(day)))
    cur.execute("DELETE FROM audios WHERE level=%s AND day=%s", (level, int(day)))
    conn.commit(); cur.close(); conn.close()

def get_setting(key):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT value FROM settings WHERE key=%s", (key,))
    row = cur.fetchone(); cur.close(); conn.close()
    return row[0] if row else None

def set_setting(key, value):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""INSERT INTO settings (key, value) VALUES (%s,%s)
        ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value""", (key, value))
    conn.commit(); cur.close(); conn.close()

def get_admins():
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT username, role, created_at FROM admins ORDER BY created_at")
    rows = cur.fetchall(); cur.close(); conn.close(); return rows

def add_admin_db(username, password, role):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""INSERT INTO admins (username, pwd_hash, role) VALUES (%s,%s,%s)
        ON CONFLICT (username) DO UPDATE SET pwd_hash=EXCLUDED.pwd_hash, role=EXCLUDED.role""",
        (username, generate_password_hash(password), role))
    conn.commit(); cur.close(); conn.close()

def delete_admin_db(username):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM admins WHERE username=%s", (username,))
    conn.commit(); cur.close(); conn.close()

def find_admin(username):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT pwd_hash, role FROM admins WHERE username=%s", (username,))
    row = cur.fetchone(); cur.close(); conn.close()
    return row  # (pwd_hash, role) yoki None

def get_ui():
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT key, value FROM settings WHERE key = ANY(%s)", (list(DEFAULT_UI.keys()),))
    overrides = dict(cur.fetchall()); cur.close(); conn.close()
    out = dict(DEFAULT_UI); out.update(overrides); return out

def save_audio(level, day, slot, url):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""INSERT INTO audios (level, day, slot, url, updated_at) VALUES (%s,%s,%s,%s,NOW())
        ON CONFLICT (level, day, slot) DO UPDATE SET url=EXCLUDED.url, updated_at=NOW()""",
        (level, int(day), slot, url))
    conn.commit(); cur.close(); conn.close()

def delete_audio(level, day, slot):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM audios WHERE level=%s AND day=%s AND slot=%s", (level, int(day), slot))
    conn.commit(); cur.close(); conn.close()

def get_audios_for(level, day):
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT slot, url FROM audios WHERE level=%s AND day=%s", (level, int(day)))
    rows = cur.fetchall(); cur.close(); conn.close()
    return {r["slot"]: r["url"] for r in rows}

def esc(t):
    if t is None: return ""
    return (str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))

# --- FLASK ---
flask_app = Flask(__name__, static_folder=".")
flask_app.secret_key = SESSION_SECRET

def require_admin(fn):
    @wraps(fn)
    def wrapper(*a, **k):
        if not session.get("admin"):
            return redirect(url_for("admin_login"))
        return fn(*a, **k)
    return wrapper

@flask_app.route("/api/exam-pool")
def api_exam_pool():
    level = request.args.get("level", "A1")
    if not session.get("admin"):
        user = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""))
        if user is None or not user.get("id"):
            return jsonify({"error": "auth"}), 401
    try:
        week = int(request.args.get("week", 1))
    except Exception:
        week = 1
    level_db = "B1" if str(level).upper().startswith("B1") else "A1"
    start = (week - 1) * 7 + 1
    vocab = []
    for dday in range(start, start + 6):
        row = get_content(level_db, dday)
        if not row:
            continue
        d = dict(row)
        for v in (d.get("vocab") or []):
            if v.get("ru") and v.get("uz"):
                vocab.append({"ru": v.get("ru"), "uz": v.get("uz")})
    manual = []
    exrow = get_content(level_db, start + 6)
    if exrow:
        for q in (dict(exrow).get("exam_questions") or []):
            if q.get("q"):
                manual.append(q)
    return jsonify({"ok": True, "week": week, "level": level, "vocab": vocab, "manual": manual})

@flask_app.route("/admin/delete-user", methods=["POST"])
def admin_delete_user():
    if not session.get("admin"):
        return {"ok": False}, 403
    uid = (request.json or {}).get("user_id")
    if not uid:
        return {"ok": False}, 400
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM users WHERE user_id=%s", (uid,))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

@flask_app.route("/admin/set-user-label", methods=["POST"])
def admin_set_user_label():
    if not session.get("admin"):
        return {"ok": False}, 403
    d = request.json or {}
    uid = d.get("user_id"); lbl = d.get("label") or None
    if not uid:
        return {"ok": False}, 400
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE users SET user_label=%s WHERE user_id=%s", (lbl, uid))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

BOT_SOROVLAR = []   # oxirgi 60 ta /api/lesson-brief so'rovi (diagnostika uchun; kalitning o'zi saqlanmaydi)


@flask_app.route("/admin/bot-sorovlar")
def admin_bot_sorovlar():
    if not session.get("admin"):
        abort(401)
    return jsonify({"jami": len(BOT_SOROVLAR), "sorovlar": BOT_SOROVLAR[::-1]})


@flask_app.route("/api/lesson-brief")
def api_lesson_brief():
    # Suhbatdosh bot uchun: bir kunning to'liq mazmunini beradi (secret bilan himoyalangan)
    secret = request.args.get("secret", "")
    expected = os.environ.get("BOT_API_SECRET", ADMIN_SECRET)
    try:
        BOT_SOROVLAR.append({
            "vaqt": datetime.now(TASHKENT_TZ).strftime("%d-%b %H:%M:%S"),
            "level": request.args.get("level"), "day": request.args.get("day"),
            "kalit_togri": secret == expected,
            "kelgan_uzunlik": len(secret), "kutilgan_uzunlik": len(expected or ""),
            "alohida_var": os.environ.get("BOT_API_SECRET") is not None,
            "ua": (request.headers.get("User-Agent") or "")[:40],
        })
        del BOT_SOROVLAR[:-60]
    except Exception:
        pass
    if secret != expected:
        return jsonify({"ok": False, "error": "forbidden"}), 403
    lvl_raw = (request.args.get("level") or "").lower()
    day = request.args.get("day")
    if not day:
        return jsonify({"ok": False, "error": "day required"}), 400
    level_db = {"a1": "A1", "a2": "A1", "b1": "B1", "b2": "B1"}.get(lvl_raw, lvl_raw.upper())
    try:
        day = int(day)
    except Exception:
        return jsonify({"ok": False, "error": "bad day"}), 400
    row = get_content(level_db, day)
    if not row:
        return jsonify({"ok": False, "error": "lesson not found"}), 404
    d = dict(row)
    try:
        pdf_text = get_stored_pdf_text(level_db, day) or ""
    except Exception:
        pdf_text = ""
    return jsonify({
        "ok": True,
        "level": lvl_raw or level_db, "day": day,
        "topic": d.get("title") or "",
        "text": pdf_text[:12000],
        "shadowing_ru": d.get("shadowing_ru") or "",
        "vocab": d.get("vocab") or [],
        "formulas": d.get("formulas") or [],
        "dialog": d.get("dialog") or [],
        "grammar": d.get("grammar") or [],
        "reading_texts": d.get("reading_texts") or [],
        "reading_tasks": d.get("reading_tasks") or [],
        "speaking_questions": d.get("speaking_questions") or [],
        "audio_scripts": d.get("audio_scripts") or [],
        "razgovor_start": d.get("razgovor_start") or "",
    })

@flask_app.route("/admin/pdf-tezlik")
def admin_pdf_tezlik():
    """O'lchov: lesson-brief uchun PDF matnini chiqarish necha millisekund oladi."""
    if not session.get("admin"):
        abort(401)
    import time as _t
    lvl = (request.args.get("level") or "A1").upper()
    out = []
    for d in (request.args.get("days") or "1,4,5,8").split(","):
        try:
            d = int(d.strip())
        except Exception:
            continue
        t0 = _t.time()
        txt = get_stored_pdf_text(lvl, d) or ""
        out.append({"day": d, "ms": int((_t.time() - t0) * 1000), "belgi": len(txt)})
    return jsonify({"level": lvl, "natija": out})


def check_api_auth():
    if not session.get("admin"):
        abort(401)

def check_owner():
    if not session.get("admin") or session.get("role", "owner") != "owner":
        abort(403)

LOGIN_PAGE = """<!DOCTYPE html><html lang="uz"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0"><title>Adminka — Kirish</title>
<style>*{box-sizing:border-box;margin:0;padding:0;}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:linear-gradient(170deg,#0a4a35,#1D9E75);min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;}
.box{background:#fff;border-radius:20px;padding:32px 28px;width:100%;max-width:360px;box-shadow:0 20px 60px rgba(0,0,0,.3);}
h1{font-size:22px;font-weight:800;color:#0a4a35;margin-bottom:4px;}.sub{font-size:13px;color:#999;margin-bottom:24px;}
label{font-size:13px;color:#666;display:block;margin-bottom:6px;font-weight:500;}
input{width:100%;border:1.5px solid #e5e5df;border-radius:10px;padding:12px 14px;font-size:15px;margin-bottom:16px;color:#1a1a1a;}
input:focus{outline:none;border-color:#1D9E75;}
button{width:100%;background:#1D9E75;border:none;border-radius:15px;padding:15px;color:#fff;font-size:15px;font-weight:700;cursor:pointer;font-family:inherit;letter-spacing:.01em;box-shadow:0 2px 8px rgba(20,60,45,.18), inset 0 1px 0 rgba(255,255,255,.16);transition:transform .12s ease, box-shadow .12s ease, filter .12s ease;}
button:hover{filter:brightness(1.06);box-shadow:0 6px 16px rgba(20,60,45,.24), inset 0 1px 0 rgba(255,255,255,.2);transform:translateY(-1px);}
button:active{transform:translateY(1px);box-shadow:0 1px 3px rgba(20,60,45,.2);filter:brightness(.97);}
button:focus-visible{outline:2px solid #6fd6b0;outline-offset:2px;}
.err{background:#fde8e8;color:#b91c1c;border-radius:10px;padding:10px 12px;font-size:13px;margin-bottom:16px;{ERR}}</style></head>
<body><form class="box" method="POST" action="/admin/login"><h1>Zamira Russian</h1><div class="sub">Adminka — kirish</div>
<div class="err">Login yoki parol noto'g'ri</div>
<label>Login</label><input type="text" name="username" required>
<label>Parol</label><input type="password" name="password" required>
<button type="submit">Kirish</button></form></body></html>"""

@flask_app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        u = request.form.get("username", ""); p = request.form.get("password", "")
        # 1) Egasi (env orqali)
        if hmac.compare_digest(u, ADMIN_USER) and hmac.compare_digest(p, ADMIN_PASSWORD):
            session["admin"] = True; session["role"] = "owner"; session["uname"] = u
            return redirect(url_for("admin"))
        # 2) Qo'shilgan adminlar (ustozlar) — bazadan
        row = find_admin(u)
        if row and check_password_hash(row[0], p):
            session["admin"] = True; session["role"] = row[1]; session["uname"] = u
            return redirect(url_for("admin"))
        return LOGIN_PAGE.replace("{ERR}", "display:block;"), 401
    if session.get("admin"):
        return redirect(url_for("admin"))
    return LOGIN_PAGE.replace("{ERR}", "display:none;")

@flask_app.route("/admin/logout")
def admin_logout():
    session.clear(); return redirect(url_for("admin_login"))

@flask_app.route("/")
def index():
    """Ilova sahifasi. Kesh o'chirilgan — yangilanish telefonga darhol tushadi."""
    r = send_from_directory(".", "index.html")
    r.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    r.headers["Pragma"] = "no-cache"
    r.headers["Expires"] = "0"
    return r

@flask_app.route("/vremya")
def vremya():
    return send_from_directory(".", "vremya.html")


@flask_app.route("/vid")
def vid_glagola():
    return send_from_directory(".", "vid.html")

@flask_app.route("/health")
def health():
    return {"status": "ok"}, 200

@flask_app.route("/api/set-level", methods=["POST"])
def api_set_level():
    data = request.json; uid = data.get("user_id"); lvl = data.get("level")
    if uid and lvl:
        set_user_level(uid, lvl); return {"ok": True}
    return {"ok": False}, 400

@flask_app.route("/api/ui")
def api_ui():
    return jsonify(get_ui())

def _vocab_source_day(day):
    # Lug'at avtomatik takror: takror kuni qaysi yangi mavzu kunidan lug'at oladi.
    # (day-1)%7: 0=Dush(yangi),1=Sesh,2=Chor,3=Pay(yangi),4=Juma,5=Shan,6=Yaksh
    r = (int(day) - 1) % 7
    if r in (1, 2):
        return int(day) - r          # Sesh/Chor -> Dushanba
    if r in (4, 5):
        return int(day) - (r - 3)    # Juma/Shan -> Payshanba
    return int(day)                  # Dush/Pay/Yaksh -> o'zi


@flask_app.route("/api/content")
def api_content():
    level = request.args.get("level", "A1"); day = int(request.args.get("day", 1))
    # Admin (editor) — to'g'ridan-to'g'ri ruxsat. Aks holda — dostup tekshiriladi.
    if not session.get("admin"):
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        user = verify_init_data(init_data)
        if user is None or not user.get("id"):
            return jsonify({"error": "auth"}), 401
        urow = get_user(int(user["id"]))
        acc = compute_access(urow)
        sec = "b1" if str(level).upper().startswith("B1") else "a1"
        if sec not in acc["sections"]:
            return jsonify({"error": "locked"}), 403
        lim = drip_max_day(urow)
        if lim is not None and day > lim:
            return jsonify({"error": "day_locked", "limit": lim}), 403
    row = get_content(level, day); audios = get_audios_for(level, day)
    mats = get_materials(level, day)
    d = dict(row) if row else {"level": level, "day": day}
    d["audios"] = audios; d["materials"] = mats
    # Lug'at avtomatik takror — faqat foydalanuvchi ilovasi uchun (admin editor emas).
    # Takror kunda (Sesh/Chor, Juma/Shan) o'z lug'ati bo'sh bo'lsa, manba kundan (Dush/Pay) tortib beramiz.
    if not session.get("admin"):
        src = _vocab_source_day(day)
        if src != day and not d.get("vocab"):
            srow = get_content(level, src)
            if srow and srow.get("vocab"):
                d["vocab"] = srow["vocab"]
                et = d.get("enabled_tasks")
                if et is not None and "vocab" not in et:
                    d["enabled_tasks"] = list(et) + ["vocab"]
            d["vocab_review"] = True
            d["vocab_source_day"] = src
    return jsonify(d)

@flask_app.route("/api/access", methods=["POST"])
def api_access():
    d = request.json or {}
    user = verify_init_data(d.get("initData") or "")
    if user is None or not user.get("id"):
        # Test rejimi: adminkaga kirgan brauzerda to'liq dostup
        if session.get("admin"):
            return jsonify({"ok": True, "sections": with_taqlid(SECTIONS), "status": "test",
                            "days_left": None, "user_id": "test", "streak": 0, "teacher_exam": True})
        return jsonify({"ok": False, "error": "auth"}), 401
    uid = int(user["id"])
    created = ensure_user_trial(uid, user.get("first_name"), user.get("username"))
    if created:
        threading.Thread(target=send_welcome, args=(uid, user.get("first_name")), daemon=True).start()
    urow = get_user(uid)
    acc = compute_access(urow)
    acc["ok"] = True; acc["user_id"] = uid
    acc["teacher_exam"] = bool(urow and "ustoz_imtihon" in (urow.get("allowed_sections") or "").split(","))
    acc["streak"] = bump_streak(uid)
    acc.update(get_profile_stats(uid))
    try:
        acc["avail_a1"] = len(get_available_days("A1"))
        acc["avail_b1"] = len(get_available_days("B1"))
    except Exception:
        acc["avail_a1"] = 0; acc["avail_b1"] = 0
    acc["bot_username"] = get_bot_username()
    return jsonify(acc)

@flask_app.route("/api/progress", methods=["POST"])
def api_progress():
    d = request.json or {}
    user = verify_init_data(d.get("initData") or "")
    if user is None or not user.get("id"):
        return jsonify({"ok": True, "skip": True})
    uid = int(user["id"])
    lvl = (d.get("level") or "").strip().upper()
    lvl = "B1" if lvl.startswith("B") else "A1"
    try:
        day = int(d.get("day"))
    except Exception:
        return jsonify({"ok": False, "error": "day"}), 400
    mark_day_complete(uid, lvl, day)
    return jsonify({"ok": True})

@flask_app.route("/api/exercise-done", methods=["POST"])
def api_exercise_done():
    d = request.json or {}
    user = verify_init_data(d.get("initData") or "")
    if user is None or not user.get("id"):
        return jsonify({"ok": True, "skip": True})
    uid = int(user["id"])
    lvl = (d.get("level") or "").strip().upper()
    lvl = "B1" if lvl.startswith("B") else "A1"
    ex = (d.get("exercise") or "").strip()[:40]
    try:
        day = int(d.get("day"))
    except Exception:
        return jsonify({"ok": False}), 400
    if not ex:
        return jsonify({"ok": False}), 400
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("INSERT INTO exercise_completions (user_id, level, day, exercise) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                    (uid, lvl, day, ex))
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print("exercise-done:", e)
    return jsonify({"ok": True})

@flask_app.route("/api/my-exercises")
def api_my_exercises():
    """O'quvchining o'zi uchun: qaysi kunda qaysi mashqni bajargan."""
    user = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if user is None or not user.get("id"):
        return jsonify({"error": "auth"}), 401
    uid = int(user["id"])
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT level, day, exercise, MAX(done_at) AS t
        FROM exercise_completions WHERE user_id=%s
        GROUP BY level, day, exercise ORDER BY day DESC""", (uid,))
    rows = cur.fetchall()
    cur.execute("""SELECT level, day FROM user_completions WHERE user_id=%s""", (uid,))
    tugagan = set((r["level"], r["day"]) for r in cur.fetchall())
    cur.close(); conn.close()
    kunlar = {}
    for r in rows:
        k = (r["level"], r["day"])
        d = kunlar.setdefault(k, {"level": r["level"], "day": r["day"], "items": [], "date": ""})
        d["items"].append(ex_key(r["exercise"]))
        if r["t"] and not d["date"]:
            d["date"] = str(r["t"])[:10]
    out = sorted(kunlar.values(), key=lambda x: (x["day"]), reverse=True)
    for d in out:
        d["full"] = ((d["level"], d["day"]) in tugagan)
    return jsonify({"ok": True, "days": out[:40],
                    "total": sum(len(d["items"]) for d in out),
                    "full_days": len(tugagan)})


@flask_app.route("/api/days")
def api_days():
    level = request.args.get("level", "A1")
    done = []
    if not session.get("admin"):
        user = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""))
        if user is None or not user.get("id"):
            return jsonify({"error": "auth"}), 401
        acc = compute_access(get_user(int(user["id"])))
        sec = "b1" if str(level).upper().startswith("B1") else "a1"
        if sec not in acc["sections"]:
            return jsonify({"error": "locked"}), 403
        try:
            done = get_completed_days(int(user["id"]), level)
        except Exception:
            done = []
        days = get_available_days(level)
        lim = drip_max_day(get_user(int(user["id"])))
        if lim is not None:
            days = [d for d in days if d["day"] <= lim]
        return jsonify({"days": days, "done": done, "limit": lim})
    return jsonify({"days": get_available_days(level), "done": done})

def compute_weekly_winner():
    """O'tgan hafta top-3 (mashq bo'yicha)."""
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT u.user_id, u.first_name, COUNT(*) AS val
        FROM users u JOIN exercise_completions ec ON ec.user_id=u.user_id
        WHERE COALESCE(u.blocked,FALSE)=FALSE
          AND ec.done_at >= date_trunc('week', NOW()) - interval '7 days'
          AND ec.done_at < date_trunc('week', NOW())
        GROUP BY u.user_id, u.first_name ORDER BY val DESC, u.user_id LIMIT 3""")
    rows = cur.fetchall(); cur.close(); conn.close()
    return [{"name": (r["first_name"] or "\u2014"), "val": int(r["val"])} for r in rows]

def send_lesson_reminders():
    """Dars kuni bo'lgan o'quvchilarga eslatma (Toshkent, ertalab)."""
    try:
        tz = pytz.timezone("Asia/Tashkent")
        today = datetime.now(tz).weekday() + 1
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT user_id, curator_name, lesson_time, lesson_days FROM users "
                    "WHERE lesson_days IS NOT NULL AND lesson_days <> '' AND COALESCE(bot_blocked,FALSE)=FALSE")
        rows = cur.fetchall(); cur.close(); conn.close()
        import urllib.request, urllib.parse
        for uid, curator, ltime, ldays in rows:
            days = [x for x in (ldays or "").split(",") if x]
            if str(today) not in days:
                continue
            msg = "\U0001F4DA Bugun dars kuningiz!\n\n"
            if ltime:
                msg += "Soat " + ltime + " da "
            if curator:
                msg += "ustoz " + curator + " bilan "
            msg += "individual darsingiz bor. Tayyor bo'ling! \U0001F4AA"
            try:
                data = urllib.parse.urlencode({"chat_id": uid, "text": msg}).encode()
                urllib.request.urlopen("https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage", data=data, timeout=8)
                store_message(uid, "out", msg)
            except Exception:
                pass
    except Exception as e:
        print("lesson reminders:", e)

def announce_weekly_winner():
    """Dushanba: g'olibni saqlaydi + botga xabar yuboradi."""
    try:
        top = compute_weekly_winner()
        if not top:
            return
        import json as _j, datetime as _dt
        week_id = str(_dt.date.today())
        set_setting("weekly_winner", _j.dumps({"week_id": week_id, "top": top}))
        w = top[0]
        msg = ("\U0001F3C6 Haftaning g'olibi!\n\n\U0001F451 " + (w["name"] or "") +
               " \u2014 " + str(w["val"]) + " mashq bajardi!\n\nTabriklaymiz! Yangi hafta boshlandi \u2014 bu hafta g'olib SIZ bo'ling! \U0001F4AA")
        send_broadcast_sync(msg)
    except Exception as e:
        print("announce_weekly_winner:", e)

def get_lb(metric, limit=30):
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    if metric == "weekly":
        cur.execute("""SELECT u.user_id, u.first_name, COUNT(*) AS val
            FROM users u JOIN exercise_completions ec ON ec.user_id=u.user_id
            WHERE COALESCE(u.blocked,FALSE)=FALSE AND ec.done_at >= date_trunc('week', NOW())
            GROUP BY u.user_id, u.first_name ORDER BY val DESC, u.user_id LIMIT %s""", (limit,))
    elif metric == "days":
        cur.execute("""SELECT u.user_id, u.first_name, COUNT(*) AS val
            FROM users u JOIN user_completions uc ON uc.user_id=u.user_id
            WHERE COALESCE(u.blocked,FALSE)=FALSE
            GROUP BY u.user_id, u.first_name ORDER BY val DESC, u.user_id LIMIT %s""", (limit,))
    elif metric == "words":
        cur.execute("""SELECT u.user_id, u.first_name,
            COALESCE(SUM(COALESCE(jsonb_array_length(c.vocab),0)),0) AS val
            FROM users u JOIN user_completions uc ON uc.user_id=u.user_id
            JOIN content c ON c.level=uc.level AND c.day=uc.day
            WHERE COALESCE(u.blocked,FALSE)=FALSE
            GROUP BY u.user_id, u.first_name ORDER BY val DESC, u.user_id LIMIT %s""", (limit,))
    else:
        cur.execute("""SELECT u.user_id, u.first_name, COALESCE(u.streak,0) AS val
            FROM users u WHERE COALESCE(u.blocked,FALSE)=FALSE AND COALESCE(u.streak,0)>0
            ORDER BY val DESC, u.user_id LIMIT %s""", (limit,))
    rows = cur.fetchall(); cur.close(); conn.close(); return rows

@flask_app.route("/api/tts")
def api_tts():
    from flask import Response
    text = (request.args.get("text") or "").strip()
    if not text:
        return {"error": "text"}, 400
    text = text[:8000]
    import re as _re
    text = _re.sub("([\u0430\u0435\u0451\u0438\u043e\u0443\u044b\u044d\u044e\u044f\u0410\u0415\u0401\u0418\u041e\u0423\u042b\u042d\u042e\u042f])\u0301", r"+\1", text)
    key = os.environ.get("YANDEX_API_KEY", "")
    folder = os.environ.get("YANDEX_FOLDER_ID", "")
    if not key or not folder:
        return {"error": "tts not configured"}, 503
    import urllib.request, urllib.parse, hashlib
    ckey = "tts/" + hashlib.md5(("alena|wav16|" + text).encode("utf-8")).hexdigest() + ".wav"
    if r2_configured():
        try:
            obj = get_r2_client().get_object(Bucket=R2_BUCKET, Key=ckey)
            return Response(obj["Body"].read(), mimetype="audio/wav")
        except Exception:
            pass
    import re as _re2, struct as _st
    _parts = _re2.split(r"(?<=[.!?\n])\s+", text)
    _chunks = []; _cur = ""
    for _p in _parts:
        if len(_cur) + len(_p) + 1 > 400 and _cur:
            _chunks.append(_cur); _cur = _p
        else:
            _cur = ((_cur + " " + _p).strip() if _cur else _p)
    if _cur:
        _chunks.append(_cur)
    if not _chunks:
        _chunks = [text]
    pcm = b""
    try:
        for _ch in _chunks:
            body = urllib.parse.urlencode({"text": _ch, "lang": "ru-RU", "voice": "alena",
                                           "folderId": folder, "format": "lpcm", "sampleRateHertz": "16000"}).encode()
            req = urllib.request.Request("https://tts.api.cloud.yandex.net/speech/v1/tts:synthesize",
                                         data=body, headers={"Authorization": "Api-Key " + key})
            with urllib.request.urlopen(req, timeout=20) as resp:
                pcm += resp.read()
    except Exception as e:
        print("tts error:", e)
        return {"error": "tts failed"}, 502
    _sr = 16000; _n = len(pcm)
    audio = (b"RIFF" + _st.pack("<I", 36 + _n) + b"WAVE" + b"fmt " +
             _st.pack("<IHHIIHH", 16, 1, 1, _sr, _sr * 2, 2, 16) + b"data" + _st.pack("<I", _n) + pcm)
    if r2_configured():
        try:
            get_r2_client().put_object(Bucket=R2_BUCKET, Key=ckey, Body=audio, ContentType="audio/wav")
        except Exception:
            pass
    return Response(audio, mimetype="audio/wav")

@flask_app.route("/api/weekly-winner")
def api_weekly_winner():
    import json as _j
    raw = get_setting("weekly_winner")
    if not raw:
        return jsonify({"ok": True, "winner": None})
    try:
        data = _j.loads(raw)
    except Exception:
        data = None
    return jsonify({"ok": True, "winner": data})

def _save_day_vocab(level, day, vocab):
    import json as _j
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""INSERT INTO content (level, day, shadowing_ru, shadowing_uz, razgovor_start, vocab)
        VALUES (%s,%s,'','','','[]') ON CONFLICT (level, day) DO NOTHING""", (level, int(day)))
    cur.execute("UPDATE content SET vocab=%s::jsonb WHERE level=%s AND day=%s",
                (_j.dumps(vocab, ensure_ascii=False), level, int(day)))
    conn.commit(); cur.close(); conn.close()

@flask_app.route("/admin/distribute-vocab", methods=["POST"])
def admin_distribute_vocab():
    check_api_auth()
    try:
        d = request.json or {}
        level = d.get("level")
        day = int(d.get("day"))
        if not level:
            return {"ok": False, "error": "level yo'q"}, 400
        row = get_content(level, day)
        vocab = (dict(row).get("vocab") if row else None) or []
        if len(vocab) < 11:
            return {"ok": False, "error": "Kamida 11 so'z kerak. Hozir: " + str(len(vocab))}, 400
        g1 = vocab[:10]; g2 = vocab[10:20]; g3 = vocab[20:]
        _save_day_vocab(level, day, g1)
        if g2:
            _save_day_vocab(level, day + 1, g2)
        if g3:
            _save_day_vocab(level, day + 2, g3)
        return {"ok": True, "counts": [len(g1), len(g2), len(g3)]}
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"ok": False, "error": "Server xatosi: " + str(e)}, 500

@flask_app.route("/admin/ai-shadowing", methods=["POST"])
def admin_ai_shadowing():
    check_api_auth()
    if not ai_configured():
        return {"ok": False, "error": "AI sozlanmagan (ANTHROPIC_API_KEY yo'q)"}, 400
    try:
        d = request.json or {}
        level = d.get("level"); day = int(d.get("day"))
        if not level:
            return {"ok": False, "error": "level yo'q"}, 400
        txt = (get_section_pdf_text(level, day, "shadowing") or get_section_pdf_text(level, day, "speaking") or get_section_pdf_text(level, day, "audio"))
        if not txt:
            return {"ok": False, "error": "Audio bo'limi materiallariga PDF yuklang."}, 400
        res = ai_shadowing(txt, level, day)
        return {"ok": True, "shadowing_ru": res.get("shadowing_ru", ""), "shadowing_uz": res.get("shadowing_uz", "")}
    except Exception as e:
        import traceback; traceback.print_exc()
        return {"ok": False, "error": "Xato: " + str(e)}, 500

@flask_app.route("/api/leaderboard")
def api_leaderboard():
    user = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if user is None or not user.get("id"):
        return jsonify({"error": "auth"}), 401
    uid = int(user["id"])
    metric = (request.args.get("metric") or "streak").strip()
    if metric not in ("streak", "days", "words", "weekly"):
        metric = "streak"
    conn = get_conn(); cur = conn.cursor()
    if metric == "weekly":
        cur.execute("""SELECT u.user_id, u.first_name, COUNT(*) AS val
            FROM users u JOIN exercise_completions ec ON ec.user_id=u.user_id
            WHERE COALESCE(u.blocked,FALSE)=FALSE AND ec.done_at >= date_trunc('week', NOW())
            GROUP BY u.user_id, u.first_name
            ORDER BY val DESC, u.user_id""")
    elif metric == "days":
        cur.execute("""SELECT u.user_id, u.first_name, COUNT(*) AS val
            FROM users u JOIN user_completions uc ON uc.user_id=u.user_id
            WHERE COALESCE(u.blocked,FALSE)=FALSE
            GROUP BY u.user_id, u.first_name
            ORDER BY val DESC, u.user_id""")
    elif metric == "words":
        cur.execute("""SELECT u.user_id, u.first_name,
              COALESCE(SUM(COALESCE(jsonb_array_length(c.vocab),0)),0) AS val
            FROM users u JOIN user_completions uc ON uc.user_id=u.user_id
            JOIN content c ON c.level=uc.level AND c.day=uc.day
            WHERE COALESCE(u.blocked,FALSE)=FALSE
            GROUP BY u.user_id, u.first_name
            ORDER BY val DESC, u.user_id""")
    else:
        cur.execute("""SELECT u.user_id, u.first_name, COALESCE(u.streak,0) AS val
            FROM users u
            WHERE COALESCE(u.blocked,FALSE)=FALSE AND COALESCE(u.streak,0)>0
            ORDER BY val DESC, u.user_id""")
    rows = cur.fetchall(); cur.close(); conn.close()
    top = []; me = None
    for i, r in enumerate(rows):
        rank = i + 1
        entry = {"rank": rank, "name": (r[1] or "—"), "val": int(r[2] or 0), "me": int(r[0]) == uid}
        if len(top) < 20:
            top.append(entry)
        if int(r[0]) == uid:
            me = entry
    return jsonify({"metric": metric, "top": top, "me": me})

VIDEO_BOT_SECTIONS = ["talaffuz", "fundament", "taqlid_a1", "taqlid_b1"]

@flask_app.route("/api/videos")
def api_videos():
    section = request.args.get("section", "talaffuz")
    # Suhbatdosh bot uchun: secret bilan ham so'rasa bo'ladi. Kimga ko'rsatishni
    # bot o'zi hal qiladi (o'z premium tizimi bo'yicha), shuning uchun bu yerda
    # faqat kalit va bo'lim nomi tekshiriladi.
    bot_secret = request.args.get("secret", "")
    if bot_secret:
        expected = os.environ.get("BOT_API_SECRET", ADMIN_SECRET)
        if bot_secret != expected:
            return jsonify({"error": "forbidden"}), 403
        if section not in VIDEO_BOT_SECTIONS:
            return jsonify({"error": "section"}), 400
    elif not session.get("admin"):
        user = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""))
        if user is None or not user.get("id"):
            return jsonify({"error": "auth"}), 401
        acc = compute_access(get_user(int(user["id"])))
        if section not in acc["sections"]:
            return jsonify({"error": "locked"}), 403
    vids = get_videos(section)
    out = [{"id": v["id"], "title": v["title"], "descr": v["descr"],
            "youtube_url": v["youtube_url"], "task_pdf_url": v["task_pdf_url"], "task_pdf_name": v.get("task_pdf_name"),
            "task_text": v["task_text"]} for v in vids]
    return jsonify({"videos": out})

# ============ ADMINKA (sidebar) ============
@flask_app.route("/admin")
@require_admin
def admin():
    stats = get_stats(); content = get_all_content(); users = get_all_users()
    rh = get_setting("reminder_hour") or "9"
    rt = get_setting("reminder_text") or DEFAULT_REMINDER_TEXT
    ui = get_ui()
    r2warn = ("" if r2_configured() else
        "<div class='hint warn'>⚠️ R2 sozlanmagan — audio yuklash ishlamaydi. Railway env'larni qo'shing.</div>")
    ai_warn = ("" if ai_configured() else
        "<div class='hint warn'>⚠️ AI sozlanmagan. Railway'ga ANTHROPIC_API_KEY qo'shing.</div>")
    role = session.get("role", "owner")
    access_on = (get_setting("access_enabled") != "0")
    drip_on = drip_enabled()
    drip_md = drip_mode()
    try:
        drip_min = max(1, int(get_setting("drip_min_hafta") or 2))
    except Exception:
        drip_min = 2
    admins = get_admins() if role == "owner" else []
    rows_admins = "".join(
        "<div class='lrow2'><div style='flex:1'><b>%s</b> <span class='muted'>· %s</span></div>"
        "<button class='icon-btn' onclick=\"delAdmin('%s')\">🗑</button></div>"
        % (esc(a['username']),
           {'owner': 'Egasi — hammasi', 'jurnal': 'Jurnal admin — butun jurnal',
            'teacher': 'Ustoz — darslar + o\'z jurnali'}.get(a['role'], a['role']),
           esc(a['username']))
        for a in admins) or "<div class='muted' style='padding:8px'>Hali kurator qo'shilmagan</div>"
    files = get_lesson_files()
    n_a1 = sum(1 for x in files if str(x['level']).upper().startswith('A'))
    n_b1 = sum(1 for x in files if str(x['level']).upper().startswith('B'))
    _ftiles = "".join(
        "<div class='ftile frow' data-fl='%s'><div class='ftnum'>%s-kun</div>"
        "<div class='ftname'>%s</div><div class='ftbtns'>"
        "<a class='ftview' href='%s' target='_blank'>Ko'rish</a>"
        "<button class='ftdel' onclick=\"delFile('%s',%s)\">🗑</button></div></div>"
        % (esc(x['level']), x['day'], esc(x.get('filename') or '—'),
           esc(x.get('url') or '#'), esc(x['level']), x['day'])
        for x in files)
    rows_files = ("<div id='filesGrid' class='fgrid'>" + _ftiles + "</div>") if files else "<div class='muted' style='padding:8px;font-size:13px'>Hali fayl yuklanmagan</div>"
    sched = get_scheduled_pending()
    rows_sched = "".join(
        "<div class='lrow2' style='padding:9px 12px'><div style='flex:1'><b>%s</b> · %s</div>"
        "<button class='btn-sm' style='color:#A32D2D' onclick='cancelSched(%s)'>Bekor</button></div>"
        % (str(s["send_at"])[:16], esc((s.get("text") or "")[:40]), s["id"])
        for s in sched) or "<div class='muted' style='padding:8px;font-size:13px'>Rejalashtirilgan xabar yo'q</div>"

    lessons = get_lessons_status()
    def _mini(c):
        if c['day'] % 7 == 0:
            return "<span class='lmc ok'>🎓 Imtihon savollari</span>"
        m = ("<span class='lmc'>Lug'at %d</span>" % c['nvocab']) if c['nvocab'] else "<span class='lmc off'>Lug'at yo'q</span>"
        m += "<span class='lmc ok'>Audio</span>" if c['has_audio'] else "<span class='lmc off'>Audio yo'q</span>"
        m += ("<span class='lmc'>Gram %d</span>" % c['ngrammar']) if c['ngrammar'] else "<span class='lmc off'>Gram yo'q</span>"
        return m
    def _tile(c):
        title = esc(c.get('title')) or ("%d-kun" % c['day'])
        lk2 = "B1" if str(c['level']).upper().startswith('B') else "A1"
        return ("<div class='ltile' data-day='%d'><div class='ltnum'>%d</div>"
                "<div class='ltt'>%s</div><div class='ltm'>%s</div>"
                "<a class='ltedit' href='/admin/lesson?level=%s&day=%d' onclick=\"lsave(%d,'%s')\">Tahrirlash</a></div>"
                % (c['day'], c['day'], title, _mini(c), c['level'], c['day'], c['day'], lk2))
    _by = {"A1": [], "B1": []}
    for c in lessons:
        lk = "B1" if str(c['level']).upper().startswith('B') else "A1"
        _by.setdefault(lk, []).append(c)
    _blocks = []
    _first = True
    for lk, items in _by.items():
        items.sort(key=lambda x: x['day'])
        if items:
            _weeks = {}
            for c in items:
                _weeks.setdefault((c['day'] - 1) // 7 + 1, []).append(c)
            wk_html = ""
            for w in sorted(_weeks):
                days = _weeks[w]
                wk_html += ("<div class='lweek'><div class='lwh'><span class='lwn'>%d-hafta</span>"
                            "<span class='lwl'></span><span class='lwc'>%d dars</span></div>"
                            "<div class='lgrid'>%s</div></div>"
                            % (w, len(days), "".join(_tile(c) for c in days)))
        else:
            wk_html = "<div class='muted' style='padding:10px'>Bu darajada dars yo'q</div>"
        _blocks.append("<div class='lvl-block' data-level='%s' style='%s'>%s</div>"
                       % (lk, "" if _first else "display:none", wk_html))
        _first = False
    rows_lessons = "".join(_blocks)

    SEC_LABEL = {"talaffuz": "Talaffuz", "fundament": "Fundament", "a1": "A1", "b1": "B1"}
    import datetime as _dt
    _now = _dt.datetime.now()
    def _isnew(u):
        jd = u.get("joined_at")
        try:
            return bool(jd and (_now - jd.replace(tzinfo=None)).days <= 7)
        except Exception:
            return False
    LBL_MAP = {"free": ("🎁 Bepul", "#E1F5EE", "#0F6E56"),
               "kurator": ("🎓 Kurator", "#EEEDFE", "#3C3489"),
               "old": ("🔵 Eski", "#E6F1FB", "#0C447C"),
               "vip": ("⭐ VIP", "#FBF3E0", "#8A6D1F")}
    def _user_row(u):
        acc = compute_access(u)
        uid = u["user_id"]
        name = esc(u.get("first_name")) or "—"
        un = ("@" + esc(u["username"])) if u.get("username") else ""
        granted = [s for s in (u.get("allowed_sections") or "").split(",") if s]
        if u.get("permanent"):
            mode, until = "permanent", ""
        elif u.get("sub_until"):
            mode, until = "dated", str(u["sub_until"])[:10]
        else:
            mode, until = "trial", ""
        st = acc["status"]; dl = acc.get("days_left")
        cm = {
            "trial": ("#E6F1FB", "#0C447C", "Trial" + (" · %d kun" % dl if dl else "")),
            "paid": ("#E1F5EE", "#0F6E56", "To'langan" + (" · %d kun" % dl if dl else "")),
            "permanent": ("#E1F5EE", "#0F6E56", "Doimiy"),
            "expired": ("#FCEBEB", "#A32D2D", "Tugagan"),
            "blocked": ("#F1EFE8", "#5F5E5A", "Bloklangan"),
        }
        bg, fg, lbl = cm.get(st, cm["expired"])
        secchips = "".join("<span class='sec %s'>%s</span>" % ("on" if s in granted else "off", SEC_LABEL[s]) for s in SECTIONS)
        nm = name.replace(chr(34), "&quot;")
        lab = (u.get("user_label") or "")
        labchip = ""
        if lab in LBL_MAP:
            lt, lbg, lfg = LBL_MAP[lab]
            labchip = "<span class='st' style='background:%s;color:%s;margin-right:6px'>%s</span>" % (lbg, lfg, lt)
        joined = str(u.get("joined_at") or "")[:10]
        isnew = 1 if _isnew(u) else 0
        streak = int(u.get("streak") or 0)
        appday = int(u.get("app_day") or 0)
        jsort = str(u.get("joined_at") or "")
        meta = "ID: %s · 📅 %s%s" % (uid, joined or "—", (" · 🔥%d" % streak if streak else ""))
        DQ = chr(34)
        return (
            "<div class='lrow2' data-uid='%s' data-name=" + DQ + "%s" + DQ + " data-secs='%s' data-mode='%s' data-until='%s' "
            "data-status='%s' data-label='%s' data-new='%s' data-joined='%s' data-streak='%s' data-appday='%s' data-cs='%s' data-search='%s %s %s'>"
            "<div style='flex:1;min-width:150px'><div style='font-weight:500'>%s <span class='muted' style='font-weight:400'>%s</span></div>"
            "<div class='muted' style='font-size:12px'>%s</div>"
            "<div style='margin-top:6px'>%s%s</div></div>"
            "<span class='st' style='background:%s;color:%s'>%s</span>"
            "<button class='btn-sm' onclick='openUserDetail(this)'>👤 Ma'lumot</button>"
            "<button class='btn-sm' onclick='openAccess(this)'>⚙️ Dostup</button>"
            "<button class='icon-btn' style='color:#c0392b' onclick=" + DQ + "delUser('%s')" + DQ + ">🗑</button></div>"
        ) % (uid, nm, ",".join(granted), mode, until, st, lab, isnew, jsort, streak, appday,
             str(u.get("course_start") or "")[:10],
             name.lower(), un.lower(), uid, name, un, meta, labchip, secchips, bg, fg, lbl, uid)
    rows_users = "".join(_user_row(u) for u in users[:300]) or "<div class='muted' style='padding:10px'>Foydalanuvchi yo'q</div>"
    def _lb_html(metric, unit):
        rws = get_lb(metric, 30)
        if not rws:
            return "<div class='muted' style='padding:12px'>Hozircha ma'lumot yo'q</div>"
        out = ""
        for i, r in enumerate(rws):
            rank = ["🥇", "🥈", "🥉"][i] if i < 3 else str(i + 1)
            out += ("<div class='lbrow'><span class='lbr'>%s</span>"
                    "<span class='lbn'>%s <span class='muted' style='font-size:11px'>ID %s</span></span>"
                    "<span class='lbv'>%s %s</span></div>") % (rank, esc(r["first_name"] or "—"), r["user_id"], r["val"], unit)
        return out
    lb_weekly = _lb_html("weekly", "mashq")
    lb_streak = _lb_html("streak", "kun")
    _ntot = len(users)
    _nnew = sum(1 for u in users if _isnew(u))
    _npaid = sum(1 for u in users if compute_access(u).get("status") in ("paid", "permanent"))
    _nfree = sum(1 for u in users if (u.get("user_label") == "free") or compute_access(u).get("status") == "trial")
    users_controls = (
        "<div class='usumg'>"
        "<div class='usum'><div class='n'>%d</div><div class='l'>Jami</div></div>"
        "<div class='usum b'><div class='n'>%d</div><div class='l'>Yangi (7 kun)</div></div>"
        "<div class='usum g'><div class='n'>%d</div><div class='l'>To'lovchi</div></div>"
        "<div class='usum y'><div class='n'>%d</div><div class='l'>Bepul/Sinov</div></div>"
        "</div>"
        "<div class='uctrl'><select id='usort' class='usel' onchange='sortUsers()'>"
        "<option value='new'>Yangi → eski</option><option value='old'>Eski → yangi</option>"
        "<option value='id'>ID bo'yicha</option><option value='name'>Ism (A-Z)</option>"
        "<option value='streak'>Streak bo'yicha</option></select></div>"
        "<div class='utabs'>"
        "<span class='utab on' data-f='all' onclick='filterUsers(this)'>Hammasi</span>"
        "<span class='utab' data-f='new' onclick='filterUsers(this)'>🆕 Yangi</span>"
        "<span class='utab' data-f='paid' onclick='filterUsers(this)'>💳 To'lovchi</span>"
        "<span class='utab' data-f='free' onclick='filterUsers(this)'>🎁 Bepul</span>"
        "<span class='utab' data-f='old' onclick='filterUsers(this)'>🔵 Eski</span>"
        "<span class='utab' data-f='a1' onclick='filterUsers(this)'>A1 ruxsat</span>"
        "<span class='utab' data-f='b1' onclick='filterUsers(this)'>B1 ruxsat</span>"
        "<span class='utab' data-f='blocked' onclick='filterUsers(this)'>⛔ Bloklangan</span>"
        "</div>"
    ) % (_ntot, _nnew, _npaid, _nfree)

    def ui_field(key, label, area=False):
        v = esc(ui.get(key, ""))
        if area:
            return f"<label>{label}</label><textarea data-ui='{key}'>{v}</textarea>"
        return f"<label>{label}</label><input data-ui='{key}' value=\"{v}\">"

    html = """<!DOCTYPE html><html lang="uz"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0"><title>Zamira Russian — Adminka</title>
<style>
:root{--bg:#0f0f0f;--card:#1a1a1a;--border:#333;--soft:#222;--text:#fff;--muted:#888;--ibg:#111;--ib:#444;--acc:#1D9E75;--acch:#17856a;--accs:#5DCAA5;--side:#161616;}
body.light{--bg:#f5f5f0;--card:#fff;--border:#e5e5df;--soft:#eee;--text:#1a1a1a;--muted:#888;--ibg:#fff;--ib:#d5d5cf;--acc:#1D9E75;--acch:#17856a;--accs:#0a5a40;--side:#fff;}
*{box-sizing:border-box;margin:0;padding:0;}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:var(--bg);color:var(--text);display:flex;min-height:100vh;}
/* SIDEBAR */
.sidebar{width:240px;background:var(--side);border-right:1px solid var(--border);padding:20px 14px;flex-shrink:0;position:sticky;top:0;height:100vh;overflow-y:auto;}
.brand{font-size:18px;font-weight:800;margin-bottom:2px;}
.brand-sub{font-size:11px;color:var(--muted);margin-bottom:20px;}
.nav-item{display:flex;align-items:center;gap:10px;padding:11px 13px;border-radius:12px;font-size:14px;color:var(--text);cursor:pointer;margin-bottom:3px;border:none;background:none;width:100%;text-align:left;font-family:inherit;}
.nav-item{transition:background .12s ease, transform .12s ease;}
.nav-item:hover{transform:translateX(2px);}
.nav-item:hover{background:var(--soft);}
.nav-item.active{background:var(--acc);color:#fff;font-weight:600;}
.side-bottom{margin-top:18px;border-top:1px solid var(--border);padding-top:14px;}
.navtog{position:fixed;top:12px;left:198px;z-index:60;background:var(--card);border:1px solid var(--border);
  border-radius:9px;width:28px;height:28px;padding:0;color:var(--muted);font-size:14px;line-height:1;
  cursor:pointer;font-family:inherit;display:flex;align-items:center;justify-content:center;}
.navtog:hover{color:var(--text);}
body.navhid .sidebar{display:none;}
body.navhid .navtog{left:12px;}
body.navhid .main{max-width:1460px;padding-left:52px;}
@media(max-width:760px){.navtog{display:none;}}
/* MAIN */
.main{flex:1;padding:28px 32px;max-width:920px;}
.topbar{display:none;}
.panel{display:none;}.panel.active{display:block;}
h1{font-size:22px;font-weight:700;margin-bottom:18px;}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:8px;}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:16px;}
.card .num{font-size:28px;font-weight:700;color:var(--acc);}.card .label{font-size:12px;color:var(--muted);margin-top:4px;}
.section{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:20px;margin-bottom:18px;}
.section h2{font-size:16px;font-weight:600;margin-bottom:16px;}
label{font-size:13px;color:var(--muted);display:block;margin-bottom:6px;margin-top:8px;}
input,select,textarea{width:100%;background:var(--ibg);border:1px solid var(--ib);border-radius:8px;padding:10px 12px;font-size:14px;color:var(--text);margin-bottom:6px;font-family:inherit;}
input[type=file]{padding:8px;}textarea{min-height:70px;resize:vertical;}
button.act{background:var(--acc);border:none;border-radius:14px;padding:13px 22px;color:#fff;font-size:14.5px;font-weight:700;cursor:pointer;width:100%;margin-top:10px;letter-spacing:.01em;box-shadow:0 2px 6px rgba(20,45,100,.14), inset 0 1px 0 rgba(255,255,255,.14);transition:transform .12s ease, box-shadow .12s ease, filter .12s ease;}
button.act:hover{filter:brightness(1.06);box-shadow:0 5px 14px rgba(20,45,100,.2), inset 0 1px 0 rgba(255,255,255,.18);transform:translateY(-1px);}
button.act:active{transform:translateY(1px);box-shadow:0 1px 3px rgba(20,45,100,.18);filter:brightness(.97);}
button.act:focus-visible{outline:2px solid #8fb0ff;outline-offset:2px;}
button.act:hover{background:var(--acch);}
.icon-btn{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:8px 12px;color:var(--text);font-size:13px;cursor:pointer;width:auto;}
table{width:100%;border-collapse:collapse;font-size:13px;}
th{text-align:left;color:var(--muted);padding:8px 0;border-bottom:1px solid var(--border);}
td{padding:8px 0;border-bottom:1px solid var(--soft);}
.muted{color:var(--muted);}
.badge{display:inline-block;padding:2px 8px;border-radius:99px;font-size:11px;background:rgba(29,158,117,.2);color:var(--accs);}
.btn-sm{display:inline-block;padding:8px 15px;border-radius:11px;background:var(--acc);color:#fff;font-size:12.5px;font-weight:650;text-decoration:none;border:0;cursor:pointer;font-family:inherit;box-shadow:0 1px 4px rgba(20,45,100,.13), inset 0 1px 0 rgba(255,255,255,.12);transition:transform .12s ease, box-shadow .12s ease, filter .12s ease;}
.btn-sm:hover{filter:brightness(1.07);box-shadow:0 4px 11px rgba(20,45,100,.18);transform:translateY(-1px);}
.btn-sm:active{transform:translateY(1px);box-shadow:0 1px 2px rgba(20,45,100,.16);}
.btn-sm:focus-visible{outline:2px solid #8fb0ff;outline-offset:2px;}
.msg{background:rgba(29,158,117,.12);border:1px solid var(--acc);border-radius:8px;padding:12px;font-size:13px;color:var(--accs);margin-bottom:12px;display:none;}
.hint{font-size:12px;color:var(--muted);margin:4px 0 10px;line-height:1.5;}
.hint.warn{color:#e0a800;}
.seg{display:flex;gap:8px;margin-bottom:12px;flex-wrap:wrap;}
.seg-btn{flex:1;min-width:90px;background:var(--ibg);border:1px solid var(--ib);border-radius:12px;padding:11px 14px;font-size:13px;font-weight:600;color:var(--text);cursor:pointer;width:auto;transition:background .12s ease, border-color .12s ease, transform .12s ease;}
.seg-btn:hover{border-color:#8aa6e8;transform:translateY(-1px);}
.seg-btn:active{transform:translateY(1px);}
.seg-btn.active{background:var(--acc);color:#fff;border-color:var(--acc);}
.row2{display:flex;gap:10px;}.row2>div{flex:1;}
.lrow2{display:flex;align-items:center;gap:14px;background:var(--card);border:1px solid var(--border);border-radius:12px;padding:12px 16px;margin-bottom:10px;}
.usumg{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:14px;}
.usum{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:11px;}
.usum .n{font-size:20px;font-weight:800;}.usum .l{font-size:11px;color:#7a8398;margin-top:1px;}
.usum.g .n{color:#0F6E56;}.usum.b .n{color:#0C447C;}.usum.y .n{color:#8A6D1F;}
.uctrl{display:flex;gap:8px;margin-bottom:10px;}
.usel{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:8px 11px;color:var(--text);font-size:13px;}
.utabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px;}
.utab{padding:6px 12px;border-radius:99px;font-size:12px;font-weight:600;background:var(--card);border:1px solid var(--border);color:#7a8398;cursor:pointer;}
.utab.on{background:#2f63ee;border-color:#2f63ee;color:#fff;}
.lblbtn{padding:7px 11px;border-radius:9px;font-size:12.5px;font-weight:600;background:var(--card);border:1px solid var(--border);color:var(--text);cursor:pointer;}
.lblbtn.on{background:#2f63ee;border-color:#2f63ee;color:#fff;}
.udcell{background:#f4f7fc;border:1px solid var(--border);border-radius:10px;padding:9px 11px;}
.udk{font-size:10.5px;color:#8894ad;font-weight:700;text-transform:uppercase;letter-spacing:.03em;}
.udv{font-size:14px;font-weight:600;margin-top:2px;}
.lbrow{display:flex;align-items:center;gap:12px;padding:11px 14px;background:var(--card);border:1px solid var(--border);border-radius:12px;margin-bottom:7px;}
.lbr{font-size:16px;font-weight:800;min-width:28px;text-align:center;color:#8894ad;}
.lbn{flex:1;font-weight:600;}
.lbv{font-weight:800;color:#2f63ee;}
.chrow{display:flex;align-items:center;gap:11px;padding:12px 14px;background:var(--card);border:1px solid var(--border);border-radius:12px;margin-bottom:8px;cursor:pointer;}
.chav{width:40px;height:40px;border-radius:50%;background:#2f63ee;color:#fff;display:flex;align-items:center;justify-content:center;font-weight:800;flex:none;}
.chmid{flex:1;min-width:0;}
.chname{font-weight:600;}
.chlast{font-size:12px;color:#8894ad;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.chunread{background:#e42a3b;color:#fff;font-size:11px;font-weight:800;border-radius:99px;padding:2px 8px;flex:none;}
.chbub{max-width:78%;padding:8px 12px;border-radius:16px;margin-bottom:6px;font-size:14px;line-height:1.4;word-wrap:break-word;box-shadow:0 1px 1px rgba(0,0,0,.06);}
.chbub.in{background:#fff;color:#1a2233;border-bottom-left-radius:5px;align-self:flex-start;}
.chbub.out{background:#2f63ee;color:#fff;border-bottom-right-radius:5px;align-self:flex-end;}
.chat-time{font-size:10px;opacity:.6;display:block;margin-top:2px;text-align:right;}
.chat-hd{display:flex;align-items:center;gap:10px;padding:8px 2px 12px;border-bottom:1px solid var(--border);margin-bottom:0;}
.chat-back{background:rgba(47,99,238,.12);color:#2f63ee;border:none;width:38px;height:38px;border-radius:50%;font-size:19px;cursor:pointer;flex:none;}
.chat-hd-av{width:40px;height:40px;border-radius:50%;background:#2f63ee;color:#fff;display:flex;align-items:center;justify-content:center;font-weight:800;flex:none;}
.chat-hd-name{font-weight:700;font-size:16px;}
.chat-msgs{height:56vh;overflow-y:auto;padding:14px 10px;background:#e7ebf3;display:flex;flex-direction:column;}
.chat-inputbar{display:flex;align-items:center;gap:8px;padding:10px 2px 2px;}
.chat-inp{flex:1;border:1px solid var(--border);border-radius:22px;padding:12px 16px;font-size:14px;font-family:inherit;background:var(--card);color:var(--text);}
.chat-send{width:46px;height:46px;border-radius:50%;background:#2f63ee;color:#fff;border:none;font-size:17px;cursor:pointer;flex:none;display:flex;align-items:center;justify-content:center;}
.daybadge{width:40px;height:40px;border-radius:10px;background:rgba(29,158,117,.2);color:var(--accs);display:flex;align-items:center;justify-content:center;font-weight:600;flex-shrink:0;}
.chip{font-size:11px;padding:2px 8px;border-radius:7px;margin-right:4px;display:inline-block;margin-top:2px;}
.chip.on{background:rgba(29,158,117,.2);color:var(--accs);}
.chip.off{background:var(--soft);color:var(--muted);}
.seg2{display:inline-flex;border:1px solid var(--border);border-radius:9px;overflow:hidden;margin-bottom:14px;}
.seg2b{border:none;border-radius:0;padding:8px 22px;background:var(--ibg);color:var(--text);cursor:pointer;width:auto;}
.seg2b.on{background:var(--acc);color:#fff;}
.seg2b.on[data-lv="A1"]{background:#1f54e0;}
.seg2b.on[data-lv="B1"]{background:#e42a3b;}
#lessonList{--lacc:#1f54e0;--lacc-d:#16308f;--lacc-soft:#e8eefc;}
.lweek{margin-bottom:22px;}
.lwh{display:flex;align-items:center;gap:10px;margin-bottom:11px;}
.lwn{font-size:12.5px;font-weight:800;color:var(--lacc);letter-spacing:.04em;text-transform:uppercase;}
.lwl{flex:1;height:1px;background:var(--border);}
.lwc{font-size:11px;color:#9aa3b5;font-weight:600;}
.lgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:10px;}
.ltile{background:var(--card);border:1px solid var(--border);border-radius:14px;padding:13px;display:flex;flex-direction:column;min-height:150px;}
.ltnum{width:34px;height:34px;border-radius:9px;background:var(--lacc-soft);color:var(--lacc);font-weight:800;font-size:15px;display:flex;align-items:center;justify-content:center;margin-bottom:9px;}
.ltt{font-size:13px;font-weight:700;line-height:1.32;margin-bottom:9px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:34px;}
.ltm{display:flex;flex-wrap:wrap;gap:5px;margin-bottom:11px;}
.lmc{font-size:10.5px;font-weight:600;border-radius:6px;padding:3px 7px;background:var(--lacc-soft);color:var(--lacc-d);}
.lmc.off{background:var(--ibg);color:#aab2c2;}
.lmc.ok{background:#e7f6ee;color:#1e8a55;}
.ltedit{margin-top:auto;border:none;background:var(--lacc);color:#fff;font-size:12.5px;font-weight:700;padding:8px;border-radius:9px;cursor:pointer;text-align:center;text-decoration:none;display:block;}
.ftab.on-a1{background:#1f54e0;color:#fff;}
.ftab.on-b1{background:#e42a3b;color:#fff;}
#filesGrid{--facc:#1f54e0;--facc-soft:#e8eefc;display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:8px;}
.ftile{background:var(--card);border:1px solid var(--border);border-radius:11px;padding:10px;display:flex;flex-direction:column;}
.ftnum{font-weight:800;font-size:13px;color:var(--facc);margin-bottom:4px;}
.ftname{font-size:11px;color:#9aa3b5;margin-bottom:9px;word-break:break-word;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:28px;}
.ftbtns{display:flex;gap:6px;margin-top:auto;}
.ftview{flex:1;text-align:center;font-size:11px;font-weight:700;padding:6px;border-radius:8px;background:var(--facc-soft);color:var(--facc);text-decoration:none;}
.ftdel{border:none;background:var(--ibg);color:#c0392b;border-radius:8px;padding:6px 9px;cursor:pointer;font-size:12px;}
.sec{font-size:11px;font-weight:500;padding:2px 8px;border-radius:6px;margin-right:4px;display:inline-block;margin-top:2px;}
.sec.on{background:rgba(29,158,117,.2);color:var(--accs);}
.sec.off{background:var(--soft);color:var(--muted);}
.st{font-size:11px;font-weight:600;padding:3px 10px;border-radius:7px;white-space:nowrap;}
.acc-tog{display:flex;justify-content:space-between;align-items:center;padding:9px 0;border-bottom:1px solid var(--soft);}
.acc-r{display:flex;align-items:center;gap:8px;margin-bottom:8px;}
.accrow{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 14px;border-bottom:1px solid var(--soft);font-size:14px;cursor:pointer;}
.accrow.last{border-bottom:none;}
.accbox{width:20px!important;height:20px;flex:none;margin:0;accent-color:var(--acc);cursor:pointer;}
.accdate{width:auto!important;max-width:150px;padding:6px 8px;font-size:13px;margin:0;}
.vcard{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:12px 14px;margin-bottom:12px;}
.vcard input{margin-bottom:8px;}
.vrow{display:flex;gap:6px;align-items:center;flex-wrap:wrap;}
.burger{display:none;}
@media(max-width:760px){
  body{flex-direction:column;}
  .sidebar{position:fixed;left:-260px;top:0;z-index:50;transition:left .2s;box-shadow:0 0 40px rgba(0,0,0,.4);}
  .sidebar.open{left:0;}
  .main{padding:16px;max-width:100%;}
  .topbar{display:flex;align-items:center;justify-content:space-between;margin-bottom:14px;}
  .burger{display:block;background:var(--card);border:1px solid var(--border);border-radius:8px;padding:8px 12px;color:var(--text);font-size:18px;cursor:pointer;width:auto;}
  /* --- telefonda qulaylik --- */
  html,body{max-width:100%;overflow-x:hidden;}
  .topbar{position:sticky;top:0;z-index:40;background:var(--bg);padding:8px 0;margin:-8px 0 12px;}
  h1{font-size:19px;margin-bottom:14px;}
  .section{padding:14px;border-radius:14px;margin-bottom:14px;}
  .card{padding:13px;}
  .cards{grid-template-columns:repeat(auto-fit,minmax(132px,1fr));gap:9px;}
  /* iOS fokusda sahifani kattalashtirib yubormasligi uchun 16px */
  input,select,textarea{font-size:16px;padding:12px;border-radius:10px;}
  /* barmoq uchun yetarli baland tugmalar */
  button,.icon-btn,.btn-sm,.nav-item,.jr-tab{min-height:44px;}
  button.act{padding:15px 20px;font-size:16px;border-radius:14px;}
  .icon-btn,.btn-sm{padding:11px 14px;font-size:14px;}
  /* keng jadvallar sahifani cho'zmasin — o'z ichida suriladi */
  .section,.card,.panel>div{max-width:100%;}
  .tbl-scroll,.section>table,.card>table{display:block;overflow-x:auto;-webkit-overflow-scrolling:touch;white-space:nowrap;}
  .two,.jr-r3{flex-direction:column;}
  .two>div,.jr-r3>div{width:100%;flex:1 1 auto;}
  /* modal — butun ekranni egallasin */
  #accModal,#userModal{padding:0 !important;align-items:stretch !important;}
  #accModal>div,#userModal>div{max-width:100% !important;max-height:100vh !important;height:100vh;border-radius:0 !important;border:none !important;}
}
/* ---- jurnal ---- */
.jr-r3{display:flex;flex-wrap:wrap;gap:12px;}
.jr-r3>div{flex:1 1 200px;min-width:0;}
.jr-sum{background:var(--soft);border-radius:11px;padding:9px 13px;font-size:13px;margin-bottom:10px;}
.jr-wrap{display:flex;gap:22px;align-items:flex-start;}
.jr-tabs{flex:0 0 214px;width:214px;display:flex;flex-direction:column;gap:3px;margin:0;}
.jr-ttl{font-size:10.5px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);padding:0 12px 8px;}
#jr-body{flex:1;min-width:0;}
.jr-tab{border:1px solid transparent;background:transparent;color:var(--muted);border-radius:10px;padding:10px 13px;font-size:13px;font-weight:600;cursor:pointer;font-family:inherit;text-align:left;width:100%;}
.jr-tab:hover{background:var(--card);}
.jr-tab.on{background:var(--card);border-color:#cfdcf7;color:#2f63ee;font-weight:750;}
@media(max-width:900px){.jr-wrap{flex-direction:column;}.jr-tabs{flex:none;width:100%;flex-direction:row;flex-wrap:wrap;margin-bottom:12px;}.jr-tabs .jr-tab{width:auto;}.jr-ttl{display:none;}}
.jr-kur{border-top:1px solid var(--border);padding:12px 0;}
.jr-kur:first-of-type{border-top:0;}
.jr-gr{display:flex;align-items:center;gap:12px;padding:8px 0 8px 48px;flex-wrap:wrap;}
.jr-money{font-weight:800;font-size:14.5px;white-space:nowrap;}
.jr-red{color:#d43a3a;}
.jr-inp{width:120px;padding:9px 11px;border-radius:10px;border:1px solid var(--border);background:var(--card);color:var(--text);font:inherit;font-size:13px;}
.jb{display:inline-block;padding:8px 14px;border-radius:11px;background:var(--card);border:1px solid var(--border);color:var(--text);font-size:12.5px;font-weight:650;cursor:pointer;font-family:inherit;}
.jb:hover{filter:brightness(1.08);}
.jb.on{background:#2f63ee;border-color:#2f63ee;color:#fff;}
.jr-stats{display:flex;flex-wrap:wrap;gap:10px;margin-bottom:14px;}
.jr-st{flex:1 1 140px;min-width:0;background:var(--card);border:1px solid var(--border);border-radius:14px;padding:13px 15px;}
.jr-stv{font-size:20px;font-weight:800;line-height:1.1;}
.jr-stt{font-size:11.5px;color:var(--muted);margin-top:3px;}
.jr-av{width:40px;height:40px;flex:0 0 40px;border-radius:13px;background:#e8eefc;color:#1f54e0;font-size:15px;font-weight:800;display:flex;align-items:center;justify-content:center;}
.jr-av.sm{width:32px;height:32px;flex:0 0 32px;border-radius:11px;font-size:13px;}
.jr-ava{width:28px;height:28px;border-radius:50%;background:#e8eefc;color:#1f54e0;border:2px solid var(--card);font-size:11px;font-weight:800;display:inline-flex;align-items:center;justify-content:center;}
.jr-tw{overflow-x:auto;-webkit-overflow-scrolling:touch;}
@media(max-width:760px){
  .jr-wrap{gap:0;}
  .jr-tabs{flex-direction:row;flex-wrap:nowrap;overflow-x:auto;-webkit-overflow-scrolling:touch;
    gap:6px;padding-bottom:6px;margin-bottom:12px;scrollbar-width:none;}
  .jr-tabs::-webkit-scrollbar{display:none;}
  .jr-tabs .jr-tab{width:auto;white-space:nowrap;border:1px solid var(--border);border-radius:999px;
    padding:9px 14px;font-size:12.5px;}
  .jr-tabs .jr-tab.on{background:#2f63ee;border-color:#2f63ee;color:#fff;}
  .jr-ttl{display:none;}
  .jr-st{flex:1 1 calc(50% - 5px);}
  .jr-row{flex-wrap:wrap;}
  .row2{flex-direction:column;}
  .jr-cols{flex-direction:column;}
  .jr-c1,.jr-c2{flex:1 1 auto;width:100%;}
  .section{padding:14px;}
  .jr-gr{padding-left:0;}
}
.jr-t{width:100%;border-collapse:collapse;font-size:13px;}
.jr-t th{text-align:left;font-size:10.5px;font-weight:800;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;padding:6px 8px;white-space:nowrap;}
.jr-t td{padding:9px 8px;border-top:1px solid var(--border);vertical-align:middle;}
.jr-t th.c,.jr-t td.c{text-align:center;}
.jr-t td.r{text-align:right;}
.jr-t.att td{padding:4px 2px;}
.jr-cell{display:inline-block;width:22px;height:22px;line-height:22px;border-radius:6px;background:var(--border);font-size:10px;font-weight:800;color:var(--muted);text-align:center;}
.jr-cell.done{background:#25c274;color:#fff;}
.jr-cell.late{background:#f0a922;color:#fff;}
.jr-cell.miss{background:#c0392b;color:#fff;}
.jr-row{display:flex;gap:11px;align-items:center;padding:10px 0;border-top:1px solid var(--border);}
.jr-row:first-child{border-top:none;}
.jr-pill{display:inline-block;background:#e8eefc;color:#1f54e0;border-radius:999px;padding:6px 12px;font-size:12px;font-weight:650;cursor:pointer;}
.jr-slot{display:inline-block;background:#e8eefc;color:#1f54e0;border-radius:8px;padding:4px 8px;font-size:11px;font-weight:700;}
.jr-week{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:8px;}
.jr-day{background:var(--card);border:1px solid var(--border);border-radius:13px;padding:9px 8px;min-height:190px;}
.jr-day.today{border-color:#2f63ee;background:rgba(47,99,238,.09);}
.jr-dh{font-size:12px;margin-bottom:8px;}
.jr-ev{background:var(--bg);border-left:3px solid #1f54e0;border-radius:0 9px 9px 0;padding:7px 8px;margin-bottom:5px;cursor:pointer;}
.jr-ev.s{border-left-color:#8b5cf6;}
.jr-k{font-size:9px;font-weight:800;background:#e8eefc;color:#1f54e0;border-radius:999px;padding:1px 5px;}
.jr-cols{display:flex;flex-wrap:wrap;gap:12px;align-items:flex-start;}
.jr-c1{flex:3 1 420px;min-width:0;}
.jr-c2{flex:2 1 280px;min-width:0;}
.jr-g{padding:14px 16px;}
@media(max-width:900px){.jr-week{grid-template-columns:repeat(2,minmax(0,1fr));}}
</style></head><body>
<script>(function(){var t='dark';try{t=localStorage.getItem('admin_theme')||'dark';}catch(e){}if(t==='light')document.body.classList.add('light');
var n='0';try{n=localStorage.getItem('admin_nav')||'0';}catch(e){}if(n==='1')document.body.classList.add('navhid');})();
function togNav(){var b=document.body;b.classList.toggle('navhid');
  var on=b.classList.contains('navhid');
  try{localStorage.setItem('admin_nav',on?'1':'0');}catch(e){}
  var t=document.getElementById('navtog');
  if(t){t.innerHTML=on?'\u00bb':'\u00ab';t.title=on?'Menyuni ochish':'Menyuni yashirish';
    t.setAttribute('aria-label',t.title);}}
document.addEventListener('DOMContentLoaded',function(){
  var t=document.getElementById('navtog');
  if(t&&document.body.classList.contains('navhid')){t.innerHTML='\u00bb';t.title='Menyuni ochish';
    t.setAttribute('aria-label',t.title);}});</script>

<button class="navtog" id="navtog" onclick="togNav()" title="Menyuni yashirish" aria-label="Menyuni yashirish">&#171;</button>
<div class="sidebar" id="sidebar">
  <div class="brand">Zamira Russian</div>
  <div class="brand-sub">Adminka</div>
  <button class="nav-item active" data-panel="dash" onclick="nav(this)">📊 Bosh sahifa</button>
  <button class="nav-item" data-panel="lessons" onclick="nav(this)">📚 Darslar</button>
  <button class="nav-item" data-panel="videos" onclick="nav(this)">🎬 Video kurslar</button>
  <button class="nav-item" onclick="location.href='/admin/urok'">📘 Urok mashqlari</button>
  <button class="nav-item" onclick="location.href='/admin/javoblar'">📝 O'quvchi javoblari</button>
  <button class="nav-item" data-owner="1" data-panel="users" onclick="nav(this)">👥 Foydalanuvchilar</button>
  <button class="nav-item" data-owner="1" data-panel="broadcast" onclick="nav(this)">✉️ Xabar yuborish</button>
  <button class="nav-item" data-owner="1" data-panel="leaderboard" onclick="nav(this)">🏆 Reyting</button>
  <button class="nav-item" data-owner="1" data-panel="chat" onclick="nav(this);loadChatList();">💬 Chat</button>
  <button class="nav-item" data-jur="1" data-panel="jurnal" onclick="nav(this);loadJurnal();">📋 Jurnal</button>
  <button class="nav-item" data-owner="1" data-panel="segments" onclick="nav(this);loadSegments();">📨 Eslatmalar</button>
  <button class="nav-item" data-owner="1" data-panel="ui" onclick="nav(this)">🎨 Interfeys matnlari</button>
  <button class="nav-item" data-owner="1" data-panel="admins" onclick="nav(this)">🛡️ Kuratorlar va adminlar</button>
  <button class="nav-item" data-owner="1" data-panel="settings" onclick="nav(this)">⚙️ Sozlamalar</button>
  <div class="side-bottom">
    <button class="nav-item" onclick="toggleTheme()" id="themeBtn">🌙 Qora fon</button>
    <button class="nav-item" onclick="location.href='/admin/logout'">🚪 Chiqish</button>
  </div>
</div>

<div class="main">
  <div class="topbar"><button class="burger" onclick="document.getElementById('sidebar').classList.toggle('open')">☰</button><b>Zamira Russian</b></div>

  <div class="panel active" id="p-dash">
    <h1>Bosh sahifa</h1>
    <div class="cards">
      <div class="card"><div class="num">""" + str(stats['total']) + """</div><div class="label">Jami foydalanuvchi</div></div>
      <div class="card"><div class="num">""" + str(stats['active_today']) + """</div><div class="label">Bugun faol</div></div>
      <div class="card"><div class="num">""" + str(len(content)) + """</div><div class="label">Jami darslar</div></div>
    </div>
  </div>

  <div class="panel" id="p-lessons">
    <style>
    .lw{display:flex;flex-wrap:wrap;gap:14px;align-items:flex-start;}
    .lw-left{flex:0 0 300px;max-width:100%;}
    .lw-right{flex:999 1 420px;min-width:0;}
    /* kunlar ro'yxati o'z ichida scroll bo'ladi — o'ng panel pastga ketib qolmaydi */
    #lsList{max-height:60vh;overflow-y:auto;overscroll-behavior:contain;padding-right:4px;}
    /* tor ekranda (iPad, telefon) avval tanlangan kun va PDF yuklash chiqadi */
    @media (max-width:900px){
      .lw-left{flex:1 1 100%;order:2;}
      .lw-right{flex:1 1 100%;order:1;}
      #lsList{max-height:46vh;}
    }
    .lv-seg{display:flex;background:rgba(128,140,170,.14);border-radius:10px;padding:3px;gap:3px;margin-bottom:10px;}
    .lv-seg button{flex:1;border:0;cursor:pointer;padding:10px 0;border-radius:11px;font-size:13px;font-weight:700;
      background:transparent;color:inherit;opacity:.6;font-family:inherit;box-shadow:none;
      transition:background .14s ease, opacity .14s ease, box-shadow .14s ease;}
    .lv-seg button:hover{opacity:.9;box-shadow:none;transform:none;filter:none;}
    .lv-seg button.on{background:#1f54e0;color:#fff;opacity:1;
      box-shadow:0 2px 7px rgba(31,84,224,.32), inset 0 1px 0 rgba(255,255,255,.16);}
    .dq{width:100%;box-sizing:border-box;border:1.5px solid var(--border);border-radius:12px;padding:10px 13px;
      font-size:13px;font-family:inherit;margin-bottom:10px;background:var(--ibg);color:var(--text);
      transition:border-color .14s ease, box-shadow .14s ease;}
    .dq:focus{outline:0;border-color:#1f54e0;box-shadow:0 0 0 3px rgba(31,84,224,.14);}
    .dgrp{font-size:10.5px;font-weight:800;opacity:.5;text-transform:uppercase;letter-spacing:.06em;padding:11px 6px 5px;}
    .drow{width:100%;text-align:left;cursor:pointer;border:0;border-left:3px solid transparent;background:transparent;
      border-radius:0 12px 12px 0;padding:10px 12px;margin-bottom:3px;display:flex;align-items:center;gap:10px;
      font-family:inherit;color:inherit;box-shadow:none;
      transition:background .14s ease, border-color .14s ease;}
    .drow:hover{background:rgba(128,140,170,.1);box-shadow:none;transform:none;filter:none;}
    .drow:active{transform:none;}
    .drow.on{background:rgba(31,84,224,.13);border-left-color:#1f54e0;}
    .drow .dn{font-size:13px;font-weight:800;width:54px;flex:0 0 54px;}
    .drow .dmid{flex:1;min-width:0;}
    .drow .dk{display:block;font-size:11.5px;opacity:.65;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
    .dbar{display:block;height:4px;border-radius:3px;background:rgba(128,140,170,.22);margin-top:5px;}
    .dbar i{display:block;height:4px;border-radius:3px;transition:width .3s ease;}
    .dpct{font-size:11px;font-weight:800;width:36px;text-align:right;flex:0 0 36px;}
    .dchips{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0 16px;}
    .dchip{font-size:12px;font-weight:650;padding:7px 13px;border-radius:999px;}
    .dsec{display:flex;align-items:center;gap:11px;padding:12px 14px;border-radius:14px;
      background:rgba(128,140,170,.09);margin-bottom:8px;
      transition:background .14s ease;}
    .dsec:hover{background:rgba(128,140,170,.14);}
    .dsec b{font-size:13px;}
    .dsec s{display:block;font-size:11.5px;opacity:.6;text-decoration:none;margin-top:1px;}
    .ddot{width:9px;height:9px;border-radius:50%;flex:0 0 9px;}
    .dhead{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin-bottom:3px;}
    </style>

    <h1>Darslar</h1>
    <div class="lw">

      <div class="lw-left section" style="margin:0;padding:14px;">
        <div class="lv-seg">
          <button id="lvA1" class="on" onclick="lsLevel('A1')">A1–A2</button>
          <button id="lvB1" onclick="lsLevel('B1')">B1–B2</button>
        </div>
        <label for="lsq" style="position:absolute;left:-9999px">Kun qidirish</label>
        <input id="lsq" class="dq" type="search" placeholder="Kun yoki mavzu…" oninput="lsRender()">
        <div id="lsList"><div class="hint" style="padding:14px 6px;">Yuklanmoqda…</div></div>
      </div>

      <div class="lw-right">
        <div class="section" style="margin:0 0 12px;">
          <div class="dhead">
            <h2 id="dTitle" style="margin:0;">Kun tanlang</h2>
            <span id="dKind" class="hint" style="font-weight:700;"></span>
            <div style="margin-left:auto;display:flex;gap:8px;">
              <button class="btn-sm" id="dOpen" onclick="lsOpen()">Tahrirlash</button>
            </div>
          </div>
          <div class="hint" id="dSub" style="margin-bottom:4px;"></div>
          <div class="dchips" id="dChips"></div>
          <div id="dSecs"></div>
        </div>

        <div class="section" style="margin:0 0 12px;">
          <h2>🤖 PDF dan to'ldirish</h2>""" + ai_warn + """
          <div class="row2">
            <div><label>Daraja</label><select id="ai_l"><option selected>A1</option><option>B1</option></select></div>
            <div style="max-width:90px"><label>Kun</label><input type="number" id="ai_d" min="1" value="1"></div>
          </div>
          <label>PDF fayl</label><input type="file" id="ai_f" accept="application/pdf" onchange="aiFill()">
          <button class="act" id="aiBtn" onclick="aiFill()">🤖 To'ldirish</button>
          <div class="hint" style="margin-top:6px;">PDF tanlaganingizda AI o'zi boshlaydi. Mashqlar avtomatik saqlanadi, kontentni esa ko'rib chiqib «Saqlash» ni bosasiz.</div>
          <button class="btn-sm" id="aiCancel" onclick="aiCancel()" style="display:none;">Bekor qilish</button>
          <div id="aiWarn" class="hint" style="margin-top:10px;display:none;"></div>
        </div>

        <div class="section" style="margin:0;">
          <h2>📎 Yuklangan PDF fayllar</h2>
          <div style="display:flex;gap:8px;margin:8px 0;">
            <button class="btn-sm ftab" id="ftab-A1" onclick="fileTab('A1')">A1 (""" + str(n_a1) + """)</button>
            <button class="btn-sm ftab" id="ftab-B1" onclick="fileTab('B1')">B1 (""" + str(n_b1) + """)</button>
          </div>
          """ + rows_files + """
        </div>
      </div>
    </div>
  </div>

  <div class="panel" id="p-videos">
    <h1>Video kurslar</h1>
    <div id="vm" class="msg">Saqlandi!</div>
    <div class="seg2"><button class="seg2b on" data-vsec="talaffuz" onclick="vTab(this)">Talaffuz</button><button class="seg2b" data-vsec="fundament" onclick="vTab(this)">Fundament</button><button class="seg2b" data-vsec="taqlid_a1" onclick="vTab(this)">Taqlid A1&mdash;A2</button><button class="seg2b" data-vsec="taqlid_b1" onclick="vTab(this)">Taqlid B1&mdash;B2</button></div>
    <div class="hint">YouTube havola va PDF vazifa qo'shing. Tartibni o'zgartirsangiz, <b>Saqlash</b>ni bosing.</div>
    <div id="videoList"></div>
    <button class="act" onclick="vAdd()">+ Yangi dars qo'shish</button>
    <button class="act" style="background:#1D9E75;color:#fff;" onclick="vSave()">💾 Saqlash</button>
  </div>

  <div class="panel" id="p-users">
    <h1>Foydalanuvchilar</h1>
    <div style="display:flex;align-items:center;gap:8px;background:var(--card);border:1px solid var(--border);border-radius:10px;padding:9px 12px;margin-bottom:14px;">
      🔍 <input oninput="userSearch(this.value)" placeholder="Ism, @username yoki ID bo'yicha qidirish" style="border:none;flex:1;background:transparent;padding:2px;">
    </div>
    """ + users_controls + """<div id="ulist">""" + rows_users + """</div>
    <div id="userModal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:60;align-items:center;justify-content:center;padding:16px;">
      <div style="background:var(--card);border-radius:16px;padding:20px;max-width:420px;width:100%;max-height:90vh;overflow:auto;">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;">
          <div style="font-size:18px;font-weight:800;" id="ud-name">—</div>
          <button onclick="document.getElementById('userModal').style.display='none'" style="background:none;border:none;font-size:22px;cursor:pointer;color:#8894ad;">×</button>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:9px;margin-bottom:16px;">
          <div class="udcell"><div class="udk">ID</div><div class="udv" id="ud-id">—</div></div>
          <div class="udcell"><div class="udk">Holat</div><div class="udv" id="ud-status">—</div></div>
          <div class="udcell"><div class="udk">Shug'ullanadi</div><div class="udv" id="ud-since">—</div></div>
          <div class="udcell"><div class="udk">Streak</div><div class="udv" id="ud-streak">—</div></div>
          <div class="udcell"><div class="udk">Ilovada</div><div class="udv" id="ud-appday">—</div></div>
          <div class="udcell" style="grid-column:1/3;"><div class="udk">Ruxsat (darslar)</div><div class="udv" id="ud-secs">—</div></div>
        </div>
        <button onclick="goToChat()" style="width:100%;padding:11px;border:none;border-radius:11px;background:#0e8a73;color:#fff;font-size:14px;font-weight:700;cursor:pointer;margin-bottom:14px;">💬 Chatga o'tish</button>
        <div class="udk" style="margin-bottom:6px;">SHAXSIY XABAR</div>
        <textarea id="ud-msg" style="width:100%;min-height:90px;border:1px solid var(--border);border-radius:10px;padding:10px;font-size:14px;font-family:inherit;resize:vertical;" placeholder="Xabar matni..."></textarea>
        <button id="ud-send" onclick="sendPersonal()" style="width:100%;margin-top:10px;padding:12px;border:none;border-radius:11px;background:#2f63ee;color:#fff;font-size:15px;font-weight:700;cursor:pointer;">✉️ Xabar yuborish</button>
        <div style="margin-top:14px;border-top:1px solid var(--border);padding-top:14px;">
          <div class="udk" style="margin-bottom:7px;">MEDIA YUBORISH (yuqoridagi matn izoh bo'ladi)</div>
          <select id="ud-mtype" style="width:100%;border:1px solid var(--border);border-radius:10px;padding:9px 11px;font-size:14px;margin-bottom:8px;">
            <option value="photo">🖼 Rasm</option>
            <option value="video">🎬 Katta video</option>
            <option value="audio">🎵 Audio</option>
            <option value="video_note">⭕ Dumaloq video</option>
          </select>
          <input type="file" id="ud-mfile" style="width:100%;font-size:13px;margin-bottom:8px;">
          <button id="ud-msend" onclick="sendPersonalMedia()" style="width:100%;padding:11px;border:none;border-radius:11px;background:#0e8a73;color:#fff;font-size:14px;font-weight:700;cursor:pointer;">📎 Media yuborish</button>
        </div>
      </div>
    </div>
    <div id="accModal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:60;align-items:center;justify-content:center;padding:16px;">
      <div style="background:var(--card);border:1px solid var(--border);border-radius:18px;max-width:430px;width:100%;max-height:92vh;overflow-y:auto;-webkit-overflow-scrolling:touch;">
        <div style="padding:14px 20px 14px;border-bottom:1px solid var(--soft);display:flex;align-items:center;gap:12px;position:sticky;top:0;background:var(--card);z-index:2;">
          <button onclick="closeAccess()" aria-label="Orqaga" style="flex-shrink:0;width:38px;height:38px;border:1px solid var(--border);background:var(--card);color:var(--text);border-radius:11px;font-size:19px;line-height:1;cursor:pointer;">&#8592;</button>
          <div style="min-width:0;flex:1;">
            <div id="acc-name" style="font-weight:600;font-size:17px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"></div>
            <div id="acc-id" class="muted" style="font-size:12px;margin-top:2px;"></div>
          </div>
        </div>
        <div style="padding:16px 20px;">
          <div class="muted" style="font-size:11px;letter-spacing:.05em;font-weight:600;margin-bottom:8px;">BO'LIMLAR — qaysi kurslar ochiq</div>
          <div style="border:1px solid var(--border);border-radius:12px;overflow:hidden;margin-bottom:18px;">
            <label class="accrow"><span>🗣️ Talaffuz</span><input type="checkbox" id="acc-talaffuz" class="accbox"></label>
            <label class="accrow"><span>🏛️ Fundament</span><input type="checkbox" id="acc-fundament" class="accbox"></label>
            <label class="accrow"><span>🟢 A1 — A2</span><input type="checkbox" id="acc-a1" class="accbox"></label>
            <label class="accrow"><span>🔵 B1 — B2</span><input type="checkbox" id="acc-b1" class="accbox"></label>
            <label class="accrow last"><span>🎓 Ustoz bilan imtihon</span><input type="checkbox" id="acc-ustoz_imtihon" class="accbox"></label>
          </div>
          <div class="muted" style="font-size:11px;letter-spacing:.05em;font-weight:600;margin:0 0 8px;">BELGI</div>
          <div id="acc-labels" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:18px;">
            <button type="button" class="lblbtn on" data-lbl="" onclick="pickLabel(this)">— Yo'q</button>
            <button type="button" class="lblbtn" data-lbl="free" onclick="pickLabel(this)">🎁 Bepul</button>
            <button type="button" class="lblbtn" data-lbl="old" onclick="pickLabel(this)">🔵 Eski</button>
            <button type="button" class="lblbtn" data-lbl="vip" onclick="pickLabel(this)">⭐ VIP</button>
            <button type="button" class="lblbtn" data-lbl="kurator" onclick="pickLabel(this)">🎓 Kurator bilan</button>
          </div>
          <div style="border:1px solid var(--border);border-radius:12px;padding:12px;margin-bottom:14px;">
            <div class="muted" style="font-size:11px;font-weight:600;margin-bottom:8px;">🎓 USTOZ BILAN DARS (ixtiyoriy)</div>
            <input id="acc-curator" placeholder="Ustoz ismi" style="width:100%;padding:9px;border:1px solid var(--border);border-radius:8px;margin-bottom:8px;font-family:inherit;font-size:13px;background:var(--card);color:var(--text);">
            <div style="font-size:11px;color:#8894ad;margin-bottom:5px;">Dars kunlari:</div>
            <div id="acc-days" style="display:flex;gap:5px;margin-bottom:8px;flex-wrap:wrap;">
              <label style="font-size:12px;display:flex;align-items:center;gap:3px;cursor:pointer;"><input type="checkbox" value="1"> Du</label>
              <label style="font-size:12px;display:flex;align-items:center;gap:3px;cursor:pointer;"><input type="checkbox" value="2"> Se</label>
              <label style="font-size:12px;display:flex;align-items:center;gap:3px;cursor:pointer;"><input type="checkbox" value="3"> Cho</label>
              <label style="font-size:12px;display:flex;align-items:center;gap:3px;cursor:pointer;"><input type="checkbox" value="4"> Pa</label>
              <label style="font-size:12px;display:flex;align-items:center;gap:3px;cursor:pointer;"><input type="checkbox" value="5"> Ju</label>
              <label style="font-size:12px;display:flex;align-items:center;gap:3px;cursor:pointer;"><input type="checkbox" value="6"> Sh</label>
              <label style="font-size:12px;display:flex;align-items:center;gap:3px;cursor:pointer;"><input type="checkbox" value="7"> Ya</label>
            </div>
            <div style="font-size:11px;color:#8894ad;margin-bottom:5px;">Soat:</div>
            <input id="acc-time" type="time" style="padding:9px;border:1px solid var(--border);border-radius:8px;font-family:inherit;font-size:13px;background:var(--card);color:var(--text);">
          </div>
          <label style="display:flex;align-items:center;gap:8px;font-size:13px;margin-bottom:16px;cursor:pointer;"><input type="checkbox" id="acc-notify" checked> ✉️ Tabrik xabarini yuborish</label>
          <div class="muted" style="font-size:11px;letter-spacing:.05em;font-weight:600;margin-bottom:8px;">MUDDAT</div>
          <div style="border:1px solid var(--border);border-radius:12px;overflow:hidden;">
            <label class="accrow"><span>🆓 Trial — """ + str(trial_days()) + """ kun bepul</span><input type="radio" name="accmode" value="trial" class="accbox"></label>
            <label class="accrow"><span style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">📅 Sana gacha <input type="date" id="acc-until" class="accdate" onclick="document.querySelector('input[name=accmode][value=dated]').checked=true;"></span><input type="radio" name="accmode" value="dated" class="accbox"></label>
            <label class="accrow"><span>♾️ Doimiy (muddatsiz)</span><input type="radio" name="accmode" value="permanent" class="accbox"></label>
            <label class="accrow last"><span style="color:#c0392b;font-weight:500;">🔒 Dostup yo'q — hammasi yopiq</span><input type="radio" name="accmode" value="none" class="accbox"></label>
          </div>
          <div class="muted" style="font-size:11px;letter-spacing:.05em;font-weight:600;margin:18px 0 8px;">KUNLAR OCHILISHI</div>
          <div style="border:1px solid var(--border);border-radius:12px;padding:12px;">
            <div id="acc-drip-lbl" style="font-size:13px;margin-bottom:10px;"></div>
            <button class="btn-sm" id="acc-drip-btn" style="width:100%;" onclick="toggleUserDrip()"></button>
            <div class="muted" style="font-size:11px;margin-top:8px;">Cheklovsiz qilsangiz bu odamga ilovadagi hamma kun birdan ochiladi —
            eski yoki VIP oquvchilar uchun. Mashqlari va reytingi saqlanib qoladi.</div>
          </div>
        </div>
        <div style="display:flex;gap:8px;padding:0 20px 18px;position:sticky;bottom:0;background:var(--card);padding-top:10px;">
          <button class="act" style="flex:1;margin:0;" onclick="saveAccess()">💾 Saqlash</button>
          <button class="btn-sm" style="border-color:#e4a6a6;color:#c0392b;" onclick="blockUser()">🚫 Blok</button>
        </div>
      </div>
    </div>
  </div>

  <div class="panel" id="p-leaderboard">
    <h1>🏆 Reyting — eng faol o'quvchilar</h1>
    <div class="seg" style="margin-bottom:14px;">
      <button class="seg-btn active" onclick="lbTab('weekly',this)">💪 Mashqlar (shu hafta)</button>
      <button class="seg-btn" onclick="lbTab('streak',this)">🔥 Streak</button>
    </div>
    <div id="lb-weekly">""" + lb_weekly + """</div>
    <div id="lb-streak" style="display:none">""" + lb_streak + """</div>
  </div>
  <div class="panel" id="p-chat">
    <h1>💬 O'quvchilar bilan chat</h1>
    <div id="chat-list-view">
      <div class="hint" style="margin-bottom:10px;">Xabar yozgan o'quvchilar. Bosib javob bering. (Har 15 soniyada yangilanadi)</div>
      <div id="chat-list"><div class="muted" style="padding:10px">Yuklanmoqda...</div></div>
    </div>
    <div id="chat-thread-view" style="display:none;">
      <div class="chat-hd">
        <button class="chat-back" onclick="backToChatList()">←</button>
        <div class="chat-hd-av" id="chat-hd-av">—</div>
        <div class="chat-hd-name" id="chat-title">—</div>
      </div>
      <div id="chat-thread" class="chat-msgs"></div>
      <div class="chat-inputbar">
        <input id="chat-reply" class="chat-inp" placeholder="Xabar yozing..." onkeydown="if(event.key==='Enter')sendChatReply()">
        <button class="chat-send" onclick="sendChatReply()">➤</button>
      </div>
    </div>
  </div>
  <div class="panel" id="p-jurnal">
    <h1>📋 O'quvchilar jurnali</h1>
    <div class="jr-wrap">
    <div class="jr-tabs" id="jr-tabs">
      <div class="jr-ttl">Bo'limlar</div>
      <button class="jr-tab on" data-jt="dash" onclick="jrTab('dash')">Umumiy</button>
      <button class="jr-tab" data-jt="kur" onclick="jrTab('kur')">Kuratorlar</button>
      <button class="jr-tab" data-jt="over" onclick="jrTab('over')">O'quvchilar</button>
      <button class="jr-tab" data-jt="groups" onclick="jrTab('groups')">Guruhlar</button>
      <button class="jr-tab" data-jt="cal" onclick="jrTab('cal')">Kalendar</button>
      <button class="jr-tab" data-jt="map" onclick="jrTab('map')">Mashqlar xaritasi</button>
      <button class="jr-tab" data-jt="att" onclick="jrTab('att')">Davomat</button>
      <button class="jr-tab" data-jt="pay" onclick="jrTab('pay')">To'lov va holat</button>
      <button class="jr-tab" data-jt="sal" onclick="jrTab('sal')">Kurator hisobi</button>
    </div>
    <div id="jr-body"><div class="muted" style="padding:14px">Yuklanmoqda…</div></div>
    </div>
  </div>
  <div class="panel" id="p-broadcast">
    <h1>Xabar yuborish (hammaga)</h1>
    <div class="section" style="margin-bottom:16px;">
      <div style="font-weight:800;font-size:15px;margin-bottom:4px;">🎉 Tabrik xabari (dostup berilganda)</div>
      <div class="hint" style="margin-bottom:10px;">Dostup berilganda avtomatik yuboriladi (modaldagi belgi yoqiq bo'lsa). Matn + ixtiyoriy media (rasm/video/audio).</div>
      <textarea id="gr-text" style="width:100%;min-height:80px;border:1px solid var(--border);border-radius:10px;padding:10px;font-family:inherit;font-size:14px;">""" + esc(ui.get("grant_msg") or "") + """</textarea>
      <div style="display:flex;gap:8px;margin:8px 0;flex-wrap:wrap;">
        <select id="gr-mtype" style="border:1px solid var(--border);border-radius:10px;padding:8px;"><option value="">Media yo'q</option><option value="photo">🖼 Rasm</option><option value="video">🎬 Video</option><option value="audio">🎵 Audio</option></select>
        <input type="file" id="gr-file" style="flex:1;min-width:150px;">
      </div>
      <div id="gr-current" class="hint">""" + ("Hozir media bor: " + esc(get_setting("grant_media_type") or "") if get_setting("grant_media_url") else "Media yo'q") + """</div>
      <div style="display:flex;gap:8px;margin-top:8px;">
        <button class="act" onclick="saveGrant(this)">💾 Saqlash</button>
        <button class="act" style="background:#c0392b;" onclick="grantMediaDel()">🗑 Mediani o'chirish</button>
      </div>
    </div>
    <div class="section">
      <div id="bm" class="msg">Yuborildi!</div>
      <div class="seg">
        <button class="seg-btn active" data-t="text" onclick="setBc('text')">📝 Matn</button>
        <button class="seg-btn" data-t="audio" onclick="setBc('audio')">🎵 Audio</button>
        <button class="seg-btn" data-t="video_note" onclick="setBc('video_note')">⭕ Dumaloq video</button>
      </div>
      <div id="bc-text">
        <textarea id="bt" placeholder="Salom, {ism}! Bugungi darsni o'tdingizmi? 📚"></textarea>
        <div class="hint" style="margin-top:6px;">💡 <b>{ism}</b> — foydalanuvchi ismi bilan almashadi, <b>{id}</b> — ID bilan. Masalan: «Salom, {ism}!» → «Salom, Aziz!»</div>
        <div class="hint" style="font-weight:600;margin-top:8px;">Tugmalar (ixtiyoriy)</div>
        <div style="display:flex;gap:8px;margin-bottom:8px;"><input id="b1label" placeholder="1-tugma matni" style="flex:1;"><select id="b1type" style="max-width:160px;"><option value="app">Darsga kirish</option><option value="link">Havola</option></select></div>
        <input id="b1url" placeholder="1-tugma havolasi (faqat Havola uchun)" style="margin-bottom:10px;">
        <div style="display:flex;gap:8px;margin-bottom:8px;"><input id="b2label" placeholder="2-tugma matni (ixtiyoriy)" style="flex:1;"><select id="b2type" style="max-width:160px;"><option value="app">Darsga kirish</option><option value="link">Havola</option></select></div>
        <input id="b2url" placeholder="2-tugma havolasi" style="margin-bottom:10px;">
        <label class="acc-r" style="margin-top:4px;"><input type="checkbox" id="bc_sched"> Rejalashtirish:</label>
        <input type="datetime-local" id="bc_when" style="max-width:220px;">
      </div>
      <div id="bc-audio" style="display:none;"><label>Audio fayl</label><input type="file" id="baf" accept="audio/*"><label>Izoh (ixtiyoriy)</label><textarea id="bac"></textarea></div>
      <div id="bc-video" style="display:none;"><label>Dumaloq video (kvadrat mp4)</label><input type="file" id="bvf" accept="video/*"><label>Izoh (ixtiyoriy)</label><textarea id="bvc"></textarea></div>
      <div style="margin:12px 0;">
        <div class="hint" style="font-weight:700;margin-bottom:5px;">👥 Kimga yuborilsin?</div>
        <select id="bc_audience" style="width:100%;border:1px solid var(--border);border-radius:10px;padding:10px;font-family:inherit;font-size:14px;">
          <option value="">🌍 Hammaga</option>
          <option value="a1">📘 Faqat A1 (Asosiy kurs)</option>
          <option value="b1">📗 Faqat B1 (Ilg'or kurs)</option>
        </select>
      </div>
      <button class="act" onclick="sendBroadcast()">Yuborish</button>
    </div>
    <div class="section">
      <h2>Rejalashtirilgan xabarlar</h2>
      """ + rows_sched + """
    </div>
  </div>

  <div class="panel" id="p-segments">
    <style>
    .seg-card{border:1px solid rgba(128,140,170,.28);border-radius:12px;margin-bottom:10px;overflow:hidden;}
    .seg-card-top{display:flex;align-items:center;gap:12px;padding:12px 13px;cursor:pointer;}
    .seg-badge{width:38px;height:38px;border-radius:10px;flex:0 0 auto;display:flex;align-items:center;justify-content:center;color:#fff;font-weight:800;font-size:13px;background:linear-gradient(145deg,#3f7bff,#1c40b0);}
    .seg-count{font-weight:800;color:#1f54e0;background:rgba(31,84,224,.14);border-radius:9px;padding:5px 11px;flex:0 0 auto;}
    .seg-card-body{padding:0 13px 14px;}
    .seg-lbl{font-size:11px;font-weight:700;opacity:.6;text-transform:uppercase;letter-spacing:.03em;margin:10px 0 6px;}
    .seg-users{display:flex;flex-wrap:wrap;gap:6px;}
    .seg-u{font-size:12px;border:1px solid rgba(128,140,170,.3);border-radius:7px;padding:4px 8px;}
    .seg-ta{width:100%;min-height:64px;resize:vertical;}
    .seg-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:10px;}
    .seg-auto-tag{font-size:10px;font-weight:800;color:#fff;background:#1f54e0;border-radius:6px;padding:2px 7px;}
    .seg-auto-sw{font-size:13px;display:flex;align-items:center;gap:6px;cursor:pointer;}
    .seg-contact-row{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:9px 0;border-bottom:1px solid rgba(128,140,170,.2);font-size:13px;}
    .seg-contact-row a{color:#1f54e0;font-weight:700;text-decoration:none;}
    </style>
    <h1>Eslatmalar / Segmentlar</h1>
    <div class="section">
      <div class="hint" style="margin-bottom:12px;">Foydalanuvchilarni faollik va streak bo'yicha guruhlab, shablon xabar yuboring. «Avto» yoqilsa shu segmentga har kuni (soat 10:30 da) shablon o'zi yuboriladi.</div>
      <div class="seg">
        <button class="seg-btn active" data-st="in" onclick="segTab('in',this)">😴 Kirmaganlar</button>
        <button class="seg-btn" data-st="st" onclick="segTab('st',this)">🔥 Streak</button>
        <button class="seg-btn" data-st="contact" onclick="segTab('contact',this)">📞 10+ kun (aloqa)</button>
      </div>
      <div id="seg-root"><div class="hint">Yuklanmoqda...</div></div>
    </div>
  </div>

  <div class="panel" id="p-ui">
    <h1>Interfeys matnlari</h1>
    <div id="uim" class="msg">Saqlandi!</div>
    <div class="section">
      <h2>Welcome ekran</h2>
      """ + ui_field("ui_welcome_title", "Katta sarlavha") + ui_field("ui_welcome_sub", "Pastki sarlavha") + ui_field("ui_welcome_desc", "Tavsif", True) + """
    </div>
    <div class="section">
      <style>textarea[data-ui="bot_welcome"]{min-height:210px;line-height:1.6;font-size:14px;}</style>
      <h2>Bot /start xabari</h2>
      <div class="hint" style="margin-bottom:10px;">Foydalanuvchi botni ochganda yuboriladigan xabar. <b>{ism}</b> — foydalanuvchi ismi, <b>{id}</b> — ID raqami. Markdown ishlaydi: *qalin*, `kod`. Xabar ostida <b>«✍️ Adminga yozish»</b> tugmasi chiqadi.</div>
      """ + ui_field("bot_welcome", "Welcome matni", True) + """
      """ + ui_field("link_admin", "«Adminga yozish» tugmasi — Telegram username (@ belgisisiz)") + """
      <div class="hint" style="margin:14px 0 6px;"><b>Dostup berilganda tabrik xabari</b> — foydalanuvchiga dostup berilganda avtomatik yuboriladi (modaldagi belgi yoqilgan bo'lsa).</div>
      """ + ui_field("grant_msg", "Tabrik xabari matni", True) + """
      <button class="act" onclick="saveUI()" style="margin-top:8px;">💾 Saqlash</button>
    </div>
    <div class="section">
      <h2>Kurs kartasi</h2>
      """ + ui_field("ui_course_label", "Daraja yorlig'i (masalan A1 — A2)") + ui_field("ui_course_desc", "Tavsif (masalan Bilaman lekin gapira olmayman)") + """
    </div>
    <div class="section">
      <h2>Havolalar va tugmalar</h2>
      <div class="hint">O'qituvchi va AI bot havolalarini shu yerdan o'zgartirasiz (kodga tegmasdan). @ belgisisiz, faqat username yozing.</div>
      """ + ui_field("link_teacher", "O'qituvchiga yozish — username (mas: zamira_russian)") + ui_field("link_ai_bot", "AI suhbat bot — username (mas: zamira_suhbatdosh_bot)") + ui_field("text_invite", "Do'stlarni taklif matni", True) + ui_field("text_share", "Profil ulashish matni (bo'sh = avtomatik)", True) + """
    </div>
    <div class="section">
      <h2>Bo'lim nomlari</h2>
      """ + ui_field("label_vocab", "Lug'at bo'limi") + ui_field("label_formula", "Nutq formulalari bo'limi") + ui_field("label_audio", "Audio mashq bo'limi") + ui_field("label_speaking", "Gapirish bo'limi") + ui_field("label_grammar", "Grammatika bo'limi") + ui_field("label_text", "Matn bo'limi") + """
      <button class="act" onclick="saveUI()">Hammasini saqlash</button>
    </div>
  </div>

  <div class="panel" id="p-settings">
    <h1>Sozlamalar</h1>
    <div class="section">
      <h2>🔓 Dostup tekshiruvi (himoya)</h2>
      <div class="hint">Yoqilgan bo'lsa — faqat trial/obunasi borlar kiradi. <b>Test uchun o'chirib qo'ying</b> — hamma bo'limlar hammaga ochiq bo'ladi. Ishga tushirishdan oldin yana yoqing.</div>
      <div style="display:flex;align-items:center;gap:12px;margin-top:8px;">
        <div id="accStateLbl" style="font-weight:600;"></div>
        <button class="act" id="accToggleBtn" style="margin:0;width:auto;" onclick="toggleAccess()">O'zgartirish</button>
      </div>
    </div>
    <div class="section">
      <h2>📅 Kunlar bosqichma-bosqich ochilishi</h2>
      <div class="hint">Yoqilgan bo'lsa — dostup bergan kuningizdan boshlab kunlar bosqichma-bosqich ochiladi.
      O'chirilsa — hamma kun birdan ochiq bo'ladi. Avval dostup olganlar o'z holicha qoladi (ularga alohida Jurnal ichidan qo'yasiz).</div>
      <div style="display:flex;align-items:center;gap:12px;margin-top:8px;flex-wrap:wrap;">
        <div id="dripStateLbl" style="font-weight:600;"></div>
        <button class="act" style="margin:0;width:auto;" onclick="toggleDrip()">Yoqish / o'chirish</button>
      </div>
      <div style="display:flex;align-items:center;gap:12px;margin-top:10px;flex-wrap:wrap;">
        <div id="dripModeLbl" style="font-weight:600;"></div>
        <button class="act" style="margin:0;width:auto;background:#5a6378;" onclick="toggleDripMode()">Rejimni almashtirish</button>
      </div>
      <div style="border-top:1px solid var(--line);margin-top:14px;padding-top:12px;">
        <div class="hint">Eng kamida necha hafta ochiq tursin. Masalan 3 — hamma oquvchiga 21-kungacha darhol ochiladi,
        kurs boshlanganiga qancha vaqt bolganidan qatiy nazar. Yangi hafta kurs boshlangan kundan har 7 kunda ozi ham ochilib boradi.</div>
        <div style="display:flex;align-items:center;gap:12px;margin-top:8px;flex-wrap:wrap;">
          <div id="dripMinLbl" style="font-weight:600;"></div>
          <input type="number" id="dripMin" min="1" max="15" style="max-width:110px;margin:0;">
          <button class="act" style="margin:0;width:auto;" onclick="saveDripMin()">Saqlash</button>
        </div>
      </div>
    </div>
    <div class="section">
      <h2>Kunlik avtomatik eslatma</h2>
      <div id="rm" class="msg">Saqlandi!</div>
      <label>Soat (0-23, Toshkent)</label><input type="number" id="rh" min="0" max="23" value=\"""" + rh + """\" style="max-width:120px;">
      <label>Eslatma matni (har kuni shu soatda boradi)</label><textarea id="rt">""" + esc(rt) + """</textarea>
      <button class="act" onclick="saveReminder()">Saqlash</button>
    </div>
    <div class="section">
      <h2>Kirish</h2>
      <div class="hint">Egasi logini/paroli Railway env'larida (ADMIN_USER, ADMIN_PASSWORD). Ustozlarni "Adminlar" bo'limidan qo'shasiz.</div>
    </div>
  </div>
  <div class="panel" id="p-admins">
    <h1>Kuratorlar va adminlar</h1>
    <div class="section">
      <h2>Kurator (ustoz) qo'shish</h2>
      <div id="am" class="msg">Qo'shildi!</div>
      <div class="hint">Rolni tanlang. <b>Ustoz</b> — Darslar va faqat <u>o'ziga biriktirilgan</u> o'quvchilar jurnali.
      <b>Jurnal admin</b> — faqat Jurnal bo'limi, lekin <u>butun jurnal</u> (hamma kurator, hamma guruh). Ekspert uchun shu.</div>
      <div class="row2">
        <div><label>Login</label><input id="ad_u" placeholder="masalan: ustoz1"></div>
        <div><label>Parol</label><input id="ad_p" type="text" placeholder="parol"></div>
      </div>
      <div style="margin-top:10px"><label>Rol</label>
        <select id="ad_r">
          <option value="teacher">Ustoz — darslar + o'z o'quvchilari jurnali</option>
          <option value="jurnal">Jurnal admin — butun jurnalga dostup</option>
        </select>
      </div>
      <button class="act" onclick="addAdmin()">+ Qo'shish</button>
    </div>
    <div class="section">
      <h2>Mavjud kuratorlar va adminlar</h2>
      """ + rows_admins + """
    </div>
  </div>
</div>

<script>
var LS = { lvl:'A1', day:null, data:null };
function openPanel(p){
  document.querySelectorAll('.nav-item').forEach(b=>b.classList.toggle('active',b.dataset.panel===p));
  document.querySelectorAll('.panel').forEach(x=>x.classList.toggle('active',x.id==='p-'+p));
  if(p==='videos')vLoad(vSec);
  if(p==='lessons'&&typeof LS!=='undefined'&&!LS.data&&typeof lsLoad==='function')lsLoad();
  document.getElementById('sidebar').classList.remove('open');
}
function nav(btn){var p=btn.dataset.panel;location.hash=p;openPanel(p);}
var ROLE=\"""" + role + """\";
var ACCESS_ON=""" + ("1" if access_on else "0") + """;
var DRIP_ON=""" + ("1" if drip_on else "0") + """;
var DRIP_MODE=""" + ("'" + drip_md + "'") + """;
var DRIP_MIN=""" + str(drip_min) + """;
(function(){var on=(ACCESS_ON==='1'||ACCESS_ON===1);
  var e=document.getElementById('accStateLbl');if(e)e.innerHTML=on?"<span style='color:#1D9E75'>✅ YOQILGAN (himoyalangan)</span>":"<span style='color:#c0504d'>⚠️ O'CHIRILGAN (test rejimi — hamma ochiq)</span>";
  var d2=document.getElementById('dripStateLbl');
  if(d2)d2.innerHTML=(DRIP_ON==='1'||DRIP_ON===1)?"<span style='color:#1D9E75'>✅ YOQILGAN</span>":"<span style='color:#c0504d'>⚠️ O'CHIRILGAN (hamma kun birdan)</span>";
  var d3=document.getElementById('dripModeLbl');
  if(d3)d3.innerHTML=(DRIP_MODE==='day')?"Rejim: <b>har kuni 1 ta kun</b>":"Rejim: <b>har hafta 7 ta kun</b> (dostup berilganda 1–7-kun ochiladi)";
  var d4=document.getElementById('dripMinLbl');
  if(d4)d4.innerHTML="Eng kamida: <b>"+DRIP_MIN+" hafta</b> ("+(DRIP_MIN*7)+"-kungacha)";
  var d5=document.getElementById('dripMin');if(d5)d5.value=DRIP_MIN;
  var tb=document.getElementById('accToggleBtn');if(tb)tb.textContent=on?"O'chirish":"Yoqish";
  if(!on){var w=document.createElement('div');w.style.cssText='position:sticky;top:0;z-index:200;background:#c0392b;color:#fff;padding:11px 16px;font-size:13px;font-weight:600;text-align:center;cursor:pointer;';w.textContent="⚠️ Dostup himoyasi O'CHIRILGAN — hamma foydalanuvchiga barcha darslar ochiq. Yoqish uchun shu yerni bosing.";w.onclick=toggleAccess;document.body.insertBefore(w,document.body.firstChild);}
})();
function toggleDrip(){fetch('/admin/toggle-drip',{method:'POST'}).then(function(){location.reload();});}
function toggleDripMode(){fetch('/admin/toggle-drip-mode',{method:'POST'}).then(function(){location.reload();});}
function saveDripMin(){var v=parseInt(document.getElementById('dripMin').value||'2',10);
  if(!(v>=1&&v<=15)){alert('1 dan 15 gacha son kiriting');return;}
  fetch('/admin/drip-min-hafta',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({hafta:v})})
    .then(function(r){return r.json();}).then(function(j){if(j&&j.ok){location.reload();}else{alert('Saqlanmadi');}});}
function toggleAccess(){fetch('/admin/toggle-access',{method:'POST'}).then(function(){location.reload();});}
var VALID=(ROLE==='owner')?['dash','lessons','videos','users','broadcast','segments','ui','admins','settings','jurnal','chat','leaderboard']:['jurnal'];
if(ROLE!=='owner'){document.querySelectorAll('[data-owner]').forEach(function(b){b.style.display='none';});var _d=document.querySelector('[data-panel="dash"]');if(_d)_d.style.display='none';}
if(ROLE==='jurnal'){document.querySelectorAll('.nav-item').forEach(function(b){if(b.dataset.panel!=='jurnal'&&b.id!=='themeBtn'&&b.getAttribute('onclick')!=="location.href='/admin/logout'")b.style.display='none';});}
(function(){var h=(location.hash||'').replace('#','');
  if(ROLE!=='owner'){
    document.querySelectorAll('.nav-item[data-panel]').forEach(function(b){
      if(VALID.indexOf(b.dataset.panel)<0){b.style.display='none';}});
  }
  if(VALID.indexOf(h)>=0)openPanel(h);else openPanel(ROLE==='owner'?'dash':'jurnal');
  if((location.hash||'').replace('#','')==='jurnal'||ROLE==='jurnal'){if(typeof loadJurnal==='function')setTimeout(loadJurnal,30);}})();
function addAdmin(){var u=document.getElementById('ad_u').value.trim(),p=document.getElementById('ad_p').value;
  var rEl=document.getElementById('ad_r');var r=rEl?rEl.value:'teacher';
  if(!u||!p)return alert('Login va parol kiriting');
  fetch('/admin/add-admin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:u,password:p,role:r})}).then(function(r){if(r.ok)location.reload();else alert('Xato — login band bo\\'lishi mumkin');});}
function delAdmin(u){if(!confirm(u+' o\\'chirilsinmi?'))return;
  fetch('/admin/delete-admin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:u})}).then(function(){location.reload();});}
var ACC_UID=null;
var ACC_CS='';
var ACC_SECS=['talaffuz','fundament','a1','b1','ustoz_imtihon'];
function openAccess(btn){var r=btn.closest('.lrow2');ACC_UID=r.dataset.uid;
  document.getElementById('acc-name').textContent=r.dataset.name;
  document.getElementById('acc-id').textContent='ID: '+r.dataset.uid;
  var secs=(r.dataset.secs||'').split(',');
  ACC_SECS.forEach(function(s){document.getElementById('acc-'+s).checked=secs.indexOf(s)>=0;});
  var mode=r.dataset.mode||'trial';
  document.querySelectorAll('input[name=accmode]').forEach(function(x){x.checked=(x.value===mode);});
  document.getElementById('acc-until').value=r.dataset.until||'';
  CUR_LABEL=r.dataset.label||'';document.querySelectorAll('#acc-labels .lblbtn').forEach(function(x){x.classList.toggle('on',(x.dataset.lbl||'')===CUR_LABEL);});
  ACC_CS=r.dataset.cs||'';renderUserDrip();
  document.getElementById('accModal').style.display='flex';}
function renderUserDrip(){
  var l=document.getElementById('acc-drip-lbl'),b=document.getElementById('acc-drip-btn');
  if(!l||!b)return;
  if(ACC_CS){l.innerHTML="Hozir: <b>bosqichma-bosqich</b> (kurs boshlangani "+ACC_CS+")";b.textContent="♾️ Cheklovni olib tashlash — hamma kun ochilsin";}
  else{l.innerHTML="Hozir: <b style='color:#1D9E75'>cheklovsiz</b> — hamma kun ochiq";b.textContent="📅 Bosqichma-bosqich qilish (bugundan)";}}
function toggleUserDrip(){
  var ochish=!!ACC_CS;
  fetch('/admin/user-drip',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({user_id:ACC_UID,cheklov:!ochish})})
   .then(function(r){return r.json();}).then(function(j){
     if(j&&j.ok){ACC_CS=j.course_start||'';renderUserDrip();
       var rr=[].slice.call(document.querySelectorAll('.lrow2')).filter(function(x){return x.dataset.uid===String(ACC_UID);})[0];
       if(rr)rr.dataset.cs=ACC_CS;}
     else{alert('Saqlanmadi');}});}
function closeAccess(){document.getElementById('accModal').style.display='none';}
function saveAccess(){
  var secs=ACC_SECS.filter(function(s){return document.getElementById('acc-'+s).checked;});
  var m=document.querySelector('input[name=accmode]:checked');var mode=m?m.value:'trial';
  var until=document.getElementById('acc-until').value;
  if(mode==='dated'&&!until)return alert('Sana tanlang');
  fetch('/admin/set-user-label',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:ACC_UID,label:CUR_LABEL})}).catch(function(){});
  var _days=[];document.querySelectorAll('#acc-days input:checked').forEach(function(c){_days.push(c.value);});
  var _cur=(document.getElementById('acc-curator')||{}).value||'';
  var _tm=(document.getElementById('acc-time')||{}).value||'';
  fetch('/admin/user-access',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:ACC_UID,sections:secs,mode:mode,until:until,notify:(document.getElementById('acc-notify')||{}).checked,curator_name:_cur,lesson_days:_days.join(','),lesson_time:_tm})}).then(function(r){if(r.ok)location.reload();else alert('Xato');});}
function blockUser(){if(!confirm('Bu foydalanuvchi bloklansinmi?'))return;
  fetch('/admin/user-block',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:ACC_UID,blocked:true})}).then(function(){location.reload();});}
function userSearch(q){q=(q||'').toLowerCase();document.querySelectorAll('#p-users .lrow2').forEach(function(r){r.style.display=((r.dataset.search||'').indexOf(q)>=0)?'flex':'none';});}
var CUR_LABEL='';
function pickLabel(b){CUR_LABEL=b.dataset.lbl||'';document.querySelectorAll('#acc-labels .lblbtn').forEach(function(x){x.classList.toggle('on',x===b);});}
function filterUsers(t){
  document.querySelectorAll('#p-users .utab').forEach(function(x){x.classList.toggle('on',x===t);});
  var f=t.dataset.f;
  document.querySelectorAll('#ulist .lrow2').forEach(function(r){
    var d=r.dataset;var show=true;
    if(f==='new')show=d.new==='1';
    else if(f==='paid')show=(d.status==='paid'||d.status==='permanent');
    else if(f==='free')show=(d.label==='free'||d.status==='trial');
    else if(f==='old')show=d.label==='old';
    else if(f==='a1')show=(','+(d.secs||'')+',').indexOf(',a1,')>=0;
    else if(f==='b1')show=(','+(d.secs||'')+',').indexOf(',b1,')>=0;
    else if(f==='blocked')show=d.status==='blocked';
    r.style.display=show?'flex':'none';
  });
}
function sortUsers(){
  var v=document.getElementById('usort').value;var list=document.getElementById('ulist');
  var rows=Array.prototype.slice.call(list.querySelectorAll('.lrow2'));
  rows.sort(function(a,b){
    if(v==='new')return (b.dataset.joined||'').localeCompare(a.dataset.joined||'');
    if(v==='old')return (a.dataset.joined||'').localeCompare(b.dataset.joined||'');
    if(v==='id')return (parseInt(a.dataset.uid)||0)-(parseInt(b.dataset.uid)||0);
    if(v==='name')return (a.dataset.name||'').localeCompare(b.dataset.name||'');
    if(v==='streak')return (parseInt(b.dataset.streak)||0)-(parseInt(a.dataset.streak)||0);
    return 0;
  });
  rows.forEach(function(r){list.appendChild(r);});
}
function delUser(uid){
  if(!confirm('Bu foydalanuvchi butunlay ochirilsinmi? Ortga qaytarib bolmaydi.'))return;
  fetch('/admin/delete-user',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:uid})}).then(function(r){if(r.ok){var el=document.querySelector('.lrow2[data-uid="'+uid+'"]');if(el)el.remove();}else alert('Xato');});
}
var UD_UID='';
function openUserDetail(el){
  var r=el.closest('.lrow2');if(!r)return;var d=r.dataset;
  document.getElementById('ud-name').textContent=d.name||'—';
  document.getElementById('ud-id').textContent=d.uid||'—';
  var days='—';
  if(d.joined){try{var jd=new Date(d.joined);if(!isNaN(jd))days=Math.max(0,Math.floor((Date.now()-jd.getTime())/86400000))+' kun';}catch(e){}}
  document.getElementById('ud-since').textContent=days;
  document.getElementById('ud-streak').textContent=(d.streak||'0')+' kun';
  var _ad=document.getElementById('ud-appday');if(_ad)_ad.textContent=(d.appday&&d.appday!=='0')?(d.appday+'-kun'):'Boshlamagan';
  document.getElementById('ud-status').textContent=d.status||'—';
  var secs=(d.secs||'').split(',').filter(Boolean);
  document.getElementById('ud-secs').textContent=secs.length?secs.join(', ').toUpperCase():'Ruxsat yo‘q';
  document.getElementById('ud-msg').value='';UD_UID=d.uid;
  document.getElementById('userModal').style.display='flex';
}
function sendPersonal(){
  var txt=document.getElementById('ud-msg').value.trim();
  if(!txt)return alert('Xabar matnini yozing');
  var b=document.getElementById('ud-send');b.disabled=true;b.textContent='Yuborilmoqda...';
  fetch('/admin/send-personal',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:UD_UID,text:txt})}).then(function(r){return r.json();}).then(function(j){b.disabled=false;b.textContent='✉️ Xabar yuborish';if(j&&j.ok){alert('Yuborildi ✓');document.getElementById('userModal').style.display='none';}else alert('Xato: '+((j&&j.error)||''));}).catch(function(){b.disabled=false;b.textContent='✉️ Xabar yuborish';alert('Xato');});
}
function sendPersonalMedia(){
  var f=document.getElementById('ud-mfile').files[0];
  if(!f)return alert('Fayl tanlang');
  var fd=new FormData();fd.append('user_id',UD_UID);fd.append('mtype',document.getElementById('ud-mtype').value);fd.append('caption',document.getElementById('ud-msg').value.trim());fd.append('file',f);
  var b=document.getElementById('ud-msend');b.disabled=true;b.textContent='Yuborilmoqda...';
  fetch('/admin/send-personal-media',{method:'POST',body:fd}).then(function(r){return r.json();}).then(function(j){b.disabled=false;b.textContent='📎 Media yuborish';if(j&&j.ok){alert('Yuborildi ✓');}else alert('Xato: '+((j&&j.error)||''));}).catch(function(){b.disabled=false;b.textContent='📎 Media yuborish';alert('Xato');});
}
function saveGrant(b){
  var fd=new FormData();fd.append('text',document.getElementById('gr-text').value);
  var mt=document.getElementById('gr-mtype').value;var f=document.getElementById('gr-file').files[0];
  if(mt&&f){fd.append('mtype',mt);fd.append('file',f);}
  b.disabled=true;b.textContent='Saqlanmoqda...';
  fetch('/admin/grant-save',{method:'POST',body:fd}).then(function(r){return r.json();}).then(function(j){b.disabled=false;b.textContent='💾 Saqlash';if(j&&j.ok){alert('Saqlandi ✓');document.getElementById('gr-current').textContent=j.media_url?('Hozir media bor: '+j.media_type):'Media yo‘q';document.getElementById('gr-file').value='';}else alert('Xato');}).catch(function(){b.disabled=false;b.textContent='💾 Saqlash';alert('Xato');});
}
function grantMediaDel(){
  if(!confirm('Tabrik mediasi ochirilsinmi?'))return;
  var fd=new FormData();fd.append('remove_media','1');fd.append('text',document.getElementById('gr-text').value);
  fetch('/admin/grant-save',{method:'POST',body:fd}).then(function(r){return r.json();}).then(function(){document.getElementById('gr-current').textContent='Media yo‘q';});
}
function lbTab(mm,b){['weekly','streak'].forEach(function(x){var el=document.getElementById('lb-'+x);if(el)el.style.display=(x===mm)?'':'none';});if(b&&b.parentNode)b.parentNode.querySelectorAll('.seg-btn').forEach(function(x){x.classList.toggle('active',x===b);});}
var CHAT_UID=null,CHAT_TIMER=null,CHAT_NAMES={};
function chEsc(s){return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function loadChatList(){
  fetch('/admin/chat-list').then(function(r){return r.json();}).then(function(j){
    var el=document.getElementById('chat-list');if(!el)return;
    if(!j.ok||!j.chats||!j.chats.length){el.innerHTML="<div class='muted' style='padding:10px'>Hozircha xabar yo'q</div>";return;}
    CHAT_NAMES={};
    el.innerHTML=j.chats.map(function(c){
      var nm=c.name||('ID '+c.user_id);CHAT_NAMES[c.user_id]=nm;
      var ini=(nm||'?').charAt(0).toUpperCase();
      var un=c.unread>0?("<span class='chunread'>"+c.unread+"</span>"):"";
      return "<div class='chrow' onclick='openChat("+c.user_id+")'><div class='chav'>"+chEsc(ini)+"</div><div class='chmid'><div class='chname'>"+chEsc(nm)+"</div><div class='chlast'>"+chEsc(c.last_text)+"</div></div>"+un+"</div>";
    }).join('');
  });
  if(CHAT_TIMER)clearInterval(CHAT_TIMER);
  CHAT_TIMER=setInterval(function(){var p=document.getElementById('p-chat');if(p&&p.classList.contains('active')){if(document.getElementById('chat-thread-view').style.display==='none')loadChatList();else loadThread();}},15000);
}
function openChat(uid){
  CHAT_UID=uid;
  var nm=CHAT_NAMES[uid]||('ID '+uid);
  document.getElementById('chat-list-view').style.display='none';
  document.getElementById('chat-thread-view').style.display='';
  document.getElementById('chat-title').textContent=nm;
  var av=document.getElementById('chat-hd-av');if(av)av.textContent=(nm||'?').charAt(0).toUpperCase();
  loadThread();
}
function loadThread(){
  if(!CHAT_UID)return;
  fetch('/admin/chat-thread?uid='+encodeURIComponent(CHAT_UID)).then(function(r){return r.json();}).then(function(j){
    var el=document.getElementById('chat-thread');if(!el)return;
    el.innerHTML=(j.messages||[]).map(function(mm){return "<div class='chbub "+(mm.dir==='in'?'in':'out')+"'>"+chEsc(mm.text)+"<span class='chat-time'>"+chEsc(mm.at)+"</span></div>";}).join('')||"<div class='muted'>Xabar yo'q</div>";
    el.scrollTop=el.scrollHeight;
  });
}
function backToChatList(){document.getElementById('chat-thread-view').style.display='none';document.getElementById('chat-list-view').style.display='';loadChatList();}
function sendChatReply(){
  var inp=document.getElementById('chat-reply');var t=inp.value.trim();if(!t||!CHAT_UID)return;inp.value='';
  fetch('/admin/send-personal',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:CHAT_UID,text:t})}).then(function(r){return r.json();}).then(function(j){if(j&&j.ok){loadThread();}else{alert('Xato');inp.value=t;}});
}
function goToChat(){
  var uid=UD_UID;CHAT_NAMES[uid]=document.getElementById('ud-name').textContent;
  document.getElementById('userModal').style.display='none';
  var nb=document.querySelector('.nav-item[data-panel=chat]');if(nb)nav(nb);
  setTimeout(function(){loadChatList();openChat(uid);},60);
}
/* ===================== JURNAL v1 ===================== */
var JR={tab:'dash',gid:null,uid:null,week:0,month:0,form:null,cands:[],pick:{}};
var JR_DOW=['Dushanba','Seshanba','Chorshanba','Payshanba','Juma','Shanba','Yakshanba'];
var JR_DOWS=['dush','sesh','chor','pay','jum','shan','yak'];
var JR_ST={active:['Faol','#e3f8ee','#0e8a73'],pay_wait:['To’lov kutilyapti','#fdf0d9','#8a5a00'],paused:['To’xtatdi','#eef1f7','#5a6378'],left:['Ketdi','#fdeaea','#c0392b'],done:['Tugatdi','#e8eefc','#1f54e0']};
function jrEsc(s){return (s==null?'':String(s)).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}
function jrB(el,h){var e=document.getElementById(el);if(e)e.innerHTML=h;}
function jrWrap(h){jrB('jr-body',h);}
function jrLoad(){jrWrap("<div class='muted' style='padding:14px'>Yuklanmoqda…</div>");}
function jrErr(e){jrWrap("<div class='hint warn' style='margin:10px 0'>Xato: "+jrEsc(e||'yuklanmadi')+"</div>");}
function jrGet(u,cb){fetch(u).then(function(r){return r.json();}).then(function(j){if(j&&j.ok)cb(j);else jrErr(j&&j.error);}).catch(function(x){jrErr(String(x));});}
function jrPost(u,d,cb){fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(d)}).then(function(r){return r.json();}).then(function(j){if(cb)cb(j);}).catch(function(){alert('Xato — saqlanmadi');});}
function jrChip(t,bg,fg){return "<span style='font-size:11px;font-weight:700;padding:3px 9px;border-radius:999px;background:"+bg+";color:"+fg+";white-space:nowrap'>"+jrEsc(t)+"</span>";}
function jrStChip(st){var a=JR_ST[st]||JR_ST.active;return jrChip(a[0],a[1],a[2]);}
function jrBar(p,c){p=Math.max(0,Math.min(100,p||0));return "<span style='display:inline-block;width:70px;height:7px;border-radius:999px;background:var(--border);vertical-align:middle;overflow:hidden'><span style='display:block;width:"+p+"%;height:7px;background:"+c+"'></span></span>";}
function jrPct(s){if(!s.app_day)return 0;return Math.min(100,Math.round(s.ex_done*100/Math.max(s.app_day*6,1)));}
function jrPc(p){return p>=70?'#0e8a73':(p>=40?'#b26a00':'#c0392b');}
function jrDavPct(s){if(!s.l_all)return null;return Math.round(s.l_done*100/s.l_all);}

/* ---------- 0. Kuratorlar ---------- */
var JR_KUR={edit:null};
function jrGoAdmins(){jrTab('kur');}
function jrKur(){jrGet('/admin/jur-curators',function(j){
  var list=j.curators||[], owner=(j.role==='owner');
  var h="";
  if(owner){
    var e=JR_KUR.edit||{username:'',full_name:'',phone:'',tg:'',role:'teacher',note:''};
    var yangi=!e.username;
    h+="<div class='section' style='margin-bottom:12px'>"
     +"<div style='font-weight:800;font-size:15px;margin-bottom:4px'>"+(yangi?"Yangi kurator qo'shish":("Kuratorni tahrirlash: "+jrEsc(e.username)))+"</div>"
     +"<div class='hint' style='margin-bottom:10px'>Kurator kirishi uchun login va parol. Parolni o'zingiz yozasiz va kuratorga aytasiz.</div>"
     +"<div class='row2'><div><label>Ismi</label><input id='kf_name' value=\\""+jrEsc(e.full_name)+"\\" placeholder='masalan: Muxlisa'></div>"
     +"<div><label>Telegram (ixtiyoriy)</label><input id='kf_tg' value=\\""+jrEsc(e.tg)+"\\" placeholder='muxlisa_ustoz'></div></div>"
     +"<div class='row2' style='margin-top:10px'><div><label>Telefon (ixtiyoriy)</label><input id='kf_phone' value=\\""+jrEsc(e.phone)+"\\" placeholder='+998 90 123 45 67'></div>"
     +"<div><label>Rol</label><select id='kf_role'>"
     +"<option value='teacher'"+(e.role==='teacher'?' selected':'')+">Kurator — faqat o'z o'quvchilari</option>"
     +"<option value='jurnal'"+(e.role==='jurnal'?' selected':'')+">Jurnal admin — butun jurnal</option>"
     +"</select></div></div>"
     +"<div class='row2' style='margin-top:10px'><div><label>Login</label><input id='kf_user' value=\\""+jrEsc(e.username)+"\\" placeholder='muxlisa'"+(yangi?"":" readonly")+"></div>"
     +"<div><label>Parol"+(yangi?"":" (bo'sh qoldirsangiz o'zgarmaydi)")+"</label><input id='kf_pwd' type='text' placeholder='"+(yangi?"parol yozing":"yangi parol")+"'></div></div>"
     +"<label style='margin-top:10px;display:block'>Izoh (ixtiyoriy)</label><input id='kf_note' value=\\""+jrEsc(e.note)+"\\" placeholder='masalan: ertalabki guruhlar'>"
     +"<div style='display:flex;gap:10px;flex-wrap:wrap;margin-top:12px'>"
     +"<button class='act' style='margin:0;width:auto' onclick='jrKurSave()'>"+(yangi?"+ Kuratorni qo'shish":"Saqlash")+"</button>"
     +(yangi?"":"<button class='jb' onclick='jrKurEdit(null)'>Bekor qilish</button>")+"</div></div>";
  }
  h+="<div class='section'><div style='font-weight:800;font-size:15px;margin-bottom:8px'>Kuratorlar</div>";
  if(!list.length)h+="<div class='muted' style='font-size:13px'>Hali kurator qo'shilmagan</div>";
  list.forEach(function(k){
    var rol=(k.role==='owner')?["Egasi","#fdf0d9","#8a5a00"]:((k.role==='jurnal')?["Jurnal admin","#e8eefc","#1f54e0"]:["Kurator","#e3f8ee","#0e8a73"]);
    var kim=k.full_name||k.username;
    h+="<div class='jr-row' style='flex-wrap:wrap;gap:11px'>"
     +"<div class='jr-av sm'>"+jrEsc((kim||'?').charAt(0).toUpperCase())+"</div>"
     +"<div style='flex:2 1 170px;min-width:0'><div style='display:flex;gap:7px;align-items:center;flex-wrap:wrap'>"
     +"<b style='font-size:13.5px'>"+jrEsc(kim)+"</b>"+jrChip(rol[0],rol[1],rol[2])+"</div>"
     +"<div class='muted' style='font-size:11.5px;margin-top:2px'>login: "+jrEsc(k.username)
     +(k.tg?(" · @"+jrEsc(k.tg)):"")+(k.phone?(" · "+jrEsc(k.phone)):"")+"</div></div>"
     +"<div style='flex:1 1 150px;min-width:0'><div class='muted' style='font-size:11px'>Guruhlari</div>"
     +"<div style='font-size:12.5px;font-weight:600'>"+(k.groups.length?jrEsc(k.groups.join(', ')):'—')+"</div></div>"
     +"<div style='flex:0 0 90px'><div class='muted' style='font-size:11px'>O'quvchi</div>"
     +"<div style='font-size:13px;font-weight:700'>"+k.n_students+"</div></div>";
    if(owner&&k.role!=='owner')
      h+="<div style='display:flex;gap:7px'><button class='jb' onclick='jrKurEdit(\\""+jrEsc(k.username)+"\\")'>Tahrirlash</button>"
       +"<button class='jb' onclick='jrKurDel(\\""+jrEsc(k.username)+"\\")'>O'chirish</button></div>";
    h+="</div>";
  });
  h+="</div>";
  if(owner)h+="<div class='hint' style='margin-top:10px'>Kurator <b>Jurnal</b> bo'limini ochadi va faqat o'ziga biriktirilgan o'quvchilarni ko'radi. "
   +"Guruh ochib o'quvchi qo'shsangiz, ular avtomatik o'sha guruh kuratoriga biriktiriladi.</div>";
  jrWrap(h);
  JR_KUR.list=list;});}
function jrKurEdit(u){
  if(!u){JR_KUR.edit=null;jrKur();return;}
  var k=(JR_KUR.list||[]).filter(function(x){return x.username===u;})[0];
  JR_KUR.edit=k||null;jrKur();window.scrollTo(0,0);}
function jrKurSave(){
  var d={username:(document.getElementById('kf_user').value||'').trim(),
    password:document.getElementById('kf_pwd').value,
    role:document.getElementById('kf_role').value,
    full_name:document.getElementById('kf_name').value,
    phone:document.getElementById('kf_phone').value,
    tg:document.getElementById('kf_tg').value,
    note:document.getElementById('kf_note').value};
  if(!d.username)return alert('Login yozing (masalan: muxlisa)');
  jrPost('/admin/jur-curator-save',d,function(j){
    if(j&&j.ok){JR_KUR.edit=null;jrKur();}
    else alert((j&&j.error)||'Xato');});}
function jrKurDel(u){
  if(!confirm(u+' kuratori o’chirilsinmi? O’quvchilari va darslari saqlanib qoladi.'))return;
  jrPost('/admin/jur-curator-del',{username:u},function(j){
    if(j&&j.ok){JR_KUR.edit=null;jrKur();}else alert('Xato');});}

function jrTab(t){JR.tab=t;JR.gid=null;JR.uid=null;JR.form=null;
  document.querySelectorAll('.jr-tab').forEach(function(b){b.classList.toggle('on',b.dataset.jt===t);});
  jrLoad();
  if(t==='dash')jrDash();else if(t==='kur')jrKur();else if(t==='over')jrOver();
  else if(t==='groups')jrGroups();else if(t==='cal')jrCal();
  else if(t==='map')jrMap();else if(t==='att')jrAtt();else if(t==='sal')jrSal();else jrPay();}
var JR_OWN_TABS=['kur','groups','pay'];
function jrMenuRole(){
  if(typeof ROLE==='undefined'||ROLE==='owner')return;
  var sb=document.querySelector('.jr-tab[data-jt=sal]');
  if(sb)sb.textContent='Mening hisobim';
  var db=document.querySelector('.jr-tab[data-jt=dash]');
  if(db)db.textContent='Mening guruhim';
  JR_OWN_TABS.forEach(function(k){
    var b=document.querySelector('.jr-tab[data-jt='+k+']');
    if(b&&b.parentNode)b.parentNode.removeChild(b);});
  if(JR_OWN_TABS.indexOf(JR.tab)>=0)JR.tab='dash';}
function loadJurnal(){jrMenuRole();jrTab(JR.tab||'dash');}
function jrBack(){jrTab(JR.tab);}

/* ---------- 1. Kuratorlar va o'quvchilar ---------- */
var JR_SR={kur:[],gr:[],ochiq:0};
function jrFindBox(){
  return "<div class='section' style='margin-bottom:12px'>"
   +"<div style='font-weight:800;font-size:15px;margin-bottom:4px'>O\u2019quvchi qidirish yoki qo\u2019shish</div>"
   +"<div class='hint' style='margin-bottom:10px'>Ilovadagi <b>hamma</b> foydalanuvchi bo\u2019yicha qidiradi \u2014 Telegram ID, ism yoki @username. "
   +"Jurnalda bo\u2019lmasa, kurator biriktirib qo\u2019shasiz yoki ro\u2019yxatdan yashirasiz.</div>"
   +"<div style='display:flex;gap:8px;flex-wrap:wrap'>"
   +"<input id='jq' placeholder='masalan: 1265872334 yoki Azizbek' style='flex:1 1 240px;min-width:0' "
   +"onkeydown='if(event.key===&quot;Enter&quot;)jrFind()'>"
   +"<button class='jb on' onclick='jrFind()'>Qidirish</button>"
   +"<button class='jb' onclick='jrOutside()'>Jurnalga tushmaganlar</button></div>"
   +"<div id='jq_res'></div></div>";
}
function jrRowCard(r){
  var h="<div class='jr-row' style='flex-wrap:wrap'>"
   +"<div style='flex:1 1 200px;min-width:0'><b style='font-size:13.5px'>"+jrEsc(r.nom)+"</b>"
   +(r.tag?(" <span class='muted' style='font-size:11.5px'>"+jrEsc(r.tag)+"</span>"):"")
   +"<div class='muted' style='font-size:11.5px;margin-top:2px'>ID "+r.uid
   +(r.kurator?(" \u00b7 kurator: "+jrEsc(r.kurator)):"")
   +(r.guruh?(" \u00b7 "+jrEsc(r.guruh)):"")
   +(r.holat&&r.holat!=='active'?(" \u00b7 "+jrEsc(r.holat)):"")
   +(r.oxirgi?(" \u00b7 oxirgi kirish "+jrEsc(r.oxirgi)):"")+"</div></div>";
  if(r.yashirin)h+=jrChip('yashirilgan','#eef1f7','#5a6378')
   +"<button class='jb' onclick='jrHide("+r.uid+",0)'>Qaytarish</button>";
  else if(r.jurnalda)h+=jrChip('jurnalda bor','#e3f8ee','#0e8a73')+"<button class='jb' onclick='jrStud("+r.uid+")'>Ochish</button>";
  else h+=jrChip('jurnalda yo\u2019q','#fdecec','#d43a3a')
   +"<button class='jb on' onclick='jrAddForm("+r.uid+")'>Jurnalga qo\u2019shish</button>"
   +"<button class='jb' onclick='jrHide("+r.uid+",1)' title='Jurnaldan yashirish \u2014 ilovada qolaveradi'>Yashirish</button>";
  h+="</div><div id='jadd_"+r.uid+"'></div>";
  return h;
}
function jrFind(){
  var q=(document.getElementById('jq')||{}).value||'';
  if(!q.trim()){jrB('jq_res',"<div class='hint' style='margin-top:10px'>ID yoki ism yozing.</div>");return;}
  jrB('jq_res',"<div class='muted' style='padding:10px 0'>Qidirilmoqda\u2026</div>");
  JR_SR.ochiq=1;
  jrGet('/admin/jur-search?q='+encodeURIComponent(q),function(j){
    JR_SR.kur=j.kuratorlar||[];JR_SR.gr=j.guruhlar||[];
    if(!(j.rows||[]).length){
      jrB('jq_res',"<div class='hint' style='margin-top:10px'>Bunday o\u2019quvchi adminkada ham topilmadi. ID ni tekshiring \u2014 o\u2019quvchi botga /start bosmagan bo\u2019lishi mumkin.</div>");return;}
    var h="<div style='margin-top:10px'>";
    (j.rows||[]).forEach(function(r){h+=jrRowCard(r);});
    jrB('jq_res',h+"</div>");});
}
function jrOutside(){
  JR_SR.ochiq=2;
  jrB('jq_res',"<div class='muted' style='padding:10px 0'>Tekshirilmoqda\u2026</div>");
  jrGet('/admin/jur-outside',function(j){
    JR_SR.kur=j.kuratorlar||[];JR_SR.gr=j.guruhlar||[];
    var h="<div style='margin-top:10px'>";
    h+="<div style='font-weight:750;font-size:13.5px;margin-bottom:6px'>Adminkada bor, jurnalda yo\u2019q \u2014 "+(j.jami||0)+" ta</div>";
    if(!(j.rows||[]).length)h+="<div class='hint'>Hammasi jurnalda \u2014 tushmay qolgani yo\u2019q.</div>";
    (j.rows||[]).forEach(function(r){h+=jrRowCard(r);});
    if((j.arxiv||[]).length){
      h+="<div style='font-weight:750;font-size:13.5px;margin:14px 0 6px'>Kurator belgisi bor, lekin arxivda \u2014 "+j.arxiv_soni+" ta</div>"
       +"<div class='hint' style='margin-bottom:8px'>Bular chiqib ketgan yoki tugatgan deb belgilangan, shuning uchun jurnalda ko\u2019rinmaydi.</div>";
      (j.arxiv||[]).forEach(function(r){h+=jrRowCard(r);});}
    if((j.yashirin||[]).length){
      h+="<div style='font-weight:750;font-size:13.5px;margin:14px 0 6px'>Jurnaldan yashirilgan \u2014 "+j.yashirin_soni+" ta</div>"
       +"<div class='hint' style='margin-bottom:8px'>Bular ilovada ishlayveradi, faqat jurnal ro\u2019yxatida ko\u2019rinmaydi.</div>";
      (j.yashirin||[]).forEach(function(r){h+=jrRowCard(r);});}
    jrB('jq_res',h+"</div>");});
}
function jrHide(uid,h){
  jrPost('/admin/jur-hide',{uid:uid,hide:(h?true:false)},function(){
    if(JR_SR.ochiq===2)jrOutside();else jrFind();});}
function jrAddForm(uid){
  var h="<div class='section' style='margin:4px 0 10px;background:var(--soft)'>"
   +"<div style='font-weight:750;font-size:13.5px;margin-bottom:8px'>Kurator biriktirish</div>"
   +"<div class='row2'><div><label>Kurator</label><select id='ja_kur_"+uid+"'>"
   +"<option value=''>\u2014 tanlang \u2014</option>"
   +JR_SR.kur.map(function(u){return "<option>"+jrEsc(u)+"</option>";}).join('')
   +"</select></div><div><label>Guruh (ixtiyoriy)</label><select id='ja_gr_"+uid+"'>"
   +"<option value='0'>\u2014 guruhsiz (individual) \u2014</option>"
   +JR_SR.gr.map(function(g){return "<option value='"+g.id+"'>"+jrEsc(g.name)+" \u00b7 "+jrEsc(g.curator||'\u2014')+"</option>";}).join('')
   +"</select></div></div>"
   +"<div style='display:flex;gap:8px;margin-top:10px;flex-wrap:wrap'>"
   +"<button class='jb on' onclick='jrAddSave("+uid+")'>Qo\u2019shish</button>"
   +"<button class='jb' onclick='jrB(&quot;jadd_"+uid+"&quot;,&quot;&quot;)'>Bekor</button></div>"
   +"<div class='hint' style='margin-top:8px'>Guruh tanlasangiz, kurator o\u2019sha guruhniki bo\u2019ladi.</div></div>";
  jrB('jadd_'+uid,h);
}
function jrAddSave(uid){
  var k=(document.getElementById('ja_kur_'+uid)||{}).value||'';
  var g=(document.getElementById('ja_gr_'+uid)||{}).value||'0';
  if(!k&&g==='0'){alert('Kurator yoki guruhni tanlang');return;}
  jrPost('/admin/jur-add-student',{uid:uid,kurator:k,group_id:g},function(){
    jrB('jadd_'+uid,"<div class='hint' style='margin:4px 0 10px'>Qo\u2019shildi \u2014 endi jurnalda ko\u2019rinadi.</div>");
    jrOver();});
}

function jrOver(){jrGet('/admin/jur-overview',function(j){
  var st=j.stats||{};
  var h=(typeof ROLE==='undefined'||ROLE==='owner')?jrFindBox():"";
  h+="<div class='jr-stats'>"
   +jrStat(st.students||0,'o’quvchi','')
   +jrStat(st.groups||0,'guruh','#1f54e0')
   +jrStat(st.pay_wait||0,'to’lov kutilyapti','#b26a00')
   +jrStat(st.paused||0,'to’xtatdi','#5a6378')
   +"</div>";
  (j.curators||[]).forEach(function(k){
    h+="<div class='section' style='margin-bottom:12px'>"
      +"<div style='display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:10px'>"
      +"<div class='jr-av'>"+jrEsc((k.username||'?').charAt(0).toUpperCase())+"</div>"
      +"<div style='flex:1;min-width:0'><div style='font-weight:800;font-size:15px'>"+jrEsc(k.username)+"</div>"
      +"<div class='muted' style='font-size:11.5px'>"+(k.students.length)+" o’quvchi · "+(k.groups||0)+" guruh · "+(k.role==='jurnal'?'jurnal admin':'kurator')+"</div></div></div>"
      +jrStudTable(k.students)+"</div>";
  });
  if((j.ungrouped||[]).length)
    h+="<div class='section' style='border-color:#f3c9c9'>"
     +"<div style='display:flex;align-items:center;gap:10px;margin-bottom:4px'>"
     +"<div style='flex:1;min-width:0;font-weight:800;font-size:15px'>Kuratori aniqlanmagan</div>"
     +"<span class='jr-pill' style='background:#fdecec;color:#d43a3a'>"+j.ungrouped.length+" o\u2019quvchi</span></div>"
     +"<div class='hint' style='margin-bottom:10px'>Bular hech kimga biriktirilmagan \u2014 darslari hech kimning hisobiga tushmaydi. "
     +"Yuqoridagi qidiruvdan ID bo\u2019yicha topib kurator biriktiring.</div>"
     +jrStudTable(j.ungrouped)+"</div>";
  if(!(j.curators||[]).length&&!(j.ungrouped||[]).length)
    h+="<div class='hint'>Hali o’quvchi yo’q. Guruh ochib o’quvchilarni qo’shing yoki Adminlar bo’limida kurator qo’shing.</div>";
  jrWrap(h);});}
function jrStat(v,t,c){return "<div class='jr-st'><div class='jr-stv' style='color:"+(c||'var(--text)')+"'>"+v+"</div><div class='jr-stt'>"+t+"</div></div>";}
function jrStudTable(list){
  if(!list.length)return "<div class='muted' style='padding:8px;font-size:13px'>O’quvchi yo’q</div>";
  var h="<div class='jr-tw'><table class='jr-t'><thead><tr><th>O'quvchi</th><th>Guruh</th><th class='c'>Kun</th><th class='c'>Streak</th><th>Mashqlar</th><th class='c'>Davomat</th><th>Holat</th><th></th></tr></thead><tbody>";
  list.forEach(function(s){
    var p=jrPct(s),d=jrDavPct(s);
    h+="<tr><td><b>"+jrEsc(s.name)+"</b><div class='muted' style='font-size:11px'>"+jrEsc(s.tag||'')+" "+jrEsc(s.level||'')+"</div></td>"
     +"<td style='font-size:12px'>"+jrEsc(s.group||'individual')+"</td>"
     +"<td class='c'><b>"+(s.app_day||'—')+"</b></td>"
     +"<td class='c'>"+(s.streak||0)+"</td>"
     +"<td>"+jrBar(p,jrPc(p))+" <span style='font-size:12px;font-weight:700;color:"+jrPc(p)+"'>"+p+"%</span></td>"
     +"<td class='c' style='font-size:12px'>"+(d===null?'—':(s.l_done+' / '+s.l_all))+"</td>"
     +"<td>"+jrStChip(s.status)+"</td>"
     +"<td class='r'><button class='jb' onclick='jrStud("+s.uid+")'>Ochish</button></td></tr>";
  });
  return h+"</tbody></table></div>";}

/* ---------- 2. Guruhlar ---------- */
function jrGroups(){jrGet('/admin/jur-groups',function(j){
  var h="<div style='display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:12px'>"
   +"<div style='flex:1;min-width:0' class='muted'>"+(j.groups||[]).length+" guruh</div>"
   +"<button class='act' onclick='jrGForm(0)'>+ Guruh ochish</button></div>";
  if(!(j.groups||[]).length)h+="<div class='hint'>Hali guruh yo’q. «Guruh ochish» ni bosing.</div>";
  (j.groups||[]).forEach(function(g){
    var jd=g.schedule.map(function(x){return JR_DOWS[x.dow]+' '+x.time;}).join(', ')||'jadval yo’q';
    var av=g.members.slice(0,6).map(function(m,i){return "<span class='jr-ava' style='margin-left:"+(i?-7:0)+"px'>"+jrEsc((m.name||'?').charAt(0).toUpperCase())+"</span>";}).join('');
    h+="<div class='section jr-g' style='margin-bottom:10px'>"
     +"<div style='display:flex;flex-wrap:wrap;gap:12px;align-items:center'>"
     +"<div style='flex:2 1 200px;min-width:0'><div style='display:flex;gap:8px;align-items:center;flex-wrap:wrap'>"
     +"<b style='font-size:15px'>"+jrEsc(g.name)+"</b>"+jrChip(g.level||'A1','var(--border)','var(--muted)')
     +(g.status!=='active'?jrChip('arxiv','#fdeaea','#c0392b'):'')+"</div>"
     +"<div class='muted' style='font-size:11.5px;margin-top:3px'>"+jrEsc(g.curator||'kurator yo’q')+" · "+jrEsc(jd)+" · "+g.paket+" dars/oy</div></div>"
     +"<div style='flex:0 0 auto;display:flex;align-items:center'>"+av+"<span class='muted' style='font-size:12px;margin-left:10px'>"+g.count+" / "+g.max+"</span></div>"
     +"<div style='flex:1 1 110px;min-width:0'><div class='muted' style='font-size:11px'>O'rtacha kun</div><b>"+(g.avg_day||'—')+"</b></div>"
     +"<div style='display:flex;gap:7px;flex-wrap:wrap'><button class='jb' onclick='jrGroup("+g.id+")'>Ochish</button>"
     +"<button class='jb' onclick='jrGLesson("+g.id+")'>Dars yozish</button></div>"
     +"</div></div>";
  });
  jrWrap(h);});}

/* ---------- 2b. Guruh kartasi ---------- */
function jrGroup(gid){JR.gid=gid;jrLoad();jrGet('/admin/jur-group?id='+gid,function(j){
  var g=j.group,m=j.members||[];
  var jd=g.schedule.map(function(x){return JR_DOWS[x.dow]+' '+x.time;}).join(', ')||'jadval yo’q';
  var h="<button class='backbtn' onclick='jrTab(\\"groups\\")'>← Guruhlar</button>"
   +"<div style='display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin:10px 0 14px'>"
   +"<div style='flex:1;min-width:0'><div style='display:flex;gap:9px;align-items:center;flex-wrap:wrap'><b style='font-size:19px'>"+jrEsc(g.name)+"</b>"+jrChip(g.level,'var(--border)','var(--muted)')+"</div>"
   +"<div class='muted' style='font-size:12.5px;margin-top:3px'>"+jrEsc(g.curator||'—')+" · "+jrEsc(jd)+" · "+m.length+" o'quvchi · "+g.paket+" dars/oy</div></div>"
   +"<button class='jb' onclick='jrGForm("+g.id+")'>Tahrirlash</button>"
   +"<button class='act' onclick='jrGLesson("+g.id+")'>+ Guruhga dars yozish</button></div>";
  var tot=0,don=0;m.forEach(function(s){tot+=s.l_all;don+=s.l_done;});
  h+="<div class='jr-stats'>"+jrStat(m.length,'o’quvchi','')
   +jrStat((m.length?Math.round(m.reduce(function(a,b){return a+b.app_day;},0)/m.length):0)+'-kun','o’rtacha kurs','#1f54e0')
   +jrStat((tot?Math.round(don*100/tot):0)+'%','o’rtacha davomat','#0e8a73')
   +jrStat(m.filter(function(s){return s.status!=='active';}).length,'e’tibor kerak','#b26a00')+"</div>";
  h+="<div class='section' style='margin-bottom:12px'><div style='font-weight:800;font-size:15px;margin-bottom:8px'>Guruh a'zolari</div>"+jrStudTable(m)+"</div>";
  if((j.lessons||[]).length){
    h+="<div class='section'><div style='font-weight:800;font-size:15px;margin-bottom:8px'>Guruh dars jurnali</div>";
    j.lessons.forEach(function(l){
      var dv=[];if(l.done)dv.push(l.done+' keldi');if(l.late)dv.push(l.late+' kechikdi');if(l.missed)dv.push(l.missed+' kelmadi');
      h+="<div class='jr-row'><div style='width:84px;flex:0 0 84px'><b>"+jrEsc(l.date||'—')+"</b></div>"
       +"<div style='flex:1;min-width:0'><b style='font-size:13.5px'>"+jrEsc(l.topic||'—')+"</b>"
       +"<div class='muted' style='font-size:11.5px;margin-top:2px'>"+jrEsc(dv.join(' · '))+"</div>"
       +(l.note?"<div style='font-size:12px;margin-top:3px;color:var(--muted)'>"+jrEsc(l.note)+"</div>":"")+"</div></div>";
    });
    h+="</div>";
  }
  jrWrap(h);});}

/* ---------- 2c. Guruh ochish / tahrirlash ---------- */
function jrGForm(gid){jrLoad();
  jrGet('/admin/jur-curators',function(c){
    var curs=(c.curators||[]).filter(function(x){return x.role!=='owner';}).map(function(x){
      return {username:x.username, label:(x.full_name||x.username)+' · '+(x.role==='jurnal'?'jurnal admin':'kurator')};});
    if(!gid){JR.form={id:0,name:'',level:'A1',curator:(curs[0]||''),paket:12,max:8,start:'',status:'active',schedule:[],members:[]};jrGFormRender(curs);}
    else jrGet('/admin/jur-group?id='+gid,function(j){
      var g=j.group;JR.form={id:g.id,name:g.name,level:g.level,curator:g.curator,paket:g.paket,max:g.max,start:g.start,status:g.status,
        schedule:g.schedule.slice(),members:(j.members||[]).map(function(m){return m.uid;})};
      JR.pick={};(j.members||[]).forEach(function(m){JR.pick[m.uid]=m.name;});
      jrGFormRender(curs);});
  });}
function jrGFormRender(curs){var f=JR.form;
  var h="<button class='backbtn' onclick='jrTab(\\"groups\\")'>← Guruhlar</button>"
   +"<h2 style='margin:10px 0 14px'>"+(f.id?'Guruhni tahrirlash':'Guruh ochish')+"</h2>"
   +"<div class='section' style='margin-bottom:12px'>"
   +"<div class='jr-r3'>"
   +"<div><label>Guruh nomi</label><input id='jf_name' value=\\""+jrEsc(f.name)+"\\" placeholder=\\"masalan: A1-ertalabki\\"></div>"
   +"<div><label>Daraja</label><select id='jf_level' onchange='jrFormSync()'><option value='A1'"+(f.level==='A1'?' selected':'')+">A1–A2</option><option value='B1'"+(f.level==='B1'?' selected':'')+">B1–B2</option></select></div>"
   +"<div><label>Kurator</label><select id='jf_cur' onchange='jrFormSync()'>"
   +curs.map(function(u){return "<option value=\\""+jrEsc(u.username)+"\\""+(u.username===f.curator?' selected':'')+">"+jrEsc(u.label)+"</option>";}).join('')
   +(curs.length?'':"<option value=''>— kurator yo'q —</option>")+"</select></div></div>"
   +"<div class='hint' style='margin-top:6px'>Kurator ro'yxatda yo'qmi? <span onclick='jrGoAdmins()' style='color:#2f63ee;font-weight:700;cursor:pointer'>Kurator qo'shish →</span></div>"
   +"<div class='row2' style='margin-top:10px'><div><label>Boshlanish sanasi</label><input type='date' id='jf_start' value=\\""+jrEsc(f.start||'')+"\\"></div>"
   +"<div><label>Oylik paket (dars)</label><input type='number' id='jf_paket' value='"+f.paket+"'></div></div>"
   +"<div class='row2' style='margin-top:10px'><div><label>Maks. o'quvchi</label><input type='number' id='jf_max' value='"+f.max+"'></div>"
   +"<div><label>Holati</label><select id='jf_status'><option value='active'"+(f.status==='active'?' selected':'')+">Faol</option><option value='archived'"+(f.status!=='active'?' selected':'')+">Arxiv</option></select></div></div>"
   +"</div>";
  h+="<div class='section' style='margin-bottom:12px'><div style='font-weight:800;font-size:15px;margin-bottom:4px'>Dars vaqtlari</div>"
   +"<div class='hint' style='margin-bottom:8px'>Kunni bosib soatini yozing. Shu jadval kalendarga tushadi.</div>"
   +"<div id='jf_sum' class='jr-sum'></div><div id='jf_days'></div></div>";
  h+="<div class='section' style='margin-bottom:12px'><div style='font-weight:800;font-size:15px;margin-bottom:8px'>O'quvchilar <span class='muted' id='jf_cnt' style='font-size:12px;font-weight:600'></span></div>"
   +"<input type='search' id='jf_q' placeholder='Ism yoki @username…' oninput='jrCandSearch()' style='margin-bottom:10px'>"
   +"<div id='jf_picked' style='display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px'></div>"
   +"<div id='jf_cands'><div class='muted' style='font-size:13px'>Yuklanmoqda…</div></div></div>";
  h+="<div style='display:flex;gap:10px;flex-wrap:wrap'><button class='act' onclick='jrGSave()'>"+(f.id?'Saqlash':'Guruhni ochish')+"</button>"
   +(f.id?"<button class='jb' onclick='jrGDel("+f.id+")'>Arxivga</button>":"")+"</div>";
  jrWrap(h);jrDaysRender();jrPickRender();jrCandSearch();jrFormSync();}
function jrFormSync(){
  var c=document.getElementById('jf_cur'), l=document.getElementById('jf_level'), s=document.getElementById('jf_sum');
  if(!s)return;
  var cu=(c&&c.value)?c.options[c.selectedIndex].text:"kurator tanlanmadi";
  var lv=l?(l.value==='B1'?'B1–B2':'A1–A2'):'';
  if(c)JR.form.curator=c.value;
  if(l)JR.form.level=l.value;
  s.innerHTML="<b>"+jrEsc(cu)+"</b> <span class='muted'>· "+jrEsc(lv)+" · quyidagi kunlarda</span>";}
function jrDaysRender(){var f=JR.form,h='';
  for(var i=0;i<7;i++){
    var cur=null;f.schedule.forEach(function(x){if(x.dow===i)cur=x;});
    h+="<div class='jr-row' style='gap:11px;flex-wrap:wrap'>"
     +"<button class='jb' style='min-width:104px;"+(cur?'background:#2f63ee;color:#fff;border-color:#2f63ee':'')+"' onclick='jrDayTog("+i+")'>"+JR_DOW[i]+"</button>";
    if(cur)h+="<input type='time' value='"+jrEsc(cur.time||'')+"' onchange='jrDayTime("+i+",this.value)' style='width:120px'>"
      +"<select onchange='jrDayDur("+i+",this.value)' style='width:120px'><option value='60'"+(cur.dur==60?' selected':'')+">60 daq</option><option value='90'"+(cur.dur==90?' selected':'')+">90 daq</option><option value='45'"+(cur.dur==45?' selected':'')+">45 daq</option></select>";
    h+="</div>";}
  jrB('jf_days',h);}
function jrDayTog(i){var f=JR.form,was=false;
  f.schedule=f.schedule.filter(function(x){if(x.dow===i){was=true;return false;}return true;});
  if(!was)f.schedule.push({dow:i,time:'10:00',dur:60});
  jrDaysRender();}
function jrDayTime(i,v){JR.form.schedule.forEach(function(x){if(x.dow===i)x.time=v;});}
function jrDayDur(i,v){JR.form.schedule.forEach(function(x){if(x.dow===i)x.dur=parseInt(v,10)||60;});}
function jrPickRender(){var ids=Object.keys(JR.pick),h='';
  ids.forEach(function(u){h+="<span class='jr-pill' onclick='jrPickOff("+u+")'>"+jrEsc(JR.pick[u])+" ✕</span>";});
  if(!ids.length)h="<span class='muted' style='font-size:12.5px'>Hali tanlanmadi</span>";
  jrB('jf_picked',h);var c=document.getElementById('jf_cnt');if(c)c.textContent=ids.length+' / '+JR.form.max+' tanlandi';}
function jrPickOff(u){delete JR.pick[u];jrPickRender();jrCandRender();}
function jrPickOn(u,n){JR.pick[u]=n;jrPickRender();jrCandRender();}
function jrCandSearch(){var q=(document.getElementById('jf_q')||{}).value||'';
  jrGet('/admin/jur-candidates?q='+encodeURIComponent(q),function(j){JR.cands=j.students||[];jrCandRender();});}
function jrCandRender(){var h='';
  JR.cands.forEach(function(s){
    var on=!!JR.pick[s.uid];
    h+="<div class='jr-row'><div style='flex:1;min-width:0'><b style='font-size:13px'>"+jrEsc(s.name)+"</b>"
     +"<div class='muted' style='font-size:11px'>"+jrEsc(s.tag||'')+" "+jrEsc(s.level||'')+" · ilovada "+(s.app_day||0)+"-kun"
     +(s.group?(" · "+jrEsc(s.group)):" · guruhsiz")+"</div></div>"
     +"<button class='jb' style='"+(on?'background:#25c274;color:#fff;border-color:#25c274':'')+"' onclick='"+(on?('jrPickOff('+s.uid+')'):('jrPickOn('+s.uid+',"'+jrEsc(s.name).replace(/"/g,'')+'")'))+"'>"+(on?'✓ qo’shildi':'+ qo’shish')+"</button></div>";});
  if(!JR.cands.length)h="<div class='muted' style='font-size:13px'>Topilmadi</div>";
  jrB('jf_cands',h);}
function jrGSave(){var f=JR.form;
  var d={id:f.id,name:(document.getElementById('jf_name').value||'').trim(),
    level:document.getElementById('jf_level').value,
    curator:document.getElementById('jf_cur').value,
    start:document.getElementById('jf_start').value,
    paket:parseInt(document.getElementById('jf_paket').value,10)||12,
    max:parseInt(document.getElementById('jf_max').value,10)||8,
    status:document.getElementById('jf_status').value,
    schedule:f.schedule,members:Object.keys(JR.pick).map(function(x){return parseInt(x,10);})};
  if(!d.name)return alert('Guruh nomini yozing');
  jrPost('/admin/jur-group-save',d,function(j){if(j&&j.ok){JR.pick={};jrTab('groups');}else alert((j&&j.error)||'Xato');});}
function jrGDel(id){if(!confirm('Guruh arxivga o’tkazilsinmi?'))return;
  jrPost('/admin/jur-group-del',{id:id},function(){jrTab('groups');});}

/* ---------- 2d. Guruhga dars yozish ---------- */
function jrGLesson(gid){jrLoad();jrGet('/admin/jur-group?id='+gid,function(j){
  var g=j.group,m=j.members||[];JR.gid=gid;JR.rows={};
  m.forEach(function(s){JR.rows[s.uid]={status:'done',note:''};});
  var t=new Date(),dd=t.getFullYear()+'-'+('0'+(t.getMonth()+1)).slice(-2)+'-'+('0'+t.getDate()).slice(-2);
  var h="<button class='backbtn' onclick='jrGroup("+gid+")'>← "+jrEsc(g.name)+"</button>"
   +"<h2 style='margin:10px 0 4px'>Guruhga dars yozish</h2>"
   +"<div class='muted' style='font-size:12.5px;margin-bottom:14px'>"+jrEsc(g.name)+" · "+m.length+" o'quvchi · bir marta yozasiz, hammaga tushadi</div>"
   +"<div class='section' style='margin-bottom:12px'>"
   +"<div class='row2'><div><label>Sana</label><input type='date' id='jl_date' value='"+dd+"'></div>"
   +"<div><label>Mavzu</label><input id='jl_topic' placeholder='masalan: Профессии и работа'></div></div>"
   +"<label style='margin-top:10px;display:block'>Dars izohi (hamma uchun)</label>"
   +"<textarea id='jl_note' style='min-height:60px'></textarea></div>"
   +"<div class='section' style='margin-bottom:12px'><div style='display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:10px'>"
   +"<div style='font-weight:800;font-size:15px;flex:1;min-width:0'>Davomat</div>"
   +"<button class='jb' onclick='jrAllDone()'>Hammasi keldi</button></div><div id='jl_rows'></div></div>"
   +"<div class='section' style='margin-bottom:12px'><div style='display:flex;align-items:center;gap:14px;flex-wrap:wrap'>"
   +"<div style='flex:1;min-width:180px'><div id='jl_xul' style='font-weight:750;font-size:13.5px'></div>"
   +"<div class='muted' style='font-size:12px' id='jl_izoh'></div></div>"
   +"<div id='jl_pul' style='font-size:20px;font-weight:800;color:#2f63ee'></div></div></div>"
   +"<button class='act' onclick='jrLSave()'>"+m.length+" o'quvchiga saqlash</button>";
  jrWrap(h);JR.mem=m;JR.stavka=j.stavka||0;jrLRows();});}
function jrLRows(){var h='';
  (JR.mem||[]).forEach(function(s){var r=JR.rows[s.uid];
    function b(v,t,c){var on=r.status===v;
      return "<button class='jb' style='min-width:74px;"+(on?('background:'+c+';color:#fff;border-color:'+c):'')+"' onclick='jrSt("+s.uid+",\\""+v+"\\")'>"+t+"</button>";}
    h+="<div class='jr-row' style='flex-wrap:wrap;gap:9px'>"
     +"<div class='jr-av sm'>"+jrEsc((s.name||'?').charAt(0).toUpperCase())+"</div>"
     +"<div style='flex:1 1 120px;min-width:0'><b style='font-size:13px'>"+jrEsc(s.name)+"</b><div class='muted' style='font-size:11px'>"+jrEsc(s.tag||'')+"</div></div>"
     +"<div style='display:flex;gap:6px;flex-wrap:wrap'>"+b('done','Keldi','#25c274')+b('late','Kechikdi','#f0a922')+b('missed','Kelmadi','#c0392b')+b('skip','Yozmaslik','#5a6378')+"</div>"
     +"<input placeholder='shaxsiy izoh…' value=\\""+jrEsc(r.note)+"\\" oninput='jrNt("+s.uid+",this.value)' style='flex:1 1 180px;min-width:0'>"
     +"</div>";});
  jrB('jl_rows',h);
  var nd=0,nl=0,nm=0,ns=0;
  (JR.mem||[]).forEach(function(s){var v=JR.rows[s.uid].status;
    if(v==='done')nd++;else if(v==='late')nl++;else if(v==='missed')nm++;else ns++;});
  var kir=nd+nl, st=JR.stavka||0;
  jrB('jl_xul',nd+" keldi \u00b7 "+nl+" kechikdi \u00b7 "+nm+" kelmadi"+(ns?(" \u00b7 "+ns+" yozilmaydi"):""));
  if(st>0){
    jrB('jl_izoh',kir+" o\u2019quvchi \u00d7 "+jrSum(st)+" so\u2019m \u2014 kurator hisobiga yoziladi");
    jrB('jl_pul',jrSum(kir*st)+" so\u2019m");
  }else{
    jrB('jl_izoh',"Saqlasangiz davomat jadvaliga tushadi");
    jrB('jl_pul',"");}}
function jrSt(u,v){JR.rows[u].status=v;jrLRows();}
function jrNt(u,v){JR.rows[u].note=v;}
function jrAllDone(){Object.keys(JR.rows).forEach(function(u){JR.rows[u].status='done';});jrLRows();}
function jrLSave(){
  var rows=Object.keys(JR.rows).map(function(u){return {uid:parseInt(u,10),status:JR.rows[u].status,note:JR.rows[u].note};});
  jrPost('/admin/jur-lesson-save',{group_id:JR.gid,date:document.getElementById('jl_date').value,
    topic:document.getElementById('jl_topic').value,note:document.getElementById('jl_note').value,rows:rows},
    function(j){if(j&&j.ok){alert(j.saved+' o’quvchiga yozildi');jrGroup(JR.gid);}else alert((j&&j.error)||'Xato');});}

/* ---------- 3. Kalendar ---------- */
function jrCal(w){if(w!==undefined)JR.week=w;jrLoad();
  jrGet('/admin/jur-calendar?w='+JR.week,function(j){
  var h="<div style='display:flex;flex-wrap:wrap;gap:9px;align-items:center;margin-bottom:12px'>"
   +"<div style='flex:1;min-width:0'><b style='font-size:16px'>"+jrEsc(j.week_start)+" — "+jrEsc(j.week_end)+"</b></div>"
   +"<button class='jb' onclick='jrCal("+(JR.week-1)+")'>‹ oldingi</button>"
   +"<button class='jb' onclick='jrCal(0)'>Bu hafta</button>"
   +"<button class='jb' onclick='jrCal("+(JR.week+1)+")'>keyingi ›</button></div>";
  h+="<div class='section' style='margin-bottom:12px'><div style='font-weight:800;font-size:15px;margin-bottom:8px'>Guruhlar dars jadvali</div>";
  if(!(j.schedule||[]).length)h+="<div class='muted' style='font-size:13px'>Guruh jadvali yo'q</div>";
  else{h+="<div class='jr-tw'><table class='jr-t'><thead><tr><th>Guruh</th>";
    JR_DOWS.forEach(function(d){h+="<th class='c'>"+d+"</th>";});h+="</tr></thead><tbody>";
    j.schedule.forEach(function(g){
      h+="<tr><td><b style='font-size:12.5px'>"+jrEsc(g.name)+"</b><div class='muted' style='font-size:11px'>"+jrEsc(g.curator||'—')+" · "+g.count+" o'quvchi</div></td>";
      g.days.forEach(function(t){h+="<td class='c'>"+(t?("<span class='jr-slot'>"+jrEsc(t)+"</span>"):"<span class='muted'>—</span>")+"</td>";});
      h+="</tr>";});
    h+="</tbody></table></div>";}
  h+="</div>";
  h+="<div class='jr-week'>";
  (j.week||[]).forEach(function(d){
    h+="<div class='jr-day"+(d.today?' today':'')+"'><div class='jr-dh'><b>"+d.day+"</b> <span class='muted'>"+d.dow+"</span><span class='muted' style='float:right'>"+(d.items.length||'—')+"</span></div>";
    d.items.forEach(function(it){
      h+="<div class='jr-ev "+(it.kind==='group'?'g':'s')+"' onclick='"+(it.kind==='group'?('jrGLesson('+it.id+')'):('jrStud('+it.id+')'))+"'>"
       +"<div style='display:flex;gap:5px;align-items:center'><span class='muted' style='font-size:10.5px;font-weight:700'>"+jrEsc(it.time||'')+"</span>"
       +"<span class='jr-k'>"+(it.kind==='group'?'G':'1')+"</span></div>"
       +"<div style='font-size:12px;font-weight:700;margin-top:2px'>"+jrEsc(it.name)+"</div>"
       +"<div class='muted' style='font-size:10px'>"+jrEsc(it.sub)+"</div></div>";});
    h+="</div>";});
  h+="</div><div class='hint' style='margin-top:10px'>«G» — guruh darsi (bossa davomat oynasi), «1» — individual dars. Individual jadval Dostup oynasidagi dars kunlaridan olinadi.</div>";
  jrWrap(h);});}

/* ---------- 4. Natijalar ---------- */
function jrRes(){jrGet('/admin/jur-results',function(j){
  var s=j.students||[];
  var ap=s.filter(function(x){return x.yozma!==null;});
  var h="<div class='jr-stats'>"+jrStat(s.length,'o’quvchi','')
   +jrStat((s.length?Math.round(s.reduce(function(a,b){return a+jrPct(b);},0)/s.length):0)+'%','o’rtacha mashq','#0e8a73')
   +jrStat((ap.length?(Math.round(ap.reduce(function(a,b){return a+b.yozma;},0)/ap.length*10)/10):'—'),'o’rtacha yozma ball','#1f54e0')
   +jrStat(s.filter(function(x){return !x.streak;}).length,'streak uzilgan','#c0392b')+"</div>";
  var gr=jrGroupBy(s);
  if(!gr.length)h+="<div class='hint'>Hali o’quvchi yo’q.</div>";
  gr.forEach(function(g){
    var pm=g.list.length?Math.round(g.list.reduce(function(a,b){return a+jrPct(b);},0)/g.list.length):0;
    h+=jrGHead(g,"<span style='font-size:12.5px;font-weight:700;color:"+jrPc(pm)+"'>o’rtacha mashq "+pm+"%</span>");
    h+="<div class='jr-tw'><table class='jr-t'><thead><tr><th>O'quvchi</th><th class='c'>Daraja</th><th class='c'>Kun</th><th class='c'>Streak</th><th class='c'>So'z/mashq</th><th>Mashqlar</th><th class='c'>Yozma</th><th>Oxirgi faollik</th></tr></thead><tbody>";
    g.list.forEach(function(x){var p=jrPct(x);
      h+="<tr><td><b>"+jrEsc(x.name)+"</b></td>"
       +"<td class='c' style='font-size:12px'>"+jrEsc(x.level||'—')+"</td>"
       +"<td class='c'><b>"+(x.app_day||'—')+"</b></td>"
       +"<td class='c' style='color:"+(x.streak?'#0e8a73':'#c0392b')+";font-weight:700'>"+(x.streak||0)+"</td>"
       +"<td class='c' style='font-size:12px'>"+x.ex_done+"</td>"
       +"<td>"+jrBar(p,jrPc(p))+" <span style='font-size:12px;font-weight:700;color:"+jrPc(p)+"'>"+p+"%</span></td>"
       +"<td class='c' style='font-weight:700'>"+(x.yozma===null?'—':x.yozma)+"</td>"
       +"<td class='muted' style='font-size:12px'>"+jrEsc(x.last_seen||'—')+"</td></tr>";});
    h+="</tbody></table></div>";
  });
  jrWrap(h+"<div class='hint' style='margin-top:10px'>Bu jadval ilovadan avtomatik olinadi — ustoz hech narsa kiritmaydi.</div>");});}

/* ---------- Guruh kesimi ---------- */
function jrGroupBy(list){
  var map={},order=[];
  (list||[]).forEach(function(x){
    var g=(x.group||x.guruh||'')||'__yoq__';
    if(!map[g]){map[g]={nom:(g==='__yoq__'?'Guruhga qo\u2019shilmagan':g),kur:'',list:[]};order.push(g);}
    var k=x.teacher||x.kurator||'';
    if(k&&!map[g].kur)map[g].kur=k;
    map[g].list.push(x);
  });
  order.sort(function(a,b){if(a==='__yoq__')return 1;if(b==='__yoq__')return -1;
    return a<b?-1:(a>b?1:0);});
  return order.map(function(g){return map[g];});
}
function jrGHead(g,ong){
  return "<div style='display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:20px 0 8px;padding-top:4px'>"
   +"<div style='font-weight:800;font-size:15.5px'>"+jrEsc(g.nom)+"</div>"
   +"<span class='jr-pill'>"+g.list.length+" o\u2019quvchi</span>"
   +(g.kur?("<span class='muted' style='font-size:12.5px'>kurator: <b>"+jrEsc(g.kur)+"</b></span>")
          :"<span class='jr-red' style='font-size:12.5px;font-weight:650'>kurator biriktirilmagan</span>")
   +"<div style='flex:1'></div>"+(ong||"")+"</div>";
}

/* ---------- Umumiy dashboard va kurator hisobi ---------- */
function jrSum(n){n=Math.round(n||0);var s=String(n),o='',c=0;
  for(var i=s.length-1;i>=0;i--){o=s.charAt(i)+o;c++;if(c%3===0&&i>0)o=' '+o;}return o;}
function jrDavChip(p){if(p===null||p===undefined)return "<span class='muted' style='font-size:12.5px'>dars yo'q</span>";
  return "<b style='color:"+jrPc(p)+";font-size:15px'>"+p+"%</b>";}

function jrDash(){jrLoad();jrGet('/admin/jur-dashboard',function(j){
  if(j.men){jrDashKur(j);return;}
  var st=j.stats||{};
  var h="<div class='jr-stats'>"
   +jrStat(st.oquvchi||0,'o\u2019quvchi','')
   +jrStat(st.guruh||0,'guruh','#2f63ee')
   +jrStat((st.davomat===null||st.davomat===undefined)?'\u2014':(st.davomat+'%'),'davomat \u00b7 shu oy',jrPc(st.davomat||0))
   +jrStat(jrSum(st.hafta_summa||0),'so\u2019m \u00b7 kuratorlarga shu hafta','#2f63ee')
   +"</div>";
  h+="<div class='section'><div style='display:flex;align-items:center;gap:12px;margin-bottom:6px'>"
   +"<div style='flex:1;min-width:0;font-weight:800;font-size:15px'>Kuratorlar va guruhlari</div>"
   +"<span class='muted' style='font-size:12px'>davomat: "+jrEsc(j.oy||'')+"</span></div>";
  if(!(j.rows||[]).length)h+="<div class='hint'>Hali kurator qo\u2019shilmagan. Kuratorlar bo\u2019limidan qo\u2019shing.</div>";
  (j.rows||[]).forEach(function(k){
    h+="<div class='jr-kur'><div style='display:flex;align-items:center;gap:12px;flex-wrap:wrap'>"
     +"<div class='jr-av'>"+jrEsc((k.kurator||'?').charAt(0).toUpperCase())+"</div>"
     +"<div style='flex:1;min-width:150px'><div style='font-weight:750;font-size:14.5px'>"+jrEsc(k.kurator)+"</div>"
     +"<div class='muted' style='font-size:11.5px'>"+(k.oquvchi||0)+" o\u2019quvchi \u00b7 "+((k.guruhlar||[]).length)+" guruh"
     +(k.kelmadi?(" \u00b7 <b class='jr-red'>"+k.kelmadi+" marta kelmagan</b>"):"")+"</div></div>"
     +jrBar(k.davomat||0,jrPc(k.davomat||0))+jrDavChip(k.davomat)
     +"<div style='width:132px;text-align:right'><div class='jr-money' style='color:#2f63ee'>"+jrSum(k.hafta_summa)+"</div>"
     +"<div class='muted' style='font-size:11px'>so\u2019m \u00b7 shu hafta</div></div></div>";
    (k.guruhlar||[]).forEach(function(g){
      h+="<div class='jr-gr'><div style='flex:1;min-width:140px;font-size:13px;font-weight:650'>"+jrEsc(g.nom)
       +(g.level?(" <span class='muted' style='font-weight:500'>\u00b7 "+jrEsc(g.level)+"</span>"):"")
       +"</div><span class='muted' style='font-size:12px;width:76px'>"+(g.oquvchi||0)+" o\u2019quvchi</span>"
       +jrBar(g.davomat||0,jrPc(g.davomat||0))+jrDavChip(g.davomat)
       +"<span class='muted' style='font-size:12px;width:132px;text-align:right'>"+jrSum(g.oy_summa)+" so\u2019m / oy</span></div>";
    });
    h+="</div>";
  });
  h+="</div>";
  if(j.yetim)h+="<div class='hint'>"+j.yetim+" ta o\u2019quvchi hech bir kuratorga biriktirilmagan \u2014 ularning darslari hisobga kirmaydi.</div>";
  jrWrap(h);});}

function jrDashKur(j){
  var st=j.stats||{},k=(j.rows||[])[0]||{};
  var h="";
  (j.bugun||[]).forEach(function(b){
    h+="<div class='section' style='background:#2f63ee;border-color:#2f63ee;color:#fff;margin-bottom:12px'>"
     +"<div style='display:flex;align-items:center;gap:18px;flex-wrap:wrap'>"
     +"<div style='flex:1;min-width:200px'>"
     +"<div style='font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;opacity:.75'>Bugun</div>"
     +"<div style='font-size:19px;font-weight:800;margin-top:5px'>"+jrEsc(b.vaqt||'')+" \u00b7 "+jrEsc(b.name)+" darsi</div>"
     +"<div style='font-size:12.5px;opacity:.85;margin-top:3px'>"
     +(b.yozilgan?"Davomat belgilangan \u2014 tuzatish mumkin":("Davomat hali belgilanmagan \u2014 "+(b.oquvchi||0)+" o\u2019quvchi"))
     +"</div></div>"
     +"<button class='jb' style='background:#fff;color:#1d4ed8;border-color:#fff;font-size:14px;font-weight:750;padding:12px 20px' "
     +"onclick='jrGLesson("+b.id+")'>"+(b.yozilgan?"Davomatni ochish":"Davomat belgilash")+" \u2192</button>"
     +"</div></div>";
  });
  if(!(j.bugun||[]).length)
    h+="<div class='section' style='margin-bottom:12px'><div style='font-weight:750;font-size:15px'>Bugun dars yo\u2019q</div>"
     +"<div class='muted' style='font-size:12.5px;margin-top:4px'>Jadval bo\u2019yicha bugunga dars qo\u2019yilmagan. Kalendardan ko\u2019rishingiz mumkin.</div></div>";
  h+="<div class='jr-stats'>"
   +jrStat((k.davomat===null||k.davomat===undefined)?'\u2014':(k.davomat+'%'),'guruh davomati \u00b7 shu oy',jrPc(k.davomat||0))
   +jrStat(st.oquvchi||0,'o\u2019quvchim','')
   +jrStat(jrSum(k.hafta_summa||0),'so\u2019m \u00b7 shu hafta hisobim','#2f63ee')
   +"</div>";
  (k.guruhlar||[]).forEach(function(g){
    h+="<div class='jr-row'><div style='flex:1;min-width:140px;font-size:13.5px;font-weight:700'>"+jrEsc(g.nom)
     +(g.level?(" <span class='muted' style='font-weight:500'>\u00b7 "+jrEsc(g.level)+"</span>"):"")+"</div>"
     +"<span class='muted' style='font-size:12px;width:80px'>"+(g.oquvchi||0)+" o\u2019quvchi</span>"
     +jrBar(g.davomat||0,jrPc(g.davomat||0))+jrDavChip(g.davomat)+"</div>";});
  h+="<div class='section' style='margin-top:12px'><div style='display:flex;align-items:center;gap:12px;margin-bottom:8px'>"
   +"<div style='flex:1;min-width:0;font-weight:800;font-size:15px'>E\u2019tibor kerak</div>"
   +((j.ogoh||[]).length?("<span class='jr-pill' style='background:#fdecec;color:#d43a3a'>"+j.ogoh.length+" o\u2019quvchi</span>"):"")
   +"</div>";
  if(!(j.ogoh||[]).length)h+="<div class='hint'>Hammasi joyida \u2014 hamma o\u2019quvchi faol.</div>";
  (j.ogoh||[]).forEach(function(o){
    h+="<div class='jr-row'><div style='flex:1;min-width:0'><b style='font-size:13.5px'>"+jrEsc(o.nom)+"</b>"
     +"<div class='muted' style='font-size:11.5px'>"+jrEsc(o.guruh||'individual')+" \u00b7 "+jrEsc(o.izoh)+"</div></div>"
     +"<button class='jb' onclick='jrStud("+o.uid+")'>Ochish</button></div>";});
  h+="</div>";
  jrWrap(h);}

var JR_SALW=0;
function jrSal(w){if(w!==undefined)JR_SALW=w;jrLoad();
  jrGet('/admin/jur-salary?w='+JR_SALW,function(j){
  var h="<div style='display:flex;flex-wrap:wrap;gap:9px;align-items:center;margin-bottom:12px'>"
   +"<div style='flex:1;min-width:0'><b style='font-size:17px'>"+jrEsc(j.from)+" \u2014 "+jrEsc(j.to)+"</b></div>"
   +"<button class='jb' onclick='jrSal("+(JR_SALW-1)+")'>\u2039 oldingi hafta</button>"
   +"<button class='jb' onclick='jrSal(0)'>Bu hafta</button>"
   +"<button class='jb' onclick='jrSal("+(JR_SALW+1)+")'>keyingi \u203a</button></div>";
  h+="<div class='jr-stats'>"
   +jrStat(jrSum(j.jami||0),'so\u2019m \u00b7 shu hafta jami','#2f63ee')
   +jrStat(j.jami_dars||0,'dars \u00b7 o\u2019quvchi kirgan','')
   +jrStat(jrSum(j.stavka||0),'so\u2019m \u00b7 bir dars, bir o\u2019quvchi','')
   +"</div>";
  h+="<div class='section'>";
  if(!(j.rows||[]).length)h+="<div class='hint'>Bu haftada davomat belgilanmagan. Davomat bo\u2019limida dars yozilsa, hisob avtomatik chiqadi.</div>";
  (j.rows||[]).forEach(function(k){
    h+="<div class='jr-kur'><div style='display:flex;align-items:center;gap:12px;flex-wrap:wrap'>"
     +"<div class='jr-av'>"+jrEsc((k.kurator||'?').charAt(0).toUpperCase())+"</div>"
     +"<div style='flex:1;min-width:150px'><div style='font-weight:750;font-size:14.5px'>"+jrEsc(k.kurator)+"</div>"
     +"<div class='muted' style='font-size:11.5px'>"+jrEsc(k.guruh)+" \u00b7 "+k.oquvchi+" o\u2019quvchi \u00b7 "
     +k.kirdi+" dars kirdi"+(k.kelmadi?(" \u00b7 <b class='jr-red'>"+k.kelmadi+" kelmadi</b>"):"")+"</div></div>"
     +"<div class='jr-money' style='color:#2f63ee'>"+jrSum(k.summa)+" so\u2019m</div></div>"
     +"<div style='display:flex;flex-wrap:wrap;gap:6px;padding:4px 0 0 48px'>";
    (k.royxat||[]).forEach(function(r){
      h+=jrChip(jrEsc(r.nom)+' \u00b7 '+r.dars+' dars \u00b7 '+jrSum(r.summa),'#eef3ff','#2f63ee');});
    h+="</div></div>";
  });
  h+="</div>";
  if(j.owner){
    h+="<div class='section'><div style='font-weight:800;font-size:15px;margin-bottom:4px'>Stavka</div>"
     +"<div class='muted' style='font-size:12.5px;margin-bottom:12px'>Kurs narxi \u00f7 dars soni \u00d7 foiz = bir dars uchun summa</div>"
     +"<div style='display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end'>"
     +"<div><div class='muted' style='font-size:11.5px;margin-bottom:4px'>Kurs narxi</div>"
     +"<input class='jr-inp' id='svNarx' value='"+(j.narx||0)+"'></div>"
     +"<div><div class='muted' style='font-size:11.5px;margin-bottom:4px'>Dars soni</div>"
     +"<input class='jr-inp' id='svDars' style='width:80px' value='"+(j.dars_soni||0)+"'></div>"
     +"<div><div class='muted' style='font-size:11.5px;margin-bottom:4px'>Kurator foizi</div>"
     +"<input class='jr-inp' id='svFoiz' style='width:80px' value='"+(j.foiz||0)+"'></div>"
     +"<button class='jb on' onclick='jrStavkaSave()'>Saqlash</button>"
     +"<span class='muted' style='font-size:12.5px'>Hozir: <b>"+jrSum(j.stavka)+" so\u2019m</b> har dars, har o\u2019quvchi</span>"
     +"</div></div>";
  }
  h+="<div class='hint'>Davomatda o\u2019quvchi <b>kirdi</b> yoki <b>kechikdi</b> deb belgilansa, o\u2019sha dars uchun kuratorga stavka avtomatik yoziladi. <b>Kelmadi</b> bo\u2019lsa \u2014 yozilmaydi.</div>";
  jrWrap(h);});}

function jrStavkaSave(){
  var b={narx:document.getElementById('svNarx').value,
         dars:document.getElementById('svDars').value,
         foiz:document.getElementById('svFoiz').value};
  jrPost('/admin/jur-stavka-save',b,function(){jrSal();});}

/* ---------- Mashqlar xaritasi ---------- */
var JR_MAPDAY=0, JR_MAPBASE='', JR_MAPNOM={};
function jrMapBack(){jrTab('map');}
function jrMap(d){if(d!==undefined)JR_MAPDAY=d;jrLoad();
  jrGet('/admin/jur-exercises?day='+(JR_MAPDAY||''),function(j){
  JR_MAPDAY=j.day; JR_MAPBASE=j.boshlandi_iso||'';
  var h="<div style='display:flex;flex-wrap:wrap;gap:9px;align-items:center;margin-bottom:12px'>"
   +"<div style='flex:1;min-width:200px'><b style='font-size:17px'>"
   +(j.sana?jrEsc(j.sana):(j.day+"-kun"))+"</b>"
   +"<div class='muted' style='font-size:12px;margin-top:2px'>"+j.day+"-kun \u00b7 "+jrEsc(j.kind_name)
   +(j.boshlandi?(" \u00b7 kurs boshlangan "+jrEsc(j.boshlandi)):"")+"</div></div>"
   +"<button class='jb' onclick='jrMap("+Math.max(1,j.day-1)+")'>\u2039 oldingi</button>"
   +"<button class='jb' onclick='jrMap("+(j.day+1)+")'>keyingi \u203a</button>"
   +((j.kunlar||[]).length?("<select onchange='jrMap(Number(this.value))' style='width:auto;min-width:170px'>"
      +j.kunlar.map(function(x){return "<option value='"+x.d+"'"+(x.d===j.day?" selected":"")+">"
        +x.d+"-kun \u00b7 "+jrEsc(x.sana)+"</option>";}).join('')+"</select>"):"")
   +"</div>";
  h+="<div style='display:flex;flex-wrap:wrap;gap:16px;margin-bottom:12px;font-size:11.5px' class='muted'>"
   +"<span><span class='jr-cell done'>\u2713</span> Bajardi</span>"
   +"<span><span class='jr-cell'></span> Ochmadi</span>"
   +"<span><span class='jr-cell' style='opacity:.45'>\u2013</span> Bu kunga yetmagan</span></div>";
  var grm=jrGroupBy(j.rows||[]);
  if(!grm.length)h+="<div class='hint'>Hali o\u2019quvchi yo\u2019q.</div>";
  grm.forEach(function(gg){
    var gd=0,gt=0;
    gg.list.forEach(function(r){gd+=r.done;gt+=r.jami;});
    var gp=gt?Math.round(gd*100/gt):0;
    h+=jrGHead(gg,"<span style='font-size:12.5px;font-weight:700;color:"+jrPc(gp)+"'>bajarilgan "+gp+"%</span>");
    h+="<div class='jr-tw'><table class='jr-t'><thead><tr><th>O'quvchi</th>";
    (j.cards||[]).forEach(function(c){h+="<th class='c'>"+jrEsc(c.nom)+"</th>";});
    h+="<th class='c'>Jami</th><th></th></tr></thead><tbody>";
    gg.list.forEach(function(r){
      JR_MAPNOM[r.uid]=r.nom;
      h+="<tr><td><b>"+jrEsc(r.nom)+"</b><div class='muted' style='font-size:11px'>"
       +(r.sana?(jrEsc(r.sana)+" \u00b7 "):"")+"ilovada "+(r.app_day||0)+"-kun</div></td>";
      r.items.forEach(function(x){
        var cl=x.holat==='ok'?'done':'';var tx=x.holat==='ok'?'\u2713':(x.holat==='yetmagan'?'\u2013':'');
        var op=x.holat==='yetmagan'?";opacity:.45":"";
        h+="<td class='c'><span class='jr-cell "+cl+"' style='width:30px"+op+"'>"+tx+"</span></td>";});
      var p=r.jami?Math.round(r.done*100/r.jami):0;
      h+="<td class='c' style='font-weight:700;color:"+jrPc(p)+"'>"+r.done+" / "+r.jami+"</td>"
       +"<td class='r'><button class='jb' onclick='jrStudMap("+r.uid+")'>Tarix</button></td></tr>";});
    h+="</tbody></table></div>";
  });
  if((j.stats||[]).length){
    h+="<div class='section' style='margin-top:12px'><div style='font-weight:800;font-size:15px;margin-bottom:8px'>Shu kunda mashqlar bo'yicha</div>";
    j.stats.forEach(function(s){
      h+="<div class='jr-row'><div style='flex:1;min-width:0;font-size:13px;font-weight:650'>"+jrEsc(s.nom)+"</div>"
       +"<span class='muted' style='font-size:12px'>"+s.ok+" / "+s.bor+"</span>"
       +jrBar(s.foiz,jrPc(s.foiz))+"<span style='font-weight:700;color:"+jrPc(s.foiz)+";width:44px;text-align:right'>"+s.foiz+"%</span></div>";});
    h+="</div>";}
  if(j.owner){
    h+="<div class='section' style='margin-top:12px'>"
     +"<div style='font-weight:800;font-size:15px;margin-bottom:4px'>Kurs boshlanish sanasi</div>"
     +"<div class='hint' style='margin-bottom:10px'>1-kun shu sanadan boshlanadi. O\u2019zgartirsangiz hamma kunlarning sanasi suriladi.</div>"
     +"<div style='display:flex;gap:8px;flex-wrap:wrap;align-items:center'>"
     +"<input type='date' id='jm_start' value='"+jrEsc(j.boshlandi_iso||'')+"' style='width:auto'>"
     +"<button class='jb on' onclick='jrStartSave()'>Saqlash</button>"
     +"<span class='muted' style='font-size:12.5px'>hozir: "+jrEsc(j.boshlandi||'belgilanmagan')+"</span></div></div>";}
  h+="<div class='hint' style='margin-top:10px'>Ma'lumot ilovadan avtomatik keladi \u2014 o'quvchi mashqni tugatganda yoziladi. "
   +"Ustoz hech narsa belgilamaydi.</div>";
  jrWrap(h);});}
function jrStartSave(){
  var v=(document.getElementById('jm_start')||{}).value||'';
  if(!v){alert('Sana tanlang');return;}
  jrPost('/admin/jur-course-start',{sana:v,eski:JR_MAPBASE||''},function(r){
    jrMap(JR_MAPDAY||0);});}
function jrStudMap(uid){var nom=JR_MAPNOM[uid]||('ID '+uid);jrLoad();
  jrGet('/admin/jur-student-exercises?uid='+uid,function(j){
  var h="<button class='backbtn' onclick='jrMapBack()'>\u2190 Mashqlar xaritasi</button>"
   +"<h2 style='margin:10px 0 14px'>"+jrEsc(nom)+" \u00b7 bajargan mashqlari</h2>";
  if(!(j.days||[]).length)h+="<div class='hint'>Hali mashq bajarilmagan.</div>";
  h+="<div class='section'>";
  (j.days||[]).forEach(function(d){
    h+="<div class='jr-row' style='align-items:flex-start'>"
     +"<div style='width:92px;flex:0 0 92px'><b>"+d.day+"-kun</b>"
     +"<div class='muted' style='font-size:11px'>"+(d.level==='B1'?'B1\u2013B2':'A1\u2013A2')+(d.date?(' \u00b7 '+jrEsc(d.date)):'')+"</div></div>"
     +"<div style='flex:1;min-width:0;display:flex;flex-wrap:wrap;gap:6px'>";
    (d.items||[]).forEach(function(x){h+=jrChip('\u2713 '+x.nom,'#e3f8ee','#0e8a73');});
    h+="</div></div>";});
  h+="</div>";
  jrWrap(h);});}

/* ---------- 5. Davomat ---------- */
function jrAtt(m){if(m!==undefined)JR.month=m;jrLoad();
  jrGet('/admin/jur-attendance?m='+JR.month,function(j){
  var MO=['yanvar','fevral','mart','aprel','may','iyun','iyul','avgust','sentabr','oktabr','noyabr','dekabr'];
  var h="<div style='display:flex;flex-wrap:wrap;gap:9px;align-items:center;margin-bottom:12px'>"
   +"<div style='flex:1;min-width:0'><b style='font-size:16px'>"+MO[j.month-1]+" "+j.year+"</b></div>"
   +"<button class='jb' onclick='jrAtt("+(JR.month-1)+")'>‹</button>"
   +"<button class='jb' onclick='jrAtt(0)'>Bu oy</button>"
   +"<button class='jb' onclick='jrAtt("+(JR.month+1)+")'>›</button></div>";
  if((j.guruhlar||[]).length){
    h+="<div class='section' style='margin-bottom:12px'>"
     +"<div style='font-weight:800;font-size:15px;margin-bottom:4px'>Davomat belgilash</div>"
     +"<div class='hint' style='margin-bottom:10px'>Guruhni tanlang \u2014 sana, mavzu va har o\u2019quvchi uchun "
     +"<b>Keldi / Kechikdi / Kelmadi</b> ochiladi.</div><div style='display:flex;gap:8px;flex-wrap:wrap'>";
    (j.guruhlar||[]).forEach(function(g){
      h+="<button class='jb on' onclick='jrGLesson("+g.id+")'>"+jrEsc(g.name)+" \u2014 davomat</button>";});
    h+="</div></div>";}
  h+="<div style='display:flex;flex-wrap:wrap;gap:14px;margin-bottom:10px;font-size:11.5px' class='muted'>"
   +"<span><span class='jr-cell done'></span> Keldi</span><span><span class='jr-cell late'></span> Kechikdi</span>"
   +"<span><span class='jr-cell miss'></span> Kelmadi</span><span><span class='jr-cell'></span> Dars yo'q</span></div>";
  var gra=jrGroupBy(j.rows||[]);
  if(!gra.length)h+="<div class='hint'>Hali o’quvchi yo’q.</div>";
  gra.forEach(function(g){
    var gd=0,ga=0;
    g.list.forEach(function(r){gd+=(r.done+r.late);ga+=r.all;});
    var gp=ga?Math.round(gd*100/ga):null;
    h+=jrGHead(g,(gp===null?"<span class='muted' style='font-size:12.5px'>dars yo’q</span>"
      :"<span style='font-size:12.5px;font-weight:700;color:"+jrPc(gp)+"'>davomat "+gp+"%</span>"));
    h+="<div class='jr-tw'><table class='jr-t att'><thead><tr><th>O'quvchi</th>";
    for(var d=1;d<=j.days;d++)h+="<th class='c' style='font-size:10px'>"+d+"</th>";
    h+="<th class='c'>Jami</th></tr></thead><tbody>";
    g.list.forEach(function(r){
      h+="<tr><td><b style='font-size:12.5px'>"+jrEsc(r.name)+"</b></td>";
      for(var d2=1;d2<=j.days;d2++){var v=r.cells[d2];
        var cl=v==='done'?'done':(v==='late'?'late':(v==='missed'?'miss':''));
        var tx=v==='done'?'✓':(v==='late'?'·':(v==='missed'?'✕':''));
        h+="<td class='c'><span class='jr-cell "+cl+"'>"+tx+"</span></td>";}
      var pct=r.all?Math.round((r.done+r.late)*100/r.all):0;
      h+="<td class='c' style='font-weight:700;color:"+jrPc(pct)+"'>"+(r.all?((r.done+r.late)+' / '+r.all):'—')+"</td></tr>";});
    h+="</tbody></table></div>";
  });
  if((j.by_curator||[]).length){
    h+="<div class='section' style='margin-top:12px'><div style='font-weight:800;font-size:15px;margin-bottom:8px'>Kuratorlar bo'yicha</div>";
    j.by_curator.forEach(function(k){h+="<div class='jr-row'><div style='flex:1;min-width:0'><b style='font-size:13px'>"+jrEsc(k.name)+"</b></div>"
      +jrBar(k.pct,jrPc(k.pct))+"<span style='font-weight:700;color:"+jrPc(k.pct)+";width:46px;text-align:right'>"+k.pct+"%</span></div>";});
    h+="</div>";}
  jrWrap(h);});}

/* ---------- 6. To'lov va holat ---------- */
function jrPay(){jrGet('/admin/jur-payments',function(j){
  var s=j.students||[];
  var h="<div class='jr-stats'>"
   +jrStat(s.filter(function(x){return x.status==='active';}).length,'faol','#0e8a73')
   +jrStat(s.filter(function(x){return x.status==='pay_wait';}).length,'to’lov kutilyapti','#b26a00')
   +jrStat(s.filter(function(x){return x.status==='paused';}).length,'to’xtatdi','#5a6378')
   +jrStat((j.archive||[]).length,'arxivda','#c0392b')+"</div>";
  if((j.reminders||[]).length){
    h+="<div class='section' style='margin-bottom:12px;border-color:#f3dfb4'><div style='font-weight:800;font-size:15px;margin-bottom:8px;color:#8a5a00'>Eslatma kerak</div>";
    j.reminders.forEach(function(r){h+="<div class='jr-row'><div style='flex:1;min-width:0;font-size:13px'><b>"+jrEsc(r.name)+"</b> — "+jrEsc(r.t)+"</div>"
      +"<button class='jb' onclick='jrStud("+r.uid+")'>Ochish</button></div>";});
    h+="</div>";}
  h+="<div class='jr-tw'><table class='jr-t'><thead><tr><th>O'quvchi</th><th>Guruh</th><th>Kurator</th><th class='c'>Oy</th><th>Muddat</th><th>Holat</th><th></th></tr></thead><tbody>";
  s.forEach(function(x){
    h+="<tr><td><b>"+jrEsc(x.name)+"</b></td><td style='font-size:12px'>"+jrEsc(x.group||'individual')+"</td>"
     +"<td class='muted' style='font-size:12px'>"+jrEsc(x.teacher||'—')+"</td>"
     +"<td class='c'>"+(x.pay_month?(x.pay_month+'-oy'):'—')+"</td>"
     +"<td style='font-size:12px'>"+jrEsc(x.pay_due||'—')+(x.pay_status==='paid'?' ✓':'')+"</td>"
     +"<td>"+jrStChip(x.status)+"</td>"
     +"<td class='r'><button class='jb' onclick='jrStud("+x.uid+")'>O'zgartirish</button></td></tr>";});
  h+="</tbody></table></div>";
  if((j.archive||[]).length){
    h+="<div class='section' style='margin-top:12px'><div style='font-weight:800;font-size:15px;margin-bottom:4px'>Arxiv</div>"
     +"<div class='hint' style='margin-bottom:8px'>Ma'lumotlari saqlangan. Qaytib kelsa tiklanadi.</div>";
    j.archive.forEach(function(a){h+="<div class='jr-row'><div style='flex:1;min-width:0'><b style='font-size:13px'>"+jrEsc(a.name)+"</b>"
      +"<div class='muted' style='font-size:11px'>"+jrEsc(a.group||'guruhsiz')+" · "+(a.app_day||0)+"-kunda to'xtadi</div></div>"
      +jrStChip(a.status)+"<button class='jb' onclick='jrRestore("+a.uid+")'>Tiklash</button></div>";});
    h+="</div>";}
  jrWrap(h);});}
function jrRestore(uid){if(!confirm('O’quvchi tiklanib, faol holatga o’tsinmi?'))return;
  jrPost('/admin/jur-status-save',{uid:uid,status:'active',reason:'arxivdan tiklandi'},function(){jrPay();});}

/* ---------- O'quvchi kartasi ---------- */
function jrStud(uid){JR.uid=uid;jrLoad();
  jrGet('/admin/jur-student?uid='+uid,function(j){
  jrGet('/admin/jur-groups',function(gg){jrGet('/admin/jur-curators',function(cc){
    jrStudRender(j,gg.groups||[],(cc.curators||[]).map(function(x){return x.username;}));});});});}
function jrStudRender(j,groups,curs){var s=j.student,p=jrPct(s);
  var h="<button class='backbtn' onclick='jrBack()'>← Orqaga</button>"
   +"<div style='display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin:10px 0 14px'>"
   +"<div class='jr-av'>"+jrEsc((s.name||'?').charAt(0).toUpperCase())+"</div>"
   +"<div style='flex:1;min-width:0'><b style='font-size:19px' id='js_nom'>"+jrEsc(s.name)+"</b>"
   +((typeof ROLE==='undefined'||ROLE==='owner')
     ?("<button class='jb' style='margin-left:8px;padding:4px 9px;font-size:11.5px' onclick='jrNameEdit("+s.uid+")'>Ismni o\u2019zgartirish</button>")
     :"")
   +"<div id='js_nomform'></div>"
   +"<div class='muted' style='font-size:12.5px;margin-top:2px'>"+jrEsc(s.tag||'')+" "+jrEsc(s.level||'')+" · "
   +jrEsc(s.group||'individual')+" · kurator "+jrEsc(s.teacher||'—')+"</div></div>"+jrStChip(s.status)+"</div>";
  h+="<div class='jr-stats'>"+jrStat((s.app_day||0)+'-kun','ilovada','#1f54e0')
   +jrStat(s.streak||0,'streak','#0e8a73')+jrStat(p+'%','mashqlar',jrPc(p))
   +jrStat(s.l_done+' / '+s.l_all,'darslar','')+"</div>";

  h+="<div class='jr-cols'><div class='jr-c1'>";
  h+="<div class='section' style='margin-bottom:12px'><div style='font-weight:800;font-size:15px;margin-bottom:8px'>Yangi dars</div>"
   +"<div class='row2'><div><label>Sana</label><input type='date' id='js_date'></div>"
   +"<div><label>Mavzu</label><input id='js_topic' placeholder='Mavzu'></div></div>"
   +"<label style='margin-top:10px;display:block'>Davomat</label>"
   +"<div style='display:flex;gap:7px;flex-wrap:wrap;margin-bottom:8px' id='js_st'>"
   +"<button class='jb on' data-v='done' onclick='jrSSt(this)'>Keldi</button>"
   +"<button class='jb' data-v='late' onclick='jrSSt(this)'>Kechikdi</button>"
   +"<button class='jb' data-v='missed' onclick='jrSSt(this)'>Kelmadi</button></div>"
   +"<textarea id='js_note' placeholder='Izoh' style='min-height:54px'></textarea>"
   +"<button class='act' style='margin-top:8px' onclick='jrSLesson()'>Saqlash</button></div>";
  h+="<div class='section' style='margin-bottom:12px'><div style='font-weight:800;font-size:15px;margin-bottom:8px'>Dars jurnali</div>";
  if(!(j.lessons||[]).length)h+="<div class='muted' style='font-size:13px'>Hali dars yo'q</div>";
  (j.lessons||[]).forEach(function(l){
    var c=l.status==='done'?['#e3f8ee','#0e8a73','Keldi']:(l.status==='late'?['#fdf0d9','#8a5a00','Kechikdi']:['#fdeaea','#c0392b','Kelmadi']);
    h+="<div class='jr-row'><div style='width:86px;flex:0 0 86px'><b style='font-size:12.5px'>"+jrEsc(l.date||'—')+"</b></div>"
     +"<div style='flex:1;min-width:0'><div style='display:flex;gap:7px;align-items:center;flex-wrap:wrap'><b style='font-size:13px'>"+jrEsc(l.topic||'—')+"</b>"+jrChip(c[2],c[0],c[1])+(l.group?jrChip(l.group,'var(--border)','var(--muted)'):'')+"</div>"
     +(l.note?"<div class='muted' style='font-size:12px;margin-top:3px'>"+jrEsc(l.note)+"</div>":"")+"</div>"
     +"<button class='icon-btn' onclick='jrDelLesson("+l.id+")'>🗑</button></div>";});
  h+="</div>";
  h+="<div class='section'><div style='font-weight:800;font-size:15px;margin-bottom:8px'>O'zgarishlar tarixi</div>";
  if(!(j.history||[]).length)h+="<div class='muted' style='font-size:13px'>Hali o'zgarish yo'q</div>";
  (j.history||[]).forEach(function(t){
    var nm={status:'Holat',curator:'Kurator',group:'Guruh',payment:'To’lov'}[t.kind]||t.kind;
    h+="<div class='jr-row'><div style='width:86px;flex:0 0 86px' class='muted'><span style='font-size:11.5px'>"+jrEsc(t.date)+"</span></div>"
     +"<div style='flex:1;min-width:0'><b style='font-size:12.5px'>"+jrEsc(nm)+": "+jrEsc(t.old||'—')+" → "+jrEsc(t.new||'—')+"</b>"
     +"<div class='muted' style='font-size:11.5px;margin-top:2px'>"+jrEsc(t.by||'—')+(t.reason?(" · "+jrEsc(t.reason)):"")+"</div></div></div>";});
  h+="</div></div><div class='jr-c2'>";

  if(typeof ROLE==='undefined'||ROLE==='owner'){
    h+="<div class='section' style='margin-bottom:12px'><div style='font-weight:800;font-size:15px;margin-bottom:4px'>Holat</div>"
     +"<div class='hint' style='margin-bottom:8px'>Holat o'zgarsa tarixga yoziladi.</div><select id='js_status'>"
     +['active','pay_wait','paused','left','done'].map(function(k){return "<option value='"+k+"'"+(s.status===k?' selected':'')+">"+JR_ST[k][0]+"</option>";}).join('')
     +"</select>"
     +"<label style='margin-top:10px;display:block'>Guruh</label><select id='js_group'>"
     +"<option value='0'"+(!s.group_id?' selected':'')+">— guruhsiz (individual) —</option>"
     +groups.map(function(g){return "<option value='"+g.id+"'"+(s.group_id===g.id?' selected':'')+">"+jrEsc(g.name)+" · "+jrEsc(g.curator||'—')+"</option>";}).join('')
     +"</select>"
     +"<label style='margin-top:10px;display:block'>Kurator</label><select id='js_teacher'>"
     +"<option value=''>— yo'q —</option>"
     +curs.map(function(u){return "<option"+(s.teacher===u?' selected':'')+">"+jrEsc(u)+"</option>";}).join('')
     +"</select>"
     +"<label style='margin-top:10px;display:block'>Sababi</label><input id='js_reason' placeholder='masalan: ertalab ishga chiqdi'>"
     +"<button class='act' style='margin-top:10px' onclick='jrStatusSave()'>O'zgarishni saqlash</button></div>";

    h+="<div class='section' style='margin-bottom:12px'><div style='font-weight:800;font-size:15px;margin-bottom:4px'>Kunlar ochilishi</div>"
     +"<div class='hint' style='margin-bottom:9px'>Dostup berilganda birinchi hafta (1\u20137-kun) ochiladi, keyin har hafta yangisi qo\u2018shiladi.</div>"
     +"<div class='jr-sum' style='margin-bottom:10px'>"
     +(s.course_start
        ? ("<b>"+(s.open_day||1)+"-kungacha ochiq</b> <span class='muted'>\u00b7 boshlangan "+jrEsc(s.course_start)+"</span>")
        : "<b>Hamma kun ochiq</b> <span class='muted'>\u00b7 kunlik ochilish yoqilmagan</span>")
     +"</div>"
     +"<div style='display:flex;gap:8px;flex-wrap:wrap'>"
     +"<button class='jb' onclick='jrCourse(&quot;restart&quot;)'>Boshidan boshlash</button>"
     +"<button class='jb' onclick='jrCourse(&quot;all&quot;)'>Hamma kunni ochish</button></div></div>";

    h+="<div class='section' style='margin-bottom:12px'><div style='font-weight:800;font-size:15px;margin-bottom:8px'>To'lovlar</div>";
    if(!(j.payments||[]).length)h+="<div class='muted' style='font-size:13px;margin-bottom:8px'>Hali to'lov yozilmagan</div>";
    (j.payments||[]).forEach(function(p2){
      var c=p2.status==='paid'?['#e3f8ee','#0e8a73','To’landi']:(p2.status==='pending'?['#fdf0d9','#8a5a00','Kutilyapti']:['#eef1f7','#5a6378',p2.status]);
      h+="<div class='jr-row'><div style='flex:1;min-width:0'><b style='font-size:13px'>"+p2.month+"-oy</b>"
       +(p2.period?("<span class='muted' style='font-size:11.5px'> · "+jrEsc(p2.period)+"</span>"):"")
       +"<div class='muted' style='font-size:11.5px;margin-top:2px'>muddat "+jrEsc(p2.due||'—')+(p2.paid?(" · to'landi "+jrEsc(p2.paid)):"")+(p2.amount?(" · "+jrEsc(p2.amount)):"")+"</div></div>"
       +jrChip(c[2],c[0],c[1])
       +(p2.status!=='paid'?("<button class='jb' onclick='jrPayMark("+p2.id+")'>To'landi</button>"):"")+"</div>";});
    h+="<div class='row2' style='margin-top:10px'><div><label>Yangi oy — muddat</label><input type='date' id='jp_due'></div>"
     +"<div><label>Summa (ixtiyoriy)</label><input id='jp_amount' placeholder='masalan: 400 000'></div></div>"
     +"<div style='display:flex;gap:8px;flex-wrap:wrap;margin-top:8px'>"
     +"<button class='jb' onclick='jrPayAdd(\\"pending\\")'>+ Oy qo'shish (kutilyapti)</button>"
     +"<button class='jb' onclick='jrPayAdd(\\"paid\\")'>+ Oy qo'shish (to'landi)</button></div></div>";
  }else{
    h+="<div class='section' style='margin-bottom:12px'>"
     +"<div style='display:flex;align-items:center;gap:8px;margin-bottom:4px'>"
     +"<span style='font-size:13px'>\u2022</span>"
     +"<div style='font-weight:800;font-size:15px'>Ko\u2019rasiz, lekin o\u2019zgartira olmaysiz</div></div>"
     +"<div class='hint' style='margin-bottom:10px'>Bularni markaz hal qiladi. Kerak bo\u2019lsa markazga ayting.</div>";
    function jlock(nom,qiy){
      return "<div class='jr-row'><div style='flex:1;min-width:0'>"
       +"<div class='muted' style='font-size:12px'>"+nom+"</div>"
       +"<div style='font-weight:700;font-size:13.5px;margin-top:2px'>"+qiy+"</div></div>"
       +"<span class='muted' style='font-size:11.5px'>qulflangan</span></div>";}
    h+=jlock('Holati',jrEsc((JR_ST[s.status]||['—'])[0]))
     +jlock('Guruhi',jrEsc(s.group||'individual'))
     +jlock('Kuratori',jrEsc(s.teacher||'—'))
     +jlock('Ilovaga ruxsat',(s.course_start?((s.open_day||1)+'-kungacha ochiq'):'hamma kun ochiq'));
    h+="</div>";
  }

  if((j.written||[]).length){
    h+="<div class='section'><div style='font-weight:800;font-size:15px;margin-bottom:8px'>Oxirgi yozma ishlari</div>";
    j.written.forEach(function(w){
      h+="<div class='jr-row'><div style='flex:1;min-width:0'><b style='font-size:12.5px'>"+jrEsc(w.title||(w.level+' '+w.day+'-kun'))+"</b>"
       +"<div class='muted' style='font-size:11px'>"+jrEsc(w.date)+" · "+jrEsc(w.level)+" "+w.day+"-kun</div></div>"
       +"<b style='color:"+(w.score>=7?'#0e8a73':(w.score>=5?'#b26a00':'#c0392b'))+"'>"+(w.score==null?'—':w.score)+"</b></div>";});
    h+="</div>";}
  h+="</div></div>";
  jrWrap(h);}
function jrSSt(b){document.querySelectorAll('#js_st .jb').forEach(function(x){x.classList.toggle('on',x===b);});}
function jrSLesson(){var st='done';var on=document.querySelector('#js_st .jb.on');if(on)st=on.dataset.v;
  jrPost('/admin/jur-lesson-save',{group_id:0,date:document.getElementById('js_date').value,
    topic:document.getElementById('js_topic').value,note:document.getElementById('js_note').value,
    rows:[{uid:JR.uid,status:st,note:''}]},function(j){if(j&&j.ok)jrStud(JR.uid);else alert('Xato');});}
function jrDelLesson(id){if(!confirm('Bu dars o’chirilsinmi?'))return;
  jrPost('/admin/jur-lesson-del',{id:id},function(){jrStud(JR.uid);});}
function jrNameEdit(uid){
  var cur=(document.getElementById('js_nom')||{}).textContent||'';
  jrB('js_nomform',"<div style='display:flex;gap:7px;flex-wrap:wrap;margin-top:7px'>"
   +"<input id='js_newnom' value=\\""+jrEsc(cur)+"\\" style='flex:1 1 200px;min-width:0' "
   +"onkeydown='if(event.key===&quot;Enter&quot;)jrNameSave("+uid+")'>"
   +"<button class='jb on' onclick='jrNameSave("+uid+")'>Saqlash</button>"
   +"<button class='jb' onclick='jrB(&quot;js_nomform&quot;,&quot;&quot;)'>Bekor</button></div>");
  var e=document.getElementById('js_newnom');if(e)e.focus();}
function jrNameSave(uid){
  var v=(document.getElementById('js_newnom')||{}).value||'';
  if(!v.trim()){alert('Ism bo\u2019sh');return;}
  jrPost('/admin/jur-name-save',{uid:uid,name:v},function(){jrStud(uid);});}
function jrStatusSave(){
  jrPost('/admin/jur-status-save',{uid:JR.uid,status:document.getElementById('js_status').value,
    group_id:parseInt(document.getElementById('js_group').value,10)||0,
    teacher:document.getElementById('js_teacher').value,
    reason:document.getElementById('js_reason').value},function(j){if(j&&j.ok)jrStud(JR.uid);else alert('Xato');});}
function jrCourse(rej){
  var m=(rej==='restart')?'Kunlar boshidan ochila boshlaydimi? Birinchi hafta (1\u20137-kun) ochiq bo\u2018ladi.'
                         :'Hamma kun birdan ochilsinmi?';
  if(!confirm(m))return;
  jrPost('/admin/jur-status-save',{uid:JR.uid,course:rej,
    reason:(document.getElementById('js_reason')||{}).value||''},function(j){
    if(j&&j.ok)jrStud(JR.uid);else alert('Xato');});}
function jrPayMark(id){jrPost('/admin/jur-payment-save',{uid:JR.uid,id:id,status:'paid'},function(){jrStud(JR.uid);});}
function jrPayAdd(st){jrPost('/admin/jur-payment-save',{uid:JR.uid,status:st,
  due:document.getElementById('jp_due').value,amount:document.getElementById('jp_amount').value},function(){jrStud(JR.uid);});}

var vSec='talaffuz';
function vTab(btn){document.querySelectorAll('[data-vsec]').forEach(function(b){b.classList.toggle('on',b===btn);});vSec=btn.dataset.vsec;vLoad(vSec);}
function vEsc(s){return (s==null?'':String(s)).replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;');}
function vLoad(sec){sec=sec||'talaffuz';vSec=sec;
  fetch('/api/videos?section='+sec).then(function(r){return r.json();}).then(function(d){vRender(d.videos||[]);}).catch(function(){});}
function vRender(list){var h='';
  list.forEach(function(v){
    h+='<div class="vcard" data-id="'+v.id+'">'+
      '<div style="font-size:12px;color:#999;margin-bottom:3px;">Nom</div><input class="v-title" value="'+vEsc(v.title)+'"/>'+
      '<div style="font-size:12px;color:#999;margin-bottom:3px;">Tavsif</div><input class="v-descr" value="'+vEsc(v.descr)+'"/>'+
      '<div style="font-size:12px;color:#999;margin-bottom:3px;">YouTube havola</div><input class="v-yt" value="'+vEsc(v.youtube_url)+'" placeholder="https://youtu.be/..."/>'+
      '<div class="vrow">'+(v.task_pdf_url?'<a class="btn-sm" href="'+vEsc(v.task_pdf_url)+'" target="_blank">📄 '+vEsc(v.task_pdf_name||'Vazifa PDF')+'</a><button class="btn-sm" onclick="vTaskRename('+v.id+')">✏️ Nom</button><button class="btn-sm" style="color:#d06b6b" onclick="vTaskDel('+v.id+')">🗑 PDF</button>':'<span class="muted" style="font-size:12px">Vazifa PDF yo\\'q</span>')+
      '<button class="btn-sm" onclick="vTask('+v.id+')">⬆ '+(v.task_pdf_url?'Almashtirish':'PDF yuklash')+'</button>'+
      '<button class="btn-sm" onclick="vMove(this,-1)">↑</button><button class="btn-sm" onclick="vMove(this,1)">↓</button>'+
      '<button class="btn-sm" style="color:#d06b6b" onclick="vDelete('+v.id+')">🗑</button></div></div>';
  });
  document.getElementById('videoList').innerHTML=h||'<div class="muted" style="padding:8px">Dars yo\\'q</div>';}
function vAdd(){fetch('/admin/video-add',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({section:vSec})}).then(function(r){return r.json();}).then(function(){vLoad(vSec);});}
function vDelete(id){if(!confirm('Dars o\\'chirilsinmi?'))return;fetch('/admin/video-delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})}).then(function(){vLoad(vSec);});}
function vTaskDel(id){if(!confirm('Vazifa PDF ochirilsinmi?'))return;fetch('/admin/video-task-delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})}).then(function(r){return r.json();}).then(function(j){if(j&&j.ok)vLoad(vSec);else alert('Xato');});}
function vTaskRename(id){var nm=prompt('PDF nomi:');if(nm===null)return;fetch('/admin/video-task-rename',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id,name:nm})}).then(function(r){return r.json();}).then(function(j){if(j&&j.ok)vLoad(vSec);else alert('Xato');});}
function vMove(btn,dir){var c=btn.closest('.vcard');var s=dir<0?c.previousElementSibling:c.nextElementSibling;if(s&&s.classList.contains('vcard')){if(dir<0)c.parentNode.insertBefore(c,s);else c.parentNode.insertBefore(s,c);}}
function vTask(id){var inp=document.createElement('input');inp.type='file';inp.accept='application/pdf';inp.onchange=function(){if(!inp.files.length)return;var fd=new FormData();fd.append('id',id);fd.append('file',inp.files[0]);fetch('/admin/video-task',{method:'POST',body:fd}).then(function(r){return r.json();}).then(function(j){if(j&&j.ok)vLoad(vSec);else alert('Xato');});};inp.click();}
function vSave(){var cards=document.querySelectorAll('#videoList .vcard');var lessons=[];cards.forEach(function(c){lessons.push({id:c.dataset.id,title:c.querySelector('.v-title').value,descr:c.querySelector('.v-descr').value,youtube_url:c.querySelector('.v-yt').value});});
  fetch('/admin/video-save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({lessons:lessons})}).then(function(r){if(r.ok){var m=document.getElementById('vm');m.style.display='block';setTimeout(function(){m.style.display='none';},1500);}else alert('Xato');});}
function applyTheme(t){var b=document.getElementById('themeBtn');if(t==='light'){document.body.classList.add('light');b.textContent='🌙 Qora fon';}else{document.body.classList.remove('light');b.textContent='☀️ Oq fon';}}
function toggleTheme(){var t=document.body.classList.contains('light')?'dark':'light';try{localStorage.setItem('admin_theme',t);}catch(e){}applyTheme(t);}
(function(){var t='dark';try{t=localStorage.getItem('admin_theme')||'dark';}catch(e){}applyTheme(t);})();

function lsave(day,lv){try{sessionStorage.setItem('lret',JSON.stringify({lv:lv,day:day}));}catch(e){}}
(function(){
  /* dars tahriridan qaytganda o'sha kunni ochamiz */
  var lret=null;try{lret=JSON.parse(sessionStorage.getItem('lret')||'null');sessionStorage.removeItem('lret');}catch(e){}
  if(lret&&lret.lv){ LS.lvl=lret.lv; LS.retDay=lret.day; }
  if(document.getElementById('p-lessons').classList.contains('active')) lsLoad();
})();
var aiAbort=null;

function lsKindName(k){ return {dars:'Dars kuni', audio:'Audirovanie kuni', matn:"O'qish kuni", exam:'Imtihon kuni'}[k] || k; }
function lsKindColor(k){ return {dars:'#1f54e0', audio:'#0e8a73', matn:'#b26a00', exam:'#6b4ef0'}[k] || '#8a93a8'; }
function lsPctColor(p){ return p===100 ? '#25c274' : (p>=60 ? '#f0a922' : '#c0392b'); }
function lsEsc(t){ return String(t==null?'':t).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }

function lsLoad(){
  fetch('/admin/lessons-overview').then(function(r){return r.json();}).then(function(j){
    if(!j||!j.ok){document.getElementById('lsList').innerHTML='<div class="hint" style="padding:14px 6px;">Yuklab bo‘lmadi</div>';return;}
    LS.data = j.levels;
    document.getElementById('lvA1').className = (LS.lvl==='A1'?'on':'');
    document.getElementById('lvB1').className = (LS.lvl==='B1'?'on':'');
    lsRender();
    var a = (LS.data[LS.lvl]||[]);
    var want = LS.retDay ? a.filter(function(d){return d.day===LS.retDay;})[0] : null;
    LS.retDay = null;
    var first = want || a.filter(function(d){return d.pct<100;})[0] || a[0];
    if(first) lsPick(first.day);
  }).catch(function(){
    document.getElementById('lsList').innerHTML='<div class="hint" style="padding:14px 6px;">Yuklab bo‘lmadi</div>';
  });
}

function lsLevel(lv){
  LS.lvl = lv; LS.day = null;
  document.getElementById('lvA1').className = (lv==='A1'?'on':'');
  document.getElementById('lvB1').className = (lv==='B1'?'on':'');
  var sel=document.getElementById('ai_l'); if(sel) sel.value = lv;
  lsRender();
  var a=(LS.data&&LS.data[lv])||[];
  var first = a.filter(function(d){return d.pct<100;})[0] || a[0];
  if(first) lsPick(first.day);
}

function lsRender(){
  if(!LS.data) return;
  var days = LS.data[LS.lvl] || [];
  var q = (document.getElementById('lsq').value||'').trim().toLowerCase();
  if(q) days = days.filter(function(d){
    return String(d.day).indexOf(q)===0 || (d.title||'').toLowerCase().indexOf(q)>=0
        || lsKindName(d.kind).toLowerCase().indexOf(q)>=0;
  });
  var h='', wk=0;
  days.forEach(function(d){
    var w = Math.floor((d.day-1)/7)+1;
    if(w!==wk){ wk=w; h += '<div class="dgrp">'+w+'-hafta</div>'; }
    var pc = lsPctColor(d.pct);
    h += '<button class="drow'+(LS.day===d.day?' on':'')+'" onclick="lsPick('+d.day+')">'
       +   '<span class="dn">'+d.day+'-kun</span>'
       +   '<span class="dmid">'
       +     '<span class="dk" style="color:'+lsKindColor(d.kind)+';font-weight:700;">'+lsKindName(d.kind)+'</span>'
       +     '<span class="dbar"><i style="width:'+d.pct+'%;background:'+pc+';"></i></span>'
       +   '</span>'
       +   '<span class="dpct" style="color:'+pc+';">'+d.pct+'%</span>'
       + '</button>';
  });
  if(!h) h='<div class="hint" style="padding:14px 6px;">Topilmadi</div>';
  document.getElementById('lsList').innerHTML = h;
}

function lsPick(day){
  LS.day = day;
  var d = (LS.data[LS.lvl]||[]).filter(function(x){return x.day===day;})[0];
  if(!d) return;
  lsRender();
  document.getElementById('dTitle').textContent = day+'-kun';
  var kd = document.getElementById('dKind');
  kd.textContent = lsKindName(d.kind);
  kd.style.color = lsKindColor(d.kind);
  document.getElementById('dSub').textContent = (LS.lvl==='A1'?'A1–A2':'B1–B2') + (d.title ? ' · '+d.title : ' · kontent yo‘q');

  var miss = d.parts.filter(function(p){return !p.v;});
  var ch = '<span class="dchip" style="background:rgba(37,194,116,.16);color:#0e8a73;">'+d.pct+'% to‘ldirilgan</span>';
  miss.forEach(function(p){
    ch += '<span class="dchip" style="background:rgba(192,57,43,.14);color:#c0392b;">'+lsEsc(p.name)+' yo‘q</span>';
  });
  if(!miss.length) ch += '<span class="dchip" style="background:rgba(37,194,116,.16);color:#0e8a73;">hammasi joyida</span>';
  document.getElementById('dChips').innerHTML = ch;

  var PART={"Lug'at":'vocab','Iboralar':'formulas','Grammatika':'grammar','Xatolar':'grammar',
            'Audio matn':'audio','Test savoli':'audio','Matnlar':'reading','Savollar':'reading'};
  var sh='';
  d.parts.forEach(function(p){
    var ok = p.v>0, pk = PART[p.name];
    sh += '<div class="dsec">'
        +   '<span class="ddot" style="background:'+(ok?'#25c274':'#c0392b')+';"></span>'
        +   '<span style="flex:1;min-width:0;"><b>'+lsEsc(p.name)+'</b>'
        +     '<s>'+(ok ? p.v+' ta' : 'yo‘q')+'</s></span>'
        +   ((!ok && pk) ? '<button class="btn-sm" data-part="'+pk+'">PDF dan to‘ldirish</button>' : '')
        + '</div>';
  });
  var secBox = document.getElementById('dSecs');
  secBox.innerHTML = sh;
  secBox.querySelectorAll('button[data-part]').forEach(function(b){
    b.addEventListener('click', function(){ lsFillPart(b.getAttribute('data-part'), b); });
  });

  var sel=document.getElementById('ai_l'); if(sel) sel.value = LS.lvl;
  var dd=document.getElementById('ai_d'); if(dd) dd.value = day;

  /* tor ekranda tanlangan kun yuqorida — unga olib chiqamiz */
  if(window.matchMedia && window.matchMedia('(max-width:900px)').matches){
    var top=document.querySelector('.lw-right');
    if(top && top.scrollIntoView) top.scrollIntoView({behavior:'smooth', block:'start'});
  }

  var w=document.getElementById('aiWarn');
  var tasks = d.parts.filter(function(p){return p.name==='Mashqlar';})[0];
  if(w){
    if(tasks && tasks.v>0){
      w.style.display=''; w.style.color='#b26a00';
      w.textContent='Diqqat: bu kunda '+tasks.v+' ta mashq bor. AI to‘ldirsa, ular yangisi bilan almashadi.';
    } else { w.style.display='none'; }
  }
}

async function lsFillPart(part, btn){
  if(!LS.day) return;
  var old = btn.textContent;
  btn.disabled = true; btn.textContent = 'Olinmoqda…';
  try{
    var r = await fetch('/admin/ai-fill-part',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({level:LS.lvl, day:LS.day, part:part})});
    var j = await r.json();
    if(j && j.ok){ btn.textContent='Tayyor'; LS.data=null; LS.retDay=LS.day; lsLoad(); }
    else { btn.disabled=false; btn.textContent=old; alert('Xato: '+((j&&j.error)||r.status)); }
  }catch(e){ btn.disabled=false; btn.textContent=old; alert('Xato: '+e); }
}

function lsOpen(){
  if(!LS.day) return alert('Avval kun tanlang');
  location.href='/admin/lesson?level='+LS.lvl+'&day='+LS.day;
}

async function aiFill(){
  var f=document.getElementById("ai_f");if(!f.files.length)return alert("PDF tanlang");
  var _b=document.getElementById("aiBtn"); if(_b&&_b.disabled)return;
  var lvl=document.getElementById("ai_l").value,day=document.getElementById("ai_d").value;
  var fname=f.files[0].name;
  if(!confirm(lvl+" · "+day+"-kun — "+fname+" dan AI to'ldirsinmi? Avval ko'rib chiqasiz, keyin saqlaysiz."))return;
  var fd=new FormData();fd.append("level",lvl);fd.append("day",day);fd.append("file",f.files[0]);
  var b=document.getElementById("aiBtn");b.disabled=true;b.textContent="🤖 AI ishlayapti...";
  document.getElementById("aiCancel").style.display="inline-block";
  aiAbort=new AbortController();
  try{
    var r=await fetch("/admin/ai-fill",{method:"POST",body:fd,signal:aiAbort.signal});
    var j=await r.json().catch(function(){return {};});
    if(!(r.ok&&j.ok&&j.job)){alert("Xato: "+(j.error||r.status));resetAi();return;}
    var res=null;
    for(var k=0;k<240;k++){
      await new Promise(function(ok){setTimeout(ok,3000);});
      if(!aiAbort)return;
      var sr=await fetch("/admin/ai-fill-status?job="+encodeURIComponent(j.job));
      var sj=await sr.json().catch(function(){return {};});
      if(sj.state==="done"){res=sj;break;}
      if(sj.state==="error"){alert("Xato: "+(sj.error||"noma'lum"));resetAi();return;}
      if(sj.step)b.textContent="🤖 "+sj.step;
    }
    if(!res){alert("Juda uzoq davom etdi. Railway loglarini tekshiring.");resetAi();return;}
    try{sessionStorage.setItem("ai_draft_"+lvl+"_"+day,JSON.stringify(res.data));}catch(e){}
    var NL=String.fromCharCode(10);
    var msg=["Dars tayyorlandi."];
    if(res.tasks_count>0)msg.push("Shu PDF dan "+res.tasks_count+" ta mashq ham ajratildi va saqlandi ('Urok mashqlari' bo'limida).");
    if(res.fixed)msg.push("AI birinchi javobida kamchilik bor edi — avtomatik tuzatildi.");
    if(res.warnings&&res.warnings.length){
      msg.push("");msg.push("DIQQAT, tekshirib chiqing:");
      for(var wi=0;wi<res.warnings.length;wi++)msg.push("  - "+res.warnings[wi]);
    } else { msg.push("Tekshiruv: muammo topilmadi."); }
    alert(msg.join(NL));
    location.href="/admin/lesson?level="+lvl+"&day="+day+"&draft=1";
  }catch(e){if(e.name!=="AbortError")alert("Xato: "+e.message);resetAi();}
}
function resetAi(){var b=document.getElementById("aiBtn");if(b){b.disabled=false;b.textContent="🤖 To'ldirish";}var c=document.getElementById("aiCancel");if(c)c.style.display="none";aiAbort=null;}
function aiCancel(){if(aiAbort)aiAbort.abort();resetAi();}

async function saveReminder(){
  await fetch('/admin/set-reminder',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({hour:document.getElementById('rh').value,text:document.getElementById('rt').value})});
  var m=document.getElementById('rm');m.style.display='block';setTimeout(()=>m.style.display='none',2000);
}
async function saveUI(){
  var o={};document.querySelectorAll('[data-ui]').forEach(el=>{o[el.dataset.ui]=el.value;});
  await fetch('/admin/save-ui',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(o)});
  var m=document.getElementById('uim');m.style.display='block';setTimeout(()=>m.style.display='none',2000);
}
var bcType='text';
function setBc(t){bcType=t;document.querySelectorAll('.seg-btn').forEach(b=>b.classList.toggle('active',b.dataset.t===t));
  document.getElementById('bc-text').style.display=(t==='text')?'block':'none';
  document.getElementById('bc-audio').style.display=(t==='audio')?'block':'none';
  document.getElementById('bc-video').style.display=(t==='video_note')?'block':'none';}
async function sendBroadcast(){
  if(bcType==='text'){
    var t=document.getElementById('bt').value.trim();if(!t)return alert('Matn yozing');
    var btns=[];
    [['b1label','b1type','b1url'],['b2label','b2type','b2url']].forEach(function(ids){
      var lbl=document.getElementById(ids[0]).value.trim();if(!lbl)return;
      btns.push({label:lbl,type:document.getElementById(ids[1]).value,url:document.getElementById(ids[2]).value.trim()});
    });
    var sched=document.getElementById('bc_sched').checked,send_at='';
    if(sched){send_at=document.getElementById('bc_when').value;if(!send_at)return alert('Vaqtni tanlang');}
    var aud=(document.getElementById('bc_audience')||{}).value||'';
    var audTxt=(aud==='a1')?'A1 uchun':((aud==='b1')?'B1 uchun':'hammaga');
    if(!sched&&!confirm(audTxt+' hozir yuborilsinmi?'))return;
    var r=await fetch('/admin/broadcast',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:t,buttons:btns,send_at:send_at,audience:aud})});
    if(r.ok){var j=await r.json();if(j.scheduled){alert('Rejalashtirildi ✓');location.reload();return;}
      document.getElementById('bt').value='';
      ['b1label','b1url','b2label','b2url'].forEach(function(id){var e=document.getElementById(id);if(e)e.value='';});
      var m=document.getElementById('bm');m.textContent='✅ Yuborildi! Maydon tozalandi.';m.style.display='block';setTimeout(function(){m.style.display='none';},2800);}
    else alert('Xato');
  }else{
    if(!confirm('Hammaga yuborilsinmi?'))return;
    var fe=(bcType==='audio')?document.getElementById('baf'):document.getElementById('bvf');
    var ce=(bcType==='audio')?document.getElementById('bac'):document.getElementById('bvc');
    if(!fe.files.length)return alert('Fayl tanlang');
    var fd=new FormData();fd.append('type',bcType);fd.append('caption',ce.value.trim());fd.append('file',fe.files[0]);
    var b=event.target;b.disabled=true;b.textContent='Yuborilyapti...';
    await fetch('/admin/broadcast-media',{method:'POST',body:fd});b.disabled=false;b.textContent='Yuborish';
    var m=document.getElementById('bm');m.style.display='block';setTimeout(function(){m.style.display='none';},2500);
  }
}
function cancelSched(id){if(!confirm('Bu rejalashtirilgan xabar bekor qilinsinmi?'))return;
  fetch('/admin/schedule-cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})}).then(function(){location.reload();});}
var SEG_DATA=null, SEG_TAB='in';
function segEsc(s){return (s==null?'':String(s)).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}
async function loadSegments(){
  var root=document.getElementById('seg-root'); if(!root)return;
  root.innerHTML='<div class="hint">Yuklanmoqda...</div>';
  try{ var r=await fetch('/admin/segments'); SEG_DATA=await r.json(); }
  catch(e){ root.innerHTML='<div class="hint">Xato yuz berdi</div>'; return; }
  segRender();
}
function segTab(t,btn){SEG_TAB=t;document.querySelectorAll('#p-segments .seg-btn').forEach(function(b){b.classList.toggle('active',b===btn);});segRender();}
function segRender(){
  var root=document.getElementById('seg-root'); if(!root||!SEG_DATA)return;
  if(SEG_TAB==='contact'){root.innerHTML=segContact();return;}
  var list=(SEG_TAB==='in')?SEG_DATA.inactive:SEG_DATA.streak;
  var lbl=(SEG_TAB==='in')?'kun kirmaganlar':'kun ketma-ket';
  var h='';
  list.forEach(function(s){
    var uid='seg-'+SEG_TAB+'-'+s.key;
    var chips='';
    s.users.forEach(function(u){chips+='<span class="seg-u">'+segEsc(u.name)+(u.username?' @'+segEsc(u.username):'')+'</span>';});
    if(s.count>s.users.length)chips+='<span class="seg-u">+'+(s.count-s.users.length)+' ta</span>';
    if(!chips)chips='<span class="hint">Hozircha mavjud emas</span>';
    h+='<div class="seg-card"><div class="seg-card-top" onclick="segToggle('+s.key+')">'+
       '<div class="seg-badge">'+s.key+'</div>'+
       '<div style="flex:1"><b>'+s.key+' '+lbl+'</b>'+(s.auto?' <span class="seg-auto-tag">AVTO</span>':'')+'</div>'+
       '<div class="seg-count">'+s.count+'</div></div>'+
       '<div class="seg-card-body" id="'+uid+'" style="display:none">'+
       '<div class="seg-lbl">Foydalanuvchilar</div><div class="seg-users">'+chips+'</div>'+
       '<div class="seg-lbl">Shablon xabar</div>'+
       '<textarea class="seg-ta" id="'+uid+'-tpl">'+segEsc(s.tpl)+'</textarea>'+
       '<div class="seg-actions">'+
       '<button class="act" style="margin:0;width:auto" onclick="segSend('+s.key+',this)">'+s.count+' kishiga yuborish</button>'+
       '<button class="btn-sm" onclick="segMedia('+s.key+',1)">🖼 Rasm</button>'+
       '<button class="btn-sm" onclick="segMedia('+s.key+',2)">🎬 Video</button>'+
       '<button class="btn-sm" onclick="segMedia('+s.key+',3)">🎧 Audio</button>'+
       '<label class="seg-auto-sw"><input type="checkbox" '+(s.auto?'checked':'')+' onchange="segAuto('+s.key+',this.checked)"> Avto</label>'+
       '</div></div></div>';
  });
  root.innerHTML=h;
}
function segContact(){
  var d=SEG_DATA;var h='<div class="seg-card"><div class="seg-card-top" style="cursor:default">'+
    '<div class="seg-badge" style="background:linear-gradient(145deg,#ffb14a,#e88a1a)">'+d.contact_min+'+</div>'+
    '<div style="flex:1"><b>'+d.contact_min+' kundan oshganlar</b><div class="hint">Shaxsan aloqaga chiqish uchun</div></div>'+
    '<div class="seg-count">'+d.contact_count+'</div></div><div class="seg-card-body" style="display:block">';
  if(!d.contact.length)h+='<div class="hint">Hozircha mavjud emas</div>';
  d.contact.forEach(function(u){
    var un=u.username?'<a href="https://t.me/'+segEsc(u.username)+'" target="_blank">@'+segEsc(u.username)+'</a>':'<span class="hint">username topilmadi</span>';
    h+='<div class="seg-contact-row"><span><b>'+segEsc(u.name)+'</b> · ID '+u.id+' · '+u.gap+' kun</span>'+un+'</div>';
  });
  h+='</div></div>';return h;
}
function segToggle(key){var e=document.getElementById('seg-'+SEG_TAB+'-'+key);if(e)e.style.display=(e.style.display==='none')?'block':'none';}
async function segSend(key,btn){
  var tpl=document.getElementById('seg-'+SEG_TAB+'-'+key+'-tpl').value.trim();
  if(!tpl)return alert('Shablon matni kiriting');
  if(!confirm('Shu segmentga hozir yuborilsinmi?'))return;
  btn.disabled=true;var ot=btn.textContent;btn.textContent='Yuborilyapti...';
  try{var r=await fetch('/admin/segment-send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({kind:SEG_TAB,key:key,text:tpl})});var j=await r.json();alert(j.ok?(j.count+' kishiga yuborildi'):'Xato yuz berdi');}
  catch(e){alert('Xato yuz berdi');}
  btn.disabled=false;btn.textContent=ot;
}
async function segAuto(key,on){
  try{await fetch('/admin/segment-save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({kind:SEG_TAB,key:key,auto:on})});}catch(e){}
}
function segMedia(key,code){
  var mtype=['','photo','video','audio'][code];
  var tpl=document.getElementById('seg-'+SEG_TAB+'-'+key+'-tpl').value.trim();
  var kind=SEG_TAB;
  var inp=document.createElement('input');inp.type='file';
  inp.accept=(code===1)?'image/*':(code===2)?'video/*':'audio/*';
  inp.onchange=async function(){
    if(!inp.files.length)return;
    if(!confirm('Media shu segmentga yuborilsinmi?'))return;
    var fd=new FormData();fd.append('kind',kind);fd.append('key',key);fd.append('mtype',mtype);fd.append('caption',tpl);fd.append('file',inp.files[0]);
    try{var r=await fetch('/admin/segment-send-media',{method:'POST',body:fd});var j=await r.json();alert(j.ok?(j.count+' kishiga yuborildi'):'Xato yuz berdi');}
    catch(e){alert('Xato yuz berdi');}
  };
  inp.click();
}
function fileTab(lvl){
  document.querySelectorAll('.ftab').forEach(function(b){b.classList.remove('on-a1','on-b1');});
  var act=document.getElementById('ftab-'+lvl);if(act)act.classList.add(lvl==='B1'?'on-b1':'on-a1');
  var g=document.getElementById('filesGrid');
  if(g){if(lvl==='B1'){g.style.setProperty('--facc','#e42a3b');g.style.setProperty('--facc-soft','#fde8ea');}else{g.style.setProperty('--facc','#1f54e0');g.style.setProperty('--facc-soft','#e8eefc');}}
  document.querySelectorAll('.frow').forEach(function(r){r.style.display=(r.getAttribute('data-fl')===lvl)?'':'none';});
}
async function delFile(level,day){
  if(!confirm(level+" "+day+"-kun faylini o'chirasizmi? (faqat fayl o'chadi, dars saqlanadi)"))return;
  var r=await fetch('/admin/delete-file',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({level:level,day:day})});
  if(r.ok){location.reload();}else{alert('Xato');}
}
fileTab('A1');
</script></body></html>"""
    return html

# ============ DARS TAHRIRLASH SAHIFASI ============
@flask_app.route("/admin/lesson")
@require_admin
def admin_lesson():
    level = request.args.get("level", "A1")
    day = request.args.get("day", "1")
    r2warn = ("" if r2_configured() else "<div class='hint warn'>⚠️ R2 sozlanmagan — audio yuklash ishlamaydi.</div>")
    return LESSON_EDITOR.replace("__LEVEL__", esc(level)).replace("__DAY__", esc(str(day))).replace("__R2WARN__", r2warn)

LESSON_EDITOR = """<!DOCTYPE html><html lang="uz"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0"><title>Dars tahrirlash</title>
<style>
:root{--bg:#0f0f0f;--card:#1a1a1a;--border:#333;--soft:#222;--text:#fff;--muted:#888;--ibg:#111;--ib:#444;--acc:#1D9E75;--acch:#17856a;--accs:#5DCAA5;}
body.light{--bg:#f5f5f0;--card:#fff;--border:#e5e5df;--soft:#eee;--text:#1a1a1a;--muted:#888;--ibg:#fff;--ib:#d5d5cf;--accs:#0a5a40;}
*{box-sizing:border-box;margin:0;padding:0;}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:var(--bg);color:var(--text);padding:18px;max-width:780px;margin:0 auto;}
a.back,.backbtn{color:#2f63ee;text-decoration:none;font-size:15px;font-weight:600;background:rgba(47,99,238,.12);border:none;cursor:pointer;display:inline-flex;align-items:center;gap:6px;font-family:inherit;padding:9px 15px;border-radius:11px;margin-bottom:12px;}
h1{font-size:22px;font-weight:700;margin:6px 0 2px;}
h2{font-size:18px;font-weight:600;margin:6px 0 14px;}
.tag{color:var(--muted);font-size:13px;margin-bottom:16px;}
.screen{display:none;}.screen.on{display:block;}
.scard{display:flex;align-items:center;gap:14px;background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px 16px;margin-bottom:12px;cursor:pointer;}
.ic{width:44px;height:44px;border-radius:11px;display:flex;align-items:center;justify-content:center;font-size:22px;flex-shrink:0;}
.snm{font-size:16px;font-weight:500;}.ssub{font-size:13px;color:var(--muted);margin-top:2px;}
.chev{color:var(--muted);margin-left:auto;font-size:20px;}
label.flbl{font-size:12px;color:var(--muted);display:block;margin:2px 0 4px;}
input,textarea,select{width:100%;background:var(--ibg);border:1px solid var(--ib);border-radius:8px;padding:9px 11px;font-size:14px;color:var(--text);font-family:inherit;}
input.etask{width:18px;height:18px;flex:none;margin:0;padding:0;}
textarea{min-height:96px;resize:vertical;line-height:1.55;}
.fixed{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px 16px;margin-bottom:14px;}
.ecard{position:relative;background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px 16px 16px;margin-bottom:12px;display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;}
.ecard .efield{display:flex;flex-direction:column;min-width:0;}
.ecard .efield.full{grid-column:1/-1;}
.cdelbtn{justify-self:end;grid-column:1/-1;background:transparent;border:none;color:#d06b6b;cursor:pointer;font-size:13px;font-family:inherit;}
.tg-sin{color:#0a5a40;font-weight:500;}.tg-ant{color:#a32d2d;font-weight:500;}.tg-nsv{color:#185fa5;font-weight:500;}.tg-sv{color:#854f0b;font-weight:500;}
.add{background:var(--soft);color:var(--text);border:1.5px dashed var(--ib);border-radius:13px;padding:12px;font-size:14px;font-weight:600;cursor:pointer;width:100%;margin-top:2px;box-shadow:none;transition:border-color .12s ease, background .12s ease, transform .12s ease;}
.add:hover{border-color:#1D9E75;background:rgba(29,158,117,.07);transform:none;box-shadow:none;filter:none;}
.add:active{transform:translateY(1px);box-shadow:none;}
.save{background:var(--acc);color:#fff;border:none;border-radius:10px;padding:14px;font-size:15px;font-weight:700;cursor:pointer;width:100%;margin-top:8px;position:sticky;bottom:10px;}
.save:hover{background:var(--acch);}
.hint{font-size:12px;color:var(--muted);margin:4px 0 10px;}.hint.warn{color:#e0a800;}
.aud{display:flex;align-items:center;gap:10px;padding:10px 0;border-bottom:1px solid var(--soft);flex-wrap:wrap;}
.aud audio{height:34px;max-width:180px;}
.up{background:var(--acc);color:#fff;border:none;border-radius:7px;padding:7px 12px;font-size:12px;cursor:pointer;}
.msg{background:rgba(29,158,117,.15);border:1px solid var(--acc);border-radius:8px;padding:12px;color:var(--accs);font-size:13px;margin-bottom:12px;display:none;}
.subt{font-size:12px;color:var(--muted);letter-spacing:.05em;margin:8px 0 6px;}
</style></head><body>
<script>(function(){var t='dark';try{t=localStorage.getItem('admin_theme')||'dark';}catch(e){}if(t==='light')document.body.classList.add('light');})();</script>
<div id="msg" class="msg">Saqlandi!</div>

<div class="screen on" id="sc-menu">
  <a class="back" href="/admin#lessons">← Darslar</a>
  <h1 id="lt">Dars tahrirlash</h1>
  <div class="tag" id="ltag"></div>
  <div id="draftBanner" style="display:none;background:rgba(29,158,117,.15);border:1px solid var(--acc);border-radius:10px;padding:11px 14px;font-size:13px;color:var(--accs);margin-bottom:12px;">🤖 AI tayyorladi — ko'rib chiqing va <b>Saqlash</b> bossangiz yoziladi. Saqlamaguncha hech narsa o'zgarmaydi.</div>
  <div class="fixed"><label class="flbl">Dars nomi</label><input id="f_title" placeholder="masalan: Tanishuv"></div>

  <div class="scard" onclick="openSec('vocab')"><div class="ic" style="background:#E1F5EE;color:#085041;">🔤</div><div><div class="snm">Lug'at</div><div class="ssub" id="cnt-vocab">0 ta so'z</div></div><span class="chev">›</span></div>
  <div class="scard" onclick="openSec('formulas')"><div class="ic" style="background:#EEEDFE;color:#3C3489;">💬</div><div><div class="snm">Nutq formulalari</div><div class="ssub" id="cnt-formulas">0 ta</div></div><span class="chev">›</span></div>
  <div class="scard" onclick="openSec('audio')"><div class="ic" style="background:#E1F5EE;color:#085041;">🎧</div><div><div class="snm">Audio mashq</div><div class="ssub">Audio + test savollari</div></div><span class="chev">›</span></div>
  <div class="scard" onclick="openSec('speaking')"><div class="ic" style="background:#E6F1FB;color:#0C447C;">🎤</div><div><div class="snm">Gapirish</div><div class="ssub" id="cnt-speaking">0 ta savol</div></div><span class="chev">›</span></div>
  <div class="scard" onclick="openSec('grammar')"><div class="ic" style="background:#FAEEDA;color:#633806;">📘</div><div><div class="snm">Grammatika</div><div class="ssub" id="cnt-grammar">0 ta konstruksiya</div></div><span class="chev">›</span></div>
  <div class="scard" onclick="openSec('reading')"><div class="ic" style="background:#FDE8EA;color:#8a1f2b;">📄</div><div><div class="snm">O'qish mashqi</div><div class="ssub" id="cnt-reading_texts">matn + Правда/Не правда</div></div><span class="chev">›</span></div>
  <div class="scard" onclick="openSec('exam')"><div class="ic" style="background:#E8EEFC;color:#15347e;">🎓</div><div><div class="snm">Imtihon savollari</div><div class="ssub" id="cnt-exam_questions">Imtihon kuni uchun</div></div><span class="chev">›</span></div>
  <div class="scard" onclick="openSec('extra')"><div class="ic" style="background:#FFF1E0;color:#7a4a00;">🔊</div><div><div class="snm">Fonetika · Xatolar · Natijalar</div><div class="ssub">Talaffuz, Xatolar daftari, "Siz nimani o'rgandingiz"</div></div><span class="chev">›</span></div>
  <div style="background:var(--card,#fff);border:1px solid var(--bd,#e5e5df);border-radius:14px;padding:14px 16px;margin-top:8px;">
    <div style="font-size:14px;font-weight:600;margin-bottom:3px;">Ilovada ko'rsatiladigan mashqlar</div>
    <div style="font-size:12px;color:var(--mut,#888);margin-bottom:10px;">Belgilanmagan mashq shu kunda ilovada ko'rinmaydi. Hammasi belgili bo'lsa — barchasi ko'rinadi.</div>
    <div id="w1note" style="display:none;background:#fff8ec;border:1px solid #fad99a;border-radius:10px;padding:10px 12px;margin-bottom:10px;font-size:12px;color:#7a4a00;line-height:1.5;"></div>
    <label style="display:flex;align-items:center;gap:9px;font-size:14px;padding:7px 0;cursor:pointer;"><input type="checkbox" class="etask" data-t="vocab" checked> 🔤 Lug'at</label>
    <label style="display:flex;align-items:center;gap:9px;font-size:14px;padding:7px 0;cursor:pointer;"><input type="checkbox" class="etask" data-t="formula" checked> 💬 Nutq formulalari</label>
    <label style="display:flex;align-items:center;gap:9px;font-size:14px;padding:7px 0;cursor:pointer;"><input type="checkbox" class="etask" data-t="audio" checked> 🎧 Audio mashq</label>
    <label style="display:flex;align-items:center;gap:9px;font-size:14px;padding:7px 0;cursor:pointer;"><input type="checkbox" class="etask" data-t="speaking" checked> 🎤 Gapirish</label>
    <label style="display:flex;align-items:center;gap:9px;font-size:14px;padding:7px 0;cursor:pointer;"><input type="checkbox" class="etask" data-t="grammar" checked> 📚 Grammatika</label>
    <label style="display:flex;align-items:center;gap:9px;font-size:14px;padding:7px 0;cursor:pointer;"><input type="checkbox" class="etask" data-t="reading" checked> 📄 O'qish mashqi</label>
  </div>
  <button class="save" onclick="saveLesson()">💾 Saqlash</button>
  <div style="text-align:center;margin-top:14px;"><button class="backbtn" style="color:#c0392b;background:rgba(192,57,43,.1);" onclick="delLesson()">🗑 Darsni o'chirish</button></div>
</div>

<div class="screen" id="sc-vocab">
  <button class="backbtn" onclick="showMenu()">← Menyu</button><h2>🔤 Lug'at</h2>
  <button id="distBtn" onclick="distributeVocab()" style="width:100%;padding:12px;border-radius:12px;border:none;background:#e8890c;color:#fff;font-size:14px;font-weight:700;cursor:pointer;font-family:inherit;margin-bottom:8px;">🔀 Lug'atni 3 kunga taqsimla (10-10-10)</button>
  <div class="hint" style="margin-bottom:12px;">Faqat yangi kunda (Dush/Pay, 30 so'z) ishlating: 10 so'z shu kunda qoladi, 10 tasi keyingi, 10 tasi undan keyingi kunga o'tadi.</div>
  <div id="L_vocab"></div><button class="add" onclick="addCard('vocab')">+ So'z qo'shish</button>
  <button class="save" onclick="saveLesson(1)">💾 Saqlash</button>
</div>
<div class="screen" id="sc-formulas">
  <button class="backbtn" onclick="showMenu()">← Menyu</button><h2>💬 Nutq formulalari</h2>
  <div class="scard" onclick="openSec('formulalar')"><div class="ic" style="background:#EEEDFE;color:#3C3489;">📝</div><div><div class="snm">Formulalar</div><div class="ssub">Tayyor iboralar</div></div><span class="chev">›</span></div>
  <div class="scard" onclick="openSec('dialogedit')"><div class="ic" style="background:#E7F6EE;color:#0e8a73;">🗨️</div><div><div class="snm">Dialog</div><div class="ssub">Mavzu bo'yicha suhbat (A/B)</div></div><span class="chev">›</span></div>
</div>
<div class="screen" id="sc-formulalar">
  <button class="backbtn" onclick="openSec('formulas')">← Nutq formulalari</button><h2>📝 Formulalar</h2>
  <button id="topupBtnF" onclick="aiTopupFormulas()" style="width:100%;padding:13px;border-radius:12px;border:none;background:#6b4ef0;color:#fff;font-size:14px;font-weight:700;cursor:pointer;font-family:inherit;margin-bottom:8px;">🤖 AI: 10 formulani PDF'dan to'ldir</button>
  <div class="hint" style="margin-bottom:12px;">Faqat formula tayyorlanadi (dialogga tegmaydi). Ko'rib chiqib «Saqlash» bosing.</div>
  <div id="L_formulas"></div><button class="add" onclick="addCard('formulas')">+ Formula qo'shish</button>
  <button class="save" onclick="saveLesson(0)">💾 Saqlash</button>
</div>
<div class="screen" id="sc-dialogedit">
  <button class="backbtn" onclick="openSec('formulas')">← Nutq formulalari</button><h2>🗨️ Dialog</h2>
  <button id="topupBtnD" onclick="aiTopupDialog()" style="width:100%;padding:13px;border-radius:12px;border:none;background:#6b4ef0;color:#fff;font-size:14px;font-weight:700;cursor:pointer;font-family:inherit;margin-bottom:8px;">🤖 AI: dialogni PDF'dan to'ldir</button>
  <div class="hint" style="margin-bottom:12px;">Faqat dialog — «Диалог» jadvalidan A/B qatorlar. Har qator: A yoki B + ruscha + o'zbekcha. Ko'rib chiqib «Saqlash» bosing.</div>
  <div id="L_dialog"></div><button class="add" onclick="addCard('dialog')">+ Dialog qatori qo'shish</button>
  <button class="save" onclick="saveLesson(0)">💾 Saqlash</button>
</div>
<div class="screen" id="sc-audio">
  <button class="backbtn" onclick="showMenu()">← Menyu</button><h2>🎧 Audio mashq</h2>
  <div class="fixed">
    <div class="subt">AUDIO FAYLLAR</div>__R2WARN__
    <div id="audioBox"></div>
  </div>
  <div class="subt">AUDIO SKRIPTLARI (1-2-3 audio)</div>
  <div id="L_audio_scripts"></div><button class="add" onclick="addCard('audio_scripts')">+ Skript qo'shish</button>
  <div class="subt">AUDIROVANIYE TEST SAVOLLARI</div>
  <div id="L_audio_questions"></div><button class="add" onclick="addCard('audio_questions')">+ Savol qo'shish</button>
  <button class="save" onclick="saveLesson(1)">💾 Saqlash</button>
</div>
<div class="screen" id="sc-extra">
  <button class="backbtn" onclick="showMenu()">← Menyu</button><h2>🔊 Qo'shimcha bo'limlar</h2>
  <div class="subt">FONETIKA (PDF dagi «Фонетика» / «Звуки»)</div>
  <div id="L_phonetics"></div><button class="add" onclick="addCard('phonetics')">+ Fonetika mavzusi</button>
  <div class="subt">XATOLAR DAFTARI (Типичные ошибки)</div>
  <div id="L_mistakes"></div><button class="add" onclick="addCard('mistakes')">+ Xato qatori</button>
  <div class="subt">SIZ NIMANI O'RGANDINGIZ (После урока вы умеете)</div>
  <div id="L_can_do"></div><button class="add" onclick="addCard('can_do')">+ Band qo'shish</button>
  <button class="save" onclick="saveLesson(1)">💾 Saqlash</button>
</div>
<div class="screen" id="sc-speaking">
  <button class="backbtn" onclick="showMenu()">← Menyu</button><h2>🎤 Gapirish</h2>
  <div class="fixed"><label class="flbl">Razgovor (AI suhbat boshlash gapi)</label><input id="f_razgovor_start"></div>
  <div class="subt">SAVOLLAR</div>
  <div id="L_speaking_questions"></div><button class="add" onclick="addCard('speaking_questions')">+ Savol qo'shish</button>
  <button class="save" onclick="saveLesson(1)">💾 Saqlash</button>
</div>
<!-- Shadowing ekrani olib tashlandi -->

<div class="screen" id="sc-grammar">
  <button class="backbtn" onclick="showMenu()">← Menyu</button><h2>📘 Grammatika</h2>
  <div class="fixed">
    <label class="flbl" style="display:flex;align-items:center;gap:8px;cursor:pointer;"><input type="checkbox" id="gv_on" class="etask-x" style="width:18px;height:18px;flex:none;margin:0;" onchange="document.getElementById('gv_url').disabled=!this.checked;"> 🎬 Videodars yoqilgan</label>
    <input id="gv_url" placeholder="YouTube link (masalan https://youtu.be/...)" style="margin-top:8px;">
    <div class="flbl" style="margin-top:6px;">Yoqilsa — ilovada grammatika ekrani tepasida video chiqadi.</div>
  </div>
  <button id="topupBtnG" onclick="aiTopupGrammar()" style="width:100%;padding:13px;border-radius:12px;border:none;background:#6b4ef0;color:#fff;font-size:14px;font-weight:700;cursor:pointer;font-family:inherit;margin-bottom:8px;">🤖 AI: PDF'dan grammatika (qoida/jadval) ol</button>
  <div class="hint" style="margin-bottom:12px;">Saqlangan PDF'dagi grammatika qoidalari, formulalar va jadvallarni AI oladi. Ko'rib chiqib «Saqlash» bosing.</div>
  <div id="L_grammar"></div><button class="add" onclick="addCard('grammar')">+ Konstruksiya qo'shish</button>
  <button class="save" onclick="saveLesson(1)">💾 Saqlash</button>
</div>
<div class="screen" id="sc-writing">
  <button class="backbtn" onclick="showMenu()">← Menyu</button><h2>✍️ Yozish mashqi</h2>
  <div class="hint" style="margin-bottom:10px;">Har zadaniya uchun: <b>Ruscha matn</b> (topshiriq), <b>O'zbekcha matn</b> (tarjima), <b>Misol/Namuna javob</b>. Bir nechta zadaniya qo'shsa bo'ladi.</div>
  <div id="L_writing_tasks"></div>
  <button class="add" onclick="addCard('writing_tasks')">+ Zadaniya qo'shish</button>
  <button class="save" onclick="saveLesson(1)">💾 Saqlash</button>
</div>
<div class="screen" id="sc-reading">
  <button class="backbtn" onclick="showMenu()">← Menyu</button><h2>📖 O'qish matnlari</h2>
  <button id="topupBtnR" onclick="aiTopupReading()" style="width:100%;padding:13px;border-radius:12px;border:none;background:#6b4ef0;color:#fff;font-size:14px;font-weight:700;cursor:pointer;font-family:inherit;margin-bottom:8px;">🤖 AI: PDF'dan chteniye (matn + mashq) ol</button>
  <div class="hint" style="margin-bottom:12px;">PDF'dagi «Чтение» qismidan matn va Правда/Не правда topshiriqlarini AI oladi. Ko'rib chiqib «Saqlash» bosing.</div>
  <div id="L_reading_texts"></div><button class="add" onclick="addCard('reading_texts')">+ Matn qo'shish</button>
  <div class="subt" style="margin-top:16px;">TOPSHIRIQLAR — Правда / Не правда</div>
  <div class="hint" style="margin-bottom:8px;">Matnga oid gaplar. Javob: <b>1</b> = Правда (to'g'ri), <b>0</b> = Не правда (noto'g'ri).</div>
  <div id="L_reading_tasks"></div><button class="add" onclick="addCard('reading_tasks')">+ Gap qo'shish</button>
  <button class="save" onclick="saveLesson(1)">💾 Saqlash</button>
</div>
<div class="screen" id="sc-exam">
  <button class="backbtn" onclick="showMenu()">← Menyu</button><h2>🎓 Imtihon savollari</h2>
  <div class="hint" style="margin-bottom:10px;">Imtihon kuni (har 7-kun: 7, 14, 21, 28, 35…) uchun qo'lda savollar. Har savol: savol matni + variantlar (har qatorda bitta) + to'g'ri variant raqami. Bu savollar haftaning lug'ati bilan birga chiqadi.</div>
  <div id="L_exam_questions"></div><button class="add" onclick="addCard('exam_questions')">+ Savol qo'shish</button>
  <button class="save" onclick="saveLesson(1)">💾 Saqlash</button>
</div>

<script>
(function(){var t='dark';try{t=localStorage.getItem('admin_theme')||'dark';}catch(e){}if(t==='light')document.body.classList.add('light');})();
var LEVEL="__LEVEL__",DAY="__DAY__";
document.getElementById('ltag').textContent=LEVEL+' · '+DAY+'-kun';

var SCHEMA={
  vocab:[{k:'stress',l:"So'z — urg'u bilan",big:1,full:1},{k:'ru',l:"So'z (urg'usiz)"},{k:'uz',l:'Tarjima'},{k:'pos',l:'Turkum: ot / sifat / fel'},{k:'passive',l:'Passiv? true / false'},{k:'ex1ru',l:'1-misol (rus)'},{k:'ex1uz',l:'1-misol (uz)'},{k:'ex2ru',l:'2-misol (rus)'},{k:'ex2uz',l:'2-misol (uz)'},{k:'sin',l:'Sinonim',cls:'tg-sin'},{k:'ant',l:'Antonim',cls:'tg-ant'},{k:'nsv',l:'НСВ',cls:'tg-nsv'},{k:'sv',l:'СВ',cls:'tg-sv'},{k:'kx_q',l:"Kontekst gap (B1) — so'z o'rniga ___",a:1,full:1},{k:'kx_a',l:"Kontekst — to'g'ri so'z"},{k:'kx',l:"Kontekst — 3 yanglish variant (har qatorda bitta)",lines:1,full:1}],
  formulas:[{k:'ru',l:'Formula (rus)'},{k:'uz',l:'Tarjima (uz)'},{k:'passive',l:'Passiv? (true/false)'},{k:'ex1ru',l:'1-misol (rus)'},{k:'ex1uz',l:'1-misol (uz)'},{k:'ex2ru',l:'2-misol (rus)'},{k:'ex2uz',l:'2-misol (uz)'}],
  reading_texts:[{k:'level',l:'Sarlavha',full:1},{k:'ru',l:'Ruscha matn',a:1},{k:'uz',l:"O'zbekcha tarjima",a:1}],
  grammar:[{k:'group',l:'Mavzu guruhi (AI to\\'ldiradi)',full:1},{k:'title',l:'Mavzu',full:1},{k:'sub',l:'Izoh',full:1},{k:'intro',l:'Kirish izohi',a:1,full:1},{k:'table',l:'Jadval: 1-qator = sarlavhalar, kataklar | bilan ajratiladi',lines:1,full:1},{k:'note',l:'VNIMANIE izohi',a:1,full:1},{k:'base',l:'Asos shakl'},{k:'res',l:'Natija shakl'},{k:'example',l:'Misol',a:1},{k:'high',l:'Yuqoriroq daraja? (true/false)'}],
  speaking_questions:[{k:'title',l:'Savol (rus)',full:1},{k:'desc',l:'Izoh (uz)'},{k:'format',l:'Format'},{k:'answer',l:'Namuna javob (rus)',a:1,full:1}],
  audio_questions:[{k:'q',l:'Savol',full:1},{k:'options',l:'Variantlar (har qatorda bitta)',lines:1,full:1},{k:'correct',l:"To'g'ri variant raqami"}],
  phonetics:[{k:'title',l:'Mavzu (mas. Звуки Ы и И)',full:1},{k:'intro',l:'Izoh (uz)',a:1,full:1},{k:'pairs',l:'Juft so\\'zlar: har qatorda  rus1 | uz1 | rus2 | uz2',lines:1,full:1},{k:'note',l:'ЗАПОМНИТЕ izohi (uz)',a:1,full:1}],
  mistakes:[{k:'wrong',l:'Noto\\'g\\'ri (rus)',full:1},{k:'right',l:'To\\'g\\'ri (rus)',full:1},{k:'why',l:'Nega (uz)',a:1,full:1}],
  can_do:[{k:'t',l:'Nimani o\\'rgandingiz (uz)',full:1}],
  audio_scripts:[{k:'slot',l:'Audio raqami (1, 2 yoki 3)'},{k:'title',l:'Audio sarlavhasi',full:1},{k:'ru',l:'Skript (rus)',a:1,full:1},{k:'uz',l:"Skript tarjimasi (uz)",a:1,full:1}],
  writing_tasks:[{k:'ru',l:'Ruscha matn (topshiriq)',a:1,full:1},{k:'uz',l:"O'zbekcha matn (tarjima)",a:1,full:1},{k:'sample',l:'Misol / Namuna javob (rus)',a:1,full:1}],
  reading_tasks:[{k:'q',l:'Gap (rus)',full:1},{k:'answer',l:'Javob: 1 = Правда, 0 = Не правда'}],
  dialog:[{k:'sp',l:'Kim gapiryapti (A yoki B)'},{k:'ru',l:'Ruscha',a:1,full:1},{k:'uz',l:"O'zbekcha",a:1,full:1}],
  exam_questions:[{k:'q',l:'Savol (rus)',full:1},{k:'options',l:'Variantlar (har qatorda bitta)',lines:1,full:1},{k:'correct',l:"To'g'ri variant raqami"}]
};
var LISTS=['vocab','formulas','reading_texts','grammar','speaking_questions','audio_questions','audio_scripts','writing_tasks','reading_tasks','dialog','exam_questions','phonetics','mistakes','can_do'];

function addCard(name,it){
  it=it||{};
  if(typeof it==='string')it={t:it};
  if(name==='grammar'&&it.table&&typeof it.table==='object'&&!Array.isArray(it.table)){
    it=JSON.parse(JSON.stringify(it));
    var _ln=[];
    if(it.table.head&&it.table.head.length)_ln.push(it.table.head.join(' | '));
    (it.table.rows||[]).forEach(function(r){_ln.push((r||[]).join(' | '));});
    it.table=_ln;
  }
  if(name==='phonetics'&&Array.isArray(it.pairs)&&it.pairs.length&&typeof it.pairs[0]==='object'){
    it=JSON.parse(JSON.stringify(it));
    it.pairs=it.pairs.map(function(x){return [x.a||'',x.a_uz||'',x.b||'',x.b_uz||''].join(' | ');});
  }
  var sc=SCHEMA[name];var c=document.getElementById('L_'+name);
  var card=document.createElement('div');card.className='ecard';
  var db=document.createElement('button');db.type='button';db.className='cdelbtn';db.textContent="🗑 o'chirish";
  db.onclick=function(){card.remove();updateCounts();};card.appendChild(db);
  sc.forEach(function(f){
    var w=document.createElement('div');w.className='efield'+((f.full||f.a||f.lines)?' full':'');
    var lab=document.createElement('label');lab.className='flbl'+(f.cls?' '+f.cls:'');lab.textContent=f.l;
    var el=(f.a||f.lines)?document.createElement('textarea'):document.createElement('input');
    el.className='lfield';el.dataset.k=f.k;el.dataset.lines=f.lines?1:'';
    if(f.big){el.style.fontSize='18px';el.style.fontWeight='500';}
    var v=it[f.k];if(f.lines&&Array.isArray(v))v=v.join('\\n');el.value=(v==null?'':v);
    w.appendChild(lab);w.appendChild(el);card.appendChild(w);
  });
  card._orig = it;
  c.appendChild(card);updateCounts();
}
function _normBool(v){
  if(typeof v==='boolean')return v;
  if(v==null)return false;
  var t=String(v).trim().toLowerCase();
  return t==='true'||t==='1'||t==='ha'||t==='yes';
}
function collect(name){
  var out=[];document.querySelectorAll('#L_'+name+' .ecard').forEach(function(card){
    var o={},empty=true;
    card.querySelectorAll('.lfield').forEach(function(el){
      var v=el.value;if(el.dataset.lines){o[el.dataset.k]=v.split('\\n').map(function(s){return s.trim();}).filter(Boolean);}else{o[el.dataset.k]=v;}
      if(v&&v.trim())empty=false;
    });
    if(!empty){
      var base = card._orig ? JSON.parse(JSON.stringify(card._orig)) : {};
      for(var kk in o) base[kk]=o[kk];
      o = base;
      ['passive','high'].forEach(function(bk){ if(bk in o) o[bk]=_normBool(o[bk]); });
      if(name==='grammar'){
        if(Array.isArray(o.table)){
          var _r=o.table.map(function(l){return l.split('|').map(function(x){return x.trim();});}).filter(function(r){return r.join('').trim();});
          o.table=_r.length>1?{head:_r[0],rows:_r.slice(1)}:null;
        } else if(!o.table){ o.table=null; }
      }
      if(name==='phonetics'&&Array.isArray(o.pairs)){
        o.pairs=o.pairs.map(function(line){
          var pp=line.split('|').map(function(x){return x.trim();});
          return {a:pp[0]||'',a_uz:pp[1]||'',b:pp[2]||'',b_uz:pp[3]||''};
        }).filter(function(x){return x.a||x.b;});
      }
      out.push(o);
    }
  });
  return out;
}
function cntLen(name){return document.querySelectorAll('#L_'+name+' .ecard').length;}
function updateCounts(){
  var m={vocab:" ta so'z",formulas:" ta",speaking_questions:" ta savol",grammar:" ta konstruksiya",reading_texts:" ta matn",writing_tasks:" ta zadaniya"};
  for(var k in m){var e=document.getElementById('cnt-'+k);if(e)e.textContent=cntLen(k)+m[k];}
}
function openSec(s){document.querySelectorAll('.screen').forEach(function(x){x.classList.remove('on');});document.getElementById('sc-'+s).classList.add('on');window.scrollTo(0,0);}
function showMenu(){updateCounts();openSec('menu');}
async function _aiTopupCall(btn,which){
  if(!btn)return;
  if(!confirm("Saqlangan PDF'dan AI "+(which==='f'?'formula':'dialog')+" tayyorlaydi. Mavjud "+(which==='f'?'formula':'dialog')+" almashadi. Davom etamizmi?"))return;
  var ob=btn.textContent;btn.disabled=true;btn.textContent='⏳ AI ishlayapti (30-60 soniya)...';
  try{
    var r=await fetch('/admin/ai-topup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({level:LEVEL,day:DAY})});
    var j=await r.json();
    if(!j.ok){alert(j.error||'Xato');btn.disabled=false;btn.textContent=ob;return;}
    if(which==='f'){
      if(j.formulas&&j.formulas.length){document.getElementById('L_formulas').innerHTML='';j.formulas.forEach(function(it){addCard('formulas',it);});}
      alert("AI to'ldirdi: "+((j.formulas||[]).length)+" formula. Ko'rib chiqing va Saqlash ni bosing.");
    }else{
      if(j.dialog&&j.dialog.length){document.getElementById('L_dialog').innerHTML='';j.dialog.forEach(function(it){addCard('dialog',it);});}
      alert("AI to'ldirdi: "+((j.dialog||[]).length)+" dialog qatori. Ko'rib chiqing va Saqlash ni bosing.");
    }
    updateCounts();
  }catch(e){alert('Xato: '+e);}
  btn.disabled=false;btn.textContent=ob;
}
function aiTopupFormulas(){_aiTopupCall(document.getElementById('topupBtnF'),'f');}
function aiTopupDialog(){_aiTopupCall(document.getElementById('topupBtnD'),'d');}
async function aiTopupGrammar(){
  var btn=document.getElementById('topupBtnG');if(!btn)return;
  if(!confirm("Grammatika bo'limiga yuklangan PDF'dan AI qoida/jadvalni oladi. Mavjud grammatika almashadi. Davom etamizmi?"))return;
  var ob=btn.textContent;btn.disabled=true;btn.textContent='⏳ AI ishlayapti (30-60 soniya)...';
  try{
    var r=await fetch('/admin/ai-topup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({level:LEVEL,day:DAY,section:'grammar'})});
    var j=await r.json();
    if(!j.ok){alert(j.error||'Xato');btn.disabled=false;btn.textContent=ob;return;}
    if(j.grammar&&j.grammar.length){document.getElementById('L_grammar').innerHTML='';j.grammar.forEach(function(it){addCard('grammar',it);});}
    updateCounts();
    alert("AI to'ldirdi: "+((j.grammar||[]).length)+" konstruksiya. Ko'rib chiqing va Saqlash ni bosing.");
  }catch(e){alert('Xato: '+e);}
  btn.disabled=false;btn.textContent=ob;
}
function distributeVocab(){
  if(!confirm("So'zlar 3 kunga bo'linadi: 10 tasi shu kunda qoladi, 10 tasi keyingi kunga, 10 tasi undan keyingi kunga o'tadi. Keyingi kunlardagi eski lug'at almashadi. Davom etamizmi?"))return;
  var b=document.getElementById('distBtn');b.disabled=true;var ot=b.textContent;b.textContent='Taqsimlanmoqda...';
  fetch('/admin/distribute-vocab',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({level:LEVEL,day:DAY})}).then(function(r){return r.json();}).then(function(j){
    b.disabled=false;b.textContent=ot;
    if(j&&j.ok){alert("Taqsimlandi! "+DAY+"-kun: "+j.counts[0]+" so'z, "+(DAY+1)+"-kun: "+j.counts[1]+" so'z, "+(DAY+2)+"-kun: "+j.counts[2]+" so'z. Sahifani yangilab har kunni tekshiring.");location.reload();}
    else alert((j&&j.error)||'Xato');
  }).catch(function(){b.disabled=false;b.textContent=ot;alert('Xato');});
}
function renderAudio(audios){
  audios=audios||{};var box=document.getElementById('audioBox');box.innerHTML='';
  var slots={audio1:'1-audio',audio2:'2-audio',audio3:'3-audio',audirov:'Audirovaniye (eski)'};
  Object.keys(slots).forEach(function(slot){
    var div=document.createElement('div');div.className='aud';
    var h='<b style="min-width:110px">'+slots[slot]+'</b>';
    if(audios[slot])h+='<audio controls preload="none" src="'+audios[slot]+'"></audio>';else h+='<span class="hint">yuklanmagan</span>';
    div.innerHTML=h;
    var inp=document.createElement('input');inp.type='file';inp.accept='audio/*';inp.style.maxWidth='190px';
    var btn=document.createElement('button');btn.className='up';btn.textContent='Yuklash';
    btn.onclick=function(){uploadAudio(slot,inp,btn);};
    div.appendChild(inp);div.appendChild(btn);
    if(audios[slot]){
      var del=document.createElement('button');del.className='up';del.textContent='O\u2018chirish';
      del.style.background='#fdeaea';del.style.color='#c0392b';
      del.onclick=function(){delAudio(slot,del);};
      div.appendChild(del);
    }
    box.appendChild(div);
  });
}
async function uploadAudio(slot,inp,btn){
  if(!inp.files.length)return alert('Fayl tanlang');
  var fd=new FormData();fd.append('level',LEVEL);fd.append('day',DAY);fd.append('slot',slot);fd.append('file',inp.files[0]);
  var ot=btn.textContent;btn.disabled=true;btn.textContent='Yuklanmoqda\u2026';
  try{
    var r=await fetch('/admin/upload-audio',{method:'POST',body:fd});
    btn.disabled=false;btn.textContent=ot;
    if(r.ok){load();}
    else{var j=await r.json().catch(function(){return{};});alert('Xato: '+(j.error||r.status));}
  }catch(e){btn.disabled=false;btn.textContent=ot;alert('Yuklanmadi. Internet sekin bo\u2018lsa biroz kuting va qayta urining.');}
}
async function delAudio(slot,btn){
  if(!confirm('Shu audio o\u2018chirilsinmi?'))return;
  btn.disabled=true;
  var r=await fetch('/admin/delete-audio',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({level:LEVEL,day:DAY,slot:slot})});
  btn.disabled=false;
  if(r.ok)load();else alert('Xato');
}
function showW1Note(){
  var el=document.getElementById('w1note');if(!el)return;
  var d=parseInt(DAY,10);
  if(d>=1&&d<=7&&W1KIND[d]){
    el.style.display='block';
    el.innerHTML="\u26A0\uFE0F 1\u20137-kunlarda bo'limlarni ilova <b>avtomatik</b> tanlaydi: <b>"+W1KIND[d]+"</b>. Quyidagi belgilashlar bu kunlarda ishlamaydi.";
  } else { el.style.display='none'; }
}
async function runEnrich(btn){
  var ob=btn.textContent; btn.disabled=true; btn.textContent='...';
  try{
    var r=await fetch('/admin/enrich',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({level:LEVEL,day:parseInt(DAY,10)})});
    var j=await r.json();
    btn.disabled=false; btn.textContent=ob;
    if(!j.ok){alert('Xato: '+(j.error||r.status));return;}
    var NL=String.fromCharCode(10);
    var m=['Belgilar qo\\'yildi.'];
    m.push("So'zlar: "+(j.vocab-j.passive)+' ta aktiv, '+j.passive+' ta passiv');
    m.push('Iboralar: '+(j.formulas-j.formulas_passive)+' ta aktiv, '+j.formulas_passive+' ta passiv');
    m.push('Grammatika: '+(j.grammar-j.grammar_high)+' ta qoida, '+j.grammar_high+' ta yuqoriroq daraja');
    if(!j.pdf)m.push('Diqqat: saqlangan PDF topilmadi — aktiv/passiv aniqlanmagan bo\\'lishi mumkin.');
    if(j.after&&j.after.length){m.push('');m.push('Qolgan kamchiliklar:');
      for(var i=0;i<j.after.length;i++)m.push('  - '+j.after[i]);}
    alert(m.join(NL));
    location.reload();
  }catch(e){btn.disabled=false;btn.textContent=ob;alert('Xato: '+e.message);}
}
async function load(){
  var d=null,isDraft=/[?&]draft=1/.test(location.search);
  if(isDraft){try{var raw=sessionStorage.getItem('ai_draft_'+LEVEL+'_'+DAY);if(raw)d=JSON.parse(raw);}catch(e){}}
  if(d){var bn=document.getElementById('draftBanner');if(bn)bn.style.display='block';
    try{var ar=await fetch('/api/content?level='+LEVEL+'&day='+DAY);var ad=await ar.json();d.audios=ad.audios||{};d.materials=ad.materials||{};}catch(e){d.audios={};d.materials={};}}
  else{var r=await fetch('/api/content?level='+LEVEL+'&day='+DAY);d=await r.json();}
  document.getElementById('f_title').value=d.title||'';
  document.getElementById('f_razgovor_start').value=d.razgovor_start||'';
  var gv=d.grammar_video||'';document.getElementById('gv_on').checked=!!gv;var gu=document.getElementById('gv_url');gu.value=gv;gu.disabled=!gv;
  if(!d.writing_tasks||!d.writing_tasks.length){if(d.writing_task||d.writing_sample){d.writing_tasks=[{ru:'',uz:d.writing_task||'',sample:d.writing_sample||''}];}else if(d.writing&&(d.writing.task||d.writing.sample)){d.writing_tasks=[{ru:'',uz:d.writing.task||'',sample:d.writing.sample||''}];}}
  LISTS.forEach(function(n){document.getElementById('L_'+n).innerHTML='';(d[n]||[]).forEach(function(it){addCard(n,it);});});
  var et=d.enabled_tasks;document.querySelectorAll('.etask').forEach(function(c){c.checked=(!et)?true:(et.indexOf(c.dataset.t)!==-1);});
  MATERIALS=d.materials||{};setupMaterials();
  renderAudio(d.audios);updateCounts();
  showW1Note();
}
async function saveLesson(toMenu){
  var et=[];document.querySelectorAll('.etask').forEach(function(c){if(c.checked)et.push(c.dataset.t);});
  var body={level:LEVEL,day:DAY,
    title:document.getElementById('f_title').value,
    shadowing_ru:'',
    shadowing_uz:'',
    razgovor_start:document.getElementById('f_razgovor_start').value,
    grammar_video:(document.getElementById('gv_on').checked?document.getElementById('gv_url').value.trim():''),
    taqlid_type:'audio',
    taqlid_video:'',
    enabled_tasks:(et.length===6)?null:et,
    vocab:collect('vocab'),formulas:collect('formulas'),reading_texts:collect('reading_texts'),
    grammar:collect('grammar'),speaking_questions:collect('speaking_questions'),audio_questions:collect('audio_questions'),
    audio_scripts:collect('audio_scripts'),
    phonetics:collect('phonetics'),mistakes:collect('mistakes'),can_do:collect('can_do').map(function(x){return x.t||'';}).filter(function(x){return x;}),
    writing_tasks:collect('writing_tasks'),reading_tasks:collect('reading_tasks'),dialog:collect('dialog'),
    exam_questions:collect('exam_questions')};
  var r=await fetch('/admin/save-lesson',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  if(r.ok){var m=document.getElementById('msg');m.style.display='block';window.scrollTo(0,0);setTimeout(function(){m.style.display='none';},1800);
    try{sessionStorage.removeItem('ai_draft_'+LEVEL+'_'+DAY);}catch(e){}var bn=document.getElementById('draftBanner');if(bn)bn.style.display='none';
    if(toMenu)showMenu();}
  else alert('Saqlashda xato');
}
async function delLesson(){
  if(!confirm(LEVEL+' '+DAY+'-kun butunlay o\\'chirilsinmi?'))return;
  await fetch('/admin/delete-lesson',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({level:LEVEL,day:DAY})});
  location.href='/admin#lessons';
}
var MATERIALS={};
var MAT_SECS={vocab:'sc-vocab',formula:'sc-formulas',audio:'sc-audio',grammar:'sc-grammar',writing:'sc-writing'};
function setupMaterials(){
  for(var sec in MAT_SECS){
    var screen=document.getElementById(MAT_SECS[sec]);if(!screen)continue;
    var box=screen.querySelector('.matbox');
    if(!box){box=document.createElement('div');box.className='fixed matbox';box.dataset.sec=sec;
      var save=screen.querySelector('.save');if(save)screen.insertBefore(box,save);else screen.appendChild(box);}
    renderMaterial(sec);
  }
}
function renderMaterial(sec){
  var screen=document.getElementById(MAT_SECS[sec]);if(!screen)return;
  var box=screen.querySelector('.matbox');if(!box)return;
  var list=MATERIALS[sec]||[];if(!Array.isArray(list))list=(list&&list.url)?[list]:[];MATERIALS[sec]=list;box.innerHTML='';
  var t=document.createElement('div');t.className='subt';t.textContent="\\uD83D\\uDCCE QO'SHIMCHA MATERIAL (PDF) — 4 tagacha";box.appendChild(t);
  if(!list.length){var hint=document.createElement('div');hint.className='hint';hint.style.marginBottom='6px';hint.textContent="Hozircha material yo'q";box.appendChild(hint);}
  list.forEach(function(m){
    var row=document.createElement('div');row.className='aud';
    var a=document.createElement('a');a.className='btn-sm';a.href=m.url;a.target='_blank';a.textContent="Ko'rish";
    var fn=document.createElement('span');fn.className='hint';fn.style.flex='1';fn.textContent=(m.filename||'')+' ('+m.slot+')';
    var del=document.createElement('button');del.className='up';del.style.background='#c0392b';del.textContent="O'chirish";del.onclick=(function(sl){return function(){delMaterial(sec,sl);};})(m.slot);
    row.appendChild(a);row.appendChild(fn);row.appendChild(del);box.appendChild(row);
  });
  if(list.length<4){
    var row2=document.createElement('div');row2.className='aud';
    var inp=document.createElement('input');inp.type='file';inp.accept='application/pdf';inp.className='matf';inp.style.maxWidth='190px';
    var btn=document.createElement('button');btn.className='up';btn.textContent='Yuklash';btn.onclick=function(){uploadMaterial(sec,btn,inp);};
    row2.appendChild(inp);row2.appendChild(btn);box.appendChild(row2);
  }
}
function nextMatSlot(sec){var used={};(MATERIALS[sec]||[]).forEach(function(x){used[x.slot]=1;});for(var i=1;i<=4;i++){if(!used[i])return i;}return 0;}
async function uploadMaterial(sec,btn,inp){
  if(!inp.files.length)return alert('PDF tanlang');
  var slot=nextMatSlot(sec);if(!slot)return alert('4 tadan ortiq bo\\u2018lmaydi');
  var fd=new FormData();fd.append('level',LEVEL);fd.append('day',DAY);fd.append('section',sec);fd.append('slot',slot);fd.append('file',inp.files[0]);
  btn.disabled=true;btn.textContent='...';
  var r=await fetch('/admin/upload-material',{method:'POST',body:fd});btn.disabled=false;btn.textContent='Yuklash';
  if(r.ok){var j=await r.json();if(!MATERIALS[sec])MATERIALS[sec]=[];MATERIALS[sec].push({slot:slot,url:j.url,filename:j.filename});renderMaterial(sec);}
  else{var j=await r.json().catch(function(){return{};});alert('Xato: '+(j.error||r.status));}
}
async function delMaterial(sec,slot){
  if(!confirm("Material o'chirilsinmi?"))return;
  var r=await fetch('/admin/delete-material',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({level:LEVEL,day:DAY,section:sec,slot:slot})});
  if(r.ok){MATERIALS[sec]=(MATERIALS[sec]||[]).filter(function(x){return x.slot!==slot;});renderMaterial(sec);}else alert('Xato');
}
load();
</script></body></html>
"""

# --- ADMIN API endpoints ---
@flask_app.route("/admin/set-reminder", methods=["POST"])
def admin_set_reminder():
    check_owner()
    data = request.json or {}
    hour = str(data.get("hour", "9")); text = data.get("text", "").strip()
    set_setting("reminder_hour", hour)
    if text: set_setting("reminder_text", text)
    reschedule_reminder(int(hour))
    return {"ok": True}

@flask_app.route("/admin/add-admin", methods=["POST"])
@require_admin
def admin_add_admin():
    check_owner()
    d = request.json or {}
    u = (d.get("username") or "").strip(); p = d.get("password") or ""
    if not u or not p:
        return {"ok": False, "error": "login/parol yo'q"}, 400
    if u == ADMIN_USER:
        return {"ok": False, "error": "bu login band"}, 400
    r = (d.get("role") or "teacher").strip()
    if r not in ("teacher", "jurnal"):
        r = "teacher"
    add_admin_db(u, p, r)
    return {"ok": True}

@flask_app.route("/admin/delete-admin", methods=["POST"])
@require_admin
def admin_delete_admin():
    check_owner()
    d = request.json or {}
    delete_admin_db((d.get("username") or "").strip())
    return {"ok": True}

@flask_app.route("/admin/user-access", methods=["POST"])
@require_admin
def admin_user_access():
    check_owner()
    d = request.json or {}
    try:
        uid = int(d.get("user_id"))
    except Exception:
        return {"ok": False, "error": "user_id"}, 400
    sections = d.get("sections") or []
    mode = d.get("mode") or "trial"
    until = None
    if mode == "dated":
        u = (d.get("until") or "").strip()
        if not u:
            return {"ok": False, "error": "until yo'q"}, 400
        until = u + " 23:59:59"
    set_user_access(uid, sections, mode, until)
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("UPDATE users SET curator_name=%s, lesson_days=%s, lesson_time=%s WHERE user_id=%s",
                    ((d.get("curator_name") or "").strip()[:60], (d.get("lesson_days") or "").strip()[:20],
                     (d.get("lesson_time") or "").strip()[:10], uid))
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print("schedule save:", e)
    if d.get("notify") and mode != "none" and sections:
        try:
            import urllib.request, urllib.parse
            msg = get_ui().get("grant_msg") or DEFAULT_UI["grant_msg"]
            data = urllib.parse.urlencode({"chat_id": uid, "text": msg}).encode()
            urllib.request.urlopen("https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage", data=data, timeout=8)
            mu = get_setting("grant_media_url"); mt = get_setting("grant_media_type")
            if mu and mt:
                meth = {"photo": "sendPhoto", "video": "sendVideo", "audio": "sendAudio"}.get(mt)
                fld = {"photo": "photo", "video": "video", "audio": "audio"}.get(mt)
                if meth:
                    d2 = urllib.parse.urlencode({"chat_id": uid, fld: mu}).encode()
                    urllib.request.urlopen("https://api.telegram.org/bot" + BOT_TOKEN + "/" + meth, data=d2, timeout=15)
        except Exception as e:
            print("grant notify:", e)
    return {"ok": True}

@flask_app.route("/admin/user-block", methods=["POST"])
@require_admin
def admin_user_block():
    check_owner()
    d = request.json or {}
    try:
        uid = int(d.get("user_id"))
    except Exception:
        return {"ok": False, "error": "user_id"}, 400
    set_user_blocked(uid, bool(d.get("blocked", True)))
    return {"ok": True}

@flask_app.route("/admin/toggle-access", methods=["POST"])
@require_admin
def admin_toggle_access():
    check_owner()
    cur = "0" if get_setting("access_enabled") != "0" else "1"
    set_setting("access_enabled", cur)
    return {"ok": True, "access_enabled": cur}

@flask_app.route("/admin/toggle-drip", methods=["POST"])
@require_admin
def admin_toggle_drip():
    check_owner()
    cur = "0" if drip_enabled() else "1"
    set_setting("drip_enabled", cur)
    return {"ok": True, "drip_enabled": cur}

@flask_app.route("/admin/toggle-drip-mode", methods=["POST"])
@require_admin
def admin_toggle_drip_mode():
    check_owner()
    yangi = "day" if drip_mode() == "week" else "week"
    set_setting("drip_mode", yangi)
    return {"ok": True, "drip_mode": yangi}

@flask_app.route("/admin/user-drip", methods=["POST"])
@require_admin
def admin_user_drip():
    """Bitta foydalanuvchiga kunlar bosqichma-bosqich ochilishini yoqish/o'chirish.
    cheklov=False -> course_start tozalanadi, hamma kun ochiq bo'ladi."""
    check_owner()
    d = request.json or {}
    try:
        uid = int(d.get("user_id"))
    except Exception:
        return {"ok": False, "error": "user_id kerak"}, 400
    cheklov = bool(d.get("cheklov"))
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT course_start FROM users WHERE user_id=%s", (uid,))
    r = cur.fetchone()
    if not r:
        cur.close(); conn.close()
        return {"ok": False, "error": "topilmadi"}, 404
    eski = str(r[0] or "")[:10]
    if cheklov:
        sana = (d.get("sana") or "").strip()[:10]
        if sana:
            try:
                yangi = datetime.strptime(sana, "%Y-%m-%d").date()
            except Exception:
                cur.close(); conn.close()
                return {"ok": False, "error": "sana noto'g'ri"}, 400
        else:
            yangi = datetime.now(TASHKENT_TZ).date()
        cur.execute("UPDATE users SET course_start=%s WHERE user_id=%s", (yangi, uid))
        natija = str(yangi)
    else:
        cur.execute("UPDATE users SET course_start=NULL WHERE user_id=%s", (uid,))
        natija = ""
    try:
        jur_log(cur, uid, "course_start", eski, natija, "dostup oynasidan")
    except Exception:
        pass
    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "user_id": uid, "course_start": natija}

@flask_app.route("/admin/drip-min-hafta", methods=["POST"])
@require_admin
def admin_drip_min_hafta():
    check_owner()
    d = request.json or {}
    try:
        hafta = int(d.get("hafta"))
    except Exception:
        return {"ok": False, "error": "hafta son bo'lishi kerak"}, 400
    if not (1 <= hafta <= 15):
        return {"ok": False, "error": "1-15 oralig'ida"}, 400
    set_setting("drip_min_hafta", str(hafta))
    return {"ok": True, "drip_min_hafta": hafta}

@flask_app.route("/admin/video-add", methods=["POST"])
@require_admin
def admin_video_add():
    check_api_auth()
    d = request.json or {}
    sec = d.get("section") or "talaffuz"
    vid = add_video(sec)
    return {"ok": True, "id": vid}

@flask_app.route("/admin/video-save", methods=["POST"])
@require_admin
def admin_video_save():
    check_api_auth()
    d = request.json or {}
    save_videos(d.get("lessons") or [])
    return {"ok": True}

@flask_app.route("/admin/video-delete", methods=["POST"])
@require_admin
def admin_video_delete():
    check_api_auth()
    d = request.json or {}
    try:
        delete_video(int(d.get("id")))
    except Exception:
        return {"ok": False, "error": "id"}, 400
    return {"ok": True}

@flask_app.route("/admin/video-task", methods=["POST"])
@require_admin
def admin_video_task():
    check_api_auth()
    vid = request.form.get("id"); f = request.files.get("file")
    if not (vid and f):
        return {"ok": False, "error": "ma'lumot to'liq emas"}, 400
    if not r2_configured():
        return {"ok": False, "error": "R2 sozlanmagan"}, 400
    try:
        url = upload_video_task_to_r2(f.read(), int(vid))
        set_video_task(int(vid), url, (f.filename or "Vazifa PDF"))
    except Exception as e:
        logger.exception("Video task upload xato")
        return {"ok": False, "error": str(e)}, 500
    return {"ok": True, "url": url}

@flask_app.route("/admin/video-task-delete", methods=["POST"])
@require_admin
def admin_video_task_delete():
    check_api_auth()
    vid = (request.json or {}).get("id")
    if not vid:
        return {"ok": False}, 400
    try:
        if r2_configured():
            get_r2_client().delete_object(Bucket=R2_BUCKET, Key=f"vidtasks/{int(vid)}.pdf")
    except Exception as e:
        print("video task delete R2:", e)
    set_video_task(int(vid), None, None)
    return {"ok": True}

@flask_app.route("/admin/video-task-rename", methods=["POST"])
@require_admin
def admin_video_task_rename():
    check_api_auth()
    d = request.json or {}
    vid = d.get("id"); name = (d.get("name") or "").strip()
    if not vid:
        return {"ok": False}, 400
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE video_lessons SET task_pdf_name=%s WHERE id=%s", (name or None, vid))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

@flask_app.route("/admin/send-personal", methods=["POST"])
def admin_send_personal():
    if not session.get("admin"):
        return {"ok": False}, 403
    d = request.json or {}
    uid = d.get("user_id"); text = (d.get("text") or "").strip()
    if not (uid and text):
        return {"ok": False, "error": "to'liq emas"}, 400
    try:
        import urllib.request, urllib.parse
        data = urllib.parse.urlencode({"chat_id": uid, "text": text}).encode()
        urllib.request.urlopen("https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage", data=data, timeout=8)
    except Exception as e:
        return {"ok": False, "error": str(e)}, 500
    try:
        store_message(int(uid), "out", text)
    except Exception:
        pass
    return {"ok": True}

def upload_grant_media_to_r2(data, ext):
    import time
    key = f"grant/media{ext or '.bin'}"
    e = (ext or "").lstrip(".").lower()
    ct = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp",
          "mp4": "video/mp4", "mov": "video/quicktime", "mp3": "audio/mpeg", "ogg": "audio/ogg",
          "m4a": "audio/mp4", "wav": "audio/wav"}.get(e, "application/octet-stream")
    get_r2_client().put_object(Bucket=R2_BUCKET, Key=key, Body=data, ContentType=ct)
    return f"{R2_PUBLIC_URL}/{key}?v={int(time.time())}"

@flask_app.route("/admin/grant-save", methods=["POST"])
@require_admin
def admin_grant_save():
    check_owner()
    text = (request.form.get("text") or "").strip()
    if text:
        set_setting("grant_msg", text)
    if request.form.get("remove_media") == "1":
        set_setting("grant_media_url", ""); set_setting("grant_media_type", "")
    f = request.files.get("file")
    mtype = (request.form.get("mtype") or "").strip()
    if f and mtype in ("photo", "video", "audio"):
        ext = os.path.splitext(f.filename or "")[1] or ""
        try:
            url = upload_grant_media_to_r2(f.read(), ext)
            set_setting("grant_media_url", url); set_setting("grant_media_type", mtype)
        except Exception as e:
            return {"ok": False, "error": str(e)}, 500
    return {"ok": True, "media_url": get_setting("grant_media_url") or "", "media_type": get_setting("grant_media_type") or ""}

@flask_app.route("/admin/jurnal-students")
def admin_jurnal_students():
    check_api_auth()
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT u.user_id, u.first_name, u.user_label,
        (SELECT MAX(day) FROM user_completions uc WHERE uc.user_id=u.user_id) AS app_day,
        (SELECT COUNT(*) FROM lessons l WHERE l.user_id=u.user_id) AS lc
        FROM users u
        WHERE u.user_label='kurator' OR EXISTS(SELECT 1 FROM lessons l2 WHERE l2.user_id=u.user_id)
        ORDER BY u.first_name NULLS LAST""")
    rows = cur.fetchall(); cur.close(); conn.close()
    out = [{"user_id": r["user_id"], "name": r["first_name"] or ("ID " + str(r["user_id"])),
            "app_day": int(r["app_day"] or 0), "count": int(r["lc"] or 0)} for r in rows]
    return {"ok": True, "students": out}

@flask_app.route("/admin/jurnal-lessons")
def admin_jurnal_lessons():
    check_api_auth()
    uid = request.args.get("uid")
    if not uid:
        return {"ok": False}, 400
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT id, lesson_date, status, topic, note FROM lessons WHERE user_id=%s ORDER BY lesson_date DESC NULLS LAST, id DESC LIMIT 100", (uid,))
    rows = cur.fetchall(); cur.close(); conn.close()
    out = [{"id": r["id"], "date": str(r["lesson_date"] or "")[:10], "status": r["status"] or "done",
            "topic": r["topic"] or "", "note": r["note"] or ""} for r in rows]
    return {"ok": True, "lessons": out}

@flask_app.route("/admin/lesson-add", methods=["POST"])
def admin_lesson_add():
    check_api_auth()
    try:
        d = request.json or {}
        uid = int(d.get("user_id"))
        date = (d.get("date") or "").strip() or None
        status = (d.get("status") or "done").strip()
        topic = (d.get("topic") or "").strip()[:200]
        note = (d.get("note") or "").strip()[:1000]
        conn = get_conn(); cur = conn.cursor()
        mavjud = None
        if date:
            cur.execute("SELECT id FROM lessons WHERE user_id=%s AND lesson_date=%s ORDER BY id DESC LIMIT 1",
                        (uid, date))
            mavjud = cur.fetchone()
        if mavjud:
            cur.execute("UPDATE lessons SET status=%s, topic=%s, note=%s WHERE id=%s",
                        (status, topic, note, mavjud[0]))
        else:
            cur.execute("INSERT INTO lessons (user_id, lesson_date, status, topic, note) VALUES (%s,%s,%s,%s,%s)",
                        (uid, date, status, topic, note))
        conn.commit(); cur.close(); conn.close()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}, 500

@flask_app.route("/admin/lesson-del", methods=["POST"])
def admin_lesson_del():
    check_api_auth()
    try:
        d = request.json or {}
        lid = int(d.get("id"))
        conn = get_conn(); cur = conn.cursor()
        cur.execute("DELETE FROM lessons WHERE id=%s", (lid,))
        conn.commit(); cur.close(); conn.close()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}, 500

# ============================================================
# ===============  O'QUVCHILAR JURNALI (v1)  =================
# ============================================================

JUR_DOW = ["dush", "sesh", "chor", "pay", "jum", "shan", "yak"]

_OWNER_ONLY_PREFIXES = (
    "/admin/users", "/admin/user-", "/admin/grant", "/admin/revoke",
    "/admin/broadcast", "/admin/send-", "/admin/add-admin", "/admin/delete-admin",
    "/admin/set-setting", "/admin/settings", "/admin/toggle-access",
    "/admin/chat", "/admin/segments", "/admin/leaderboard", "/admin/ui-",
    "/admin/scheduled", "/admin/set-user-label", "/admin/access",
)
_JURNAL_ROLE_ALLOWED = (
    "/admin/jur-", "/admin/jurnal-",
)


@flask_app.before_request
def _jur_role_guard():
    """Rol bo'yicha himoya: jurnal roli faqat jurnalni, ustoz esa egasining
    bo'limlariga kira olmaydi. Bu yerda bir joyda to'xtatiladi."""
    p = request.path or ""
    if not p.startswith("/admin"):
        return None
    if p in ("/admin", "/admin/", "/admin/login", "/admin/logout"):
        return None
    r = session.get("role") or ""
    if r == "owner":
        return None
    # Egasi bo'lmagan har qanday rol: faqat ruxsat berilgan manzillar.
    # Ro'yxatda yo'q bo'lsa — yopiq. Yangi endpoint qo'shilganda ham shunday.
    if any(p.startswith(x) for x in _JURNAL_ROLE_ALLOWED):
        return None
    abort(403)


def jur_check():
    if not session.get("admin"):
        abort(401)
    return session.get("role", "owner")


def jur_scope():
    """None -> hamma o'quvchi ko'rinadi (egasi va jurnal roli).
    Aks holda -> faqat shu ustozning o'quvchilari."""
    r = session.get("role", "owner")
    if r in ("owner", "jurnal"):
        return None
    return session.get("uname") or "__hech_kim__"


def _jd(v):
    return str(v)[:10] if v else ""


def jur_guard_user(uid):
    sc = jur_scope()
    if sc is None:
        return True
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM users WHERE user_id=%s AND COALESCE(teacher_username,'')=%s", (uid, sc))
    row = cur.fetchone(); cur.close(); conn.close()
    if not row:
        abort(403)
    return True


def jur_guard_group(gid):
    sc = jur_scope()
    if sc is None:
        return True
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM groups WHERE id=%s AND COALESCE(curator,'')=%s", (gid, sc))
    row = cur.fetchone(); cur.close(); conn.close()
    if not row:
        abort(403)
    return True


def jur_log(cur, uid, kind, old_val, new_val, reason=""):
    cur.execute("""INSERT INTO status_history (user_id, kind, old_val, new_val, reason, by_user)
        VALUES (%s,%s,%s,%s,%s,%s)""",
        (uid, kind, str(old_val or "")[:120], str(new_val or "")[:120],
         str(reason or "")[:300], session.get("uname") or ""))


JUR_STUDENT_SQL = """
SELECT u.user_id, u.first_name, u.username, u.level, u.streak, u.last_seen,
       u.sub_until, COALESCE(u.teacher_username,'') AS tu,
       COALESCE(u.student_status,'active') AS st,
       (SELECT MAX(day) FROM user_completions uc WHERE uc.user_id=u.user_id) AS app_day,
       (SELECT COUNT(*) FROM user_completions uc2 WHERE uc2.user_id=u.user_id) AS app_days,
       (SELECT COUNT(*) FROM lessons l WHERE l.user_id=u.user_id AND COALESCE(l.status,'done')='done') AS l_done,
       (SELECT COUNT(*) FROM lessons l2 WHERE l2.user_id=u.user_id) AS l_all,
       (SELECT COUNT(*) FROM exercise_completions e WHERE e.user_id=u.user_id) AS ex_done,
       (SELECT ROUND(AVG(CASE WHEN ai_json->>'score' ~ '^[0-9]+([.][0-9]+)?$'
                THEN (ai_json->>'score')::numeric END),1)
          FROM task_answers ta WHERE ta.user_id=u.user_id) AS yozma,
       (SELECT g.name FROM group_members gm JOIN groups g ON g.id=gm.group_id
          WHERE gm.user_id=u.user_id AND gm.left_at IS NULL ORDER BY gm.joined_at DESC LIMIT 1) AS grp,
       (SELECT gm2.group_id FROM group_members gm2
          WHERE gm2.user_id=u.user_id AND gm2.left_at IS NULL ORDER BY gm2.joined_at DESC LIMIT 1) AS grp_id,
       (SELECT p.status FROM payments p WHERE p.user_id=u.user_id
          ORDER BY p.month_no DESC LIMIT 1) AS pay_st,
       (SELECT p2.month_no FROM payments p2 WHERE p2.user_id=u.user_id
          ORDER BY p2.month_no DESC LIMIT 1) AS pay_month,
       (SELECT p3.due_date FROM payments p3 WHERE p3.user_id=u.user_id
          ORDER BY p3.month_no DESC LIMIT 1) AS pay_due
FROM users u
"""


def jur_student_obj(r):
    return {
        "uid": r["user_id"],
        "name": r["first_name"] or ("ID " + str(r["user_id"])),
        "tag": ("@" + r["username"]) if r.get("username") else "",
        "level": (r["level"] or "").upper(),
        "teacher": r["tu"],
        "status": r["st"] or "active",
        "app_day": int(r["app_day"] or 0),
        "app_days": int(r["app_days"] or 0),
        "streak": int(r["streak"] or 0),
        "ex_done": int(r["ex_done"] or 0),
        "yozma": (float(r["yozma"]) if r["yozma"] is not None else None),
        "l_done": int(r["l_done"] or 0),
        "l_all": int(r["l_all"] or 0),
        "group": r["grp"] or "",
        "group_id": r["grp_id"],
        "pay_status": r["pay_st"] or "",
        "pay_month": int(r["pay_month"] or 0),
        "pay_due": _jd(r["pay_due"]),
        "last_seen": _jd(r["last_seen"]),
        "sub_until": _jd(r["sub_until"]),
    }


def jur_fetch_students(where_extra="", params=(), archived=False):
    sc = jur_scope()
    wh = []
    pr = list(params)
    if sc is not None:
        wh.append("COALESCE(u.teacher_username,'')=%s")
        pr.append(sc)
    if archived:
        wh.append("COALESCE(u.student_status,'active') IN ('left','done')")
    else:
        wh.append("COALESCE(u.student_status,'active') NOT IN ('left','done')")
        wh.append("NOT COALESCE(u.jur_hide, FALSE)")
        wh.append("(COALESCE(u.teacher_username,'')<>'' OR u.user_label='kurator'"
                  " OR EXISTS(SELECT 1 FROM lessons lx WHERE lx.user_id=u.user_id)"
                  " OR EXISTS(SELECT 1 FROM group_members gx WHERE gx.user_id=u.user_id AND gx.left_at IS NULL))")
    if where_extra:
        wh.append(where_extra)
    sql = JUR_STUDENT_SQL + (" WHERE " + " AND ".join(wh) if wh else "") + " ORDER BY u.first_name NULLS LAST"
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(sql, tuple(pr))
    rows = cur.fetchall(); cur.close(); conn.close()
    out = [jur_student_obj(r) for r in rows]
    if sc is not None:
        for s in out:
            s["pay_status"] = ""; s["pay_month"] = 0; s["pay_due"] = ""
            if s["status"] == "pay_wait":
                s["status"] = "active"
    return out


@flask_app.route("/admin/jur-overview")
def jur_overview():
    jur_check()
    sc = jur_scope()
    studs = jur_fetch_students()
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    if sc is None:
        cur.execute("SELECT username, role FROM admins WHERE role IN ('teacher','jurnal') ORDER BY username")
        kur = [dict(x) for x in cur.fetchall()]
    else:
        kur = [{"username": sc, "role": "teacher"}]
    cur.execute("SELECT id, name, curator, COALESCE(level,'') AS level FROM groups WHERE COALESCE(status,'active')='active'")
    grs = [dict(x) for x in cur.fetchall()]
    cur.close(); conn.close()

    by = {}
    for k in kur:
        by[k["username"]] = {"username": k["username"], "role": k["role"], "students": [], "groups": 0}
    for g in grs:
        if g["curator"] in by:
            by[g["curator"]]["groups"] += 1
    yetim = []
    for s in studs:
        t = s["teacher"]
        if t and t in by:
            by[t]["students"].append(s)
        else:
            yetim.append(s)

    n_pay = sum(1 for s in studs if s["status"] == "pay_wait")
    n_pause = sum(1 for s in studs if s["status"] == "paused")
    n_risk = sum(1 for s in studs if s["app_day"] and s["l_all"] and (s["l_done"] * 1.0 / max(s["l_all"], 1)) < 0.6)
    return {"ok": True, "role": session.get("role", "owner"), "me": session.get("uname") or "",
            "curators": list(by.values()), "ungrouped": yetim,
            "stats": {"students": len(studs), "curators": len(by), "groups": len(grs),
                      "pay_wait": n_pay, "paused": n_pause, "risk": n_risk}}


@flask_app.route("/admin/jur-groups")
def jur_groups():
    jur_check()
    sc = jur_scope()
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    hammasi = (request.args.get("all") == "1")
    wh = "" if hammasi else " WHERE COALESCE(status,'active')='active'"
    if sc is None:
        cur.execute("SELECT * FROM groups" + wh + " ORDER BY COALESCE(status,'active'), name")
    else:
        cur.execute("SELECT * FROM groups WHERE COALESCE(curator,'')=%s"
                    + ("" if hammasi else " AND COALESCE(status,'active')='active'")
                    + " ORDER BY name", (sc,))
    grs = [dict(x) for x in cur.fetchall()]
    ids = [g["id"] for g in grs] or [-1]
    cur.execute("SELECT group_id, dow, time_str, duration FROM group_schedule WHERE group_id = ANY(%s) ORDER BY dow", (ids,))
    sch = cur.fetchall()
    cur.execute("""SELECT gm.group_id, gm.user_id, u.first_name,
        (SELECT MAX(day) FROM user_completions uc WHERE uc.user_id=gm.user_id) AS app_day
        FROM group_members gm JOIN users u ON u.user_id=gm.user_id
        WHERE gm.group_id = ANY(%s) AND gm.left_at IS NULL""", (ids,))
    mem = cur.fetchall()
    cur.close(); conn.close()

    smap = {}
    for s in sch:
        smap.setdefault(s["group_id"], []).append(
            {"dow": s["dow"], "time": s["time_str"] or "", "dur": s["duration"] or 60})
    mmap = {}
    for m in mem:
        mmap.setdefault(m["group_id"], []).append(
            {"uid": m["user_id"], "name": m["first_name"] or ("ID " + str(m["user_id"])),
             "app_day": int(m["app_day"] or 0)})
    out = []
    for g in grs:
        ms = mmap.get(g["id"], [])
        days = sorted(smap.get(g["id"], []), key=lambda x: x["dow"])
        out.append({
            "id": g["id"], "name": g["name"], "level": (g.get("level") or "").upper(),
            "curator": g.get("curator") or "", "paket": int(g.get("paket") or 12),
            "max": int(g.get("max_students") or 8), "status": g.get("status") or "active",
            "start": _jd(g.get("start_date")), "schedule": days,
            "members": ms, "count": len(ms),
            "avg_day": (round(sum(x["app_day"] for x in ms) / len(ms)) if ms else 0),
        })
    return {"ok": True, "groups": out}


@flask_app.route("/admin/jur-group")
def jur_group_one():
    jur_check()
    gid = int(request.args.get("id") or 0)
    jur_guard_group(gid)
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM groups WHERE id=%s", (gid,))
    g = cur.fetchone()
    if not g:
        cur.close(); conn.close(); return {"ok": False, "error": "guruh topilmadi"}, 404
    cur.execute("SELECT dow, time_str, duration FROM group_schedule WHERE group_id=%s ORDER BY dow", (gid,))
    sch = [{"dow": x["dow"], "time": x["time_str"] or "", "dur": x["duration"] or 60} for x in cur.fetchall()]
    cur.execute("SELECT user_id FROM group_members WHERE group_id=%s AND left_at IS NULL", (gid,))
    uids = [x["user_id"] for x in cur.fetchall()] or [-1]
    cur.execute(JUR_STUDENT_SQL + " WHERE u.user_id = ANY(%s) ORDER BY u.first_name NULLS LAST", (uids,))
    mem = [jur_student_obj(r) for r in cur.fetchall()]
    cur.execute("""SELECT lesson_date, topic, note, COUNT(*) AS n,
        SUM(CASE WHEN COALESCE(status,'done')='done' THEN 1 ELSE 0 END) AS done,
        SUM(CASE WHEN status='late' THEN 1 ELSE 0 END) AS late,
        SUM(CASE WHEN status='missed' THEN 1 ELSE 0 END) AS missed
        FROM lessons WHERE group_id=%s GROUP BY lesson_date, topic, note
        ORDER BY lesson_date DESC NULLS LAST LIMIT 40""", (gid,))
    dars = [{"date": _jd(x["lesson_date"]), "topic": x["topic"] or "", "note": x["note"] or "",
             "n": int(x["n"]), "done": int(x["done"] or 0), "late": int(x["late"] or 0),
             "missed": int(x["missed"] or 0)} for x in cur.fetchall()]
    cur.execute("""SELECT user_id, lesson_date, COALESCE(status,'done') AS status FROM lessons
        WHERE group_id=%s AND lesson_date IS NOT NULL ORDER BY lesson_date""", (gid,))
    grid = [{"uid": x["user_id"], "date": _jd(x["lesson_date"]), "status": x["status"]} for x in cur.fetchall()]
    cur.close(); conn.close()
    return {"ok": True, "group": {
        "id": g["id"], "name": g["name"], "level": (g.get("level") or "").upper(),
        "curator": g.get("curator") or "", "paket": int(g.get("paket") or 12),
        "max": int(g.get("max_students") or 8), "status": g.get("status") or "active",
        "start": _jd(g.get("start_date")), "schedule": sch},
        "members": mem, "lessons": dars, "grid": grid,
        "stavka": kur_stavka()["stavka"]}


@flask_app.route("/admin/jur-group-save", methods=["POST"])
def jur_group_save():
    check_owner()
    d = request.json or {}
    gid = int(d.get("id") or 0)
    name = (d.get("name") or "").strip()[:80]
    if not name:
        return {"ok": False, "error": "guruh nomini yozing"}, 400
    level = (d.get("level") or "A1").strip()[:10]
    curator = (d.get("curator") or "").strip()[:60]
    paket = int(d.get("paket") or 12)
    maxs = int(d.get("max") or 8)
    start = (d.get("start") or "").strip() or None
    status = (d.get("status") or "active").strip()[:20]
    sch = d.get("schedule") or []
    mem = [int(x) for x in (d.get("members") or [])]
    if gid:
        jur_guard_group(gid)
    elif jur_scope() is not None:
        curator = jur_scope()
    conn = get_conn(); cur = conn.cursor()
    if gid:
        cur.execute("""UPDATE groups SET name=%s, level=%s, curator=%s, paket=%s,
            max_students=%s, start_date=%s, status=%s WHERE id=%s""",
            (name, level, curator, paket, maxs, start, status, gid))
    else:
        cur.execute("""INSERT INTO groups (name, level, curator, paket, max_students, start_date, status)
            VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (name, level, curator, paket, maxs, start, status))
        gid = cur.fetchone()[0]
    cur.execute("DELETE FROM group_schedule WHERE group_id=%s", (gid,))
    for s in sch:
        try:
            dw = int(s.get("dow"))
        except Exception:
            continue
        if dw < 0 or dw > 6:
            continue
        cur.execute("INSERT INTO group_schedule (group_id, dow, time_str, duration) VALUES (%s,%s,%s,%s)",
                    (gid, dw, (s.get("time") or "")[:10], int(s.get("dur") or 60)))
    cur.execute("SELECT user_id FROM group_members WHERE group_id=%s AND left_at IS NULL", (gid,))
    bor = set(x[0] for x in cur.fetchall())
    yangi = set(mem)
    for uid in (yangi - bor):
        cur.execute("""INSERT INTO group_members (group_id, user_id, joined_at) VALUES (%s,%s,CURRENT_DATE)
            ON CONFLICT (group_id, user_id) DO UPDATE SET left_at=NULL, joined_at=CURRENT_DATE""", (gid, uid))
        cur.execute("UPDATE group_members SET left_at=CURRENT_DATE WHERE user_id=%s AND group_id<>%s AND left_at IS NULL", (uid, gid))
        if curator:
            cur.execute("UPDATE users SET teacher_username=%s, curator_name=%s WHERE user_id=%s", (curator, curator, uid))
        jur_log(cur, uid, "group", "", name, "guruhga qo'shildi")
    for uid in (bor - yangi):
        cur.execute("UPDATE group_members SET left_at=CURRENT_DATE WHERE group_id=%s AND user_id=%s", (gid, uid))
        jur_log(cur, uid, "group", name, "", "guruhdan chiqarildi")
    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "id": gid}


@flask_app.route("/admin/jur-group-del", methods=["POST"])
def jur_group_del():
    check_owner()
    gid = int((request.json or {}).get("id") or 0)
    jur_guard_group(gid)
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE groups SET status='archived' WHERE id=%s", (gid,))
    cur.execute("UPDATE group_members SET left_at=CURRENT_DATE WHERE group_id=%s AND left_at IS NULL", (gid,))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}


@flask_app.route("/admin/jur-candidates")
def jur_candidates():
    jur_check()
    q = (request.args.get("q") or "").strip().lower()
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    sql = """SELECT u.user_id, u.first_name, u.username, u.level,
        COALESCE(u.student_status,'active') AS st,
        (SELECT MAX(day) FROM user_completions uc WHERE uc.user_id=u.user_id) AS app_day,
        (SELECT g.name FROM group_members gm JOIN groups g ON g.id=gm.group_id
           WHERE gm.user_id=u.user_id AND gm.left_at IS NULL LIMIT 1) AS grp
        FROM users u WHERE COALESCE(u.student_status,'active') NOT IN ('left')"""
    pr = []
    if q:
        sql += " AND (LOWER(COALESCE(u.first_name,'')) LIKE %s OR LOWER(COALESCE(u.username,'')) LIKE %s)"
        pr += ["%" + q + "%", "%" + q + "%"]
    sql += " ORDER BY u.last_active DESC NULLS LAST LIMIT 60"
    cur.execute(sql, tuple(pr))
    rows = cur.fetchall(); cur.close(); conn.close()
    return {"ok": True, "students": [{
        "uid": r["user_id"], "name": r["first_name"] or ("ID " + str(r["user_id"])),
        "tag": ("@" + r["username"]) if r["username"] else "",
        "level": (r["level"] or "").upper(), "app_day": int(r["app_day"] or 0),
        "group": r["grp"] or "", "status": r["st"]} for r in rows]}


@flask_app.route("/admin/jur-calendar")
def jur_calendar():
    jur_check()
    sc = jur_scope()
    try:
        off = int(request.args.get("w") or 0)
    except Exception:
        off = 0
    today = datetime.now().date()
    mon = today - timedelta(days=today.weekday()) + timedelta(days=7 * off)
    sun = mon + timedelta(days=6)
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    if sc is None:
        cur.execute("SELECT * FROM groups WHERE COALESCE(status,'active')='active' ORDER BY name")
    else:
        cur.execute("SELECT * FROM groups WHERE COALESCE(status,'active')='active' AND COALESCE(curator,'')=%s ORDER BY name", (sc,))
    grs = [dict(x) for x in cur.fetchall()]
    ids = [g["id"] for g in grs] or [-1]
    cur.execute("SELECT group_id, dow, time_str FROM group_schedule WHERE group_id = ANY(%s) ORDER BY dow", (ids,))
    sch = cur.fetchall()
    cur.execute("""SELECT gm.group_id, COUNT(*) AS n FROM group_members gm
        WHERE gm.group_id = ANY(%s) AND gm.left_at IS NULL GROUP BY gm.group_id""", (ids,))
    cnt = {x["group_id"]: int(x["n"]) for x in cur.fetchall()}
    # individual o'quvchilar (guruhsiz) jadvali
    if sc is None:
        cur.execute("""SELECT user_id, first_name, COALESCE(lesson_days,'') AS d, COALESCE(lesson_time,'') AS t,
            COALESCE(teacher_username,'') AS tu FROM users
            WHERE COALESCE(lesson_days,'')<>'' AND COALESCE(student_status,'active') NOT IN ('left','done')""")
    else:
        cur.execute("""SELECT user_id, first_name, COALESCE(lesson_days,'') AS d, COALESCE(lesson_time,'') AS t,
            COALESCE(teacher_username,'') AS tu FROM users
            WHERE COALESCE(lesson_days,'')<>'' AND COALESCE(student_status,'active') NOT IN ('left','done')
            AND COALESCE(teacher_username,'')=%s""", (sc,))
    yakka = [dict(x) for x in cur.fetchall()]
    cur.execute("""SELECT l.lesson_date, l.group_id, COALESCE(l.status,'done') AS status,
        COUNT(*) AS n, g.name AS gname, g.curator AS gcur
        FROM lessons l LEFT JOIN groups g ON g.id=l.group_id
        WHERE l.lesson_date BETWEEN %s AND %s
        GROUP BY l.lesson_date, l.group_id, l.status, g.name, g.curator
        ORDER BY l.lesson_date""", (mon, sun))
    fakt = [{"date": _jd(x["lesson_date"]), "group_id": x["group_id"], "status": x["status"],
             "n": int(x["n"]), "name": x["gname"] or "", "curator": x["gcur"] or ""} for x in cur.fetchall()]
    cur.close(); conn.close()

    smap = {}
    for s in sch:
        smap.setdefault(s["group_id"], {})[s["dow"]] = s["time_str"] or ""
    jadval = [{"id": g["id"], "name": g["name"], "curator": g.get("curator") or "",
               "level": (g.get("level") or "").upper(), "count": cnt.get(g["id"], 0),
               "days": [smap.get(g["id"], {}).get(i, "") for i in range(7)]} for g in grs]
    hafta = []
    for i in range(7):
        dd = mon + timedelta(days=i)
        items = []
        for g in jadval:
            t = g["days"][i]
            if t:
                items.append({"time": t, "name": g["name"], "curator": g["curator"],
                              "kind": "group", "id": g["id"],
                              "sub": str(g["count"]) + " o'quvchi · " + (g["curator"] or "—")})
        for y in yakka:
            if JUR_DOW[i] in [x.strip() for x in (y["d"] or "").split(",")]:
                items.append({"time": y["t"] or "", "name": y["first_name"] or ("ID " + str(y["user_id"])),
                              "curator": y["tu"], "kind": "solo", "id": y["user_id"],
                              "sub": "individual · " + (y["tu"] or "—")})
        items.sort(key=lambda x: x["time"] or "99")
        hafta.append({"date": str(dd), "dow": JUR_DOW[i], "day": dd.day,
                      "today": (dd == today), "items": items})
    return {"ok": True, "week_start": str(mon), "week_end": str(sun), "offset": off,
            "schedule": jadval, "week": hafta, "fakt": fakt}


def ex_key(e):
    """exercise_completions'da kalitlar 'mc-lugat' ko'rinishida saqlanadi."""
    e = str(e or "").strip()
    return e[3:] if e.startswith("mc-") else e


JUR_KIND_CARDS = {
    "dars":  ["lugat", "formula", "grammar", "yuqori", "gapiruv"],
    "audio": ["audio", "tasks", "takror", "yuqori", "gapiruv"],
    "matn":  ["reading", "takror", "yuqori", "gapiruv", "tasks"],
    "exam":  ["imtihon"],
    "old":   ["lugat", "formula", "grammar", "audio", "reading", "gapiruv", "tasks"],
}
JUR_CARD_NAME = {
    "lugat": "Lug'at", "formula": "Nutq formulalari", "grammar": "Grammatika",
    "audio": "Audio", "reading": "O'qish", "gapiruv": "Gapirish",
    "tasks": "\u041f\u0438\u0441\u044c\u043c\u043e", "takror": "Takror",
    "yuqori": "Yuqoriroq daraja", "imtihon": "Imtihon", "writing": "\u041f\u0438\u0441\u044c\u043c\u043e",
}


JUR_OY = ["yanvar", "fevral", "mart", "aprel", "may", "iyun",
          "iyul", "avgust", "sentabr", "oktabr", "noyabr", "dekabr"]
JUR_HAFTA = ["dushanba", "seshanba", "chorshanba", "payshanba",
             "juma", "shanba", "yakshanba"]


def jur_sana(d, uzun=False):
    """13-dekabr yoki 13-dekabr, shanba."""
    if not d:
        return ""
    if hasattr(d, "date"):
        d = d.date()
    s = "%d-%s" % (d.day, JUR_OY[d.month - 1])
    return (s + ", " + JUR_HAFTA[d.weekday()]) if uzun else s


@flask_app.route("/admin/jur-exercises")
def jur_exercises():
    """Mashqlar xaritasi: tanlangan kunda kim qaysi mashqni bajargan."""
    jur_check()
    try:
        day = int(request.args.get("day") or 0)
    except Exception:
        day = 0
    sana_q = (request.args.get("sana") or "").strip()
    studs = jur_fetch_students()
    uids = [s["uid"] for s in studs] or [-1]
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT user_id, course_start FROM users WHERE user_id = ANY(%s)", (uids,))
    boshlangan = {}
    for r in cur.fetchall():
        if r["course_start"]:
            cs0 = r["course_start"]
            boshlangan[r["user_id"]] = cs0.date() if hasattr(cs0, "date") else cs0
    sanalar = list(boshlangan.values())
    asos = max(set(sanalar), key=sanalar.count) if sanalar else None
    if sana_q and asos:
        try:
            d_q = datetime.strptime(sana_q[:10], "%Y-%m-%d").date()
            day = (d_q - asos).days + 1
        except Exception:
            day = 0
    if not day and asos:
        day = (datetime.now(TASHKENT_TZ).date() - asos).days + 1
    if not day:
        kunlar0 = [s["app_day"] for s in studs if s["app_day"]]
        day = (sorted(set(kunlar0), key=lambda x: (-kunlar0.count(x), x))[0] if kunlar0 else 1)
    if day < 1:
        day = 1
    cur.execute("""SELECT user_id, level, exercise FROM exercise_completions
        WHERE day=%s AND user_id = ANY(%s)""", (day, uids))
    done = {}
    for r in cur.fetchall():
        done.setdefault(r["user_id"], set()).add(ex_key(r["exercise"]))
    cur.execute("""SELECT user_id, level FROM user_completions WHERE day=%s AND user_id = ANY(%s)""",
                (day, uids))
    tugagan = set(r["user_id"] for r in cur.fetchall())
    cur.close(); conn.close()

    kind = day_kind(day)
    kartalar = JUR_KIND_CARDS.get(kind, JUR_KIND_CARDS["dars"])
    qatorlar = []
    for s in studs:
        d = done.get(s["uid"], set())
        yetdi = (s["app_day"] or 0) >= day
        items = []
        for k in kartalar:
            if not yetdi and not d:
                items.append({"k": k, "holat": "yetmagan"})
            else:
                items.append({"k": k, "holat": ("ok" if k in d else "yoq")})
        n = sum(1 for x in items if x["holat"] == "ok")
        cs = boshlangan.get(s["uid"])
        qatorlar.append({"uid": s["uid"], "nom": s["name"], "guruh": s["group"],
                         "kurator": s["teacher"], "app_day": s["app_day"],
                         "items": items, "done": n, "jami": len(kartalar),
                         "sana": (jur_sana(cs + timedelta(days=day - 1)) if cs else ""),
                         "full": s["uid"] in tugagan})
    stat = []
    for i, k in enumerate(kartalar):
        bor = [r for r in qatorlar if r["items"][i]["holat"] != "yetmagan"]
        ok = sum(1 for r in bor if r["items"][i]["holat"] == "ok")
        stat.append({"k": k, "nom": JUR_CARD_NAME.get(k, k),
                     "foiz": (round(ok * 100.0 / len(bor)) if bor else 0),
                     "ok": ok, "bor": len(bor)})
    kun_nomi = {"dars": "Dars kuni", "audio": "Audio kuni", "matn": "O'qish kuni",
                "exam": "Imtihon kuni"}.get(kind, "Kun")
    kunlar = []
    if asos:
        for d2 in range(1, 43):
            kunlar.append({"d": d2, "sana": jur_sana(asos + timedelta(days=d2 - 1))})
    return {"ok": True, "day": day, "kind": kind, "kind_name": kun_nomi,
            "sana": (jur_sana(asos + timedelta(days=day - 1), True) if asos else ""),
            "boshlandi": (jur_sana(asos, True) if asos else ""),
            "boshlandi_iso": (str(asos) if asos else ""),
            "owner": (jur_scope() is None),
            "kunlar": kunlar,
            "cards": [{"k": k, "nom": JUR_CARD_NAME.get(k, k)} for k in kartalar],
            "rows": qatorlar, "stats": stat}


@flask_app.route("/admin/jur-name-save", methods=["POST"])
def jur_name_save():
    """O'quvchining jurnaldagi ismini o'zgartirish."""
    check_owner()
    d = request.json or {}
    try:
        uid = int(d.get("uid"))
    except Exception:
        return {"ok": False, "error": "uid kerak"}, 400
    nom = (d.get("name") or "").strip()[:80]
    if not nom:
        return {"ok": False, "error": "ism bo'sh"}, 400
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT first_name FROM users WHERE user_id=%s", (uid,))
    r = cur.fetchone()
    if not r:
        cur.close(); conn.close()
        return {"ok": False, "error": "topilmadi"}, 404
    cur.execute("UPDATE users SET first_name=%s, name_locked=TRUE WHERE user_id=%s", (nom, uid))
    jur_log(cur, uid, "ism", r[0] or "", nom, "jurnaldan o'zgartirildi")
    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "uid": uid, "name": nom}


@flask_app.route("/admin/jur-course-start", methods=["POST"])
def jur_course_start():
    """Kursning 1-kuni qaysi sanadan boshlanishini o'zgartirish."""
    check_owner()
    d = request.json or {}
    try:
        yangi = datetime.strptime((d.get("sana") or "")[:10], "%Y-%m-%d").date()
    except Exception:
        return {"ok": False, "error": "sana noto'g'ri"}, 400
    eski = (d.get("eski") or "").strip()[:10]
    studs = jur_fetch_students()
    uids = [x["uid"] for x in studs] or [-1]
    conn = get_conn(); cur = conn.cursor()
    if eski:
        cur.execute("""UPDATE users SET course_start=%s
            WHERE user_id = ANY(%s) AND course_start=%s""", (yangi, uids, eski))
    else:
        cur.execute("""UPDATE users SET course_start=%s
            WHERE user_id = ANY(%s) AND course_start IS NOT NULL""", (yangi, uids))
    n = cur.rowcount
    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "soni": n, "sana": str(yangi)}


@flask_app.route("/admin/jur-student-exercises")
def jur_student_exercises():
    """Bitta o'quvchining hamma kunlari bo'yicha bajargan mashqlari."""
    jur_check()
    uid = int(request.args.get("uid") or 0)
    jur_guard_user(uid)
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT level, day, exercise, MAX(done_at) AS t
        FROM exercise_completions WHERE user_id=%s
        GROUP BY level, day, exercise ORDER BY day DESC""", (uid,))
    kunlar = {}
    for r in cur.fetchall():
        key = (r["level"], r["day"])
        d = kunlar.setdefault(key, {"day": r["day"], "level": r["level"],
                                    "items": [], "date": "", "_k": set()})
        k = ex_key(r["exercise"])
        if k in d["_k"]:
            continue
        d["_k"].add(k)
        d["items"].append({"k": k, "nom": JUR_CARD_NAME.get(k, k)})
        if r["t"] and not d["date"]:
            d["date"] = str(r["t"])[:10]
    cur.close(); conn.close()
    out = sorted(kunlar.values(), key=lambda x: (x["day"], x["level"]), reverse=True)
    for d in out:
        d.pop("_k", None)
    return {"ok": True, "days": out[:40]}


@flask_app.route("/admin/jur-results")
def jur_results():
    jur_check()
    return {"ok": True, "students": jur_fetch_students()}


def kur_stavka():
    """Kuratorga bir dars, bir o'quvchi uchun to'lanadigan summa."""
    def _f(k, d):
        try:
            v = float(str(get_setting(k) or "").replace(" ", "") or d)
            return v if v > 0 else d
        except Exception:
            return d
    narx = _f("kurs_narx", 1149000.0)
    dars = int(_f("kurs_dars", 16.0)) or 16
    foiz = _f("kurator_foiz", 25.0)
    if dars < 1:
        dars = 16
    return {"stavka": int(round(narx / dars * foiz / 100.0)),
            "narx": int(narx), "dars": dars, "foiz": foiz}


def _hafta(off):
    b = datetime.now(TASHKENT_TZ).date() + timedelta(days=int(off) * 7)
    bosh = b - timedelta(days=b.weekday())
    return bosh, bosh + timedelta(days=6)


def _kirdi(st):
    return st in ("done", "late")


@flask_app.route("/admin/jur-salary")
def jur_salary():
    """Haftalik kurator hisobi. Davomatda o'quvchi 'kirdi' belgilansa,
    o'sha dars uchun kuratorga stavka yoziladi. Kurator faqat o'zinikini ko'radi."""
    jur_check()
    try:
        off = int(request.args.get("w") or 0)
    except Exception:
        off = 0
    bosh, oxir = _hafta(off)
    s = kur_stavka()
    studs = jur_fetch_students()
    uids = [x["uid"] for x in studs] or [-1]
    tu = dict((x["uid"], x["teacher"] or "") for x in studs)
    nom = dict((x["uid"], x["name"]) for x in studs)
    grp = dict((x["uid"], x["group"] or "") for x in studs)
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    # DISTINCT ON — bir o'quvchiga bir kunda bir nechta yozuv bo'lsa, faqat oxirgisi sanaladi.
    # Aks holda tugma ikki marta bosilsa, kuratorga ikki barobar pul yozilardi.
    cur.execute("""SELECT DISTINCT ON (user_id, lesson_date)
            user_id, COALESCE(status,'done') AS status FROM lessons
        WHERE user_id = ANY(%s) AND lesson_date BETWEEN %s AND %s
        ORDER BY user_id, lesson_date, id DESC""", (uids, bosh, oxir))
    rows = cur.fetchall(); cur.close(); conn.close()
    by = {}
    for r in rows:
        k = tu.get(r["user_id"], "") or "\u2014"
        d = by.setdefault(k, {"kirdi": 0, "kelmadi": 0, "guruh": set(), "royxat": {}})
        g = grp.get(r["user_id"], "")
        if g:
            d["guruh"].add(g)
        if _kirdi(r["status"]):
            d["kirdi"] += 1
            d["royxat"][r["user_id"]] = d["royxat"].get(r["user_id"], 0) + 1
        else:
            d["kelmadi"] += 1
    out = []
    for k, d in by.items():
        out.append({"kurator": k,
                    "guruh": ", ".join(sorted(d["guruh"])) or "individual",
                    "oquvchi": len(d["royxat"]),
                    "kirdi": d["kirdi"], "kelmadi": d["kelmadi"],
                    "summa": d["kirdi"] * s["stavka"],
                    "royxat": [{"nom": nom.get(u, str(u)), "dars": c, "summa": c * s["stavka"]}
                               for u, c in sorted(d["royxat"].items(), key=lambda x: -x[1])]})
    out.sort(key=lambda x: -x["summa"])
    return {"ok": True, "from": str(bosh), "to": str(oxir), "offset": off,
            "stavka": s["stavka"], "narx": s["narx"], "dars_soni": s["dars"],
            "foiz": s["foiz"], "rows": out,
            "jami": sum(x["summa"] for x in out),
            "jami_dars": sum(x["kirdi"] for x in out),
            "owner": (jur_scope() is None)}


@flask_app.route("/admin/jur-stavka-save", methods=["POST"])
def jur_stavka_save():
    check_owner()
    d = request.json or {}
    for k, key in (("narx", "kurs_narx"), ("dars", "kurs_dars"), ("foiz", "kurator_foiz")):
        v = str(d.get(k, "")).replace(" ", "").strip()
        if v:
            set_setting(key, v)
    return kur_stavka()


@flask_app.route("/admin/jur-dashboard")
def jur_dashboard():
    """Umumiy ko'rinish: kuratorlar, guruhlari, davomat foizi va hisobi."""
    jur_check()
    sc = jur_scope()
    s = kur_stavka()
    studs = jur_fetch_students()
    uids = [x["uid"] for x in studs] or [-1]
    bugun = datetime.now(TASHKENT_TZ).date()
    oy_bosh = bugun.replace(day=1)
    hb, ho = _hafta(0)
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT DISTINCT ON (user_id, lesson_date)
            user_id, lesson_date, COALESCE(status,'done') AS status
        FROM lessons WHERE user_id = ANY(%s) AND lesson_date >= %s
        ORDER BY user_id, lesson_date, id DESC""", (uids, oy_bosh))
    les = cur.fetchall()
    if sc is None:
        cur.execute("SELECT username FROM admins WHERE role IN ('teacher','jurnal') ORDER BY username")
        kurlar = [x["username"] for x in cur.fetchall()]
    else:
        kurlar = [sc]
    cur.execute("""SELECT name, curator, COALESCE(level,'') AS level FROM groups
        WHERE COALESCE(status,'active')='active' ORDER BY name""")
    grs = [dict(x) for x in cur.fetchall()]
    dow = bugun.weekday()
    if sc is None:
        cur.execute("""SELECT g.id, g.name, COALESCE(g.level,'') AS level, g.curator,
                   COALESCE(gs.time_str,'') AS vaqt
            FROM groups g JOIN group_schedule gs ON gs.group_id=g.id
            WHERE gs.dow=%s AND COALESCE(g.status,'active')='active'
            ORDER BY gs.time_str""", (dow,))
    else:
        cur.execute("""SELECT g.id, g.name, COALESCE(g.level,'') AS level, g.curator,
                   COALESCE(gs.time_str,'') AS vaqt
            FROM groups g JOIN group_schedule gs ON gs.group_id=g.id
            WHERE gs.dow=%s AND COALESCE(g.status,'active')='active' AND g.curator=%s
            ORDER BY gs.time_str""", (dow, sc))
    bugungi = [dict(x) for x in cur.fetchall()]
    cur.execute("""SELECT DISTINCT group_id FROM lessons
        WHERE lesson_date=%s AND group_id IS NOT NULL""", (bugun,))
    yozilgan = set(x["group_id"] for x in cur.fetchall())
    cur.close(); conn.close()
    for b in bugungi:
        b["yozilgan"] = b["id"] in yozilgan
        b["oquvchi"] = sum(1 for x in studs if (x["group"] or "") == b["name"])

    oy = {}
    haf = {}
    for r in les:
        u = r["user_id"]
        a = oy.setdefault(u, [0, 0])
        a[1] += 1
        if _kirdi(r["status"]):
            a[0] += 1
            d = r["lesson_date"]
            if hasattr(d, "date"):
                d = d.date()
            if d and hb <= d <= ho:
                haf[u] = haf.get(u, 0) + 1

    def blok(lst):
        kirdi = sum(oy.get(x["uid"], [0, 0])[0] for x in lst)
        jami = sum(oy.get(x["uid"], [0, 0])[1] for x in lst)
        hafta = sum(haf.get(x["uid"], 0) for x in lst)
        return {"oquvchi": len(lst), "kirdi": kirdi, "kelmadi": jami - kirdi,
                "davomat": (round(kirdi * 100.0 / jami) if jami else None),
                "hafta_summa": hafta * s["stavka"], "oy_summa": kirdi * s["stavka"]}

    byk = dict((k, []) for k in kurlar)
    yetim = []
    for st in studs:
        if st["teacher"] and st["teacher"] in byk:
            byk[st["teacher"]].append(st)
        else:
            yetim.append(st)

    out = []
    for k in kurlar:
        lst = byk.get(k) or []
        o = blok(lst)
        o["kurator"] = k
        gl = []
        for g in grs:
            if g["curator"] != k:
                continue
            sub = [x for x in lst if (x["group"] or "") == g["name"]]
            gb = blok(sub)
            gb["nom"] = g["name"]
            gb["level"] = g["level"]
            gl.append(gb)
        qolgan = [x for x in lst if not any(x["group"] == g["nom"] for g in gl)]
        if qolgan:
            gb = blok(qolgan)
            gb["nom"] = "individual"
            gb["level"] = ""
            gl.append(gb)
        o["guruhlar"] = gl
        out.append(o)
    out.sort(key=lambda x: -(x["davomat"] if x["davomat"] is not None else -1))

    ogoh = []
    for st in studs:
        ls = st.get("last_seen") or ""
        n = None
        if ls:
            try:
                d0 = datetime.strptime(ls[:10], "%Y-%m-%d").date()
                n = (bugun - d0).days
            except Exception:
                n = None
        a = oy.get(st["uid"], [0, 0])
        if n is not None and n >= 3:
            ogoh.append({"uid": st["uid"], "nom": st["name"], "guruh": st["group"] or "",
                         "izoh": str(n) + " kundan beri ilovaga kirmadi", "og": 1})
        elif a[1] and (a[1] - a[0]) >= 2:
            ogoh.append({"uid": st["uid"], "nom": st["name"], "guruh": st["group"] or "",
                         "izoh": str(a[1] - a[0]) + " marta darsga kelmadi", "og": 1})
    ogoh = ogoh[:10]

    umum = blok(studs)
    return {"ok": True, "stavka": s["stavka"], "oy": oy_bosh.strftime("%Y-%m"),
            "men": sc, "bugun": bugungi, "ogoh": ogoh, "sana": str(bugun),
            "hafta_from": str(hb), "hafta_to": str(ho),
            "stats": {"oquvchi": len(studs), "guruh": len(grs),
                      "kurator": len(kurlar), "davomat": umum["davomat"],
                      "kelmadi": umum["kelmadi"],
                      "hafta_summa": umum["hafta_summa"], "oy_summa": umum["oy_summa"]},
            "rows": out, "yetim": len(yetim)}


JUR_IN_SQL = ("(COALESCE(u.teacher_username,'')<>'' OR u.user_label='kurator'"
              " OR EXISTS(SELECT 1 FROM lessons lx WHERE lx.user_id=u.user_id)"
              " OR EXISTS(SELECT 1 FROM group_members gx WHERE gx.user_id=u.user_id"
              " AND gx.left_at IS NULL))")


def _jur_qator(r):
    st = (r.get("student_status") or "active")
    bor = bool(r.get("jur_in")) and st not in ("left", "done")
    return {"uid": r["user_id"], "nom": r["first_name"] or ("ID " + str(r["user_id"])),
            "yashirin": bool(r.get("jur_hide")),
            "tag": ("@" + r["username"]) if r.get("username") else "",
            "label": r.get("user_label") or "",
            "kurator": r.get("teacher_username") or "",
            "holat": st,
            "guruh": r.get("grp") or "",
            "sub": _jd(r.get("sub_until")),
            "oxirgi": _jd(r.get("last_seen")),
            "jurnalda": bor}


_JUR_Q_SQL = """
SELECT u.user_id, u.first_name, u.username, u.user_label, u.sub_until, u.last_seen,
       COALESCE(u.teacher_username,'') AS teacher_username,
       COALESCE(u.student_status,'active') AS student_status,
       COALESCE(u.jur_hide, FALSE) AS jur_hide,
       (SELECT g.name FROM group_members gm JOIN groups g ON g.id=gm.group_id
          WHERE gm.user_id=u.user_id AND gm.left_at IS NULL
          ORDER BY gm.joined_at DESC LIMIT 1) AS grp,
       {IN} AS jur_in
FROM users u
"""


def _jur_royxatlar():
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT username FROM admins WHERE role IN ('teacher','jurnal') ORDER BY username")
    kur = [x["username"] for x in cur.fetchall()]
    cur.execute("""SELECT id, name, COALESCE(curator,'') AS curator FROM groups
        WHERE COALESCE(status,'active')='active' ORDER BY name""")
    gr = [dict(x) for x in cur.fetchall()]
    cur.close(); conn.close()
    return kur, gr


@flask_app.route("/admin/jur-search")
def jur_search():
    """Jurnaldan tashqarida bo'lsa ham topadi: ID, ism yoki username bo'yicha."""
    check_owner()
    q = (request.args.get("q") or "").strip().lstrip("@")
    if not q:
        return {"ok": True, "rows": [], "q": ""}
    sql = _JUR_Q_SQL.replace("{IN}", JUR_IN_SQL)
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    if q.isdigit():
        cur.execute(sql + " WHERE u.user_id=%s LIMIT 20", (int(q),))
    else:
        like = "%" + q.lower() + "%"
        cur.execute(sql + """ WHERE LOWER(COALESCE(u.first_name,'')) LIKE %s
            OR LOWER(COALESCE(u.username,'')) LIKE %s
            ORDER BY u.first_name NULLS LAST LIMIT 20""", (like, like))
    rows = [_jur_qator(dict(x)) for x in cur.fetchall()]
    cur.close(); conn.close()
    kur, gr = _jur_royxatlar()
    return {"ok": True, "q": q, "rows": rows, "kuratorlar": kur, "guruhlar": gr}


@flask_app.route("/admin/jur-outside")
def jur_outside():
    """Adminkada bor, lekin jurnalga tushmagan o'quvchilar."""
    check_owner()
    sql = _JUR_Q_SQL.replace("{IN}", JUR_IN_SQL)
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(sql + """ WHERE NOT {IN} AND NOT COALESCE(u.jur_hide, FALSE)
        AND (u.sub_until IS NOT NULL OR u.user_label IS NOT NULL
             OR EXISTS(SELECT 1 FROM user_completions uc WHERE uc.user_id=u.user_id))
        ORDER BY u.last_seen DESC NULLS LAST LIMIT 200""".replace("{IN}", JUR_IN_SQL))
    tashqari = [_jur_qator(dict(x)) for x in cur.fetchall()]
    cur.execute(sql + """ WHERE COALESCE(u.jur_hide, FALSE)
        ORDER BY u.last_seen DESC NULLS LAST LIMIT 200""")
    yashirin = [_jur_qator(dict(x)) for x in cur.fetchall()]
    cur.execute(sql + """ WHERE u.user_label='kurator'
        AND COALESCE(u.student_status,'active') IN ('left','done')
        ORDER BY u.first_name NULLS LAST LIMIT 100""")
    arxiv = [_jur_qator(dict(x)) for x in cur.fetchall()]
    cur.close(); conn.close()
    kur, gr = _jur_royxatlar()
    return {"ok": True, "rows": tashqari, "arxiv": arxiv, "yashirin": yashirin,
            "jami": len(tashqari), "arxiv_soni": len(arxiv),
            "yashirin_soni": len(yashirin),
            "kuratorlar": kur, "guruhlar": gr}


@flask_app.route("/admin/jur-hide", methods=["POST"])
def jur_hide():
    """Jurnal ro'yxatidan yashirish. Ilovaga ta'sir qilmaydi — o'quvchi
    darslarini ishlataveradi, faqat jurnalda ko'rinmaydi."""
    check_owner()
    d = request.json or {}
    try:
        uid = int(d.get("uid"))
    except Exception:
        return {"ok": False, "error": "uid kerak"}, 400
    hide = bool(d.get("hide", True))
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE users SET jur_hide=%s WHERE user_id=%s", (hide, uid))
    jur_log(cur, uid, "jurnal", "", ("yashirildi" if hide else "qaytarildi"),
            "jurnal ro'yxatidan")
    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "uid": uid, "hide": hide}


@flask_app.route("/admin/jur-add-student", methods=["POST"])
def jur_add_student():
    """O'quvchini jurnalga kiritish: kurator biriktiriladi, kerak bo'lsa guruhga qo'shiladi."""
    check_owner()
    d = request.json or {}
    try:
        uid = int(d.get("uid"))
    except Exception:
        return {"ok": False, "error": "uid kerak"}, 400
    kur = (d.get("kurator") or "").strip()[:60]
    gid = int(d.get("group_id") or 0)
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM users WHERE user_id=%s", (uid,))
    if not cur.fetchone():
        cur.close(); conn.close()
        return {"ok": False, "error": "bunday ID topilmadi"}, 404
    if gid:
        cur.execute("SELECT curator FROM groups WHERE id=%s", (gid,))
        g = cur.fetchone()
        if g and not kur:
            kur = g[0] or ""
        cur.execute("""INSERT INTO group_members (group_id, user_id) VALUES (%s,%s)
            ON CONFLICT (group_id, user_id) DO UPDATE SET left_at=NULL""", (gid, uid))
    cur.execute("""UPDATE users SET teacher_username=%s, jur_hide=FALSE,
        student_status=CASE WHEN COALESCE(student_status,'active') IN ('left','done')
                            THEN 'active' ELSE COALESCE(student_status,'active') END
        WHERE user_id=%s""", (kur, uid))
    jur_log(cur, uid, "kurator", "", kur, "jurnalga qo'shildi")
    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "uid": uid, "kurator": kur}


@flask_app.route("/admin/jur-attendance")
def jur_attendance():
    jur_check()
    sc = jur_scope()
    try:
        off = int(request.args.get("m") or 0)
    except Exception:
        off = 0
    t = datetime.now().date()
    y, m = t.year, t.month + off
    while m < 1:
        m += 12; y -= 1
    while m > 12:
        m -= 12; y += 1
    first = datetime(y, m, 1).date()
    nxt = datetime(y + (1 if m == 12 else 0), 1 if m == 12 else m + 1, 1).date()
    last = nxt - timedelta(days=1)
    studs = jur_fetch_students()
    uids = [s["uid"] for s in studs] or [-1]
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT user_id, lesson_date, COALESCE(status,'done') AS status FROM lessons
        WHERE user_id = ANY(%s) AND lesson_date BETWEEN %s AND %s ORDER BY lesson_date""",
        (uids, first, last))
    rows = cur.fetchall(); cur.close(); conn.close()
    cells = {}
    for r in rows:
        cells.setdefault(r["user_id"], {})[int(str(r["lesson_date"])[8:10])] = r["status"]
    out = []
    for s in studs:
        c = cells.get(s["uid"], {})
        done = sum(1 for v in c.values() if v == "done")
        late = sum(1 for v in c.values() if v == "late")
        miss = sum(1 for v in c.values() if v == "missed")
        out.append({"uid": s["uid"], "name": s["name"], "group": s["group"],
                    "teacher": s["teacher"], "cells": c,
                    "done": done, "late": late, "missed": miss, "all": len(c)})
    kur = {}
    for r2 in out:
        k = kur.setdefault(r2["teacher"] or "—", [0, 0])
        k[0] += r2["done"] + r2["late"]; k[1] += r2["all"]
    conn2 = get_conn(); cur2 = conn2.cursor(cursor_factory=RealDictCursor)
    if sc is None:
        cur2.execute("""SELECT id, name FROM groups
            WHERE COALESCE(status,'active')='active' ORDER BY name""")
    else:
        cur2.execute("""SELECT id, name FROM groups
            WHERE COALESCE(status,'active')='active' AND curator=%s ORDER BY name""", (sc,))
    guruhlar = [dict(x) for x in cur2.fetchall()]
    cur2.close(); conn2.close()
    return {"ok": True, "year": y, "month": m, "days": last.day, "offset": off,
            "guruhlar": guruhlar, "rows": out,
            "by_curator": [{"name": k, "done": v[0], "all": v[1],
                            "pct": (round(v[0] * 100.0 / v[1]) if v[1] else 0)} for k, v in kur.items()]}


@flask_app.route("/admin/jur-payments")
def jur_payments():
    check_owner()
    studs = jur_fetch_students()
    arx = jur_fetch_students(archived=True)
    today = datetime.now().date()
    eslatma = []
    for s in studs:
        if s["pay_status"] == "pending" and s["pay_due"]:
            try:
                dd = datetime(*[int(x) for x in s["pay_due"].split("-")]).date()
                dl = (dd - today).days
                if dl <= 3:
                    eslatma.append({"uid": s["uid"], "name": s["name"],
                                    "t": (("muddat " + str(-dl) + " kun o'tdi") if dl < 0
                                          else ("muddat " + str(dl) + " kun qoldi")),
                                    "late": dl < 0})
            except Exception:
                pass
    return {"ok": True, "students": studs, "archive": arx, "reminders": eslatma}


@flask_app.route("/admin/jur-student")
def jur_student():
    jur_check()
    uid = int(request.args.get("uid") or 0)
    jur_guard_user(uid)
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(JUR_STUDENT_SQL + " WHERE u.user_id=%s", (uid,))
    r = cur.fetchone()
    if not r:
        cur.close(); conn.close(); return {"ok": False, "error": "topilmadi"}, 404
    s = jur_student_obj(r)
    cur.execute("""SELECT l.id, l.lesson_date, COALESCE(l.status,'done') AS status, l.topic, l.note,
        l.group_id, g.name AS gname FROM lessons l LEFT JOIN groups g ON g.id=l.group_id
        WHERE l.user_id=%s ORDER BY l.lesson_date DESC NULLS LAST, l.id DESC LIMIT 60""", (uid,))
    dars = [{"id": x["id"], "date": _jd(x["lesson_date"]), "status": x["status"],
             "topic": x["topic"] or "", "note": x["note"] or "", "group": x["gname"] or ""}
            for x in cur.fetchall()]
    cur.execute("""SELECT id, month_no, period, due_date, paid_date, status, amount, note
        FROM payments WHERE user_id=%s ORDER BY month_no""", (uid,))
    pay = [{"id": x["id"], "month": x["month_no"], "period": x["period"] or "",
            "due": _jd(x["due_date"]), "paid": _jd(x["paid_date"]),
            "status": x["status"] or "pending", "amount": x["amount"] or "", "note": x["note"] or ""}
           for x in cur.fetchall()]
    cur.execute("""SELECT kind, old_val, new_val, reason, by_user, created_at
        FROM status_history WHERE user_id=%s ORDER BY id DESC LIMIT 40""", (uid,))
    tar = [{"kind": x["kind"] or "", "old": x["old_val"] or "", "new": x["new_val"] or "",
            "reason": x["reason"] or "", "by": x["by_user"] or "",
            "date": _jd(x["created_at"])} for x in cur.fetchall()]
    cur.execute("""SELECT level, day, idx, task_title, ai_json, teacher_note, created_at
        FROM task_answers WHERE user_id=%s ORDER BY id DESC LIMIT 10""", (uid,))
    yoz = []
    for x in cur.fetchall():
        aj = x["ai_json"] or {}
        yoz.append({"level": x["level"], "day": x["day"], "title": x["task_title"] or "",
                    "score": aj.get("score") if isinstance(aj, dict) else None,
                    "note": x["teacher_note"] or "", "date": _jd(x["created_at"])})
    cur.execute("SELECT course_start FROM users WHERE user_id=%s", (uid,))
    cs = (cur.fetchone() or {}).get("course_start")
    cur.close(); conn.close()
    s["course_start"] = _jd(cs)
    s["open_day"] = drip_max_day({"course_start": cs})
    if jur_scope() is not None:
        pay = []
    return {"ok": True, "student": s, "lessons": dars, "payments": pay,
            "history": tar, "written": yoz}


@flask_app.route("/admin/jur-status-save", methods=["POST"])
def jur_status_save():
    check_owner()
    d = request.json or {}
    uid = int(d.get("uid") or 0)
    jur_guard_user(uid)
    reason = (d.get("reason") or "").strip()[:300]
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT COALESCE(student_status,'active') AS st, COALESCE(teacher_username,'') AS tu
        FROM users WHERE user_id=%s""", (uid,))
    old = cur.fetchone() or {"st": "active", "tu": ""}
    st = (d.get("status") or "").strip()[:20]
    if st and st != old["st"]:
        cur.execute("UPDATE users SET student_status=%s WHERE user_id=%s", (st, uid))
        jur_log(cur, uid, "status", old["st"], st, reason)
        if st in ("left", "done"):
            cur.execute("UPDATE group_members SET left_at=CURRENT_DATE WHERE user_id=%s AND left_at IS NULL", (uid,))
    tu = d.get("teacher")
    if tu is not None:
        tu = (tu or "").strip()[:60]
        if tu != old["tu"]:
            cur.execute("UPDATE users SET teacher_username=%s, curator_name=%s WHERE user_id=%s", (tu, tu, uid))
            jur_log(cur, uid, "curator", old["tu"], tu, reason)
    if "group_id" in d:
        gid = d.get("group_id")
        gid = int(gid) if gid else 0
        cur.execute("""SELECT gm.group_id, g.name FROM group_members gm JOIN groups g ON g.id=gm.group_id
            WHERE gm.user_id=%s AND gm.left_at IS NULL LIMIT 1""", (uid,))
        prev = cur.fetchone()
        if (prev["group_id"] if prev else 0) != gid:
            cur.execute("UPDATE group_members SET left_at=CURRENT_DATE WHERE user_id=%s AND left_at IS NULL", (uid,))
            yangi = ""
            if gid:
                cur.execute("SELECT name, curator FROM groups WHERE id=%s", (gid,))
                g = cur.fetchone()
                if g:
                    yangi = g["name"]
                    cur.execute("""INSERT INTO group_members (group_id, user_id, joined_at) VALUES (%s,%s,CURRENT_DATE)
                        ON CONFLICT (group_id, user_id) DO UPDATE SET left_at=NULL, joined_at=CURRENT_DATE""", (gid, uid))
                    if g["curator"]:
                        cur.execute("UPDATE users SET teacher_username=%s, curator_name=%s WHERE user_id=%s",
                                    (g["curator"], g["curator"], uid))
            jur_log(cur, uid, "group", (prev["name"] if prev else ""), yangi, reason)
    if "course" in d:
        rej = (d.get("course") or "").strip()
        if rej == "restart":
            cur.execute("UPDATE users SET course_start=CURRENT_DATE WHERE user_id=%s", (uid,))
            jur_log(cur, uid, "kunlar", "", "1-kundan boshlandi", reason)
        elif rej == "all":
            cur.execute("UPDATE users SET course_start=NULL WHERE user_id=%s", (uid,))
            jur_log(cur, uid, "kunlar", "", "hammasi ochildi", reason)
        elif rej == "date" and d.get("date"):
            cur.execute("UPDATE users SET course_start=%s WHERE user_id=%s", (d.get("date"), uid))
            jur_log(cur, uid, "kunlar", "", "boshlanish: " + str(d.get("date")), reason)
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}


@flask_app.route("/admin/jur-payment-save", methods=["POST"])
def jur_payment_save():
    check_owner()
    d = request.json or {}
    uid = int(d.get("uid") or 0)
    jur_guard_user(uid)
    pid = int(d.get("id") or 0)
    status = (d.get("status") or "paid").strip()[:20]
    conn = get_conn(); cur = conn.cursor()
    if pid:
        cur.execute("""UPDATE payments SET status=%s,
            paid_date=(CASE WHEN %s='paid' THEN CURRENT_DATE ELSE NULL END),
            amount=COALESCE(%s, amount), note=COALESCE(%s, note)
            WHERE id=%s AND user_id=%s""",
            (status, status, d.get("amount"), d.get("note"), pid, uid))
        jur_log(cur, uid, "payment", "", status, (d.get("note") or ""))
    else:
        mn = int(d.get("month") or 0)
        if not mn:
            cur.execute("SELECT COALESCE(MAX(month_no),0)+1 FROM payments WHERE user_id=%s", (uid,))
            mn = cur.fetchone()[0]
        cur.execute("""INSERT INTO payments (user_id, month_no, period, due_date, paid_date, status, amount, note)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (uid, mn, (d.get("period") or "")[:40], (d.get("due") or None),
             (datetime.now().date() if status == "paid" else None), status,
             (d.get("amount") or "")[:40], (d.get("note") or "")[:300]))
        jur_log(cur, uid, "payment", "", str(mn) + "-oy · " + status, (d.get("note") or ""))
    if status == "paid":
        cur.execute("""UPDATE users SET student_status='active'
            WHERE user_id=%s AND COALESCE(student_status,'active')='pay_wait'""", (uid,))
    elif status == "pending":
        cur.execute("""UPDATE users SET student_status='pay_wait'
            WHERE user_id=%s AND COALESCE(student_status,'active')='active'""", (uid,))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}


@flask_app.route("/admin/jur-lesson-save", methods=["POST"])
def jur_lesson_save():
    """Bitta dars yoki guruh darsi (bir nechta o'quvchiga birdan)."""
    jur_check()
    d = request.json or {}
    gid = int(d.get("group_id") or 0)
    date = (d.get("date") or "").strip() or None
    topic = (d.get("topic") or "").strip()[:200]
    note = (d.get("note") or "").strip()[:1000]
    rows = d.get("rows") or []
    if gid:
        jur_guard_group(gid)
    conn = get_conn(); cur = conn.cursor()
    n = 0
    for r in rows:
        try:
            uid = int(r.get("uid"))
        except Exception:
            continue
        if not gid:
            jur_guard_user(uid)
        st = (r.get("status") or "done").strip()[:10]
        if st == "skip":
            continue
        pn = (r.get("note") or "").strip()[:500]
        full = note + ((" — " + pn) if pn else "")
        # Shu o'quvchiga shu kunda yozuv bo'lsa — yangisini qo'shmaymiz, borini yangilaymiz.
        # Tugma ikki marta bosilsa ham dars bir marta hisoblanadi.
        mavjud = None
        if date:
            cur.execute("SELECT id FROM lessons WHERE user_id=%s AND lesson_date=%s ORDER BY id DESC LIMIT 1",
                        (uid, date))
            mavjud = cur.fetchone()
        if mavjud:
            cur.execute("""UPDATE lessons SET status=%s, topic=%s, note=%s, group_id=%s WHERE id=%s""",
                        (st, topic, full, gid or None, mavjud[0]))
        else:
            cur.execute("""INSERT INTO lessons (user_id, lesson_date, status, topic, note, group_id)
                VALUES (%s,%s,%s,%s,%s,%s)""", (uid, date, st, topic, full, gid or None))
        n += 1
    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "saved": n}


@flask_app.route("/admin/jur-lesson-del", methods=["POST"])
def jur_lesson_del():
    jur_check()
    lid = int((request.json or {}).get("id") or 0)
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT user_id FROM lessons WHERE id=%s", (lid,))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close(); return {"ok": False}, 404
    cur.close(); conn.close()
    jur_guard_user(row[0])
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM lessons WHERE id=%s", (lid,))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}


@flask_app.route("/admin/jur-curators")
def jur_curators():
    jur_check()
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT a.username, a.role, COALESCE(a.full_name,'') AS full_name,
        COALESCE(a.phone,'') AS phone, COALESCE(a.tg,'') AS tg, COALESCE(a.note,'') AS note,
        a.created_at,
        (SELECT COUNT(*) FROM groups g WHERE COALESCE(g.curator,'')=a.username
            AND COALESCE(g.status,'active')='active') AS n_groups,
        (SELECT COUNT(*) FROM users u WHERE COALESCE(u.teacher_username,'')=a.username
            AND COALESCE(u.student_status,'active') NOT IN ('left','done')) AS n_students
        FROM admins a ORDER BY a.role, a.username""")
    rows = []
    for x in cur.fetchall():
        d = dict(x)
        d["created"] = _jd(d.pop("created_at", None))
        d["n_groups"] = int(d["n_groups"] or 0)
        d["n_students"] = int(d["n_students"] or 0)
        rows.append(d)
    cur.execute("""SELECT g.id, g.name, COALESCE(g.curator,'') AS curator, COALESCE(g.level,'') AS level
        FROM groups g WHERE COALESCE(g.status,'active')='active' ORDER BY g.name""")
    grs = [dict(x) for x in cur.fetchall()]
    cur.close(); conn.close()
    for r in rows:
        r["groups"] = [g["name"] for g in grs if g["curator"] == r["username"]]
    return {"ok": True, "curators": rows, "me": session.get("uname") or "",
            "role": session.get("role", "owner")}


@flask_app.route("/admin/jur-curator-save", methods=["POST"])
def jur_curator_save():
    check_owner()
    d = request.json or {}
    u = (d.get("username") or "").strip()[:60]
    if not u:
        return {"ok": False, "error": "login yozilmadi"}, 400
    if u == ADMIN_USER:
        return {"ok": False, "error": "bu login band"}, 400
    r = (d.get("role") or "teacher").strip()
    if r not in ("teacher", "jurnal"):
        r = "teacher"
    p = d.get("password") or ""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM admins WHERE username=%s", (u,))
    bor = cur.fetchone()
    if not bor and not p:
        cur.close(); conn.close()
        return {"ok": False, "error": "yangi kurator uchun parol kerak"}, 400
    if p:
        cur.execute("""INSERT INTO admins (username, pwd_hash, role, full_name, phone, tg, note)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (username) DO UPDATE SET pwd_hash=EXCLUDED.pwd_hash, role=EXCLUDED.role,
              full_name=EXCLUDED.full_name, phone=EXCLUDED.phone, tg=EXCLUDED.tg, note=EXCLUDED.note""",
            (u, generate_password_hash(p), r, (d.get("full_name") or "")[:80],
             (d.get("phone") or "")[:40], (d.get("tg") or "").lstrip("@")[:60], (d.get("note") or "")[:300]))
    else:
        cur.execute("""UPDATE admins SET role=%s, full_name=%s, phone=%s, tg=%s, note=%s
            WHERE username=%s""",
            (r, (d.get("full_name") or "")[:80], (d.get("phone") or "")[:40],
             (d.get("tg") or "").lstrip("@")[:60], (d.get("note") or "")[:300], u))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "new": (not bor)}


@flask_app.route("/admin/jur-curator-del", methods=["POST"])
def jur_curator_del():
    check_owner()
    u = ((request.json or {}).get("username") or "").strip()
    if not u:
        return {"ok": False}, 400
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM users WHERE COALESCE(teacher_username,'')=%s", (u,))
    n = cur.fetchone()[0]
    cur.execute("DELETE FROM admins WHERE username=%s", (u,))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "students": int(n or 0)}


@flask_app.route("/admin/chat-list")
def admin_chat_list():
    if not session.get("admin"):
        return {"ok": False}, 403
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""
        SELECT m.user_id, u.first_name, u.username,
               MAX(m.created_at) AS last_at,
               (SELECT text FROM messages m2 WHERE m2.user_id=m.user_id ORDER BY m2.created_at DESC LIMIT 1) AS last_text,
               COUNT(*) FILTER (WHERE m.direction='in' AND NOT m.is_read) AS unread
        FROM messages m LEFT JOIN users u ON u.user_id=m.user_id
        GROUP BY m.user_id, u.first_name, u.username
        ORDER BY last_at DESC LIMIT 100""")
    rows = cur.fetchall(); cur.close(); conn.close()
    out = [{"user_id": r["user_id"], "name": r["first_name"] or "", "username": r["username"] or "",
            "last_text": r["last_text"] or "", "unread": int(r["unread"] or 0),
            "last_at": str(r["last_at"])[:16]} for r in rows]
    return {"ok": True, "chats": out}

@flask_app.route("/admin/chat-thread")
def admin_chat_thread():
    if not session.get("admin"):
        return {"ok": False}, 403
    uid = request.args.get("uid")
    if not uid:
        return {"ok": False}, 400
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT direction, text, created_at FROM messages WHERE user_id=%s ORDER BY created_at ASC LIMIT 300", (uid,))
    rows = cur.fetchall()
    cur.execute("UPDATE messages SET is_read=TRUE WHERE user_id=%s AND direction='in'", (uid,))
    conn.commit(); cur.close(); conn.close()
    out = [{"dir": r["direction"], "text": r["text"] or "", "at": str(r["created_at"])[:16]} for r in rows]
    return {"ok": True, "messages": out}

@flask_app.route("/admin/save-ui", methods=["POST"])
def admin_save_ui():
    check_owner()
    data = request.json or {}
    for k, v in data.items():
        if k in DEFAULT_UI:
            set_setting(k, v)
    return {"ok": True}

@flask_app.route("/admin/save-lesson", methods=["POST"])
def admin_save_lesson():
    check_api_auth()
    d = request.json or {}
    if not d.get("level") or d.get("day") is None:
        return {"ok": False, "error": "level/day yo'q"}, 400
    day = int(d["day"])
    # Belgilarni (pos / passive / high) va dars nomini AVTOMATIK to'ldiramiz — AI siz.
    try:
        text = get_stored_pdf_text(d["level"], day) or ""
    except Exception:
        text = ""
    try:
        d = enrich_lesson(d, text, day)
        if not (d.get("title") or "").strip():
            d["title"] = title_from_pdf(text)
    except Exception:
        logger.exception("Avto-to'ldirish xato (saqlashni davom ettiramiz)")
    save_content_full(d["level"], day, d)
    return {"ok": True}

@flask_app.route("/admin/delete-lesson", methods=["POST"])
def admin_delete_lesson():
    check_api_auth()
    d = request.json or {}
    delete_content(d["level"], int(d["day"]))
    return {"ok": True}

@flask_app.route("/admin/ai-topup", methods=["POST"])
def admin_ai_topup():
    check_api_auth()
    if not ai_configured():
        return {"ok": False, "error": "AI sozlanmagan (ANTHROPIC_API_KEY yo'q)"}, 400
    d = request.json or {}
    level = d.get("level"); day = d.get("day")
    section = d.get("section")
    if not (level and day):
        return {"ok": False, "error": "ma'lumot to'liq emas"}, 400
    if section == "grammar":
        texts = get_section_pdf_texts(level, int(day), "grammar")
        if not texts:
            t2 = get_stored_pdf_text(level, int(day))
            if t2:
                texts = [(0, t2)]
        if not texts:
            return {"ok": False, "error": "Grammatika PDF topilmadi. Grammatika bo'limiga PDF yuklang."}, 400
        all_gr = []
        for idx, (slot, ptxt) in enumerate(texts):
            try:
                r = ai_topup(ptxt, level, int(day))
            except Exception:
                continue
            grp = (r.get("grammar_topic") or "").strip() or ("Mavzu " + str(idx + 1))
            for g in (r.get("grammar") or []):
                g["group"] = grp
                all_gr.append(g)
        return {"ok": True, "grammar": all_gr, "formulas": [], "dialog": [],
                "reading_texts": [], "reading_tasks": []}
    txt = get_stored_pdf_text(level, int(day))
    if not txt:
        return {"ok": False, "error": "PDF topilmadi."}, 400
    try:
        res = ai_topup(txt, level, int(day))
    except Exception as e:
        return {"ok": False, "error": str(e)}, 500
    return {"ok": True, "formulas": res.get("formulas", []), "dialog": res.get("dialog", []),
            "reading_texts": res.get("reading_texts", []), "reading_tasks": res.get("reading_tasks", []), "grammar": res.get("grammar", [])}

# ===== AI TO'LDIRISH — FONDA ISHLAYDI (502 bo'lmasligi uchun) =====
AI_JOBS = {}
AI_JOBS_LOCK = threading.Lock()

def _job_set(jid, **kw):
    with AI_JOBS_LOCK:
        jb = AI_JOBS.get(jid) or {}
        jb.update(kw)
        jb["ts"] = time.time()
        AI_JOBS[jid] = jb

def _jobs_cleanup():
    """1 soatdan eski joblarni o'chiradi."""
    now = time.time()
    with AI_JOBS_LOCK:
        for k in [k for k, v in AI_JOBS.items() if now - v.get("ts", 0) > 3600]:
            AI_JOBS.pop(k, None)

def _ai_fill_worker(jid, text, level, day, data_bytes, fname):
    try:
        if r2_configured():
            try:
                url = upload_pdf_to_r2(data_bytes, level, day)
                save_lesson_file(level, day, fname or "fayl.pdf", url)
            except Exception:
                logger.exception("PDF saqlash xato (davom etamiz)")

        # Mashqlarni PARALLEL ajratamiz — dars kontenti bilan bir vaqtda ishlaydi.
        box = {}

        def _tasks_job():
            try:
                box["res"] = ai_generate_tasks_retry(text, level, day)
            except Exception as e:
                box["err"] = e
                logger.exception("Mashq ajratish xato (dars saqlanadi)")

        th = threading.Thread(target=_tasks_job, daemon=True)
        th.start()

        _job_set(jid, step="Dars kontenti tayyorlanmoqda...")
        data, part_errs = ai_generate_lesson_parts(text, level, day)

        warnings = list(part_errs or [])
        fixed_once = False
        try:
            data = _deep_fix_mixed(data)
            # pos / passive / high — AI siz, PDF dan aniqlanadi (tezlik uchun)
            data = enrich_lesson(data, text, day)
            if not (data.get("title") or "").strip():
                data["title"] = title_from_pdf(text)

            # bo'sh qolgan majburiy maydonlarni alohida qisqa so'rovlar bilan to'ldiramiz
            _job_set(jid, step="Urg'u va tarjimalar to'ldirilmoqda...")
            data, w1 = fill_stress(data, level, day)
            data, w2 = fill_uz_examples(data)
            for w in (w1, w2):
                if w:
                    warnings.append(w)

            # formatlash: dialoglar qator-qator, sarlavhalar joyida
            data = fill_reading_titles(data, text)
            data = polish_lesson(data, day)

            problems = check_lesson(data, day)
            hard = serious_problems(problems)
            if hard:
                logger.info("AI fill jiddiy muammolari (%s %s-kun): %s", level, day, hard)
                _job_set(jid, step="Kamchiliklar tuzatilmoqda...")
                try:
                    cand = _deep_fix_mixed(ai_fix_lesson(text, data, hard, level, day))
                    cand = enrich_lesson(cand, text, day)
                    cand = polish_lesson(fill_reading_titles(cand, text), day)
                    left = check_lesson(cand, day)
                    if len(left) <= len(problems):
                        data = cand; fixed_once = True; warnings += left
                    else:
                        warnings += problems
                except Exception:
                    logger.exception("AI tuzatish xato (asl natija qoldi)")
                    warnings += problems
            else:
                warnings += problems
        except Exception:
            logger.exception("Tekshiruv xato (o'tkazib yuboramiz)")

        _job_set(jid, step="Mashqlar ajratilmoqda...")
        th.join()
        tasks_count = 0
        try:
            res = box.get("res") or {}
            tl = res.get("tasks") or []
            if tl:
                try:
                    had = len((get_content(level, day) or {}).get("tasks") or [])
                except Exception:
                    had = 0
                tl = fix_task_sections(tl, day)
                save_tasks(level, day, tl, res.get("urok_title", ""))
                tasks_count = len(tl)
                if had:
                    warnings.append(
                        f"Bu kunda avval {had} ta mashq bor edi, ular {len(tl)} ta yangisi bilan almashtirildi")
            else:
                warnings.append("mashqlar ajratilmadi — eski mashqlar o'z joyida qoldi")
        except Exception:
            logger.exception("Mashqlarni saqlash xato")

        _job_set(jid, state="done", step="", data=data, tasks_count=tasks_count,
                 warnings=warnings, fixed=fixed_once)
    except Exception as e:
        logger.exception("AI fill xato")
        _job_set(jid, state="error", error=str(e))


@flask_app.route("/admin/ai-fill", methods=["POST"])
def admin_ai_fill():
    check_api_auth()
    if not ai_configured():
        return {"ok": False, "error": "AI sozlanmagan (ANTHROPIC_API_KEY yo'q)"}, 400
    level = request.form.get("level"); day = request.form.get("day")
    f = request.files.get("file")
    if not (level and day and f):
        return {"ok": False, "error": "ma'lumot to'liq emas"}, 400
    try:
        import io
        from pypdf import PdfReader
        data_bytes = f.read()
        reader = PdfReader(io.BytesIO(data_bytes))
        text = "\n".join((p.extract_text() or "") for p in reader.pages)
    except Exception as e:
        logger.exception("PDF o'qish xato")
        return {"ok": False, "error": "PDF o'qilmadi: " + str(e)}, 400
    if not text.strip():
        return {"ok": False, "error": "PDF dan matn topilmadi (skaner/rasm bo'lishi mumkin)"}, 400

    _jobs_cleanup()
    jid = uuid.uuid4().hex[:12]
    _job_set(jid, state="running", step="Boshlandi...")
    threading.Thread(target=_ai_fill_worker,
                     args=(jid, text, level, int(day), data_bytes, f.filename),
                     daemon=True).start()
    return {"ok": True, "job": jid}


@flask_app.route("/admin/ai-fill-status")
def admin_ai_fill_status():
    check_api_auth()
    jid = request.args.get("job") or ""
    with AI_JOBS_LOCK:
        jb = dict(AI_JOBS.get(jid) or {})
    if not jb:
        return {"ok": False, "state": "error", "error": "Ish topilmadi (server qayta ishga tushgan bo'lishi mumkin)"}
    out = {"ok": True, "state": jb.get("state", "running"), "step": jb.get("step", "")}
    if jb.get("state") == "done":
        out.update({"data": jb.get("data"), "tasks_count": jb.get("tasks_count", 0),
                    "warnings": jb.get("warnings", []), "fixed": jb.get("fixed", False)})
    elif jb.get("state") == "error":
        out["error"] = jb.get("error", "")
    return out


JAVOB_PAGE = """<!doctype html><html lang="uz"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>O'quvchi javoblari</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#11151f;color:#e9edf7;font:14px/1.6 -apple-system,Segoe UI,Roboto,sans-serif;}
.wrap{max-width:900px;margin:0 auto;padding:20px 16px 60px;}
h1{font-size:20px;margin:10px 0 4px;}
.sub{color:#98a2bb;font-size:13px;margin:0 0 20px;}
a.back{display:inline-block;color:#1f54e0;text-decoration:none;font-size:13px;font-weight:650;background:rgba(31,84,224,.1);border-radius:11px;padding:8px 14px;transition:background .12s ease, transform .12s ease;}
.back:hover{background:rgba(31,84,224,.17);transform:translateX(-2px);}
.bar{display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end;background:#1a2130;border:1px solid #2a3245;
  border-radius:14px;padding:14px;margin-bottom:16px;}
label{display:block;font-size:12px;color:#98a2bb;margin-bottom:5px;font-weight:600;}
select,input{background:#0f1420;border:1px solid #2a3245;color:#e9edf7;border-radius:10px;padding:9px 12px;font:inherit;}
button{background:#1f54e0;color:#fff;border:0;border-radius:10px;padding:10px 16px;font:600 14px inherit;cursor:pointer;}
button.ghost{background:#2a3245;}
.card{background:#1a2130;border:1px solid #2a3245;border-radius:14px;padding:15px;margin-bottom:12px;}
.hd{display:flex;align-items:center;gap:9px;flex-wrap:wrap;margin-bottom:10px;}
.who{font-weight:700;}
.meta{color:#8d97ae;font-size:12px;}
.score{margin-left:auto;font-weight:800;padding:3px 11px;border-radius:99px;font-size:12.5px;}
.s-hi{background:#15341f;color:#7fe0a4;} .s-mid{background:#3a3315;color:#e8cf7f;} .s-lo{background:#3a1a1e;color:#ff9aa5;}
.ans{background:#0f1420;border-radius:11px;padding:12px 14px;white-space:pre-wrap;font-size:14px;line-height:1.7;}
.sec{margin-top:11px;font-size:12px;color:#98a2bb;font-weight:700;text-transform:uppercase;letter-spacing:.05em;}
.err{background:#0f1420;border-left:3px solid #e0637a;border-radius:0 10px 10px 0;padding:9px 12px;margin-top:7px;font-size:13px;}
.err .w{color:#ff9aa5;text-decoration:line-through;}
.err .r{color:#7fe0a4;font-weight:600;}
.err .y{color:#98a2bb;font-size:12.5px;margin-top:3px;}
.good{color:#7fe0a4;font-size:13px;margin-top:6px;}
.adv{color:#8fc0ff;font-size:13px;margin-top:6px;}
.fixed{background:#0f1420;border-radius:11px;padding:11px 13px;margin-top:7px;font-size:13.5px;color:#cfe3ff;white-space:pre-wrap;}
.note{width:100%;background:#0f1420;border:1px solid #2a3245;color:#e9edf7;border-radius:10px;padding:10px;
  font:inherit;min-height:60px;margin-top:7px;}
.row2{display:flex;gap:9px;margin-top:8px;align-items:center;}
.ok{color:#7fe0a4;font-size:12.5px;display:none;}
.empty{color:#98a2bb;text-align:center;padding:40px 10px;}
</style></head><body><div class="wrap">
<a class="back" href="/admin">&larr; Adminka</a>
<h1>O'quvchi javoblari</h1>
<p class="sub">Yozma topshiriqlarga berilgan javoblar. AI avtomatik tekshirib, xatolarni ajratib beradi &mdash;
siz ko'rib chiqib, o'z izohingizni qo'shishingiz mumkin.</p>
<div class="bar">
  <div><label>Daraja</label><select id="lv"><option value="">Hammasi</option><option value="A1">A1-A2</option><option value="B1">B1-B2</option></select></div>
  <div><label>Kun</label><input id="dy" type="number" min="1" max="120" placeholder="hammasi" style="width:110px;"></div>
  <button onclick="load()">Ko'rsatish</button>
</div>
<div id="list"><div class="empty">Yuklanmoqda...</div></div>
</div>
<script>
function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function load(){
  var lv=document.getElementById('lv').value, dy=document.getElementById('dy').value;
  document.getElementById('list').innerHTML='<div class="empty">Yuklanmoqda...</div>';
  fetch('/admin/javoblar-list?level='+lv+'&day='+dy).then(function(r){return r.json();}).then(function(j){
    if(!j.ok){document.getElementById('list').innerHTML='<div class="empty">Xato</div>';return;}
    if(!j.items.length){document.getElementById('list').innerHTML='<div class="empty">Hozircha javob yo\\'q</div>';return;}
    var h='';
    j.items.forEach(function(it){
      var ai=it.ai, sc=(ai&&typeof ai.score==='number')?ai.score:null;
      var cls=sc===null?'':(sc>=8?'s-hi':(sc>=5?'s-mid':'s-lo'));
      h+='<div class="card"><div class="hd"><span class="who">'+esc(it.name)+'</span>'+
         '<span class="meta">'+esc(it.level)+' &middot; '+it.day+'-kun &middot; '+esc(it.title||('#'+(it.idx+1)))+
         ' &middot; '+esc(it.at)+'</span>'+
         (sc===null?'<span class="score s-mid" style="margin-left:auto;">AI yo\\'q</span>':'<span class="score '+cls+'">'+sc+' / 10</span>')+
         '</div><div class="ans">'+esc(it.answer)+'</div>';
      if(ai){
        if(ai.good) h+='<div class="good">\u2713 '+esc(ai.good)+'</div>';
        if(ai.errors&&ai.errors.length){
          h+='<div class="sec">Xatolar ('+ai.errors.length+')</div>';
          ai.errors.forEach(function(e){
            h+='<div class="err"><span class="w">'+esc(e.wrong)+'</span> &rarr; <span class="r">'+esc(e.right)+'</span>'+
               (e.why?'<div class="y">'+esc(e.why)+'</div>':'')+'</div>';
          });
        }
        if(ai.fixed){h+='<div class="sec">To\\'g\\'rilangan matn</div><div class="fixed">'+esc(ai.fixed)+'</div>';}
        if(ai.advice) h+='<div class="adv">\u2192 '+esc(ai.advice)+'</div>';
      }
      h+='<div class="sec">O\\'qituvchi izohi</div>'+
         '<textarea class="note" id="n'+it.id+'" placeholder="O\\'quvchiga izoh...">'+esc(it.note)+'</textarea>'+
         '<div class="row2"><button class="ghost" onclick="saveNote('+it.id+')">Izohni saqlash</button>'+
         '<span class="ok" id="o'+it.id+'">saqlandi</span></div></div>';
    });
    document.getElementById('list').innerHTML=h;
  }).catch(function(e){document.getElementById('list').innerHTML='<div class="empty">Xato: '+e.message+'</div>';});
}
function saveNote(id){
  fetch('/admin/javob-note',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({id:id,note:document.getElementById('n'+id).value})})
   .then(function(r){return r.json();}).then(function(j){
     if(j.ok){var o=document.getElementById('o'+id);o.style.display='inline';setTimeout(function(){o.style.display='none';},1600);}
   });
}
load();
</script></body></html>"""


UROK_PAGE = """<!doctype html><html lang="uz"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Urok mashqlari</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#11151f;color:#e9edf7;font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;}
.wrap{max-width:900px;margin:0 auto;padding:20px 16px 60px;}
h1{font-size:20px;margin:0 0 4px;}
.sub{color:#98a2bb;font-size:13px;margin:0 0 20px;}
.card{background:#1a2130;border:1px solid #2a3245;border-radius:14px;padding:16px;margin-bottom:14px;}
label{display:block;font-size:12px;color:#98a2bb;margin-bottom:5px;font-weight:600;}
select,input[type=number],textarea,input[type=text]{width:100%;background:#0f1420;border:1px solid #2a3245;
  color:#e9edf7;border-radius:10px;padding:10px 12px;font:inherit;}
textarea{min-height:240px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;}
.row{display:flex;gap:12px;flex-wrap:wrap;}
.row>div{flex:1;min-width:130px;}
button{background:#1f54e0;color:#fff;border:0;border-radius:10px;padding:11px 16px;
  font:600 14px inherit;cursor:pointer;}
button.ghost{background:#2a3245;}
button:disabled{opacity:.5;cursor:not-allowed;}
.btns{display:flex;gap:10px;flex-wrap:wrap;margin-top:14px;}
.msg{padding:10px 14px;border-radius:10px;margin-top:12px;font-size:13px;display:none;}
.msg.ok{background:#15341f;color:#7fe0a4;border:1px solid #2a6b44;display:block;}
.msg.err{background:#3a1a1e;color:#ff9aa5;border:1px solid #7b2a35;display:block;}
.msg.info{background:#13253f;color:#8fc0ff;border:1px solid #2a4b7b;display:block;}
.t{background:#0f1420;border:1px solid #2a3245;border-radius:12px;padding:12px 14px;margin-bottom:9px;}
.t-h{display:flex;align-items:center;gap:9px;flex-wrap:wrap;}
.badge{font-size:10px;font-weight:800;padding:3px 9px;border-radius:99px;letter-spacing:.04em;text-transform:uppercase;}
.b-fill{background:#1f54e0;color:#fff;}.b-choose{background:#8b6bff;color:#fff;}
.b-truefalse{background:#25c274;color:#fff;}.b-match{background:#e8a33d;color:#1a1a1a;}
.b-sort{background:#e0637a;color:#fff;}.b-write{background:#2a3245;color:#cfd8ea;}
.t-t{font-weight:700;}
.t-n{color:#98a2bb;font-size:12px;margin-left:auto;}
.t-p{color:#9aa5bd;font-size:12.5px;margin-top:7px;line-height:1.5;}
.t-p b{color:#7fe0a4;font-weight:600;}
a.back{display:inline-block;color:#1f54e0;text-decoration:none;font-size:13px;font-weight:650;background:rgba(31,84,224,.1);border-radius:11px;padding:8px 14px;transition:background .12s ease, transform .12s ease;}
.back:hover{background:rgba(31,84,224,.17);transform:translateX(-2px);}

</style></head><body><div class="wrap">
<a class="back" href="/admin">&larr; Adminka</a>
<h1 style="margin-top:10px;">Urok mashqlari</h1>
<p class="sub">Dars PDF ini yuklang &mdash; AI mashqlarni o'zi ajratib, ilovaga tushadigan ko'rinishga keltiradi.
Saqlashdan oldin ko'rib chiqing.</p>

<div class="card">
  <div class="row">
    <div><label>Daraja</label><select id="lv"><option value="A1">A1-A2</option><option value="B1">B1-B2</option></select></div>
    <div><label>Kun</label><input type="number" id="dy" value="1" min="1" max="120"></div>
    <div style="flex:0 0 auto;display:flex;align-items:flex-end;"><button class="ghost" onclick="loadCur()">Mavjudini ko'rish</button></div>
  </div>
  <div style="margin-top:14px;"><label>Urok nomi (ixtiyoriy)</label><input type="text" id="ut" placeholder="Знакомство. Биография. Семья."></div>
  <div style="margin-top:14px;"><label>Dars PDF (1-kun / 2-kun / 3-kun &mdash; har birini o'z kuniga)</label>
    <input type="file" id="pdf" accept="application/pdf" style="padding:9px 0;border:0;background:none;"></div>
  <div class="btns">
    <button id="aiBtn" onclick="runAI()">AI bilan ajratish</button>
    <button class="ghost" onclick="toggleJson()" id="jsBtn">JSON ni ko'rsatish</button>
  </div>
  <div class="msg" id="m"></div>
</div>

<div id="preview"></div>

<div class="card" id="jsonCard" style="display:none;">
  <label>Mashqlar JSON (qo'lda tahrirlash)</label>
  <textarea id="js" spellcheck="false"></textarea>
  <div class="btns"><button class="ghost" onclick="applyJson()">JSON ni qo'llash</button></div>
</div>

<div class="card">
  <button onclick="saveAll()" id="saveBtn">Saqlash</button>
  <span style="color:#98a2bb;font-size:12.5px;margin-left:10px;">Faqat mashqlar yoziladi &mdash; darsning boshqa qismiga tegilmaydi.</span>
  <div class="msg" id="m2"></div>
</div>
</div>
<script>
var TASKS = [];
function msg(id, kind, text){var e=document.getElementById(id);e.className='msg '+kind;e.textContent=text;}
function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}

function render(){
  var h='';
  if(!TASKS.length){ h='<div class="card" style="color:#98a2bb;">Hozircha mashq yo\\'q.</div>'; }
  TASKS.forEach(function(t,i){
    var n=0, p='';
    if(t.type==='write'){ n=(t.prompts||[]).length; p=(t.prompts||[]).slice(0,3).map(esc).join('<br>'); }
    else { n=(t.items||[]).length;
      p=(t.items||[]).slice(0,3).map(function(it){
        if(t.type==='fill') return esc(it[0])+' &rarr; <b>'+esc(it[1])+'</b>';
        if(t.type==='choose') return esc(it[0])+' &rarr; <b>'+esc((it[1]||[])[it[2]])+'</b>';
        if(t.type==='truefalse') return esc(it[0])+' &rarr; <b>'+(it[1]==='1'?'Верно':'Неверно')+'</b>';
        if(t.type==='match') return esc(it[0])+' &rarr; <b>'+esc(it[1])+'</b>';
        if(t.type==='sort') return esc(it[0])+' &rarr; <b>'+esc((t.cols||[])[it[1]])+'</b>';
        return esc(it[0]);
      }).join('<br>');
    }
    h+='<div class="t"><div class="t-h"><span class="badge b-'+t.type+'">'+t.type+'</span>'+
       '<span class="t-t">'+esc(t.title||'')+'</span>'+
       '<span class="t-n">'+n+' ta</span></div>'+
       (t.desc?'<div class="t-p" style="color:#8fa0c0;">'+esc(t.desc)+'</div>':'')+
       '<div class="t-p">'+p+(n>3?'<br>&hellip; yana '+(n-3)+' ta':'')+'</div></div>';
  });
  document.getElementById('preview').innerHTML = h;
  document.getElementById('js').value = JSON.stringify(TASKS, null, 2);
}
function toggleJson(){
  var c=document.getElementById('jsonCard'), b=document.getElementById('jsBtn');
  var on = c.style.display==='none';
  c.style.display = on?'block':'none';
  b.textContent = on?'JSON ni yashirish':'JSON ni ko\\'rsatish';
}
function applyJson(){
  try{ var v=JSON.parse(document.getElementById('js').value);
    if(!Array.isArray(v)) throw new Error('massiv bo\\'lishi kerak');
    TASKS=v; render(); msg('m','ok','JSON qo\\'llandi: '+TASKS.length+' ta mashq.');
  }catch(e){ msg('m','err','JSON xato: '+e.message); }
}
function loadCur(){
  var lv=document.getElementById('lv').value, dy=document.getElementById('dy').value;
  msg('m','info','Yuklanmoqda...');
  fetch('/admin/urok-get?level='+lv+'&day='+dy).then(function(r){return r.json();}).then(function(j){
    if(!j.ok){ msg('m','err',j.error||'Xato'); return; }
    TASKS=j.tasks||[]; document.getElementById('ut').value=j.urok_title||''; render();
    msg('m', TASKS.length?'ok':'info', TASKS.length? ('Bazada '+TASKS.length+' ta mashq bor.') : 'Bu kunda hali mashq yo\\'q.');
  }).catch(function(e){ msg('m','err','Xato: '+e.message); });
}
function runAI(){
  var f=document.getElementById('pdf').files[0];
  if(!f){ msg('m','err','Avval PDF tanlang.'); return; }
  var lv=document.getElementById('lv').value, dy=document.getElementById('dy').value;
  var b=document.getElementById('aiBtn'); b.disabled=true; b.textContent='AI ishlayapti...';
  msg('m','info','PDF o\\'qilmoqda, AI mashqlarni ajratyapti. Bu 20-60 soniya olishi mumkin.');
  var fd=new FormData(); fd.append('level',lv); fd.append('day',dy); fd.append('file',f);
  fetch('/admin/urok-ai',{method:'POST',body:fd}).then(function(r){return r.json();}).then(function(j){
    b.disabled=false; b.textContent='AI bilan ajratish';
    if(!j.ok){ msg('m','err',j.error||'Xato'); return; }
    TASKS=j.tasks||[];
    if(j.urok_title && !document.getElementById('ut').value) document.getElementById('ut').value=j.urok_title;
    render();
    msg('m', TASKS.length?'ok':'err', TASKS.length? (TASKS.length+' ta mashq ajratildi. Ko\\'rib chiqing va Saqlang.') : 'Mashq topilmadi. PDF boshqa formatda bo\\'lishi mumkin.');
  }).catch(function(e){ b.disabled=false; b.textContent='AI bilan ajratish'; msg('m','err','Xato: '+e.message); });
}
function saveAll(){
  if(!TASKS.length){ msg('m2','err','Saqlanadigan mashq yo\\'q.'); return; }
  var lv=document.getElementById('lv').value, dy=document.getElementById('dy').value;
  var b=document.getElementById('saveBtn'); b.disabled=true;
  fetch('/admin/urok-save',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({level:lv,day:parseInt(dy,10),tasks:TASKS,urok_title:document.getElementById('ut').value})
  }).then(function(r){return r.json();}).then(function(j){
    b.disabled=false;
    msg('m2', j.ok?'ok':'err', j.ok? ('Saqlandi: '+lv+' / '+dy+'-kun, '+TASKS.length+' ta mashq.') : (j.error||'Xato'));
  }).catch(function(e){ b.disabled=false; msg('m2','err','Xato: '+e.message); });
}
render();
</script></body></html>"""


AI_WRITE_SYSTEM = (
    "Sen rus tilini o'rganayotgan o'zbek o'quvchining YOZMA ishini tekshiruvchi tajribali o'qituvchisan. "
    "Daraja: A1-A2 yoki B1 — ya'ni o'quvchi boshlang'ich. Qattiq baho berma, lekin xatolarni aniq ko'rsat. "
    "QAT'IY faqat JSON qaytar, izoh va ``` belgisisiz.\n"
    "Tekshirish tartibi:\n"
    "- score: 0 dan 10 gacha umumiy baho (topshiriq bajarilganmi, gaplar tushunarlimi).\n"
    "- good: o'quvchi NIMANI to'g'ri qilgani — 1-2 ta qisqa jumla, o'zbekcha.\n"
    "- errors: har bir xato uchun alohida obyekt. wrong — o'quvchi yozgan noto'g'ri bo'lak (aynan o'z matnidan), "
    "right — to'g'rilangan variant, why — nega shunday, o'zbekcha, qisqa (bir jumla). "
    "Faqat haqiqiy xatolarni ol: grammatika, kelishik, fe'l shakli, so'z tartibi, imlo. "
    "Urg'u yo'qligi XATO EMAS. Eng muhim 5 tasidan ko'pini yozma.\n"
    "- fixed: o'quvchi matnining to'liq to'g'rilangan varianti (rus tilida).\n"
    "- advice: keyingi safar nimaga e'tibor berishi kerakligi, o'zbekcha, bir jumla.\n"
    "Agar matn topshiriqqa umuman aloqasiz bo'lsa yoki rus tilida bo'lmasa, score=0 qo'y va "
    "advice da buni muloyim ayt.\n"
    "JSON sxemasi: {\"score\":0,\"good\":\"\",\"errors\":[{\"wrong\":\"\",\"right\":\"\",\"why\":\"\"}],"
    "\"fixed\":\"\",\"advice\":\"\"}"
)

def ai_check_writing(task, answer, level):
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    prompts = "\n".join("- " + str(p) for p in (task.get("prompts") or []))
    sample = task.get("sample") or ""
    user_msg = (f"Daraja: {level}\n"
                f"Topshiriq: {task.get('title','')}\n"
                f"Savollar/ko'rsatmalar:\n{prompts}\n"
                + (f"Namuna javob (o'qituvchi yozgan):\n{sample}\n" if sample else "")
                + f"\nO'QUVCHINING JAVOBI:\n{answer[:4000]}\n\nFAQAT JSON qaytar.")
    msg = client.messages.create(
        model=AI_MODEL, max_tokens=2000, system=AI_WRITE_SYSTEM,
        messages=[{"role": "user", "content": user_msg}]
    )
    text = "".join(getattr(b, "text", "") for b in msg.content).strip()
    data = _try_json(_extract_json(text))
    if data is None:
        raise ValueError("AI javobi tushunarsiz")
    try:
        sc = int(data.get("score") or 0)
    except Exception:
        sc = 0
    errs = []
    for e in (data.get("errors") or [])[:6]:
        if isinstance(e, dict) and str(e.get("wrong", "")).strip():
            errs.append({"wrong": str(e.get("wrong", ""))[:200],
                         "right": str(e.get("right", ""))[:200],
                         "why": str(e.get("why", ""))[:300]})
    return {"score": max(0, min(10, sc)),
            "good": str(data.get("good", ""))[:400],
            "errors": errs,
            "fixed": str(data.get("fixed", ""))[:3000],
            "advice": str(data.get("advice", ""))[:400]}


def save_task_answer(uid, level, day, idx, title, answer, ai):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""INSERT INTO task_answers (user_id, level, day, idx, task_title, answer, ai_json)
                   VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                (uid, level, int(day), int(idx), title or "", answer,
                 json.dumps(ai, ensure_ascii=False) if ai else None))
    conn.commit(); cur.close(); conn.close()


@flask_app.route("/api/task-answer", methods=["POST"])
def api_task_answer():
    d = request.json or {}
    user = verify_init_data(d.get("initData") or "")
    if user is None or not user.get("id"):
        return jsonify({"ok": False, "error": "auth"}), 401
    uid = int(user["id"])
    lvl = (d.get("level") or "").strip().upper()
    lvl = "B1" if lvl.startswith("B") else "A1"
    try:
        day = int(d.get("day")); idx = int(d.get("idx"))
    except Exception:
        return jsonify({"ok": False, "error": "ma'lumot noto'g'ri"}), 400
    answer = (d.get("answer") or "").strip()
    if len(answer) < 10:
        return jsonify({"ok": False, "error": "javob juda qisqa"}), 400
    answer = answer[:6000]
    row = get_content(lvl, day)
    tasks = (row or {}).get("tasks") or []
    task = tasks[idx] if 0 <= idx < len(tasks) else {}
    ai = None; err = None
    if ai_configured():
        try:
            ai = ai_check_writing(task, answer, lvl)
        except Exception as e:
            logger.exception("AI yozma tekshiruv xato")
            err = str(e)
    try:
        save_task_answer(uid, lvl, day, idx, task.get("title", ""), answer, ai)
    except Exception:
        logger.exception("Javob saqlash xato")
    return jsonify({"ok": True, "ai": ai, "ai_error": err})


@flask_app.route("/admin/javoblar")
@require_admin
def admin_javoblar_page():
    return JAVOB_PAGE


@flask_app.route("/admin/javoblar-list")
def admin_javoblar_list():
    check_api_auth()
    level = request.args.get("level") or ""
    day = request.args.get("day") or ""
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    q = """SELECT a.id, a.user_id, a.level, a.day, a.idx, a.task_title, a.answer, a.ai_json,
                  a.teacher_note, a.created_at,
                  COALESCE(u.first_name,'') AS first_name, COALESCE(u.username,'') AS username
           FROM task_answers a LEFT JOIN users u ON u.user_id = a.user_id WHERE 1=1"""
    p = []
    if level:
        q += " AND a.level=%s"; p.append(level)
    if day:
        try:
            q += " AND a.day=%s"; p.append(int(day))
        except Exception:
            pass
    q += " ORDER BY a.created_at DESC LIMIT 200"
    cur.execute(q, p)
    rows = cur.fetchall(); cur.close(); conn.close()
    out = []
    for r in rows:
        out.append({"id": r["id"], "user_id": r["user_id"],
                    "name": (r["first_name"] or r["username"] or str(r["user_id"])),
                    "username": r["username"], "level": r["level"], "day": r["day"],
                    "idx": r["idx"], "title": r["task_title"], "answer": r["answer"],
                    "ai": r["ai_json"], "note": r["teacher_note"] or "",
                    "at": r["created_at"].strftime("%Y-%m-%d %H:%M") if r["created_at"] else ""})
    return {"ok": True, "items": out}


@flask_app.route("/admin/javob-note", methods=["POST"])
def admin_javob_note():
    check_api_auth()
    d = request.get_json(silent=True) or {}
    try:
        aid = int(d.get("id"))
    except Exception:
        return {"ok": False, "error": "id yo'q"}, 400
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE task_answers SET teacher_note=%s WHERE id=%s", ((d.get("note") or "")[:2000], aid))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

@flask_app.route("/admin/enrich", methods=["POST"])
def admin_enrich():
    """AI SIZ: bazadagi darsga pos / passive / high belgilarini qo'yadi.
    Saqlangan PDF matnidan foydalanadi. Bir soniyada ishlaydi, pul ketmaydi."""
    check_api_auth()
    d = request.get_json(silent=True) or {}
    level = d.get("level"); day = d.get("day")
    if not level or not day:
        return {"ok": False, "error": "daraja/kun yo'q"}, 400
    day = int(day)
    row = get_content(level, day)
    if not row:
        return {"ok": False, "error": "Bu kunda dars yo'q"}, 400
    data = dict(row)
    try:
        text = get_stored_pdf_text(level, day) or ""
    except Exception:
        logger.exception("PDF matni o'qilmadi")
        text = ""
    before = check_lesson(data, day)
    data = enrich_lesson(data, text, day)
    after = check_lesson(data, day)
    try:
        save_content_full(level, day, data)
    except Exception as e:
        logger.exception("Enrich saqlash xato")
        return {"ok": False, "error": str(e)}, 500
    voc = data.get("vocab") or []
    frm = data.get("formulas") or []
    gr = data.get("grammar") or []
    return {"ok": True,
            "vocab": len(voc),
            "passive": sum(1 for v in voc if v.get("passive")),
            "formulas": len(frm),
            "formulas_passive": sum(1 for f in frm if f.get("passive")),
            "grammar": len(gr),
            "grammar_high": sum(1 for g in gr if g.get("high")),
            "pdf": bool(text),
            "before": before, "after": after}


@flask_app.route("/admin/urok")
@require_admin
def admin_urok_page():
    return UROK_PAGE


@flask_app.route("/admin/ai-fill-part", methods=["POST"])
def admin_ai_fill_part():
    """Saqlangan PDF dan FAQAT bitta bo'limni qayta oladi va qo'shib qo'yadi.
    Mashqlarga va boshqa bo'limlarga TEGMAYDI."""
    check_api_auth()
    body = request.get_json(force=True, silent=True) or {}
    level = (body.get("level") or "A1").strip()
    day = int(body.get("day") or 1)
    part = (body.get("part") or "").strip()
    if part not in AI_PART_SYSTEM:
        return {"ok": False, "error": f"noma'lum bo'lim: {part}"}, 400

    # saqlangan PDF ni topamiz
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT url, filename FROM lesson_files WHERE level=%s AND day=%s LIMIT 1", (level, day))
    row = cur.fetchone(); cur.close(); conn.close()
    if not row or not row.get("url"):
        return {"ok": False, "error": "bu kun uchun saqlangan PDF topilmadi"}, 404

    raw = None
    try:
        # avval R2 dan to'g'ridan-to'g'ri (ochiq URL 403 berishi mumkin)
        obj = get_r2_client().get_object(Bucket=R2_BUCKET, Key=f"pdfs/{level}/{day}.pdf")
        raw = obj["Body"].read()
    except Exception:
        logger.info("R2 dan to'g'ridan olinmadi, URL orqali urinamiz")
        try:
            import urllib.request
            with urllib.request.urlopen(row["url"], timeout=60) as fh:
                raw = fh.read()
        except Exception as e:
            logger.exception("PDF o'qilmadi")
            return {"ok": False, "error": f"PDF o'qilmadi: {e}"}, 500
    try:
        text = extract_pdf_text_bytes(raw)
    except Exception as e:
        logger.exception("PDF matni chiqmadi")
        return {"ok": False, "error": f"PDF matni chiqmadi: {e}"}, 500
    if not (text or "").strip():
        return {"ok": False, "error": "PDF dan matn chiqmadi"}, 400

    try:
        got = ai_generate_part(text, level, day, part)
    except Exception as e:
        logger.exception("AI bo'lak xato")
        return {"ok": False, "error": str(e)}, 500

    cur_data = get_content(level, day) or {}
    merged = dict(cur_data)
    changed = {}
    for k in PART_EMPTY[part]:
        v = got.get(k)
        if v not in (None, "", []):
            merged[k] = v
            changed[k] = len(v) if isinstance(v, (list, str)) else 1
    if part == "vocab":
        merged, _ = fill_stress(merged, level, day)
        merged, _ = fill_uz_examples(merged)
    merged = polish_lesson(fill_reading_titles(merged, text), day)
    merged["shadowing_ru"] = ""; merged["shadowing_uz"] = ""
    merged.pop("tasks", None)          # mashqlarga tegmaymiz
    save_content_full(level, day, merged)
    return {"ok": True, "part": part, "changed": changed, "file": row.get("filename") or ""}


@flask_app.route("/admin/lessons-overview")
def admin_lessons_overview():
    """Har kunning to'ldirilganligi — ikki panelli Darslar sahifasi uchun."""
    check_api_auth()
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM content ORDER BY level, day")
    rows = cur.fetchall()
    cur.execute("SELECT level, day, slot FROM audios")
    auds = cur.fetchall()
    cur.close(); conn.close()

    have_aud = {}
    for a in auds:
        have_aud.setdefault((a["level"], int(a["day"])), set()).add(a["slot"])

    def jlen(row, key):
        v = row.get(key)
        if isinstance(v, list):
            return len(v)
        if isinstance(v, str) and v.strip():
            try:
                p = json.loads(v)
                return len(p) if isinstance(p, list) else 0
            except Exception:
                return 0
        return 0

    out = {"A1": [], "B1": []}
    by = {(r["level"], int(r["day"])): r for r in rows}
    maxday = {}
    for lvl in ("A1", "B1"):
        ds = [int(r["day"]) for r in rows if r["level"] == lvl]
        maxday[lvl] = max(ds) if ds else 0

    for lvl in ("A1", "B1"):
        last = max(maxday[lvl], 7)
        last = ((last - 1) // 7 + 1) * 7          # haftani to'ldirib ko'rsatamiz
        for day in range(1, last + 1):
            r = by.get((lvl, day)) or {}
            kind = day_kind(day)
            aud = have_aud.get((lvl, day), set())
            parts = []   # (nom, bor_mi, kerak_mi, qiymat)
            if kind == "dars":
                parts = [("Lug'at", jlen(r, "vocab"), True),
                         ("Iboralar", jlen(r, "formulas"), True),
                         ("Grammatika", jlen(r, "grammar"), True),
                         ("Xatolar", jlen(r, "mistakes"), True),
                         ("Mashqlar", jlen(r, "tasks"), True)]
            elif kind == "audio":
                parts = [("Audio matn", jlen(r, "audio_scripts"), True),
                         ("Test savoli", jlen(r, "audio_questions"), True),
                         ("Mashqlar", jlen(r, "tasks"), True),
                         ("Audio fayl", len([x for x in aud if x.startswith("audio")]), True)]
            elif kind == "matn":
                parts = [("Matnlar", jlen(r, "reading_texts"), True),
                         ("Savollar", jlen(r, "reading_tasks"), True),
                         ("Mashqlar", jlen(r, "tasks"), True)]
            else:  # exam
                parts = [("Imtihon savollari", jlen(r, "exam_questions"), True)]

            done = sum(1 for _, v, _ in parts if v > 0)
            pct = int(round(done * 100.0 / max(1, len(parts))))
            out[lvl].append({
                "day": day, "kind": kind,
                "title": (r.get("title") or "").strip(),
                "pct": pct,
                "parts": [{"name": n, "v": v} for n, v, _ in parts],
            })
    return {"ok": True, "levels": out}


@flask_app.route("/admin/urok-get")
def admin_urok_get():
    check_api_auth()
    level = request.args.get("level", "A1")
    try:
        day = int(request.args.get("day", 1))
    except Exception:
        return {"ok": False, "error": "kun noto'g'ri"}, 400
    row = get_content(level, day)
    tasks = (row or {}).get("tasks") or []
    return {"ok": True, "tasks": tasks, "urok_title": (row or {}).get("urok_title") or ""}


@flask_app.route("/admin/urok-ai", methods=["POST"])
def admin_urok_ai():
    check_api_auth()
    if not ai_configured():
        return {"ok": False, "error": "AI sozlanmagan (ANTHROPIC_API_KEY yo'q)"}, 400
    level = request.form.get("level"); day = request.form.get("day")
    f = request.files.get("file")
    if not (level and day and f):
        return {"ok": False, "error": "ma'lumot to'liq emas"}, 400
    try:
        import io
        from pypdf import PdfReader
        data_bytes = f.read()
        reader = PdfReader(io.BytesIO(data_bytes))
        text = "\n".join((p.extract_text() or "") for p in reader.pages)
        if not text.strip():
            return {"ok": False, "error": "PDF dan matn topilmadi (skaner/rasm bo'lishi mumkin)"}, 400
        if r2_configured():
            try:
                url = upload_pdf_to_r2(data_bytes, level, int(day))
                save_lesson_file(level, int(day), f.filename or "urok.pdf", url)
            except Exception:
                logger.exception("PDF saqlash xato (davom etamiz)")
        res = ai_generate_tasks(text, level, int(day))
    except Exception as e:
        logger.exception("Urok AI xato")
        return {"ok": False, "error": str(e)}, 500
    return {"ok": True, "tasks": res.get("tasks", []), "urok_title": res.get("urok_title", "")}


@flask_app.route("/admin/urok-save", methods=["POST"])
def admin_urok_save():
    check_api_auth()
    d = request.get_json(silent=True) or {}
    level = d.get("level"); day = d.get("day"); tasks = d.get("tasks")
    if not level or not day or not isinstance(tasks, list):
        return {"ok": False, "error": "ma'lumot to'liq emas"}, 400
    try:
        cleaned = _clean_tasks({"tasks": tasks, "urok_title": d.get("urok_title", "")})
        cleaned["tasks"] = fix_task_sections(cleaned["tasks"], int(day))
        save_tasks(level, int(day), cleaned["tasks"], d.get("urok_title", "") or "")
    except Exception as e:
        logger.exception("Urok saqlash xato")
        return {"ok": False, "error": str(e)}, 500
    return {"ok": True, "count": len(cleaned["tasks"])}


@flask_app.route("/admin/upload-audio", methods=["POST"])
def admin_upload_audio():
    check_api_auth()
    if not r2_configured():
        return {"ok": False, "error": "R2 sozlanmagan"}, 400
    level = request.form.get("level"); day = request.form.get("day")
    slot = request.form.get("slot"); f = request.files.get("file")
    if not (level and day and slot and f):
        return {"ok": False, "error": "ma'lumot to'liq emas"}, 400
    if slot not in AUDIO_SLOTS:
        return {"ok": False, "error": "bo'lim noto'g'ri"}, 400
    try:
        url = upload_audio_to_r2(f, level, int(day), slot)
        save_audio(level, int(day), slot, url)
    except Exception as e:
        logger.exception("R2 yuklash xato")
        return {"ok": False, "error": str(e)}, 500
    return {"ok": True, "url": url}

@flask_app.route("/admin/delete-audio", methods=["POST"])
def admin_delete_audio():
    check_api_auth()
    d = request.json or {}
    level = (d.get("level") or "").strip()
    slot = (d.get("slot") or "").strip()
    try:
        day = int(d.get("day"))
    except Exception:
        return {"ok": False, "error": "kun noto'g'ri"}, 400
    if not level or slot not in AUDIO_SLOTS:
        return {"ok": False, "error": "ma'lumot to'liq emas"}, 400
    delete_audio(level, day, slot)
    return {"ok": True}


@flask_app.route("/admin/broadcast", methods=["POST"])
def admin_broadcast():
    check_owner()
    d = request.json or {}
    text = (d.get("text") or "").strip()
    btns = d.get("buttons") or []
    send_at = (d.get("send_at") or "").strip()
    audience = (d.get("audience") or "").strip()
    if not text:
        return {"ok": False, "error": "matn yo'q"}, 400
    if send_at:
        send_at = send_at.replace("T", " ")
        save_scheduled(text, btns, send_at)
        return {"ok": True, "scheduled": True}
    threading.Thread(target=send_broadcast_sync, args=(text, btns, audience)).start()
    return {"ok": True}

@flask_app.route("/admin/segments")
@require_admin
def admin_segments():
    check_owner()
    def pack(kind, key, users):
        ku = kind + ":" + str(key)
        return {"key": key, "count": len(users),
                "users": [{"id": u["user_id"], "name": u.get("first_name") or "—",
                           "username": u.get("username") or "", "gap": u.get("gap")} for u in users[:80]],
                "tpl": _seg_tpl(ku), "auto": _seg_auto(ku)}
    inactive = [pack("in", d, seg_inactive_users(d)) for d in INACTIVE_SEGMENTS]
    streak = [pack("st", n, seg_streak_users(n)) for n in STREAK_SEGMENTS]
    cu = seg_inactive_users(CONTACT_MIN_DAYS, ge=True)
    contact = [{"id": u["user_id"], "name": u.get("first_name") or "—",
                "username": u.get("username") or "", "gap": u.get("gap")} for u in cu[:200]]
    return jsonify({"inactive": inactive, "streak": streak, "contact": contact,
                    "contact_count": len(cu), "contact_min": CONTACT_MIN_DAYS})

@flask_app.route("/admin/segment-save", methods=["POST"])
@require_admin
def admin_segment_save():
    check_owner()
    d = request.json or {}
    kind = (d.get("kind") or "").strip(); key = str(d.get("key") or "").strip()
    if kind not in ("in", "st") or not key:
        return {"ok": False, "error": "segment"}, 400
    ku = "seg:" + kind + ":" + key
    if "tpl" in d: set_setting(ku + ":tpl", d.get("tpl") or "")
    if "auto" in d: set_setting(ku + ":auto", "1" if d.get("auto") else "0")
    return {"ok": True}

@flask_app.route("/admin/segment-send", methods=["POST"])
@require_admin
def admin_segment_send():
    check_owner()
    d = request.json or {}
    kind = (d.get("kind") or "").strip(); key = str(d.get("key") or "").strip()
    text = (d.get("text") or "").strip()
    if kind not in ("in", "st") or not key:
        return {"ok": False, "error": "segment"}, 400
    if not text:
        return {"ok": False, "error": "matn yo'q"}, 400
    set_setting("seg:" + kind + ":" + key + ":tpl", text)
    ids = _seg_user_ids(kind, key)
    if not ids:
        return {"ok": True, "count": 0}
    threading.Thread(target=send_segment_sync, args=(ids, text)).start()
    return {"ok": True, "count": len(ids)}

@flask_app.route("/admin/segment-send-media", methods=["POST"])
@require_admin
def admin_segment_send_media():
    check_owner()
    import tempfile
    kind = (request.form.get("kind") or "").strip(); key = str(request.form.get("key") or "").strip()
    mtype = (request.form.get("mtype") or "").strip()
    caption = (request.form.get("caption") or "").strip()
    f = request.files.get("file")
    if kind not in ("in", "st") or not key:
        return {"ok": False, "error": "segment"}, 400
    if not f or mtype not in ("photo", "video", "audio"):
        return {"ok": False, "error": "fayl"}, 400
    ext = os.path.splitext(f.filename or "")[1] or ""
    fd, tmp = tempfile.mkstemp(suffix=ext); os.close(fd); f.save(tmp)
    if caption:
        set_setting("seg:" + kind + ":" + key + ":tpl", caption)
    ids = _seg_user_ids(kind, key)
    if not ids:
        try: os.remove(tmp)
        except Exception: pass
        return {"ok": True, "count": 0}
    threading.Thread(target=send_segment_sync, args=(ids, caption, mtype, tmp)).start()
    return {"ok": True, "count": len(ids)}

@flask_app.route("/admin/send-personal-media", methods=["POST"])
@require_admin
def admin_send_personal_media():
    check_owner()
    import tempfile
    uid = request.form.get("user_id")
    mtype = (request.form.get("mtype") or "").strip()
    caption = (request.form.get("caption") or "").strip()
    f = request.files.get("file")
    if not uid or not f or mtype not in ("photo", "video", "audio", "video_note"):
        return {"ok": False, "error": "fayl yoki tur"}, 400
    try:
        uid = int(uid)
    except Exception:
        return {"ok": False, "error": "user_id"}, 400
    ext = os.path.splitext(f.filename or "")[1] or ""
    fd, tmp = tempfile.mkstemp(suffix=ext); os.close(fd); f.save(tmp)
    threading.Thread(target=send_segment_sync, args=([uid], caption, mtype, tmp)).start()
    return {"ok": True}

@flask_app.route("/admin/schedule-cancel", methods=["POST"])
@require_admin
def admin_schedule_cancel():
    check_owner()
    d = request.json or {}
    try:
        cancel_scheduled(int(d.get("id")))
    except Exception:
        return {"ok": False, "error": "id"}, 400
    return {"ok": True}

@flask_app.route("/admin/delete-file", methods=["POST"])
@require_admin
def admin_delete_file():
    check_owner()
    d = request.json or {}
    level = (d.get("level") or "").strip()
    try:
        day = int(d.get("day"))
    except Exception:
        return {"ok": False, "error": "day"}, 400
    # R2 dan PDF ni o'chirish (best-effort), dars kontenti saqlanadi
    try:
        if r2_configured():
            get_r2_client().delete_object(Bucket=R2_BUCKET, Key=f"pdfs/{level}/{day}.pdf")
    except Exception as e:
        print("R2 delete-file error:", e)
    delete_lesson_file(level, day)
    return {"ok": True}

@flask_app.route("/admin/upload-material", methods=["POST"])
@require_admin
def admin_upload_material():
    level = (request.form.get("level") or "").strip()
    section = (request.form.get("section") or "").strip()
    try:
        day = int(request.form.get("day"))
    except Exception:
        return {"ok": False, "error": "day"}, 400
    f = request.files.get("file")
    if not f or not section:
        return {"ok": False, "error": "fayl/bo'lim"}, 400
    if not r2_configured():
        return {"ok": False, "error": "R2 sozlanmagan"}, 400
    try:
        slot = int(request.form.get("slot") or 1)
    except Exception:
        slot = 1
    try:
        url = upload_material_to_r2(f.read(), level, day, section, slot)
    except Exception as e:
        return {"ok": False, "error": str(e)}, 500
    fname = f.filename or "material.pdf"
    save_material(level, day, section, slot, fname, url)
    return {"ok": True, "url": url, "filename": fname, "slot": slot}

@flask_app.route("/admin/delete-material", methods=["POST"])
@require_admin
def admin_delete_material():
    d = request.json or {}
    level = (d.get("level") or "").strip()
    section = (d.get("section") or "").strip()
    try:
        day = int(d.get("day"))
    except Exception:
        return {"ok": False, "error": "day"}, 400
    try:
        slot = int(d.get("slot") or 1)
    except Exception:
        slot = 1
    try:
        if r2_configured():
            get_r2_client().delete_object(Bucket=R2_BUCKET, Key=f"materials/{level}/{day}/{section}_{slot}.pdf")
    except Exception as e:
        print("R2 delete-material error:", e)
    delete_material(level, day, section, slot)
    return {"ok": True}

@flask_app.route("/admin/broadcast-media", methods=["POST"])
def admin_broadcast_media():
    check_owner()
    import uuid, tempfile
    mtype = request.form.get("type", ""); caption = request.form.get("caption", "").strip()
    f = request.files.get("file")
    if mtype not in ("audio", "video_note") or not f:
        return {"ok": False}, 400
    ext = os.path.splitext(f.filename or "")[1] or (".mp4" if mtype == "video_note" else ".mp3")
    tmp = os.path.join(tempfile.gettempdir(), f"bc_{uuid.uuid4().hex}{ext}")
    f.save(tmp)
    threading.Thread(target=send_media_broadcast_sync, args=(mtype, tmp, caption)).start()
    return {"ok": True}

def run_flask():
    port = int(os.environ.get("PORT", 8080))
    try:
        from waitress import serve
        logger.info("Waitress server ishga tushdi (threads=8)")
        serve(flask_app, host="0.0.0.0", port=port, threads=8, channel_timeout=600)
    except ImportError:
        logger.warning("waitress topilmadi — Flask dev server bilan ishlayapti")
        flask_app.run(host="0.0.0.0", port=port)

# --- BOT ---
bot_app = None

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user.id, user.first_name, user.username)
    ensure_user_trial(user.id, user.first_name, user.username)
    kb = [[InlineKeyboardButton("✍️ Adminga yozish", url="https://t.me/" + (get_ui().get("link_admin") or "zamira_russian").lstrip("@").strip())]]
    tpl = get_ui().get("bot_welcome") or DEFAULT_UI["bot_welcome"]
    text = tpl.replace("{ism}", user.first_name or "").replace("{id}", str(user.id))
    await update.message.reply_text(
        text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("📌 /start — Bosh sahifa")

def send_reminders():
    if not bot_app: return
    from telegram.error import Forbidden, RetryAfter
    users = get_broadcast_users(); text = get_setting("reminder_text") or DEFAULT_REMINDER_TEXT
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📖 Darsga kirish", web_app=WebAppInfo(url=WEBAPP_URL))]])
    async def _s():
        for u in users:
            uid = u["user_id"]
            try:
                await bot_app.bot.send_message(chat_id=uid, text=text, reply_markup=kb)
            except RetryAfter as e:
                await asyncio.sleep(getattr(e, "retry_after", 5) + 1)
                try:
                    await bot_app.bot.send_message(chat_id=uid, text=text, reply_markup=kb)
                except Exception as e2:
                    logger.warning(f"Eslatma {uid}: {e2}")
            except Forbidden:
                mark_bot_blocked(uid)
            except Exception as e:
                logger.warning(f"Eslatma {uid}: {e}")
            await asyncio.sleep(0.04)
    loop = asyncio.new_event_loop(); asyncio.set_event_loop(loop)
    loop.run_until_complete(_s()); loop.close()

def check_scheduled():
    if not bot_app: return
    now = datetime.now(pytz.timezone("Asia/Tashkent")).replace(tzinfo=None)
    try:
        due = get_scheduled_due(now)
    except Exception:
        logger.exception("Scheduled tekshirish xato"); return
    for m in due:
        try:
            btns = json.loads(m.get("btns") or "[]")
            send_broadcast_sync(m["text"], btns)
            mark_scheduled_sent(m["id"])
        except Exception:
            logger.exception("Scheduled yuborish xato")

def send_broadcast_sync(text, btns=None, audience=None):
    if not bot_app: return
    from telegram.error import Forbidden, RetryAfter
    users = get_broadcast_users(audience)
    markup = build_markup(btns)
    async def _s():
        for u in users:
            uid = u["user_id"]
            msg = text.replace("{ism}", u.get("first_name") or "").replace("{id}", str(uid))
            try:
                await bot_app.bot.send_message(chat_id=uid, text=msg, reply_markup=markup)
                store_message(uid, "out", msg)
            except RetryAfter as e:
                await asyncio.sleep(getattr(e, "retry_after", 5) + 1)
                try:
                    await bot_app.bot.send_message(chat_id=uid, text=msg, reply_markup=markup)
                    store_message(uid, "out", msg)
                except Exception as e2:
                    logger.warning(f"Xabar {uid}: {e2}")
            except Forbidden:
                mark_bot_blocked(uid)
            except Exception as e:
                logger.warning(f"Xabar {uid}: {e}")
            await asyncio.sleep(0.04)
    loop = asyncio.new_event_loop(); asyncio.set_event_loop(loop)
    loop.run_until_complete(_s()); loop.close()

def build_markup(btns):
    if not btns: return None
    rows = []
    for b in btns:
        label = (b.get("label") or "").strip()
        if not label: continue
        if b.get("type") == "app":
            rows.append([InlineKeyboardButton(label, web_app=WebAppInfo(url=WEBAPP_URL))])
        else:
            url = (b.get("url") or "").strip()
            if url: rows.append([InlineKeyboardButton(label, url=url)])
    return InlineKeyboardMarkup(rows) if rows else None

def save_scheduled(text, btns, send_at):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("INSERT INTO scheduled_messages (text, btns, send_at, sent) VALUES (%s,%s,%s,FALSE)",
                (text, json.dumps(btns or []), send_at))
    conn.commit(); cur.close(); conn.close()

def get_scheduled_pending():
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM scheduled_messages WHERE sent=FALSE ORDER BY send_at")
    rows = cur.fetchall(); cur.close(); conn.close(); return rows

def get_scheduled_due(now_naive):
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM scheduled_messages WHERE sent=FALSE AND send_at <= %s", (now_naive,))
    rows = cur.fetchall(); cur.close(); conn.close(); return rows

def mark_scheduled_sent(mid):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE scheduled_messages SET sent=TRUE WHERE id=%s", (mid,))
    conn.commit(); cur.close(); conn.close()

def cancel_scheduled(mid):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM scheduled_messages WHERE id=%s", (mid,))
    conn.commit(); cur.close(); conn.close()

def send_media_broadcast_sync(mtype, path, caption):
    if not bot_app: return
    from telegram.error import Forbidden, RetryAfter
    users = get_broadcast_users()
    async def _s():
        fid = None
        for u in users:
            uid = u["user_id"]
            try:
                if mtype == "video_note":
                    if fid is None:
                        with open(path, "rb") as fh:
                            m = await bot_app.bot.send_video_note(chat_id=uid, video_note=fh)
                        fid = m.video_note.file_id
                    else:
                        await bot_app.bot.send_video_note(chat_id=uid, video_note=fid)
                    if caption: await bot_app.bot.send_message(chat_id=uid, text=caption)
                else:
                    if fid is None:
                        with open(path, "rb") as fh:
                            m = await bot_app.bot.send_audio(chat_id=uid, audio=fh, caption=caption or None)
                        fid = m.audio.file_id
                    else:
                        await bot_app.bot.send_audio(chat_id=uid, audio=fid, caption=caption or None)
            except RetryAfter as e:
                await asyncio.sleep(getattr(e, "retry_after", 5) + 1)
            except Forbidden:
                mark_bot_blocked(uid)
            except Exception as e:
                logger.warning(f"Media {uid}: {e}")
            await asyncio.sleep(0.05)
    loop = asyncio.new_event_loop(); asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_s())
    finally:
        loop.close()
        try:
            os.remove(path)
        except Exception:
            pass

# ===================== SEGMENTLI ESLATMALAR =====================
INACTIVE_SEGMENTS = [1, 3, 5, 7, 10, 14]
STREAK_SEGMENTS = [5, 10, 20, 30, 40, 50, 60]
CONTACT_MIN_DAYS = 10

DEFAULT_SEG_TEMPLATES = {
    "in:1": "Salom! Bugun darsni o'tkazib yubordingiz. Bir oz vaqt ajrating, 10 daqiqa ham yetadi. Davom etamizmi?",
    "in:3": "3 kundan beri ko'rinmadingiz. Rus tilini unutmaslik uchun bugun qaytib keling!",
    "in:5": "5 kun bo'ldi. Darslar sizni kutyapti. Keling, qaytadan boshlaymiz!",
    "in:7": "Bir hafta bo'ldi! Rus tilini tashlab qo'ymang — bugun 10 daqiqa ajrating, qaytamiz!",
    "in:10": "10 kundan beri yo'qsiz. O'rganganlaringiz esdan chiqmasidan, bugun qaytib keling!",
    "in:14": "2 hafta bo'ldi. Sizni sog'indik! Bir bosishda darslarga qayting va davom eting.",
    "st:5": "Zo'r! 5 kun ketma-ket o'qidingiz. Shu sur'atni davom ettiring!",
    "st:10": "10 kun ketma-ket! Ajoyib natija, siz bilan faxrlanamiz!",
    "st:20": "20 kun! Bu jiddiy intizom. Davom eting!",
    "st:30": "30 kun ketma-ket, bir oy! Siz haqiqiy yutuqchisiz!",
    "st:40": "40 kun! To'xtamang, natija ko'rinib turibdi!",
    "st:50": "50 kun ketma-ket! Ajoyib, manzilga yaqinsiz!",
    "st:60": "60 kun! Mukammal intizom. Tabriklaymiz!",
}

def _seg_tpl(ku):
    return get_setting("seg:" + ku + ":tpl") or DEFAULT_SEG_TEMPLATES.get(ku, "")

def _seg_auto(ku):
    return get_setting("seg:" + ku + ":auto") == "1"

def seg_inactive_users(days, ge=False):
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    op = ">=" if ge else "="
    cur.execute(
        "SELECT user_id, first_name, username, streak, "
        "(CURRENT_DATE - last_active::date) AS gap FROM users "
        "WHERE COALESCE(bot_blocked,FALSE)=FALSE AND COALESCE(blocked,FALSE)=FALSE "
        "AND last_active IS NOT NULL AND (CURRENT_DATE - last_active::date) " + op + " %s "
        "ORDER BY gap DESC, first_name", (days,))
    rows = cur.fetchall(); cur.close(); conn.close(); return rows

def seg_streak_users(n):
    conn = get_conn(); cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        "SELECT user_id, first_name, username, streak FROM users "
        "WHERE COALESCE(bot_blocked,FALSE)=FALSE AND COALESCE(blocked,FALSE)=FALSE "
        "AND streak=%s ORDER BY first_name", (n,))
    rows = cur.fetchall(); cur.close(); conn.close(); return rows

def _seg_user_ids(kind, key):
    us = seg_inactive_users(int(key)) if kind == "in" else seg_streak_users(int(key))
    return [u["user_id"] for u in us]

def send_segment_sync(user_ids, text, mtype=None, path=None):
    if not bot_app or not user_ids:
        if path:
            try: os.remove(path)
            except Exception: pass
        return
    from telegram.error import Forbidden, RetryAfter
    cap = text or None
    async def _s():
        fid = None
        for uid in user_ids:
            try:
                if mtype and path:
                    if mtype == "photo":
                        if fid is None:
                            with open(path, "rb") as fh: m = await bot_app.bot.send_photo(chat_id=uid, photo=fh, caption=cap)
                            fid = m.photo[-1].file_id
                        else: await bot_app.bot.send_photo(chat_id=uid, photo=fid, caption=cap)
                    elif mtype == "video":
                        if fid is None:
                            with open(path, "rb") as fh: m = await bot_app.bot.send_video(chat_id=uid, video=fh, caption=cap)
                            fid = m.video.file_id
                        else: await bot_app.bot.send_video(chat_id=uid, video=fid, caption=cap)
                    elif mtype == "video_note":
                        if fid is None:
                            with open(path, "rb") as fh: m = await bot_app.bot.send_video_note(chat_id=uid, video_note=fh)
                            fid = m.video_note.file_id
                        else: await bot_app.bot.send_video_note(chat_id=uid, video_note=fid)
                        if cap: await bot_app.bot.send_message(chat_id=uid, text=cap)
                    else:
                        if fid is None:
                            with open(path, "rb") as fh: m = await bot_app.bot.send_audio(chat_id=uid, audio=fh, caption=cap)
                            fid = m.audio.file_id
                        else: await bot_app.bot.send_audio(chat_id=uid, audio=fid, caption=cap)
                else:
                    await bot_app.bot.send_message(chat_id=uid, text=text)
            except RetryAfter as e:
                await asyncio.sleep(getattr(e, "retry_after", 5) + 1)
            except Forbidden:
                mark_bot_blocked(uid)
            except Exception as e:
                logger.warning(f"Segment {uid}: {e}")
            await asyncio.sleep(0.04)
    loop = asyncio.new_event_loop(); asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_s())
    finally:
        loop.close()
        if path:
            try: os.remove(path)
            except Exception: pass

def send_auto_segments():
    if not bot_app: return
    for d in INACTIVE_SEGMENTS:
        if _seg_auto("in:" + str(d)):
            try:
                us = seg_inactive_users(d); tpl = _seg_tpl("in:" + str(d))
                if us and tpl: send_segment_sync([u["user_id"] for u in us], tpl)
            except Exception: logger.exception("auto seg in")
    for n in STREAK_SEGMENTS:
        if _seg_auto("st:" + str(n)):
            try:
                us = seg_streak_users(n); tpl = _seg_tpl("st:" + str(n))
                if us and tpl: send_segment_sync([u["user_id"] for u in us], tpl)
            except Exception: logger.exception("auto seg st")


scheduler = BackgroundScheduler(timezone=TASHKENT_TZ)

def reschedule_reminder(hour):
    try: scheduler.remove_job("reminder")
    except Exception: pass
    scheduler.add_job(send_reminders, "cron", hour=hour, minute=0, id="reminder", replace_existing=True)
    logger.info(f"Eslatma: soat {hour}:00")

async def _bot_sozla(app):
    """Yozuv maydoni yonidagi 'Ilova' tugmasi — har safar ishga tushganda qo'yiladi."""
    try:
        from telegram import MenuButtonWebApp
        await app.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Ilova", web_app=WebAppInfo(url=WEBAPP_URL)))
        logger.info("Menyu tugmasi qo'yildi: %s", WEBAPP_URL)
    except Exception as e:
        logger.warning("Menyu tugmasi qo'yilmadi: %s", e)


def run_bot():
    global bot_app
    loop = asyncio.new_event_loop(); asyncio.set_event_loop(loop)
    bot_app = ApplicationBuilder().token(BOT_TOKEN).post_init(_bot_sozla).build()
    bot_app.add_handler(CommandHandler("start", start))
    bot_app.add_handler(CommandHandler("help", help_command))
    bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    logger.info("Bot ishga tushdi...")
    bot_app.run_polling()

if __name__ == "__main__":
    init_db()
    hour = int(get_setting("reminder_hour") or 9)
    reschedule_reminder(hour); scheduler.start()
    scheduler.add_job(check_scheduled, "interval", minutes=1, id="sched_check", replace_existing=True)
    try:
        _sah = int(get_setting("seg_auto_hour") or "10")
    except Exception:
        _sah = 10
    scheduler.add_job(send_auto_segments, "cron", hour=_sah, minute=30, id="seg_auto", replace_existing=True)
    scheduler.add_job(announce_weekly_winner, "cron", day_of_week="mon", hour=10, minute=0, id="weekly_winner", replace_existing=True)
    scheduler.add_job(send_lesson_reminders, "cron", hour=9, minute=0, id="lesson_reminders", replace_existing=True)
    threading.Thread(target=run_flask, daemon=True).start()
    logger.info("Flask ishga tushdi")
    run_bot()
