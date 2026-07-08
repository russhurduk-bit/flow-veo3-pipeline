"""Central configuration. Everything is read from the environment; sane fallbacks
are provided for local development. No secrets are stored in this file — set them
in a local `.env` (see `.env.example`)."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "db" / "queue.db"
SCHEMA_PATH = ROOT / "db" / "schema.sql"
GENERATED = ROOT / "generated"
LOGS = ROOT / "logs"

# Reference assets (character reference frames, master image-to-image template).
# Override with env vars; defaults live inside the repo tree.
REFS_DIR = Path(os.getenv("REFS_DIR", str(ROOT / "refs")))
MASTER_IMAGE_PROMPT = Path(os.getenv("MASTER_IMAGE_PROMPT", str(REFS_DIR / "master_prompt_i2i.txt")))
VEO3_REF = Path(os.getenv("VEO3_REF", str(REFS_DIR / "veo3_prompt_example.txt")))


# Optionally load env from a shared file, then the local .env (local wins nothing
# already set — setdefault semantics).
def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for ln in path.read_text().splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#") or "=" not in ln:
            continue
        k, v = ln.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_shared_env = os.getenv("SHARED_ENV_PATH")
if _shared_env:
    _load_env(Path(_shared_env))
_load_env(ROOT / ".env")

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")           # for gpt-image-* image generation
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")   # for the classifier
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")           # for voice-over + classifier
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-pro")

# --- Overvoice (ElevenLabs, replaces the tool's native audio with a marketing VO) ---
# NOTE: the key name is intentionally NOT ELEVENLABS_API_KEY, so a shared/free key
# from another env file cannot silently override the dedicated key used here.
OVERVOICE_ENABLED = os.getenv("VEO3_OVERVOICE", "0") == "1"
OVERVOICE_ELEVEN_KEY = os.getenv("VEO3_OVERVOICE_ELEVEN_KEY")


# --- Key pools for classifier rotation ---
# Collect every key present in the environment whose var name matches a prefix and
# whose value matches the provider's key prefix. The classifier iterates the pool
# and skips dead keys (429/403/400) on the fly. Populate these via env vars only.
_DEAD_KEYS: set[str] = set()

def _key_pool(name_prefixes: tuple[str, ...], val_prefix: str, extras: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for name, val in os.environ.items():
        if val and val.startswith(val_prefix) and any(name.startswith(p) for p in name_prefixes):
            if val not in seen and val not in _DEAD_KEYS:
                seen.add(val); out.append(val)
    for k in extras:
        if k and k not in seen and k not in _DEAD_KEYS:
            seen.add(k); out.append(k)
    return out

# Extra keys can be supplied as a comma-separated list in an env var.
_GROQ_EXTRA = [k.strip() for k in os.getenv("GROQ_API_KEYS", "").split(",") if k.strip()]
_GEMINI_EXTRA = [k.strip() for k in os.getenv("GEMINI_API_KEYS", "").split(",") if k.strip()]

GROQ_KEYS = _key_pool(("GROQ_API_KEY",), "gsk_", extras=_GROQ_EXTRA)
GEMINI_KEYS = _key_pool(("GEMINI_API_KEY", "GOOGLE_API_KEY"), "AIza", extras=_GEMINI_EXTRA)

TG_BOT_TOKEN = os.getenv("BOT_TOKEN")
TG_BOT_USERNAME = os.getenv("BOT_USERNAME", "")
FILTERS_SHEET_ID = os.getenv("FILTERS_SHEET_ID")

# Drive
DRIVE_TOKEN = Path(os.getenv("DRIVE_TOKEN_PATH", str(ROOT / "drive_token.json")))
DRIVE_ROOT_ID = os.getenv("DRIVE_ROOT_ID", "")
DRIVE_VIDEOS_ID = os.getenv("DRIVE_VIDEOS_ID", "")
DRIVE_PHOTOS_ID = os.getenv("DRIVE_PHOTOS_ID", "")
DRIVE_CARDS_ID = os.getenv("DRIVE_CARDS_ID", "")

# Flow (the browser-based generative video tool being automated)
FLOW_PROFILE = os.getenv("FLOW_PROFILE", str(ROOT / "profiles" / "flow_main"))
FLOW_PROJECT_URL = os.getenv("FLOW_PROJECT_URL", "")

# Proxy: SOCKS5 (e.g. a local Tor client on :9051). Wired into the browser via
# --proxy-server in the launcher; referenced here for documentation only.
FLOW_PROXY_SOCKS5 = os.getenv("FLOW_PROXY_SOCKS5", "socks5://127.0.0.1:9051")

# Active Chrome profile directory (fresh profile + proxy exit => no accumulated
# suspicious history).
FLOW_USER_DATA_DIR = os.getenv("FLOW_USER_DATA_DIR", str(ROOT / "profiles" / "chrome_main"))

# === Video gen settings ===
# Model tier: the lightest tier that still honors the first-frame image asset.
# Lighter tiers silently ignore image-to-video (dHash mismatch, text-only output).
FLOW_VIDEO_MODEL = os.getenv("FLOW_VIDEO_MODEL", "Fast")
# Clip duration: 4s/6s/8s. 8s fits a full voice-over line.
FLOW_VIDEO_DURATION = os.getenv("FLOW_VIDEO_DURATION", "8s")
# Download quality: 1080p upscale (async upscale, ~2-5 min wait).
FLOW_VIDEO_QUALITY = os.getenv("FLOW_VIDEO_QUALITY", "1080p")

# === Image gen settings ===
# Image gen runs in the same browser session via the tool's built-in image model —
# one account, one pipeline, fewer moving parts.
FLOW_IMAGE_MODEL = os.getenv("FLOW_IMAGE_MODEL", "Nano Banana Pro")
# Fallback model when the primary hits its daily per-account limit; "" disables it.
FLOW_IMAGE_MODEL_FALLBACK = os.getenv("FLOW_IMAGE_MODEL_FALLBACK", "Nano Banana 2")
FLOW_IMAGE_ASPECT = os.getenv("FLOW_IMAGE_ASPECT", "9:16")
FLOW_IMAGE_COUNT = int(os.getenv("FLOW_IMAGE_COUNT", "1"))

# Pipeline
KALODATA_TOP_N = 20

# Analytics-source login (cookies persist in the profile; occasional re-login on expire).
KALODATA_LOGIN_MODE = os.getenv("KALODATA_LOGIN_MODE", "phone")  # phone|email
KALODATA_PHONE = os.getenv("KALODATA_PHONE", "")
KALODATA_PASSWORD = os.getenv("KALODATA_PASSWORD", "")
KALODATA_COUNTRY = os.getenv("KALODATA_COUNTRY", "")
IMAGE_MODEL = "gpt-image-2"
IMAGE_QUALITY = "high"
IMAGE_SIZE = "1024x1536"

# Classifier
CLASSIFIER_MODEL_PRIMARY = "openrouter:meta-llama/llama-4-scout-17b-16e-instruct"
CLASSIFIER_MODEL_FALLBACK = "claude-haiku-4-5-20251001"

# Flow rate limit. With cookie-injection the anti-fraud path is not triggered, so
# pacing is minimal (just enough to avoid a robotic burst).
FLOW_BETWEEN_VIDEOS_SEC = (
    int(os.getenv("FLOW_BETWEEN_VIDEOS_MIN_SEC", "20")),
    int(os.getenv("FLOW_BETWEEN_VIDEOS_MAX_SEC", "60")),
)
FLOW_DAILY_CAP = int(os.getenv("FLOW_DAILY_CAP", "50"))
FLOW_HOURLY_CAP = int(os.getenv("FLOW_HOURLY_CAP", "15"))
FLOW_FLAG_COOLDOWN_SEC = 1800  # 30 min cooldown if flagged
# video_gen attempts per job (transient generation errors and timeouts usually pass
# on retry). Reuses the start_frame (image_gen is not re-run), and failed generations
# are not billed, so extra attempts are cheap for fast-fail tile errors.
VIDEO_GEN_ATTEMPTS = int(os.getenv("VEO3_VIDEO_GEN_ATTEMPTS", "3"))

# Flow account credentials (for re-login before video_gen — resets the risk score).
FLOW_ACCOUNT_EMAIL = os.getenv("FLOW_ACCOUNT_EMAIL", "")
FLOW_ACCOUNT_PASSWORD = os.getenv("FLOW_ACCOUNT_PASSWORD", "")
FLOW_ACCOUNT_DISPLAY = os.getenv("FLOW_ACCOUNT_DISPLAY", "")
# Sticky-session approach: do NOT rotate the session on a TTL. Re-login only if the
# previous video_gen failed with "unusual activity" or the session expired.
FLOW_RELOGIN_TTL_SEC = int(os.getenv("FLOW_RELOGIN_TTL_SEC", "315360000"))  # ~10 years => auto-relogin effectively disabled unless overridden

# Account rotation: priority list. When the current account hits credits <=
# FLOW_CREDIT_LOW, the pipeline switches to the next by priority. Accounts without a
# password require a one-time manual logon (via VNC); cookies then persist in the profile.
# Populate this from env / a secrets manager in production — left empty on purpose.
FLOW_ACCOUNTS: list[dict] = []
FLOW_CREDIT_LOW = int(os.getenv("FLOW_CREDIT_LOW", "10"))  # swap threshold (1 video = 10 credits)
