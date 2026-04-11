"""
TheVaultDJ — TikTok Content Posting Demo
Flask webapp demonstrating Content Posting API integration.
"""
import os
import json
import time
import requests

# Load .env file manually (no extra dependency needed)
_env_path = os.path.join(os.path.dirname(__file__), ".env")
if os.path.exists(_env_path):
    with open(_env_path) as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _key, _val = _line.split("=", 1)
                os.environ.setdefault(_key.strip(), _val.strip())
from flask import Flask, render_template, request, redirect, session, url_for, jsonify
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET", "dev-secret-key-change-me")

# ── TikTok API Config ──
CLIENT_KEY = os.environ.get("TIKTOK_CLIENT_KEY", "")
CLIENT_SECRET = os.environ.get("TIKTOK_CLIENT_SECRET", "")
REDIRECT_URI = os.environ.get("TIKTOK_REDIRECT_URI", "http://localhost:5000/callback")

TIKTOK_AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TIKTOK_TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
TIKTOK_USERINFO_URL = "https://open.tiktokapis.com/v2/user/info/"
TIKTOK_PUBLISH_URL = "https://open.tiktokapis.com/v2/post/publish/video/init/"
TIKTOK_STATUS_URL = "https://open.tiktokapis.com/v2/post/publish/status/fetch/"
TIKTOK_CREATOR_INFO_URL = "https://open.tiktokapis.com/v2/post/publish/creator_info/query/"

UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

SCOPES = "user.info.basic,video.publish,video.upload"


@app.route("/")
def index():
    """Landing page — show login or dashboard."""
    user = session.get("user")
    return render_template("index.html", user=user)


@app.route("/login")
def login():
    """Redirect to TikTok OAuth with PKCE."""
    import secrets
    import hashlib
    import base64

    csrf_state = secrets.token_hex(16)
    session["oauth_state"] = csrf_state

    # PKCE: generate code_verifier and code_challenge
    code_verifier = secrets.token_urlsafe(64)[:128]
    session["code_verifier"] = code_verifier
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode()).digest()
    ).rstrip(b"=").decode()

    from urllib.parse import urlencode
    params = {
        "client_key": CLIENT_KEY,
        "scope": SCOPES,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "state": csrf_state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    auth_url = TIKTOK_AUTH_URL + "?" + urlencode(params)
    print(f"[DEBUG] client_key={CLIENT_KEY!r}")
    print(f"[DEBUG] auth_url={auth_url}")
    return redirect(auth_url)


@app.route("/callback")
def callback():
    """Handle TikTok OAuth callback."""
    code = request.args.get("code")
    state = request.args.get("state")
    error = request.args.get("error")

    if error:
        return render_template("error.html", message=f"TikTok auth error: {error}")

    if state != session.get("oauth_state"):
        return render_template("error.html", message="Invalid state parameter")

    # Exchange code for token (with PKCE code_verifier)
    code_verifier = session.get("code_verifier", "")
    resp = requests.post(TIKTOK_TOKEN_URL, json={
        "client_key": CLIENT_KEY,
        "client_secret": CLIENT_SECRET,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": REDIRECT_URI,
        "code_verifier": code_verifier,
    }, headers={"Content-Type": "application/json"})

    token_data = resp.json()
    if "access_token" not in token_data:
        return render_template("error.html", message=f"Token error: {token_data}")

    session["access_token"] = token_data["access_token"]
    session["refresh_token"] = token_data.get("refresh_token")
    session["open_id"] = token_data.get("open_id")

    # Fetch user info
    user_resp = requests.get(
        TIKTOK_USERINFO_URL,
        headers={"Authorization": f"Bearer {token_data['access_token']}"},
        params={"fields": "open_id,display_name,avatar_url"}
    )
    user_data = user_resp.json().get("data", {}).get("user", {})
    session["user"] = {
        "display_name": user_data.get("display_name", "TikTok User"),
        "avatar_url": user_data.get("avatar_url", ""),
        "open_id": token_data.get("open_id"),
    }

    return redirect(url_for("index"))


@app.route("/upload", methods=["POST"])
def upload():
    """Upload video to TikTok via Content Posting API."""
    if "access_token" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    video = request.files.get("video")
    title = request.form.get("title", "")
    privacy = request.form.get("privacy", "SELF_ONLY")

    if not video:
        return jsonify({"error": "No video file"}), 400

    # Save locally
    filename = secure_filename(video.filename)
    filepath = os.path.join(UPLOAD_FOLDER, filename)
    video.save(filepath)
    file_size = os.path.getsize(filepath)

    access_token = session["access_token"]

    # Step 1: Init upload
    init_payload = {
        "post_info": {
            "title": title[:2200] if title else "",
            "privacy_level": privacy,
            "disable_duet": False,
            "disable_comment": False,
            "disable_stitch": False,
        },
        "source_info": {
            "source": "FILE_UPLOAD",
            "video_size": file_size,
            "chunk_size": file_size,  # Single chunk for files < 64MB
            "total_chunk_count": 1,
        }
    }

    init_resp = requests.post(
        TIKTOK_PUBLISH_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        json=init_payload,
    )

    init_data = init_resp.json()
    if init_data.get("error", {}).get("code") != "ok":
        os.remove(filepath)
        return jsonify({"error": "Init failed", "details": init_data}), 400

    upload_url = init_data["data"]["upload_url"]
    publish_id = init_data["data"]["publish_id"]

    # Step 2: Upload video file
    with open(filepath, "rb") as f:
        video_data = f.read()

    upload_resp = requests.put(
        upload_url,
        headers={
            "Content-Range": f"bytes 0-{file_size - 1}/{file_size}",
            "Content-Length": str(file_size),
            "Content-Type": "video/mp4",
        },
        data=video_data,
    )

    os.remove(filepath)

    if upload_resp.status_code not in (200, 201):
        return jsonify({"error": "Upload failed", "status": upload_resp.status_code}), 400

    # Store publish_id for status polling
    session["last_publish_id"] = publish_id

    return jsonify({
        "success": True,
        "publish_id": publish_id,
        "message": "Video uploaded! Processing...",
    })


@app.route("/status")
def status():
    """Check upload status."""
    if "access_token" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    publish_id = request.args.get("publish_id") or session.get("last_publish_id")
    if not publish_id:
        return jsonify({"error": "No publish_id"}), 400

    resp = requests.post(
        TIKTOK_STATUS_URL,
        headers={
            "Authorization": f"Bearer {session['access_token']}",
            "Content-Type": "application/json",
        },
        json={"publish_id": publish_id},
    )

    return jsonify(resp.json())


@app.route("/creator-info")
def creator_info():
    """Get creator info (posting limits, etc.)."""
    if "access_token" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    resp = requests.post(
        TIKTOK_CREATOR_INFO_URL,
        headers={
            "Authorization": f"Bearer {session['access_token']}",
            "Content-Type": "application/json",
        },
    )

    return jsonify(resp.json())


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


if __name__ == "__main__":
    app.run(debug=True, port=5001, ssl_context=("cert.pem", "key.pem"))
