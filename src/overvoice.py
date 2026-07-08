"""Овервойс Bot1: заменяет родной голос Veo на внешний TTS (ElevenLabs) в стиле
вирусных TikTok Shop affiliate (@btreact9 reference).

Зачем:
  - клиент 28.06 попросил НЕ родной голос Veo (британский premium BOF), а энергичный
    американский FOMO-овервойс как у TikTok-аффилиатов.
  - Голос РОТИРУЕТСЯ случайно из пула одобренных клиентом (30.06) → каждое видео
    звучит по-разному (уникализация против дублей-детекта площадок).
  - Текст FOMO генерится ПОД ПРОДУКТ (Groq Llama, template-fallback) → не
    фиксированный, на каждое видео свой.

Поток: build_script(cls) → pick_voice() → synthesize() → mux (замена аудиодорожки).
Вызывается из orchestrator._clean_ai_traces ПЕРВЫМ шагом (до strip/uniqueize),
чтобы наложенный звук тоже прошёл аудио-уникализацию.

Fail-safe: при любой ошибке возвращает False и НЕ трогает видео — пайплайн
доставит ролик с родным голосом Veo (лучше, чем уронить доставку).
"""
from __future__ import annotations

import json
import logging
import os
import random
import subprocess
import tempfile
from pathlib import Path

import requests

from . import config

log = logging.getLogger("overvoice")

# ── Пул голосов (одобрены клиентом 30.06, все добавлены в аккаунт Starter) ──────
# Молодые энергичные американки под TikTok Shop. owner — для idempotent re-add,
# если голос вдруг удалён из аккаунта (voice_limit/cleanup).
VOICE_POOL = [
    {"name": "Brittney",     "id": "kPzsL2i3teMYv0FxEYQ6", "owner": "e70117aeedd1f2d59cffcc96e42961819238d6ce7ec83e34fad935c7db9e95ec"},
    {"name": "Hope",         "id": "tnSpp4vdxKPjI9w0GnoV", "owner": "7d272ea0221fbc9ce382a3eaf4d7f907179558360d93b351ec7d344d30023cf9"},
    {"name": "Cassidy",      "id": "56AoDkrOh6qfVPDXZ7Pt", "owner": "64cbc624eb5aab4e95a968e1f41d75402277cca6e549036ed17e56ea33bbbc9e"},
    {"name": "CherryTwinkle","id": "XJ2fW4ybq7HouelYYGcL", "owner": "9678631cb37e3563db1009a63ef157907498ecd3622f3449de0cac253c6faaaf"},
    {"name": "Nichalia",     "id": "XfNU2rGpBa01ckF309OY", "owner": "2f06b94223212b276650562b935af0b0c3d45abc717f3fd23fa458016cf4130b"},
    {"name": "Allison",      "id": "xctasy8XvGp2cVO9HL9k", "owner": "938efb29fb9ae8e6b4ac49cebc66e30d58eda3e02ac1910d4f1c03e0a30132c5"},
    {"name": "Ember",        "id": "WtA85syCrJwasGeHGH2p", "owner": "676836da794e5521fa0d8bea0f0eb62593e5a418cfc28e5cfbf56763ec40921c"},
    {"name": "Tessa",        "id": "BAdH0bMfq6VleQGLXj38", "owner": "f5d064610960cfe34d35e3cf0054608123d81f4ecdc27a07c12e236e66a1b0ea"},
    {"name": "Eve",          "id": "BZgkqPqms7Kj9ulSkVzn", "owner": "cab0f4a4d83ff44919f93c5d01052405fa3c50c414d1ecab061b67b0bd8d536a"},
    {"name": "Aerisita",     "id": "vGQNBgLaiM3EdZtxIiuY", "owner": "948c73cac3f86eb1c498e46ddaa022cf5e8db7f241909b509c34ace490635d76"},
]

# TTS settings — макс экспрессия/живость (подобрано на сэмплах 30.06, одобрено).
TTS_MODEL = "eleven_multilingual_v2"
TTS_SETTINGS = {"stability": 0.25, "similarity_boost": 0.80, "style": 0.85, "use_speaker_boost": True}

ELEVEN_BASE = "https://api.elevenlabs.io/v1"
MAX_VO_SEC = 8.0  # клип ровно 8с — VO длиннее поджимаем по темпу

# ── FOMO script generation ───────────────────────────────────────────────
FOMO_SYSTEM = (
    "You write ONE short voiceover line for an 8-second vertical TikTok Shop affiliate "
    "video. Style: a hyped young American girl who found an amazing deal — upbeat, excited, "
    "FOMO/urgency, like viral TikTok Shop creators.\n"
    "RULES:\n"
    "- ONE flowing line, 15-20 words MAX (must fit 8 seconds at a brisk, upbeat pace — "
    "NOT rushed, NOT dragging). Keep it punchy so it never sounds sped-up.\n"
    "- Hook + why it's great + urgency/CTA (add to cart / grab it / before it's gone).\n"
    "- Reference the product naturally by what it is, NOT the brand name.\n"
    "- Energetic, conversational, NO marketing cliches (no 'discover', 'elevate', 'experience').\n"
    "- No prices/percentages/numbers. No medical claims.\n"
    "- Output ONLY the line, nothing else."
)

# Template fallback (если LLM недоступен) — рандомные блоки → текст всегда разный.
_HOOKS = [
    "Okay you need to see this {what}",
    "Wait, this {what} is going viral for a reason",
    "I'm obsessed with this {what}",
    "Stop scrolling, this {what} is unreal",
    "No because this {what} is actually so good",
    "Everyone is talking about this {what}",
]
_MIDS = [
    "it {benefit} and looks way more expensive than it is",
    "it {benefit} and I use it literally every day",
    "it just {benefit}, no gimmicks",
    "it {benefit} and feels so premium",
    "honestly it {benefit} better than stuff costing way more",
]
_CTAS = [
    "run and grab it before it sells out",
    "add it to your cart right now",
    "go get yours before this deal is gone",
    "tap the cart, you won't regret it",
    "trust me, get it before it's gone",
]
_BENEFITS_DEFAULT = ["just works", "feels amazing", "does the job", "looks gorgeous", "is so worth it"]


def _what(cls: dict) -> str:
    """Краткое имя продукта без бренда для скрипта."""
    ps = (cls.get("product_short") or "").strip()
    brand = (cls.get("brand_exact") or "").strip()
    if ps and brand:
        ps = ps.replace(brand, "").strip()
    return ps or (cls.get("subcategory") or cls.get("category") or "product").replace("-", " ")


def _template_script(cls: dict) -> str:
    what = _what(cls)
    benefits = cls.get("sensory_benefits") or _BENEFITS_DEFAULT
    benefit = random.choice(benefits) if benefits else random.choice(_BENEFITS_DEFAULT)
    line = (f"{random.choice(_HOOKS)}, {random.choice(_MIDS)}, {random.choice(_CTAS)}."
            .format(what=what, benefit=benefit))
    return line[0].upper() + line[1:]


def _groq_script(cls: dict) -> str | None:
    """FOMO-скрипт через Groq Llama 4 (free). Перебирает пул ключей."""
    keys = getattr(config, "GROQ_KEYS", None) or ([config.GROQ_API_KEY] if config.GROQ_API_KEY else [])
    if not keys:
        return None
    what = _what(cls)
    benefits = ", ".join(cls.get("sensory_benefits") or [])
    # Ротация зачина — иначе Llama всегда лепит "OMG you guys". Разный hook = уникальнее.
    opener = random.choice([
        "Start with 'Okay' and a surprised tone",
        "Start with 'Wait' like you just noticed something",
        "Start with 'No because' (gen-z style)",
        "Start with 'Stop scrolling'",
        "Start by saying you're obsessed",
        "Start with 'Listen' or 'Real talk'",
        "Start with 'Guys' and pure excitement",
        "Start by saying you've been looking for this forever",
    ])
    user = (f"Product: {what}. Category: {cls.get('category','')}. "
            f"Key benefits: {benefits or 'great quality, useful'}. "
            f"{opener}. Vary the wording, do not start with 'OMG'. "
            f"Write the voiceover line.")
    body = {
        "model": "meta-llama/llama-4-scout-17b-16e-instruct",
        "messages": [{"role": "system", "content": FOMO_SYSTEM},
                     {"role": "user", "content": user}],
        "temperature": 1.0, "max_tokens": 120,
    }
    for k in keys:
        try:
            r = requests.post("https://api.groq.com/openai/v1/chat/completions",
                              headers={"Authorization": f"Bearer {k}"}, json=body, timeout=30)
            if r.status_code != 200:
                continue
            txt = r.json()["choices"][0]["message"]["content"].strip().strip('"').strip()
            txt = txt.split("\n")[0].strip().strip('"')
            if 5 <= len(txt.split()) <= 28:
                return txt
        except Exception as e:  # noqa: BLE001
            log.debug("groq script key failed: %s", str(e)[:80])
    return None


_DANGLING = {"it's", "its", "the", "a", "an", "to", "and", "so", "with", "plus",
             "this", "that", "your", "you", "before", "in", "of", "for", "is", "are"}


def _cap_words(text: str, n: int = 22) -> str:
    """Хард-кап длины: ≤n слов, чтобы VO влезал в 8с при БОДРОМ, чуть быстром темпе,
    а не тараторил. Реальный ElevenLabs (multilingual_v2, style 0.85) ~2.7 слов/сек →
    22 слова ≈ 8.1с → atempo ~1.06 (бодро, завлекающе, без частения).
    Режем ТОЛЬКО по границе фразы — иначе получаем обрывок 'before it's!'."""
    words = text.split()
    if len(words) <= n:
        return text
    head = words[:n]
    # 1) последняя завершённая фраза (.?!) в пределах бюджета
    for i in range(len(head) - 1, max(len(head) - 12, -1), -1):
        if head[i].rstrip('"\'')[-1:] in ".!?":
            return " ".join(head[:i + 1])
    # 2) иначе — по последней запятой → закрываем точкой
    for i in range(len(head) - 1, max(len(head) - 12, -1), -1):
        if head[i].endswith(","):
            return " ".join(head[:i + 1]).rstrip(",") + "!"
    # 3) иначе — срезаем висящие служебные слова и закрываем восклицанием
    while head and head[-1].lower().strip(",.!?") in _DANGLING:
        head.pop()
    cut = " ".join(head).rstrip(",;:- ")
    return (cut + "!") if cut and cut[-1] not in ".!?" else cut


def build_script(cls: dict) -> str:
    """FOMO-овервойс скрипт под продукт. Groq → template fallback. Всегда разный."""
    return _cap_words(_groq_script(cls) or _template_script(cls))


# ── Voice rotation ────────────────────────────────────────────────────────
def pick_voice() -> dict:
    """Случайный голос из пула (ротация → уникальность каждого видео)."""
    return random.choice(VOICE_POOL)


# ── ElevenLabs TTS ────────────────────────────────────────────────────────
def _key() -> str | None:
    return getattr(config, "OVERVOICE_ELEVEN_KEY", None)


def _readd_voice(v: dict, key: str) -> None:
    """Idempotent re-add голоса из библиотеки (если удалён из аккаунта)."""
    try:
        requests.post(f"{ELEVEN_BASE}/voices/add/{v['owner']}/{v['id']}",
                      headers={"xi-api-key": key}, json={"new_name": f"{v['name']} ov"}, timeout=30)
    except Exception as e:  # noqa: BLE001
        log.debug("re-add voice %s failed: %s", v["name"], str(e)[:80])


def synthesize(text: str, voice: dict, out_mp3: Path) -> bool:
    key = _key()
    if not key:
        log.warning("overvoice: нет VEO3_OVERVOICE_ELEVEN_KEY — пропуск")
        return False
    url = f"{ELEVEN_BASE}/text-to-speech/{voice['id']}?output_format=mp3_44100_128"
    body = {"text": text, "model_id": TTS_MODEL, "voice_settings": TTS_SETTINGS}
    for attempt in range(2):
        try:
            r = requests.post(url, headers={"xi-api-key": key, "Content-Type": "application/json"},
                              json=body, timeout=90)
            if r.status_code == 200 and r.content[:2] in (b"ID", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
                out_mp3.write_bytes(r.content)
                return out_mp3.stat().st_size > 1024
            # voice not in account → re-add and retry once
            if attempt == 0 and r.status_code in (400, 404):
                log.info("overvoice: voice %s not ready (%d) — re-add", voice["name"], r.status_code)
                _readd_voice(voice, key)
                continue
            log.warning("overvoice TTS HTTP %d: %s", r.status_code, r.text[:200])
            return False
        except Exception as e:  # noqa: BLE001
            log.warning("overvoice TTS error: %s", str(e)[:150])
            return False
    return False


# ── ffmpeg helpers ────────────────────────────────────────────────────────
def _dur(p: Path) -> float:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "default=nw=1:nk=1", str(p)],
                             capture_output=True, timeout=30).stdout.decode("utf-8", "ignore").strip()
        return float(out)
    except Exception:
        return 0.0


def _mux(video: Path, vo: Path) -> bool:
    """Заменяет аудиодорожку video на vo (родной голос Veo отбрасывается).
    Видео остаётся полной длины, VO допадается тишиной; если VO длиннее клипа —
    поджимаем темп (atempo) чтобы уместить целиком. In-place, fail-safe."""
    vid_d = _dur(video) or MAX_VO_SEC
    vo_d = _dur(vo)
    if vo_d <= 1.0:
        af = "apad"
    else:
        # Бодро, чуть быстро, завлекающе — но НЕ тараторит и НЕ тянет.
        # Если VO длиннее клипа — поджимаем, иначе лёгкий бодрый поджим 1.06.
        # Жёсткий диапазон [1.05, 1.12]: <1.05 = тянет, >1.12 = частит/«чипмунк».
        tempo = (vo_d / vid_d) if vo_d > vid_d + 0.05 else 1.06
        tempo = min(max(tempo, 1.05), 1.12)
        af = f"atempo={tempo:.3f},apad"
    d = video.parent
    final = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4", dir=d, delete=False) as tf:
            final = Path(tf.name)
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-i", str(vo),
             "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
             "-af", af, "-t", f"{vid_d:.3f}", "-movflags", "+faststart", str(final)],
            check=True, capture_output=True, timeout=120)
        if final.stat().st_size < 1024:
            return False
        import shutil
        shutil.move(str(final), str(video))
        return True
    except subprocess.CalledProcessError as e:
        log.warning("overvoice mux fail: %s", (e.stderr or b"").decode("utf-8", "ignore")[:200])
        return False
    except Exception as e:  # noqa: BLE001
        log.warning("overvoice mux error: %s", str(e)[:150])
        return False
    finally:
        try:
            if final and Path(final).exists():
                Path(final).unlink()
        except Exception:
            pass


# ── Public entrypoint ─────────────────────────────────────────────────────
def apply(video: Path, cls: dict, slug_dir: Path | None = None) -> bool:
    """Накладывает FOMO-овервойс на video (in-place), заменяя родной голос Veo.
    Возвращает True если наложено. Fail-safe: при ошибке видео не меняется."""
    if not getattr(config, "OVERVOICE_ENABLED", False):
        return False
    if not video.is_file():
        return False
    try:
        text = build_script(cls)
        voice = pick_voice()
        log.info("overvoice: voice=%s text=%r", voice["name"], text[:120])
        vo_mp3 = (slug_dir or video.parent) / "overvoice.mp3"
        vo_mp3.parent.mkdir(parents=True, exist_ok=True)
        if not synthesize(text, voice, vo_mp3):
            return False
        if slug_dir:
            try:
                (slug_dir / "overvoice.txt").write_text(
                    json.dumps({"voice": voice["name"], "text": text}, ensure_ascii=False, indent=2))
            except Exception:
                pass
        ok = _mux(video, vo_mp3)
        if ok:
            log.info("overvoice: OK (voice=%s) — %s", voice["name"], video)
        return ok
    except Exception as e:  # noqa: BLE001
        log.warning("overvoice apply failed (%s) — отдаём с родным голосом", str(e)[:200])
        return False
