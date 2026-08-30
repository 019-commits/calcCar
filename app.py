import asyncio
import json
import os
import re
import tempfile
import threading
import time
from urllib.parse import urljoin
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytesseract
import requests
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from bs4 import BeautifulSoup
from PIL import Image, ImageEnhance, ImageOps

# ------------------------------------------------------------
# Configuration
# ------------------------------------------------------------
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHANNEL_USERNAME = os.getenv("TELEGRAM_CHANNEL", "@LoyaltySwift").strip()
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", os.getenv("RENDER_EXTERNAL_URL", "")).rstrip("/")
DATA_DIR = Path(os.getenv("DATA_DIR", "./data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / "rates.json"
COURSE_DIR = DATA_DIR / "course_images"
COURSE_INDEX_FILE = DATA_DIR / "course_images.json"
COURSE_DIR.mkdir(parents=True, exist_ok=True)
PUBLIC_CHANNEL_URL = os.getenv("PUBLIC_CHANNEL_URL", f"https://t.me/s/{CHANNEL_USERNAME.lstrip('@')}")
PUBLIC_SYNC_SECONDS = int(os.getenv("PUBLIC_SYNC_SECONDS", "300"))
PUBLIC_SYNC_LIMIT = int(os.getenv("PUBLIC_SYNC_LIMIT", "20"))

if not BOT_TOKEN:
    print("WARNING: TELEGRAM_BOT_TOKEN is not set. /api/rates will still work with saved data.")

DEFAULT_RATES = {
    "JPY_INTERNAL": 55.90,
    "JPY_SWIFT": 55.90,
    "JPY_CASH": 57.30,
    "JPY_QR": 56.90,
    "CNY": 13.45,
    "KRW": 65.10,
    "THB": 2.74,
    "AED": 23.60,
    "USD_SWIFT": 90.00,
    "USD_IDUBID": 91.50,
}

# Fixed layout of the Loyalty Swift image, expressed as fractions of image size.
# Each rectangle contains one course line. This is much more reliable than OCR-ing
# the entire poster at once.
REGIONS = {
    "KRW": (0.135, 0.265, 0.500, 0.330),
    "AED": (0.635, 0.265, 0.950, 0.330),
    "JPY_INTERNAL": (0.135, 0.405, 0.500, 0.470),
    "USD_SWIFT": (0.635, 0.390, 0.950, 0.445),
    "JPY_SWIFT": (0.135, 0.545, 0.500, 0.615),
    "CNY": (0.635, 0.535, 0.950, 0.610),
    "THB": (0.135, 0.665, 0.500, 0.730),
    "USD_IDUBID": (0.635, 0.665, 0.950, 0.730),
    "JPY_CASH": (0.135, 0.795, 0.500, 0.870),
    "JPY_QR": (0.635, 0.795, 0.950, 0.870),
}

# Plausible bounds used to reject obvious OCR garbage.
BOUNDS = {
    "KRW": (30.0, 100.0),
    "AED": (10.0, 40.0),
    "JPY_INTERNAL": (30.0, 100.0),
    "USD_SWIFT": (50.0, 150.0),
    "JPY_SWIFT": (30.0, 100.0),
    "CNY": (5.0, 20.0),
    "THB": (1.0, 5.0),
    "USD_IDUBID": (50.0, 150.0),
    "JPY_CASH": (30.0, 100.0),
    "JPY_QR": (30.0, 100.0),
}



def load_course_index() -> list[dict[str, Any]]:
    try:
        data = json.loads(COURSE_INDEX_FILE.read_text("utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_course_index(items: list[dict[str, Any]]) -> None:
    tmp = COURSE_INDEX_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(COURSE_INDEX_FILE)


def parse_public_telegram_page(html: str) -> list[dict[str, Any]]:
    """Read only the public t.me/s page. No Telegram login or bot is required."""
    soup = BeautifulSoup(html, "html.parser")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for msg in soup.select(".tgme_widget_message"):
        data_post = (msg.get("data-post") or "").strip()
        if not data_post:
            continue
        post_id = data_post.rsplit("/", 1)[-1]
        if post_id in seen:
            continue
        seen.add(post_id)

        photo = msg.select_one(".tgme_widget_message_photo_wrap")
        if not photo:
            continue
        style = photo.get("style") or ""
        m = re.search(r"url\((?:'|\")?([^)'\"]+)(?:'|\")?\)", style)
        if not m:
            continue
        image_url = urljoin("https://t.me/", m.group(1))
        time_el = msg.select_one("time[datetime]")
        date_iso = time_el.get("datetime") if time_el else None
        caption_el = msg.select_one(".tgme_widget_message_text")
        caption = caption_el.get_text(" ", strip=True) if caption_el else ""
        result.append({
            "id": post_id,
            "sourcePost": data_post,
            "sourceUrl": f"https://t.me/{data_post}",
            "remoteUrl": image_url,
            "date": date_iso,
            "caption": caption[:500],
        })
    result.sort(key=lambda x: int(x["id"]) if str(x["id"]).isdigit() else 0, reverse=True)
    return result[:PUBLIC_SYNC_LIMIT]


def _download_public_image(url: str, headers: dict[str, str], attempts: int = 3) -> bytes | None:
    """Download one Telegram public image without breaking the whole sync."""
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            response = requests.get(url, headers=headers, timeout=45, allow_redirects=True)
            if response.status_code == 200:
                content_type = (response.headers.get("content-type") or "").lower()
                if content_type.startswith("image/") and response.content:
                    return response.content
                raise ValueError(f"Not an image: {content_type}")
            last_error = RuntimeError(f"HTTP {response.status_code}")
        except Exception as exc:
            last_error = exc
        if attempt < attempts:
            time.sleep(2 * attempt)
    print("PHOTO DOWNLOAD FAILED:", repr(last_error), url)
    return None


def sync_public_course_photos() -> dict[str, Any]:
    """Safe public Telegram sync: one bad photo never destroys the catalog."""
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; LoyaltySwiftCourseCatalog/1.1)",
        "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    }
    page = requests.get(PUBLIC_CHANNEL_URL, headers=headers, timeout=30)
    page.raise_for_status()
    found = parse_public_telegram_page(page.text)

    old = load_course_index()
    old_by_id = {str(x.get("id")): x for x in old if x.get("id") is not None}
    downloaded = failed = 0
    changed = False

    for item in found:
        pid = str(item["id"])
        filename = f"{pid}.jpg"
        local_path = COURSE_DIR / filename

        if local_path.exists() and local_path.stat().st_size > 0:
            old_by_id[pid] = {**item, "url": f"/course-media/{filename}"}
            continue

        image_bytes = _download_public_image(item["remoteUrl"], headers, attempts=3)
        if not image_bytes:
            failed += 1
            # Never remove an already working catalog entry because Telegram CDN failed.
            continue

        try:
            tmp_path = local_path.with_suffix(".tmp")
            tmp_path.write_bytes(image_bytes)
            tmp_path.replace(local_path)
            old_by_id[pid] = {**item, "url": f"/course-media/{filename}"}
            downloaded += 1
            changed = True
        except Exception as exc:
            failed += 1
            print("PHOTO SAVE FAILED:", pid, repr(exc))

    # Preserve all previously downloaded photos during temporary Telegram failures.
    merged = list(old_by_id.values())
    merged.sort(key=lambda x: int(str(x.get("id", "0"))) if str(x.get("id", "0")).isdigit() else 0, reverse=True)
    merged = merged[:50]
    if merged != old:
        save_course_index(merged)
        changed = True

    return {
        "ok": True,
        "found": len(found),
        "stored": len(merged),
        "downloaded": downloaded,
        "failed": failed,
        "changed": changed,
    }

def public_sync_loop() -> None:
    # Background polling is used in addition to the API-triggered sync below.
    # If the hosting provider sleeps the service, the next site request triggers sync too.
    while True:
        try:
            sync_public_course_photos()
        except Exception as exc:
            print("PUBLIC SYNC ERROR:", repr(exc))
        time.sleep(max(60, PUBLIC_SYNC_SECONDS))

app = FastAPI(title="Loyalty Swift Rates API", version="1.0.0")

# Prevent two webhook deliveries from processing the same update simultaneously.
process_lock = asyncio.Lock()

@app.on_event("startup")
async def startup_public_sync() -> None:
    # First sync shortly after startup, then poll periodically.
    try:
        await asyncio.to_thread(sync_public_course_photos)
    except Exception as exc:
        print("Initial public course sync failed:", repr(exc))
    threading.Thread(target=public_sync_loop, daemon=True, name="public-course-sync").start()

app.mount("/course-media", StaticFiles(directory=str(COURSE_DIR)), name="course-media")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {
            "rates": DEFAULT_RATES.copy(),
            "updatedAt": None,
            "postId": None,
            "source": "fallback",
        }
    try:
        return json.loads(STATE_FILE.read_text("utf-8"))
    except Exception:
        return {
            "rates": DEFAULT_RATES.copy(),
            "updatedAt": None,
            "postId": None,
            "source": "fallback",
        }


def save_state(state: dict[str, Any]) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(STATE_FILE)


def bot_api(method: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    r = requests.post(url, json=payload or {}, timeout=25)
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method}: {data.get('description', 'unknown error')}")
    return data["result"]


def download_telegram_file(file_id: str) -> bytes:
    info = bot_api("getFile", {"file_id": file_id})
    path = info["file_path"]
    url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{path}"
    r = requests.get(url, timeout=30)
    r.raise_for_status()
    return r.content


def largest_photo_file_id(message: dict[str, Any]) -> str | None:
    photos = message.get("photo")
    if isinstance(photos, list) and photos:
        return photos[-1].get("file_id")

    # Support images uploaded as documents as well.
    document = message.get("document") or {}
    mime = (document.get("mime_type") or "").lower()
    if mime.startswith("image/"):
        return document.get("file_id")
    return None


def preprocess_crop(image: Image.Image, box: tuple[float, float, float, float]) -> Image.Image:
    w, h = image.size
    x1, y1, x2, y2 = [int(v * s) for v, s in zip(box, (w, h, w, h))]
    crop = image.crop((x1, y1, x2, y2))
    # 3x enlargement + contrast + grayscale improves the small white/cyan text.
    crop = crop.resize((crop.width * 3, crop.height * 3))
    crop = ImageOps.grayscale(crop)
    crop = ImageEnhance.Contrast(crop).enhance(1.7)
    return crop


def candidate_numbers(text: str) -> list[float]:
    text = text.replace(",", ".")
    # OCR may produce spaces in numbers; remove spaces between digits.
    text = re.sub(r"(?<=\d)\s+(?=\d)", "", text)
    out: list[float] = []
    for raw in re.findall(r"\d+(?:\.\d{1,3})?", text):
        try:
            out.append(float(raw))
        except ValueError:
            pass
    return out


def extract_value(key: str, crop: Image.Image) -> tuple[float | None, str]:
    # Try several OCR modes; choose the last plausible number. On this fixed poster,
    # the course is always the final number in the crop.
    best_text = ""
    low, high = BOUNDS[key]
    for psm in (11, 6, 7):
        text = pytesseract.image_to_string(crop, lang="rus+eng", config=f"--psm {psm}")
        best_text = best_text or text
        nums = candidate_numbers(text)
        plausible = [n for n in nums if low <= n <= high]
        if plausible:
            return plausible[-1], text.strip()
    return None, best_text.strip()


def parse_rates(image_bytes: bytes) -> tuple[dict[str, float], dict[str, str]]:
    from io import BytesIO

    image = Image.open(BytesIO(image_bytes)).convert("RGB")
    rates: dict[str, float] = {}
    ocr_text: dict[str, str] = {}

    for key, box in REGIONS.items():
        crop = preprocess_crop(image, box)
        value, text = extract_value(key, crop)
        ocr_text[key] = text
        if value is None:
            raise ValueError(f"Не удалось распознать курс: {key}. OCR: {text!r}")
        rates[key] = round(value, 3)

    return rates, ocr_text


def same_channel(message: dict[str, Any]) -> bool:
    chat = message.get("chat") or {}
    username = str(chat.get("username") or "").lower()
    configured = CHANNEL_USERNAME.lstrip("@").lower()
    if username and username == configured:
        return True
    return False


def process_channel_post(message: dict[str, Any]) -> dict[str, Any]:
    if not same_channel(message):
        raise ValueError("Сообщение не из настроенного канала")

    file_id = largest_photo_file_id(message)
    if not file_id:
        raise ValueError("В публикации нет изображения")

    image_bytes = download_telegram_file(file_id)
    rates, ocr_text = parse_rates(image_bytes)

    state = {
        "rates": rates,
        "updatedAt": datetime.fromtimestamp(
            message.get("date", 0), tz=timezone.utc
        ).isoformat()
        if message.get("date")
        else now_iso(),
        "postId": message.get("message_id"),
        "source": CHANNEL_USERNAME,
        "ocr": ocr_text,
    }
    save_state(state)
    return state


async def process_update(update: dict[str, Any]) -> None:
    async with process_lock:
        message = update.get("channel_post") or update.get("edited_channel_post")
        if not message:
            return
        try:
            state = await asyncio.to_thread(process_channel_post, message)
            print("Rates updated:", state["rates"], "post", state["postId"])
        except Exception as exc:
            print("ERROR processing Telegram post:", repr(exc))


@app.get("/health")
def health() -> dict[str, Any]:
    state = load_state()
    return {
        "ok": True,
        "telegramConfigured": bool(BOT_TOKEN),
        "channel": CHANNEL_USERNAME,
        "updatedAt": state.get("updatedAt"),
        "postId": state.get("postId"),
    }


@app.get("/api/rates")
def rates() -> JSONResponse:
    state = load_state()
    return JSONResponse(state)


@app.post("/telegram/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if WEBHOOK_SECRET and x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Invalid webhook secret")

    update = await request.json()
    asyncio.create_task(process_update(update))
    return {"ok": True}


@app.post("/admin/set-webhook")
def set_webhook() -> dict[str, Any]:
    if not PUBLIC_BASE_URL:
        raise HTTPException(status_code=500, detail="PUBLIC_BASE_URL is not configured")
    if not BOT_TOKEN:
        raise HTTPException(status_code=500, detail="TELEGRAM_BOT_TOKEN is not configured")

    payload: dict[str, Any] = {
        "url": f"{PUBLIC_BASE_URL}/telegram/webhook",
        "allowed_updates": ["channel_post", "edited_channel_post"],
    }
    if WEBHOOK_SECRET:
        payload["secret_token"] = WEBHOOK_SECRET

    result = bot_api("setWebhook", payload)
    return {"ok": result, "url": payload["url"]}




@app.get("/api/course-images")
async def course_images(limit: int = 7):
    # Return saved images even if Telegram is temporarily unavailable.
    try:
        result = await asyncio.to_thread(sync_public_course_photos)
        print("Course sync:", result)
    except Exception as exc:
        print("Course API sync failed:", repr(exc))
    limit = max(1, min(int(limit), 50))
    return JSONResponse({"images": load_course_index()[:limit]})

# Serve the existing HTML calculator from the same origin, so /api/rates works
# without CORS changes.
STATIC_DIR = Path(__file__).parent / "static"
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")


@app.on_event("startup")
async def startup() -> None:
    if BOT_TOKEN and PUBLIC_BASE_URL:
        try:
            payload: dict[str, Any] = {
                "url": f"{PUBLIC_BASE_URL}/telegram/webhook",
                "allowed_updates": ["channel_post", "edited_channel_post"],
            }
            if WEBHOOK_SECRET:
                payload["secret_token"] = WEBHOOK_SECRET
            result = await asyncio.to_thread(bot_api, "setWebhook", payload)
            print("Telegram webhook configured:", result)
        except Exception as exc:
            print("WARNING: failed to configure Telegram webhook:", repr(exc))
