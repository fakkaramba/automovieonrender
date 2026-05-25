import os
import sqlite3
import threading
import requests
import shutil
from flask import Flask, render_template_string, request, jsonify, send_file
from moviepy import VideoFileClip, AudioFileClip, concatenate_videoclips
import soundfile as sf
from kokoro_onnx import Kokoro

app = Flask(__name__)
app.secret_key = "narrative_studio_pro_advanced_v2_secret"

# --- Configurations ---
DB_NAME = "narrative_studio_pro.db"
OPENROUTER_API_KEY = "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"
MODEL = "openrouter/auto"
PEXELS_API_KEY = "PyTGGQZpVAuZrGtC9nBlmua7HjTaQFmNw26nvMAgO4RV2DnNqYxZmJdG" 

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

MODEL_PATH = "kokoro-v1.0.onnx"
VOICES_PATH = "voices-v1.0.bin"

def download_model_files():
    if not os.path.exists(MODEL_PATH):
        print("Downloading Kokoro ONNX Weights (~300MB)...")
        r = requests.get("https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx", stream=True)
        with open(MODEL_PATH, "wb") as f:
            for chunk in r.iter_content(chunk_size=8192): f.write(chunk)
    if not os.path.exists(VOICES_PATH):
        print("Downloading Voices binary schema...")
        r = requests.get("https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin", stream=True)
        with open(VOICES_PATH, "wb") as f:
            for chunk in r.iter_content(chunk_size=8192): f.write(chunk)

download_model_files()
kokoro_engine = Kokoro(MODEL_PATH, VOICES_PATH)

def get_db():
    return sqlite3.connect(DB_NAME, check_same_thread=False)

def init_db():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS project (id INTEGER PRIMARY KEY, topic TEXT, outline TEXT)")
        cur.execute("CREATE TABLE IF NOT EXISTS chapters (id INTEGER PRIMARY KEY, project_id INTEGER, chapter_number INTEGER, content TEXT, summary TEXT)")
        conn.commit()

init_db()

def call_api(prompt):
    headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"}
    payload = {
        "model": MODEL, 
        "messages": [
            {"role": "system", "content": "Professional script writer. Return plain text only without markdown formatting."},
            {"role": "user", "content": prompt}
        ]
    }
    res = requests.post("https://openrouter.ai/api/v1/chat/completions", json=payload, headers=headers, timeout=120)
    return res.json()["choices"][0]["message"]["content"]

def generate_voice_audio(text, voice_id, output_path):
    lang = "en-gb" if voice_id.startswith(("bf_", "bm_")) else "en-us"
    samples, sample_rate = kokoro_engine.create(text=text, voice=voice_id, speed=1.0, lang=lang)
    sf.write(output_path, samples, sample_rate)

# --- Scene Parsing Logic ---
@app.route("/parse_scenes", methods=["POST"])
def parse_scenes():
    project_id = request.form.get("project_id")
    chapter_number = request.form.get("chapter_number")
    
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT content FROM chapters WHERE project_id=? AND chapter_number=?", (project_id, chapter_number))
        row = cur.fetchone()
        
    if not row or not row[0]:
        return jsonify({"error": "Chapter content not found"}), 404
        
    paragraphs = [p.strip() for p in row[0].split("\n") if p.strip()]
    scenes = []
    
    # Check what files already exist locally for preview maps
    for idx, p_text in enumerate(paragraphs):
        video_filename = f"static/scene_{project_id}_{chapter_number}_{idx}.mp4"
        scenes.append({
            "index": idx,
            "text": p_text,
            "exists": os.path.exists(video_filename),
            "video_url": f"/{video_filename}" if os.path.exists(video_filename) else None
        })
        
    return jsonify({"scenes": scenes})

# --- Standalone Isolated Scene Renderer ---
def build_single_scene_worker(project_id, chapter_number, idx, paragraph_text, voice_name):
    global app_state
    target_video_path = f"static/scene_{project_id}_{chapter_number}_{idx}.mp4"
    temp_dir = f"static/tmp_{project_id}_{chapter_number}_{idx}"
    os.makedirs(temp_dir, exist_ok=True)
    
    try:
        voice_id = VOICE_MAP.get(voice_name, "af_heart")
        audio_path = f"{temp_dir}/audio.wav"
        generate_voice_audio(paragraph_text, voice_id, audio_path)
        
        kw_prompt = f"Provide 2 keywords representing visual concepts for a stock video search. Output keywords separated by a space only: '{paragraph_text[:300]}'"
        search_query = call_api(kw_prompt).strip().replace('"', '')
        
        headers = {"Authorization": PEXELS_API_KEY}
        pexels_url = f"https://api.pexels.com/videos/search?query={requests.utils.quote(search_query)}&per_page=1"
        video_url = None
        
        try:
            res = requests.get(pexels_url, headers=headers, timeout=10).json()
            if res.get("videos"):
                video_files = res["videos"][0].get("video_files", [])
                # Optimization: Target Standard HD (1280x720) or Mobile profiles for speed
                for vf in video_files:
                    if vf.get("width") == 1280 or "hd" in vf.get("quality", ""):
                        video_url = vf["link"]
                        break
                if not video_url and video_files:
                    video_url = video_files[0]["link"]
        except:
            pass
            
        if not video_url: # Generic fallbacks
            res = requests.get("https://api.pexels.com/videos/search?query=abstract&per_page=1", headers=headers).json()
            video_url = res["videos"][0]["video_files"][0]["link"]

        download_raw_video = f"{temp_dir}/raw.mp4"
        v_res = requests.get(video_url, stream=True)
        with open(download_raw_video, "wb") as f:
            for chunk in v_res.iter_content(chunk_size=8192): f.write(chunk)
            
        audio_clip = AudioFileClip(audio_path)
        video_clip = VideoFileClip(download_raw_video)
        
        if video_clip.duration < audio_clip.duration:
            video_clip = video_clip.loop(duration=audio_clip.duration)
        else:
            video_clip = video_clip.subclipped(0, audio_clip.duration)
            
        video_clip = video_clip.with_audio(audio_clip)
        
        # Performance Settings: preset="ultrafast" reduces compilation overhead by up to 300%
        video_clip.write_videofile(target_video_path, fps=24, codec="libx264", audio_codec="aac", preset="ultrafast", logger=None, threads=1)
        
        audio_clip.close()
        video_clip.close()
        app_state["status_text"] = f"Scene {idx+1} Render Complete!"
    except Exception as e:
        app_state["status_text"] = f"Error building scene {idx+1}: {str(e)}"
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        app_state["is_processing"] = False

@app.route("/generate_scene_clip", methods=["POST"])
def generate_scene_clip():
    if app_state["is_processing"]: return jsonify({"status": "busy"})
    
    project_id = request.form.get("project_id")
    chapter_number = request.form.get("chapter_number")
    idx = request.form.get("index")
    text = request.form.get("text")
    voice = request.form.get("voice")
    
    app_state["is_processing"] = True
    app_state["status_text"] = f"Compiling Isolated Scene {int(idx)+1}..."
    
    threading.Thread(target=build_single_scene_worker, args=(project_id, chapter_number, idx, text, voice)).start()
    return jsonify({"status": "started"})

# --- Explicit Scene Clip Deletion ---
@app.route("/delete_scene_clip", methods=["POST"])
def delete_scene_clip():
    project_id = request.form.get("project_id")
    chapter_number = request.form.get("chapter_number")
    idx = request.form.get("index")
    target_file = f"static/scene_{project_id}_{chapter_number}_{idx}.mp4"
    
    if os.path.exists(target_file):
        os.remove(target_file)
        return jsonify({"status": "deleted"})
    return jsonify({"status": "not_found"}), 404

# --- Fast Composite Stitch Engine ---
def run_timeline_stitch_worker(project_id, chapter_number, selected_indices):
    global app_state
    try:
        clips = []
        for idx in selected_indices:
            file_path = f"static/scene_{project_id}_{chapter_number}_{idx}.mp4"
            if os.path.exists(file_path):
                clips.append(VideoFileClip(file_path))
                
        if not clips:
            app_state["status_text"] = "Merge error: No active clip assets checked."
            app_state["is_processing"] = False
            return
            
        app_state["status_text"] = "Stitching timeline selections instantly..."
        output_path = f"static/Final_Compilation_Proj_{project_id}_Ch{chapter_number}.mp4"
        
        final_video = concatenate_videoclips(clips, method="compose")
        final_video.write_videofile(output_path, fps=24, codec="libx264", audio_codec="aac", preset="ultrafast", logger=None, threads=1)
        
        final_video.close()
        for c in clips: c.close()
        
        app_state["status_text"] = "Timeline composition finished!"
        app_state["last_generated_video"] = output_path
    except Exception as e:
        app_state["status_text"] = f"Stitch Error: {str(e)}"
    finally:
        app_state["is_processing"] = False

@app.route("/merge_selected_scenes", methods=["POST"])
def merge_selected_scenes():
    if app_state["is_processing"]: return jsonify({"status": "busy"})
    
    project_id = request.form.get("project_id")
    chapter_number = request.form.get("chapter_number")
    indices_raw = request.form.getlist("indices[]")
    
    selected_indices = [int(x) for x in indices_raw]
    if not selected_indices:
        return jsonify({"error": "No scenes selected"}), 400
        
    app_state["is_processing"] = True
    app_state["status_text"] = "Running Master Compilation..."
    
    threading.Thread(target=run_timeline_stitch_worker, args=(project_id, chapter_number, selected_indices)).start()
    return jsonify({"status": "started"})

# --- Base Legacy App Fallbacks ---
@app.route("/", methods=["GET"])
def index():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, topic FROM project ORDER BY id DESC")
        projects = cur.fetchall()
    project_options = "".join([f'<option value="{p[0]}">{p[1]}</option>' for p in projects])
    return render_template_string(HTML_TEMPLATE, project_options=project_options)

@app.route("/status", methods=["GET"])
def status(): return jsonify(app_state)

@app.route("/generate_outline", methods=["POST"])
def generate_outline():
    if app_state["is_processing"]: return jsonify({"status": "busy"})
    topic = request.form.get("topic")
    tone = request.form.get("tone", "Cinematic")
    app_state["is_processing"] = True
    app_state["status_text"] = "Drafting Structure Outline..."
    
    def worker():
        global app_state
        try:
            p = f"Create a 5-chapter script breakdown for a {tone} podcast: '{topic}'. Format items as: Chapter X: Title. Separate with clear line breaks."
            outline = call_api(p)
            with get_db() as conn:
                conn.cursor().execute("INSERT INTO project (topic, outline) VALUES (?, ?)", (topic, outline))
                conn.commit()
            app_state["status_text"] = "Outline crafted successfully."
        except Exception as e: app_state["status_text"] = str(e)
        finally: app_state["is_processing"] = False
        
    threading.Thread(target=worker).start()
    return jsonify({"status": "started"})

@app.route("/generate_content", methods=["POST"])
def generate_content():
    if app_state["is_processing"]: return jsonify({"status": "busy"})
    project_id = request.form.get("project_id")
    chapter_title = request.form.get("chapter_title")
    
    app_state["is_processing"] = True
    app_state["status_text"] = "Writing High-Fidelity Paragraph Elements..."
    
    def worker():
        global app_state
        try:
            content = call_api(f"Write a 4-paragraph continuous runtime voice narrative script for: '{chapter_title}'. Separate each paragraph with a single crisp newline.")
            with get_db() as conn:
                cur = conn.cursor()
                cur.execute("SELECT MAX(chapter_number) FROM chapters WHERE project_id=?", (project_id,))
                max_ch = cur.fetchone()[0]
                next_ch = (max_ch + 1) if max_ch else 1
                cur.execute("INSERT INTO chapters (project_id, chapter_number, content, summary) VALUES (?, ?, ?, ?)", (project_id, next_ch, content, ""))
                conn.commit()
            app_state["status_text"] = f"Chapter {next_ch} Created!"
        except Exception as e: app_state["status_text"] = str(e)
        finally: app_state["is_processing"] = False
        
    threading.Thread(target=worker).start()
    return jsonify({"status": "started"})

@app.route("/load_project", methods=["GET"])
def load_project():
    pid = request.args.get("id")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT outline FROM project WHERE id=?", (pid,))
        outline = cur.fetchone()
        cur.execute("SELECT chapter_number, content FROM chapters WHERE project_id=? ORDER BY chapter_number ASC", (pid,))
        ch_rows = cur.fetchall()
    return jsonify({"outline": outline[0] if outline else "", "chapters": [{"number": r[0], "content": r[1]} for r in ch_rows]})

# --- Advanced Modern Web Dashboard UI Template ---
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Narrative Studio Pro (Timeline Config Edition)</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background-color: #111; color: #e5e5e5; font-family: 'Segoe UI', sans-serif; }
        .card { background-color: #1a1a1a; border: 1px solid #2e2e2e; }
        textarea, select, input { background-color: #252525 !important; color: #fff !important; border: 1px solid #3a3a3a !important; }
        .scene-box { border-left: 4px solid #666; background-color: #222; padding: 15px; margin-bottom: 12px; border-radius: 4px; }
        .scene-box.compiled { border-left-color: #198754; background-color: #1c2821; }
        video { background: #000; border-radius: 4px; }
    </style>
</head>
<body class="py-4">
<div class="container">
    <div class="d-flex justify-content-between align-items-center mb-4">
        <h3>🎬 Narrative Studio Pro <span class="badge bg-primary fs-6">Timeline Editor Mode</span></h3>
        <div class="d-flex align-items-center">
            <select id="projectSelector" class="form-select form-select-sm me-2" style="width: 220px;">{{ project_options|safe }}</select>
            <button id="btnLoadProject" class="btn btn-sm btn-primary">Load</button>
        </div>
    </div>

    <div class="alert alert-info py-2 d-flex justify-content-between align-items-center">
        <span id="statusLabel">Status: Ready.</span>
        <div id="mediaDownloadContainer"></div>
    </div>

    <div class="row g-3">
        <div class="col-md-3">
            <div class="card p-3 mb-3">
                <h6>1. Setup Script</h6>
                <input type="text" id="inputTopic" class="form-control form-control-sm mb-2" placeholder="Topic Concept...">
                <button id="btnCreateOutline" class="btn btn-sm btn-outline-primary w-100">Draft Strategy</button>
            </div>
            <div class="card p-3">
                <h6>2. Mastering Global Voice</h6>
                <select id="selectVoice" class="form-select form-select-sm mb-3">
                    <option>US - Female (Ava)</option>
                    <option>US - Male (Andrew)</option>
                    <option>UK - Female (Sonia)</option>
                    <option>UK - Male (Ryan)</option>
                </select>
                <div class="btn-group btn-group-sm w-100">
                    <button id="btnViewOutline" class="btn btn-dark active">Outline View</button>
                    <button id="btnViewContent" class="btn btn-dark">Scene Timeline</button>
                </div>
            </div>
        </div>

        <div class="col-md-9">
            <div class="card p-3">
                <div id="wrapperOutlineView">
                    <h5>Project Structural Blueprint</h5>
                    <textarea id="mainWorkspaceTextArea" class="form-control mb-3" style="min-height: 300px;"></textarea>
                    <div class="input-group input-group-sm">
                        <input type="text" id="inputChapterTitle" class="form-control" placeholder="Target Heading Content Title...">
                        <button id="btnGenerateChapterContent" class="btn btn-success">Draft Script Chapter</button>
                    </div>
                </div>

                <div id="wrapperTimelineView" class="d-none">
                    <div class="d-flex justify-content-between align-items-center mb-3">
                        <h5>Chapter Block Pipeline Timeline</h5>
                        <div class="d-flex align-items-center gap-2">
                            <select id="selectChapterTrack" class="form-select form-select-sm" style="width: 140px;" onchange="loadChapterScenes()"></select>
                            <button id="btnMasterMerge" class="btn btn-sm btn-danger font-weight-bold">Merge Checked Clips</button>
                        </div>
                    </div>
                    <div id="timelineContainer"></div>
                </div>
            </div>
        </div>
    </div>
</div>

<script>
    let currentProjectId = null;
    let currentViewMode = 'outline';
    let cachedData = { outline: "", chapters: [] };

    document.getElementById('btnCreateOutline').addEventListener('click', () => {
        let fd = new FormData(); fd.append('topic', document.getElementById('inputTopic').value);
        fetch('/generate_outline', { method: 'POST', body: fd }); setTimeout(pollStatus, 1000);
    });

    document.getElementById('btnLoadProject').addEventListener('click', () => {
        currentProjectId = document.getElementById('projectSelector').value;
        if (currentProjectId) {
            fetch(`/load_project?id=${currentProjectId}`).then(r => r.json()).then(data => {
                cachedData = data;
                let options = data.chapters.map(ch => `<option value="${ch.number}">Chapter ${ch.number}</option>`).join('');
                document.getElementById('selectChapterTrack').innerHTML = options || '<option value="">No Chapters</option>';
                renderViews();
            });
        }
    });

    document.getElementById('btnGenerateChapterContent').addEventListener('click', () => {
        let fd = new FormData(); fd.append('project_id', currentProjectId); fd.append('chapter_title', document.getElementById('inputChapterTitle').value);
        fetch('/generate_content', { method: 'POST', body: fd }); setTimeout(pollStatus, 1000);
    });

    function renderViews() {
        if(currentViewMode === 'outline') {
            document.getElementById('wrapperOutlineView').classList.remove('d-none');
            document.getElementById('wrapperTimelineView').classList.add('d-none');
            document.getElementById('mainWorkspaceTextArea').value = cachedData.outline;
        } else {
            document.getElementById('wrapperOutlineView').classList.add('d-none');
            document.getElementById('wrapperTimelineView').classList.remove('d-none');
            loadChapterScenes();
        }
    }

    function loadChapterScenes() {
        let chNum = document.getElementById('selectChapterTrack').value;
        if (!chNum) return;
        let fd = new FormData(); fd.append('project_id', currentProjectId); fd.append('chapter_number', chNum);
        fetch('/parse_scenes', { method: 'POST', body: fd }).then(r => r.json()).then(res => {
            let html = "";
            res.scenes.forEach(scene => {
                html += `
                <div class="scene-box ${scene.exists ? 'compiled' : ''} id="box_${scene.index}">
                    <div class="row align-items-center g-2">
                        <div class="col-md-1 text-center">
                            <input type="checkbox" class="form-check-input scene-check" value="${scene.index}" ${scene.exists ? 'checked': 'disabled'}>
                        </div>
                        <div class="col-md-7">
                            <p class="small mb-1 text-white">${scene.text}</p>
                            <div class="d-flex gap-2">
                                <button class="btn btn-xs btn-success py-0 px-2" style="font-size:11px;" onclick="compileScene(${scene.index}, \`${scene.text.replace(/'/g, "\\'")}\`)">🎬 Build Clip</button>
                                ${scene.exists ? `<button class="btn btn-xs btn-outline-danger py-0 px-2" style="font-size:11px;" onclick="deleteScene(${scene.index})">🗑️ Delete Clip</button>` : ''}
                            </div>
                        </div>
                        <div class="col-md-4 text-end">
                            ${scene.exists ? `<video src="${scene.video_url}?t=${Date.now()}" width="100%" controls style="max-height:90px;"></video>` : '<span class="text-muted small">No Video Compiled</span>'}
                        </div>
                    </div>
                </div>`;
            });
            document.getElementById('timelineContainer').innerHTML = html || "<p class='text-muted'>Empty</p>";
        });
    }

    window.compileScene = function(idx, text) {
        let fd = new FormData();
        fd.append('project_id', currentProjectId);
        fd.append('chapter_number', document.getElementById('selectChapterTrack').value);
        fd.append('index', idx);
        fd.append('text', text);
        fd.append('voice', document.getElementById('selectVoice').value);
        fetch('/generate_scene_clip', { method: 'POST', body: fd });
        setTimeout(pollStatus, 1000);
    };

    window.deleteScene = function(idx) {
        let fd = new FormData();
        fd.append('project_id', currentProjectId);
        fd.append('chapter_number', document.getElementById('selectChapterTrack').value);
        fd.append('index', idx);
        fetch('/delete_scene_clip', { method: 'POST', body: fd }).then(() => loadChapterScenes());
    };

    document.getElementById('btnMasterMerge').addEventListener('click', () => {
        let checks = document.querySelectorAll('.scene-check:checked');
        let fd = new FormData();
        fd.append('project_id', currentProjectId);
        fd.append('chapter_number', document.getElementById('selectChapterTrack').value);
        checks.forEach(c => fd.append('indices[]', c.value));
        fetch('/merge_selected_scenes', { method: 'POST', body: fd });
        setTimeout(pollStatus, 1000);
    });

    document.getElementById('btnViewOutline').addEventListener('click', (e) => { toggleTabs(e, 'outline'); });
    document.getElementById('btnViewContent').addEventListener('click', (e) => { toggleTabs(e, 'content'); });

    function toggleTabs(e, mode) {
        document.querySelectorAll('.btn-group .btn').forEach(b => b.classList.remove('active'));
        e.target.classList.add('active');
        currentViewMode = mode;
        renderViews();
    }

    function pollStatus() {
        fetch('/status').then(r => r.json()).then(state => {
            document.getElementById('statusLabel').innerText = "Status: " + state.status_text;
            let dHtml = "";
            if (state.last_generated_video) {
                dHtml += `<a href="/${state.last_generated_video}" class="btn btn-sm btn-success text-white" download>⬇ Download Movie Compilation</a>`;
            }
            document.getElementById('mediaDownloadContainer').innerHTML = dHtml;
            if (state.is_processing) {
                setTimeout(pollStatus, 2000);
            } else {
                loadChapterScenes();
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