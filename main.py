import os
import sqlite3
import threading
import requests
import asyncio
import edge_tts
import re
import logging
from flask import Flask, render_template_string, request, jsonify, send_file
from docx import Document
from moviepy.editor import VideoFileClip, AudioFileClip, concatenate_videoclips, vfx

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.secret_key = "narrative_studio_pro_video_secret_key"

# --- Configuration ---
DB_NAME = "narrative_studio_pro.db"
OPENROUTER_API_KEY = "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"
MODEL = "openrouter/auto"

# Replace this placeholder with your real key from pexels.com
PEXELS_API_KEY = "PyTGGQZpVAuZrGtC9nBlmua7HjTaQFmNw26nvMAgO4RV2DnNqYxZmJdG" 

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
    "error_message": None,
    "error_type": None
}

def get_db():
    conn = sqlite3.connect(DB_NAME, check_same_thread=False)
    return conn

def init_db():
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("CREATE TABLE IF NOT EXISTS project (id INTEGER PRIMARY KEY, topic TEXT, outline TEXT)")
            cur.execute("CREATE TABLE IF NOT EXISTS chapters (id INTEGER PRIMARY KEY, project_id INTEGER, chapter_number INTEGER, content TEXT, summary TEXT)")
            conn.commit()
    except Exception as e:
        logger.error(f"Database initialization error: {str(e)}")

init_db()

def call_api(prompt, tone="Cinematic"):
    try:
        headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"}
        payload = {
            "model": MODEL, 
            "messages": [
                {"role": "system", "content": "Professional non-fiction book author. No markdown formatting. Standard paragraphs only."},
                {"role": "user", "content": prompt}
            ]
        }
        response = requests.post("https://openrouter.ai/api/v1/chat/completions", json=payload, headers=headers, timeout=360)
        if response.status_code != 200:
            raise Exception(f"OpenRouter Error ({response.status_code}): {response.text[:200]}")
        return response.json()["choices"][0]["message"]["content"]
    except requests.exceptions.Timeout:
        raise Exception("API request timed out. Please try again.")
    except requests.exceptions.ConnectionError:
        raise Exception("Network connection error. Check your internet connection.")
    except Exception as e:
        logger.error(f"API call error: {str(e)}")
        raise

async def generate_audio_async(text, voice_id, filename):
    try:
        if not text or len(text.strip()) == 0:
            raise Exception("Text cannot be empty for audio generation")
        communicate = edge_tts.Communicate(text, voice_id)
        await communicate.save(filename)
    except Exception as e:
        logger.error(f"Audio generation error: {str(e)}")
        raise

def run_async_in_thread(coro):
    """Helper to safely run asyncio from a worker thread"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    except Exception as e:
        logger.error(f"Async error: {str(e)}")
        raise
    finally:
        loop.close()

# --- Background Worker Pipelines ---
def run_outline_logic(topic, tone):
    global app_state
    try:
        if not topic or len(topic.strip()) == 0:
            raise Exception("Topic cannot be empty")
        
        prompt = (
            f"Create a 10-chapter table of content for a {tone} podcast: '{topic}'.\n"
            "CRITICAL: For EACH chapter, provide exactly 2 specific sub-beats/subheadings starting with a hyphen (-).\n"
            "Format: Chapter X: [Chapter Title]\n- Sub-beat 1\n- Sub-beat 2...\n- Sub-beat 8\n"
            "Do NOT use markdown (* or #). Standard descriptive ebook format only."
        )
        outline = call_api(prompt, tone)
        
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO project (topic, outline) VALUES (?, ?)", (topic, outline))
            conn.commit()
            project_id = cur.lastrowid
        
        app_state["status_text"] = "Ultra-Detailed Outline Crafted."
        app_state["current_project_id"] = project_id
        app_state["error_message"] = None
        app_state["error_type"] = None
    except Exception as e:
        error_msg = str(e)
        logger.error(f"Outline generation error: {error_msg}")
        app_state["status_text"] = f"Outline Setup Failed"
        app_state["error_message"] = error_msg
        app_state["error_type"] = "outline_error"
    finally:
        app_state["is_processing"] = False

def run_chapter_logic(project_id, tone):
    global app_state
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT topic, outline FROM project WHERE id=?", (project_id,))
            row = cur.fetchone()
        
        if not row:
            raise Exception(f"Project with ID {project_id} not found in database")
        
        topic, outline = row
        
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT MAX(chapter_number) FROM chapters WHERE project_id=?", (project_id,))
            next_ch = (cur.fetchone()[0] or 0) + 1
            
        pattern = rf"Chapter {next_ch}:(.*?)(?=Chapter {next_ch + 1}:|$)"
        match = re.search(pattern, outline, re.DOTALL | re.IGNORECASE)
        if not match:
            raise Exception(f"Chapter {next_ch} structure not found. Ensure outline is properly formatted with 'Chapter X:' headers.")

        subheadings = [s.strip() for s in match.group(1).split('\n') if s.strip().startswith('-')]
        if not subheadings:
            raise Exception(f"No subheadings found for Chapter {next_ch}. Chapter must have sub-beats starting with '-'.")

        chapter_full_text = ""
        current_context = "This is the very beginning of the chapter."

        for idx, sub in enumerate(subheadings):
            app_state["status_text"] = f"Writing Section {idx+1}/{len(subheadings)}..."
            chunk_prompt = (
                f"Book: {topic}. Chapter: {next_ch}. Current Sub-Beat: {sub}.\n"
                f"Narrative Status: {current_context}\n"
                f"Write a 500-word, descriptive truth for this specific part of the story. "
            )
            section_text = call_api(chunk_prompt, tone)
            chapter_full_text += f"\n\n{section_text}"
            current_context = call_api(f"Summarize the location and immediate concept state: {section_text[:1500]}", tone)

        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO chapters (project_id, chapter_number, content, summary) VALUES (?,?,?,?)", 
                        (project_id, next_ch, chapter_full_text.strip(), current_context))
            conn.commit()
        
        app_state["status_text"] = f"Chapter {next_ch} Generation Complete."
        app_state["error_message"] = None
        app_state["error_type"] = None
    except Exception as e:
        error_msg = str(e)
        logger.error(f"Chapter writing error: {error_msg}")
        app_state["status_text"] = f"Chapter Writing Failed"
        app_state["error_message"] = error_msg
        app_state["error_type"] = "chapter_error"
    finally:
        app_state["is_processing"] = False

def run_tts_logic(text, voice_name, project_id, view_mode):
    global app_state
    try:
        if not text or len(text.strip()) == 0:
            raise Exception("Text cannot be empty for audio generation")
        
        v_id = VOICE_MAP.get(voice_name, "en-US-AndrewNeural")
        filename = f"static/Story_{project_id}_Ch{view_mode}.mp3"
        os.makedirs("static", exist_ok=True)
        
        run_async_in_thread(generate_audio_async(text, v_id, filename))
        app_state["status_text"] = f"Audio Exported Successfully!"
        app_state["last_generated_audio"] = filename
        app_state["error_message"] = None
        app_state["error_type"] = None
    except Exception as e:
        error_msg = str(e)
        logger.error(f"Audio export error: {error_msg}")
        app_state["status_text"] = f"Audio Export Failed"
        app_state["error_message"] = error_msg
        app_state["error_type"] = "audio_error"
    finally:
        app_state["is_processing"] = False

def run_video_generation_pipeline(storyboard_data, voice_name, project_id):
    global app_state
    try:
        if not storyboard_data or len(storyboard_data) == 0:
            raise Exception("Storyboard cannot be empty")
        
        os.makedirs("static/temp", exist_ok=True)
        v_id = VOICE_MAP.get(voice_name, "en-US-AndrewNeural")
        video_clips = []

        for idx, item in enumerate(storyboard_data):
            paragraph_text = item.get('text', '').strip()
            video_url = item.get('video_url')

            if not paragraph_text or not video_url:
                continue

            app_state["status_text"] = f"Compiling segment {idx + 1}/{len(storyboard_data)}..."
            audio_path = f"static/temp/audio_{project_id}_{idx}.mp3"
            
            try:
                run_async_in_thread(generate_audio_async(paragraph_text, v_id, audio_path))
            except Exception as e:
                raise Exception(f"Failed to generate audio for segment {idx + 1}: {str(e)}")

            video_path = f"static/temp/video_{project_id}_{idx}.mp4"
            try:
                v_res = requests.get(video_url, stream=True, timeout=30)
                v_res.raise_for_status()
                with open(video_path, 'wb') as f:
                    for chunk in v_res.iter_content(chunk_size=1024*1024):
                        if chunk: f.write(chunk)
            except Exception as e:
                raise Exception(f"Failed to download video for segment {idx + 1}: {str(e)}")

            try:
                audio_clip = AudioFileClip(audio_path)
                video_clip = VideoFileClip(video_path)

                if video_clip.duration < audio_clip.duration:
                    video_clip = video_clip.fx(vfx.loop, duration=audio_clip.duration)
                else:
                    video_clip = video_clip.subclip(0, audio_clip.duration)

                video_clip = video_clip.set_audio(audio_clip)
                video_clips.append(video_clip)
            except Exception as e:
                raise Exception(f"Failed to process video segment {idx + 1}: {str(e)}")

        if video_clips:
            try:
                app_state["status_text"] = "Rendering structural timeline composition..."
                final_timeline = concatenate_videoclips(video_clips, method="compose")
                output_filename = f"static/Rendered_Project_{project_id}.mp4"
                
                final_timeline.write_videofile(output_filename, fps=24, codec="libx264", audio_codec="aac", verbose=False, logger=None)
                
                for clip in video_clips:
                    clip.close()
                final_timeline.close()

                app_state["status_text"] = f"Video Production Complete!"
                app_state["last_generated_video"] = output_filename
                app_state["error_message"] = None
                app_state["error_type"] = None
            except Exception as e:
                raise Exception(f"Failed to render final video: {str(e)}")
        else:
            raise Exception("No valid video clips were processed. Ensure all segments have valid video URLs.")
    except Exception as e:
        error_msg = str(e)
        logger.error(f"Video generation error: {error_msg}")
        app_state["status_text"] = f"Video Generation Failed"
        app_state["error_message"] = error_msg
        app_state["error_type"] = "video_error"
    finally:
        app_state["is_processing"] = False

# --- API Routing Endpoints ---
@app.route('/')
def index():
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, topic FROM project ORDER BY id DESC")
            projects = cur.fetchall()
        return render_template_string(HTML_TEMPLATE, projects=projects, voice_map=VOICE_MAP)
    except Exception as e:
        logger.error(f"Index route error: {str(e)}")
        return f"Error loading page: {str(e)}", 500

@app.route('/api/get_project', methods=['GET'])
def get_project():
    try:
        project_id = request.args.get('id')
        view_mode = request.args.get('view_mode', 'outline')
        if not project_id: 
            return jsonify({"content": "", "topic": ""})
            
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT topic, outline FROM project WHERE id=?", (project_id,))
            p_row = cur.fetchone()
            if not p_row: 
                return jsonify({"content": "", "topic": "", "error": "Project not found"})
            topic, outline = p_row
            
            if view_mode == 'outline':
                return jsonify({"content": outline, "topic": topic})
            else:
                cur.execute("SELECT chapter_number, content FROM chapters WHERE project_id=? ORDER BY chapter_number", (project_id,))
                rows = cur.fetchall()
                content = "\n\n".join([f"--- CHAPTER {ch} ---\n{cnt}" for ch, cnt in rows]) if rows else ""
                return jsonify({"content": content, "topic": topic})
    except Exception as e:
        logger.error(f"Get project error: {str(e)}")
        return jsonify({"error": str(e), "content": "", "topic": ""}), 500

@app.route('/api/suggest_videos', methods=['POST'])
def suggest_videos():
    try:
        if PEXELS_API_KEY == "YOUR_PEXELS_FREE_API_KEY" or not PEXELS_API_KEY:
            return jsonify({"error": "Pexels API key not configured. Please set PEXELS_API_KEY environment variable."}), 400
            
        data = request.json
        paragraph = data.get('text', '').strip()
        if not paragraph: 
            return jsonify({"videos": []})

        kw_prompt = f"Extract exactly 2 precise search keywords representing visual concepts for stock video search from this paragraph. Separate keywords with a space only. Output nothing else: [...]"
        search_query = call_api(kw_prompt).strip().replace('"', '')

        headers = {"Authorization": PEXELS_API_KEY}
        url = f"https://api.pexels.com/videos/search?query={search_query}&per_page=4&orientation=landscape"
        res = requests.get(url, headers=headers, timeout=10).json()
        
        if res.get('error'):
            return jsonify({"error": f"Pexels API error: {res.get('error')}", "videos": []}), 400
        
        suggestions = []
        for v in res.get('videos', []):
            files = sorted(v.get('video_files', []), key=lambda x: x.get('width', 0))
            if files:
                suggestions.append({
                    "id": v['id'],
                    "preview_image": v['image'],
                    "download_url": files[0]['link']
                })
        return jsonify({"videos": suggestions, "keyword_used": search_query})
    except Exception as e:
        error_msg = str(e)
        logger.error(f"Suggest videos error: {error_msg}")
        return jsonify({"videos": [], "error": error_msg}), 500

@app.route('/api/merge_video', methods=['POST'])
def merge_video():
    global app_state
    try:
        if app_state["is_processing"]: 
            return jsonify({"error": "System is already processing. Please wait."}), 400
        data = request.json
        storyboard_data = data.get('storyboard', [])
        voice = data.get('voice')
        project_id = data.get('project_id')

        if not storyboard_data or not project_id:
            return jsonify({"error": "Storyboard data and project ID are required"}), 400
        if not voice:
            return jsonify({"error": "Voice selection is required"}), 400

        app_state["is_processing"] = True
        app_state["last_generated_video"] = None
        app_state["status_text"] = "Initializing render matrix engine..."
        threading.Thread(target=run_video_generation_pipeline, args=(storyboard_data, voice, project_id), daemon=True).start()
        return jsonify({"success": True})
    except Exception as e:
        logger.error(f"Merge video error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/api/status', methods=['GET'])
def get_status(): 
    return jsonify(app_state)

# Ping endpoint for diagnostics
@app.route('/ping', methods=['GET'])
def ping():
    try:
        return jsonify({
            "status": "ok",
            "message": "pong",
            "is_processing": app_state.get("is_processing", False),
            "status_text": app_state.get("status_text", "")
        })
    except Exception as e:
        logger.error(f"Ping error: {str(e)}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/build_outline', methods=['POST'])
def build_outline():
    global app_state
    try:
        if app_state["is_processing"]: 
            return jsonify({"error": "System is already processing. Please wait."}), 400
        data = request.json
        topic, tone = data.get('topic', '').strip(), data.get('tone', 'Cinematic')
        if not topic: 
            return jsonify({"error": "Topic parameter is required"}), 400
        app_state["is_processing"] = True
        app_state["status_text"] = "Mapping 8-Beat Structural Outlines..."
        threading.Thread(target=run_outline_logic, args=(topic, tone), daemon=True).start()
        return jsonify({"success": True})
    except Exception as e:
        logger.error(f"Build outline error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/api/write_chapter', methods=['POST'])
def write_chapter():
    global app_state
    try:
        if app_state["is_processing"]: 
            return jsonify({"error": "System is already processing. Please wait."}), 400
        data = request.json
        project_id, tone = data.get('project_id'), data.get('tone', 'Cinematic')
        if not project_id: 
            return jsonify({"error": "Project ID is required"}), 400
        app_state["is_processing"] = True
        app_state["status_text"] = "Writing sequential chapter narrative blocks..."
        threading.Thread(target=run_chapter_logic, args=(project_id, tone), daemon=True).start()
        return jsonify({"success": True})
    except Exception as e:
        logger.error(f"Write chapter error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/api/export_audio', methods=['POST'])
def export_audio():
    global app_state
    try:
        if app_state["is_processing"]: 
            return jsonify({"error": "System is already processing. Please wait."}), 400
        data = request.json
        text, voice, project_id, view_mode = data.get('text', '').strip(), data.get('voice'), data.get('project_id'), data.get('view_mode', 'outline')
        if not text or not project_id: 
            return jsonify({"error": "Text and project ID are required"}), 400
        if not voice:
            return jsonify({"error": "Voice selection is required"}), 400
        app_state["is_processing"] = True
        app_state["status_text"] = "Rendering High-Fidelity Master Audio..."
        threading.Thread(target=run_tts_logic, args=(text, voice, project_id, view_mode), daemon=True).start()
        return jsonify({"success": True})
    except Exception as e:
        logger.error(f"Export audio error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/download/docx/<int:project_id>')
def download_docx(project_id):
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT topic FROM project WHERE id=?", (project_id,))
            result = cur.fetchone()
            if not result:
                return jsonify({"error": "Project not found"}), 404
            topic = result[0]
            doc = Document()
            doc.add_heading(topic, 0)
            cur.execute("SELECT chapter_number, content FROM chapters WHERE project_id=? ORDER BY chapter_number", (project_id,))
            for num, content in cur.fetchall():
                doc.add_heading(f"Chapter {num}", level=1)
                doc.add_paragraph(content)
        name = f"{topic[:20].replace(' ', '_')}.docx"
        path = os.path.join("static", name)
        os.makedirs("static", exist_ok=True)
        doc.save(path)
        return send_file(path, as_attachment=True)
    except Exception as e:
        logger.error(f"Download docx error: {str(e)}")
        return jsonify({"error": f"Failed to generate document: {str(e)}"}), 500

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Narrative Memory Studio Pro</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background-color: #050508; color: #f1f1f5; font-family: sans-serif; }
        .container { max-width: 1000px; margin-top: 20px; }
        .card { background-color: #0f1017; border: 1px solid #1a1c24; }
        .header-title { color: #80b3ff; font-weight: bold; }
        .form-control, .form-select { background-color: #0a0a0f; border: 1px solid #222530; color: #fff; }
        .main-display { background-color: rgba(0,0,0,0.4); color: #f1f1f1; font-family: monospace; font-size: 14px; min-height: 350px; }
        .status-bar { font-size: 13px; color: #b0b0b5; background-color: #0b0c10; padding: 8px 12px; border-radius: 4px; border-left: 4px solid #ff8000; }
        .status-bar.error { border-left-color: #ff3333; color: #ff6666; }
        .error-alert { background-color: #1a0a0a; border: 1px solid #662222; color: #ff6666; padding: 12px; border-radius: 4px; margin-bottom: 12px; display: none; }
        .error-alert.show { display: block; }
        .error-alert-title { font-weight: bold; margin-bottom: 6px; }
        .error-alert-message { font-size: 12px; word-break: break-word; }
        .paragraph-block { border-left: 3px solid #336699; padding-left: 10px; margin-bottom: 20px; background: #131520; padding: 15px; border-radius: 5px; }
        .video-preview-card { cursor: pointer; border: 2px solid transparent; transition: all 0.2s; }
        .video-preview-card.selected { border-color: #1a9966; transform: scale(1.03); }
    </style>
</head>
<body>
<div class="container pb-5">
    <div class="d-flex justify-content-between align-items-center my-3"><h2 class="header-title">NARRATIVE MEMORY STUDIO PRO</h2><span id="serverPing" class="badge bg-secondary">Server: unknown</span></div>
    
    <div class="error-alert" id="errorAlert">
        <div class="error-alert-title" id="errorAlertTitle">Error</div>
        <div class="error-alert-message" id="errorAlertMessage"></div>
    </div>
    
    <div class="card p-3 mb-3">
        <div class="row g-2">
            <div class="col-md-9"><select id="projectSelector" class="form-select" onchange="loadProject()"><option value="">Select Story/Podcast</option>{% for p in projects %}<option value="{{ p[0] }}">{{ p[1] }}</option>{% endfor %}</select></div>
            <div class="col-md-3"><button class="btn btn-primary w-100" style="background-color: #336699;" onclick="clearForNew()">New</button></div>
        </div>
    </div>

    <div class="card p-3 mb-3">
        <div class="row g-2 mb-2">
            <div class="col-md-8"><input type="text" id="topicInput" class="form-control" placeholder="Main Theme or Book Title..."></div>
            <div class="col-md-4"><select id="toneSpinner" class="form-select"><option value="Cinematic">Cinematic</option><option value="Business">Business</option><option value="Academic">Academic</option><option value="Suspenseful">Suspenseful</option><option value="Inspirational">Inspirational</option></select></div>
        </div>
        <div class="row g-2 mb-2">
            <div class="col-md-6"><button id="btnOutline" class="btn w-100 text-white" style="background-color: #6633cc;" onclick="buildOutline()">1. Build Outline</button></div>
            <div class="col-md-6"><button id="btnChapter" class="btn w-100 text-white" style="background-color: #1a9966;" onclick="writeChapter()">2. Write Chapter</button></div>
        </div>
        <div class="row g-2">
            <div class="col-md-6"><select id="voiceSelector" class="form-select">{% for name in voice_map.keys() %}<option value="{{ name }}">{{ name }}</option>{% endfor %}</select></div>
            <div class="col-md-6"><button id="btnTts" class="btn w-100 text-white fw-bold" style="background-color: #ff8000;" onclick="exportAudio()">EXPORT AUDIO</button></div>
        </div>
    </div>

    <div class="card p-3 mb-2">
        <div class="d-flex justify-content-between align-items-center mb-2">
            <div class="btn-group">
                <button id="btnViewOutline" class="btn btn-sm btn-outline-secondary text-white active" onclick="setViewMode('outline')">Outline View</button>
                <button id="btnViewContent" class="btn btn-sm btn-outline-secondary text-white" onclick="setViewMode('content')">Content View</button>
                <button id="btnViewVideo" class="btn btn-sm btn-outline-info text-white" onclick="setViewMode('video')">Video Production View</button>
            </div>
            <button id="btnDocx" class="btn btn-sm btn-secondary" onclick="exportDocx()">Save DOCX</button>
        </div>
        
        <div id="statusBar" class="status-bar mb-2">Ready.</div>
        <div id="mediaDownloadContainer" class="mb-2"></div>
        
        <div id="standardTextContainer">
            <textarea id="mainDisplay" class="form-control main-display"></textarea>
        </div>

        <div id="videoStudioContainer" class="d-none">
            <div class="d-flex justify-content-between my-2">
                <h5>Paragraph Scene Selector</h5>
                <button id="btnRenderVideo" class="btn btn-success fw-bold" onclick="compileFinalVideo()">Merge Audio & Video to MP4</button>
            </div>
            <div id="storyboardTrack"></div>
        </div>
    </div>
</div>

<script>
    let currentProjectId = null;
    let currentViewMode = 'outline';
    let isProcessing = false;
    let localParagraphs = [];

    function showError(title, message) {
        const errorAlert = document.getElementById('errorAlert');
        const errorTitle = document.getElementById('errorAlertTitle');
        const errorMessage = document.getElementById('errorAlertMessage');
        
        errorTitle.innerText = title;
        errorMessage.innerText = message;
        errorAlert.classList.add('show');
        
        // Auto-hide after 8 seconds
        setTimeout(() => {
            errorAlert.classList.remove('show');
        }, 8000);
    }

    function clearError() {
        const errorAlert = document.getElementById('errorAlert');
        errorAlert.classList.remove('show');
    }

    function checkPing() {
        fetch('/ping')
            .then(res => res.json())
            .then(data => {
                const pingEl = document.getElementById('serverPing');
                if(data.status === 'ok') {
                    pingEl.innerText = 'Server: Online';
                    pingEl.className = 'badge bg-success';
                } else {
                    pingEl.innerText = 'Server: Error';
                    pingEl.className = 'badge bg-danger';
                    showError('Ping Error', data.message || 'Unknown ping error');
                }
            })
            .catch(err => {
                const pingEl = document.getElementById('serverPing');
                pingEl.innerText = 'Server: Offline';
                pingEl.className = 'badge bg-danger';
                showError('Ping Error', err.message);
            });
    }

    function loadProject() {
        const selector = document.getElementById('projectSelector');
        currentProjectId = selector.value;
        if(!currentProjectId) {
            document.getElementById('mainDisplay').value = "";
            return;
        }
        
        fetch(`/api/get_project?id=${currentProjectId}&view_mode=${currentViewMode}`)
            .then(res => res.json())
            .then(data => {
                if(data.error) {
                    showError("Load Error", data.error);
                    return;
                }
                clearError();
                document.getElementById('topicInput').value = data.topic || "";
                document.getElementById('mainDisplay').value = data.content || "";
                
                if(currentViewMode === 'video') {
                    buildStoryboardTrack(data.content);
                }
            }).catch(err => {
                showError("Connection Error", "Failed to connect to server: " + err.message);
            });
    }

    function clearForNew() {
        currentProjectId = null;
        document.getElementById('projectSelector').value = "";
        document.getElementById('topicInput').value = "";
        document.getElementById('mainDisplay').value = "";
        document.getElementById('statusBar').innerText = "Ready for new project.";
        document.getElementById('statusBar').classList.remove('error');
        document.getElementById('mediaDownloadContainer').innerHTML = "";
        document.getElementById('storyboardTrack').innerHTML = "";
        clearError();
    }

    function setViewMode(mode) {
        currentViewMode = mode;
        document.getElementById('btnViewOutline').classList.toggle('active', mode === 'outline');
        document.getElementById('btnViewContent').classList.toggle('active', mode === 'content');
        document.getElementById('btnViewVideo').classList.toggle('active', mode === 'video');
        
        if (mode === 'video') {
            document.getElementById('standardTextContainer').classList.add('d-none');
            document.getElementById('videoStudioContainer').classList.remove('d-none');
            currentViewMode = 'content'; 
            
            const selector = document.getElementById('projectSelector');
            currentProjectId = selector.value;
            if(!currentProjectId) {
                buildStoryboardTrack("");
                currentViewMode = 'video';
                return;
            }
            
            fetch(`/api/get_project?id=${currentProjectId}&view_mode=content`)
                .then(res => res.json())
                .then(data => {
                    if(data.error) {
                        showError("Load Error", data.error);
                        return;
                    }
                    currentViewMode = 'video';
                    buildStoryboardTrack(data.content);
                });
        } else {
            document.getElementById('standardTextContainer').classList.remove('d-none');
            document.getElementById('videoStudioContainer').classList.add('d-none');
            loadProject();
        }
    }

    function buildStoryboardTrack(rawText) {
        const track = document.getElementById('storyboardTrack');
        track.innerHTML = "";
        
        if(!rawText || rawText.trim().length === 0) {
            track.innerHTML = "<div class='text-muted p-3 text-center'>Write a chapter under Content View first to segment text tracks.</div>";
            return;
        }
        
        localParagraphs = rawText.split('\n\n')
            .map(p => p.trim())
            .filter(p => p.length > 10 && !p.startsWith('---'));

        if(localParagraphs.length === 0) {
            track.innerHTML = "<div class='text-muted p-3 text-center'>Write a chapter under Content View first to segment text tracks.</div>";
            return;
        }

        localParagraphs.forEach((para, index) => {
            const block = document.createElement('div');
            block.className = "paragraph-block";
            block.innerHTML = `
                <p class="mb-2 text-light"><strong>Scene ${index+1}:</strong> ${para}</p>
                <button class="btn btn-sm btn-outline-warning mb-2" onclick="fetchVideoSuggestions(${index}, this)">Suggest Relevant Videos</button>
                <div id="suggestions_${index}" class="row g-2 my-1"></div>
            `;
            track.appendChild(block);
        });
    }

    function fetchVideoSuggestions(index, buttonEl) {
        buttonEl.disabled = true;
        buttonEl.innerText = "Searching Pexels...";
        const paraText = localParagraphs[index];
        const container = document.getElementById(`suggestions_${index}`);
        container.innerHTML = "<div class='text-info small px-2'>Extracting context metrics...</div>";

        fetch('/api/suggest_videos', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ text: paraText })
        })
        .then(res => res.json())
        .then(data => {
            if(data.error) {
                buttonEl.innerText = "Search Blocked";
                container.innerHTML = `<div class='text-danger small px-2'>Error: ${data.error}</div>`;
                buttonEl.disabled = false;
                return;
            }
            buttonEl.innerText = `Matched Concept: [${data.keyword_used || 'General'}]`;
            container.innerHTML = "";
            if(!data.videos || data.videos.length === 0) {
                container.innerHTML = "<div class='text-danger small px-2'>No clips discovered. Check target parameters.</div>";
                buttonEl.disabled = false;
                return;
            }
            data.videos.forEach(vid => {
                const col = document.createElement('div');
                col.className = "col-3";
                col.innerHTML = `
                    <div class="card bg-dark video-preview-card text-center" data-url="${vid.download_url}" onclick="selectVideoClip(${index}, this)">
                        <img src="${vid.preview_image}" class="card-img-top" style="height: 100px; object-fit: cover;">
                        <span class="badge bg-secondary position-absolute top-0 start-0 m-1">ID: ${vid.id}</span>
                        <div class="p-1"><span class="small text-muted">Select Clip</span></div>
                    </div>
                `;
                container.appendChild(col);
            });
            buttonEl.disabled = false;
        }).catch(err => {
            buttonEl.innerText = "Server Error";
            container.innerHTML = `<div class='text-danger small px-2'>Error: ${err.message}</div>`;
            buttonEl.disabled = false;
        });
    }

    function selectVideoClip(sceneIndex, element) {
        const parent = document.getElementById(`suggestions_${sceneIndex}`);
        parent.querySelectorAll('.video-preview-card').forEach(c => c.classList.remove('selected'));
        element.classList.add('selected');
    }

    function compileFinalVideo() {
        if(!currentProjectId) {
            showError("Missing Project", "Select an active project workspace!");
            return;
        }
        
        const storyboardArray = [];
        const blocks = document.querySelectorAll('.paragraph-block');
        
        for(let i=0; i<blocks.length; i++) {
            const selectedClip = blocks[i].querySelector('.video-preview-card.selected');
            if(!selectedClip) {
                showError("Missing Video", `Select a video asset for Scene ${i+1} prior to compiling execution tracks.`);
                return;
            }
            storyboardArray.push({
                text: localParagraphs[i],
                video_url: selectedClip.getAttribute('data-url')
            });
        }

        const voice = document.getElementById('voiceSelector').value;
        
        fetch('/api/merge_video', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ storyboard: storyboardArray, voice: voice, project_id: currentProjectId })
        })
        .then(res => res.json())
        .then(data => {
            if(data.error) {
                showError("Video Merge Error", data.error);
                return;
            }
            pollStatus();
        })
        .catch(err => showError("Request Error", err.message));
    }

    function buildOutline() {
        const topic = document.getElementById('topicInput').value;
        const tone = document.getElementById('toneSpinner').value;
        if(!topic.trim()) {
            showError("Missing Topic", "Enter a theme or project title first.");
            return;
        }
        clearError();
        fetch('/api/build_outline', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ topic, tone })
        })
        .then(res => res.json())
        .then(data => {
            if(data.error) showError("Outline Error", data.error);
            else pollStatus();
        })
        .catch(err => showError("Request Error", err.message));
    }

    function writeChapter() {
        if(!currentProjectId) {
            showError("Missing Project", "Select or generate an active project workspace first.");
            return;
        }
        const tone = document.getElementById('toneSpinner').value;
        clearError();
        fetch('/api/write_chapter', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ project_id: currentProjectId, tone })
        })
        .then(res => res.json())
        .then(data => {
            if(data.error) showError("Chapter Error", data.error);
            else pollStatus();
        })
        .catch(err => showError("Request Error", err.message));
    }

    function exportAudio() {
        if(!currentProjectId) {
            showError("Missing Project", "No active project workspace loaded.");
            return;
        }
        const text = document.getElementById('mainDisplay').value;
        const voice = document.getElementById('voiceSelector').value;
        if(!text.trim()) {
            showError("Empty Text", "Workspace container canvas is empty.");
            return;
        }
        clearError();
        fetch('/api/export_audio', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ text, voice, project_id: currentProjectId, view_mode: currentViewMode })
        })
        .then(res => res.json())
        .then(data => {
            if(data.error) showError("Audio Error", data.error);
            else pollStatus();
        })
        .catch(err => showError("Request Error", err.message));
    }

    function exportDocx() {
        if(!currentProjectId) {
            showError("Missing Project", "No active project workspace loaded.");
            return;
        }
        clearError();
        window.location.href = `/download/docx/${currentProjectId}`;
    }

    function pollStatus() {
        fetch('/api/status')
            .then(res => res.json())
            .then(state => {
                isProcessing = state.is_processing;
                const statusBar = document.getElementById('statusBar');
                statusBar.innerText = state.status_text;
                
                // Show error if present
                if(state.error_message) {
                    statusBar.classList.add('error');
                    showError("Processing Error", state.error_message);
                } else {
                    statusBar.classList.remove('error');
                }
                
                document.getElementById('btnOutline').disabled = isProcessing;
                document.getElementById('btnChapter').disabled = isProcessing;
                document.getElementById('btnTts').disabled = isProcessing;
                document.getElementById('btnRenderVideo').disabled = isProcessing;
                
                if (state.current_project_id && currentProjectId !== state.current_project_id) {
                    currentProjectId = state.current_project_id;
                    refreshProjectDropdown();
                }
                
                let downloadHtml = "";
                if (state.last_generated_audio) {
                    downloadHtml += `<a href="/${state.last_generated_audio}" class="btn btn-sm btn-success text-white me-2" download>⬇ Download MP3</a>`;
                }
                if (state.last_generated_video) {
                    downloadHtml += `<a href="/${state.last_generated_video}" class="btn btn-sm btn-info text-white" download>⬇ Download Finished MP4 Video</a>`;
                }
                document.getElementById('mediaDownloadContainer').innerHTML = downloadHtml;

                if (isProcessing) {
                    setTimeout(pollStatus, 1500);
                } else {
                    if(currentProjectId && currentViewMode !== 'video') loadProject();
                }
            })
            .catch(err => showError("Status Error", "Failed to get status: " + err.message));
    }

    function refreshProjectDropdown() {
        fetch('/')
            .then(res => res.text())
            .then(html => {
                const parser = new DOMParser();
                const doc = parser.parseFromString(html, 'text/html');
                const newSelect = doc.getElementById('projectSelector');
                document.getElementById('projectSelector').innerHTML = newSelect.innerHTML;
                document.getElementById('projectSelector').value = currentProjectId;
            })
            .catch(err => showError("Refresh Error", "Failed to refresh projects: " + err.message));
    }

    // Run a quick ping check when the page loads
    window.addEventListener('load', () => {
        checkPing();
    });
</script>
</body>
</html>
""",
  