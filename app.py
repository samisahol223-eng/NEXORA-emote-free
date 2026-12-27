import json
import os
import threading
import urllib.parse
import http.client
import zipfile
from io import BytesIO

from flask import Flask, jsonify, request, send_file, send_from_directory, abort

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)

# আপনার আসল API সার্ভার বা বট URL
UPSTREAM_API_BASE = "https://limon-emote-group-api.onrender.com"

# ZIP archive-এর নাম। app.py-এর পাশেই assets.zip রাখবেন।
ASSETS_ZIP = os.path.join(BASE_DIR, "assets.zip")

# প্রতিটি worker thread-এর জন্য আলাদা persistent HTTPS connection
_UPSTREAM = urllib.parse.urlsplit(UPSTREAM_API_BASE)
_thread_local = threading.local()


def _get_upstream_connection():
    conn = getattr(_thread_local, "connection", None)
    if conn is None or conn.sock is None:
        conn = http.client.HTTPSConnection(
            _UPSTREAM.hostname,
            _UPSTREAM.port or 443,
            timeout=15,
        )
        _thread_local.connection = conn
    return conn


# ---------------- ZIP / FRONTEND FILE HELPERS ----------------
def _safe_zip_name(filename):
    """ZIP-এর ভিতরে path traversal আটকিয়ে নিরাপদ member path তৈরি করে।"""
    normalized = os.path.normpath(filename).replace("\\", "/")
    if normalized in ("", ".") or normalized.startswith("../") or normalized.startswith("/"):
        abort(404)
    if any(part == ".." for part in normalized.split("/")):
        abort(404)
    return normalized


def _send_from_assets_zip(filename, candidates=None):
    """assets.zip-এর ভিতর থেকে ফাইল পাঠায়; ZIP না থাকলে 404 দেয়।"""
    if not os.path.isfile(ASSETS_ZIP):
        abort(404, description="assets.zip was not found beside app.py")

    safe_name = _safe_zip_name(filename)
    member_names = candidates or [safe_name]

    try:
        with zipfile.ZipFile(ASSETS_ZIP, "r") as archive:
            for member in member_names:
                member = _safe_zip_name(member)
                try:
                    info = archive.getinfo(member)
                except KeyError:
                    continue

                if info.is_dir():
                    continue

                content = archive.read(info)
                download_name = os.path.basename(member)
                response = send_file(
                    BytesIO(content),
                    download_name=download_name,
                    conditional=False,
                    max_age=3600,
                )
                return response
    except zipfile.BadZipFile:
        abort(500, description="assets.zip is damaged or is not a valid ZIP archive")

    abort(404)


def _send_frontend_file(filename):
    """প্রথমে app.py-এর পাশের স্বাভাবিক ফাইল, না পেলে ZIP-এর root থেকে নেয়।"""
    disk_path = os.path.join(BASE_DIR, filename)
    if os.path.isfile(disk_path):
        return send_from_directory(BASE_DIR, filename)
    return _send_from_assets_zip(filename)


# ---------------- FRONTEND ROUTES ----------------
@app.route("/")
def index():
    return _send_frontend_file("index.html")


@app.route("/emote-ids.js")
def emote_ids():
    return _send_frontend_file("emote-ids.js")


# পুরোনো URL /assets.zip/... এবং সহজ URL /assets/...—দুটিই চলবে।
@app.route("/assets.zip/<path:filename>")
@app.route("/assets/<path:filename>")
def assets(filename):
    disk_assets = os.path.join(BASE_DIR, "assets")
    safe_name = _safe_zip_name(filename)
    disk_file = os.path.join(disk_assets, *safe_name.split("/"))

    if os.path.isfile(disk_file):
        return send_from_directory(disk_assets, safe_name)

    # ZIP-এর মধ্যে assets/filename অথবা সরাসরি filename থাকলেও কাজ করবে।
    return _send_from_assets_zip(
        safe_name,
        candidates=[f"assets/{safe_name}", safe_name],
    )


# ZIP archive-টি ব্রাউজার থেকে সরাসরি ডাউনলোড/অ্যাক্সেস করার জন্য।
@app.route("/assets.zip")
def download_assets_zip():
    if not os.path.isfile(ASSETS_ZIP):
        abort(404, description="assets.zip was not found beside app.py")
    return send_from_directory(BASE_DIR, "assets.zip", as_attachment=True)


# ---------------- API HELPER FUNCTION ----------------
def forward_to_upstream(endpoint, params):
    query = urllib.parse.urlencode(params)
    path = f"{_UPSTREAM.path.rstrip('/')}/{endpoint}?{query}"
    if not path.startswith("/"):
        path = "/" + path

    try:
        conn = _get_upstream_connection()
        conn.request(
            "GET",
            path,
            headers={
                "Accept": "application/json, text/plain, */*",
                "User-Agent": "LimonEmote/1.0",
                "Connection": "keep-alive",
            },
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            if resp.status >= 400:
                data = {"error": raw or f"HTTP {resp.status}"}
            else:
                data = {"message": raw}

        return jsonify(data), resp.status

    except Exception as e:
        # ভাঙা connection পরের request-এ নতুন করে তৈরি হবে।
        conn = getattr(_thread_local, "connection", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            _thread_local.connection = None
        return jsonify({"error": f"Upstream API error: {str(e)}"}), 502


# ---------------- API 1: EMOTE ----------------
@app.route("/emote", methods=["GET"])
def api_emote():
    tc = request.args.get("tc", "").strip()
    emote_id = request.args.get("id", "").strip()

    uids = []
    for i in range(1, 6):
        val = request.args.get(f"uid{i}", "").strip()
        if val:
            uids.append((f"uid{i}", val))

    if not tc:
        return jsonify({"error": "Team Code (tc) is required!"}), 400
    if not emote_id or not emote_id.isdigit():
        return jsonify({"error": "Valid Emote ID is required!"}), 400
    if not uids:
        return jsonify({"error": "At least 1 Player UID is required!"}), 400
    if not all(val.isdigit() for _, val in uids):
        return jsonify({"error": "Invalid Player UID!"}), 400

    params = {"tc": tc, "id": emote_id}
    for key, val in uids:
        params[key] = val

    return forward_to_upstream("emote", params)


# ---------------- API 2: 5 PLAYER GROUP ----------------
@app.route("/group", methods=["GET"])
def api_group():
    uid = request.args.get("uid", "").strip()

    if not uid:
        return jsonify({"error": "Free Fire UID is required!"}), 400
    if not uid.isdigit():
        return jsonify({"error": "Invalid UID!"}), 400

    return forward_to_upstream("group", {"uid": uid})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True, use_reloader=False)
