import os
import sys


def _load_dotenv() -> None:
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except OSError:
        pass


_load_dotenv()


def is_android() -> bool:
    return "ANDROID_ROOT" in os.environ or "ANDROID_DATA" in os.environ


def is_termux() -> bool:
    return (
        "com.termux" in sys.prefix
        or os.path.exists("/data/data/com.termux")
        or "termux" in os.environ.get("PREFIX", "").lower()
    )


def is_railway() -> bool:
    return bool(os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_PROJECT_ID"))


def is_managed_container() -> bool:
    return (
        os.path.exists("/home/container")
        or os.path.exists("/.dockerenv")
        or os.path.exists("/run/.containerenv")
        or bool(os.environ.get("RENDER"))
        or is_railway()
    )


def runtime_env_name() -> str:
    if is_railway():
        return "Railway"
    if os.environ.get("RENDER"):
        return "Render"
    if is_managed_container():
        return "Docker"
    if is_android():
        return "Android"
    if is_termux():
        return "Termux"
    return "Local"


# Android me writable directory filesDir hoti hai
if is_android():
    BASE_DIR = os.environ.get("DEVHUBX_HOME", "/data/user/0/org.devhubx.app/files")
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DATA_DIR = os.environ.get("DEVHUBX_DATA_DIR", os.path.join(BASE_DIR, "data"))
TEMP_DIR = os.path.join(DATA_DIR, "tmp")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
COOKIES_DIR = os.path.join(DATA_DIR, "cookies")

for _d in (DATA_DIR, TEMP_DIR, CACHE_DIR, COOKIES_DIR):
    os.makedirs(_d, exist_ok=True)

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))

MAX_WORKERS = int(os.environ.get("DEVHUBX_MAX_WORKERS", "2" if (is_termux() or is_android()) else "4"))
CACHE_TTL_SECONDS = int(os.environ.get("DEVHUBX_CACHE_TTL", "7200"))
CACHE_MAX_MB = int(os.environ.get("DEVHUBX_CACHE_MAX_MB", "1500" if (is_termux() or is_android()) else "4096"))
JOB_TTL_SECONDS = int(os.environ.get("DEVHUBX_JOB_TTL", "3600"))

YT_SKIP_TLS_VERIFY = os.environ.get("DEVHUBX_SKIP_TLS", "0") == "1"


def find_youtube_cookies() -> str:
    candidates = [
        os.environ.get("YT_COOKIES_FILE", "").strip(),
        os.path.join(COOKIES_DIR, "youtube.txt"),
        os.path.join(COOKIES_DIR, "cookies.txt"),
        os.path.join(BASE_DIR, "cookies.txt"),
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
    return ""
