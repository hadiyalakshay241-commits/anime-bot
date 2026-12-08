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
# SETTINGS & FULL REFERENCE BLUEPRINT (FROM 49169_2.MP4)
# ============================================================

W, H, FPS = 1080, 1920, 30
WORK = Path("work")
WORK.mkdir(exist_ok=True)

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

LANGUAGE = os.environ.get("LANGUAGE", "Hindi")
VOICE = os.environ.get("VOICE", "hi-IN-SwaraNeural")

NICHE = os.environ.get(
    "NICHE",
    "manhwa webtoon underdog aura-ranking comedy-drama with rivalry and mystical awakening",
)
STYLE = os.environ.get(
    "STYLE",
    "high detail Korean manhwa webtoon anime art style, crisp ink linework, "
    "expressive eyes and dramatic reactions, glowing golden/neon AURA badge above character heads, "
    "rich lighting and magic energy effects, vertical 9:16",
)

REFERENCE_BLUEPRINT = os.environ.get(
    "REFERENCE_BLUEPRINT",
    "Full video flow & style blueprint inspired by 49169_2.mp4 (always create fresh characters, "
    "names, and plot beats rather than copying verbatim): "
    "1) Opening & humiliation: A low-aura protagonist (e.g. AURA 10, white messy hair, blue eyes, "
    "black jacket over white tee) worries in front of a mirror before entering a grand academy/campus "
    "(e.g. AURA UNIVERSITY) where peers display higher AURA badges (200+, 300+, 400+) and a rival "
    "(e.g. AURA 700+) mocks his low aura. "
    "2) Classroom & crush/rivalry escalation: The protagonist introduces himself in class with a low aura "
    "score, faces ridicule, and later meets a high-aura girl (e.g. AURA 900+); when he tries to talk "
    "to her, the high-aura rival intervenes and humiliates him in front of others. "
    "3) Nighttime twist & ancient awakening: Alone at night feeling defeated, the protagonist discovers "
    "a glowing mystical wooden chest and an ancient glowing book/grimoire; three towering high-aura "
    "spirits or entities (e.g. AURA 1000+, AURA 1500+, AURA 2000+) emerge with energy beams, declaring "
    "that his destiny is about to change, ending on a dramatic cliffhanger/part tease.",
)

HF_I2V_SPACES = [
    x.strip()
    for x in os.environ.get(
        "HF_I2V_SPACES",
        "Lightricks/ltx-video-distilled,"
        "Wan-AI/Wan2.1-I2V-14B-480P,"
        "tencent/HunyuanVideo-I2V,"
        "THUDM/CogVideoX-5B-Space,"
        "guoyww/AnimateDiff",
    ).split(",")
    if x.strip()
]
HF_TALK_SPACES = [
    x.strip()
    for x in os.environ.get(
        "HF_TALK_SPACES",
        "vinthony/SadTalker,"
        "camenduru/wav2lip,"
        "KwaiVGI/LivePortrait",
    ).split(",")
    if x.strip()
]
HF_TOKEN = os.environ.get("HF_TOKEN") or None
HF_PER_SPACE_TIMEOUT = int(os.environ.get("HF_PER_SPACE_TIMEOUT", "75"))

STORY_STATE_FILE = Path("story_state.json")
STORY_ARCHIVE_FILE = Path("story_archive.json")
PRIVACY = os.environ.get("PRIVACY", "public")
MADE_FOR_KIDS = os.environ.get("MADE_FOR_KIDS", "false").lower() == "true"
MUSIC_FILE = os.environ.get("MUSIC_FILE", "music.mp3")

SCENES_PER_PART = 2
MIN_PARTS_PER_STORY = max(2, int(os.environ.get("MIN_PARTS_PER_STORY", "3")))
MAX_PARTS_PER_STORY = max(MIN_PARTS_PER_STORY, int(os.environ.get("MAX_PARTS_PER_STORY", "6")))
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "2"))
RETRY_WAIT_SECONDS = int(os.environ.get("RETRY_WAIT_SECONDS", "60"))


# ============================================================
# GENERAL FUNCTIONS
# ============================================================

def run_cmd(args, timeout=300):
    try:
        return subprocess.run(
            args, check=True, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Command timed out ({' '.join(args[:2])}) after {timeout}s") from exc
    except subprocess.CalledProcessError as exc:
        err_tail = (exc.stderr or "").strip()[-400:]
        raise RuntimeError(f"Command failed ({' '.join(args[:2])}): {err_tail}") from exc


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


def archive_completed_story(state):
    if not state:
        return
    archive = load_json(STORY_ARCHIVE_FILE, [])
    if not isinstance(archive, list):
        archive = []
    entry = dict(state)
    entry["archived_at"] = int(time.time())
    archive.append(entry)
    atomic_json_save(STORY_ARCHIVE_FILE, archive)


def get_duration(path):
    r = run_cmd([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ], timeout=30)
    val = float((r.stdout or "0").strip())
    if val <= 0:
        raise RuntimeError(f"Non-positive media duration for {path}")
    return val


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
        if m == "gemini-2.5-flash":
            m = "gemini-3.5-flash-lite"
        if m not in models:
            models.append(m)
    return models


def gemini_json(prompt):
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    last_error = None
    for model in gemini_models():
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        for attempt in range(3):
            try:
                r = requests.post(
                    url, json=body, headers={"x-goog-api-key": GEMINI_KEY}, timeout=120
                )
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
        sc.setdefault("is_speaking", True)

    part_no = int(expected_part)
    raw_final = bool(data.get("is_final", False))
    if part_no < MIN_PARTS_PER_STORY:
        is_final = False
    elif part_no >= MAX_PARTS_PER_STORY:
        is_final = True
    else:
        is_final = raw_final

    data["part_no"] = part_no
    data["is_final"] = is_final
    for k, v in (
        ("story_title", ""), ("story_bible", ""), ("story_arc", ""),
        ("title", ""), ("recap", ""), ("description", ""), ("tags", []),
    ):
        data.setdefault(k, v)
    data.setdefault("hook_text", scenes[0]["narration"])
    return data


JSON_SHAPE = """{{
 "story_title":{title},
 "story_bible":"",
 "story_arc":"",
 "is_final":{is_final_str},
 "recap":"",
 "title":"",
 "hook_text":"",
 "description":"",
 "tags":[],
 "scenes":[
  {{"narration":"","is_speaking":true,"image_prompt":"","motion_prompt":""}},
  {{"narration":"","is_speaking":true,"image_prompt":"","motion_prompt":""}}
 ]
}}"""


def _past_story_titles():
    archive = load_json(STORY_ARCHIVE_FILE, [])
    if not isinstance(archive, list):
        return []
    titles = [str(item.get("story_title", "")).strip() for item in archive if item.get("story_title")]
    return titles[-12:]


def generate_first_part():
    past_titles = _past_story_titles()
    avoid_clause = (
        f"Do NOT reuse or copy these past story titles/plots: {', '.join(past_titles)}."
        if past_titles
        else ""
    )
    prompt = f"""
Create Part 1 of a fresh, original manhwa/webtoon anime story series
following the full reference blueprint below for art style, AURA badges, drama pacing,
mystical discovery, and cliffhanger energy.

Full reference blueprint: {REFERENCE_BLUEPRINT}
Genre: {NICHE}
Narration language: {LANGUAGE}
Visual style: {STYLE}
{avoid_clause}

Invent brand-new character names and fresh scenes following the blueprint's progression
from low-aura underdog humiliation to mystical discovery/awakening.
The complete story MUST span {MIN_PARTS_PER_STORY} to {MAX_PARTS_PER_STORY} parts.
Part 1 MUST set is_final=false and end on a dramatic cliffhanger.
Each part has 2 scenes. Each scene narration is ONE short, punchy sentence (max 12 words).

In story_bible, define the protagonist's exact look, outfit, and floating AURA badge
so both scenes and every part stay consistent.
image_prompt: English, vertical 9:16, manhwa/webtoon anime style, include floating
golden/neon AURA rank badge above character heads, clear expression and action.
motion_prompt: English, describe character movement, expressive reaction, aura/energy glow,
and dynamic camera zoom/pan.
title: catchy title under 55 characters (include Part 1). hook_text: at most 5 words in {LANGUAGE}.

Return ONLY JSON:
{JSON_SHAPE.format(title='""', is_final_str="false")}
"""
    return validate_part(gemini_json(prompt), 1)


def generate_next_part(state):
    next_no = int(state["next_part"])
    must_end = next_no >= MAX_PARTS_PER_STORY
    can_end = next_no >= MIN_PARTS_PER_STORY
    ending_rule = (
        "This is the FINAL part. Resolve the story and aura breakthrough completely; set is_final=true."
        if must_end
        else (
            "Set is_final=true ONLY if the central story resolves satisfyingly here; otherwise set is_final=false."
            if can_end
            else "Continue the story directly and set is_final=false with a strong cliffhanger."
        )
    )
    prompt = f"""
Continue the EXACT SAME manhwa/webtoon anime story. Do not start a new story.

Full reference blueprint: {REFERENCE_BLUEPRINT}
Story title: {state['story_title']}
Character bible: {state['story_bible']}
Overall story arc: {state['story_arc']}
Previous recap: {state['last_recap']}
Current part number: {next_no}

Create ONLY Part {next_no} with 2 scenes continuing directly from the previous part.
Each scene narration is ONE short sentence (max 12 words) in {LANGUAGE}.
Keep character look, outfit, floating AURA rank badges, and manhwa anime style consistent.
{ending_rule}
image_prompt and motion_prompt are English. Visual style: {STYLE}
title: catchy title under 55 characters (include Part {next_no}).
hook_text: at most 5 words in {LANGUAGE}.

Return ONLY JSON:
{JSON_SHAPE.format(title=json.dumps(state['story_title'], ensure_ascii=False), is_final_str="true" if must_end else "false")}
"""
    return validate_part(gemini_json(prompt), next_no)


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
    if state is None:
        data = generate_first_part()
        state = create_story_state(data)
        save_story_state(state)
        return state, data

    if state.get("completed", False):
        print("Previous story completed. Archiving full story before starting a new story...")
        archive_completed_story(state)
        data = generate_first_part()
        state = create_story_state(data)
        save_story_state(state)
        return state, data

    if state.get("pending_part"):
        validated = validate_part(state["pending_part"], int(state.get("next_part", 1)))
        state["pending_part"] = validated
        save_story_state(state)
        return state, validated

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
            if img.width < 100 or img.height < 100:
                return False
            g = img.convert("L").resize((64, 64))
            return ImageStat.Stat(g).stddev[0] > 12
    except Exception:
        return False


def gradient_image(output_path, seed):
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    for y in range(H):
        c = int(30 + 90 * y / H)
        d.line([(0, y), (W, y)], fill=(c, 20 + (seed * 7) % 60, 120 - c // 2))
    img.save(output_path, quality=92)


def generate_image(prompt, output_path, seed, bible=""):
    bible_txt = f" Character & badge guide: {str(bible).strip()}." if str(bible or "").strip() else ""
    full_prompt = (
        f"{STYLE}.{bible_txt} {prompt}. Single manhwa webtoon anime frame, vertical 9:16, "
        "consistent character design, glowing AURA rank badge above character head, "
        "no watermark."
    )
    for attempt in range(4):
        model = "flux" if attempt % 2 == 0 else "turbo"
        url = (
            "https://image.pollinations.ai/prompt/"
            + urllib.parse.quote(full_prompt)
            + f"?width=768&height=1365&model={model}&nologo=true&seed={seed + attempt * 17}"
        )
        try:
            print(f"Generating image attempt {attempt + 1}")
            r = requests.get(url, timeout=90)
            r.raise_for_status()
            Path(output_path).write_bytes(r.content)
            with Image.open(output_path) as img:
                img = img.convert("RGB")
                cw, ch = int(img.width * 0.94), int(img.height * 0.94)
                img = img.crop((0, 0, cw, ch)).resize((W, H), Image.Resampling.LANCZOS)
                img.save(output_path, quality=94)
            if validate_image(output_path):
                return str(output_path)
            print("Image was blank, retrying")
        except Exception as exc:
            print("Image try failed:", str(exc)[:150])
        time.sleep(8 + 5 * attempt)
    raise RuntimeError("Image generation failed")


def make_scene_image(prompt, index, seed, bible=""):
    path = WORK / f"scene_{index + 1}.jpg"
    try:
        return generate_image(prompt, path, seed, bible=bible)
    except Exception:
        prev = WORK / f"scene_{index}.jpg"
        if index > 0 and prev.exists():
            print("Reusing previous scene image")
            with Image.open(prev) as im:
                im = im.convert("RGB")
                z = 1.25
                cw, ch = int(W / z), int(H / z)
                x0, y0 = (seed * 53) % max(1, W - cw), (seed * 31) % max(1, H - ch)
                im.crop((x0, y0, x0 + cw, y0 + ch)).resize((W, H)).save(path, quality=92)
            return str(path)
        gradient_image(path, seed)
        return str(path)


# ============================================================
# HUGGING FACE REAL ANIMATION (TRY ALL UNTIL ONE SUCCEEDS)
# ============================================================

def enrich_motion_prompt(motion_prompt, scene):
    base = str(motion_prompt or "").strip()
    narration = str(scene.get("narration", "")).lower()
    action_hint = "expressive manhwa anime character moving with clear facial emotion and glowing AURA badge"
    if any(w in narration for w in ("run", "fast", "escape", "chase", "bhag", "daud", "દોડ", "ભાગ")):
        action_hint = "character moving fast with energetic stride, hair and jacket flowing, glowing energy"
    elif any(w in narration for w in ("walk", "step", "move", "chal", "ચાલ", "પગલાં")):
        action_hint = "character walking forward with dramatic posture and expressive face"

    talk_hint = ", mouth moving and speaking expressively in sync with dialogue" if scene.get("is_speaking", True) else ""
    cam_hint = ", smooth manhwa camera pan and dramatic zoom, no static freeze"
    if action_hint.split(",")[0].lower() not in base.lower():
        return f"{base}, {action_hint}{talk_hint}{cam_hint}".strip(", ")
    return f"{base}{talk_hint}{cam_hint}".strip(", ")


def _extract_media_from_result(result, output_path):
    candidates = []

    def walk(val):
        if isinstance(val, str):
            low = val.lower()
            if low.endswith((".mp4", ".webm", ".mov")) or os.path.isfile(val):
                candidates.append(val)
        elif isinstance(val, dict):
            for k in ("video", "path", "url", "value"):
                if k in val:
                    walk(val[k])
            for v in val.values():
                walk(v)
        elif isinstance(val, (list, tuple)):
            for item in val:
                walk(item)

    walk(result)
    for cand in candidates:
        try:
            if os.path.isfile(cand):
                shutil.copyfile(cand, output_path)
            elif str(cand).startswith(("http://", "https://")):
                rr = requests.get(cand, timeout=120)
                rr.raise_for_status()
                Path(output_path).write_bytes(rr.content)
            else:
                continue
            if validate_media(output_path):
                return str(output_path)
        except Exception:
            continue
    return None


def _connect_gradio(space_id):
    from gradio_client import Client

    try:
        return Client(space_id, token=HF_TOKEN, httpx_kwargs={"timeout": 45.0})
    except TypeError:
        
