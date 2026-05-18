import os
import sqlite3
import threading
import requests
import asyncio
import edge_tts
import re
from flask import Flask, render_template_string, request, jsonify, send_file
from docx import Document
# FIXED: Imported vfx to handle proper video looping syntax
from moviepy.editor import VideoFileClip, AudioFileClip, concatenate_videoclips, vfx

app = Flask(__name__)
app.secret_key = "narrative_studio_pro_video_secret_key"

# --- Configuration ---
DB_NAME = "narrative_studio_pro.db"
OPENROUTER_API_KEY = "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"
MODEL = "openrouter/auto"

# Get a free API Key from https://www.pexels.com/api/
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
def call_api(prompt, tone="Cinematic"):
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
        outline = call_api(prompt, tone)
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO project (topic, outline) VALUES (?, ?)", (topic, outline))
            conn.commit()
            project_id = cur.lastrowid
        app_state["status_text"] = "Ultra-Detailed Outline Crafted."
        app_state["current_project_id"] = project_id
    except Exception as e:
        app_state["status_text"] = f"Error: {e}"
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
            section_text = call_api(chunk_prompt, tone)
            chapter_full_text += f"\n\n{section_text}"
            current_context = call_api(f"Summarize the character's exact location and immediate concept state after this: {section_text[:1500]}", tone)

        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO chapters (project_id, chapter_number, content, summary) VALUES (?,?,?,?)", 
                        (project_id, next_ch, chapter_full_text.strip(), current_context))
            conn.commit()
        app_state["status_text"] = f"Ch {next_ch} Done."
    except Exception as e:
        app_state["status_text"] = f"Error: {e}"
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
    try:
        os.makedirs("static/temp", exist_ok=True)
        v_id = VOICE_MAP.get(voice_name, "en-US-AndrewNeural")
        video_clips = []

        for idx, item in enumerate(storyboard_data):
            paragraph_text = item.get('text', '').strip()
            video_url = item.get('video_url')

            if not paragraph_text or not video_url:
                continue

            app_state["status_text"] = f"Processing video pipeline scene {idx + 1}/{len(storyboard_data)}..."

            # 1. Generate Voiceover Audio Chunk
            audio_path = f"static/temp/audio_{project_id}_{idx}.mp3"
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(generate_audio_async(paragraph_text, v_id, audio_path))

            # 2. Download Selected Video Asset
            video_path = f"static/temp/video_{project_id}_{idx}.mp4"
            v_res = requests.get(video_url, stream=True)
            with open(video_path, 'wb') as f:
                for chunk in v_res.iter_content(chunk_size=1024*1024):
                    if chunk: f.write(chunk)

            # 3. Use MoviePy to Fit & Merge Audio with Video
            audio_clip = AudioFileClip(audio_path)
            video_clip = VideoFileClip(video_path)

            # FIXED: Used valid MoviePy syntax (.fx with vfx.loop) instead of .loop() instance call
            if video_clip.duration < audio_clip.duration:
                video_clip = video_clip.fx(vfx.loop, duration=audio_clip.duration)
            else:
                video_clip = video_clip.subclip(0, audio_clip.duration)

            video_clip = video_clip.set_audio(audio_clip)
            video_clips.append(video_clip)

        if video_clips:
            app_state["status_text"] = "Compiling timeline and rendering structural MP4 file..."
            final_timeline = concatenate_videoclips(video_clips, method="compose")
            output_filename = f"static/Rendered_Project_{project_id}.mp4"
            
            final_timeline.write_videofile(output_filename, fps=24, codec="libx264", audio_codec="aac")
            
            # Clean up assets
            for clip in video_clips:
                clip.close()
            final_timeline.close()

            app_state["status_text"] = f"Video Production Complete: {output_filename}"
            app_state["last_generated_video"] = output_filename
        else:
            app_state["status_text"] = "Pipeline Error: No valid scenes provided."

    except Exception as e:
        app_state["status_text"] = f"Render Pipeline Failure: {e}"
    finally:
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
    if PEXELS_API_KEY == "YOUR_PEXELS_FREE_API_KEY":
        return jsonify({"error": "Pexels API Key missing from app.py"}), 400
        
    data = request.json
    paragraph = data.get('text', '').strip()
    if not paragraph: return jsonify({"videos": []})

    kw_prompt = f"Extract exactly 2 precise search keywords representing visual concepts for stock video search from this paragraph. Separate keywords with a space only. Output nothing else: '{paragraph}'"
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
        return jsonify({"videos": [], "error": str(e)})

@app.route('/api/merge_video', methods=['POST'])
def merge_video():
    global app_state
    if app_state["is_processing"]: return jsonify({"error": "System busy"}), 400
    
    data = request.json
    storyboard_data = data
