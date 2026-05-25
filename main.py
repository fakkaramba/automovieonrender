import os
import sqlite3
import threading
import requests
import re
import shutil
from flask import Flask, render_template_string, request, jsonify, send_file
from docx import Document
from moviepy.editor import VideoFileClip, AudioFileClip, concatenate_videoclips
import soundfile as sf
from kokoro_onnx import Kokoro

app = Flask(__name__)
app.secret_key = "narrative_studio_pro_video_secret_key"

# --- Configuration ---
DB_NAME = "narrative_studio_pro.db"
OPENROUTER_API_KEY = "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"
MODEL = "openrouter/auto"
PEXELS_API_KEY = "PyTGGQZpVAuZrGtC9nBlmua7HjTaQFmNw26nvMAgO4RV2DnNqYxZmJdG" 

# Map your original voice configurations to lightweight ONNX Voice Weights
VOICE_MAP = {
    "US - Male (Andrew)": "am_adam",
    "US - Female (Ava)": "af_heart",
    "UK - Female (Sonia)": "bf_emma",
    "UK - Male (Ryan)": "bm_george",
    "AU - Female (Natasha)": "af_bella"
}

app_state = {
    "is_processing": False,
    "status_text": "Ready.",
    "last_generated_audio": None,
    "last_generated_video": None
}

# --- On-Demand Model Asset Loader ---
MODEL_PATH = "kokoro-v1.0.onnx"
VOICES_PATH = "voices-v1.0.bin"

def download_model_files():
    if not os.path.exists(MODEL_PATH):
        print("Downloading Kokoro ONNX Weights (~300MB)...")
        url = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx"
        r = requests.get(url, stream=True)
        with open(MODEL_PATH, "wb") as f:
            for chunk in r.iter_content(chunk_size=8192):
                if chunk: f.write(chunk)
    if not os.path.exists(VOICES_PATH):
        print("Downloading Voices binary schema...")
        url = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"
        r = requests.get(url, stream=True)
        with open(VOICES_PATH, "wb") as f:
            for chunk in r.iter_content(chunk_size=8192):
                if chunk: f.write(chunk)

print("Verifying audio model footprint packages...")
download_model_files()
kokoro_engine = Kokoro(MODEL_PATH, VOICES_PATH)
print("Kokoro ONNX Engine Initialized Successfully.")

# --- Database Layout ---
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
def call_api(prompt):
    headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"}
    payload = {
        "model": MODEL, 
        "messages": [
            {"role": "system", "content": "Professional non-fiction book author. No markdown formatting. Standard paragraphs only."},
            {"role": "user", "content": prompt}
        ]
    }
    response = requests.post("https://openrouter.ai/api/v1/chat/completions", json=payload, headers=headers, timeout=360)
    return response.json()["choices"][0]["message"]["content"]

def generate_voice_audio(text, voice_id, output_path):
    """Generates speech via ONNX without leveraging massive PyTorch layers"""
    lang = "en-gb" if voice_id.startswith(("bf_", "bm_")) else "en-us"
    samples, sample_rate = kokoro_engine.create(text=text, voice=voice_id, speed=1.0, lang=lang)
    sf.write(output_path, samples, sample_rate)

# --- Background Worker Pipelines ---
def run_outline_logic(topic, tone):
    global app_state
    try:
        prompt = (
            f"Create a 10-chapter table of content for a {tone} podcast: '{topic}'.\n"
            "CRITICAL: For EACH chapter, provide exactly 2 specific sub-beats/subheadings starting with a hyphen (-).\n"
            "Format: Chapter X: [Chapter Title]\n- Sub-beat 1\n- Sub-beat 2\n"
            "Do NOT use markdown. Standard descriptive layout only."
        )
        outline = call_api(prompt)
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO project (topic, outline) VALUES (?, ?)", (topic, outline))
            conn.commit()
        app_state["status_text"] = "Ultra-Detailed Outline Crafted."
    except Exception as e:
        app_state["status_text"] = f"Outline Generation Error: {str(e)}"
    finally:
        app_state["is_processing"] = False

def run_content_logic(project_id, chapter_title, tone):
    global app_state
    try:
        prompt = f"Write an ultra-detailed narrative chapter based on: '{chapter_title}' with a {tone} presentation style. Make it flow nicely as a continuous voice script."
        content = call_api(prompt)
        
        summary_prompt = f"Provide a brief 1-sentence summarizing concept of this text: {content[:1000]}"
        summary = call_api(summary_prompt)

        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT MAX(chapter_number) FROM chapters WHERE project_id=?", (project_id,))
            max_ch = cur.fetchone()[0]
            next_ch = (max_ch + 1) if max_ch else 1
            
            cur.execute("INSERT INTO chapters (project_id, chapter_number, content, summary) VALUES (?, ?, ?, ?)",
                        (project_id, next_ch, content, summary))
            conn.commit()
        app_state["status_text"] = f"Chapter {next_ch} Generation Complete!"
    except Exception as e:
        app_state["status_text"] = f"Content Error: {str(e)}"
    finally:
        app_state["is_processing"] = False

def run_tts_logic(text, voice_name, project_id, view_mode):
    global app_state
    try:
        voice_id = VOICE_MAP.get(voice_name, "af_heart")
        filename = f"static/Story_{project_id}_Ch{view_mode}.wav"
        os.makedirs("static", exist_ok=True)
        
        generate_voice_audio(text, voice_id, filename)
        
        app_state["status_text"] = f"Audio Exported: {filename}"
        app_state["last_generated_audio"] = filename
    except Exception as e:
        app_state["status_text"] = f"Audio Export Error: {str(e)}"
    finally:
        app_state["is_processing"] = False

def run_video_generation_pipeline(project_id, chapter_number, voice_name):
    global app_state
    temp_dir = f"static/temp_{project_id}_{chapter_number}"
    os.makedirs(temp_dir, exist_ok=True)
    
    try:
        voice_id = VOICE_MAP.get(voice_name, "af_heart")
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT content FROM chapters WHERE project_id=? AND chapter_number=?", (project_id, chapter_number))
            row = cur.fetchone()
            
        if not row or not row[0]:
            app_state["status_text"] = "Error: Chapter data empty."
            app_state["is_processing"] = False
            return
            
        paragraphs = [p.strip() for p in row[0].split("\n") if p.strip()]
        clips = []
        
        for idx, paragraph in enumerate(paragraphs):
            app_state["status_text"] = f"Compiling segment {idx+1}/{len(paragraphs)}..."
            
            audio_path = f"{temp_dir}/audio_{idx}.wav"
            generate_voice_audio(paragraph, voice_id, audio_path)
            
            kw_prompt = f"Extract exactly 2 precise search keywords representing visual concepts for stock video search from this paragraph. Separate keywords with a space only. Output nothing else: '{paragraph[:500]}'"
            search_query = call_api(kw_prompt).strip().replace('"', '')
            
            headers = {"Authorization": PEXELS_API_KEY}
            pexels_url = f"https://api.pexels.com/videos/search?query={requests.utils.quote(search_query)}&per_page=1"
            video_url = None
            
            try:
                res = requests.get(pexels_url, headers=headers, timeout=15).json()
                if res.get("videos"):
                    video_files = res["videos"][0].get("video_files", [])
                    for vf in video_files:
                        if vf.get("width") == 1920 or "hd" in vf.get("quality", ""):
                            video_url = vf["link"]
                            break
                    if not video_url and video_files:
                        video_url = video_files[0]["link"]
            except:
                pass
                
            if not video_url:  # Generic nature fallback
                try:
                    res = requests.get("https://api.pexels.com/videos/search?query=nature&per_page=1", headers=headers).json()
                    video_url = res["videos"][0]["video_files"][0]["link"]
                except:
                    continue

            video_path = f"{temp_dir}/video_{idx}.mp4"
            v_res = requests.get(video_url, stream=True)
            with open(video_path, "wb") as f:
                for chunk in v_res.iter_content(chunk_size=8192):
                    if chunk: f.write(chunk)
                    
            try:
                audio_clip = AudioFileClip(audio_path)
                video_clip = VideoFileClip(video_path)
                
                if video_clip.duration < audio_clip.duration:
                    video_clip = video_clip.loop(duration=audio_clip.duration)
                else:
                    video_clip = video_clip.subclip(0, audio_clip.duration)
                    
                video_clip = video_clip.set_audio(audio_clip)
                scene_output_path = f"{temp_dir}/scene_{idx}.mp4"
                
                # Single thread compilation prevents high CPU/RAM concurrency crashes
                video_clip.write_videofile(scene_output_path, fps=24, codec="libx264", audio_codec="aac", logger=None, threads=1)
                audio_clip.close()
                video_clip.close()
                
                clips.append(VideoFileClip(scene_output_path))
            except Exception as scene_err:
                print(f"Scene compilation skipped: {scene_err}")
                continue
                
        if clips:
            app_state["status_text"] = "Stitching timeline chunks into final video file..."
            final_video = concatenate_videoclips(clips, method="compose")
            output_video_path = f"static/Finished_Video_Project_{project_id}_Ch{chapter_number}.mp4"
            
            final_video.write_videofile(output_video_path, fps=24, codec="libx264", audio_codec="aac", logger=None, threads=1)
            final_video.close()
            for c in clips: c.close()
                
            app_state["status_text"] = f"Video complete!"
            app_state["last_generated_video"] = output_video_path
        else:
            app_state["status_text"] = "Video processing failed: No scenes were compiled."
    except Exception as e:
        app_state["status_text"] = f"Global Production Error: {str(e)}"
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        app_state["is_processing"] = False

# --- Flask Endpoint Routing ---
@app.route("/", methods=["GET"])
def index():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, topic FROM project ORDER BY id DESC")
        projects = cur.fetchall()
    
    project_options = "".join([f'<option value="{p[0]}">{p[1]}</option>' for p in projects])
    return render_template_string(HTML_TEMPLATE, project_options=project_options)

@app.route("/status", methods=["GET"])
def status():
    return jsonify(app_state)

@app.route("/generate_outline", methods=["POST"])
def generate_outline():
    if app_state["is_processing"]:
        return jsonify({"status": "busy"})
    topic = request.form.get("topic")
    tone = request.form.get("tone", "Cinematic")
    app_state["is_processing"] = True
    app_state["status_text"] = "Crafting Ultra-Detailed Book Outline..."
    app_state["last_generated_audio"] = None
    app_state["last_generated_video"] = None
    
    threading.Thread(target=run_outline_logic, args=(topic, tone)).start()
    return jsonify({"status": "started"})

@app.route("/generate_content", methods=["POST"])
def generate_content():
    if app_state["is_processing"]:
        return jsonify({"status": "busy"})
    project_id = request.form.get("project_id")
    chapter_title = request.form.get("chapter_title")
    tone = request.form.get("tone", "Cinematic")
    
    app_state["is_processing"] = True
    app_state["status_text"] = "Writing High-Fidelity Chapters..."
    threading.Thread(target=run_content_logic, args=(project_id, chapter_title, tone)).start()
    return jsonify({"status": "started"})

@app.route("/export_audio", methods=["POST"])
def export_audio():
    if app_state["is_processing"]:
        return jsonify({"status": "busy"})
    text = request.form.get("text")
    voice_name = request.form.get("voice")
    project_id = request.form.get("project_id")
    view_mode = request.form.get("view_mode")
    
    app_state["is_processing"] = True
    app_state["status_text"] = "Synthesizing Clean Audio Track via ONNX..."
    threading.Thread(target=run_tts_logic, args=(text, voice_name, project_id, view_mode)).start()
    return jsonify({"status": "started"})

@app.route("/generate_video", methods=["POST"])
def generate_video():
    if app_state["is_processing"]:
        return jsonify({"status": "busy"})
    project_id = request.form.get("project_id")
    chapter_number = request.form.get("chapter_number")
    voice_name = request.form.get("voice")
    
    app_state["is_processing"] = True
    app_state["status_text"] = "Starting Automated Video Pipeline..."
    threading.Thread(target=run_video_generation_pipeline, args=(project_id, chapter_number, voice_name)).start()
    return jsonify({"status": "started"})

@app.route("/load_project", methods=["GET"])
def load_project():
    pid = request.args.get("id")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT outline FROM project WHERE id=?", (pid,))
        outline = cur.fetchone()
        cur.execute("SELECT chapter_number, summary, content FROM chapters WHERE project_id=? ORDER BY chapter_number ASC", (pid,))
        ch_rows = cur.fetchall()
        
    chapters = [{"number": r[0], "summary": r[1], "content": r[2]} for r in ch_rows]
    return jsonify({"outline": outline[0] if outline else "", "chapters": chapters})

@app.route("/static/<path:filename>")
def serve_static(filename):
    return send_file(os.path.join("static", filename))

# --- Embedded Web Dashboard UI Template ---
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Narrative Studio Pro (Lightweight ONNX Edition)</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background-color: #121212; color: #e0e0e0; font-family: 'Segoe UI', sans-serif; }
        .card { background-color: #1e1e1e; border: 1px solid #333; color: #fff; }
        .btn-primary { background-color: #0d6efd; border: none; }
        .btn-primary:hover { background-color: #0b5ed7; }
        textarea, select, input { background-color: #2b2b2b !important; color: #fff !important; border: 1px solid #444 !important; }
        textarea:focus, select:focus, input:focus { border-color: #0d6efd !important; box-shadow: none !important; }
        .status-banner { background-color: #2a2a40; border-left: 4px solid #0d6efd; padding: 12px; font-weight: bold; }
    </style>
</head>
<body class="py-4">
<div class="container">
    <div class="d-flex justify-content-between align-items-center mb-4">
        <h2>🎙️ Narrative Studio Pro <span class="badge bg-success fs-6">ONNX Engine Active</span></h2>
        <div class="d-flex align-items-center">
            <select id="projectSelector" class="form-select form-select-sm me-2" style="width: 250px;">
                <option value="">-- Select Active Script Project --</option>
                {{ project_options|safe }}
            </select>
            <button id="btnLoadProject" class="btn btn-sm btn-outline-primary">Load</button>
        </div>
    </div>

    <div class="status-banner mb-4 d-flex justify-content-between align-items-center">
        <span id="statusLabel">Status: Ready.</span>
        <div id="mediaDownloadContainer"></div>
    </div>

    <div class="row g-4">
        <div class="col-md-4">
            <div class="card p-3 mb-3">
                <h5>1. Plan Production</h5>
                <div class="mb-3">
                    <label class="form-label text-muted small">Topic / Idea Context</label>
                    <input type="text" id="inputTopic" class="form-control" placeholder="E.g., Quantum Computing Basics">
                </div>
                <div class="mb-3">
                    <label class="form-label text-muted small">Tone Style</label>
                    <select id="selectTone" class="form-select">
                        <option>Cinematic</option>
                        <option>Professional</option>
                        <option>Educational</option>
                        <option>Suspenseful</option>
                    </select>
                </div>
                <button id="btnCreateOutline" class="btn btn-primary w-100">Draft Project Strategy</button>
            </div>

            <div class="card p-3">
                <h5>2. Voice Configuration</h5>
                <div class="mb-3">
                    <label class="form-label text-muted small">Select Studio Voice</label>
                    <select id="selectVoice" class="form-select">
                        <option>US - Female (Ava)</option>
                        <option>US - Male (Andrew)</option>
                        <option>UK - Female (Sonia)</option>
                        <option>UK - Male (Ryan)</option>
                        <option>AU - Female (Natasha)</option>
                    </select>
                </div>
                <div class="d-flex gap-2">
                    <button id="btnExportAudio" class="btn btn-warning w-50 text-dark font-weight-bold">Export Audio</button>
                    <button id="btnGenerateVideo" class="btn btn-danger w-50">Render Video</button>
                </div>
            </div>
        </div>

        <div class="col-md-8">
            <div class="card p-3 h-100 d-flex flex-column">
                <div class="d-flex justify-content-between align-items-center mb-2">
                    <h5 id="editorWorkspaceTitle">Project Asset Editor</h5>
                    <div class="btn-group btn-group-sm">
                        <button id="btnViewOutline" class="btn btn-outline-secondary active">Structure Outline</button>
                        <button id="btnViewContent" class="btn btn-outline-secondary">Script/Chapter View</button>
                    </div>
                </div>
                <div class="flex-grow-1">
                    <textarea id="mainWorkspaceTextArea" class="form-control h-100 w-100" style="min-height: 400px;" placeholder="Outline or content details will populate here..."></textarea>
                </div>
                <div id="chapterGenerationBar" class="mt-3 d-none">
                    <div class="input-group">
                        <input type="text" id="inputChapterTitle" class="form-control form-control-sm" placeholder="Enter Chapter Title / Subheading Topic">
                        <button id="btnGenerateChapterContent" class="btn btn-sm btn-success">Draft Full Narrative Segment</button>
                    </div>
                </div>
                <div id="chapterNavigationTrack" class="mt-2 d-none">
                    <label class="form-label text-muted small me-2">Compiled Chapters:</label>
                    <div id="chapterBadgeContainer" class="d-inline-flex gap-1 flex-wrap"></div>
                </div>
            </div>
        </div>
    </div>
</div>

<script>
    let currentProjectId = null;
    let currentViewMode = 'outline'; 
    let cachedProjectData = { outline: "", chapters: [] };
    let selectedChapterIdx = null;

    document.getElementById('btnCreateOutline').addEventListener('click', () => {
        let formData = new FormData();
        formData.append('topic', document.getElementById('inputTopic').value);
        formData.append('tone', document.getElementById('selectTone').value);
        fetch('/generate_outline', { method: 'POST', body: formData });
        setTimeout(pollStatus, 1000);
    });

    document.getElementById('btnLoadProject').addEventListener('click', () => {
        currentProjectId = document.getElementById('projectSelector').value;
        if(currentProjectId) loadProject();
    });

    function loadProject() {
        fetch(`/load_project?id=${currentProjectId}`)
            .then(res => res.json())
            .then(data => {
                cachedProjectData = data;
                renderEditorView();
            });
    }

    function renderEditorView() {
        const workspace = document.getElementById('mainWorkspaceTextArea');
        const contentToggle = document.getElementById('chapterGenerationBar');
        const navTrack = document.getElementById('chapterNavigationTrack');
        
        if (currentViewMode === 'outline') {
            workspace.value = cachedProjectData.outline;
            contentToggle.classList.remove('d-none');
            navTrack.classList.add('d-none');
        } else {
            contentToggle.classList.add('d-none');
            navTrack.classList.remove('d-none');
            
            let badges = "";
            cachedProjectData.chapters.forEach((ch, idx) => {
                badges += `<button class="btn btn-sm ${selectedChapterIdx === idx ? 'btn-light':'btn-outline-light'}" onclick="selectChapter(${idx})">Ch ${ch.number}</button>`;
            });
            document.getElementById('chapterBadgeContainer').innerHTML = badges || "<span class='text-muted small'>No structural chapters written yet.</span>";
            
            if (selectedChapterIdx !== null && cachedProjectData.chapters[selectedChapterIdx]) {
                workspace.value = cachedProjectData.chapters[selectedChapterIdx].content;
            } else {
                workspace.value = "Select a structural segment above to read/edit text.";
            }
        }
    }

    window.selectChapter = function(idx) {
        selectedChapterIdx = idx;
        renderEditorView();
    };

    document.getElementById('btnViewOutline').addEventListener('click', () => { currentViewMode = 'outline'; renderEditorView(); });
    document.getElementById('btnViewContent').addEventListener('click', () => { currentViewMode = 'content'; renderEditorView(); });

    document.getElementById('btnGenerateChapterContent').addEventListener('click', () => {
        if(!currentProjectId) return alert("Please select or build a runtime project first.");
        let formData = new FormData();
        formData.append('project_id', currentProjectId);
        formData.append('chapter_title', document.getElementById('inputChapterTitle').value);
        formData.append('tone', document.getElementById('selectTone').value);
        fetch('/generate_content', { method: 'POST', body: formData });
        setTimeout(pollStatus, 1000);
    });

    document.getElementById('btnExportAudio').addEventListener('click', () => {
        let formData = new FormData();
        formData.append('text', document.getElementById('mainWorkspaceTextArea').value);
        formData.append('voice', document.getElementById('selectVoice').value);
        formData.append('project_id', currentProjectId || "0");
        formData.append('view_mode', currentViewMode);
        fetch('/export_audio', { method: 'POST', body: formData });
        setTimeout(pollStatus, 1000);
    });

    document.getElementById('btnGenerateVideo').addEventListener('click', () => {
        if(currentViewMode !== 'content' || selectedChapterIdx === null) return alert("Switch to Chapter View and select a generated segment to run video pipelines.");
        let formData = new FormData();
        formData.append('project_id', currentProjectId);
        formData.append('chapter_number', cachedProjectData.chapters[selectedChapterIdx].number);
        formData.append('voice', document.getElementById('selectVoice').value);
        fetch('/generate_video', { method: 'POST', body: formData });
        setTimeout(pollStatus, 1000);
    });

    function pollStatus() {
        fetch('/status')
            .then(res => res.json())
            .then(state => {
                document.getElementById('statusLabel').innerText = "Status: " + state.status_text;
                let downloadHtml = "";
                if (state.last_generated_audio) {
                    downloadHtml += `<a href="/${state.last_generated_audio}" class="btn btn-sm btn-success text-white me-2" download>⬇ Download WAV Audio</a>`;
                }
                if (state.last_generated_video) {
                    downloadHtml += `<a href="/${state.last_generated_video}" class="btn btn-sm btn-info text-white" download>⬇ Download Finished MP4 Video</a>`;
                }
                document.getElementById('mediaDownloadContainer').innerHTML = downloadHtml;

                if (state.is_processing) {
                    setTimeout(pollStatus, 2000);
                } else {
                    if (currentProjectId) loadProject();
                }
            });
    }
</script>
</body>
</html>
"""

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)