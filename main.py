import os
import sqlite3
import threading
import requests
import asyncio
import edge_tts
import re
import shutil
import gc  # <--- CRITICAL: Import garbage collection tools
from flask import Flask, render_template_string, request, jsonify, send_file
from docx import Document
from moviepy import VideoFileClip, AudioFileClip, concatenate_videoclips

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

app_state = {
    "is_processing": False,
    "status_text": "Ready.",
    "last_generated_audio": None,
    "last_generated_video": None
}

def get_db():
    conn = sqlite3.connect(DB_NAME, check_same_thread=False)
    return conn

def init_db():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS project (id INTEGER PRIMARY KEY, topic TEXT, outline TEXT)")
        cur.execute("CREATE TABLE IF NOT EXISTS chapters (id INTEGER PRIMARY KEY, project_id INTEGER, chapter_number INTEGER, content TEXT, summary TEXT)")
        conn.commit()

init_db()

# --- Core Helper Logics ---
def call_api(prompt, tone="Cinematic", timeout=60):
    """Network-hardened API call architecture with fallback handling"""
    try:
        headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"}
        payload = {
            "model": MODEL, 
            "messages": [
                {"role": "system", "content": "Professional non-fiction book author. No markdown formatting. Standard paragraphs only."},
                {"role": "user", "content": prompt}
            ]
        }
        response = requests.post("https://openrouter.ai/api/v1/chat/completions", json=payload, headers=headers, timeout=timeout)
        if response.status_code == 200:
            res_json = response.json()
            if "choices" in res_json and len(res_json["choices"]) > 0:
                return res_json["choices"][0]["message"]["content"]
        return "Error: Invalid API Response Structure"
    except Exception as e:
        return f"Error: {str(e)}"

# --- Async TTS Worker ---
async def generate_audio_async(text, voice_id, filename):
    communicate = edge_tts.Communicate(text, voice_id)
    await communicate.save(filename)

# --- Background Threads ---
def run_outline_logic(topic, tone):
    global app_state
    try:
        prompt = (
            f"Create a 10-chapter table of content for a {tone} podcast: '{topic}'.\n"
            "CRITICAL: For EACH chapter, provide exactly 2 specific sub-beats/subheadings starting with a hyphen (-).\n"
            "Format: Chapter X: [Chapter Title]\n- Sub-beat 1\n- Sub-beat 2...\n- Sub-beat 8\n"
            "Do NOT use markdown (* or #). Standard descriptive ebook format only."
        )
        outline = call_api(prompt, tone, timeout=120)
        if "Error:" in outline:
            raise Exception(outline)
            
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO project (topic, outline) VALUES (?, ?)", (topic, outline))
            conn.commit()
            project_id = cur.lastrowid
        app_state["status_text"] = "Ultra-Detailed Outline Crafted."
        app_state["current_project_id"] = project_id
    except Exception as e:
        app_state["status_text"] = f"Outline Error: {e}"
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
            app_state["status_text"] = "Project missing."
            app_state["is_processing"] = False
            return
        topic, outline = row
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT MAX(chapter_number) FROM chapters WHERE project_id=?", (project_id,))
            next_ch = (cur.fetchone()[0] or 0) + 1
            
        pattern = rf"Chapter {next_ch}:(.*?)(?=Chapter {next_ch + 1}:|$)"
        match = re.search(pattern, outline, re.DOTALL | re.IGNORECASE)
        if not match:
            app_state["status_text"] = f"Chapter {next_ch} not found in outline."
            app_state["is_processing"] = False
            return

        subheadings = [s.strip() for s in match.group(1).split('\n') if s.strip().startswith('-')]
        if not subheadings:
            app_state["status_text"] = "No subheadings found. Check outline format."
            app_state["is_processing"] = False
            return

        chapter_full_text = ""
        current_context = "This is the very beginning of the chapter."

        for idx, sub in enumerate(subheadings):
            app_state["status_text"] = f"Generating Ch {next_ch} - Part {idx+1}/{len(subheadings)}..."
            chunk_prompt = (
                f"Book: {topic}. Chapter: {next_ch}. Current Sub-Beat: {sub}.\n"
                f"Narrative Status: {current_context}\n"
                f"Write a 500-word, descriptive truth for this specific part of the story. "
            )
            section_text = call_api(chunk_prompt, tone, timeout=180)
            if "Error:" in section_text:
                continue
            chapter_full_text += f"\n\n{section_text}"
            current_context = call_api(f"Summarize the character's exact location and immediate concept state after this: {section_text[:1500]}", tone, timeout=60)

        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO chapters (project_id, chapter_number, content, summary) VALUES (?,?,?,?)", 
                        (project_id, next_ch, chapter_full_text.strip(), current_context))
            conn.commit()
        app_state["status_text"] = f"Ch {next_ch} Done."
    except Exception as e:
        app_state["status_text"] = f"Chapter Error: {e}"
    finally:
        app_state["is_processing"] = False

def run_tts_logic(text, voice_name, project_id, view_mode):
    global app_state
    try:
        v_id = VOICE_MAP.get(voice_name, "en-US-AndrewNeural")
        filename = f"static/Story_{project_id}_Ch{view_mode}.mp3"
        os.makedirs("static", exist_ok=True)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(generate_audio_async(text, v_id, filename))
        app_state["status_text"] = f"Audio Exported: {filename}"
        app_state["last_generated_audio"] = filename
    except Exception as e:
        app_state["status_text"] = f"Audio Error: {e}"
    finally:
        app_state["is_processing"] = False

def run_video_generation_pipeline(storyboard_data, voice_name, project_id):
    global app_state
    video_clips = []
    final_timeline = None
    temp_dir = f"static/temp/project_{project_id}"
    last_runtime_exception = "No items processed"
    
    try:
        os.makedirs(temp_dir, exist_ok=True)
        v_id = VOICE_MAP.get(voice_name, "en-US-AndrewNeural")
        valid_scenes = 0

        for idx, item in enumerate(storyboard_data):
            try:
                paragraph_text = item.get('text', '').strip()
                video_url = item.get('video_url')

                if not paragraph_text or not video_url:
                    continue

                app_state["status_text"] = f"Processing scene {idx + 1}/{len(storyboard_data)}..."

                # 1. Generate Voiceover Audio Chunk
                audio_path = f"{temp_dir}/audio_{idx}.mp3"
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop.run_until_complete(generate_audio_async(paragraph_text, v_id, audio_path))

                # 2. Download Selected Video Asset
                video_path = f"{temp_dir}/video_{idx}.mp4"
                v_res = requests.get(video_url, stream=True, timeout=30)
                v_res.raise_for_status()
                with open(video_path, 'wb') as f:
                    for chunk in v_res.iter_content(chunk_size=1024*1024):
                        if chunk: f.write(chunk)

                # 3. Load Into MoviePy Safely
                audio_clip = AudioFileClip(audio_path)
                video_clip = VideoFileClip(video_path)

                if video_clip.duration is None or video_clip.duration <= 0:
                    raise ValueError("Downloaded video container has invalid duration metadata.")

                # 4. Handle Cross-Version Trimming
                min_dur = min(video_clip.duration, audio_clip.duration)
                if hasattr(video_clip, "subclipped"):
                    video_clip = video_clip.subclipped(0, min_dur)
                    audio_clip = audio_clip.subclipped(0, min_dur)
                else:
                    video_clip = video_clip.subclip(0, min_dur)
                    audio_clip = audio_clip.subclip(0, min_dur)

                # 5. Handle Cross-Version Audio Attachment
                if hasattr(video_clip, "with_audio"):
                    video_clip = video_clip.with_audio(audio_clip)
                else:
                    video_clip = video_clip.set_audio(audio_clip)

                # 6. CRITICAL RAM FIX: Standardize resolution layout down to 720p
                # This prevents MoviePy from inflating a massive virtual frame buffer
                if hasattr(video_clip, "resized"):
                    video_clip = video_clip.resized(width=1280, height=720)
                elif hasattr(video_clip, "resize"):
                    video_clip = video_clip.resize(newsize=(1280, 720))

                video_clips.append(video_clip)
                valid_scenes += 1
                
                # Free RAM instantly after parsing this loop iteration
                gc.collect()
                
            except Exception as e:
                last_runtime_exception = f"Scene {idx + 1} processing failed: {str(e)}"
                print(last_runtime_exception)
                continue

        if video_clips and valid_scenes > 0:
            app_state["status_text"] = "Compiling scenes into optimized timeline layout..."
            
            # Using method="chain" if resolutions match saves massive rendering overhead vs "compose"
            final_timeline = concatenate_videoclips(video_clips, method="chain")
            output_filename = f"static/Rendered_Project_{project_id}.mp4"
            
            app_state["status_text"] = "Rendering stream to safe MP4 container..."
            
            final_timeline.write_videofile(
                output_filename, 
                fps=15, 
                codec="libx264", 
                audio_codec="aac", 
                preset="ultrafast", 
                threads=1, 
                logger=None
            )
            
            app_state["status_text"] = f"Video Production Complete: {output_filename}"
            app_state["last_generated_video"] = output_filename
        else:
            app_state["status_text"] = f"Pipeline Error: {last_runtime_exception}"

    except Exception as e:
        app_state["status_text"] = f"Render Pipeline Failure: {str(e)}"
    finally:
        # Strict memory purge sequences
        if final_timeline:
            try: final_timeline.close()
            except: pass
        for clip in video_clips:
            try:
                if clip.audio: clip.audio.close()
                clip.close()
            except: pass
        try:
            if os.path.exists(temp_dir): shutil.rmtree(temp_dir)
        except: pass
            
        gc.collect() # Ultimate memory flush
        app_state["is_processing"] = False

# --- Web Endpoints ---
@app.route('/')
def index():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, topic FROM project ORDER BY id DESC")
        projects = cur.fetchall()
    return render_template_string(HTML_TEMPLATE, projects=projects, voice_map=VOICE_MAP)

@app.route('/api/get_project', methods=['GET'])
def get_project():
    project_id = request.args.get('id')
    view_mode = request.args.get('view_mode', 'outline')
    if not project_id: return jsonify({"content": "", "topic": ""})
        
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT topic, outline FROM project WHERE id=?", (project_id,))
        p_row = cur.fetchone()
        if not p_row: return jsonify({"content": "Project not found.", "topic": ""})
        topic, outline = p_row
        
        if view_mode == 'outline':
            return jsonify({"content": outline, "topic": topic})
        else:
            cur.execute("SELECT chapter_number, content FROM chapters WHERE project_id=? ORDER BY chapter_number", (project_id,))
            rows = cur.fetchall()
            content = "\n\n".join([f"--- CHAPTER {ch} ---\n{cnt}" for ch, cnt in rows]) if rows else "No content yet."
            return jsonify({"content": content, "topic": topic})

@app.route('/api/suggest_videos', methods=['POST'])
def suggest_videos():
    try:
        data = request.json or {}
        paragraph = data.get('text', '').strip()
        if not paragraph: 
            return jsonify({"videos": [], "keyword_used": ""})

        # Local Parsing Engine Fallback Base Setup
        clean_text = re.sub(r'[^a-zA-Z\s]', '', paragraph.lower())
        words = [w for w in clean_text.split() if len(w) > 4 and w not in [
            'about', 'their', 'there', 'would', 'could', 'should', 'himself', 'herself', 'project', 'chapter'
        ]]
        search_query = " ".join(words[:2]) if words else "cinematic backdrop"

        # Safe Contextual Parsing Block
        if OPENROUTER_API_KEY:
            try:
                kw_prompt = f"Extract exactly 2 precise search keywords representing visual concepts for stock video search from this paragraph. Separate keywords with a space only. Output nothing else: '{paragraph[:500]}'"
                ai_res = call_api(kw_prompt, timeout=3).strip().replace('"', '')
                if ai_res and "error" not in ai_res.lower() and len(ai_res) < 50:
                    search_query = ai_res
            except Exception as ai_err:
                print(f"OpenRouter Failover Engaged: {ai_err}")

        if not PEXELS_API_KEY or "YOUR_PEXELS" in PEXELS_API_KEY:
            return jsonify({"videos": [], "keyword_used": search_query, "error": "Pexels key unconfigured."}), 400

        headers = {"Authorization": PEXELS_API_KEY}
        url = f"https://api.pexels.com/videos/search?query={search_query}&per_page=4&orientation=landscape"
        
        res_obj = requests.get(url, headers=headers, timeout=10)
        if res_obj.status_code != 200:
            return jsonify({"videos": [], "keyword_used": search_query, "error": f"Pexels HTTP {res_obj.status_code}"}), 400
            
        res = res_obj.json()
        suggestions = []
        for v in res.get('videos', []):
            # Patched: Filter explicitly for real mp4 container links to avoid adaptive m3u8 playlists
            all_files = v.get('video_files', [])
            mp4_files = [f for f in all_files if f.get('file_type') == 'video/mp4' or '.mp4' in str(f.get('link')).lower()]
            
            # Fall back to base array if mp4 filter produces zero results
            target_list = mp4_files if mp4_files else all_files
            files = sorted(target_list, key=lambda x: x.get('width', 0))
            
            if files:
                suggestions.append({
                    "id": v['id'],
                    "preview_image": v['image'],
                    "download_url": files[0]['link']
                })
        return jsonify({"videos": suggestions, "keyword_used": search_query})
    except Exception as e:
        return jsonify({"videos": [], "error": str(e)}), 500

@app.route('/api/merge_video', methods=['POST'])
def merge_video():
    global app_state
    if app_state["is_processing"]: return jsonify({"error": "System busy"}), 400
    
    data = request.json
    storyboard_data = data.get('storyboard', [])
    voice = data.get('voice')
    project_id = data.get('project_id')

    if not storyboard_data or not project_id:
        return jsonify({"error": "Invalid timeline parameters"}), 400

    app_state["is_processing"] = True
    app_state["last_generated_video"] = None
    app_state["status_text"] = "Initializing automated sequence engine..."

    threading.Thread(target=run_video_generation_pipeline, args=(storyboard_data, voice, project_id), daemon=True).start()
    return jsonify({"success": True})

@app.route('/api/status', methods=['GET'])
def get_status(): return jsonify(app_state)

@app.route('/api/build_outline', methods=['POST'])
def build_outline():
    global app_state
    if app_state["is_processing"]: return jsonify({"error": "System busy"}), 400
    data = request.json
    topic, tone = data.get('topic', '').strip(), data.get('tone', 'Cinematic')
    if not topic: return jsonify({"error": "Topic required"}), 400
    app_state["is_processing"] = True
    app_state["status_text"] = "Structuring 8-Beat Chapters..."
    threading.Thread(target=run_outline_logic, args=(topic, tone), daemon=True).start()
    return jsonify({"success": True})

@app.route('/api/write_chapter', methods=['POST'])
def write_chapter():
    global app_state
    if app_state["is_processing"]: return jsonify({"error": "System busy"}), 400
    data = request.json
    project_id, tone = data.get('project_id'), data.get('tone', 'Cinematic')
    if not project_id: return jsonify({"error": "No project selected"}), 400
    app_state["is_processing"] = True
    app_state["status_text"] = "Starting sequential chapter generation..."
    threading.Thread(target=run_chapter_logic, args=(project_id, tone), daemon=True).start()
    return jsonify({"success": True})

@app.route('/api/export_audio', methods=['POST'])
def export_audio():
    global app_state
    if app_state["is_processing"]: return jsonify({"error": "System busy"}), 400
    data = request.json
    text, voice, project_id, view_mode = data.get('text', '').strip(), data.get('voice'), data.get('project_id'), data.get('view_mode', 'outline')
    if not text or not project_id: return jsonify({"error": "No content to convert"}), 400
    app_state["is_processing"] = True
    app_state["status_text"] = "Rendering High-Fidelity Audio..."
    threading.Thread(target=run_tts_logic, args=(text, voice, project_id, view_mode), daemon=True).start()
    return jsonify({"success": True})

@app.route('/download/docx/<int:project_id>')
def download_docx(project_id):
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT topic FROM project WHERE id=?", (project_id,))
        topic = cur.fetchone()[0]
        doc = Document()
        doc.add_heading(topic, 0)
        cur.execute("SELECT chapter_number, content FROM chapters WHERE project_id=? ORDER BY chapter_number", (project_id,))
        for num, content in cur.fetchall():
            doc.add_heading(f"Chapter {num}", level=1)
            doc.add_paragraph(content)
    name = f"{topic[:20].replace(' ', '_')}.docx"
    path = os.path.join("static", name)
    doc.save(path)
    return send_file(path, as_attachment=True)

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Narrative Memory Studio Pro (Ultra-Long)</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background-color: #050508; color: #f1f1f5; font-family: sans-serif; }
        .container { max-width: 1000px; margin-top: 20px; }
        .card { background-color: #0f1017; border: 1px solid #1a1c24; }
        .header-title { color: #80b3ff; font-weight: bold; }
        .form-control, .form-select { background-color: #0a0a0f; border: 1px solid #222530; color: #fff; }
        .form-control:focus, .form-select:focus { background-color: #12121a; border-color: #444; color: #fff; }
        .main-display { background-color: rgba(0,0,0,0.4); color: #f1f1f1; font-family: monospace; font-size: 14px; min-height: 350px; }
        .status-bar { font-size: 13px; color: #b0b0b5; background-color: #0b0c10; padding: 8px 12px; border-radius: 4px; border-left: 4px solid #ff8000; }
        .paragraph-block { border-left: 3px solid #336699; padding-left: 10px; margin-bottom: 20px; background: #131520; padding: 15px; border-radius: 5px; }
        .video-preview-card { cursor: pointer; border: 2px solid transparent; transition: all 0.2s; }
        .video-preview-card.selected { border-color: #1a9966; transform: scale(1.03); background-color: #16241e; }
    </style>
</head>
<body>
<div class="container pb-5">
    <div class="text-center my-3"><h2 class="header-title">NARRATIVE MEMORY STUDIO PRO</h2></div>
    
    <div class="card p-3 mb-3">
        <div class="row g-2">
            <div class="col-md-9"><select id="projectSelector" class="form-select"><option value="">Select Story/Podcast</option>{% for p in projects %}<option value="{{ p[0] }}">{{ p[1][:40] }}</option>{% endfor %}</select></div>
            <div class="col-md-3"><button class="btn btn-primary w-100" style="background-color: #336699;" id="btnNew">New</button></div>
        </div>
    </div>

    <div class="card p-3 mb-3">
        <div class="row g-2 mb-2">
            <div class="col-md-8"><input type="text" id="topicInput" class="form-control" placeholder="Main Theme or Book Title..."></div>
            <div class="col-md-4"><select id="toneSpinner" class="form-select"><option value="Cinematic">Cinematic</option><option value="Business">Business</option><option value="Academic">Academic</option></select></div>
        </div>
        <div class="row g-2 mb-2">
            <div class="col-md-6"><button id="btnOutline" class="btn w-100 text-white" style="background-color: #6633cc;">1. Build 8-Beat Outline</button></div>
            <div class="col-md-6"><button id="btnChapter" class="btn w-100 text-white" style="background-color: #1a9966;">2. Write Massive Chapter</button></div>
        </div>
        <div class="row g-2">
            <div class="col-md-6"><select id="voiceSelector" class="form-select">{% for name in voice_map.keys() %}<option value="{{ name }}">{{ name }}</option>{% endfor %}</select></div>
            <div class="col-md-6"><button id="btnTts" class="btn w-100 text-white fw-bold" style="background-color: #ff8000;">EXPORT AUDIO</button></div>
        </div>
    </div>

    <div class="card p-3 mb-2">
        <div class="d-flex justify-content-between align-items-center mb-2">
            <div class="btn-group">
                <button id="btnViewOutline" class="btn btn-sm btn-outline-secondary text-white active">Outline View</button>
                <button id="btnViewContent" class="btn btn-sm btn-outline-secondary text-white">Content View</button>
                <button id="btnViewVideo" class="btn btn-sm btn-outline-info text-white">Video Production View</button>
            </div>
            <button id="btnDocx" class="btn btn-sm btn-secondary">Save DOCX</button>
        </div>
        
        <div id="statusBar" class="status-bar mb-2">Ready.</div>
        <div id="mediaDownloadContainer" class="mb-2"></div>
        
        <div id="standardTextContainer">
            <textarea id="mainDisplay" class="form-control main-display"></textarea>
        </div>

        <div id="videoStudioContainer" class="d-none">
            <div class="d-flex justify-content-between my-2">
                <h5>Paragraph Scene Selector</h5>
                <button id="btnRenderVideo" class="btn btn-success fw-bold">Merge Audio & Video to MP4</button>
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

    document.addEventListener('DOMContentLoaded', () => {
        document.getElementById('btnViewOutline').addEventListener('click', () => setViewMode('outline'));
        document.getElementById('btnViewContent').addEventListener('click', () => setViewMode('content'));
        document.getElementById('btnViewVideo').addEventListener('click', () => setViewMode('video'));

        document.getElementById('btnNew').addEventListener('click', clearForNew);
        document.getElementById('btnOutline').addEventListener('click', buildOutline);
        document.getElementById('btnChapter').addEventListener('click', writeChapter);
        document.getElementById('btnTts').addEventListener('click', exportAudio);
        document.getElementById('btnDocx').addEventListener('click', exportDocx);
        document.getElementById('btnRenderVideo').addEventListener('click', compileFinalVideo);

        document.getElementById('projectSelector').addEventListener('change', loadProject);
    });

    function loadProject() {
        const selector = document.getElementById('projectSelector');
        currentProjectId = selector.value;
        if(!currentProjectId) return;
        
        fetch(`/api/get_project?id=${currentProjectId}&view_mode=${currentViewMode}`)
            .then(res => res.json())
            .then(data => {
                document.getElementById('topicInput').value = data.topic;
                document.getElementById('mainDisplay').value = data.content;
                
                if(currentViewMode === 'video') {
                    buildStoryboardTrack(data.content);
                }
            });
    }

    function clearForNew() {
        currentProjectId = null;
        document.getElementById('projectSelector').value = "";
        document.getElementById('topicInput').value = "";
        document.getElementById('mainDisplay').value = "";
        document.getElementById('statusBar').innerText = "Ready for new project.";
        document.getElementById('mediaDownloadContainer').innerHTML = "";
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
            loadProject();
            currentViewMode = 'video';
        } else {
            document.getElementById('standardTextContainer').classList.remove('d-none');
            document.getElementById('videoStudioContainer').classList.add('d-none');
            loadProject();
        }
    }

    function buildStoryboardTrack(rawText) {
        const track = document.getElementById('storyboardTrack');
        track.innerHTML = "";
        
        localParagraphs = rawText.split(/\\n{2,}/)
            .map(p => p.trim())
            .filter(p => p.length > 10 && !p.startsWith('---'));

        if(localParagraphs.length === 0) {
            track.innerHTML = "<div class='text-muted p-3 text-center'>Write a chapter under Content View to generate text segments.</div>";
            return;
        }

        localParagraphs.forEach((para, index) => {
            const block = document.createElement('div');
            block.className = "paragraph-block";
            block.innerHTML = `
                <p class="mb-2 text-light"><strong>Scene ${index+1}:</strong> ${para}</p>
                <button class="btn btn-sm btn-outline-warning mb-2 fetch-video-btn" data-scene-index="${index}">Suggest Relevant Videos</button>
                <div id="suggestions_${index}" class="row g-2 my-1"></div>
            `;
            track.appendChild(block);
        });

        document.addEventListener('click', (e) => {
            if (e.target.classList.contains('fetch-video-btn')) {
                const index = parseInt(e.target.dataset.sceneIndex);
                fetchVideoSuggestions(index, e.target);
            }
            
            const previewCard = e.target.closest('.video-preview-card');
            if (previewCard) {
                const suggestionsContainer = previewCard.closest('div[id^="suggestions_"]');
                if (suggestionsContainer) {
                    const sceneIndex = parseInt(suggestionsContainer.id.split('_')[1]);
                    selectVideoClip(sceneIndex, previewCard);
                }
            }
        });
    }

    function fetchVideoSuggestions(index, buttonEl) {
        buttonEl.disabled = true;
        buttonEl.innerText = "Searching Pexels...";
        const paraText = localParagraphs[index];
        const container = document.getElementById(`suggestions_${index}`);
        container.innerHTML = "<div class='text-info small px-2'>Extracting contextual parameters...</div>";

        fetch('/api/suggest_videos', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ text: paraText })
        })
        .then(res => {
            if (!res.ok) {
                return res.text().then(text => { 
                    throw new Error(text.includes('<!doctype') ? `HTTP Context Error (${res.status})` : text); 
                });
            }
            return res.json();
        })
        .then(data => {
            buttonEl.innerText = `Matched Concept: [${data.keyword_used || 'General'}]`;
            buttonEl.disabled = false;
            container.innerHTML = "";
            
            if(!data.videos || data.videos.length === 0) {
                container.innerHTML = "<div class='text-muted small px-2'>No assets discovered for this segment. Click again to retry fallback.</div>";
                return;
            }
            data.videos.forEach(vid => {
                const col = document.createElement('div');
                col.className = "col-3";
                col.innerHTML = `
                    <div class="card bg-dark video-preview-card text-center" data-url="${vid.download_url}" data-scene="${index}">
                        <img src="${vid.preview_image}" class="card-img-top" style="height: 100px; object-fit: cover;" draggable="false">
                        <span class="badge bg-secondary position-absolute top-0 start-0 m-1">ID: ${vid.id}</span>
                        <div class="p-1"><span class="small text-muted text-uppercase" style="font-size:10px;">Select Clip</span></div>
                    </div>
                `;
                container.appendChild(col);
            });
        })
        .catch(err => {
            buttonEl.disabled = false;
            buttonEl.innerText = "Retry Asset Query";
            container.innerHTML = `<div class='text-danger small px-2'>Query failure: ${err.message}</div>`;
        });
    }

    function selectVideoClip(sceneIndex, element) {
        const parent = document.getElementById(`suggestions_${sceneIndex}`);
        parent.querySelectorAll('.video-preview-card').forEach(c => c.classList.remove('selected'));
        element.classList.add('selected');
    }

    function compileFinalVideo() {
        if(!currentProjectId) return alert("Select a project first!");
        
        const storyboardArray = [];
        const blocks = document.querySelectorAll('.paragraph-block');
        
        for(let i=0; i<blocks.length; i++) {
            const selectedClip = blocks[i].querySelector('.video-preview-card.selected');
            if(!selectedClip) {
                alert(`Please select a video preview clip for Scene ${i+1} before merging.`);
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
        }).then(() => pollStatus());
    }

    function buildOutline() {
        const topic = document.getElementById('topicInput').value;
        const tone = document.getElementById('toneSpinner').value;
        fetch('/api/build_outline', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ topic, tone })
        }).then(() => pollStatus());
    }

    function writeChapter() {
        if(!currentProjectId) return alert("Select or generate a project first!");
        const tone = document.getElementById('toneSpinner').value;
        fetch('/api/write_chapter', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ project_id: currentProjectId, tone })
        }).then(() => pollStatus());
    }

    function exportAudio() {
        if(!currentProjectId) return alert("No active project loaded!");
        const text = document.getElementById('mainDisplay').value;
        const voice = document.getElementById('voiceSelector').value;
        fetch('/api/export_audio', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ text, voice, project_id: currentProjectId, view_mode: currentViewMode })
        }).then(() => pollStatus());
    }

    function exportDocx() {
        if(!currentProjectId) return alert("No project loaded!");
        window.location.href = `/download/docx/${currentProjectId}`;
    }

    function pollStatus() {
        fetch('/api/status')
            .then(res => {
                if (!res.ok) throw new Error(`Status check returned ${res.status}`);
                return res.json();
            })
            .then(state => {
                isProcessing = state.is_processing;
                document.getElementById('statusBar').innerText = state.status_text;
                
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
            .catch(err => {
                console.log("Failsafe Poller Caught Disconnect: ", err);
                document.getElementById('statusBar').innerHTML = "<span class='text-danger'>⚠️ Connection timeout or capacity boundary exceeded. Checking cloud logs...</span>";
                document.getElementById('btnOutline').disabled = false;
                document.getElementById('btnChapter').disabled = false;
                document.getElementById('btnTts').disabled = false;
                document.getElementById('btnRenderVideo').disabled = false;
            });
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
            });
    }
</script>
</body>
</html>
"""

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
