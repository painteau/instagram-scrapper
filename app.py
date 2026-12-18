import os
import re
import sys
import time
import shutil
import base64
import logging
import subprocess
from collections import deque, OrderedDict
from urllib.parse import urlparse
from flask import Flask, request, jsonify, send_file
from instaloader import Instaloader, Post
from instaloader.exceptions import (
    InstaloaderException,
    QueryReturnedNotFoundException,
    QueryReturnedForbiddenException,
    PrivateProfileNotFollowedException,
    LoginRequiredException,
    TooManyRequestsException,
    ConnectionException,
)

API_KEY = os.getenv("API_KEY") or ""
TRUST_PROXY = os.getenv("TRUST_PROXY", "").lower() in ("1", "true", "yes")
MAX_URL_LENGTH = int(os.getenv("MAX_URL_LENGTH", "512"))
ALLOWED_URL_SCHEMES = ("https",)
ALLOWED_URL_HOSTS = ("www.instagram.com", "instagram.com")
MAX_JSON_BODY_BYTES = int(os.getenv("MAX_JSON_BODY_BYTES", "4096"))
RATE_LIMIT_WINDOW_SECONDS = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
RATE_LIMIT_MAX_REQUESTS = int(os.getenv("RATE_LIMIT_MAX_REQUESTS", "30"))
RATE_LIMIT_MAX_IPS = int(os.getenv("RATE_LIMIT_MAX_IPS", "10000"))
MAX_MEDIA_AGE_DAYS = int(os.getenv("MAX_MEDIA_AGE_DAYS", "7"))
MEDIA_CLEANUP_INTERVAL_SECONDS = int(os.getenv("MEDIA_CLEANUP_INTERVAL_SECONDS", "3600"))

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stderr)],
    force=True
)
logger = logging.getLogger(__name__)
app = Flask(__name__)

rate_limit_store: OrderedDict = OrderedDict()
last_media_cleanup = 0.0

L = Instaloader(
    dirname_pattern="/data/instaloader/{shortcode}",
    filename_pattern="{shortcode}",
    download_comments=False,
)

# Session Instagram facultative. Une session anonyme est tres vite limitee (429) ; une session d'un compte
# connecte l'est beaucoup moins. Le fichier de session est cree HORS du service (import depuis un navigateur,
# jamais un mot de passe confie au service) et monte en lecture seule.
SESSION_USER = (os.getenv("INSTAGRAM_SESSION_USER") or "").strip()
SESSION_FILE = (os.getenv("INSTAGRAM_SESSION_FILE") or "").strip()


def load_instagram_session():
    if not SESSION_USER:
        logger.info("No INSTAGRAM_SESSION_USER set: using an anonymous Instaloader session")
        return
    path = SESSION_FILE or f"/data/session/session-{SESSION_USER}"
    # Une session configuree mais illisible doit faire echouer le demarrage : retomber en silence sur une session
    # anonyme ferait croire que le compte sert alors que seules les limites de l'anonyme s'appliquent.
    L.load_session_from_file(SESSION_USER, path)
    logger.info(f"Instaloader session file loaded for {SESSION_USER}")
    try:
        logged_in_as = L.test_login()
    except Exception as e:
        logger.warning(f"Could not verify the Instagram session at startup (network?): {e}")
        return
    if logged_in_as != SESSION_USER:
        logger.error(
            f"Instagram session for {SESSION_USER} is not valid (test_login returned {logged_in_as!r}): "
            "it has expired or been revoked, requests will behave as anonymous"
        )
    else:
        logger.info(f"Instagram session verified: logged in as {logged_in_as}")


load_instagram_session()


def check_api_key():
    if not API_KEY:
        return None
    header_key = request.headers.get("X-API-Key")
    if header_key != API_KEY:
        logger.warning("Unauthorized request: invalid or missing API key")
        return jsonify({"error": "Unauthorized"}), 401
    return None


def get_client_ip():
    if TRUST_PROXY:
        xff = request.headers.get("X-Forwarded-For")
        if xff:
            return xff.split(",")[0].strip()
    return request.remote_addr or "unknown"


def check_rate_limit(ip):
    now = time.time()
    window_start = now - RATE_LIMIT_WINDOW_SECONDS
    if ip not in rate_limit_store:
        if len(rate_limit_store) >= RATE_LIMIT_MAX_IPS:
            rate_limit_store.popitem(last=False)
        rate_limit_store[ip] = deque()
    else:
        rate_limit_store.move_to_end(ip)
    bucket = rate_limit_store[ip]
    while bucket and bucket[0] < window_start:
        bucket.popleft()
    if len(bucket) >= RATE_LIMIT_MAX_REQUESTS:
        return True
    bucket.append(now)
    return False


def cleanup_old_media(now=None):
    root = "/data/instaloader"
    if not os.path.isdir(root):
        return
    if now is None:
        now = time.time()
    cutoff = now - MAX_MEDIA_AGE_DAYS * 86400
    try:
        entries = os.listdir(root)
    except OSError as e:
        logger.error(f"Failed to list media directory {root}: {e}")
        return
    for name in entries:
        path = os.path.join(root, name)
        try:
            stat = os.stat(path)
        except OSError:
            continue
        age = max(stat.st_mtime, stat.st_ctime)
        if age < cutoff:
            try:
                shutil.rmtree(path)
                logger.info(f"Removed old media directory: {path}")
            except Exception as e:
                logger.error(f"Failed to remove old media directory {path}: {e}")


def scrape_post(shortcode, original_url):
    post = Post.from_shortcode(L.context, shortcode)
    L.download_post(post, target=shortcode)

    logger.info(f"Downloaded post for: {shortcode}")

    global last_media_cleanup
    now = time.time()
    if now - last_media_cleanup > MEDIA_CLEANUP_INTERVAL_SECONDS:
        cleanup_old_media(now=now)
        last_media_cleanup = now

    return {
        "shortcode": shortcode,
        "description": post.caption or "",
        "cdn_url": post.video_url if post.is_video else post.url,
        "original_url": original_url,
    }


def extract_shortcode(url):
    if len(url) > MAX_URL_LENGTH:
        raise ValueError("Invalid URL format")
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_URL_SCHEMES:
        raise ValueError("Invalid URL format")
    host = parsed.netloc.lower()
    if host not in ALLOWED_URL_HOSTS:
        raise ValueError("Invalid URL format")
    path = parsed.path or ""
    segments = [segment for segment in path.split("/") if segment]
    if len(segments) >= 2 and segments[0] in ("reel", "p"):
        return segments[1]
    raise ValueError("Invalid URL format")


@app.route("/scrape", methods=["POST"])
def scrape():
    logger.info("Starting Instaloader Job")
    ip = get_client_ip()

    content_length = request.content_length
    if content_length is not None and content_length > MAX_JSON_BODY_BYTES:
        logger.warning(f"Request body too large from IP {ip}: {content_length} bytes")
        return jsonify({"error": "Request body too large"}), 413

    if check_rate_limit(ip):
        logger.warning(f"Rate limit exceeded for IP {ip}")
        return jsonify({"error": "Too many requests"}), 429

    auth_error = check_api_key()
    if auth_error is not None:
        return auth_error

    data = request.get_json(silent=True)
    if not data or not isinstance(data, dict):
        logger.warning("Invalid or missing JSON body")
        return jsonify({"error": "Invalid JSON body"}), 400

    url = data.get("url")
    if not url:
        logger.warning("Missing 'url' in request.")
        return jsonify({"error": "Missing 'url'"}), 400

    try:
        shortcode = extract_shortcode(url)
    except ValueError:
        logger.info(f"Error: Could not extract shortcode from URL '{url}'")
        return jsonify({"error": "Invalid URL format"}), 400

    logger.info(f"Scraping Instagram post with shortcode: {shortcode}")
    try:
        payload = scrape_post(shortcode, url)
        return jsonify(payload)
    except QueryReturnedNotFoundException as e:
        logger.warning(f"Post not found for shortcode {shortcode}: {e}")
        return jsonify({"error": "Post not found"}), 404
    except (QueryReturnedForbiddenException, PrivateProfileNotFollowedException, LoginRequiredException) as e:
        logger.warning(f"Access denied for shortcode {shortcode}: {e}")
        return jsonify({"error": "Access to this post is forbidden or requires login"}), 403
    except TooManyRequestsException as e:
        logger.warning(f"Rate limit reached while scraping {shortcode}: {e}")
        return jsonify({"error": "Rate limit reached when contacting Instagram"}), 429
    except ConnectionException as e:
        message = str(e)
        if "Please wait a few minutes before you try again" in message:
            logger.warning(f"Rate limit (Please wait) while scraping {shortcode}: {e}")
            return jsonify({"error": "Rate limit reached when contacting Instagram"}), 429
        logger.error(f"Connection error while scraping post {shortcode}: {e}")
        return jsonify({"error": "Unable to reach Instagram"}), 503
    except InstaloaderException as e:
        logger.error(f"Instaloader error while scraping post {shortcode}: {e}")
        return jsonify({"error": "Unexpected error while contacting Instagram"}), 502
    except Exception as e:
        logger.error(f"Error scraping post {shortcode}: {e}")
        return jsonify({"error": "Internal server error"}), 500


@app.route("/download/<shortcode>", methods=["GET"])
def download(shortcode):
    auth_error = check_api_key()
    if auth_error is not None:
        return auth_error

    if not shortcode or not re.match(r'^[A-Za-z0-9_-]+$', shortcode):
        return jsonify({"error": "Invalid shortcode"}), 400

    base = f"/data/instaloader/{shortcode}"
    if not os.path.isdir(base):
        return jsonify({"error": "Not found"}), 404

    # Cherche mp4 d'abord, puis jpg/png
    for ext in (".mp4", ".jpg", ".jpeg", ".png"):
        candidate = os.path.join(base, shortcode + ext)
        if os.path.isfile(candidate):
            return send_file(candidate, as_attachment=True, download_name=shortcode + ext)

    return jsonify({"error": "Media file not found"}), 404


FRAMES_DEFAULT = 4
FRAMES_MAX = 6
FRAME_MAX_WIDTH = 768
FFMPEG_TIMEOUT_SECONDS = 20


def _video_duration(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise RuntimeError("ffprobe failed: " + result.stderr.strip()[-200:])
    return float(result.stdout.strip())


def _extract_frame(path, seconds=None):
    """Rend une image JPEG (octets) du fichier, a l'instant donne si c'est une video."""
    command = ["ffmpeg", "-v", "error", "-y"]
    if seconds is not None:
        command += ["-ss", f"{seconds:.2f}"]
    command += [
        "-i", path, "-frames:v", "1",
        "-vf", f"scale='min({FRAME_MAX_WIDTH},iw)':-2", "-q:v", "4",
        "-f", "image2pipe", "-vcodec", "mjpeg", "-",
    ]
    result = subprocess.run(command, capture_output=True, timeout=FFMPEG_TIMEOUT_SECONDS)
    if result.returncode != 0 or not result.stdout:
        raise RuntimeError("ffmpeg failed: " + result.stderr.decode("utf-8", "replace").strip()[-200:])
    return result.stdout


@app.route("/frames/<shortcode>", methods=["GET"])
def frames(shortcode):
    """Quelques images reparties dans la video deja telechargee, pour lire le texte a l'ecran (OCR)."""
    auth_error = check_api_key()
    if auth_error is not None:
        return auth_error

    if not shortcode or not re.match(r'^[A-Za-z0-9_-]+$', shortcode):
        return jsonify({"error": "Invalid shortcode"}), 400

    try:
        count = int(request.args.get("n", FRAMES_DEFAULT))
    except ValueError:
        return jsonify({"error": "Invalid 'n'"}), 400
    count = max(1, min(count, FRAMES_MAX))

    base = f"/data/instaloader/{shortcode}"
    if not os.path.isdir(base):
        return jsonify({"error": "Not found"}), 404

    video = os.path.join(base, shortcode + ".mp4")
    try:
        if os.path.isfile(video):
            duration = _video_duration(video)
            # Milieux de tranches egales : evite le noir du debut et de la fin.
            instants = [duration * (i + 0.5) / count for i in range(count)]
            images = [_extract_frame(video, t) for t in instants]
        else:
            photo = next(
                (os.path.join(base, shortcode + ext) for ext in (".jpg", ".jpeg", ".png")
                 if os.path.isfile(os.path.join(base, shortcode + ext))),
                None,
            )
            if photo is None:
                return jsonify({"error": "Media file not found"}), 404
            images = [_extract_frame(photo)]
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
        logger.error(f"Frame extraction failed for {shortcode}: {e}")
        return jsonify({"error": "Frame extraction failed"}), 502

    return jsonify({
        "shortcode": shortcode,
        "frames": [base64.b64encode(image).decode("ascii") for image in images],
    })


@app.route("/health", methods=["GET"])
def health():
    logger.debug("Health check called.")
    return "OK", 200


if __name__ == "__main__":
    logger.info("Starting Instaloader Flask app...")
    app.run(host="0.0.0.0", port=5633)
