import os
import re
import glob
import json
import time
import random
import shutil
import asyncio
import subprocess
import urllib.parse
from pathlib import Path

import requests
import edge_tts
from PIL import Image, ImageDraw, ImageFont, ImageStat
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload


# ============================================================
# SETTINGS
# ============================================================

W, H, FPS = 1080, 1920, 30
WORK = Path("work")
WORK.mkdir(exist_ok=True)

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

LANGUAGE = os.environ.get("LANGUAGE", "Hindi")
VOICE = os.environ.get("VOICE", "hi-IN-SwaraNeural")

NICHE = os.environ.get(
    "NICHE", "original funny, emotional, mysterious 3D cartoon adventure")
STYLE = os.environ.get(
    "STYLE",
    "high quality cinematic 3D cartoon animation, expressive characters, "
    "detailed environment, vibrant colors, realistic cinematic lighting")

HF_SPACES = [x.strip() for x in os.environ.get(
    "HF_SPACES", "Lightricks/ltx-video-distilled").split(",") if x.strip()]
HF_TOKEN = os.environ.get("HF_TOKEN") or None
HF_DEAD = False  # set True when the free GPU quota is finished (stop wasting time)

STORY_STATE_FILE = Path("story_state.json")
PRIVACY = os.environ.get("PRIVACY", "public")
MADE_FOR_KIDS = os.environ.get("MADE_FOR_KIDS", "false").lower() == "true"
MUSIC_FILE = os.environ.get("MUSIC_FILE", "music.mp3")

SCENES_PER_PART = 2
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "2"))
RETRY_WAIT_SECONDS = int(os.environ.get("RETRY_WAIT_SECONDS", "120"))


# ============================================================
# GENERAL FUNCTIONS
# ============================================================

def run_cmd(args, timeout=None):
    return subprocess.run(args, check=True, capture_output=True, timeout=timeout)


def atomic_json_save(path, data):
    path = Path(path)
    temp = path.with_suffix(path.suffix + ".tmp")
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(temp, path)


def load_json(path, default):
    if not Path(path).exists():
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_story_state():
    try:
        return load_json(STORY_STATE_FILE, None)
    except Exception as exc:
        raise RuntimeError("story_state.json is invalid. Fix or delete it.") from exc


def save_story_state(state):
    atomic_json_save(STORY_STATE_FILE, state)


def get_duration(path):
    r = run_cmd(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(path)])
    return float(r.stdout.decode().strip())


def validate_media(path, min_bytes=3000):
    path = Path(path)
    if not path.exists() or path.stat().st_size < min_bytes:
        return False
    try:
        return get_duration(path) > 0.5
    except Exception:
        return False


def require_configuration():
    if not GEMINI_KEY:
        raise RuntimeError("Missing GEMINI_API_KEY GitHub secret.")
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        raise RuntimeError("FFmpeg/FFprobe is missing.")


# ============================================================
# GEMINI STORY GENERATION
# ============================================================

def gemini_models():
    models = []
    for m in [GEMINI_MODEL, "gemini-3.5-flash-lite", "gemini-3.5-flash"]:
        if m == "gemini-2.5-flash":      # retired model name -> 404
            m = "gemini-3.5-flash-lite"
        if m not in models:
            models.append(m)
    return models


def gemini_json(prompt):
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"}}
    last_error = None
    for model in gemini_models():
        url = ("https://generativelanguage.googleapis.com/v1beta/models/"
               f"{model}:generateContent")
        for attempt in range(3):
            try:
                r = requests.post(url, json=body,
                                  headers={"x-goog-api-key": GEMINI_KEY}, timeout=120)
                if r.status_code == 404:
                    last_error = f"model {model} not found"
                    print("Gemini model not found:", model)
                    break
                r.raise_for_status()
                raw = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                raw = re.sub(r"^```(?:json)?\s*", "", raw.strip())
                raw = re.sub(r"\s*```$", "", raw)
                print("Gemini model used:", model)
                return json.loads(raw)
            except Exception as exc:
                last_error = exc
                print(f"Gemini attempt {attempt + 1} failed: {str(exc)[:250]}")
                time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Gemini request failed: {last_error}")


def validate_part(data, expected_part):
    if not isinstance(data, dict):
        raise RuntimeError("Gemini did not return a JSON object.")
    scenes = data.get("scenes")
    if not isinstance(scenes, list) or len(scenes) != SCENES_PER_PART:
        raise RuntimeError("Each story part must contain exactly 2 scenes.")
    for i, sc in enumerate(scenes):
        if not isinstance(sc, dict):
            raise RuntimeError(f"Scene {i + 1} is invalid.")
        for key in ("narration", "image_prompt", "motion_prompt"):
            if not str(sc.get(key, "")).strip():
                raise RuntimeError(f"Scene {i + 1} is missing {key}.")
    data["part_no"] = expected_part
    data["is_final"] = bool(data.get("is_final", False))
    for k, v in (("story_title", ""), ("story_bible", ""), ("story_arc", ""),
                 ("title", ""), ("recap", ""), ("description", ""), ("tags", [])):
        data.setdefault(k, v)
    data.setdefault("hook_text", scenes[0]["narration"])
    return data


JSON_SHAPE = """{{
 "story_title":{title},
 "story_bible":"",
 "story_arc":"",
 "is_final":false,
 "recap":"",
 "title":"",
 "hook_text":"",
 "description":"",
 "tags":[],
 "scenes":[
  {{"narration":"","image_prompt":"","motion_prompt":""}},
  {{"narration":"","image_prompt":"","motion_prompt":""}}
 ]
}}"""


def generate_first_part():
    prompt = f"""
Create Part 1 of an original animated short-film story series.

Genre: {NICHE}
Narration language: {LANGUAGE}
Visual style: {STYLE}

The complete story should naturally resolve over multiple daily parts, usually 3-8 parts.
Each part has exactly 2 scenes. Each scene narration is ONE short sentence (max 14 words).
Set is_final=true ONLY when the entire central story is resolved.

Create a consistent character bible (appearance, face, hair or fur, body shape,
clothing, colors, accessories) and keep every character identical in all parts.
Start with an immediate visual hook. Each non-final part ends on a cliffhanger.
Each scene has one clear physical action.

image_prompt: English, vertical 9:16, detailed, describe the main character's exact look,
medium shot with the face clearly visible, no text/logos.
motion_prompt: English, describe character movement, camera movement, environment movement.
title: curiosity-driven, under 60 characters. hook_text: at most 5 words in {LANGUAGE}.

Return ONLY JSON:
{JSON_SHAPE.format(title='""')}
"""
    return validate_part(gemini_json(prompt), 1)


def generate_next_part(state):
    prompt = f"""
Continue the SAME story. Do not start a new story.

Story title: {state['story_title']}
Character bible: {state['story_bible']}
Overall story arc: {state['story_arc']}
Previous recap: {state['last_recap']}
Next part number: {state['next_part']}

Create only the next part with exactly 2 scenes, continuing directly from the previous event.
Each scene narration is ONE short sentence (max 14 words), in {LANGUAGE}.
Keep character faces, clothing, colors and style identical.
Non-final parts end on a cliffhanger. is_final=true only when the whole story ends satisfyingly.
image_prompt and motion_prompt are English. Visual style: {STYLE}
title: curiosity-driven, under 60 characters. hook_text: at most 5 words in {LANGUAGE}.

Return ONLY JSON:
{JSON_SHAPE.format(title=json.dumps(state['story_title'], ensure_ascii=False))}
"""
    return validate_part(gemini_json(prompt), int(state["next_part"]))


# ============================================================
# STORY PROGRESS
# ============================================================

def create_story_state(data):
    return {
        "story_title": data["story_title"] or data["title"],
        "story_bible": data.get("story_bible", ""),
        "story_arc": data.get("story_arc", ""),
        "last_recap": data.get("recap", ""),
        "next_part": 1,
        "completed": False,
        "uploaded_parts": [],
        "pending_part": data,
    }


def get_or_create_part():
    state = load_story_state()
    if state is None or state.get("completed", False):
        data = generate_first_part()
        state = create_story_state(data)
        save_story_state(state)
        return state, data
    if state.get("pending_part"):
        return state, state["pending_part"]
    data = generate_next_part(state)
    state["pending_part"] = data
    save_story_state(state)
    return state, data


# ============================================================
# IMAGE GENERATION (never leaves a blank screen)
# ============================================================

def validate_image(path):
    try:
        with Image.open(path) as img:
            img.verify()
        with Image.open(path) as img:
            if img.width < 100 or img.height < 100:
                return False
            g = img.convert("L").resize((64, 64))
            return ImageStat.Stat(g).stddev[0] > 12   # reject blank/uniform images
    except Exception:
        return False


def gradient_image(output_path, seed):
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    for y in range(H):
        c = int(30 + 90 * y / H)
        d.line([(0, y), (W, y)], fill=(c, 20 + (seed * 7) % 60, 120 - c // 2))
    img.save(output_path, quality=92)


def generate_image(prompt, output_path, seed):
    full_prompt = (f"{STYLE}. {prompt}. Single cinematic frame, vertical 9:16, "
                   "consistent character design, detailed environment, "
                   "no text, no logo, no watermark.")
    for attempt in range(5):
        model = "flux" if attempt % 2 == 0 else "turbo"
        url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(full_prompt)
               + f"?width=768&height=1365&model={model}&nologo=true&seed={seed + attempt * 17}")
        try:
            print(f"Generating image attempt {attempt + 1}")
            r = requests.get(url, timeout=180)
            r.raise_for_status()
            Path(output_path).write_bytes(r.content)
            with Image.open(output_path) as img:
                img = img.convert("RGB").resize((W, H), Image.Resampling.LANCZOS)
                img.save(output_path, quality=94)
            if validate_image(output_path):
                return str(output_path)
            print("Image was blank, retrying")
        except Exception as exc:
            print("Image try failed:", str(exc)[:150])
        time.sleep(15 + 10 * attempt)
    raise RuntimeError("Image generation failed")


def make_scene_image(prompt, index, seed):
    path = WORK / f"scene_{index + 1}.jpg"
    try:
        return generate_image(prompt, path, seed)
    except Exception:
        prev = WORK / f"scene_{index}.jpg"       # reuse previous scene image, different crop
        if index > 0 and prev.exists():
            print("Reusing previous scene image")
            with Image.open(prev) as im:
                im = im.convert("RGB")
                z = 1.35
                cw, ch = int(W / z), int(H / z)
                x0, y0 = (seed * 53) % max(1, W - cw), (seed * 31) % max(1, H - ch)
                im.crop((x0, y0, x0 + cw, y0 + ch)).resize((W, H)).save(path, quality=92)
            return str(path)
        gradient_image(path, seed)
        return str(path)


# ============================================================
# HUGGING FACE IMAGE TO VIDEO (optional, with fallback)
# ============================================================

def generate_ai_video(image_path, motion_prompt, output_path):
    """Returns video path, or raises. Caller falls back to zoom animation."""
    global HF_DEAD
    from gradio_client import Client, handle_file
    errors = []
    for space_id in HF_SPACES:
        try:
            print("Connecting to Hugging Face Space:", space_id)
            try:
                client = Client(space_id, token=HF_TOKEN)
            except TypeError:
                client = Client(space_id, hf_token=HF_TOKEN)
            api = client.view_api(return_format="dict", print_info=False)
            for endpoint, info in api.get("named_endpoints", {}).items():
                params = info.get("parameters", [])
                names = [str(p.get("parameter_name", "")).lower() for p in params]
                if not any("image" in n for n in names):
                    continue
                args, ok, used_prompt, used_image = [], True, False, False
                for p, name in zip(params, names):
                    default = p.get("parameter_default")
                    if "negative" in name:
                        args.append("blur, flicker, distorted face, extra limbs")
                    elif "image" in name and not used_image:
                        args.append(handle_file(str(image_path)))
                        used_image = True
                    elif "image" in name:
                        args.append(default)
                    elif ("prompt" in name or "text" in name) and not used_prompt:
                        args.append(motion_prompt)
                        used_prompt = True
                    elif "seed" in name:
                        args.append(random.randint(1, 999999))
                    elif p.get("parameter_has_default") or default is not None:
                        args.append(default)
                    else:
                        ok = False
                        break
                if not ok or not used_prompt:
                    continue
                print("Trying endpoint:", endpoint)
                result = client.predict(*args, api_name=endpoint)
                found = []

                def walk(v):
                    if isinstance(v, str) and v.lower().endswith((".mp4", ".webm", ".mov")):
                        found.append(v)
                    elif isinstance(v, dict):
                        for x in v.values():
                            walk(x)
                    elif isinstance(v, (list, tuple)):
                        for x in v:
                            walk(x)
                walk(result)
                for cand in found:
                    try:
                        if os.path.isfile(cand):
                            shutil.copyfile(cand, output_path)
                        else:
                            rr = requests.get(cand, timeout=240)
                            rr.raise_for_status()
                            Path(output_path).write_bytes(rr.content)
                        if validate_media(output_path):
                            return str(output_path)
                    except Exception:
                        continue
            errors.append(f"{space_id}: no compatible endpoint/result")
        except Exception as exc:
            msg = str(exc).lower()
            errors.append(f"{space_id}: {str(exc)[:200]}")
            print("Space failed:", str(exc)[:250])
            if any(k in msg for k in ("quota", "exceeded your", "zerogpu")):
                HF_DEAD = True
                break
    raise RuntimeError("; ".join(errors) or "no Space")


# ============================================================
# VOICE
# ============================================================

async def edge_voice(text, output_path):
    await edge_tts.Communicate(text=text, voice=VOICE, rate="+5%").save(str(output_path))


def generate_voice(text, output_path):
    if not str(text).strip():
        raise RuntimeError("Narration is empty.")
    for attempt in range(3):
        try:
            asyncio.run(edge_voice(text, output_path))
            if Path(output_path).exists() and Path(output_path).stat().st_size > 1000:
                return str(output_path)
        except Exception as exc:
            print("Voice failed:", str(exc)[:150])
        time.sleep(4)
    raise RuntimeError("Edge TTS did not create a valid audio file.")


# ============================================================
# VIDEO PROCESSING
# ============================================================

VF_FILL = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},setsar=1"


def still_to_video(image_path, output_path, duration):
    """Fallback animation: slow zoom + pan on the picture."""
    frames = int(duration * FPS) + 1
    direction = random.choice(["iw/2-(iw/zoom/2)", f"(iw-iw/zoom)*on/{frames}"])
    vf = (f"scale=1296:2304,zoompan=z='min(zoom+0.0012,1.25)':x='{direction}':"
          f"y='ih/2-(ih/zoom/2)':d={frames}:s={W}x{H}:fps={FPS},format=yuv420p")
    run_cmd(["ffmpeg", "-y", "-i", str(image_path), "-vf", vf, "-t", f"{duration:.2f}",
             "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
             "-pix_fmt", "yuv420p", str(output_path)])
    return str(output_path)


def normalize_video(input_path, output_path, duration):
    """Make the AI clip exactly as long as the narration (forward+reverse loop)."""
    pp = Path(str(output_path) + ".pp.mp4")
    run_cmd(["ffmpeg", "-y", "-i", str(input_path), "-filter_complex",
             "[0:v]split[a][b];[b]reverse[r];[a][r]concat=n=2:v=1:a=0[v]",
             "-map", "[v]", "-an", str(pp)])
    run_cmd(["ffmpeg", "-y", "-stream_loop", "-1", "-i", str(pp), "-t", f"{duration:.2f}",
             "-vf", VF_FILL, "-an", "-c:v", "libx264", "-preset", "veryfast",
             "-crf", "22", "-pix_fmt", "yuv420p", str(output_path)])
    if not validate_media(output_path):
        raise RuntimeError("Normalized AI clip is invalid.")
    return str(output_path)


def add_audio_to_clip(video_path, voice_path, output_path, duration):
    run_cmd(["ffmpeg", "-y", "-i", str(video_path), "-i", str(voice_path),
             "-filter_complex", "[1:a]aresample=44100,apad[a]",
             "-map", "0:v:0", "-map", "[a]", "-t", f"{duration:.2f}",
             "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", str(output_path)])
    if not validate_media(output_path):
        raise RuntimeError("Audio/video clip is invalid.")
    return str(output_path)


def get_font(size):
    name = {"hindi": "NotoSansDevanagari", "gujarati": "NotoSansGujarati"}.get(
        LANGUAGE.lower(), "NotoSans")
    for pat in (f"/usr/share/fonts/**/{name}*Bold*.ttf", "/usr/share/fonts/**/DejaVuSans-Bold.ttf"):
        found = sorted(glob.glob(pat, recursive=True), key=len)
        if found:
            return ImageFont.truetype(found[0], size)
    return ImageFont.load_default()


def wrap_lines(draw, text, font, max_w):
    lines, cur = [], ""
    for word in str(text).split():
        trial = (cur + " " + word).strip()
        if draw.textbbox((0, 0), trial, font=font)[2] <= max_w:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def make_caption_image(text, output_path):
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = get_font(64)
    lines = wrap_lines(draw, text, font, W - 120)
    y = int(H * 0.74)
    for line in lines[:4]:
        w = draw.textbbox((0, 0), line, font=font)[2]
        draw.text(((W - w) // 2, y), line, font=font, fill="white",
                  stroke_width=6, stroke_fill="black")
        y += 86
    img.save(output_path)
    return str(output_path)


def add_caption(video_path, text, output_path, index):
    cap = WORK / f"caption_{index}.png"
    make_caption_image(text, cap)
    run_cmd(["ffmpeg", "-y", "-i", str(video_path), "-i", str(cap),
             "-filter_complex", "[0:v][1:v]overlay=0:0",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
             "-c:a", "copy", "-pix_fmt", "yuv420p", str(output_path)])
    if not validate_media(output_path):
        raise RuntimeError("Captioned clip is invalid.")
    return str(output_path)


def concatenate_videos(video_paths, output_path):
    lst = WORK / "concat_list.txt"
    with open(lst, "w", encoding="utf-8") as f:
        for p in video_paths:
            f.write("file '" + str(Path(p).resolve()).replace("'", "'\\''") + "'\n")
    run_cmd(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(output_path)])
    if not validate_media(output_path):
        raise RuntimeError("Final concatenated video is invalid.")
    return str(output_path)


def add_background_music(video_path, output_path):
    if not Path(MUSIC_FILE).exists():
        shutil.copyfile(video_path, output_path)
        return str(output_path)
    run_cmd(["ffmpeg", "-y", "-i", str(video_path), "-stream_loop", "-1", "-i", MUSIC_FILE,
             "-filter_complex",
             "[1:a]volume=0.10[m];[0:a][m]amix=inputs=2:duration=first:normalize=0[a]",
             "-map", "0:v:0", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-shortest",
             "-movflags", "+faststart", str(output_path)])
    if not validate_media(output_path):
        raise RuntimeError("Music-mixed video is invalid.")
    return str(output_path)


# ============================================================
# THUMBNAIL
# ============================================================

def make_thumbnail(image_path, text):
    img = Image.open(image_path).convert("RGB")
    cw, ch = img.size
    crop_h = int(cw * 9 / 16)
    top = max(0, (ch - crop_h) // 2 - 80)
    bg = img.crop((0, top, cw, top + crop_h)).resize((1280, 720))
    draw = ImageDraw.Draw(bg)
    font = get_font(100)
    lines = wrap_lines(draw, text, font, 1160)
    y = 360 - 60 * len(lines[:2])
    for line in lines[:2]:
        w = draw.textbbox((0, 0), line, font=font)[2]
        draw.text(((1280 - w) // 2, y), line, font=font, fill=(255, 225, 0),
                  stroke_width=8, stroke_fill="black")
        y += 125
    out = WORK / "thumbnail.jpg"
    bg.save(out, quality=92)
    return str(out)


# ============================================================
# YOUTUBE
# ============================================================

def youtube_service():
    scopes = ["https://www.googleapis.com/auth/youtube.upload"]
    if os.environ.get("YT_REFRESH_TOKEN"):
        creds = Credentials(
            None,
            refresh_token=os.environ["YT_REFRESH_TOKEN"],
            token_uri="https://oauth2.googleapis.com/token",
            client_id=os.environ["YT_CLIENT_ID"],
            client_secret=os.environ["YT_CLIENT_SECRET"],
            scopes=scopes)
        creds.refresh(Request())
    else:
        token_file = os.environ.get("YOUTUBE_TOKEN_FILE", "token.json")
        if not Path(token_file).exists():
            raise RuntimeError("No YouTube login: set YT_REFRESH_TOKEN, YT_CLIENT_ID, "
                               "YT_CLIENT_SECRET secrets (or provide token.json).")
        creds = Credentials.from_authorized_user_file(token_file, scopes)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
    if not creds.valid:
        raise RuntimeError("YouTube OAuth token is invalid or expired.")
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def upload_youtube(video_path, thumbnail_path, data, state):
    youtube = youtube_service()
    title = str(data.get("title") or state["story_title"])[:90]
    if "#shorts" not in title.lower():
        title += " #Shorts"
    description = (str(data.get("description", ""))
                   + f"\n\nStory: {state['story_title']}\nPart {data['part_no']}"
                   + "\n\n#Shorts #cartoon #AIgenerated")
    tags = data.get("tags", [])
    if not isinstance(tags, list):
        tags = []
    body = {
        "snippet": {"title": title, "description": description[:4900],
                    "tags": [str(t)[:100] for t in tags[:15]], "categoryId": "24"},
        "status": {"privacyStatus": PRIVACY, "selfDeclaredMadeForKids": MADE_FOR_KIDS,
                   "containsSyntheticMedia": True},
    }
    media = MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print("YouTube upload:", int(status.progress() * 100), "%")
    video_id = response["id"]
    print("Uploaded:", f"https://youtu.be/{video_id}")
    try:
        youtube.thumbnails().set(videoId=video_id,
                                 media_body=MediaFileUpload(str(thumbnail_path),
                                                            mimetype="image/jpeg")).execute()
    except Exception as exc:
        print("Thumbnail skipped:", exc)
    return video_id


# ============================================================
# BUILD VIDEO
# ============================================================

def build_scene(scene, index, part_no):
    seed = (part_no * 101 + index * 7 + int(time.time()) % 1000)
    image_path = make_scene_image(scene["image_prompt"], index, seed)

    voice_path = WORK / f"scene_{index + 1}.mp3"
    generate_voice(scene["narration"], voice_path)
    dur = get_duration(voice_path) + 0.4          # clip is as long as the narration

    video_path = WORK / f"scene_{index + 1}_video.mp4"
    done = False
    if HF_SPACES and not HF_DEAD:
        try:
            raw = WORK / f"scene_{index + 1}_raw.mp4"
            generate_ai_video(image_path, scene["motion_prompt"], raw)
            normalize_video(raw, video_path, dur)
            print(f"Scene {index + 1}: real AI animation OK")
            done = True
        except Exception as exc:
            print(f"Scene {index + 1}: AI animation failed, using zoom animation:", str(exc)[:200])
    if not done:
        still_to_video(image_path, video_path, dur)

    audio_path = WORK / f"scene_{index + 1}_audio.mp4"
    add_audio_to_clip(video_path, voice_path, audio_path, dur)
    final_path = WORK / f"scene_{index + 1}_final.mp4"
    add_caption(audio_path, scene["narration"], final_path, index)
    return str(final_path), str(image_path)


def create_final_video(data):
    clips, first_image = [], None
    for index, scene in enumerate(data["scenes"]):
        print(f"Scene {index + 1}/{len(data['scenes'])}")
        clip, image = build_scene(scene, index, int(data["part_no"]))
        clips.append(clip)
        if first_image is None:
            first_image = image
    combined = WORK / "combined.mp4"
    concatenate_videos(clips, combined)
    with_music = WORK / "final_with_music.mp4"
    add_background_music(combined, with_music)
    final_path = WORK / f"story_part_{data['part_no']}.mp4"
    shutil.copyfile(with_music, final_path)
    if not validate_media(final_path):
        raise RuntimeError("Final video failed validation.")
    duration = get_duration(final_path)
    print(f"Final video duration: {duration:.1f} seconds")
    if duration > 60:
        raise RuntimeError("Video exceeds the 60-second Shorts limit.")
    return str(final_path), first_image


# ============================================================
# MAIN
# ============================================================

def main():
    require_configuration()
    print("=" * 55)
    print("DAILY AI STORY SHORTS")
    print("=" * 55)
    state, data = get_or_create_part()
    print("Story:", state["story_title"])
    print("Part:", data["part_no"])
    print("Final part:", data["is_final"])
    video_path, first_image = create_final_video(data)
    thumbnail_path = make_thumbnail(first_image, data.get("hook_text") or state["story_title"])
    video_id = upload_youtube(video_path, thumbnail_path, data, state)

    state.setdefault("uploaded_parts", []).append(
        {"part_no": data["part_no"], "video_id": video_id,
         "url": f"https://youtu.be/{video_id}"})
    state["last_recap"] = data.get("recap", "")
    state["next_part"] = int(data["part_no"]) + 1
    state["completed"] = bool(data["is_final"])
    state["pending_part"] = None
    save_story_state(state)
    print("UPLOAD SUCCESS:", f"https://youtu.be/{video_id}")


if __name__ == "__main__":
    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            main()
            break
        except Exception as exc:
            last_error = exc
            print(f"Run attempt {attempt}/{MAX_RETRIES} failed: {exc}")
            if attempt < MAX_RETRIES:
                print("Retrying in", RETRY_WAIT_SECONDS, "seconds.")
                time.sleep(RETRY_WAIT_SECONDS)
    else:
        raise SystemExit("All attempts failed: " + str(last_error))
