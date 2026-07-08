"""Снятие AI-следов из видео Veo 3 / Google Flow.

Google вшивает в вывод Flow:
  1. encoder: Google  — тег контейнера
  2. C2PA Content Credentials (jumdc2pa, "Google C2PA Media Services") —
     ГЛАВНЫЙ триггер: TikTok/Instagram читают C2PA и вешают плашку "AI-generated".
  3. SynthID — невидимый ПИКСЕЛЬНЫЙ вотермарк. В метаданных НЕ лежит, ре-энкодом
     не убирается. Снимается только трансформацией пикселей (уникализатор VRB v2).

Этот модуль убивает (1) и (2) + все следы обработки (Lavc/Lavf/x264 SEI).
SynthID он НЕ трогает — для него отдельный пайплайн.

Рецепт валидирован 18.06.2026.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger("clean_video")

# AI-provenance маркеры — ИМЕННО они вызывают плашку «AI» на TikTok/IG.
# Verify проверяет ТОЛЬКО их. Служебные строки кодека (x264/lavc/lavf/videolan)
# НЕ являются AI-маркерами и плашку не вызывают — раньше из-за них verify падал
# и откатывал на грязный оригинал С C2PA (баг 18.06). "google" НЕ включаем —
# слишком общее (ловит шрифты/кодек-строки → ложный откат); после strip
# Google C2PA-подписант уходит вместе с jumb/c2pa-боксами.
_AI_MARKERS = ("c2pa", "synthid", "deepmind", "jumb", "manifest",
               "provenance", "content cred", "trustnik")
# Полный список (для логов/справки)
_TELLS = _AI_MARKERS + ("google", "x264", "lavc", "lavf", "videolan")


def strip_ai_metadata(path: str | Path, *, crf: int = 18, verify: bool = True) -> bool:
    """Перекодирует видео in-place, удаляя C2PA-манифест и все теги/следы.

    Returns True если файл почищен (или уже чист), False при ошибке —
    в этом случае оригинал НЕ трогается (пайплайн продолжает с исходником).
    """
    src = Path(path)
    if not src.is_file():
        log.warning("strip_ai_metadata: файла нет, пропуск — %s", src)
        return False

    d = src.parent
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4", dir=d, delete=False) as t1f, \
             tempfile.NamedTemporaryFile(suffix=".mp4", dir=d, delete=False) as t2f:
            step1 = Path(t1f.name)
            final = Path(t2f.name)

        # Шаг 1: ре-энкод — убивает C2PA-манифест + x264 SEI (NAL type 6) + Lavf тег
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
             "-map", "0", "-map_metadata", "-1", "-map_chapters", "-1",
             "-c:v", "libx264", "-preset", "slow", "-crf", str(crf),
             "-pix_fmt", "yuv420p", "-x264-params", "no-info=1",
             "-bsf:v", "filter_units=remove_types=6",
             "-fflags", "+bitexact", "-flags:v", "+bitexact",
             "-movflags", "+faststart", str(step1)],
            check=True, capture_output=True, timeout=300,
        )
        # Шаг 2: ремукс — убирает stream-тег encoder (Lavc libx264) + Lavf муксера
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-fflags", "+bitexact",
             "-i", str(step1), "-map", "0", "-c", "copy", "-map_metadata", "-1",
             "-metadata:s:v:0", "encoder=", "-flags", "+bitexact",
             "-fflags", "+bitexact", "-movflags", "+faststart", str(final)],
            check=True, capture_output=True, timeout=120,
        )

        if final.stat().st_size < 1024:
            log.error("strip_ai_metadata: результат пустой, оставляю оригинал — %s", src)
            return False

        if verify and not _is_clean(final):
            log.error("strip_ai_metadata: маркеры остались после чистки, оставляю оригинал — %s", src)
            return False

        shutil.move(str(final), str(src))  # атомарная замена (та же ФС)
        log.info("strip_ai_metadata: OK, AI-следы убраны — %s", src)
        return True

    except subprocess.TimeoutExpired:
        log.error("strip_ai_metadata: ffmpeg timeout — %s", src)
        return False
    except subprocess.CalledProcessError as e:
        log.error("strip_ai_metadata: ffmpeg fail — %s", (e.stderr or b"").decode("utf-8", "ignore")[:300])
        return False
    except Exception as e:  # noqa: BLE001 — чистка не должна ронять пайплайн
        log.error("strip_ai_metadata: %s", e)
        return False
    finally:
        for p in (locals().get("step1"), locals().get("final")):
            try:
                if p and Path(p).exists():
                    Path(p).unlink()
            except Exception:
                pass


def _non_mdat_bytes(path: Path, cap: int = 32 * 1024 * 1024) -> bytes:
    """Байты всех top-level mp4-боксов КРОМЕ mdat (медиа-битстрим).

    C2PA/provenance живут в структурных боксах (uuid/jumb/moov/udta), а в mdat
    после ре-энкода случайные байты сжатого потока изредка складываются в
    4-символьные маркеры ('c2pa', 'jumb') → ложный «маркеры остались» и откат
    на грязный оригинал (баг, найден 05.07.2026, ~1% видео). mdat поэтому
    в проверку не входит. При битой структуре — ValueError (caller фолбэкнется)."""
    import struct
    out = bytearray()
    size = path.stat().st_size
    with open(path, "rb") as f:
        pos = 0
        while pos < size and len(out) < cap:
            f.seek(pos)
            hdr = f.read(16)
            if len(hdr) < 8:
                break
            box_size = struct.unpack(">I", hdr[:4])[0]
            btype = hdr[4:8]
            hdr_len = 8
            if box_size == 1:
                if len(hdr) < 16:
                    break
                box_size = struct.unpack(">Q", hdr[8:16])[0]
                hdr_len = 16
            elif box_size == 0:
                box_size = size - pos
            if box_size < hdr_len:
                raise ValueError(f"bad mp4 box at {pos}")
            if btype != b"mdat":
                f.seek(pos)
                out += f.read(min(box_size, cap - len(out)))
            pos += box_size
    return bytes(out)


def _is_clean(path: Path) -> bool:
    """True если в метаданных файла НЕТ AI-provenance маркеров (c2pa/jumb/...).
    Проверяются только структурные боксы mp4 (без mdat) — см. _non_mdat_bytes.
    Служебные кодек-строки (x264/lavc) игнорируем — они плашку не вызывают."""
    try:
        data = _non_mdat_bytes(path).lower()
    except Exception as e:  # битый/не-mp4 — фолбэк на полный скан (строже, не мягче)
        log.warning("_is_clean: mp4 parse fail (%s) — фолбэк full-scan", e)
        try:
            data = path.read_bytes().lower()
        except Exception:
            return True  # не смогли проверить — не блокируем
    found = [m for m in _AI_MARKERS if m.encode() in data]
    if found:
        log.warning("_is_clean: найдены маркеры %s — %s", found, path)
    return not found


def _probe_wh(src: Path) -> tuple[int, int]:
    """Возвращает (width, height) первого видеопотока, (0,0) при ошибке."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "json", str(src)],
            capture_output=True, timeout=30).stdout.decode("utf-8", "ignore")
        st = (json.loads(out).get("streams") or [{}])[0]
        return int(st.get("width") or 0), int(st.get("height") or 0)
    except Exception:
        return 0, 0


def strip_visible_watermark(path: str | Path, *, crf: int = 18) -> bool:
    """Снимает ВИДИМУЮ угловую плашку Veo (искра + «Veo», правый нижний угол)
    через ffmpeg delogo. uniqueize её НЕ убирает (crop 2%/край не достаёт до
    инсетнутой плашки — проверено 30.06). Бокс задаём в ДОЛЯХ разрешения, чтобы
    работало и на 720p, и на 1080p. In-place. Fail-safe: при ошибке оригинал не трогаем.

    Позиция измерена на выходе Flow/Veo: плашка ~x 0.80..1.0·W, y 0.925..1.0·H.
    """
    src = Path(path)
    if not src.is_file():
        log.warning("strip_visible_watermark: файла нет, пропуск — %s", src)
        return False
    W, H = _probe_wh(src)
    if not (W and H):
        log.warning("strip_visible_watermark: не определил размер, пропуск — %s", src)
        return False
    # delogo требует бокс ПОЛНОСТЬЮ внутри кадра (минимум 1px от края).
    x = int(W * 0.795)
    y = int(H * 0.925)
    w = max(8, W - x - 2)
    h = max(8, H - y - 2)

    d = src.parent
    final = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4", dir=d, delete=False) as tf:
            final = Path(tf.name)
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
             "-vf", f"delogo=x={x}:y={y}:w={w}:h={h}",
             "-c:v", "libx264", "-preset", "slow", "-crf", str(crf), "-pix_fmt", "yuv420p",
             "-c:a", "copy", "-movflags", "+faststart", str(final)],
            check=True, capture_output=True, timeout=180)
        if final.stat().st_size < 1024:
            log.error("strip_visible_watermark: пустой результат, оставляю оригинал — %s", src)
            return False
        shutil.move(str(final), str(src))
        log.info("strip_visible_watermark: плашка Veo снята (delogo %d,%d %dx%d) — %s",
                 x, y, w, h, src)
        return True
    except subprocess.TimeoutExpired:
        log.error("strip_visible_watermark: ffmpeg timeout — %s", src); return False
    except subprocess.CalledProcessError as e:
        log.error("strip_visible_watermark: ffmpeg fail — %s",
                  (e.stderr or b"").decode("utf-8", "ignore")[:300]); return False
    except Exception as e:  # noqa: BLE001
        log.error("strip_visible_watermark: %s", e); return False
    finally:
        try:
            if final and Path(final).exists():
                Path(final).unlink()
        except Exception:
            pass


def uniqueize(path: str | Path, *, crf: int = 20, strength: str = "med") -> bool:
    """Контентная уникализация для подавления SynthID (пиксельный/звуковой вотермарк
    Veo3, который strip_ai_metadata НЕ снимает). Трансформирует ПИКСЕЛИ и звук:
    кроп+зум (сдвиг сетки), микро цвет/контраст/гамма/hue, лёгкое зерно, ре-скейл
    lanczos, смена fps, ре-сэмпл+volume звука. Ломает несущую вотермарка, сохраняя
    вид «реального телефонного» UGC. In-place. Fail-safe: при ошибке оригинал не трогаем.

    strength: 'soft' | 'med' | 'hard' — сила трансформов (баланс уник vs качество).
    """
    src = Path(path)
    if not src.is_file():
        log.warning("uniqueize: файла нет, пропуск — %s", src)
        return False
    W, H = _probe_wh(src)
    if not (W and H):
        log.warning("uniqueize: не определил размер, пропуск — %s", src)
        return False

    # noise лёгкий (главное против SynthID — crop+scale+color+fps; шум вторичен и
    # раздувает размер, т.к. не сжимается → держим низким + кап битрейта ниже).
    P = {"soft": dict(z=0.975, noise=2, con=1.02, sat=1.02, gam=0.99, hue=1.5, vol=0.985, fps=30),
         "med":  dict(z=0.96,  noise=4, con=1.03, sat=1.04, gam=0.985, hue=2.5, vol=0.97, fps=30),
         "hard": dict(z=0.94,  noise=6, con=1.045, sat=1.06, gam=0.975, hue=3.5, vol=0.955, fps=29)}.get(strength, None)
    if P is None:
        P = {"z": 0.96, "noise": 4, "con": 1.03, "sat": 1.04, "gam": 0.985, "hue": 2.5, "vol": 0.97, "fps": 30}

    vf = (f"crop=iw*{P['z']}:ih*{P['z']},scale={W}:{H}:flags=lanczos,"
          f"eq=contrast={P['con']}:brightness=0.008:saturation={P['sat']}:gamma={P['gam']},"
          f"hue=h={P['hue']},noise=alls={P['noise']}:allf=t")
    af = f"aresample=44100:resampler=soxr,volume={P['vol']}"
    # кап битрейта по высоте: ~720p→5M, 1080p→8M (TikTok-дружелюбный размер)
    maxrate = 8 if H >= 1000 else 5

    d = src.parent
    final = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4", dir=d, delete=False) as tf:
            final = Path(tf.name)
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
             "-vf", vf, "-af", af, "-r", str(P["fps"]),
             "-c:v", "libx264", "-preset", "slow", "-crf", str(crf), "-pix_fmt", "yuv420p",
             "-maxrate", f"{maxrate}M", "-bufsize", f"{maxrate*2}M",
             "-x264-params", "no-info=1", "-bsf:v", "filter_units=remove_types=6",
             "-c:a", "aac", "-b:a", "128k",
             "-map_metadata", "-1", "-map_chapters", "-1",
             "-metadata:s:v:0", "encoder=", "-movflags", "+faststart", str(final)],
            check=True, capture_output=True, timeout=300)
        if final.stat().st_size < 1024:
            log.error("uniqueize: результат пустой, оставляю оригинал — %s", src)
            return False
        shutil.move(str(final), str(src))
        log.info("uniqueize: OK (strength=%s, %dx%d) — %s", strength, W, H, src)
        return True
    except subprocess.TimeoutExpired:
        log.error("uniqueize: ffmpeg timeout — %s", src); return False
    except subprocess.CalledProcessError as e:
        log.error("uniqueize: ffmpeg fail — %s", (e.stderr or b"").decode("utf-8", "ignore")[:300]); return False
    except Exception as e:  # noqa: BLE001
        log.error("uniqueize: %s", e); return False
    finally:
        try:
            if final and Path(final).exists():
                Path(final).unlink()
        except Exception:
            pass
