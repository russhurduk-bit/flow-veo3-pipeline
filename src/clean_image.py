"""Снятие AI-следов (Google C2PA) из фото Nano Banana Pro / Imagen ПЕРЕД выдачей.

Google вшивает в картинку C2PA Content Credentials (JUMBF-боксы):
  "Created by Google Generative AI", "Applied imperceptible SynthID watermark",
  DigitalSourceType=trainedAlgorithmicMedia — TikTok/IG читают и вешают плашку «AI».
exiftool -all= их НЕ убирает (C2PA в JUMBF). Убирает re-save через ImageMagick -strip
(дропает все ancillary-чанки). SynthID (ПИКСЕЛЬНЫЙ вотермарк) этим НЕ снимается —
для него нужен отдельный пиксельный уникализатор.
Валидировано 19.06.2026: 46 c2pa-маркеров → 0.
"""
from __future__ import annotations
import logging, subprocess
from pathlib import Path

log = logging.getLogger("clean_image")
_AI_MARKERS = (b"c2pa", b"synthid", b"jumbf", b"deepmind", b"generative ai",
               b"trainedAlgorithmicMedia", b"content cred", b"provenance")

def _has_markers(p: Path) -> int:
    raw = p.read_bytes().lower()
    return sum(raw.count(m) for m in _AI_MARKERS)

def strip_ai_metadata(path: str | Path, *, verify: bool = True) -> bool:
    """In-place strip C2PA/EXIF/XMP из png/jpg. True если чисто, False при ошибке
    (оригинал НЕ трогается). SynthID-пиксели НЕ снимает."""
    src = Path(path)
    if not src.is_file():
        log.warning("clean_image: нет файла %s", src); return False
    before = _has_markers(src)
    tmp = src.with_suffix(".clean" + src.suffix)
    try:
        subprocess.run(["convert", str(src), "-strip", str(tmp)],
                       check=True, capture_output=True, timeout=60)
        if verify and _has_markers(tmp) > 0:
            log.warning("clean_image: маркеры остались (%d) — оставляю оригинал", _has_markers(tmp))
            tmp.unlink(missing_ok=True); return False
        tmp.replace(src)
        log.info("clean_image: %s очищен (markers %d→0)", src.name, before)
        return True
    except Exception as e:
        log.warning("clean_image: fail %s — оригинал не тронут", str(e)[:120])
        Path(tmp).unlink(missing_ok=True); return False

if __name__ == "__main__":
    import sys
    ok = strip_ai_metadata(sys.argv[1])
    print("OK clean" if ok else "FAILED/dirty")
