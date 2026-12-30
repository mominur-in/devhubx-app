import json
import logging
import os
import time
import urllib.parse
from flask import Flask, request, jsonify, Response, send_file, send_from_directory
from flask_cors import CORS

import config
import engine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("devhubx.app")

# APK me assets folder path
ASSETS_DIR = os.environ.get("DEVHUBX_ASSETS", os.path.join(os.path.dirname(__file__), "..", "assets"))
ASSETS_DIR = os.path.abspath(ASSETS_DIR)

app = Flask(__name__, static_folder=ASSETS_DIR, static_url_path="")
CORS(app, resources={r"/api/*": {"origins": "*"}})

media_engine = engine.MediaEngine(max_workers=config.MAX_WORKERS)
ALLOWED_MODES = {"video", "audio_original", "audio_mp3", "audio_16d"}


@app.route("/api/health")
def health():
    return jsonify({
        "status": "ok",
        "service": "DevHubX.ORG",
        "env": config.runtime_env_name(),
        "yt_dlp": engine.get_ytdlp_version(),
        "ffmpeg": bool(engine.FFMPEG_PATH),
        "node": bool(engine.NODE_PATH),
        "cookies_loaded": bool(config.find_youtube_cookies()),
        "active_downloads": media_engine.active_count(),
        "cache": engine.cache_stats(),
    })


@app.route("/api/search")
def search():
    q = (request.args.get("q") or "").strip()
    if not q or len(q) > 200:
        return jsonify({"detail": "Invalid search query."}), 400
    try:
        limit = int(request.args.get("limit", "8"))
    except ValueError:
        limit = 8
    limit = max(1, min(15, limit))
    try:
        items = engine.search_youtube_sync(q, limit)
        return jsonify({"query": q, "results": items})
    except Exception as exc:
        return jsonify({"detail": str(exc)}), 400


@app.route("/api/inspect", methods=["POST"])
def inspect_media():
    body = request.get_json(silent=True) or {}
    url = str(body.get("url") or "").strip()
    if not url or len(url) > 500:
        return jsonify({"detail": "Please enter a valid YouTube URL."}), 400
    try:
        data = engine.inspect_media_sync(url)
        return jsonify(data)
    except engine.DownloadError as exc:
        return jsonify({"detail": str(exc)}), 400
    except Exception as exc:
        logger.exception("Inspect error")
        return jsonify({"detail": f"Inspect failed: {str(exc)[:140]}"}), 500


@app.route("/api/download", methods=["POST"])
def start_download():
    body = request.get_json(silent=True) or {}
    url = str(body.get("url") or "").strip()
    mode = str(body.get("mode") or "video").strip()
    if mode not in ALLOWED_MODES:
        return jsonify({"detail": "Invalid download mode."}), 400

    try:
        bitrate = int(body.get("bitrate_kbps") or 320)
    except (ValueError, TypeError):
        bitrate = 320
    bitrate = max(64, min(512, bitrate))

    try:
        job = media_engine.start_download(
            url=url,
            mode=mode,
            format_selector=str(body.get("format_selector") or "bestvideo+bestaudio/best")[:120],
            format_key=str(body.get("format_key") or "best")[:80],
            ext=str(body.get("ext") or "mp4")[:10],
            bitrate_kbps=bitrate,
            title=str(body.get("title") or "Media")[:240],
            video_id=str(body.get("video_id") or "")[:32],
            start_time=(str(body.get("start_time")).strip() if body.get("start_time") else None),
            end_time=(str(body.get("end_time")).strip() if body.get("end_time") else None),
        )
        return jsonify(job.to_public_dict())
    except engine.DownloadError as exc:
        return jsonify({"detail": str(exc)}), 400


@app.route("/api/job/<job_id>")
def get_job_status(job_id):
    job = media_engine.get_job(job_id)
    if not job:
        return jsonify({"detail": "Job not found or expired."}), 404
    return jsonify(job.to_public_dict())


@app.route("/api/progress/<job_id>")
def stream_progress(job_id):
    job = media_engine.get_job(job_id)
    if not job:
        return jsonify({"detail": "Job not found."}), 404

    def event_gen():
        last_payload = ""
        while True:
            cur = media_engine.get_job(job_id)
            if not cur:
                yield f"data: {json.dumps({'status': 'error', 'error': 'Job expired'})}\n\n"
                break
            data = json.dumps(cur.to_public_dict())
            if data != last_payload:
                yield f"data: {data}\n\n"
                last_payload = data
            if cur.status in ("ready", "error", "cancelled"):
                break
            time.sleep(0.35)

    return Response(
        event_gen(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/cancel/<job_id>", methods=["POST"])
def cancel_download(job_id):
    ok = media_engine.cancel_job(job_id)
    if not ok:
        return jsonify({"detail": "Job not found."}), 404
    return jsonify({"cancelled": True, "job_id": job_id})


@app.route("/api/file/<job_id>")
def download_file(job_id):
    job = media_engine.get_job(job_id)
    if not job or job.status != "ready" or not job.filepath or not os.path.isfile(job.filepath):
        return jsonify({"detail": "File not ready or expired."}), 404

    filename = job.download_name or os.path.basename(job.filepath)
    ascii_fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in filename)

    return send_file(
        job.filepath,
        mimetype="application/octet-stream",
        as_attachment=True,
        download_name=ascii_fallback,
        max_age=0,
    )


@app.route("/")
def index():
    return send_from_directory(ASSETS_DIR, "index.html")


@app.route("/<path:path>")
def static_files(path):
    return send_from_directory(ASSETS_DIR, path)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8000, threaded=True)
