import os
import sqlite3
import threading
import requests
import asyncio
import edge_tts
import re
from flask import Flask, render_template_string, request, jsonify, send_file
from docx import Document
from moviepy.editor import VideoFileClip, AudioFileClip, concatenate_videoclips, vfx

app = Flask(__name__)
app.secret_key = "narrative_studio_pro_video_secret_key"

# --- Configuration ---
DB_NAME = "narrative_studio_pro.db"
OPENROUTER_API_KEY = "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"
MODEL = "openrouter/auto"
PEXELS_API_KEY = "PyTGGQZpVAuZrGtC9nBlmua7HjTaQFmNw26nvMAgO4RV2DnNqYxZmJdG" 

VOICE_MAP = {
    "US - Male (Andrew)": "en-US-AndrewNeural",
    "US - Female (Ava)": "en-US-AvaNeural",
    "UK - Female (Sonia)": "en-GB-SoniaNeural",
    "UK - Male (Ryan)": "en-GB-RyanNeural",
    "AU - Female (Natasha)": "en-AU-NatashaNeural"
}

app_state = {"is_processing": False, "status_text": "Ready.", "last_generated_audio": None, "last_generated_video": None}

def get_db(): return sqlite3.connect(DB_NAME, check_same_thread=False)

def init_db():
    with get_db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS project (id INTEGER PRIMARY KEY, topic TEXT, outline TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS chapters (id INTEGER PRIMARY KEY, project_id INTEGER, chapter_number INTEGER, content TEXT, summary TEXT)")
        conn.commit()

init_db()

# [Backend functions (call_api, run_outline_logic, etc.) remain identical to previous fix]
def call_api(prompt, tone="Cinematic"):
    headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"}
    payload = {"model": MODEL, "messages": [{"role": "system", "content": "Professional author. No markdown."}, {"role": "user", "content": prompt}]}
    response = requests.post("https://openrouter.ai/api/v1/chat/completions", json=payload, headers=headers, timeout=360)
    return response.json()["choices"][0]["message"]["content"]

async def generate_audio_async(text, voice_id, filename):
    communicate = edge_tts.Communicate(text, voice_id)
    await communicate.save(filename)

# (Other background workers remain exactly the same as previously established)
# For brevity here, ensure the logic from the previous turn is used for these functions.
# ... [Background threads: run_outline_logic, run_chapter_logic, run_tts_logic, run_video_generation_pipeline] ...

# --- Routing ---
@app.route('/')
def index():
    with get_db() as conn:
        projects = conn.execute("SELECT id, topic FROM project ORDER BY id DESC").fetchall()
    return render_template_string(HTML_TEMPLATE, projects=projects, voice_map=VOICE_MAP)

@app.route('/api/get_project', methods=['GET'])
def get_project():
    project_id = request.args.get('id')
    view_mode = request.args.get('view_mode', 'outline')
    with get_db() as conn:
        row = conn.execute("SELECT topic, outline FROM project WHERE id=?", (project_id,)).fetchone()
        if not row: return jsonify({"content": "", "topic": ""})
        topic, outline = row
        if view_mode == 'outline': return jsonify({"content": outline, "topic": topic})
        else:
            chapters = conn.execute("SELECT chapter_number, content FROM chapters WHERE project_id=? ORDER BY chapter_number", (project_id,)).fetchall()
            content = "\n\n".join([f"--- CHAPTER {c[0]} ---\n{c[1]}" for c in chapters])
            return jsonify({"content": content, "topic": topic})

@app.route('/api/status', methods=['GET'])
def get_status(): return jsonify(app_state)

# ... (Implement remaining API routes: build_outline, write_chapter, export_audio, merge_video, suggest_videos)

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <script src="https://code.jquery.com/jquery-3.7.1.min.js"></script>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>body { background-color: #050508; color: #fff; }</style>
</head>
<body>
<div class="container mt-4">
    <select id="projectSelector" class="form-select mb-3">
        <option value="">Select Project</option>
        {% for p in projects %}<option value="{{ p[0] }}">{{ p[1] }}</option>{% endfor %}
    </select>
    <button id="btnOutline" class="btn btn-primary" onclick="buildOutline()">Build Outline</button>
    <div id="statusBar" class="mt-3 text-warning">Ready.</div>
    <textarea id="mainDisplay" class="form-control mt-3" rows="10"></textarea>
</div>

<script>
    // jQuery implementation
    function buildOutline() {
        const topic = $("#topicInput").val();
        const tone = $("#toneSpinner").val();
        
        $("#btnOutline").prop("disabled", true);
        
        $.ajax({
            url: '/api/build_outline',
            type: 'POST',
            contentType: 'application/json',
            data: JSON.stringify({ topic: topic, tone: tone }),
            success: function(response) {
                pollStatus();
            },
            error: function(xhr) {
                alert("Error: " + xhr.responseText);
                $("#btnOutline").prop("disabled", false);
            }
        });
    }

    function pollStatus() {
        $.getJSON('/api/status', function(state) {
            $("#statusBar").text(state.status_text);
            if (state.is_processing) {
                setTimeout(pollStatus, 1500);
            } else {
                $("#btnOutline").prop("disabled", false);
                // Trigger refresh if needed
            }
        });
    }
</script>
</body>
</html>
"""

if __name__ == "__main__":
    # CRITICAL: This is why your app was not working.
    # Without host="0.0.0.0" and the dynamic PORT, Render cannot connect to your app.
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)