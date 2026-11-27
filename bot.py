"""
Автоматичний новинний Telegram-канал про ШІ та технології.

Кожен запуск (раз на 30 хв):
  1. читає RSS/Atom-стрічки з SOURCES;
  2. ШІ одним запитом оцінює важливість усіх нових новин (0–10);
  3. ТЕРМІНОВІ (оцінка >= URGENT_SCORE) — одразу публікує, поза чергою;
  4. решту гідних кладе в чергу;
  5. раз на POST_EVERY_HOURS публікує найважливішу новину з черги
     (крім тихих годин уночі).

Без зовнішніх бібліотек — тільки стандартний Python 3.10+.
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

# ======================= НАЛАШТУВАННЯ =======================

# Звідки брати новини (можна додавати/видаляти рядки)
SOURCES = [
    "https://techcrunch.com/category/artificial-intelligence/feed/",
    "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
    "https://feeds.arstechnica.com/arstechnica/technology-lab",
    "https://www.technologyreview.com/topic/artificial-intelligence/feed",
    "https://dev.ua/rss",
    "https://ain.ua/feed/",
    "https://openai.com/news/rss.xml",          # офіційний блог OpenAI
    "https://blog.google/technology/ai/rss/",   # офіційний блог Google AI (Gemini)
]

# Який ШІ переписує тексти: "gemini" (безкоштовно) або "claude" (платно, якісніше)
AI_PROVIDER = os.getenv("AI_PROVIDER", "gemini")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-latest")
GEMINI_FALLBACK = os.getenv("GEMINI_FALLBACK", "gemini-flash-lite-latest")  # якщо основна перевантажена
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-haiku-5-5")

POST_EVERY_HOURS = float(os.getenv("POST_EVERY_HOURS", "3"))  # звичайний пост раз на N годин
URGENT_SCORE = int(os.getenv("URGENT_SCORE", "9"))        # від цієї оцінки — терміново, поза чергою
MIN_SCORE = int(os.getenv("MIN_SCORE", "5"))              # нижче — взагалі не публікуємо
MAX_URGENT_PER_DAY = int(os.getenv("MAX_URGENT_PER_DAY", "3"))  # захист від спаму "терміновими"
QUIET_HOURS = (23, 8)       # з 23:00 до 8:00 за Києвом звичайні пости не виходять (термінові — виходять)
MAX_AGE_HOURS = 24          # старші новини ігноруються
STATE_FILE = "state.json"   # тут бот пам'ятає, що вже бачив і що в черзі

CHANNEL_SIGNATURE = os.getenv("CHANNEL_SIGNATURE", "")  # напр. "@my_ai_news" — додається в кінці поста

SCORE_PROMPT = """Ти — головний редактор українського Telegram-каналу новин САМЕ ПРО ШТУЧНИЙ ІНТЕЛЕКТ.
Оціни важливість кожної новини для широкої аудиторії за шкалою 0–10.

ТЕМА КАНАЛУ — тільки ШІ: нові моделі та їхні можливості (ChatGPT, Claude, Gemini, Llama, Grok тощо),
компанії ШІ (OpenAI, Anthropic, Google DeepMind, Meta AI, xAI, Mistral…), чипи й дата-центри для ШІ,
закони та регулювання ШІ, застосування ШІ в медицині, науці, роботах, бізнесі, ШІ-функції в продуктах.
НЕ наша тема (= 0), якщо ШІ в новині немає: кібератаки й зломи, гаджети, смартфони, ігри, авто,
криптовалюти, загальні IT- і бізнес-новини. Якщо ШІ згаданий лише мимохідь — максимум 3.

10 — історична подія, про яку говоритимуть усі (вихід GPT-6, великий провал/витік, гучна заборона ШІ в країні)
9 — дуже велика новина від лідерів ринку (нова флагманська модель OpenAI/Google/Anthropic/Meta, угода на мільярди)
7–8 — помітна новина, цікава багатьом
5–6 — нормальна новина для стрічки
1–4 — дрібниця, вузька тема, нецікаво
0 — не про ШІ (див. тему вище); реклама, партнерський/спонсорський матеріал чи промо конкретного продукту;
    знижки, вакансії; або та сама подія, що вже була

Будь суворим: 9–10 ставиться рідко, максимум кілька разів на тиждень.

Вже опубліковано (такі самі події = 0): {recent}

Новини:
{items}

Відповідай ТІЛЬКИ JSON-масивом без пояснень, у форматі: [{{"i": 0, "score": 7}}, {{"i": 1, "score": 2}}]
"""

PROMPT = """Ти — редактор українського Telegram-каналу новин про штучний інтелект і технології.

Перепиши новину нижче українською мовою своїми словами.

Правила:
- Перший рядок — короткий цікавий заголовок (до 70 символів), можна 1 емодзі на початку.
- Далі порожній рядок і 2–3 КОРОТКІ абзаци (по 1–2 речення): що сталося і чому це важливо.
- Загалом до 500 символів. Простою мовою, без канцеляриту, без води.
- ФАКТИ: пиши тільки те, що прямо сказано в тексті новини. Не додавай нічого з власних знань
  (посади людей, дати, цифри, передісторію). Якщо щось у тексті неясно — краще пропусти, ніж здогадуйся.
- Без посилань, без Markdown і HTML — тільки звичайний текст.
- Останній рядок: ТЕГИ: 1–3 теги через кому (назви компаній, продуктів або тем латиницею
  чи українською, одним словом, без #), наприклад: ТЕГИ: OpenAI, ChatGPT

Відповідай одним словом SKIP (і нічого більше), якщо:
- новина не про штучний інтелект (зломи, гаджети, ігри, авто, крипта, загальні IT-новини без ШІ — SKIP);
- це реклама, партнерський чи спонсорський матеріал, промо конкретного продукту чи бренду,
  знижки, огляд вакансій чи дрібниця, нецікава широкій аудиторії;
- це та сама подія, що й одна з уже опублікованих: {recent}
{style}
Новина:
Заголовок: {title}
Текст: {summary}
"""

# Однозначні ознаки реклами: такі новини відкидаються ще до ШІ (решту відсіює сам ШІ)
AD_MARKERS = [
    "партнерський матеріал", "партнерська стаття", "на правах реклами", "спецпроєкт", "спецпроект",
    "промокод", "sponsored", "partner content", "advertorial", "black friday", "cyber monday", "% off",
    "#реклама", "#промо", "#партнерство", "#ad ", "erid",
    "партнерский материал", "на правах рекламы", "#партнерство",
]

CHANNELS_FILE = "channels.txt"  # список Telegram-каналів: джерела новин і зразки стилю
STYLE_EXAMPLES = 3              # скільки постів-зразків показувати ШІ

# ============================================================

TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHANNEL = os.getenv("TELEGRAM_CHANNEL", "")
DRY_RUN = os.getenv("DRY_RUN") == "1"  # 1 = нічого не публікувати, тільки показати

UA = "Mozilla/5.0 (compatible; NewsChannelBot/1.0)"


def log(*args):
    print(*args, flush=True)


def http(url, data=None, headers=None, timeout=30):
    """GET або POST (JSON). Повертає байти."""
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------------------- Стан ----------------------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def save_state(state):
    state["seen"] = state["seen"][-1500:]
    state["recent_titles"] = state["recent_titles"][-20:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


# ---------------------- RSS ----------------------

def strip_tags(text):
    text = re.sub(r"<(script|style).*?</\1>", " ", text or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d


def find_image(el, summary_html):
    for child in el.iter():
        name = local(child.tag)
        url = child.get("url") or ""
        if name in ("content", "thumbnail") and url and (
            child.get("medium") == "image" or "image" in (child.get("type") or "") or name == "thumbnail"
            or re.search(r"\.(jpe?g|png|webp)(\?|$)", url, re.I)
        ):
            return url
        if name == "enclosure" and "image" in (child.get("type") or ""):
            return url
    m = re.search(r'<img[^>]+src="([^"]+)"', summary_html or "")
    return m.group(1) if m else None


def parse_feed(xml_bytes):
    root = ET.fromstring(xml_bytes)
    items = []
    for el in root.iter():
        name = local(el.tag)
        if name not in ("item", "entry"):
            continue
        f = {}
        link = None
        for c in el:
            cn = local(c.tag)
            if cn == "link":
                href = c.get("href")
                if href and c.get("rel", "alternate") == "alternate":
                    link = link or href
                elif c.text and c.text.strip():
                    link = link or c.text.strip()
            elif cn in ("title", "description", "summary", "encoded", "content",
                        "pubdate", "published", "updated", "date", "guid", "id"):
                txt = "".join(c.itertext())
                if txt.strip() and cn not in f:  # media:content теж зветься "content" — пропускаємо порожні
                    f[cn] = txt
        raw_summary = f.get("encoded") or f.get("content") or f.get("description") or f.get("summary") or ""
        title = strip_tags(f.get("title", ""))
        link = link or f.get("guid", "").strip()
        if not title or not link.startswith("http"):
            continue
        items.append({
            "id": (f.get("guid") or f.get("id") or link).strip(),
            "title": title,
            "link": link,
            "summary": strip_tags(raw_summary)[:3000],
            "date": parse_date(f.get("pubdate") or f.get("published") or f.get("updated") or f.get("date")),
            "image": find_image(el, raw_summary),
        })
    return items


def load_channels():
    """channels.txt: рядки «джерело: @name» і «стиль: @name». # — коментар."""
    news, style = [], []
    try:
        with open(CHANNELS_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                m = re.match(r"(джерело|source|стиль|style)?\s*:?\s*(?:https?://t\.me/(?:s/)?|@)?([A-Za-z0-9_]{4,})", line, re.I)
                if not m or not line:
                    continue
                kind, name = (m.group(1) or "джерело").lower(), m.group(2)
                (style if kind in ("стиль", "style") else news).append(name)
    except FileNotFoundError:
        pass
    return news, style


def tg_html_to_text(h):
    h = re.sub(r"<br\s*/?>", "\n", h)
    h = re.sub(r"<[^>]+>", "", h)
    return re.sub(r"[ \t]+", " ", html.unescape(h)).strip()


def fetch_tg_channel(name):
    """Читає публічний канал через веб-версію t.me/s/<name> (без API і ключів)."""
    page = http(f"https://t.me/s/{name}").decode("utf-8", "replace")
    posts = []
    for chunk in page.split('data-post="')[1:]:
        post_id = chunk.split('"', 1)[0]
        m = re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', chunk, re.S)
        if not m:
            continue
        text = tg_html_to_text(m.group(1))
        if len(text) < 40:
            continue
        d = re.search(r'<time datetime="([^"]+)"', chunk)
        img = re.search(r"tgme_widget_message_photo_wrap[^>]*background-image:url\('([^']+)'\)", chunk)
        first = text.split("\n", 1)[0]
        posts.append({
            "id": f"tg:{post_id}",
            "title": first[:150],
            "link": f"https://t.me/{post_id}",
            "summary": text[:3000],
            "date": parse_date(d.group(1)) if d else None,
            "image": img.group(1) if img else None,
        })
    return posts


def get_style_examples(channels):
    examples = []
    for name in channels:
        try:
            posts = [p for p in fetch_tg_channel(name) if 150 <= len(p["summary"]) <= 1200]
            examples += [(name, p["summary"]) for p in posts[-2:]]  # 2 найсвіжіші з кожного
        except Exception as e:
            log(f"✗ стиль @{name}: {e}")
    examples = examples[-STYLE_EXAMPLES:]
    if not examples:
        return ""
    block = "\n\n".join(f"--- приклад з @{n} ---\n{t}" for n, t in examples)
    return ("\nСТИЛЬ. Нижче — свіжі пости з каналів, на які ми рівняємося. Переймай їхню подачу: "
            "тон, структуру, як вони починають пост, як використовують емодзі та виділення. "
            "НЕ копіюй їхній текст і факти. Пиши українською, навіть якщо приклади іншою мовою. Правила вище (довжина, ТЕГИ, факти) — головніші.\n\n" + block + "\n")


STYLE_BLOCK = ""


def fetch_all():
    global STYLE_BLOCK
    all_items = []
    news_ch, style_ch = load_channels()
    for name in news_ch:
        try:
            items = fetch_tg_channel(name)
            log(f"✓ @{name}: {len(items)} постів")
            all_items += items
        except Exception as e:
            log(f"✗ @{name}: {e}")
    if style_ch:
        STYLE_BLOCK = get_style_examples(style_ch)
        log(f"Зразки стилю: {STYLE_BLOCK.count('--- приклад')} з {len(style_ch)} каналів")
    for url in SOURCES:
        try:
            items = parse_feed(http(url))
            log(f"✓ {url}: {len(items)} новин")
            all_items += items
        except Exception as e:  # одне джерело зламалось — інші працюють
            log(f"✗ {url}: {e}")
    return all_items


# ---------------------- ШІ ----------------------

def ask_gemini(prompt, model=None):
    key = os.environ["GEMINI_API_KEY"]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model or GEMINI_MODEL}:generateContent"
    res = json.loads(http(url, {"contents": [{"parts": [{"text": prompt}]}]},
                          {"x-goog-api-key": key}, timeout=150))
    parts = res["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


def ask_claude(prompt):
    res = json.loads(http("https://api.anthropic.com/v1/messages", {
        "model": CLAUDE_MODEL,
        "max_tokens": 1000,
        "messages": [{"role": "user", "content": prompt}],
    }, {"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"}, timeout=90))
    return "".join(b.get("text", "") for b in res["content"])


def ask_ai(prompt):
    """Запит до ШІ з повторами. Gemini при перевантаженні перемикається на легшу модель."""
    if AI_PROVIDER == "claude":
        plan = [(ask_claude, None)] * 3
    else:
        models = [GEMINI_MODEL] + ([GEMINI_FALLBACK] if GEMINI_FALLBACK and GEMINI_FALLBACK != GEMINI_MODEL else [])
        plan = [(ask_gemini, models[i % len(models)]) for i in range(4)]
    last = None
    for attempt, (fn, model) in enumerate(plan):
        try:
            return (fn(prompt, model) if model else fn(prompt)).strip()
        except urllib.error.HTTPError as e:
            last = e
            log(f"  ШІ помилка {e.code} ({model or AI_PROVIDER}): {e.read()[:200]!r}")
            if e.code not in (404, 429, 500, 502, 503, 504):
                raise
        except (TimeoutError, urllib.error.URLError, OSError) as e:
            last = e
            log(f"  ШІ не відповів ({model or AI_PROVIDER}): {e}")
        if attempt < len(plan) - 1:
            time.sleep(5 if attempt == 0 else 20)
    raise last


def score_items(items, recent_titles):
    """Один запит на пачку новин → {індекс: оцінка}."""
    scores = {}
    for start in range(0, len(items), 20):
        chunk = items[start:start + 20]
        listing = "\n".join(
            f"{i}. {it['title']} — {it['summary'][:200]}" for i, it in enumerate(chunk)
        )
        raw = ask_ai(SCORE_PROMPT.format(
            items=listing, recent="; ".join(recent_titles[-15:]) or "(поки нічого)"))
        m = re.search(r"\[.*\]", raw, re.S)
        try:
            for row in json.loads(m.group(0) if m else raw):
                scores[start + int(row["i"])] = int(row["score"])
        except (ValueError, KeyError, TypeError) as e:
            log(f"  не вдалося розібрати оцінки: {e}; відповідь: {raw[:200]!r}")
            raise
    return scores


def rewrite(item, recent_titles):
    text = ask_ai(PROMPT.format(
        title=item["title"],
        summary=item["summary"] or "(тексту немає, тільки заголовок)",
        recent="; ".join(recent_titles[-15:]) or "(поки нічого)",
        style=STYLE_BLOCK,
    ))
    text = re.sub(r"[*_`]+", "", text).strip()  # прибираємо випадковий Markdown
    if not text or text.upper().startswith("SKIP"):
        return None
    return text


# ---------------------- Telegram ----------------------

def split_tags(text):
    """Відокремлює рядок «ТЕГИ: ...» від тексту і робить з нього хештеги."""
    tags, keep = [], []
    for line in text.split("\n"):
        m = re.match(r"\s*(ТЕГИ|ТЕГ|TAGS)\s*:\s*(.*)", line, re.I)
        if m:
            for t in re.split(r"[,;]", m.group(2)):
                t = re.sub(r"[^\w]", "", t.replace("#", ""), flags=re.U)
                if t and t not in tags:
                    tags.append(t)
        else:
            keep.append(line)
    text = "\n".join(keep).strip()
    text = re.sub(r"[ \t]*(?<!\w)#\w+", "", text).strip()  # випадкові хештеги посеред тексту
    return text, ["#" + t for t in tags[:3]]


def build_post(text, link, urgent=False):
    text, tags = split_tags(text)
    lines = text.split("\n", 1)
    title = html.escape(lines[0].strip())
    body = html.escape(lines[1].strip()) if len(lines) > 1 else ""
    head = "⚡️ <b>ТЕРМІНОВО</b>\n\n" if urgent else ""
    post = f"{head}<b>{title}</b>\n\n{body}"
    if tags:
        post += "\n\n" + " ".join(tags)
    footer = f"<a href=\"{html.escape(link, quote=True)}\">Джерело</a>"
    if CHANNEL_SIGNATURE:
        footer += f" · {html.escape(CHANNEL_SIGNATURE)}"
    return post + "\n\n<b>" + footer + "</b>"


def tg(method, payload):
    return json.loads(http(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", payload))


def publish(post, image):
    if DRY_RUN:
        log("----- ПОСТ (DRY_RUN) -----\n" + post + (f"\n[фото: {image}]" if image else "") + "\n--------------------------")
        return
    if image and len(post) <= 1024:  # підпис до фото максимум 1024 символи
        try:
            tg("sendPhoto", {"chat_id": TG_CHANNEL, "photo": image, "caption": post, "parse_mode": "HTML"})
            return
        except urllib.error.HTTPError as e:
            log(f"  фото не пройшло ({e.code}), шлю текстом")
    tg("sendMessage", {"chat_id": TG_CHANNEL, "text": post, "parse_mode": "HTML",
                       "link_preview_options": {"is_disabled": False}})


def post_item(it, state, urgent):
    """Переписати і опублікувати. True — якщо пост вийшов."""
    log(f"→ {'[ТЕРМІНОВО] ' if urgent else ''}{it['title']} (оцінка {it['score']})")
    text = rewrite(it, state["recent_titles"])
    if text is None:
        log("  SKIP (дубль або нецікаво)")
        return False
    publish(build_post(text, it["link"], urgent), it.get("image"))
    state["recent_titles"].append(text.split("\n", 1)[0][:100])
    log("  ✓ опубліковано")
    return True


# ---------------------- Час ----------------------

def is_ad(it):
    text = f"{it['title']} {it['summary'][:400]} {it['link']}".lower()
    return any(m in text for m in AD_MARKERS) or "/promo" in it["link"] or "/partner" in it["link"]


def kyiv_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Kyiv"))
    except Exception:
        return datetime.now(timezone(timedelta(hours=2)))


def is_quiet():
    start, end = QUIET_HOURS
    h = kyiv_now().hour
    return (h >= start or h < end) if start > end else (start <= h < end)


# ---------------------- Головне ----------------------

def main():
    if not DRY_RUN and (not TG_TOKEN or not TG_CHANNEL):
        sys.exit("Немає TELEGRAM_BOT_TOKEN або TELEGRAM_CHANNEL")

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=MAX_AGE_HOURS)
    state = load_state()
    first_run = state is None
    state = state or {}
    for k in ("seen", "recent_titles", "queue", "urgent_log"):
        state.setdefault(k, [])
    state.setdefault("last_regular", None)

    # 1. Нові новини
    items = fetch_all()
    seen = set(state["seen"]) | {q["link"] for q in state["queue"]}
    fresh, uniq = [], set()
    for it in items:
        if it["id"] in seen or it["link"] in seen or it["link"] in uniq:
            continue
        if it["date"] and it["date"] < cutoff:
            continue
        if is_ad(it):
            log(f"  реклама, пропускаю: {it['title']}")
            state["seen"] += [it["id"], it["link"]]
            continue
        uniq.add(it["link"])
        fresh.append(it)
    log(f"Нових новин: {len(fresh)}")

    # 2. Оцінка важливості
    if fresh:
        try:
            scores = score_items(fresh, state["recent_titles"])
        except Exception as e:
            log(f"Оцінка не вдалася ({e}) — спробую наступного запуску")
            scores, fresh = {}, []
        for i, it in enumerate(fresh):
            state["seen"] += [it["id"], it["link"]]
            it["score"] = scores.get(i, 0)
            if it["score"] >= MIN_SCORE:
                it["date"] = (it["date"] or now).isoformat()
                it["summary"] = it["summary"][:1500]
                state["queue"].append(it)
        log("Оцінки: " + ", ".join(f"{it['score']}" for it in fresh))

    # Чистимо чергу: старе викидаємо, лишаємо 40 найважливіших
    state["queue"] = [q for q in state["queue"] if datetime.fromisoformat(q["date"]) >= cutoff]
    state["queue"].sort(key=lambda q: (q["score"], q["date"]), reverse=True)
    state["queue"] = state["queue"][:40]
    state["urgent_log"] = [t for t in state["urgent_log"] if datetime.fromisoformat(t) > now - timedelta(days=1)]

    # 3. Термінові — одразу (крім першого запуску, щоб не постити вчорашнє як "терміново")
    if not first_run:
        for q in [q for q in state["queue"] if q["score"] >= URGENT_SCORE]:
            if len(state["urgent_log"]) >= MAX_URGENT_PER_DAY:
                log("Ліміт термінових на добу вичерпано — решта піде у звичайну чергу")
                break
            state["queue"].remove(q)
            try:
                if post_item(q, state, urgent=True):
                    state["urgent_log"].append(now.isoformat())
            except Exception as e:
                log(f"  помилка: {e}")

    # 4. Звичайний пост за розкладом
    last = state["last_regular"]
    since = (now - datetime.fromisoformat(last)).total_seconds() / 3600 if last else 999
    due = since >= POST_EVERY_HOURS - 0.2  # невеликий запас, бо GitHub запускає не секунда в секунду
    if not due:
        log(f"Звичайний пост: ще не час (минуло {since:.1f} з {POST_EVERY_HOURS} год)")
    elif is_quiet():
        log("Звичайний пост: тихі години, чекаю ранку")
    else:
        while state["queue"]:
            q = state["queue"].pop(0)  # найважливіша
            try:
                if post_item(q, state, urgent=False):
                    state["last_regular"] = now.isoformat()
                    break
            except Exception as e:
                log(f"  помилка: {e}")
                state["queue"].insert(0, q)
                break
        else:
            log("Черга порожня — нічого публікувати")

    save_state(state)
    log(f"Готово. У черзі: {len(state['queue'])}")


if __name__ == "__main__":
    main()
