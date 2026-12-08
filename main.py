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
    "NICHE", "original funny, emotional, mysterious 3D cartoon adventure"
)
STYLE = os.environ.get(
    "STYLE",
    "high quality cinematic 3D cartoon animation, expressive characters, "
    "detailed environment, vibrant colors, realistic cinematic lighting",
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


def generate_first_part():
    prompt = f"""
Create Part 1 of an original animated short-film story series.

Genre: {NICHE}
Narration language: {LANGUAGE}
Visual style: {STYLE}

The complete story MUST span multiple parts ({MIN_PARTS_PER_STORY} to {MAX_PARTS_PER_STORY} parts).
Part 1 MUST NEVER finish the full story—always set is_final=false and end on a strong cliffhanger.
Each part has exactly 2 scenes. Each scene narration is ONE short sentence (max 12 words).

Create a consistent character bible (appearance, face, hair or fur, body shape,
clothing, colors, accessories) and keep every character identical in all parts.
Start with an immediate visual hook.
Each scene has clear physical movement (walking, running, jumping, reacting, or speaking).

image_prompt: English, vertical 9:16, detailed, describe the main character's exact look,
medium shot with the face clearly visible, clear body/limbs when walking or running,
no text/logos.
motion_prompt: English, explicitly describe character body movement (walking, running,
arm/leg motion, facial expression, mouth speaking) plus dynamic camera movement and
environment motion.
title: curiosity-driven, under 55 characters (include Part 1). hook_text: at most 5 words in {LANGUAGE}.

Return ONLY JSON:
{JSON_SHAPE.format(title='""', is_final_str="false")}
"""
    return validate_part(gemini_json(prompt), 1)


def generate_next_part(state):
    next_no = int(state["next_part"])
    must_end = next_no >= MAX_PARTS_PER_STORY
    can_end = next_no >= MIN_PARTS_PER_STORY
    ending_rule = (
        "This is the FINAL part of the story. Resolve the central plot completely and set is_final=true."
        if must_end
        else (
            "You may set is_final=true ONLY if the central story arc resolves satisfyingly here; otherwise set is_final=false and end on a cliffhanger."
            if can_end
            else "The story is still unfolding. Set is_final=false and end on a cliffhanger for the next part."
        )
    )
    prompt = f"""
Continue the SAME story. Do not start a new story.

Story title: {state['story_title']}
Character bible: {state['story_bible']}
Overall story arc: {state['story_arc']}
Previous recap: {state['last_recap']}
Current part number: {next_no} (planned story length: {MIN_PARTS_PER_STORY}-{MAX_PARTS_PER_STORY} parts)

Create ONLY Part {next_no} with exactly 2 scenes, continuing directly from the previous event.
Each scene narration is ONE short sentence (max 12 words), in {LANGUAGE}.
Keep character faces, clothing, colors and style identical.
Include clear physical action (walking, running, reacting, or speaking expressively).
{ending_rule}
image_prompt and motion_prompt are English. Visual style: {STYLE}
title: curiosity-driven, under 55 characters (include Part {next_no}).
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

    # Previous story finished completely on an earlier run -> archive it and start a brand new story
    if state.get("completed", False):
        print("Previous story completed. Archiving full story before starting a new story...")
        archive_completed_story(state)
        data = generate_first_part()
        state = create_story_state(data)
        save_story_state(state)
        return state, data

    # Current story is still in progress -> continue with pending or next part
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


def generate_image(prompt, output_path, seed):
    full_prompt = (
        f"{STYLE}. {prompt}. Single cinematic frame, vertical 9:16, "
        "consistent character design, detailed environment, "
        "no text, no logo, no watermark."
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
                img = img.convert("RGB").resize((W, H), Image.Resampling.LANCZOS)
                img.save(output_path, quality=94)
            if validate_image(output_path):
                return str(output_path)
            print("Image was blank, retrying")
        except Exception as exc:
            print("Image try failed:", str(exc)[:150])
        time.sleep(8 + 5 * attempt)
    raise RuntimeError("Image generation failed")


def make_scene_image(prompt, index, seed):
    path = WORK / f"scene_{index + 1}.jpg"
    try:
        return generate_image(prompt, path, seed)
    except Exception:
        prev = WORK / f"scene_{index}.jpg"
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
# HUGGING FACE REAL ANIMATION (TRY ALL UNTIL ONE SUCCEEDS)
# ============================================================

def enrich_motion_prompt(motion_prompt, scene):
    base = str(motion_prompt or "").strip()
    narration = str(scene.get("narration", "")).lower()
    action_hint = "expressive character walking, swinging arms and legs naturally, animated facial expression"
    if any(w in narration for w in ("run", "fast", "escape", "chase", "bhag", "daud", "દોડ", "ભાગ")):
        action_hint = "character running fast with energetic stride, dynamic limbs, wind in hair/clothes"
    elif any(w in narration for w in ("walk", "step", "move", "chal", "ચાલ", "પગલાં")):
        action_hint = "character walking forward steadily with natural body sway and expressive face"

    talk_hint = ", mouth moving and speaking expressively in sync with dialogue" if scene.get("is_speaking", True) else ""
    cam_hint = ", smooth cinematic tracking camera, fluid 3D animation, no static freeze"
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


def multi_pose_to_video(base_image_path, scene, index, seed, output_path, duration):
    """Alternative option when AI video spaces fail: multi-pose/action frames + smooth motion."""
    pose_prompts = [
        f"{scene['image_prompt']}, mid-stride walking/running action, expressive face, dynamic angle",
        f"{scene['image_prompt']}, expressive speaking/reacting pose, mouth open talking, lively motion",
    ]
    pose_imgs = [str(base_image_path)]
    for idx, pprompt in enumerate(pose_prompts, start=2):
        p_path = WORK / f"scene_{index + 1}_pose{idx}.jpg"
        try:
            pose_imgs.append(generate_image(pprompt, p_path, seed + idx * 29))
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
        draw.text(
            ((W - w) // 2, y), line, font=font, fill="white",
            stroke_width=6, stroke_fill="black",
        )
        y += 86
    img.save(output_path)
    return str(output_path)


def add_caption(video_path, text, output_path, index):
    cap = WORK / f"caption_{index}.png"
    make_caption_image(text, cap)
    run_cmd([
        "ffmpeg", "-y", "-i", str(video_path), "-i", str(cap),
        "-filter_complex", "[0:v][1:v]overlay=0:0",
        "-c:v", "libx264", "-
