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
WORK = Path("work").resolve()
WORK.mkdir(parents=True, exist_ok=True)

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

LANGUAGE = os.environ.get("LANGUAGE", "Hindi")
VOICE = os.environ.get("VOICE", "hi-IN-SwaraNeural")

NICHE = os.environ.get(
    "NICHE",
    "viral Korean manhwa webtoon underdog aura-ranking drama with rivalry and mystical awakening",
)
STYLE = os.environ.get(
    "STYLE",
    "Korean manhwa webtoon anime art style, bold ink outlines, cel-shaded and dramatic shadows, "
    "glowing AURA rank badge floating above character heads, dynamic action lines and energy glow, "
    "expressive anime eyes, vertical 9:16",
)

REFERENCE_BLUEPRINT = os.environ.get(
    "REFERENCE_BLUEPRINT",
    "Full video flow & style blueprint inspired by 49169_2.mp4 (always create fresh characters, "
    "names, and plot beats rather than copying verbatim): "
    "1) Opening & humiliation: A low-aura protagonist (e.g. AURA 10 or AURA 12, white messy hair, "
    "blue eyes, dark jacket over white shirt) looks worried in a mirror before entering an academy/campus "
    "where students show higher AURA badges (200+, 300+, 750+) and a rival mocks his low aura. "
    "2) Classroom & rivalry escalation: The protagonist faces ridicule over his low aura score and "
    "encounters a high-aura character (e.g. AURA 900+) while a rival interrupts and embarrasses him. "
    "3) Nighttime twist & ancient awakening: Alone at night feeling defeated, he finds a glowing "
    "mystical chest or ancient glowing book; powerful high-aura spirits/entities (1000+, 1500+, 2000+) "
    "emerge with glowing energy beams, declaring his destiny is changing, ending on a dramatic cut. "
    "Always write clean Hindi narration using 'ऑरा' (never 'फीट' or 'एरा') and no emojis.",
)

HF_I2V_SPACES = [
    x.strip()
    for x in os.environ.get(
        "HF_I2V_SPACES",
        "Lightricks/ltx-video-distilled,"
        "THUDM/CogVideoX-5B-Space,"
        "multimodalart/stable-video-diffusion",
    ).split(",")
    if x.strip()
]
HF_TALK_SPACES = [
    x.strip()
    for x in os.environ.get(
        "HF_TALK_SPACES",
        "vinthony/SadTalker,"
        "KwaiVGI/LivePortrait",
    ).split(",")
    if x.strip()
]
HF_TOKEN = os.environ.get("HF_TOKEN") or None
HF_PER_SPACE_TIMEOUT = int(os.environ.get("HF_PER_SPACE_TIMEOUT", "180"))
STRICT_HF_ONLY = os.environ.get("STRICT_HF_ONLY", "false").lower() == "true"

STORY_STATE_FILE = Path("story_state.json")
STORY_ARCHIVE_FILE = Path("story_archive.json")
PRIVACY = os.environ.get("PRIVACY", "public")
MADE_FOR_KIDS = os.environ.get("MADE_FOR_KIDS", "false").lower() == "true"
MUSIC_FILE = os.environ.get("MUSIC_FILE", "music.mp3")

SCENES_PER_PART = 4
MIN_PARTS_PER_STORY = max(2, int(os.environ.get("MIN_PARTS_PER_STORY", "3")))
MAX_PARTS_PER_STORY = max(MIN_PARTS_PER_STORY, int(os.environ.get("MAX_PARTS_PER_STORY", "6")))
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "3"))
RETRY_WAIT_SECONDS = int(os.environ.get("RETRY_WAIT_SECONDS", "60"))


# ============================================================
# GENERAL FUNCTIONS & STRICT VERIFICATION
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
        "-of", "default=noprint_wrappers=1:nokey=1", str(Path(path).resolve()),
    ], timeout=30)
    val = float((r.stdout or "0").strip())
    if val <= 0:
        raise RuntimeError(f"Non-positive media duration for {path}")
    return val


def validate_media(path, min_bytes=3000):
    p = Path(path).resolve()
    if not p.exists() or p.stat().st_size < min_bytes:
        return False
    try:
        return get_duration(p) > 0.5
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


def sanitize_caption_text(text):
    txt = str(text or "")
    txt = re.sub(r"\b(फीट|एरा)\b", "ऑरा", txt)
    txt = re.sub(r"[^\u0900-\u097FA-Za-z0-9\s.,!?'\"-]", " ", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def validate_part(data, expected_part):
    if not isinstance(data, dict):
        raise RuntimeError("Gemini did not return a JSON object.")
    scenes = data.get("scenes")
    if not isinstance(scenes, list) or len(scenes) != SCENES_PER_PART:
        raise RuntimeError(f"Each story part must contain exactly {SCENES_PER_PART} scenes.")
    for i, sc in enumerate(scenes):
        if not isinstance(sc, dict):
            raise RuntimeError(f"Scene {i + 1} is invalid.")
        for key in ("narration", "image_prompt", "motion_prompt"):
            if not str(sc.get(key, "")).strip():
                raise RuntimeError(f"Scene {i + 1} is missing {key}.")
        sc["narration"] = sanitize_caption_text(sc["narration"]) or "कहानी आगे बढ़ती है।"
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
  {{"narration":"","is_speaking":true,"image_prompt":"","motion_prompt":""}},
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
Create Part 1 of a viral, gripping Korean manhwa/webtoon anime story series
following the full reference blueprint below for art style, floating AURA badges,
rivalry/humiliation drama, mystical discovery, and a cliffhanger cut around 50-58 seconds.

Full reference blueprint: {REFERENCE_BLUEPRINT}
Genre: {NICHE}
Narration language: {LANGUAGE}
Visual style: {STYLE}
{avoid_clause}

Invent fresh character names and dramatic scenes following the blueprint's arc.
The complete story MUST span {MIN_PARTS_PER_STORY} to {MAX_PARTS_PER_STORY} parts.
Part 1 MUST set is_final=false and end on a major cliffhanger cut leading into Part 2.
Each part has 4 scenes. Each scene narration MUST be 2 short, punchy sentences
(~22-28 words per scene, ~11-13s speech each) in {LANGUAGE}, with NO emojis,
always spelling aura as "ऑरा".

In story_bible, define the protagonist's exact look, outfit, and floating AURA badge
so every scene and part stays consistent.
image_prompt: English, vertical 9:16, manhwa/webtoon anime art with bold ink outlines,
floating glowing AURA rank badge above character heads, clear expression and action.
motion_prompt: English, describe realistic animated character movement (walking, running,
turning, reacting, talking, glowing aura energy waves, and dynamic camera movement).
title: viral catchy title under 55 characters (include Part 1). hook_text: at most 5 words in {LANGUAGE}.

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
            "Set is_final=true ONLY if the central story resolves satisfyingly here; otherwise set is_final=false with a cliffhanger cut."
            if can_end
            else "Continue the story directly from the previous part's cut and set is_final=false with a strong cliffhanger cut."
        )
    )
    prompt = f"""
Continue the EXACT SAME manhwa/webtoon anime story right after the previous part's cut.
Do not start a new story. Target total part duration around 50-58 seconds (~1 minute).

Full reference blueprint: {REFERENCE_BLUEPRINT}
Story title: {state['story_title']}
Character bible: {state['story_bible']}
Overall story arc: {state['story_arc']}
Previous recap: {state['last_recap']}
Current part number: {next_no}

Create ONLY Part {next_no} with 4 scenes continuing directly from the previous part.
Each scene narration MUST be 2 short, dramatic sentences (~22-28 words per scene)
in {LANGUAGE} with NO emojis, always spelling aura as "ऑरा".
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
# IMAGE GENERATION & VERIFICATION
# ============================================================

def validate_image(path):
    try:
        p = Path(path).resolve()
        if not p.exists() or p.stat().st_size < 1000:
            return False
        with Image.open(p) as img:
            img.verify()
        with Image.open(p) as img:
            if img.width < 100 or img.height < 100:
                return False
            g = img.convert("L").resize((64, 64))
            return ImageStat.Stat(g).stddev[0] > 12
    except Exception:
        return False


def gradient_image(output_path, seed):
    out = Path(output_path).resolve()
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    for y in range(H):
        c = int(30 + 90 * y / H)
        d.line([(0, y), (W, y)], fill=(c, 20 + (seed * 7) % 60, 120 - c // 2))
    img.save(out, quality=92)


def generate_image(prompt, output_path, seed, bible=""):
    out = Path(output_path).resolve()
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
            out.write_bytes(r.content)
            with Image.open(out) as img:
                img = img.convert("RGB")
                cw, ch = int(img.width * 0.94), int(img.height * 0.94)
                img = img.crop((0, 0, cw, ch)).resize((W, H), Image.Resampling.LANCZOS)
                img.save(out, quality=94)
            if validate_image(out):
                return str(out)
            print("Image was blank, retrying")
        except Exception as exc:
            print("Image try failed:", str(exc)[:150])
        time.sleep(8 + 5 * attempt)
    raise RuntimeError("Image generation failed")


def make_scene_image(prompt, index, seed, bible=""):
    path = (WORK / f"scene_{index + 1}.jpg").resolve()
    try:
        return generate_image(prompt, path, seed, bible=bible)
    except Exception:
        prev = (WORK / f"scene_{index}.jpg").resolve()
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
# REAL ANIMATION (HF SPACES + MULTI-POSE ACTION + LIP-SYNC)
# ============================================================

def enrich_motion_prompt(motion_prompt, scene):
    base = str(motion_prompt or "").strip()
    narration = str(scene.get("narration", "")).lower()
    action_hint = "expressive manhwa anime character walking, gesturing, and reacting with glowing AURA badge"
    if any(w in narration for w in ("run", "fast", "escape", "chase", "bhag", "daud", "દોડ", "ભાગ", "दौड़", "भाग")):
        action_hint = "manhwa character running and sprinting fast with energetic body motion, flowing hair and jacket, glowing aura"
    elif any(w in narration for w in ("walk", "step", "move", "chal", "ચાલ", "पगलां", "चल")):
        action_hint = "manhwa character walking forward with dramatic posture, swinging arms, and expressive face"

    talk_hint = ", mouth moving and speaking expressively in sync with dialogue" if scene.get("is_speaking", True) else ""
    cam_hint = ", smooth manhwa camera pan and zoom, continuous realistic animation"
    if action_hint.split(",")[0].lower() not in base.lower():
        return f"{base}, {action_hint}{talk_hint}{cam_hint}".strip(", ")
    return f"{base}{talk_hint}{cam_hint}".strip(", ")


def _prepare_gradio_file(local_path):
    src = Path(local_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source media missing: {src}")
    staged = (WORK / f"staged_{int(time.time() * 1000)}_{random.randint(100,999)}{src.suffix}").resolve()
    shutil.copyfile(src, staged)
    return staged


def _extract_media_from_result(result, output_path):
    out = Path(output_path).resolve()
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
                shutil.copyfile(cand, out)
            elif str(cand).startswith(("http://", "https://")):
                rr = requests.get(cand, timeout=180)
                rr.raise_for_status()
                out.write_bytes(rr.content)
            else:
                continue
            if validate_media(out):
                return str(out)
        except Exception:
            continue
    return None


def _connect_gradio(space_id):
    from gradio_client import Client

    for kwargs in (
        {"token": HF_TOKEN, "httpx_kwargs": {"timeout": 60.0}},
        {"hf_token": HF_TOKEN},
        {},
    ):
        try:
            return Client(space_id, **kwargs)
        except TypeError:
            continue
    return Client(space_id)


def _build_i2v_args(info, staged_image_path, prompt):
    params = info.get("parameters", [])
    if not params:
        return None
    names = [str(p.get("parameter_name", "")).lower() for p in params]
    if not any(k in n for n in names for k in ("image", "img", "frame", "input")):
        return None

    from gradio_client import handle_file

    args, used_img, used_prompt = [], False, False
    for p, name in zip(params, names):
        default = p.get("parameter_default")
        has_default = bool(p.get("parameter_has_default")) or (default is not None)
        if "negative" in name:
            args.append("blur, flicker, frozen pose, static image, distorted face, extra limbs, watermark, text")
        elif any(k in name for k in ("image", "img", "frame", "input")) and not used_img:
            args.append(handle_file(str(staged_image_path)))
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
    if used_img and (used_prompt or not any(k in n for n in names for k in ("prompt", "text", "motion", "caption"))):
        return args
    return None


def generate_ai_video(image_path, motion_prompt, output_path):
    """Tries across ALL configured HF I2V spaces cleanly with staged file paths."""
    if not HF_I2V_SPACES:
        raise RuntimeError("No HF I2V Spaces configured.")

    staged_img = _prepare_gradio_file(image_path)
    errors = []
    try:
        for space_id in HF_I2V_SPACES:
            start_t = time.time()
            try:
                print("Trying HF I2V Space for real animation:", space_id)
                client = _connect_gradio(space_id)
                api = client.view_api(return_format="dict", print_info=False)
                for endpoint, info in api.get("named_endpoints", {}).items():
                    if time.time() - start_t > HF_PER_SPACE_TIMEOUT:
                        errors.append(f"{space_id}: timeout")
                        break
                    args = _build_i2v_args(info, staged_img, motion_prompt)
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
    finally:
        staged_img.unlink(missing_ok=True)

    raise RuntimeError("HF I2V spaces unavailable: " + "; ".join(errors))


def _build_talk_args(info, staged_visual_path, staged_voice_path):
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
            args.append(handle_file(str(staged_voice_path)))
            used_aud = True
        elif any(k in name for k in ("image", "img", "face", "video", "source")) and not used_vis:
            args.append(handle_file(str(staged_visual_path)))
            used_vis = True
        elif "seed" in name:
            args.append(random.randint(1, 999999))
        elif has_default:
            args.append(default)
        else:
            return None
    return args if (used_vis and used_aud) else None


def generate_lip_sync_video(visual_source_path, voice_path, output_path):
    """Tries across configured HF Talking/Lip-Sync spaces until one succeeds."""
    if not HF_TALK_SPACES:
        return None

    staged_vis = _prepare_gradio_file(visual_source_path)
    staged_aud = _prepare_gradio_file(voice_path)
    try:
        for space_id in HF_TALK_SPACES:
            start_t = time.time()
            try:
                print("Trying HF Lip-Sync Space:", space_id)
                client = _connect_gradio(space_id)
                api = client.view_api(return_format="dict", print_info=False)
                for endpoint, info in api.get("named_endpoints", {}).items():
                    if time.time() - start_t > HF_PER_SPACE_TIMEOUT:
                        break
                    args = _build_talk_args(info, staged_vis, staged_aud)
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
    finally:
        staged_vis.unlink(missing_ok=True)
        staged_aud.unlink(missing_ok=True)
    return None


# ============================================================
# VOICE
# ============================================================

async def edge_voice(text, output_path):
    await edge_tts.Communicate(text=text, voice=VOICE, rate="+6%").save(str(Path(output_path).resolve()))


def generate_voice(text, output_path):
    out = Path(output_path).resolve()
    if not str(text).strip():
        raise RuntimeError("Narration is empty.")
    for attempt in range(3):
        try:
            asyncio.run(edge_voice(text, out))
            if out.exists() and out.stat().st_size > 1000:
                return str(out)
        except Exception as exc:
            print("Voice failed:", str(exc)[:150])
        time.sleep(3)
    raise RuntimeError("Edge TTS did not create a valid audio file.")


# ============================================================
# VIDEO PROCESSING & ACTION MOTION
# ============================================================

VF_FILL = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},setsar=1"


def dynamic_pose_clip(image_path, output_path, duration, index=0):
    out = Path(output_path).resolve()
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
        f"zoompan=z='min(zoom+0.0018,1.25)':x='{x_expr}':y='{y_expr}':"
        f"d={frames}:s={W}x{H}:fps={FPS},format=yuv420p"
    )
    run_cmd([
        "ffmpeg", "-y", "-i", str(Path(image_path).resolve()), "-vf", vf,
        "-t", f"{duration:.2f}", "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-pix_fmt", "yuv420p", str(out),
    ], timeout=180)
    if not validate_media(out):
        raise RuntimeError(f"Dynamic clip failed verification: {out}")
    return str(out)


def multi_pose_animation(base_image_path, scene, index, seed, output_path, duration, bible=""):
    """Generates multi-action manhwa pose frames (walking/running/reacting/aura surge) and animates them."""
    out = Path(output_path).resolve()
    pose_prompts = [
        f"{scene['image_prompt']}, character walking or running forward in dynamic action pose, flowing clothes and hair",
        f"{scene['image_prompt']}, dramatic close-up emotional expression and speaking reaction, glowing AURA badge",
        f"{scene['image_prompt']}, intense aura energy wave and dramatic camera angle, manhwa action lines",
    ]
    pose_imgs = [str(Path(base_image_path).resolve())]
    for idx, pprompt in enumerate(pose_prompts, start=2):
        p_path = (WORK / f"scene_{index + 1}_pose{idx}.jpg").resolve()
        try:
            pose_imgs.append(generate_image(pprompt, p_path, seed + idx * 31, bible=bible))
        except Exception:
            continue

    seg_dur = max(1.5, duration / max(1, len(pose_imgs)))
    seg_files = []
    mp_raw = (WORK / f"scene_{index + 1}_mp_raw.mp4").resolve()
    try:
        for s_idx, img_p in enumerate(pose_imgs):
            seg_out = (WORK / f"scene_{index + 1}_seg{s_idx}.mp4").resolve()
            dynamic_pose_clip(img_p, seg_out, seg_dur, index=index + s_idx)
            seg_files.append(seg_out)

        concatenate_videos(seg_files, mp_raw)
        run_cmd([
            "ffmpeg", "-y", "-stream_loop", "-1",
            "-i", str(mp_raw),
            "-t", f"{duration:.2f}", "-vf", VF_FILL, "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
            "-pix_fmt", "yuv420p", str(out),
        ], timeout=180)
        if not validate_media(out):
            raise RuntimeError(f"Multi-pose animated clip failed verification: {out}")
        return str(out)
    finally:
        for sf in seg_files:
            Path(sf).unlink(missing_ok=True)
        mp_raw.unlink(missing_ok=True)


def normalize_video(input_path, output_path, duration):
    inp = Path(input_path).resolve()
    out = Path(output_path).resolve()
    pp = Path(str(out) + ".pp.mp4")
    try:
        run_cmd([
            "ffmpeg", "-y", "-i", str(inp),
            "-filter_complex", "[0:v]split[a][b];[b]reverse[r];[a][r]concat=n=2:v=1:a=0[v]",
            "-map", "[v]", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
            str(pp),
        ], timeout=180)
        run_cmd([
            "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(pp),
            "-t", f"{duration:.2f}", "-vf", VF_FILL, "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
            "-pix_fmt", "yuv420p", str(out),
        ], timeout=180)
    finally:
        pp.unlink(missing_ok=True)
    if not validate_media(out):
        raise RuntimeError("Normalized AI clip is invalid.")
    return str(out)


def add_audio_to_clip(video_path, voice_path, output_path, duration):
    out = Path(output_path).resolve()
    run_cmd([
        "ffmpeg", "-y", "-i", str(Path(video_path).resolve()), "-i", str(Path(voice_path).resolve()),
        "-filter_complex", "[1:a]aresample=44100,apad[a]",
        "-map", "0:v:0", "-map", "[a]", "-t", f"{duration:.2f}",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", str(out),
    ], timeout=180)
    if not validate_media(out):
        raise RuntimeError("Audio/video clip is invalid.")
    return str(out)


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
    out = Path(output_path).resolve()
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = get_font(62)
    clean_text = sanitize_caption_text(text)
    lines = wrap_lines(draw, clean_text, font, W - 120)
    y = int(H * 0.74)
    for line in lines[:3]:
        w = draw.textbbox((0, 0), line, font=font)[2]
        draw.text(
            ((W - w) // 2, y), line, font=font, fill="white",
            stroke_width=6, stroke_fill="black",
        )
        y += 84
    img.save(out)
    return str(out)


def add_caption(video_path, text, output_path, index):
    out = Path(output_path).resolve()
    cap = (WORK / f"caption_{index}.png").resolve()
    make_caption_image(text, cap)
    run_cmd([
        "ffmpeg", "-y", "-i", str(Path(video_path).resolve()), "-i", str(cap),
        "-filter_complex", "[0:v][1:v]overlay=0:0",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
        "-c:a", "copy", "-pix_fmt", "yuv420p", str(out),
    ], timeout=180)
    if not validate_media(out):
        raise RuntimeError("Captioned clip is invalid.")
    return str(out)


def make_end_cta_image(part_no, is_final, output_path):
    out = Path(output_path).resolve()
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    box_top, box_bot = int(H * 0.55), int(H * 0.70)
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
        line1 = f"Cut -> Comment 'Part {next_part}' for Part {next_part}"
        line2 = "Next part coming soon"

    f1 = get_latin_font(50)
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

    img.save(out)
    return str(out)


def add_ending_cta(video_path, part_no, is_final, output_path):
    vp = Path(video_path).resolve()
    out = Path(output_path).resolve()
    total_dur = get_duration(vp)
    cta_dur = min(2.5, max(1.0, total_dur * 0.1))
    start_t = max(0.0, total_dur - cta_dur)
    cta_png = (WORK / "end_cta.png").resolve()
    make_end_cta_image(part_no, is_final, cta_png)

    run_cmd([
        "ffmpeg", "-y", "-i", str(vp), "-i", str(cta_png),
        "-filter_complex", f"[0:v][1:v]overlay=0:0:enable='gte(t,{start_t:.2f})'[v]",
        "-map", "[v]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-c:a", "copy", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(out),
    ], timeout=240)
    if not validate_media(out):
        raise RuntimeError("CTA video is invalid.")
    return str(out)


def concatenate_videos(video_paths, output_path):
    out = Path(output_path).resolve()
    lst = (WORK / "concat_list.txt").resolve()
    with open(lst, "w", encoding="utf-8") as f:
        for p in video_paths:
            f.write("file '" + str(Path(p).resolve()).replace("'", "'\\''") + "'\n")
    run_cmd([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out),
    ], timeout=240)
    if not validate_media(out):
        raise RuntimeError("Final concatenated video is invalid.")
    return str(out)


def add_background_music(video_path, output_path):
    vp = Path(video_path).resolve()
    out = Path(output_path).resolve()
    if not Path(MUSIC_FILE).exists():
        shutil.copyfile(vp, out)
        return str(out)
    run_cmd([
        "ffmpeg", "-y", "-i", str(vp), "-stream_loop", "-1", "-i", str(Path(MUSIC_FILE).resolve()),
        "-filter_complex",
        "[1:a]volume=0.10[m];[0:a][m]amix=inputs=2:duration=first:normalize=0[a]",
        "-map", "0:v:0", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-shortest",
        "-movflags", "+faststart", str(out),
    ], timeout=240)
    if not validate_media(out):
        raise RuntimeError("Music-mixed video is invalid.")
    return str(out)


# ============================================================
# ATTRACTIVE THUMBNAIL WITH PART BADGE
# ============================================================

def make_thumbnail(image_path, text, part_no=1):
    img = Image.open(Path(image_path).resolve()).convert("RGB")
    cw, ch = img.size
    crop_h = int(cw * 9 / 16)
    top = max(0, (ch - crop_h) // 2 - 80)
    bg = img.crop((0, top, cw, top + crop_h)).resize((1280, 720), Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(bg)

    badge_txt = f"PART {int(part_no)}"
    badge_font = get_latin_font(44)
    draw.rounded_rectangle(
        [(36, 30), (255, 102)],
        radius=18,
        fill=(220, 20, 40),
        outline=(255, 225, 0),
        width=4,
    )
    bw = draw.textbbox((0, 0), badge_txt, font=badge_font)[2]
    draw.text(
        (36 + (219 - bw) // 2, 39),
        badge_txt,
        font=badge_font,
        fill=(255, 255, 255),
        stroke_width=3,
        stroke_fill="black",
    )

    font = get_font(96)
    clean_text = sanitize_caption_text(text)
    lines = wrap_lines(draw, clean_text, font, 1160)
    y = 360 - 58 * len(lines[:2])
    for line in lines[:2]:
        w = draw.textbbox((0, 0), line, font=font)[2]
        draw.text(
            ((1280 - w) // 2, y), line, font=font, fill=(255, 225, 0),
            stroke_width=8, stroke_fill="black",
        )
        y += 120
    out = (WORK / "thumbnail.jpg").resolve()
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
        else f"\n\nCut right here! Comment 'Part {part_no + 1}' for Part {part_no + 1}!"
    )
    description = (
        str(data.get("description", ""))
        + f"\n\nStory: {state['story_title']}\nPart {part_no}"
        + cta_line
        + "\n\n#Shorts #manhwa #webtoon #aura #anime #story #Part" + str(part_no)
    )
    tags = data.get("tags", [])
    if not isinstance(tags, list):
        tags = []
    default_tags = ["manhwa", "webtoon", "aura", "anime story", "shorts", f"part {part_no}"]
    merged_tags = [str(t)[:100] for t in (tags + default_tags) if str(t).strip()][:15]
    body = {
        "snippet": {
            "title": title,
            "description": description[:4900],
            "tags": merged_tags,
            "categoryId": "24",
        },
        "status": {
            "privacyStatus": PRIVACY,
            "selfDeclaredMadeForKids": MADE_FOR_KIDS,
            "containsSyntheticMedia": True,
        },
    }
    media = MediaFileUpload(str(Path(video_path).resolve()), mimetype="video/mp4", resumable=True)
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
            media_body=MediaFileUpload(str(Path(thumbnail_path).resolve()), mimetype="image/jpeg"),
        ).execute()
    except Exception as exc:
        print("Thumbnail skipped:", exc)
    return video_id


# ============================================================
# BUILD SCENE & FINAL VIDEO
# ============================================================

def build_scene(scene, index, part_no, bible=""):
    seed = (part_no * 101 + index * 7 + int(time.time()) % 1000)
    image_path = make_scene_image(scene["image_prompt"], index, seed, bible=bible)
    if not validate_image(image_path):
        raise RuntimeError(f"Scene {index + 1} image failed verification.")

    voice_path = (WORK / f"scene_{index + 1}.mp3").resolve()
    generate_voice(scene["narration"], voice_path)
    if not validate_media(voice_path, min_bytes=1000):
        raise RuntimeError(f"Scene {index + 1} voice failed verification.")

    raw_dur = get_duration(voice_path) + 0.5
    dur = max(6.0, min(15.0, raw_dur))

    video_path = (WORK / f"scene_{index + 1}_video.mp4").resolve()
    rich_motion = enrich_motion_prompt(scene["motion_prompt"], scene)

    hf_ok = False
    try:
        raw = (WORK / f"scene_{index + 1}_raw.mp4").resolve()
        generate_ai_video(image_path, rich_motion, raw)
        normalize_video(raw, video_path, dur)
        print(f"Scene {index + 1}: HF AI video animation OK")
        hf_ok = True
    except Exception as exc:
        if STRICT_HF_ONLY:
            raise
        print(f"Scene {index + 1}: HF space unavailable ({str(exc)[:160]}), using multi-pose action animation")

    if not hf_ok:
        multi_pose_animation(image_path, scene, index, seed, video_path, dur, bible=bible)

    if scene.get("is_speaking", True):
        talk_raw = (WORK / f"scene_{index + 1}_talk_raw.mp4").resolve()
        talked = generate_lip_sync_video(video_path, voice_path, talk_raw)
        if talked:
            try:
                normalize_video(talked, video_path, dur)
                print(f"Scene {index + 1}: Lip-sync talking OK")
            except Exception as exc:
                print(f"Scene {index + 1}: Lip-sync normalize skipped:", str(exc)[:160])

    audio_path = (WORK / f"scene_{index + 1}_audio.mp4").resolve()
    add_audio_to_clip(video_path, voice_path, audio_path, dur)
    final_path = (WORK / f"scene_{index + 1}_final.mp4").resolve()
    add_caption(audio_path, scene["narration"], final_path, index)
    if not validate_media(final_path):
        raise RuntimeError(f"Scene {index + 1} final clip failed verification.")
    return str(final_path), str(image_path)


def create_final_video(data, bible=""):
    clips, first_image = [], None
    for index, scene in enumerate(data["scenes"]):
        print(f"Scene {index + 1}/{len(data['scenes'])}")
        clip, image = build_scene(scene, index, int(data["part_no"]), bible=bible)
        clips.append(clip)
        if first_image is None:
            first_image = image
    combined = (WORK / "combined.mp4").resolve()
    concatenate_videos(clips, combined)

    with_cta = (WORK / "combined_with_cta.mp4").resolve()
    add_ending_cta(combined, int(data["part_no"]), bool(data.get("is_final", False)), with_cta)

    with_music = (WORK / "final_with_music.mp4").resolve()
    add_background_music(with_cta, with_music)

    final_path = (WORK / f"story_part_{data['part_no']}.mp4").resolve()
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
    thumbnail_path = make_thumbnail(
        first_image,
        data.get("hook_text") or state["story_title"],
        part_no=int(data["part_no"]),
    )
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
