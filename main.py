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
        try:
            return Client(space_id, hf_token=HF_TOKEN)
        except TypeError:
            return Client(space_id)


def _build_i2v_args(info, image_path, prompt):
    params = info.get("parameters", [])
    if not params:
        return None
    names = [str(p.get("parameter_name", "")).lower() for p in params]
    if not any(k in n for n in names for k in ("image", "img", "frame")):
        return None

    from gradio_client import handle_file

    args, used_img, used_prompt = [], False, False
    for p, name in zip(params, names):
        default = p.get("parameter_default")
        has_default = bool(p.get("parameter_has_default")) or (default is not None)
        if "negative" in name:
            args.append("blur, flicker, frozen pose, distorted face, extra limbs, watermark, text")
        elif any(k in name for k in ("image", "img", "frame")) and not used_img:
            args.append(handle_file(str(image_path)))
            used_img = True
        elif any(k in name for k in ("image", "img", "frame")):
            args.append(default if has_default else None)
        elif any(k in name for k in ("prompt", "text", "motion", "caption")) and not used_prompt:
            args.append(prompt)
            used_prompt = True
        elif "seed" in name:
            args.append(random.randint(1, 999999))
        elif has_default:
            args.append(default)
        else:
            return None
    return args if (used_img and used_prompt) else None


def generate_ai_video(image_path, motion_prompt, output_path):
    """Tries across ALL configured free HF I2V spaces until one produces a valid video."""
    if not HF_I2V_SPACES:
        raise RuntimeError("No HF I2V Spaces configured.")

    errors = []
    for space_id in HF_I2V_SPACES:
        start_t = time.time()
        try:
            print("Trying HF I2V Space:", space_id)
            client = _connect_gradio(space_id)
            api = client.view_api(return_format="dict", print_info=False)
            for endpoint, info in api.get("named_endpoints", {}).items():
                if time.time() - start_t > HF_PER_SPACE_TIMEOUT:
                    errors.append(f"{space_id}: timeout")
                    break
                args = _build_i2v_args(info, image_path, motion_prompt)
                if args is None:
                    continue
                print(f"Submitting I2V -> {space_id} [{endpoint}]")
                job = client.submit(*args, api_name=endpoint)
                result = job.result(timeout=HF_PER_SPACE_TIMEOUT)
                got = _extract_media_from_result(result, output_path)
                if got:
                    print(f"Success on I2V Space: {space_id}")
                    return got
            errors.append(f"{space_id}: no valid video")
        except Exception as exc:
            errors.append(f"{space_id}: {str(exc)[:160]}")
            print(f"I2V Space failed ({space_id}):", str(exc)[:200])
            continue

    raise RuntimeError("; ".join(errors) or "All HF I2V Spaces failed")


def _build_talk_args(info, visual_source_path, voice_path):
    params = info.get("parameters", [])
    if not params:
        return None
    names = [str(p.get("parameter_name", "")).lower() for p in params]
    has_audio_param = any(k in n for n in names for k in ("audio", "voice", "speech", "wav", "mp3"))
    has_vis_param = any(k in n for n in names for k in ("image", "img", "face", "video", "source"))
    if not (has_audio_param and has_vis_param):
        return None

    from gradio_client import handle_file

    args, used_vis, used_aud = [], False, False
    for p, name in zip(params, names):
        default = p.get("parameter_default")
        has_default = bool(p.get("parameter_has_default")) or (default is not None)
        if any(k in name for k in ("audio", "voice", "speech", "wav", "mp3")) and not used_aud:
            args.append(handle_file(str(voice_path)))
            used_aud = True
        elif any(k in name for k in ("image", "img", "face", "video", "source")) and not used_vis:
            args.append(handle_file(str(visual_source_path)))
            used_vis = True
        elif "seed" in name:
            args.append(random.randint(1, 999999))
        elif has_default:
            args.append(default)
        else:
            return None
    return args if (used_vis and used_aud) else None


def generate_lip_sync_video(visual_source_path, voice_path, output_path):
    """Tries across ALL configured free HF Talking/Lip-Sync spaces until one succeeds."""
    if not HF_TALK_SPACES:
        return None

    for space_id in HF_TALK_SPACES:
        start_t = time.time()
        try:
            print("Trying HF Lip-Sync Space:", space_id)
            client = _connect_gradio(space_id)
            api = client.view_api(return_format="dict", print_info=False)
            for endpoint, info in api.get("named_endpoints", {}).items():
                if time.time() - start_t > HF_PER_SPACE_TIMEOUT:
                    break
                args = _build_talk_args(info, visual_source_path, voice_path)
                if args is None:
                    continue
                print(f"Submitting Lip-Sync -> {space_id} [{endpoint}]")
                job = client.submit(*args, api_name=endpoint)
                result = job.result(timeout=HF_PER_SPACE_TIMEOUT)
                got = _extract_media_from_result(result, output_path)
                if got:
                    print(f"Success on Lip-Sync Space: {space_id}")
                    return got
        except Exception as exc:
            print(f"Lip-Sync Space failed ({space_id}):", str(exc)[:200])
            continue
    return None


# ============================================================
# VOICE
# ============================================================

async def edge_voice(text, output_path):
    await edge_tts.Communicate(text=text, voice=VOICE, rate="+6%").save(str(output_path))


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
        time.sleep(3)
    raise RuntimeError("Edge TTS did not create a valid audio file.")


# ============================================================
# VIDEO PROCESSING (MULTI-POSE ALTERNATIVE + FALLBACK)
# ============================================================

VF_FILL = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},setsar=1"


def still_to_video(image_path, output_path, duration, index=0):
    """Last-resort motion fallback with dynamic pan/zoom."""
    frames = max(30, int(duration * FPS) + 1)
    span = max(1, frames - 1)
    if index % 2 == 0:
        x_expr = f"(iw-iw/zoom)*on/{span}"
        y_expr = "ih/2-(ih/zoom/2)"
    else:
        x_expr = f"(iw-iw/zoom)*(1-on/{span})"
        y_expr = f"max(0,min(ih-ih/zoom,(ih-ih/zoom)*(0.35+0.3*on/{span})))"

    vf = (
        f"scale=1296:2304:flags=lanczos,"
        f"zoompan=z='min(zoom+0.0014,1.22)':x='{x_expr}':y='{y_expr}':"
        f"d={frames}:s={W}x{H}:fps={FPS},format=yuv420p"
    )
    run_cmd([
        "ffmpeg", "-y", "-i", str(image_path), "-vf", vf,
        "-t", f"{duration:.2f}", "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-pix_fmt", "yuv420p", str(output_path),
    ], timeout=180)
    return str(output_path)


def multi_pose_to_video(base_image_path, scene, index, seed, output_path, duration, bible=""):
    """Alternative option when AI video spaces fail: consistent character action frames + motion."""
    pose_prompts = [
        f"{scene['image_prompt']}, dramatic confrontation or movement pose, intense manhwa expression",
        f"{scene['image_prompt']}, emotional reaction or aura energy surge, dynamic angle",
    ]
    pose_imgs = [str(base_image_path)]
    for idx, pprompt in enumerate(pose_prompts, start=2):
        p_path = WORK / f"scene_{index + 1}_pose{idx}.jpg"
        try:
            pose_imgs.append(generate_image(pprompt, p_path, seed + idx * 29, bible=bible))
        except Exception:
            continue

    if len(pose_imgs) == 1:
        return still_to_video(base_image_path, output_path, duration, index=index)

    seg_dur = max(1.2, duration / len(pose_imgs))
    seg_files = []
    try:
        for s_idx, img_p in enumerate(pose_imgs):
            seg_out = WORK / f"scene_{index + 1}_seg{s_idx}.mp4"
            still_to_video(img_p, seg_out, seg_dur, index=index + s_idx)
            seg_files.append(seg_out)

        concatenate_videos(seg_files, WORK / f"scene_{index + 1}_mp_raw.mp4")
        run_cmd([
            "ffmpeg", "-y", "-stream_loop", "-1",
            "-i", str(WORK / f"scene_{index + 1}_mp_raw.mp4"),
            "-t", f"{duration:.2f}", "-vf", VF_FILL, "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
            "-pix_fmt", "yuv420p", str(output_path),
        ], timeout=180)
        if validate_media(output_path):
            return str(output_path)
    finally:
        for sf in seg_files:
            if Path(sf).exists():
                Path(sf).unlink(missing_ok=True)
        mp_raw = WORK / f"scene_{index + 1}_mp_raw.mp4"
        if mp_raw.exists():
            mp_raw.unlink(missing_ok=True)

    return still_to_video(base_image_path, output_path, duration, index=index)


def normalize_video(input_path, output_path, duration):
    """Make AI clip match narration duration cleanly (forward+reverse loop)."""
    pp = Path(str(output_path) + ".pp.mp4")
    try:
        run_cmd([
            "ffmpeg", "-y", "-i", str(input_path),
            "-filter_complex", "[0:v]split[a][b];[b]reverse[r];[a][r]concat=n=2:v=1:a=0[v]",
            "-map", "[v]", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
            str(pp),
        ], timeout=180)
        run_cmd([
            "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(pp),
            "-t", f"{duration:.2f}", "-vf", VF_FILL, "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
            "-pix_fmt", "yuv420p", str(output_path),
        ], timeout=180)
    finally:
        if pp.exists():
            pp.unlink(missing_ok=True)
    if not validate_media(output_path):
        raise RuntimeError("Normalized AI clip is invalid.")
    return str(output_path)


def add_audio_to_clip(video_path, voice_path, output_path, duration):
    run_cmd([
        "ffmpeg", "-y", "-i", str(video_path), "-i", str(voice_path),
        "-filter_complex", "[1:a]aresample=44100,apad[a]",
        "-map", "0:v:0", "-map", "[a]", "-t", f"{duration:.2f}",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", str(output_path),
    ], timeout=180)
    if not validate_media(output_path):
        raise RuntimeError("Audio/video clip is invalid.")
    return str(output_path)


def get_font(size):
    name = {"hindi": "NotoSansDevanagari", "gujarati": "NotoSansGujarati"}.get(
        LANGUAGE.lower(), "NotoSans"
    )
    for pat in (
        f"/usr/share/fonts/**/{name}*Bold*.ttf",
        "/usr/share/fonts/**/DejaVuSans-Bold.ttf",
    ):
        found = sorted(glob.glob(pat, recursive=True), key=len)
        if found:
            return ImageFont.truetype(found[0], size)
    return ImageFont.load_default()


def get_latin_font(size):
    for pat in (
        "/usr/share/fonts/**/NotoSans*Bold*.ttf",
        "/usr/share/fonts/**/DejaVuSans-Bold.ttf",
    ):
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
    font = get_font(62)
    lines = wrap_lines(draw, text, font, W - 120)
    y = int(H * 0.75)
    for line in lines[:3]:
        w = draw.textbbox((0, 0), line, font=font)[2]
        draw.text(
            ((W - w) // 2, y), line, font=font, fill="white",
            stroke_width=6, stroke_fill="black",
        )
        y += 84
    img.save(output_path)
    return str(output_path)


def add_caption(video_path, text, output_path, index):
    cap = WORK / f"caption_{index}.png"
    make_caption_image(text, cap)
    run_cmd([
        "ffmpeg", "-y", "-i", str(video_path), "-i", str(cap),
        "-filter_complex", "[0:v][1:v]overlay=0:0",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
        "-c:a", "copy", "-pix_fmt", "yuv420p", str(output_path),
    ], timeout=180)
    if not validate_media(output_path):
        raise RuntimeError("Captioned clip is invalid.")
    return str(output_path)


def make_end_cta_image(part_no, is_final, output_path):
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    box_top, box_bot = int(H * 0.56), int(H * 0.71)
    draw.rounded_rectangle(
        [(60, box_top), (W - 60, box_bot)],
        radius=36,
        fill=(15, 15, 25, 225),
        outline=(255, 215, 0, 255),
        width=5,
    )

    if is_final:
        line1 = "Story Complete!"
        line2 = "Comment your thoughts below"
    else:
        next_part = int(part_no) + 1
        line1 = f"Comment 'Part {next_part}' for Part {next_part}"
        line2 = "Next part coming soon"

    f1 = get_latin_font(52)
    f2 = get_latin_font(44)
    l1_lines = wrap_lines(draw, line1, f1, W - 160)
    l2_lines = wrap_lines(draw, line2, f2, W - 160)

    y = box_top + 28
    for ln in l1_lines[:2]:
        tw = draw.textbbox((0, 0), ln, font=f1)[2]
        draw.text(
            ((W - tw) // 2, y), ln, font=f1, fill=(255, 225, 0),
            stroke_width=4, stroke_fill="black",
        )
        y += 62
    for ln in l2_lines[:2]:
        tw = draw.textbbox((0, 0), ln, font=f2)[2]
        draw.text(
            ((W - tw) // 2, y), ln, font=f2, fill="white",
            stroke_width=3, stroke_fill="black",
        )
        y += 54

    img.save(output_path)
    return str(output_path)


def add_ending_cta(video_path, part_no, is_final, output_path):
    total_dur = get_duration(video_path)
    cta_dur = min(2.5, max(1.0, total_dur * 0.2))
    start_t = max(0.0, total_dur - cta_dur)
    cta_png = WORK / "end_cta.png"
    make_end_cta_image(part_no, is_final, cta_png)

    run_cmd([
        "ffmpeg", "-y", "-i", str(video_path), "-i", str(cta_png),
        "-filter_complex", f"[0:v][1:v]overlay=0:0:enable='gte(t,{start_t:.2f})'[v]",
        "-map", "[v]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-c:a", "copy", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(output_path),
    ], timeout=240)
    if not validate_media(output_path):
        raise RuntimeError("CTA video is invalid.")
    return str(output_path)


def concatenate_videos(video_paths, output_path):
    lst = WORK / "concat_list.txt"
    with open(lst, "w", encoding="utf-8") as f:
        for p in video_paths:
            f.write("file '" + str(Path(p).resolve()).replace("'", "'\\''") + "'\n")
    run_cmd([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(output_path),
    ], timeout=240)
    if not validate_media(output_path):
        raise RuntimeError("Final concatenated video is invalid.")
    return str(output_path)


def add_background_music(video_path, output_path):
    if not Path(MUSIC_FILE).exists():
        shutil.copyfile(video_path, output_path)
        return str(output_path)
    run_cmd([
        "ffmpeg", "-y", "-i", str(video_path), "-stream_loop", "-1", "-i", MUSIC_FILE,
        "-filter_complex",
        "[1:a]volume=0.10[m];[0:a][m]amix=inputs=2:duration=first:normalize=0[a]",
        "-map", "0:v:0", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-shortest",
        "-movflags", "+faststart", str(output_path),
    ], timeout=240)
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
        draw.text(
            ((1280 - w) // 2, y), line, font=font, fill=(255, 225, 0),
            stroke_width=8, stroke_fill="black",
        )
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
            scopes=scopes,
        )
        creds.refresh(Request())
    else:
        token_file = os.environ.get("YOUTUBE_TOKEN_FILE", "token.json")
        if not Path(token_file).exists():
            raise RuntimeError(
                "No YouTube login: set YT_REFRESH_TOKEN, YT_CLIENT_ID, "
                "YT_CLIENT_SECRET secrets (or provide token.json)."
            )
        creds = Credentials.from_authorized_user_file(token_file, scopes)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
    if not creds.valid:
        raise RuntimeError("YouTube OAuth token is invalid or expired.")
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def upload_youtube(video_path, thumbnail_path, data, state):
    youtube = youtube_service()
    part_no = int(data["part_no"])
    is_final = bool(data.get("is_final", False))
    base_title = str(data.get("title") or state["story_title"]).strip()
    if f"part {part_no}" not in base_title.lower():
        base_title = f"{base_title} - Part {part_no}"
    title = base_title[:90]
    if "#shorts" not in title.lower():
        title += " #Shorts"

    cta_line = (
        "\n\nStory ends here! Comment what you loved most & Subscribe!"
        if is_final
        else f"\n\nComment 'Part {part_no + 1}' for Part {part_no + 1}! Next part coming soon!"
    )
    description = (
        str(data.get("description", ""))
        + f"\n\nStory: {state['story_title']}\nPart {part_no}"
        + cta_line
        + "\n\n#Shorts #manhwa #webtoon #AIgenerated #Part" + str(part_no)
    )
    tags = data.get("tags", [])
    if not isinstance(tags, list):
        tags = []
    body = {
        "snippet": {
            "title": title,
            "description": description[:4900],
            "tags": [str(t)[:100] for t in tags[:15]],
            "categoryId": "24",
        },
        "status": {
            "privacyStatus": PRIVACY,
            "selfDeclaredMadeForKids": MADE_FOR_KIDS,
            "containsSyntheticMedia": True,
        },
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
        youtube.thumbnails().set(
            videoId=video_id,
            media_body=MediaFileUpload(str(thumbnail_path), mimetype="image/jpeg"),
        ).execute()
    except Exception as exc:
        print("Thumbnail skipped:", exc)
    return video_id


# ============================================================
# BUILD VIDEO
# ============================================================

def build_scene(scene, index, part_no, bible=""):
    seed = (part_no * 101 + index * 7 + int(time.time()) % 1000)
    image_path = make_scene_image(scene["image_prompt"], index, seed, bible=bible)

    voice_path = WORK / f"scene_{index + 1}.mp3"
    generate_voice(scene["narration"], voice_path)
    raw_dur = get_duration(voice_path) + 0.5
    dur = max(3.0, min(22.0, raw_dur))

    video_path = WORK / f"scene_{index + 1}_video.mp4"
    rich_motion = enrich_motion_prompt(scene["motion_prompt"], scene)
    done = False

    try:
        raw = WORK / f"scene_{index + 1}_raw.mp4"
        generate_ai_video(image_path, rich_motion, raw)
        normalize_video(raw, video_path, dur)
        print(f"Scene {index + 1}: Real AI I2V animation OK")
        done = True
    except Exception as exc:
        print(f"Scene {index + 1}: All AI I2V spaces failed, trying alternative option:", str(exc)[:200])

    if not done:
        multi_pose_to_video(image_path, scene, index, seed, video_path, dur, bible=bible)

    if scene.get("is_speaking", True):
        talk_raw = WORK / f"scene_{index + 1}_talk_raw.mp4"
        talked = generate_lip_sync_video(video_path, voice_path, talk_raw)
        if talked:
            try:
                normalize_video(talked, video_path, dur)
                print(f"Scene {index + 1}: Lip-sync talking OK")
            except Exception as exc:
                print(f"Scene {index + 1}: Lip-sync normalize skipped:", str(exc)[:160])

    audio_path = WORK / f"scene_{index + 1}_audio.mp4"
    add_audio_to_clip(video_path, voice_path, audio_path, dur)
    final_path = WORK / f"scene_{index + 1}_final.mp4"
    add_caption(audio_path, scene["narration"], final_path, index)
    return str(final_path), str(image_path)


def create_final_video(data, bible=""):
    clips, first_image = [], None
    for index, scene in enumerate(data["scenes"]):
        print(f"Scene {index + 1}/{len(data['scenes'])}")
        clip, image = build_scene(scene, index, int(data["part_no"]), bible=bible)
        clips.append(clip)
        if first_image is None:
            first_image = image
    combined = WORK / "combined.mp4"
    concatenate_videos(clips, combined)

    with_cta = WORK / "combined_with_cta.mp4"
    add_ending_cta(combined, int(data["part_no"]), bool(data.get("is_final", False)), with_cta)

    with_music = WORK / "final_with_music.mp4"
    add_background_music(with_cta, with_music)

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
    video_path, first_image = create_final_video(data, bible=state.get("story_bible", ""))
    thumbnail_path = make_thumbnail(first_image, data.get("hook_text") or state["story_title"])
    video_id = upload_youtube(video_path, thumbnail_path, data, state)

    state.setdefault("uploaded_parts", []).append({
        "part_no": data["part_no"],
        "video_id": video_id,
        "url": f"https://youtu.be/{video_id}",
    })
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
