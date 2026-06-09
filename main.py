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

# --- Decorators ---
def retry_on_failure(max_retries=MAX_RETRIES, delay=2):
    """Decorator for automatic retry logic"""
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            for attempt in range(max_retries):
                try:
                    return func(*args, **kwargs)
                except Exception as e:
                    if attempt == max_retries - 1:
                        logger.error(f"Failed after {max_retries} attempts: {str(e)}")
                        raise
                    logger.warning(f"Attempt {attempt + 1} failed, retrying: {str(e)}")
                    threading.Event().wait(delay)
        return wrapper
    return decorator

def safe_async_handler(func):
    """Decorator for safe async operations"""
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            logger.error(f"Error in {func.__name__}: {str(e)}", exc_info=True)
            raise
        finally:
            gc.collect()
    return wrapper

# --- Database Management ---
def get_db():
    conn = sqlite3.connect(DB_NAME, check_same_thread=False)
    return conn

def init_db():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS project (
            id INTEGER PRIMARY KEY,
            topic TEXT NOT NULL,
            outline TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        cur.execute("""CREATE TABLE IF NOT EXISTS chapters (
            id INTEGER PRIMARY KEY,
            project_id INTEGER NOT NULL,
            chapter_number INTEGER NOT NULL,
            content TEXT,
            summary TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(project_id) REFERENCES project(id)
        )""")
        conn.commit()
    logger.info("Database initialized")

init_db()

# --- Core Helper Logics ---
@retry_on_failure(max_retries=MAX_RETRIES)
def call_api(prompt, tone="Cinematic", timeout=REQUEST_TIMEOUT):
    """Network-hardened API call with required headers and logging"""
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "http://localhost:5000",  # Required by OpenRouter
        "X-Title": "AutoMovie App"                # Required by OpenRouter
    }
    
    # Switch 'openrouter/auto' to a specific model if it continues to fail
    payload = {
        "model": "meta-llama/llama-3.1-8b-instruct", 
        "messages": [
            {
                "role": "system",
                "content": "Professional non-fiction book author. No markdown formatting. Standard paragraphs only."
            },
            {"role": "user", "content": prompt}
        ]
    }
    
    try:
        response = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            json=payload,
            headers=headers,
            timeout=timeout
        )
        
        # This will raise an exception for 4xx/5xx errors
        response.raise_for_status()
        
        result = response.json()
        
        if "choices" not in result or not result["choices"]:
            raise ValueError(f"Invalid API response structure: {result}")
        
        return result["choices"][0]["message"]["content"]
        
    except requests.exceptions.HTTPError as e:
        # This logs the specific error message from OpenRouter (e.g., 'Invalid Model', 'Insufficient Credits')
        logger.error(f"API HTTP Error: {response.status_code} - {response.text}")
        raise
    except Exception as e:
        logger.error(f"API request failed: {str(e)}")
        raise

# --- Async TTS Worker ---
async def generate_audio_async(text, voice_id, filename):
    """Generate TTS audio with error handling"""
    try:
        communicate = edge_tts.Communicate(text, voice_id)
        await communicate.save(filename)
        logger.info(f"Audio generated: {filename}")
    except Exception as e:
        logger.error(f"TTS generation failed: {str(e)}")
        raise

# --- Background Threads ---
@safe_async_handler
def run_outline_logic(topic, tone):
    global app_state
    try:
        app_state["current_task"] = f"Generating outline for '{topic}'"
        logger.info(app_state["current_task"])
        
        prompt = (
            f"Create a 10-chapter table of content for a {tone} podcast: '{topic}'.\n"
            "CRITICAL: For EACH chapter, provide exactly 2 specific sub-beats/subheadings starting with a hyphen (-).\n"
            "Format: Chapter X: [Chapter Title]\n- Sub-beat 1\n- Sub-beat 2\n"
            "Do NOT use markdown (* or #). Standard descriptive ebook format only."
        )
        
        outline = call_api(prompt, tone, timeout=120)
        
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO project (topic, outline) VALUES (?, ?)", (topic, outline))
            conn.commit()
            project_id = cur.lastrowid
        
        app_state["status_text"] = "✓ Outline created successfully"
        app_state["current_project_id"] = project_id
        logger.info(f"Project created: ID={project_id}")
    except Exception as e:
        error_msg = f"Outline generation failed: {str(e)}"
        app_state["status_text"] = error_msg
        app_state["error"] = error_msg
        logger.error(error_msg, exc_info=True)
    finally:
        app_state["is_processing"] = False
        app_state["current_task"] = None

@safe_async_handler
def run_chapter_logic(project_id, tone):
    global app_state
    try:
        app_state["current_task"] = f"Writing chapter for project {project_id}"
        logger.info(app_state["current_task"])
        
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT topic, outline FROM project WHERE id=?", (project_id,))
            row = cur.fetchone()
        
        if not row:
            raise ValueError("Project not found")
        
        topic, outline = row
        
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT MAX(chapter_number) FROM chapters WHERE project_id=?", (project_id,))
            next_ch = (cur.fetchone()[0] or 0) + 1
        
        pattern = rf"Chapter {next_ch}:(.*?)(?=Chapter {next_ch + 1}:|$)"
        match = re.search(pattern, outline, re.DOTALL | re.IGNORECASE)
        
        if not match:
            raise ValueError(f"Chapter {next_ch} not found in outline")
        
        subheadings = [s.strip() for s in match.group(1).split('\n') if s.strip().startswith('-')]
        
        if not subheadings:
            raise ValueError("No subheadings found in chapter outline")
        
        chapter_full_text = ""
        current_context = "This is the very beginning of the chapter."
        
        for idx, sub in enumerate(subheadings):
            app_state["status_text"] = f"Generating Ch {next_ch} - Part {idx+1}/{len(subheadings)}..."
            app_state["progress"] = int((idx / len(subheadings)) * 100)
            
            chunk_prompt = (
                f"Book: {topic}. Chapter: {next_ch}. Current Sub-Beat: {sub}.\n"
                f"Narrative Status: {current_context}\n"
                f"Write a 500-word descriptive narrative for this part."
            )
            
            section_text = call_api(chunk_prompt, tone, timeout=180)
            chapter_full_text += f"\n\n{section_text}"
            
            current_context = call_api(
                f"Summarize narrative state: {section_text[:1000]}",
                tone,
                timeout=60
            )
        
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO chapters (project_id, chapter_number, content, summary) VALUES (?,?,?,?)",
                (project_id, next_ch, chapter_full_text.strip(), current_context)
            )
            conn.commit()
        
        app_state["status_text"] = f"✓ Chapter {next_ch} completed"
        app_state["progress"] = 100
        logger.info(f"Chapter {next_ch} created for project {project_id}")
    except Exception as e:
        error_msg = f"Chapter generation failed: {str(e)}"
        app_state["status_text"] = error_msg
        app_state["error"] = error_msg
        logger.error(error_msg, exc_info=True)
    finally:
        app_state["is_processing"] = False
        app_state["current_task"] = None

@safe_async_handler
def run_tts_logic(text, voice_name, project_id, view_mode):
    global app_state
    try:
        app_state["current_task"] = "Generating audio..."
        logger.info(app_state["current_task"])
        
        v_id = VOICE_MAP.get(voice_name, "en-US-AndrewNeural")
        os.makedirs("static", exist_ok=True)
        
        filename = f"static/Story_{project_id}_{view_mode}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.mp3"
        
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(generate_audio_async(text, v_id, filename))
        
        app_state["status_text"] = "✓ Audio generated successfully"
        app_state["last_generated_audio"] = filename
        logger.info(f"Audio file: {filename}")
    except Exception as e:
        error_msg = f"Audio generation failed: {str(e)}"
        app_state["status_text"] = error_msg
        app_state["error"] = error_msg
        logger.error(error_msg, exc_info=True)
    finally:
        app_state["is_processing"] = False
        app_state["current_task"] = None

@safe_async_handler
def run_video_generation_pipeline(storyboard_data, voice_name, project_id):
    global app_state
    video_clips = []
    final_timeline = None
    temp_dir = f"{VIDEO_TEMP_DIR}/project_{project_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    
    try:
        app_state["current_task"] = "Video pipeline starting..."
        os.makedirs(temp_dir, exist_ok=True)
        logger.info(f"Created temp directory: {temp_dir}")
        
        v_id = VOICE_MAP.get(voice_name, "en-US-AndrewNeural")
        valid_scenes = 0
        
        for idx, item in enumerate(storyboard_data):
            try:
                paragraph_text = item.get('text', '').strip()
                video_url = item.get('video_url')
                
                if not paragraph_text or not video_url:
                    logger.warning(f"Scene {idx + 1} skipped - missing data")
                    continue
                
                app_state["status_text"] = f"Processing scene {idx + 1}/{len(storyboard_data)}..."
                app_state["progress"] = int((idx / len(storyboard_data)) * 100)
                
                # Generate audio
                audio_path = f"{temp_dir}/audio_{idx}.mp3"
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop.run_until_complete(generate_audio_async(paragraph_text, v_id, audio_path))
                
                # Download video
                video_path = f"{temp_dir}/video_{idx}.mp4"
                try:
                    v_res = requests.get(video_url, stream=True, timeout=30)
                    v_res.raise_for_status()
                    with open(video_path, 'wb') as f:
                        for chunk in v_res.iter_content(chunk_size=1024*1024):
                            if chunk:
                                f.write(chunk)
                    logger.info(f"Downloaded video for scene {idx + 1}")
                except requests.RequestException as e:
                    logger.error(f"Download failed for scene {idx + 1}: {str(e)}")
                    continue
                
                # Merge audio and video
                try:
                    audio_clip = AudioFileClip(audio_path)
                    video_clip = VideoFileClip(video_path)
                    
                    if video_clip.duration < audio_clip.duration:
                        video_clip = video_clip.speedx(audio_clip.duration / video_clip.duration)
                    else:
                        video_clip = video_clip.subclip(0, min(audio_clip.duration, video_clip.duration))
                    
                    video_clip = video_clip.set_audio(audio_clip)
                    video_clips.append(video_clip)
                    valid_scenes += 1
                    logger.info(f"Merged scene {idx + 1}")
                except Exception as e:
                    logger.error(f"Merge failed for scene {idx + 1}: {str(e)}")
                    continue
            
            except Exception as e:
                logger.error(f"Scene {idx + 1} error: {str(e)}")
                continue
        
        if video_clips and valid_scenes > 0:
            try:
                app_state["status_text"] = f"Compiling {valid_scenes} scenes into video..."
                final_timeline = concatenate_videoclips(video_clips, method="compose")
                
                output_filename = f"static/Rendered_Project_{project_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.mp4"
                app_state["status_text"] = "Rendering MP4 (this may take several minutes)..."
                
                final_timeline.write_videofile(
                    output_filename,
                    fps=24,
                    codec="libx264",
                    audio_codec="aac",
                    verbose=False,
                    logger=None
                )
                
                app_state["status_text"] = f"✓ Video completed: {output_filename}"
                app_state["last_generated_video"] = output_filename
                app_state["progress"] = 100
                logger.info(f"Video file: {output_filename}")
            except Exception as e:
                error_msg = f"Rendering failed: {str(e)}"
                logger.error(error_msg, exc_info=True)
                app_state["status_text"] = error_msg
                app_state["error"] = error_msg
        else:
            error_msg = f"Pipeline failed: Only {valid_scenes}/{len(storyboard_data)} valid scenes"
            logger.warning(error_msg)
            app_state["status_text"] = error_msg
            app_state["error"] = error_msg
    
    except Exception as e:
        error_msg = f"Pipeline failure: {str(e)}"
        app_state["status_text"] = error_msg
        app_state["error"] = error_msg
        logger.error(error_msg, exc_info=True)
    finally:
        try:
            if final_timeline:
                final_timeline.close()
            for clip in video_clips:
                try:
                    if clip.audio:
                        clip.audio.close()
                    clip.close()
                except:
                    pass
            if os.path.exists(temp_dir):
                shutil.rmtree(temp_dir, ignore_errors=True)
                logger.info(f"Cleaned up: {temp_dir}")
        except Exception as e:
            logger.error(f"Cleanup error: {str(e)}")
        
        app_state["is_processing"] = False
        app_state["current_task"] = None
        gc.collect()

# --- Web Endpoints ---
@app.route('/')
def index():
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, topic FROM project ORDER BY id DESC LIMIT 50")
            projects = cur.fetchall()
        return render_template_string(HTML_TEMPLATE, projects=projects, voice_map=VOICE_MAP)
    except Exception as e:
        logger.error(f"Index error: {str(e)}")
        return jsonify({"error": "Server error"}), 500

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
            return jsonify({"content": "Project not found.", "topic": ""}), 404
        
        topic, outline = p_row
        
        if view_mode == 'outline':
            return jsonify({"content": outline, "topic": topic})
        else:
            with get_db() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT chapter_number, content FROM chapters WHERE project_id=? ORDER BY chapter_number",
                    (project_id,)
                )
                rows = cur.fetchall()
            
            content = "\n\n".join([f"--- CHAPTER {ch} ---\n{cnt}" for ch, cnt in rows]) if rows else "No content yet."
            return jsonify({"content": content, "topic": topic})
    except Exception as e:
        logger.error(f"get_project error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/api/suggest_videos', methods=['POST'])
def suggest_videos():
    try:
        if not PEXELS_API_KEY:
            return jsonify({"error": "Pexels API Key not configured"}), 400
        
        data = request.json
        paragraph = data.get('text', '').strip()
        
        if not paragraph:
            return jsonify({"videos": []})
        
        kw_prompt = f"Extract 2 search keywords for stock video from: '{paragraph[:300]}'. Output only keywords separated by space."
        search_query = call_api(kw_prompt).strip().replace('"', '')
        
        headers = {"Authorization": PEXELS_API_KEY}
        url = f"https://api.pexels.com/videos/search?query={search_query}&per_page=4&orientation=landscape"
        
        try:
            res = requests.get(url, headers=headers, timeout=10).json()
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
            logger.error(f"Pexels API error: {str(e)}")
            return jsonify({"videos": [], "error": str(e)})
    except Exception as e:
        logger.error(f"suggest_videos error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/api/merge_video', methods=['POST'])
def merge_video():
    global app_state
    try:
        if app_state["is_processing"]:
            return jsonify({"error": "System is processing another request"}), 400
        
        data = request.json
        storyboard_data = data.get('storyboard', [])
        voice = data.get('voice')
        project_id = data.get('project_id')
        
        if not storyboard_data or not project_id:
            return jsonify({"error": "Missing required parameters"}), 400
        
        app_state["is_processing"] = True
        app_state["error"] = None
        app_state["last_generated_video"] = None
        app_state["status_text"] = "Initializing video pipeline..."
        
        threading.Thread(
            target=run_video_generation_pipeline,
            args=(storyboard_data, voice, project_id),
            daemon=True
        ).start()
        
        return jsonify({"success": True})
    except Exception as e:
        logger.error(f"merge_video error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/api/status', methods=['GET'])
def get_status():
    return jsonify(app_state)

@app.route('/api/build_outline', methods=['POST'])
def build_outline():
    global app_state
    try:
        if app_state["is_processing"]:
            return jsonify({"error": "System is busy"}), 400
        
        data = request.json
        topic = data.get('topic', '').strip()
        tone = data.get('tone', 'Cinematic')
        
        if not topic:
            return jsonify({"error": "Topic is required"}), 400
        
        app_state["is_processing"] = True
        app_state["error"] = None
        app_state["status_text"] = "Building outline..."
        
        threading.Thread(target=run_outline_logic, args=(topic, tone), daemon=True).start()
        return jsonify({"success": True})
    except Exception as e:
        logger.error(f"build_outline error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/api/write_chapter', methods=['POST'])
def write_chapter():
    global app_state
    try:
        if app_state["is_processing"]:
            return jsonify({"error": "System is busy"}), 400
        
        data = request.json
        project_id = data.get('project_id')
        tone = data.get('tone', 'Cinematic')
        
        if not project_id:
            return jsonify({"error": "Project ID required"}), 400
        
        app_state["is_processing"] = True
        app_state["error"] = None
        app_state["status_text"] = "Writing chapter..."
        
        threading.Thread(target=run_chapter_logic, args=(project_id, tone), daemon=True).start()
        return jsonify({"success": True})
    except Exception as e:
        logger.error(f"write_chapter error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/api/export_audio', methods=['POST'])
def export_audio():
    global app_state
    try:
        if app_state["is_processing"]:
            return jsonify({"error": "System is busy"}), 400
        
        data = request.json
        text = data.get('text', '').strip()
        voice = data.get('voice')
        project_id = data.get('project_id')
        view_mode = data.get('view_mode', 'outline')
        
        if not text or not project_id:
            return jsonify({"error": "Text and project ID required"}), 400
        
        app_state["is_processing"] = True
        app_state["error"] = None
        app_state["status_text"] = "Generating audio..."
        
        threading.Thread(
            target=run_tts_logic,
            args=(text, voice, project_id, view_mode),
            daemon=True
        ).start()
        
        return jsonify({"success": True})
    except Exception as e:
        logger.error(f"export_audio error: {str(e)}")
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
            
            cur.execute(
                "SELECT chapter_number, content FROM chapters WHERE project_id=? ORDER BY chapter_number",
                (project_id,)
            )
            
            for num, content in cur.fetchall():
                doc.add_heading(f"Chapter {num}", level=1)
                doc.add_paragraph(content)
        
        name = f"{topic[:20].replace(' ', '_')}.docx"
        path = os.path.join("static", name)
        doc.save(path)
        
        logger.info(f"DOCX exported: {path}")
        return send_file(path, as_attachment=True)
    except Exception as e:
        logger.error(f"download_docx error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.errorhandler(404)
def not_found(error):
    return jsonify({"error": "Endpoint not found"}), 404

@app.errorhandler(500)
def server_error(error):
    logger.error(f"Server error: {str(error)}")
    return jsonify({"error": "Internal server error"}), 500

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>AutoMovie - AI YouTube Video Generator</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        * { transition: all 0.3s ease; }
        body { background: linear-gradient(135deg, #050508 0%, #1a1c24 100%); color: #f1f1f5; font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; min-height: 100vh; }
        .container { max-width: 1200px; margin-top: 30px; }
        .card { background-color: #0f1017; border: 1px solid #1a1c24; border-radius: 12px; box-shadow: 0 4px 15px rgba(0,0,0,0.3); }
        .header-title { background: linear-gradient(135deg, #80b3ff 0%, #6633cc 100%); -webkit-background-clip: text; -webkit-text-fill-color: transparent; font-weight: bold; font-size: 2.5rem; text-shadow: 0 2px 10px rgba(128,179,255,0.2); }
        .form-control, .form-select { background-color: #0a0a0f; border: 1px solid #333; color: #fff; border-radius: 8px; }
        .form-control:focus, .form-select:focus { background-color: #12121a; border-color: #6633cc; box-shadow: 0 0 0 3px rgba(102,51,204,0.1); }
        .main-display { background-color: rgba(0,0,0,0.4); color: #f1f1f1; font-family: 'Courier New', monospace; font-size: 14px; min-height: 350px; border-radius: 8px; border: 1px solid #333; }
        .status-bar { font-size: 13px; color: #b0b0b5; background: linear-gradient(90deg, #0b0c10 0%, #1a1c24 100%); padding: 12px 15px; border-radius: 8px; border-left: 4px solid #ff8000; box-shadow: inset 0 1px 3px rgba(0,0,0,0.5); }
        .paragraph-block { border-left: 4px solid #336699; padding: 15px; margin-bottom: 20px; background: linear-gradient(135deg, #131520 0%, #1a1f2e 100%); border-radius: 8px; box-shadow: 0 2px 8px rgba(0,0,0,0.2); }
        .btn { border-radius: 8px; font-weight: 600; padding: 10px 20px; border: none; }
        .btn:hover { transform: translateY(-2px); box-shadow: 0 4px 12px rgba(0,0,0,0.3); }
        .btn:disabled { opacity: 0.5; cursor: not-allowed; transform: none; }
        .video-preview-card { cursor: pointer; border: 2px solid transparent; border-radius: 8px; transition: all 0.2s; }
        .video-preview-card:hover { box-shadow: 0 4px 12px rgba(51,102,153,0.3); }
        .video-preview-card.selected { border-color: #1a9966; box-shadow: 0 0 15px rgba(26,153,102,0.4); }
        .progress-bar { background: linear-gradient(90deg, #6633cc 0%, #336699 100%); }
        .badge-processing { animation: pulse 2s infinite; }
        @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.7; } }
        .error-message { color: #ff6b6b; padding: 12px; background-color: rgba(255,107,107,0.1); border-left: 3px solid #ff6b6b; border-radius: 4px; margin-bottom: 15px; }
        .success-message { color: #51cf66; padding: 12px; background-color: rgba(81,207,102,0.1); border-left: 3px solid #51cf66; border-radius: 4px; margin-bottom: 15px; }
    </style>
</head>
<body>
<div class="container pb-5">
    <div class="text-center my-4">
        <h1 class="header-title">🎬 AutoMovie</h1>
        <p class="text-muted mt-2">AI-Powered YouTube Video Generator</p>
    </div>
    
    <div class="card p-4 mb-4">
        <div class="row g-2">
            <div class="col-lg-9">
                <select id="projectSelector" class="form-select" style="font-size: 1rem;">
                    <option value="">📁 Select Existing Project</option>
                    {% for p in projects %}
                    <option value="{{ p[0] }}">{{ p[1][:50] }}</option>
                    {% endfor %}
                </select>
            </div>
            <div class="col-lg-3">
                <button class="btn btn-primary w-100" id="btnNew" style="background: linear-gradient(135deg, #336699 0%, #1a9966 100%);">
                    ➕ New Project
                </button>
            </div>
        </div>
    </div>

    <div class="card p-4 mb-4">
        <h5 class="mb-3">📝 Project Configuration</h5>
        <div class="row g-3 mb-3">
            <div class="col-lg-8">
                <input type="text" id="topicInput" class="form-control form-control-lg" placeholder="Enter your story theme or book title...">
            </div>
            <div class="col-lg-4">
                <select id="toneSpinner" class="form-select form-select-lg">
                    <option value="Cinematic">🎥 Cinematic</option>
                    <option value="Business">💼 Business</option>
                    <option value="Academic">📚 Academic</option>
                </select>
            </div>
        </div>
        
        <div class="row g-2 mb-3">
            <div class="col-lg-6">
                <button id="btnOutline" class="btn w-100 text-white" style="background: linear-gradient(135deg, #6633cc 0%, #4422aa 100%); font-size: 1rem;">
                    📋 Step 1: Build Outline
                </button>
            </div>
            <div class="col-lg-6">
                <button id="btnChapter" class="btn w-100 text-white" style="background: linear-gradient(135deg, #1a9966 0%, #117744 100%); font-size: 1rem;">
                    ✍️ Step 2: Write Chapter
                </button>
            </div>
        </div>
        
        <div class="row g-2">
            <div class="col-lg-6">
                <select id="voiceSelector" class="form-select form-select-lg">
                    {% for name in voice_map.keys() %}
                    <option value="{{ name }}">🎤 {{ name }}</option>
                    {% endfor %}
                </select>
            </div>
            <div class="col-lg-6">
                <button id="btnTts" class="btn w-100 text-white" style="background: linear-gradient(135deg, #ff8000 0%, #cc6600 100%); font-size: 1rem;">
                    🔊 Export Audio
                </button>
            </div>
        </div>
    </div>

    <div class="card p-4">
        <div class="d-flex justify-content-between align-items-center mb-3">
            <div class="btn-group" role="group">
                <button type="button" id="btnViewOutline" class="btn btn-outline-secondary btn-sm text-white active">📄 Outline</button>
                <button type="button" id="btnViewContent" class="btn btn-outline-secondary btn-sm text-white">📖 Content</button>
                <button type="button" id="btnViewVideo" class="btn btn-outline-info btn-sm text-white">🎬 Video</button>
            </div>
            <button id="btnDocx" class="btn btn-sm btn-secondary">💾 Export DOCX</button>
        </div>
        
        <div id="errorContainer" class="d-none"></div>
        <div id="successContainer" class="d-none"></div>
        
        <div id="statusBar" class="status-bar mb-3">
            ✅ Ready
        </div>
        
        <div id="progressContainer" class="d-none mb-3">
            <div class="progress">
                <div id="progressBar" class="progress-bar" style="width: 0%"></div>
            </div>
            <small id="progressText" class="text-muted"></small>
        </div>
        
        <div id="mediaDownloadContainer" class="mb-3"></div>
        
        <div id="standardTextContainer">
            <textarea id="mainDisplay" class="form-control main-display"></textarea>
        </div>

        <div id="videoStudioContainer" class="d-none">
            <div class="d-flex justify-content-between align-items-center mb-3">
                <h5 class="mb-0">🎞️ Scene Video Selection</h5>
                <button id="btnRenderVideo" class="btn btn-success btn-lg">▶️ Render Video to MP4</button>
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
    let pollInterval = null;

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

    function showError(message) {
        const container = document.getElementById('errorContainer');
        container.innerHTML = `<div class="error-message">${message}</div>`;
        container.classList.remove('d-none');
        setTimeout(() => container.classList.add('d-none'), 5000);
    }

    function showSuccess(message) {
        const container = document.getElementById('successContainer');
        container.innerHTML = `<div class="success-message">${message}</div>`;
        container.classList.remove('d-none');
        setTimeout(() => container.classList.add('d-none'), 5000);
    }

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
            })
            .catch(err => showError('Failed to load project'));
    }

    function clearForNew() {
        currentProjectId = null;
        document.getElementById('projectSelector').value = "";
        document.getElementById('topicInput').value = "";
        document.getElementById('mainDisplay').value = "";
        document.getElementById('statusBar').innerText = "✅ Ready for new project";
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
        
        localParagraphs = rawText.split('\\n\\n')
            .map(p => p.trim())
            .filter(p => p.length > 10 && !p.startsWith('---'));

        if(localParagraphs.length === 0) {
            track.innerHTML = "<div class='text-muted p-4 text-center'>Write content to generate scene segments</div>";
            return;
        }

        localParagraphs.forEach((para, index) => {
            const block = document.createElement('div');
            block.className = "paragraph-block";
            block.innerHTML = `
                <p class="mb-2"><strong>Scene ${index+1}:</strong> ${para.substring(0, 100)}...</p>
                <button class="btn btn-sm btn-outline-warning fetch-video-btn" data-scene-index="${index}">
                    🔍 Suggest Videos
                </button>
                <div id="suggestions_${index}" class="row g-2 my-2"></div>
            `;
            track.appendChild(block);
        });

        document.addEventListener('click', (e) => {
            if (e.target.classList.contains('fetch-video-btn')) {
                const index = parseInt(e.target.dataset.sceneIndex);
                fetchVideoSuggestions(index, e.target);
            }
            if (e.target.classList.contains('video-preview-card')) {
                const sceneIndex = parseInt(e.target.closest('div[id^="suggestions_"]').id.split('_')[1]);
                selectVideoClip(sceneIndex, e.target);
            }
        });
    }

 // Replace existing fetchVideoSuggestions(...) implementation with this improved version
function fetchVideoSuggestions(index, buttonEl) {
    buttonEl.disabled = true;
    buttonEl.innerText = "🔄 Searching...";
    const paraText = localParagraphs[index];
    const container = document.getElementById(`suggestions_${index}`);
    container.innerHTML = "<div class='text-info small'>⏳ Loading video previews...</div>";

    fetch('/api/suggest_videos', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ text: paraText })
    })
    .then(res => res.json())
    .then(data => {
        // Re-enable button so user can reload again
        buttonEl.disabled = false;
        buttonEl.innerText = `🔁 Refresh (${data.keyword_used || 'General'})`;
        container.innerHTML = "";
        if(!data.videos || data.videos.length === 0) {
            container.innerHTML = "<div class='text-danger small'>❌ No videos found</div>";
            return;
        }

        data.videos.forEach(vid => {
            const col = document.createElement('div');
            col.className = "col-3";
            col.innerHTML = `
                <div class="card bg-dark video-preview-card text-center" data-url="${vid.download_url}" style="padding:6px;">
                    <!-- HTML5 video preview (poster uses Pexels preview image) -->
                    <video class="w-100" src="${vid.download_url}" poster="${vid.preview_image}" style="height:120px; object-fit:cover; border-radius:6px;" preload="metadata" controls></video>
                    <div class="d-flex justify-content-between align-items-center mt-2">
                        <button class="btn btn-sm btn-outline-light select-scene-btn">Select</button>
                        <a class="btn btn-sm btn-success" href="${vid.download_url}" target="_blank" rel="noopener" download>⬇️ Download</a>
                    </div>
                </div>
            `;
            container.appendChild(col);

            // wire selection handler immediately so selection is responsive
            const selectBtn = col.querySelector('.select-scene-btn');
            selectBtn.addEventListener('click', (ev) => {
                // Deselect siblings
                container.querySelectorAll('.video-preview-card').forEach(c => c.classList.remove('selected'));
                // select current card
                const card = ev.currentTarget.closest('.video-preview-card');
                card.classList.add('selected');
            });
        });
    })
    .catch(err => {
        buttonEl.disabled = false;
        buttonEl.innerText = "🔁 Retry";
        container.innerHTML = "<div class='text-danger small'>Failed to fetch videos</div>";
        console.error('suggest_videos fetch error', err);
    });
}
    function selectVideoClip(sceneIndex, element) {
        const parent = document.getElementById(`suggestions_${sceneIndex}`);
        parent.querySelectorAll('.video-preview-card').forEach(c => c.classList.remove('selected'));
        element.classList.add('selected');
    }
function compileFinalVideo() {
    if(!currentProjectId) return showError("Select a project first!");

    const storyboardArray = [];
    const blocks = document.querySelectorAll('.paragraph-block');

    for(let i=0; i<blocks.length; i++) {
        // find a selected preview card inside this block (if any)
        const selectedClip = blocks[i].querySelector('.video-preview-card.selected');
        if(!selectedClip) {
            // skip unselected scene (do not abort)
            continue;
        }
        storyboardArray.push({
            text: localParagraphs[i],
            video_url: selectedClip.getAttribute('data-url')
        });
    }

    if(storyboardArray.length === 0) {
        return showError("No scenes selected. Choose at least one clip to render.");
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
        if (!topic) return showError("Enter a topic");
        
        const tone = document.getElementById('toneSpinner').value;
        fetch('/api/build_outline', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ topic, tone })
        }).then(() => pollStatus());
    }

    function writeChapter() {
        if(!currentProjectId) return showError("Create outline first!");
        const tone = document.getElementById('toneSpinner').value;
        fetch('/api/write_chapter', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ project_id: currentProjectId, tone })
        }).then(() => pollStatus());
    }

    function exportAudio() {
        if(!currentProjectId) return showError("Load or create a project!");
        const text = document.getElementById('mainDisplay').value;
        if (!text) return showError("No content to export");
        
        const voice = document.getElementById('voiceSelector').value;
        fetch('/api/export_audio', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ text, voice, project_id: currentProjectId, view_mode: currentViewMode })
        }).then(() => pollStatus());
    }

    function exportDocx() {
        if(!currentProjectId) return showError("No project loaded!");
        window.location.href = `/download/docx/${currentProjectId}`;
    }

    function pollStatus() {
        if (pollInterval) clearInterval(pollInterval);
        
        pollInterval = setInterval(() => {
            fetch('/api/status')
                .then(res => res.json())
                .then(state => {
                    isProcessing = state.is_processing;
                    
                    const statusEl = document.getElementById('statusBar');
                    if (state.current_task) {
                        statusEl.innerHTML = `<span class="badge-processing">⚙️</span> ${state.status_text}`;
                    } else {
                        statusEl.innerText = state.status_text;
                    }
                    
                    const progressEl = document.getElementById('progressContainer');
                    if (isProcessing && state.progress > 0) {
                        progressEl.classList.remove('d-none');
                        document.getElementById('progressBar').style.width = state.progress + '%';
                        document.getElementById('progressText').innerText = `${state.progress}% ${state.current_task || ''}`;
                    } else {
                        progressEl.classList.add('d-none');
                    }
                    
                    if (state.error) {
                        showError(state.error);
                    }
                    
                    const btns = ['btnOutline', 'btnChapter', 'btnTts', 'btnRenderVideo'];
                    btns.forEach(id => {
                        document.getElementById(id).disabled = isProcessing;
                    });
                    
                    if (state.current_project_id && currentProjectId !== state.current_project_id) {
                        currentProjectId = state.current_project_id;
                        refreshProjectDropdown();
                    }
                    
                    let downloadHtml = "";
                    if (state.last_generated_audio) {
                        downloadHtml += `<a href="${state.last_generated_audio}" class="btn btn-sm btn-success me-2" download>⬇️ MP3</a>`;
                    }
                    if (state.last_generated_video) {
                        downloadHtml += `<a href="${state.last_generated_video}" class="btn btn-sm btn-info" download>⬇️ MP4</a>`;
                        showSuccess("Video rendered successfully!");
                    }
                    document.getElementById('mediaDownloadContainer').innerHTML = downloadHtml;
                    
                    if (!isProcessing) {
                        clearInterval(pollInterval);
                        if(currentProjectId && currentViewMode !== 'video') loadProject();
                    }
                })
                .catch(err => {
                    clearInterval(pollInterval);
                    showError('Connection lost');
                });
        }, 1500);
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
    os.makedirs(VIDEO_TEMP_DIR, exist_ok=True)
    logger.info(f"Starting AutoMovie on port {port}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
