import os
import sqlite3
import threading
import requests
import asyncio
import edge_tts
import re
import shutil
import gc
import logging
from datetime import datetime
from functools import wraps
from flask import Flask, render_template_string, request, jsonify, send_file
from docx import Document
from moviepy import VideoFileClip, AudioFileClip, concatenate_videoclips

# --- Logging Configuration ---
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('automovie.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.secret_key = "narrative_studio_pro_video_secret_key"

# --- Configuration ---
DB_NAME = "narrative_studio_pro.db"
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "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")
MODEL = "openrouter/auto"
PEXELS_API_KEY = os.getenv("PEXELS_API_KEY", "PyTGGQZpVAuZrGtC9nBlmua7HjTaQFmNw26nvMAgO4RV2DnNqYxZmJdG")
MAX_RETRIES = 3
REQUEST_TIMEOUT = 60
VIDEO_TEMP_DIR = "static/temp"

VOICE_MAP = {
    "US - Male (Andrew)": "en-US-AndrewNeural",
    "US - Female (Ava)": "en-US-AvaNeural",
    "UK - Female (Sonia)": "en-GB-SoniaNeural",
    "UK - Male (Ryan)": "en-GB-RyanNeural",
    "AU - Female (Natasha)": "en-AU-NatashaNeural"
}

app_state = {
    "is_processing": False,
    "status_text": "Ready.",
    "last_generated_audio": None,
    "last_generated_video": None,
    "error": None,
    "progress": 0,
    "current_task": None
}

# --- Decorators & Helpers ---
def retry_on_failure(max_retries=MAX_RETRIES, delay=2):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            for attempt in range(max_retries):
                try:
                    return func(*args, **kwargs)
                except Exception as e:
                    if attempt == max_retries - 1: raise
                    threading.Event().wait(delay)
        return wrapper
    return decorator

def safe_async_handler(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        try: return func(*args, **kwargs)
        except Exception as e:
            logger.error(f"Error in {func.__name__}: {str(e)}", exc_info=True)
            raise
        finally: gc.collect()
    return wrapper

def get_db():
    return sqlite3.connect(DB_NAME, check_same_thread=False)

def init_db():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS project (
            id INTEGER PRIMARY KEY, topic TEXT NOT NULL, outline TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        cur.execute("""CREATE TABLE IF NOT EXISTS chapters (
            id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, chapter_number INTEGER NOT NULL, content TEXT, summary TEXT,
            FOREIGN KEY(project_id) REFERENCES project(id)
        )""")
        conn.commit()

init_db()

# --- Logic Handlers ---
@retry_on_failure()
def call_api(prompt, tone="Cinematic", timeout=REQUEST_TIMEOUT):
    headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json", "HTTP-Referer": "http://localhost:5000", "X-Title": "AutoMovie App"}
    payload = {"model": "meta-llama/llama-3.1-8b-instruct", "messages": [{"role": "system", "content": "Professional author. No markdown. Standard paragraphs."}, {"role": "user", "content": prompt}]}
    response = requests.post("https://openrouter.ai/api/v1/chat/completions", json=payload, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.json()["choices"][0]["message"]["content"]

async def generate_audio_async(text, voice_id, filename):
    communicate = edge_tts.Communicate(text, voice_id)
    await communicate.save(filename)

# --- Background Threads ---
def run_video_generation_pipeline(storyboard_data, voice_name, project_id):
    global app_state
    temp_dir = f"{VIDEO_TEMP_DIR}/project_{project_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    os.makedirs(temp_dir, exist_ok=True)
    video_clips = []
    
    try:
        v_id = VOICE_MAP.get(voice_name, "en-US-AndrewNeural")
        for idx, item in enumerate(storyboard_data):
            audio_path = f"{temp_dir}/audio_{idx}.mp3"
            video_path = f"{temp_dir}/video_{idx}.mp4"
            
            # Simplified for integration - assumes valid URLs
            requests.get(item['video_url'], stream=True).raw
            with open(video_path, 'wb') as f:
                f.write(requests.get(item['video_url']).content)
                
            loop = asyncio.new_event_loop()
            loop.run_until_complete(generate_audio_async(item['text'], v_id, audio_path))
            
            audio = AudioFileClip(audio_path)
            video = VideoFileClip(video_path)
            video = video.subclip(0, min(video.duration, audio.duration)).set_audio(audio)
            video_clips.append(video)
        
        final = concatenate_videoclips(video_clips)
        output = f"static/Rendered_{project_id}.mp4"
        final.write_videofile(output, codec="libx264", audio_codec="aac")
        app_state["last_generated_video"] = output
    except Exception as e:
        logger.error(str(e))
    finally:
        app_state["is_processing"] = False

# --- Web Routes ---
@app.route('/')
def index():
    with get_db() as conn:
        projects = conn.cursor().execute("SELECT id, topic FROM project ORDER BY id DESC").fetchall()
    return render_template_string(HTML_TEMPLATE, projects=projects, voice_map=VOICE_MAP)

@app.route('/api/suggest_videos', methods=['POST'])
def suggest_videos():
    data = request.json
    text = data.get('text', '')
    url = f"https://api.pexels.com/videos/search?query={text[:50]}&per_page=4&orientation=landscape"
    res = requests.get(url, headers={"Authorization": PEXELS_API_KEY}).json()
    suggestions = [{"preview_image": v['image'], "download_url": v['video_files'][0]['link']} for v in res.get('videos', [])]
    return jsonify({"videos": suggestions})

@app.route('/api/merge_video', methods=['POST'])
def merge_video():
    data = request.json
    threading.Thread(target=run_video_generation_pipeline, args=(data['storyboard'], data['voice'], data['project_id']), daemon=True).start()
    return jsonify({"success": True})

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>AutoMovie Pro</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background: #050508; color: #f1f1f5; }
        .card { background: #0f1017; border: 1px solid #2a2c34; border-radius: 12px; }
        .nav-link { cursor: pointer; }
        #videoEditorSection { display: none; }
        .video-thumb { width: 100px; cursor: pointer; border: 2px solid #333; }
        .video-thumb:hover { border-color: #0d6efd; }
    </style>
</head>
<body>
<div class="container mt-5">
    <h1 class="text-center">🎬 AutoMovie Editor</h1>
    
    <ul class="nav nav-tabs my-4">
        <li class="nav-item"><a class="nav-link active" onclick="showTab('content')">Content</a></li>
        <li class="nav-item"><a class="nav-link" onclick="initVideoEditor()">Video Editor</a></li>
    </ul>

    <div id="contentSection" class="card p-4">
        <select id="projectSelector" class="form-select mb-3">
            <option value="">Select Project</option>
            {% for p in projects %}<option value="{{ p[0] }}">{{ p[1] }}</option>{% endfor %}
        </select>
        <div id="mainDisplay" class="p-3">Select a project to view.</div>
    </div>

    <div id="videoEditorSection" class="card p-4">
        <h3>Scene Storyboard</h3>
        <div id="sceneContainer"></div>
        <button class="btn btn-success mt-3" onclick="generateFinalVideo()">Generate Video</button>
    </div>
</div>

<script>
    let currentProjectId = null;
    let videoSelections = {};

    document.getElementById('projectSelector').addEventListener('change', (e) => {
        currentProjectId = e.target.value;
        if(currentProjectId) loadProject(currentProjectId);
    });

    async function loadProject(id) {
        const res = await fetch(`/api/get_project?id=${id}&view_mode=content`);
        const data = await res.json();
        document.getElementById('mainDisplay').innerText = data.content;
        // Load existing video selections from local storage
        videoSelections = JSON.parse(localStorage.getItem(`proj_${id}_videos`) || '{}');
    }

    function showTab(tab) {
        document.getElementById('contentSection').style.display = tab === 'content' ? 'block' : 'none';
        document.getElementById('videoEditorSection').style.display = tab === 'video' ? 'block' : 'none';
    }

    function initVideoEditor() {
        if(!currentProjectId) { alert('Select a project first'); return; }
        showTab('video');
        const content = document.getElementById('mainDisplay').innerText;
        const scenes = content.split('--- CHAPTER').filter(s => s.trim());
        const container = document.getElementById('sceneContainer');
        container.innerHTML = '';
        
        scenes.forEach((text, i) => {
            const div = document.createElement('div');
            div.className = 'border p-2 mb-2';
            div.innerHTML = `
                <p>Scene ${i+1}: ${text.substring(0, 50)}...</p>
                <div id="scene-${i}">
                    ${videoSelections[i] ? `<img src="${videoSelections[i].preview_image}" class="video-thumb"> <button onclick="searchVideos(${i})">Change</button>` : `<button onclick="searchVideos(${i})">Search Video</button>`}
                </div>
            `;
            container.appendChild(div);
        });
    }

    async function searchVideos(idx) {
        const text = document.getElementById('mainDisplay').innerText.split('--- CHAPTER')[idx+1];
        const res = await fetch('/api/suggest_videos', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({text})
        });
        const data = await res.json();
        const container = document.getElementById(`scene-${idx}`);
        container.innerHTML = data.videos.map(v => `
            <img src="${v.preview_image}" class="video-thumb" onclick="saveSelection(${idx}, ${JSON.stringify(v).replace(/"/g, '&quot;')})">
        `).join('');
    }

    function saveSelection(idx, videoData) {
        videoSelections[idx] = videoData;
        localStorage.setItem(`proj_${currentProjectId}_videos`, JSON.stringify(videoSelections));
        initVideoEditor(); // Reload UI
    }

    async function generateFinalVideo() {
        const storyboard = Object.keys(videoSelections).map(k => ({
            text: document.getElementById('mainDisplay').innerText.split('--- CHAPTER')[parseInt(k)+1],
            video_url: videoSelections[k].download_url
        }));
        
        await fetch('/api/merge_video', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({storyboard, project_id: currentProjectId, voice: 'US - Male (Andrew)'})
        });
        alert('Generation started!');
    }
</script>
</body>
</html>
"""
if __name__ == '__main__':
    # Render provides the port in an environment variable
    port = int(os.environ.get("PORT", 5000))
    # Host must be 0.0.0.0 to be accessible externally
    app.run(host="0.0.0.0", port=port)
