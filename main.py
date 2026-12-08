
import os
import re
import json
import time
import math
import glob
import random
import shutil
import asyncio
import subprocess
import urllib.parse
import functools
from pathlib import Path

import requests
import numpy as np
import edge_tts
from PIL import Image, ImageDraw, ImageFont

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload


# ============================================================
# CONFIGURATION
# ============================================================

W, H, FPS = 1080, 1920, 30
WORK = Path("work")
WORK.mkdir(exist_ok=True)

GEMINI_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

LANGUAGE = os.environ.get("LANGUAGE", "Hindi")
VOICE = os.environ.get("VOICE", "hi-IN-SwaraNeural")
KOKORO_VOICE = os.environ.get("KOKORO_VOICE", "hf_alpha")

NICHE = os.environ.get(
    "NICHE",
    "an original funny, emotional, mysterious 3D cartoon adventure"
)
STYLE = os.environ.get(
    "STYLE",
    "high-quality cinematic 3D cartoon animation, expressive characters, "
    "detailed environment, vibrant colors, natural cinematic lighting"
)

# Comma-separated list of public Hugging Face Gradio Space IDs.
# Add Spaces whose current API supports image input -> video output.
# Space APIs change; incompatible Spaces are skipped automatically.
DEFAULT_SPACES = "Lightricks/ltx-video-distilled"
HF_SPACES = [
    x.strip() for x in os.environ.get(
        "HF_SPACES", DEFAULT_SPACES
    ).split(",") if x.strip()
]
HF_TOKEN = os.environ.get("HF_TOKEN")

# A strict mode: no AI video = no upload. No still-image zoom fallback.
REQUIRE_REAL_AI = True
MAX_ANIMATION_ATTEMPTS_PER_SPACE = 1
QUEUE_WAIT_SECONDS = int(os.environ.get("QUEUE_WAIT_SECONDS", "45"))

TARGET_PART_SECONDS = 10
SCENES_PER_PART = 2

STORY_STATE_FILE = Path("story_state.json")
TOPICS_FILE = Path("used_topics.json")

PRIVACY = "public"

# Set MADE_FOR_KIDS=true only if the content is actually directed to children.
MADE_FOR_KIDS = os.environ.get("MADE_FOR_KIDS", "false").lower() == "true"

MUSIC_FILE = os.environ.get("MUSIC_FILE", "music.mp3")

SR = 44100
_kokoro = None
_use_edge = None


# ============================================================
# GENERAL HELPERS
# ============================================================

def run_cmd(args, timeout=None):
    return subprocess.run(
        args, check=True, capture_output=True, timeout=timeout
    )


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
    except Exception as e:
        raise RuntimeError(
            "story_state.json could not be read. Fix/restore it; "
            "the program will not silently start a different story."
        ) from e


def save_story_state(state):
    atomic_json_save(STORY_STATE_FILE, state)


def get_duration(path):
    result = run_cmd([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path)
    ])
    return float(result.stdout.decode().strip())


def validate_media(path, min_bytes=10000):
    p = Path(path)
    if not p.exists() or p.stat().st_size < min_bytes:
        return False
    try:
        return get_duration(p) > 0.5
    except Exception:
        return False


# ============================================================
# GEMINI SCRIPT GENERATION
# ============================================================

def gemini_json(prompt):
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent"
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"}
    }

    last_error = None
    for attempt in range(3):
        try:
            response = requests.post(
                url,
                json=body,
                headers={"x-goog-api-key": GEMINI_KEY},
                timeout=120
            )
            response.raise_for_status()
            raw = response.json()["candidates"][0]["content"]["parts"][0]["text"]
            raw = raw.strip()
            raw = re.sub(r"^```(?:json)?\s*", "", raw)
            raw = re.sub(r"\s*```$", "", raw)
            return json.loads(raw)
        except Exception as e:
            last_error = e
            print("Gemini attempt failed:", str(e)[:250])
            time.sleep(5 * (attempt + 1))

    raise RuntimeError(f"Gemini failed: {last_error}")


def validate_part(data, expected_part):
    if not isinstance(data, dict):
        raise RuntimeError("Gemini did not return a JSON object.")

    scenes = data.get("scenes")
    if not isinstance(scenes, list) or len(scenes) != SCENES_PER_PART:
        raise RuntimeError("Each part must contain exactly 2 scenes.")

    data["part_no"] = expected_part
    data["is_final"] = bool(data.get("is_final", False))

    required = ("narration", "image_prompt", "motion_prompt")
    for index, scene in enumerate(scenes):
        if not isinstance(scene, dict):
            raise RuntimeError(f"Scene {index + 1} is invalid.")
        for key in required:
            if not str(scene.get(key, "")).strip():
                raise RuntimeError(
                    f"Scene {index + 1} is missing {key}."
                )

    for key in ("story_title", "title", "recap"):
        data.setdefault(key, "")

    data.setdefault("hook_text", scenes[0]["narration"])
    data.setdefault("cta_text", "")
    data.setdefault("description", "")
    data.setdefault("tags", [])

    return data


def generate_first_part():
    prompt = f"""
You are a professional writer for engaging animated short films.

Create the first part of one ORIGINAL story series.
Genre: {NICHE}
Narration language: {LANGUAGE}
Visual style: {STYLE}

The complete story should have a natural ending and may take 3-8 daily parts.
Each daily part is approximately 10 seconds and has exactly two scenes.
Do not force the story to a fixed number of parts. Mark is_final=true only
when the entire story is genuinely resolved.

CHARACTER CONTINUITY:
Create a compact but precise character bible. Include each character's
name, species/type, face, hair/fur, body shape, clothes, colors and
distinctive accessories. Keep the same design in every scene and future part.

STORY QUALITY:
Open in the middle of an interesting action. Use emotion, comedy, mystery,
surprise and clear cause-and-effect. Each non-final part ends on a strong
cliffhanger. The final part resolves the central problem.

ANIMATION:
Each scene must show an observable physical action suitable for image-to-video:
walking, running, turning, reaching, jumping, reacting, handling an object,
or interacting with another character. Avoid vague prompts such as
"the character moves". Do not ask for multiple impossible actions at once.

IMAGE PROMPTS:
English. Describe the exact character appearance, location, camera framing,
lighting and one clear moment immediately before the action.
Vertical 9:16 composition. No text, subtitles, logos or watermarks.

MOTION PROMPTS:
English. Describe the movement during the clip, camera movement and
environment movement. Preserve the character identity and clothing.
Avoid scene cuts inside the generated clip.

Narration must be short enough for approximately 10 seconds total across
both scenes. Use simple spoken language.

Return ONLY JSON:
{{
 "story_title": "",
 "story_bible": "",
 "story_arc": "",
 "part_no": 1,
 "is_final": false,
 "recap": "",
 "title": "",
 "hook_text": "",
 "cta_text": "",
 "description": "",
 "tags": [],
 "scenes": [
  {{"narration":"","image_prompt":"","motion_prompt":""}},
  {{"narration":"","image_prompt":"","motion_prompt":""}}
 ]
}}
"""
    return validate_part(gemini_json(prompt), 1)


def generate_next_part(state):
    prompt = f"""
Continue the SAME existing story. Do not create a new story.

Story title: {state['story_title']}
Character bible (must remain consistent): {state['story_bible']}
Overall story plan: {state['story_arc']}
Previous events recap: {state['last_recap']}
Next part number: {state['next_part']}

Create only the next approximately 10-second part with exactly two scenes.
Continue directly from the last event. Do not repeat scenes or restart.
Preserve character faces, clothing, colors, body proportions and locations
unless the story explicitly changes location.

Keep the story exciting, clear and visually actionable. Each scene needs
a concrete physical action and an English image prompt plus English motion
prompt. Non-final parts end with a cliffhanger. Mark is_final=true only
when the entire story reaches a satisfying conclusion.

Narration language: {LANGUAGE}
Visual style: {STYLE}

Return ONLY JSON:
{{
 "story_title": "{state['story_title']}",
 "part_no": {state['next_part']},
 "is_final": false,
 "recap": "",
 "title": "",
 "hook_text": "",
 "cta_text": "",
 "description": "",
 "tags": [],
 "scenes": [
  {{"narration":"","image_prompt":"","motion_prompt":""}},
  {{"narration":"","image_prompt":"","motion_prompt":""}}
 ]
}}
"""
    return validate_part(
        gemini_json(prompt),
        state["next_part"]
    )


# ============================================================
# STORY STATE
# ============================================================

def create_story_state(data):
    return {
        "story_title": data["story_title"],
        "story_bible": data.get("story_bible", ""),
        "story_arc": data.get("story_arc", ""),
        "last_recap": data.get("recap", ""),
        "next_part": 1,
        "completed": False,
        "uploaded_parts": [],
        "pending_part": data
    }


def get_or_create_part():
    state = load_story_state()

    if state is None:
        data = generate_first_part()
        state = create_story_state(data)
        save_story_state(state)
        return state, data

    if state.get("completed"):
        raise RuntimeError(
            "The story is completed. Start a new story by backing up "
            "story_state.json and then removing it."
        )

    if state.get("pending_part"):
        return state, state["pending_part"]

    data = generate_next_part(state)
    state["pending_part"] = data
    save_story_state(state)
    return state, data


# ============================================================
# IMAGE GENERATION
# ============================================================

def pollinations_image(prompt, output_path):
    encoded = urllib.parse.quote(prompt)
    url = (
        "https://image.pollinations.ai/prompt/"
        f"{encoded}?width=768&height=1365&model=flux&nologo=true"
    )

    response = requests.get(url, timeout=180)
    response.raise_for_status()

    with open(output_path, "wb") as f:
        f.write(response.content)

    img = Image.open(output_path).convert("RGB")
    img = img.resize((W, H), Image.Resampling.LANCZOS)
    img.save(output_path, quality=95)

    if not validate_media_image(output_path):
        raise RuntimeError("Generated image is invalid.")

    return str(output_path)


def validate_media_image(path):
    try:
        img = Image.open(path)
        img.verify()
        return img.width > 100 and img.height > 100
    except Exception:
        return False


def generate_image(prompt, output_path):
    full_prompt = (
        f"{STYLE}. {prompt}. "
        "Single cinematic frame, vertical 9:16, consistent character design, "
        "high detail, clear subject, no words, no watermark."
    )

    errors = []
    for attempt in range(3):
        try:
            print(f"Generating image attempt {attempt + 1}...")
            return pollinations_image(full_prompt, output_path)
        except Exception as e:
            errors.append(str(e))
            print("Image provider failed:", str(e)[:200])
            time.sleep(4)

    raise RuntimeError(
        "Could not generate image. " + " | ".join(errors)
    )


# ============================================================
# HUGGING FACE VIDEO GENERATION
# ============================================================

def get_gradio_client(space_id):
    from gradio_client import Client
    return Client(space_id, hf_token=HF_TOKEN)


def get_api_endpoints(client):
    try:
        api_info = client.view_api()
    except Exception as e:
        print("Could not inspect Space API:", e)
        return []

    endpoints = []
    if isinstance(api_info, dict):
        named = api_info.get("named_endpoints", {})
        if isinstance(named, dict):
            endpoints.extend(named.keys())

    return endpoints


def describe_endpoint(client, endpoint):
    try:
        info = client.view_api(return_format="dict")
        named = info.get("named_endpoints", {})
        return named.get(endpoint, {})
    except Exception:
        return {}


def find_image_video_endpoint(client):
    endpoints = get_api_endpoints(client)
    for endpoint in endpoints:
        info = describe_endpoint(client, endpoint)
        text = str(info).lower()
        if "image" in text and (
            "video" in text or "output" in text
        ):
            return endpoint
    return None


def download_video_result(result, output_path):
    candidates = []

    def walk(value):
        if isinstance(value, str):
            if value.startswith("http://") or value.startswith("https://"):
                candidates.append(value)
            elif os.path.isfile(value):
                candidates.append(value)
        elif isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, (list, tuple)):
            for v in value:
                walk(v)

    walk(result)

    for candidate in candidates:
        try:
            if os.path.isfile(candidate):
                shutil.copyfile(candidate, output_path)
            else:
                r = requests.get(candidate, timeout=180)
                r.raise_for_status()
                with open(output_path, "wb") as f:
                    f.write(r.content)

            if validate_media(output_path):
                return str(output_path)
        except Exception:
            continue

    raise RuntimeError("No valid video file was returned by the Space.")


def call_space_for_video(space_id, image_path, motion_prompt, output_path):
    client = get_gradio_client(space_id)
    endpoint = find_image_video_endpoint(client)

    if not endpoint:
        raise RuntimeError(
            f"No discoverable image-to-video endpoint in {space_id}"
        )

    from gradio_client import handle_file

    api_info = describe_endpoint(client, endpoint)
    params = api_info.get("parameters", [])
    args = []

    for param in params:
        name = str(param.get("parameter_name", "")).lower()
        ptype = str(param.get("type", "")).lower()

        if "image" in name or "image" in ptype:
            args.append(handle_file(image_path))
        elif "prompt" in name or "text" in name:
            args.append(motion_prompt)
        elif "duration" in name or "seconds" in name:
            args.append(3)
        elif "seed" in name:
            args.append(random.randint(1, 999999))
        elif "negative" in name:
            args.append("blurry, distorted, extra limbs, flicker")
        elif "guidance" in name or "scale" in name:
            args.append(3.0)
        else:
            default = param.get("parameter_default")
            if default is not None:
                args.append(default)
            else:
                raise RuntimeError(
                    f"Unsupported required parameter: {name}"
                )

    result = client.predict(*args, api_name=endpoint)
    return download_video_result(result, output_path)


def generate_ai_video(image_path, motion_prompt, output_path):
    errors = []

    for space_id in HF_SPACES:
        for attempt in range(MAX_ANIMATION_ATTEMPTS_PER_SPACE):
            try:
                print("Trying real AI video:", space_id)
                return call_space_for_video(
                    space_id,
                    image_path,
                    motion_prompt,
                    output_path
                )
            except Exception as e:
                message = f"{space_id}: {e}"
                errors.append(message)
                print("AI video provider failed:", str(e)[:250])
                time.sleep(3)

    raise RuntimeError(
        "No configured AI video provider succeeded. "
        + " || ".join(errors)
    )


# ============================================================
# VOICE GENERATION
# ============================================================

async def edge_voice(text, output_path):
    communicate = edge_tts.Communicate(
        text=text,
        voice=VOICE,
        rate="+5%",
        volume="+0%"
    )
    await communicate.save(str(output_path))


def generate_voice(text, output_path):
    if not text.strip():
        raise RuntimeError("Narration text is empty.")

    try:
        asyncio.run(edge_voice(text, output_path))
        if Path(output_path).exists() and Path(output_path).stat().st_size > 1000:
            return str(output_path)
    except Exception as e:
        print("Edge TTS failed:", e)

    raise RuntimeError(
        "Voice generation failed. Check internet and Edge TTS availability."
    )


# ============================================================
# VIDEO PROCESSING
# ============================================================

def normalize_video(input_path, output_path, duration=5):
    run_cmd([
        "ffmpeg", "-y", "-i", str(input_path),
        "-t", str(duration),
        "-vf",
        f"scale={W}:{H}:force_original_aspect_ratio=increase,"
        f"crop={W}:{H},fps={FPS},setsar=1",
        "-an",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "22",
        "-pix_fmt", "yuv420p",
        str(output_path)
    ])

    if not validate_media(output_path):
        raise RuntimeError("Normalized AI clip is invalid.")

    return str(output_path)


def add_audio_to_clip(video_path, voice_path, output_path):
    run_cmd([
        "ffmpeg", "-y",
        "-i", str(video_path),
        "-i", str(voice_path),
        "-filter_complex",
        "[1:a]aresample=44100,volume=1.0[a]",
        "-map", "0:v:0",
        "-map", "[a]",
        "-shortest",
        "-c:v", "copy",
        "-c:a", "aac",
        "-b:a", "192k",
        "-movflags", "+faststart",
        str(output_path)
    ])

    if not validate_media(output_path):
        raise RuntimeError("Audio/video output is invalid.")

    return str(output_path)


def make_caption_image(text, output_path):
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 54)
    except Exception:
        font = ImageFont.load_default()

    words = text.split()
    lines = []
    current = ""

    for word in words:
        trial = (current + " " + word).strip()
        if draw.textbbox((0, 0), trial, font=font)[2] < W - 100:
            current = trial
        else:
            if current:
                lines.append(current)
            current = word

    if current:
        lines.append(current)

    lines = lines[:3]
    y = int(H * 0.78)

    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font, stroke_width=3)
        width = bbox[2] - bbox[0]
        x = (W - width) // 2
        draw.text(
            (x, y),
            line,
            font=font,
            fill="white",
            stroke_width=4,
            stroke_fill="black"
        )
        y += 68

    img.save(output_path)
    return str(output_path)


def add_caption(video_path, text, output_path):
    caption_path = WORK / "caption.png"
    make_caption_image(text, caption_path)

    run_cmd([
        "ffmpeg", "-y",
        "-i", str(video_path),
        "-i", str(caption_path),
        "-filter_complex", "[0:v][1:v]overlay=0:0",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "22",
        "-c:a", "copy",
        "-pix_fmt", "yuv420p",
        str(output_path)
    ])

    if not validate_media(output_path):
        raise RuntimeError("Captioned clip is invalid.")

    return str(output_path)


def concatenate_videos(video_paths, output_path):
    if not video_paths:
        raise RuntimeError("No video clips to concatenate.")

    list_path = WORK / "concat_list.txt"
    with open(list_path, "w", encoding="utf-8") as f:
        for path in video_paths:
            escaped = str(Path(path).resolve()).replace("'", "'\\''")
            f.write(f"file '{escaped}'\n")

    run_cmd([
        "ffmpeg", "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(list_path),
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "22",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "160k",
        "-movflags", "+faststart",
        str(output_path)
    ])

    if not validate_media(output_path):
        raise RuntimeError("Final video is invalid.")

    return str(output_path)


def add_background_music(video_path, output_path):
    if not Path(MUSIC_FILE).exists():
        shutil.copyfile(video_path, output_path)
        return str(output_path)

    run_cmd([
        "ffmpeg", "-y",
        "-i", str(video_path),
        "-stream_loop", "-1",
        "-i", MUSIC_FILE,
        "-filter_complex",
        "[1:a]volume=0.10[music];[0:a][music]amix=inputs=2:duration=first[a]",
        "-map", "0:v:0",
        "-map", "[a]",
        "-c:v", "copy",
        "-c:a", "aac",
        "-shortest",
        "-movflags", "+faststart",
        str(output_path)
    ])

    if not validate_media(output_path):
        raise RuntimeError("Music-mixed video is invalid.")

    return str(output_path)


# ============================================================
# THUMBNAIL
# ============================================================

def make_thumbnail(image_path, text):
    img = Image.open(image_path).convert("RGB")
    img.thumbnail((1280, 720), Image.Resampling.LANCZOS)

    background = Image.new("RGB", (1280, 720), "black")
    x = (1280 - img.width) // 2
    y = (720 - img.height) // 2
    background.paste(img, (x, y))

    draw = ImageDraw.Draw(background)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 60)
    except Exception:
        font = ImageFont.load_default()

    words = str(text).split()
    lines = []
    current = ""

    for word in words:
        trial = (current + " " + word).strip()
        if draw.textbbox((0, 0), trial, font=font)[2] < 1100:
            current = trial
        else:
            if current:
                lines.append(current)
            current = word

    if current:
        lines.append(current)

    y = 560
    for line in lines[:2]:
        bbox = draw.textbbox((0, 0), line, font=font, stroke_width=3)
        width = bbox[2] - bbox[0]
        draw.text(
            ((1280 - width) // 2, y),
            line,
            font=font,
            fill="white",
            stroke_width=4,
            stroke_fill="black"
        )
        y += 70

    output_path = WORK / "thumbnail.jpg"
    background.save(output_path, quality=92)
    return str(output_path)


# ============================================================
# YOUTUBE AUTHENTICATION AND UPLOAD
# ============================================================

def youtube_service():
    token_file = os.environ.get("YOUTUBE_TOKEN_FILE", "token.json")
    client_file = os.environ.get(
        "YOUTUBE_CLIENT_SECRET_FILE", "client_secret.json"
    )

    if not Path(token_file).exists():
        raise RuntimeError(
            "YouTube token file not found. Complete OAuth authorization first."
        )

    creds = Credentials.from_authorized_user_file(
        token_file,
        ["https://www.googleapis.com/auth/youtube.upload"]
    )

    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        Path(token_file).write_text(
            creds.to_json(), encoding="utf-8"
        )

    if not creds.valid:
        raise RuntimeError(
            "YouTube credentials are invalid. Re-authorize the account."
        )

    return build("youtube", "v3", credentials=creds)


def upload_youtube(video_path, thumbnail_path, data, state):
    youtube = youtube_service()

    title = str(data.get("title") or data["story_title"])
    title = title[:95]

    description = str(data.get("description", ""))
    description += (
        f"\n\nStory: {state['story_title']}"
        f"\nPart {data['part_no']}"
    )

    tags = data.get("tags", [])
    if not isinstance(tags, list):
        tags = []

    body = {
        "snippet": {
            "title": title,
            "description": description[:4900],
            "tags": [str(t)[:100] for t in tags[:25]],
            "categoryId": "Entertainment"
        },
        "status": {
            "privacyStatus": PRIVACY,
            "selfDeclaredMadeForKids": MADE_FOR_KIDS
        }
    }

    media = MediaFileUpload(
        str(video_path),
        mimetype="video/*",
        resumable=True
    )

    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media
    )

    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print(f"Upload progress: {int(status.progress() * 100)}%")

    video_id = response["id"]

    try:
        youtube.thumbnails().set(
            videoId=video_id,
            media_body=MediaFileUpload(
                str(thumbnail_path),
                mimetype="image/jpeg"
            )
        ).execute()
    except Exception as e:
        print("Thumbnail upload failed:", e)

    return video_id


# ============================================================
# BUILD EACH SCENE
# ============================================================

def build_scene(scene, index):
    print(f"Building scene {index + 1}...")

    image_path = WORK / f"scene_{index + 1}.jpg"
    raw_video_path = WORK / f"scene_{index + 1}_raw.mp4"
    normalized_path = WORK / f"scene_{index + 1}_normalized.mp4"
    voice_path = WORK / f"scene_{index + 1}.mp3"
    captioned_path = WORK / f"scene_{index + 1}_captioned.mp4"
    final_scene_path = WORK / f"scene_{index + 1}_final.mp4"

    generate_image(
        scene["image_prompt"],
        image_path
    )

    generate_ai_video(
        image_path,
        scene["motion_prompt"],
        raw_video_path
    )

    normalize_video(
        raw_video_path,
        normalized_path,
        duration=5
    )

    generate_voice(
        scene["narration"],
        voice_path
    )

    add_audio_to_clip(
        normalized_path,
        voice_path,
        captioned_path
    )

    add_caption(
        captioned_path,
        scene["narration"],
        final_scene_path
    )

    return str(final_scene_path), str(image_path)


# ============================================================
# MAIN VIDEO CREATION
# ============================================================

def create_final_video(data):
    scene_videos = []
    first_image = None

    for index, scene in enumerate(data["scenes"]):
        video_path, image_path = build_scene(scene, index)
        scene_videos.append(video_path)

        if first_image is None:
            first_image = image_path

    combined_path = WORK / "combined.mp4"
    concatenate_videos(scene_videos, combined_path)

    music_output = WORK / "final_with_music.mp4"
    add_background_music(combined_path, music_output)

    final_path = WORK / f"story_part_{data['part_no']}.mp4"
    shutil.copyfile(music_output, final_path)

    if not validate_media(final_path):
        raise RuntimeError("Final output video failed validation.")

    duration = get_duration(final_path)
    print(f"Final video duration: {duration:.2f} seconds")

    if duration > 60:
        raise RuntimeError(
            "Video is longer than 60 seconds; refusing Shorts upload."
        )

    return str(final_path), first_image


# ============================================================
# MAIN WORKFLOW
# ============================================================

def main():
    print("=" * 55)
    print("AI STORY SHORTS GENERATOR")
    print("=" * 55)

    if shutil.which("ffmpeg") is None:
        raise RuntimeError("FFmpeg is not installed or not in PATH.")

    if shutil.which("ffprobe") is None:
        raise RuntimeError("FFprobe is not installed or not in PATH.")

    state, data = get_or_create_part()

    print("Story:", state["story_title"])
    print("Part:", data["part_no"])
    print("Generating scenes...")

    video_path, first_image = create_final_video(data)

    # Create thumbnail.
    thumbnail_path = make_thumbnail(
        first_image,
        data.get("hook_text") or state["story_title"]
    )

    # Upload only after all scenes and final video are validated.
    video_id = upload_youtube(
        video_path,
        thumbnail_path,
        data,
        state
    )

    # Save progress only after successful YouTube upload.
    state.setdefault("uploaded_parts", []).append({
        "part_no": data["part_no"],
        "video_id": video_id,
        "url": f"https://youtu.be/{video_id}"
    })

    state["last_recap"] = data["recap"]
    state["next_part"] = data["part_no"] + 1
    state["completed"] = bool(data["is_final"])
    state["pending_part"] = None

    save_story_state(state)

    print("=" * 55)
    print("UPLOAD SUCCESSFUL")
    print("Story:", state["story_title"])
    print("Part:", data["part_no"])
    print("Story completed:", state["completed"])
    print("Video:", f"https://youtu.be/{video_id}")
    print("=" * 55)


if __name__ == "__main__":
    main()
