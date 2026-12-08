import os
import re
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
from PIL import Image, ImageDraw, ImageFont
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
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

LANGUAGE = os.environ.get("LANGUAGE", "Hindi")
VOICE = os.environ.get("VOICE", "hi-IN-SwaraNeural")

NICHE = os.environ.get(
    "NICHE",
    "original funny, emotional, mysterious 3D cartoon adventure"
)

STYLE = os.environ.get(
    "STYLE",
    "high quality cinematic 3D cartoon animation, expressive characters, "
    "detailed environment, vibrant colors, realistic cinematic lighting"
)

DEFAULT_SPACES = "Lightricks/ltx-video-distilled"

HF_SPACES = [
    item.strip()
    for item in os.environ.get(
        "HF_SPACES", DEFAULT_SPACES
    ).split(",")
    if item.strip()
]

HF_TOKEN = os.environ.get("HF_TOKEN") or None

STORY_STATE_FILE = Path("story_state.json")
PRIVACY = "public"

MADE_FOR_KIDS = (
    os.environ.get("MADE_FOR_KIDS", "false").lower() == "true"
)

MUSIC_FILE = os.environ.get("MUSIC_FILE", "music.mp3")

SCENES_PER_PART = 2
TARGET_PART_SECONDS = 10

MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "3"))
RETRY_WAIT_SECONDS = int(
    os.environ.get("RETRY_WAIT_SECONDS", "900")
)


# ============================================================
# GENERAL FUNCTIONS
# ============================================================

def run_cmd(args, timeout=None):
    return subprocess.run(
        args,
        check=True,
        capture_output=True,
        timeout=timeout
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

    except Exception as exc:
        raise RuntimeError(
            "story_state.json is invalid. Fix or restore it "
            "before continuing the story."
        ) from exc


def save_story_state(state):
    atomic_json_save(STORY_STATE_FILE, state)


def get_duration(path):
    result = run_cmd([
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path)
    ])

    return float(result.stdout.decode().strip())


def validate_media(path, min_bytes=10000):
    path = Path(path)

    if not path.exists() or path.stat().st_size < min_bytes:
        return False

    try:
        return get_duration(path) > 0.5

    except Exception:
        return False


def require_configuration():
    if not GEMINI_KEY:
        raise RuntimeError(
            "Missing GEMINI_API_KEY GitHub secret."
        )

    if not HF_SPACES:
        raise RuntimeError(
            "No Hugging Face image-to-video Space configured."
        )

    if shutil.which("ffmpeg") is None:
        raise RuntimeError("FFmpeg is missing.")

    if shutil.which("ffprobe") is None:
        raise RuntimeError("FFprobe is missing.")


# ============================================================
# GEMINI STORY GENERATION
# ============================================================

def gemini_json(prompt):
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent"
    )

    body = {
        "contents": [
            {
                "parts": [
                    {"text": prompt}
                ]
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json"
        }
    }

    last_error = None

    for attempt in range(3):
        try:
            response = requests.post(
                url,
                json=body,
                headers={
                    "x-goog-api-key": GEMINI_KEY
                },
                timeout=120
            )

            response.raise_for_status()

            raw = response.json()[
                "candidates"
            ][0]["content"]["parts"][0]["text"]

            raw = re.sub(
                r"^```(?:json)?\s*",
                "",
                raw.strip()
            )

            raw = re.sub(
                r"\s*```$",
                "",
                raw
            )

            return json.loads(raw)

        except Exception as exc:
            last_error = exc

            print(
                f"Gemini attempt {attempt + 1} failed: "
                f"{str(exc)[:250]}"
            )

            time.sleep(5 * (attempt + 1))

    raise RuntimeError(
        f"Gemini request failed: {last_error}"
    )


def validate_part(data, expected_part):
    if not isinstance(data, dict):
        raise RuntimeError(
            "Gemini did not return a JSON object."
        )

    scenes = data.get("scenes")

    if (
        not isinstance(scenes, list)
        or len(scenes) != SCENES_PER_PART
    ):
        raise RuntimeError(
            "Each story part must contain exactly 2 scenes."
        )

    for index, scene in enumerate(scenes):
        if not isinstance(scene, dict):
            raise RuntimeError(
                f"Scene {index + 1} is invalid."
            )

        for key in (
            "narration",
            "image_prompt",
            "motion_prompt"
        ):
            if not str(scene.get(key, "")).strip():
                raise RuntimeError(
                    f"Scene {index + 1} is missing {key}."
                )

    data["part_no"] = expected_part
    data["is_final"] = bool(data.get("is_final", False))

    data.setdefault("story_title", "")
    data.setdefault("story_bible", "")
    data.setdefault("story_arc", "")
    data.setdefault("title", "")
    data.setdefault("recap", "")
    data.setdefault("hook_text", scenes[0]["narration"])
    data.setdefault("description", "")
    data.setdefault("tags", [])

    return data


def generate_first_part():
    prompt = f"""
Create Part 1 of an original animated short-film story series.

Genre: {NICHE}
Narration language: {LANGUAGE}
Visual style: {STYLE}

The complete story should naturally resolve over multiple daily parts,
usually 3-8 parts.

Each part must be approximately 10 seconds and contain exactly
2 scenes of approximately 5 seconds each.

Set is_final=true ONLY when the entire central story is resolved.

Create a consistent character bible describing:
character appearance, face, hair or fur, body shape,
clothing, colors and accessories.

Keep all character designs consistent in future parts.

Start with an immediate visual hook.
Each non-final part must end on a meaningful cliffhanger.

Each scene must contain one clear physical action.

Image prompts must be in English, vertical 9:16,
detailed and describe the exact character appearance.

Motion prompts must be in English and describe
character movement, camera movement and environment movement.

No text, logos or watermarks.

Keep both narration lines short enough for a roughly
10-second total video.

Return ONLY JSON:

{{
 "story_title":"",
 "story_bible":"",
 "story_arc":"",
 "is_final":false,
 "recap":"",
 "title":"",
 "hook_text":"",
 "description":"",
 "tags":[],
 "scenes":[
  {{
   "narration":"",
   "image_prompt":"",
   "motion_prompt":""
  }},
  {{
   "narration":"",
   "image_prompt":"",
   "motion_prompt":""
  }}
 ]
}}
"""

    return validate_part(
        gemini_json(prompt),
        1
    )


def generate_next_part(state):
    prompt = f"""
Continue the SAME story. Do not start a new story.

Story title: {state['story_title']}

Character bible:
{state['story_bible']}

Overall story arc:
{state['story_arc']}

Previous recap:
{state['last_recap']}

Next part number:
{state['next_part']}

Create only the next approximately 10-second part
with exactly 2 scenes.

Continue directly from the previous event.

Preserve character faces, clothing, colors,
body proportions and visual style.

Each scene needs:
- One clear physical action
- An English image_prompt
- An English motion_prompt
- Short narration

Non-final parts must end on a cliffhanger.

Set is_final=true only when the whole story
reaches a satisfying ending.

Narration language: {LANGUAGE}
Visual style: {STYLE}

Return ONLY JSON:

{{
 "story_title":{json.dumps(state['story_title'], ensure_ascii=False)},
 "is_final":false,
 "recap":"",
 "title":"",
 "hook_text":"",
 "description":"",
 "tags":[],
 "scenes":[
  {{
   "narration":"",
   "image_prompt":"",
   "motion_prompt":""
  }},
  {{
   "narration":"",
   "image_prompt":"",
   "motion_prompt":""
  }}
 ]
}}
"""

    return validate_part(
        gemini_json(prompt),
        int(state["next_part"])
    )


# ============================================================
# STORY PROGRESS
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

    if state.get("completed", False):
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
# IMAGE GENERATION
# ============================================================

def validate_image(path):
    try:
        with Image.open(path) as img:
            img.verify()

        with Image.open(path) as img:
            return img.width > 100 and img.height > 100

    except Exception:
        return False


def generate_image(prompt, output_path):
    full_prompt = (
        f"{STYLE}. {prompt}. "
        "Single cinematic frame, vertical 9:16, "
        "consistent character design, detailed environment, "
        "no text, no logo, no watermark."
    )

    url = (
        "https://image.pollinations.ai/prompt/"
        f"{urllib.parse.quote(full_prompt)}"
        "?width=768&height=1365&model=flux&nologo=true"
    )

    last_error = None

    for attempt in range(4):
        try:
            print(
                f"Generating image attempt {attempt + 1}"
            )

            response = requests.get(
                url,
                timeout=180
            )

            response.raise_for_status()

            Path(output_path).write_bytes(
                response.content
            )

            with Image.open(output_path) as img:
                img = img.convert("RGB").resize(
                    (W, H),
                    Image.Resampling.LANCZOS
                )

                img.save(
                    output_path,
                    quality=94
                )

            if not validate_image(output_path):
                raise RuntimeError(
                    "Image provider returned invalid image."
                )

            return str(output_path)

        except Exception as exc:
            last_error = exc
            time.sleep(5 * (attempt + 1))

    raise RuntimeError(
        f"Image generation failed: {last_error}"
    )


# ============================================================
# HUGGING FACE IMAGE TO VIDEO
# ============================================================

def generate_ai_video(
    image_path,
    motion_prompt,
    output_path
):
    from gradio_client import Client, handle_file

    errors = []

    for space_id in HF_SPACES:
        try:
            print(
                "Connecting to Hugging Face Space:",
                space_id
            )

            client = Client(
                space_id,
                hf_token=HF_TOKEN
            )

            api = client.view_api(
                return_format="dict"
            )

            endpoints = api.get(
                "named_endpoints",
                {}
            )

            for endpoint, info in endpoints.items():
                params = info.get(
                    "parameters",
                    []
                )

                param_names = [
                    str(p.get("parameter_name", "")).lower()
                    for p in params
                ]

                if not any(
                    "image" in name
                    for name in param_names
                ):
                    continue

                if not any(
                    ("prompt" in name or "text" in name)
                    for name in param_names
                ):
                    continue

                args = []
                supported = True

                for p in params:
                    name = str(
                        p.get("parameter_name", "")
                    ).lower()

                    default = p.get(
                        "parameter_default"
                    )

                    if "image" in name:
                        args.append(
                            handle_file(str(image_path))
                        )

                    elif (
                        "prompt" in name
                        or "text" in name
                    ):
                        args.append(motion_prompt)

                    elif (
                        "duration" in name
                        or "seconds" in name
                    ):
                        args.append(4)

                    elif "seed" in name:
                        args.append(
                            random.randint(1, 999999)
                        )

                    elif "negative" in name:
                        args.append(
                            "blur, flicker, distorted face, extra limbs"
                        )

                    elif (
                        "guidance" in name
                        or "scale" in name
                    ):
                        args.append(3.0)

                    elif default is not None:
                        args.append(default)

                    else:
                        supported = False
                        break

                if not supported:
                    continue

                print(
                    "Trying endpoint:",
                    endpoint
                )

                result = client.predict(
                    *args,
                    api_name=endpoint
                )

                candidates = []

                def walk(value):
                    if isinstance(value, str):
                        if value.startswith(
                            ("http://", "https://")
                        ):
                            candidates.append(value)

                        elif os.path.isfile(value):
                            candidates.append(value)

                    elif isinstance(value, dict):
                        for item in value.values():
                            walk(item)

                    elif isinstance(value, (list, tuple)):
                        for item in value:
                            walk(item)

                walk(result)

                for candidate in candidates:
                    try:
                        if os.path.isfile(candidate):
                            shutil.copyfile(
                                candidate,
                                output_path
                            )

                        else:
                            r = requests.get(
                                candidate,
                                timeout=240
                            )

                            r.raise_for_status()

                            Path(output_path).write_bytes(
                                r.content
                            )

                        if validate_media(output_path):
                            return str(output_path)

                    except Exception:
                        continue

            errors.append(
                f"{space_id}: no compatible endpoint/result"
            )

        except Exception as exc:
            errors.append(
                f"{space_id}: {exc}"
            )

            print(
                "Space failed:",
                str(exc)[:250]
            )

    raise RuntimeError(
        "No configured Hugging Face Space generated a video. "
        "Check whether the Space is online and supports "
        "a compatible image-to-video API. "
        + " | ".join(errors)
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

    await communicate.save(
        str(output_path)
    )


def generate_voice(text, output_path):
    if not str(text).strip():
        raise RuntimeError(
            "Narration is empty."
        )

    try:
        asyncio.run(
            edge_voice(text, output_path)
        )

    except RuntimeError:
        loop = asyncio.new_event_loop()

        try:
            loop.run_until_complete(
                edge_voice(text, output_path)
            )

        finally:
            loop.close()

    if (
        not Path(output_path).exists()
        or Path(output_path).stat().st_size < 1000
    ):
        raise RuntimeError(
            "Edge TTS did not create a valid audio file."
        )

    return str(output_path)


# ============================================================
# VIDEO PROCESSING
# ============================================================

def normalize_video(
    input_path,
    output_path,
    duration=5
):
    run_cmd([
        "ffmpeg",
        "-y",
        "-i", str(input_path),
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
        raise RuntimeError(
            "Normalized AI clip is invalid."
        )

    return str(output_path)


def add_audio_to_clip(
    video_path,
    voice_path,
    output_path
):
    run_cmd([
        "ffmpeg",
        "-y",
        "-i", str(video_path),
        "-i", str(voice_path),
        "-filter_complex",
        "[1:a]aresample=44100,volume=1.0[a]",
        "-map", "0:v:0",
        "-map", "[a]",
        "-shortest",
        "-c:v", "copy",
        "-c:a", "aac",
        "-b:a", "160k",
        "-movflags", "+faststart",
        str(output_path)
    ])

    if not validate_media(output_path):
        raise RuntimeError(
            "Audio/video clip is invalid."
        )

    return str(output_path)


def get_font(size):
    candidates = [
        "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "DejaVuSans-Bold.ttf"
    ]

    for candidate in candidates:
        try:
            return ImageFont.truetype(
                candidate,
                size
            )

        except Exception:
            pass

    return ImageFont.load_default()


def make_caption_image(text, output_path):
    img = Image.new(
        "RGBA",
        (W, H),
        (0, 0, 0, 0)
    )

    draw = ImageDraw.Draw(img)
    font = get_font(52)

    lines = []
    current = ""

    for word in str(text).split():
        trial = (
            current + " " + word
        ).strip()

        if (
            draw.textbbox(
                (0, 0),
                trial,
                font=font
            )[2] <= W - 100
        ):
            current = trial

        else:
            if current:
                lines.append(current)

            current = word

    if current:
        lines.append(current)

    y = int(H * 0.76)

    for line in lines[:3]:
        bbox = draw.textbbox(
            (0, 0),
            line,
            font=font,
            stroke_width=3
        )

        width = bbox[2] - bbox[0]

        draw.text(
            ((W - width) // 2, y),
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

    make_caption_image(
        text,
        caption_path
    )

    run_cmd([
        "ffmpeg",
        "-y",
        "-i", str(video_path),
        "-i", str(caption_path),
        "-filter_complex",
        "[0:v][1:v]overlay=0:0",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "22",
        "-c:a", "copy",
        "-pix_fmt", "yuv420p",
        str(output_path)
    ])

    if not validate_media(output_path):
        raise RuntimeError(
            "Captioned clip is invalid."
        )

    return str(output_path)


def concatenate_videos(
    video_paths,
    output_path
):
    list_path = WORK / "concat_list.txt"

    with open(
        list_path,
        "w",
        encoding="utf-8"
    ) as f:

        for path in video_paths:
            escaped = (
                str(Path(path).resolve())
                .replace("'", "'\\''")
            )

            f.write(
                f"file '{escaped}'\n"
            )

    run_cmd([
        "ffmpeg",
        "-y",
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
        raise RuntimeError(
            "Final concatenated video is invalid."
        )

    return str(output_path)


def add_background_music(
    video_path,
    output_path
):
    if not Path(MUSIC_FILE).exists():
        shutil.copyfile(
            video_path,
            output_path
        )

        return str(output_path)

    run_cmd([
        "ffmpeg",
        "-y",
        "-i", str(video_path),
        "-stream_loop", "-1",
        "-i", MUSIC_FILE,
        "-filter_complex",
        "[1:a]volume=0.10[m];"
        "[0:a][m]amix=inputs=2:duration=first[a]",
        "-map", "0:v:0",
        "-map", "[a]",
        "-c:v", "copy",
        "-c:a", "aac",
        "-shortest",
        "-movflags", "+faststart",
        str(output_path)
    ])

    if not validate_media(output_path):
        raise RuntimeError(
            "Music-mixed video is invalid."
        )

    return str(output_path)


# ============================================================
# THUMBNAIL
# ============================================================

def make_thumbnail(image_path, text):
    img = Image.open(
        image_path
    ).convert("RGB")

    img.thumbnail(
        (1280, 720),
        Image.Resampling.LANCZOS
    )

    background = Image.new(
        "RGB",
        (1280, 720),
        "black"
    )

    background.paste(
        img,
        (
            (1280 - img.width) // 2,
            (720 - img.height) // 2
        )
    )

    draw = ImageDraw.Draw(background)
    font = get_font(52)

    words = str(text).split()
    lines = []
    current = ""

    for word in words:
        trial = (
            current + " " + word
        ).strip()

        if (
            draw.textbbox(
                (0, 0),
                trial,
                font=font
            )[2] < 1180
        ):
            current = trial

        else:
            if current:
                lines.append(current)

            current = word

    if current:
        lines.append(current)

    y = 560

    for line in lines[:2]:
        bbox = draw.textbbox(
            (0, 0),
            line,
            font=font,
            stroke_width=3
        )

        width = bbox[2] - bbox[0]

        draw.text(
            ((1280 - width) // 2, y),
            line,
            font=font,
            fill="white",
            stroke_width=4,
            stroke_fill="black"
        )

        y += 65

    output = WORK / "thumbnail.jpg"

    background.save(
        output,
        quality=92
    )

    return str(output)


# ============================================================
# YOUTUBE AUTHENTICATION
# ============================================================

def youtube_service():
    token_file = os.environ.get(
        "YOUTUBE_TOKEN_FILE",
        "token.json"
    )

    if not Path(token_file).exists():
        raise RuntimeError(
            "token.json is missing. Add authorized YouTube "
            "OAuth token JSON using YOUTUBE_TOKEN_JSON secret."
        )

    creds = Credentials.from_authorized_user_file(
        token_file,
        [
            "https://www.googleapis.com/auth/youtube.upload"
        ]
    )

    if creds.expired and creds.refresh_token:
        creds.refresh(Request())

        Path(token_file).write_text(
            creds.to_json(),
            encoding="utf-8"
        )

    if not creds.valid:
        raise RuntimeError(
            "YouTube OAuth token is invalid or expired."
        )

    return build(
        "youtube",
        "v3",
        credentials=creds,
        cache_discovery=False
    )


# ============================================================
# YOUTUBE UPLOAD
# ============================================================

def upload_youtube(
    video_path,
    thumbnail_path,
    data,
    state
):
    youtube = youtube_service()

    title = str(
        data.get("title")
        or state["story_title"]
    )[:100]

    description = str(
        data.get("description", "")
    )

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
            "tags": [
                str(tag)[:100]
                for tag in tags[:25]
            ],
            "categoryId": "24"
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": MADE_FOR_KIDS
        }
    }

    media = MediaFileUpload(
        str(video_path),
        mimetype="video/mp4",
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
            print(
                "YouTube upload:",
                int(status.progress() * 100),
                "%"
            )

    video_id = response["id"]

    try:
        youtube.thumbnails().set(
            videoId=video_id,
            media_body=MediaFileUpload(
                str(thumbnail_path),
                mimetype="image/jpeg"
            )
        ).execute()

    except Exception as exc:
        print(
            "Thumbnail upload warning:",
            exc
        )

    return video_id


# ============================================================
# BUILD ONE SCENE
# ============================================================

def build_scene(scene, index):
    image_path = WORK / f"scene_{index + 1}.jpg"

    raw_path = WORK / f"scene_{index + 1}_raw.mp4"

    normalized_path = (
        WORK / f"scene_{index + 1}_normalized.mp4"
    )

    voice_path = WORK / f"scene_{index + 1}.mp3"

    audio_path = (
        WORK / f"scene_{index + 1}_audio.mp4"
    )

    final_path = (
        WORK / f"scene_{index + 1}_final.mp4"
    )

    generate_image(
        scene["image_prompt"],
        image_path
    )

    generate_ai_video(
        image_path,
        scene["motion_prompt"],
        raw_path
    )

    normalize_video(
        raw_path,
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
        audio_path
    )

    add_caption(
        audio_path,
        scene["narration"],
        final_path
    )

    return (
        str(final_path),
        str(image_path)
    )


# ============================================================
# CREATE FINAL SHORT VIDEO
# ============================================================

def create_final_video(data):
    clips = []
    first_image = None

    for index, scene in enumerate(data["scenes"]):
        clip, image = build_scene(
            scene,
            index
        )

        clips.append(clip)

        if first_image is None:
            first_image = image

    combined = WORK / "combined.mp4"

    concatenate_videos(
        clips,
        combined
    )

    with_music = (
        WORK / "final_with_music.mp4"
    )

    add_background_music(
        combined,
        with_music
    )

    final_path = (
        WORK / f"story_part_{data['part_no']}.mp4"
    )

    shutil.copyfile(
        with_music,
        final_path
    )

    if not validate_media(final_path):
        raise RuntimeError(
            "Final video failed validation."
        )

    duration = get_duration(final_path)

    print(
        f"Final video duration: {duration:.1f} seconds"
    )

    if duration > 60:
        raise RuntimeError(
            "Video exceeds the 60-second Shorts limit."
        )

    return (
        str(final_path),
        first_image
    )


# ============================================================
# MAIN DAILY PROCESS
# ============================================================

def main():
    require_configuration()

    print("=" * 55)
    print("DAILY AI STORY SHORTS")
    print("=" * 55)

    state, data = get_or_create_part()

    print(
        "Story:",
        state["story_title"]
    )

    print(
        "Part:",
        data["part_no"]
    )

    print(
        "Final part:",
        data["is_final"]
    )

    video_path, first_image = create_final_video(
        data
    )

    thumbnail_path = make_thumbnail(
        first_image,
        data.get("hook_text")
        or state["story_title"]
    )

    # Upload first. Save progress only after successful upload.
    video_id = upload_youtube(
        video_path,
        thumbnail_path,
        data,
        state
    )

    state.setdefault(
        "uploaded_parts",
        []
    ).append({
        "part_no": data["part_no"],
        "video_id": video_id,
        "url": f"https://youtu.be/{video_id}"
    })

    state["last_recap"] = data.get(
        "recap",
        ""
    )

    state["next_part"] = (
        int(data["part_no"]) + 1
    )

    state["completed"] = bool(
        data["is_final"]
    )

    state["pending_part"] = None

    save_story_state(state)

    print("=" * 55)
    print("UPLOAD SUCCESS")
    print(
        "Video:",
        f"https://youtu.be/{video_id}"
    )
    print("Privacy requested: PUBLIC")
    print(
        "Story completed:",
        state["completed"]
    )
    print("=" * 55)


# ============================================================
# RETRY SYSTEM
# ============================================================

if __name__ == "__main__":
    last_error = None

    for attempt in range(
        1,
        MAX_RETRIES + 1
    ):
        try:
            main()
            break

        except Exception as exc:
            last_error = exc

            print(
                f"Run attempt {attempt}/{MAX_RETRIES} failed: {exc}"
            )

            if attempt < MAX_RETRIES:
                print(
                    "Retrying same pending part in",
                    RETRY_WAIT_SECONDS,
                    "seconds."
                )

                time.sleep(
                    RETRY_WAIT_SECONDS
                )

    else:
        raise SystemExit(
            "All attempts failed. Same part remains pending: "
            + str(last_error)
        )
