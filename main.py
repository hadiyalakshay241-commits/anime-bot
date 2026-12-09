import os
import re
import io
import glob
import json
import time
import zlib
import base64
import random
import shutil
import asyncio
import subprocess
import urllib.parse
from functools import lru_cache
from pathlib import Path

import requests
import edge_tts
from PIL import Image, ImageDraw, ImageFont, ImageStat, features
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload


# ============================================================
# SETTINGS
# ============================================================

W, H, FPS = 1080, 1920, 30
WORK = Path("work").resolve()
WORK.mkdir(parents=True, exist_ok=True)


def env_bool(name, default):
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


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
    "clear empty space above the main character head, no text or letters in the image, dynamic action lines and energy glow, "
    "expressive anime eyes, vertical 9:16",
)

REFERENCE_BLUEPRINT = os.environ.get(
    "REFERENCE_BLUEPRINT",
    "Story beats (always invent fresh names, characters and plot, never copy any existing video): "
    "1) Opening and humiliation: a low-aura protagonist (AURA 8 to 15) looks worried before entering a place "
    "where others wear higher AURA badges (200+, 400+, 750+) and a rival mocks him. "
    "2) Rivalry escalation: ridicule over the low aura score, a very high-aura figure (900+) appears and a rival embarrasses him. "
    "3) Night twist and awakening: alone and defeated, he finds a glowing mystical object; powerful high-aura "
    "spirits (1000+, 1500+, 2000+) emerge with glowing energy and declare his destiny is changing, dramatic cut. "
    "Always write clean Hindi narration using 'ऑरा' (never 'फीट' or 'एरा') and no emojis.",
)

HAIR = ["silver", "jet black", "crimson red", "platinum blonde", "deep blue", "emerald green", "chestnut brown", "violet"]
EYES = ["golden", "ice blue", "dark brown", "amber", "emerald", "grey"]
OUTFIT = [
    "long black coat with gold trim",
    "grey hoodie under a school blazer",
    "white martial-arts robe with a red belt",
    "navy cadet uniform with a short cape",
    "leather jacket over a plain white shirt",
]
SETTING = [
    "elite aura academy campus",
    "mountain martial-arts sect",
    "floating-city hunter guild",
    "royal military institute",
    "underground fighting league",
]

# Kaggle LTX-Video settings
ENABLE_KAGGLE_LTX = env_bool("ENABLE_KAGGLE_LTX", True)
KAGGLE_USERNAME = os.environ.get("KAGGLE_USERNAME", "").strip()
KAGGLE_KEY = os.environ.get("KAGGLE_KEY", "").strip()
KAGGLE_KERNEL_SLUG = os.environ.get("KAGGLE_KERNEL_SLUG", "ltx-manhwa-i2v-worker").strip()
KAGGLE_VIDEO_W = int(os.environ.get("KAGGLE_VIDEO_W", "512"))
KAGGLE_VIDEO_H = int(os.environ.get("KAGGLE_VIDEO_H", "896"))
KAGGLE_NUM_FRAMES = int(os.environ.get("KAGGLE_NUM_FRAMES", "97"))  # divisible by 8 + 1 works well for LTX
KAGGLE_STEPS = int(os.environ.get("KAGGLE_STEPS", "25"))
KAGGLE_BUDGET_SEC = int(os.environ.get("KAGGLE_BUDGET_SEC", "600"))
KAGGLE_POLL_SEC = int(os.environ.get("KAGGLE_POLL_SEC", "15"))
KAGGLE_MAX_WAIT_SEC = int(os.environ.get("KAGGLE_MAX_WAIT_SEC", "900"))
KAGGLE_SCRIPT_FILE = os.environ.get("KAGGLE_SCRIPT_FILE", "").strip()

HF_I2V_SPACES = [
    x.strip()
    for x in os.environ.get(
        "HF_I2V_SPACES",
        "Lightricks/ltx-video-distilled,THUDM/CogVideoX-5B-Space,multimodalart/stable-video-diffusion",
    ).split(",")
    if x.strip()
]
HF_TALK_SPACES = [
    x.strip()
    for x in os.environ.get("HF_TALK_SPACES", "vinthony/SadTalker,KwaiVGI/LivePortrait").split(",")
    if x.strip()
]
HF_TOKEN = os.environ.get("HF_TOKEN") or None
HF_PER_SPACE_TIMEOUT = int(os.environ.get("HF_PER_SPACE_TIMEOUT", "150"))
HF_BUDGET_SECONDS = int(os.environ.get("HF_BUDGET_SECONDS", "480"))
HF_VIDEO_W = int(os.environ.get("HF_VIDEO_W", "512"))
HF_VIDEO_H = int(os.environ.get("HF_VIDEO_H", "896"))
STRICT_HF_ONLY = env_bool("STRICT_HF_ONLY", False)
ENABLE_LIPSYNC = env_bool("ENABLE_LIPSYNC", False)

POLLINATIONS_TOKEN = os.environ.get("POLLINATIONS_TOKEN") or None
IMAGE_MIN_INTERVAL = float(os.environ.get("IMAGE_MIN_INTERVAL", "4"))
ALLOW_FALLBACK_IMAGES = env_bool("ALLOW_FALLBACK_IMAGES", False)
EXTRA_POSES = max(0, min(3, int(os.environ.get("EXTRA_POSES", "2"))))

STORY_STATE_FILE = Path("story_state.json")
STORY_ARCHIVE_FILE = Path("story_archive.json")
PRIVACY = os.environ.get("PRIVACY", "public")
MADE_FOR_KIDS = env_bool("MADE_FOR_KIDS", False)
MUSIC_FILE = os.environ.get("MUSIC_FILE", "music.mp3")

SCENES_PER_PART = 4
MIN_SCENE_SECONDS = 5.0
MAX_SHORT_SECONDS = int(os.environ.get("MAX_SHORT_SECONDS", "175"))
MIN_PARTS_PER_STORY = max(2, int(os.environ.get("MIN_PARTS_PER_STORY", "3")))
MAX_PARTS_PER_STORY = max(MIN_PARTS_PER_STORY, int(os.environ.get("MAX_PARTS_PER_STORY", "6")))
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "3"))
RETRY_WAIT_SECONDS = int(os.environ.get("RETRY_WAIT_SECONDS", "60"))

# Run-wide trackers
HF_FAILS = {}
HF_SPENT = [0.0]
LAST_IMAGE_REQ = [0.0]
KAGGLE_CLIPS_CACHE = {}
KAGGLE_BATCH_DONE = [False]


# ============================================================
# KAGGLE LTX-VIDEO WORKER TEMPLATE
# ============================================================

KAGGLE_WORKER_TEMPLATE = """# Runs ON KAGGLE (free GPU), pushed automatically by main.py. Do not run locally.
import base64
import io
import json
import os
import subprocess
import sys
import time

PAYLOAD = json.loads(base64.b64decode("__PAYLOAD_B64__"))
OUT = "/kaggle/working"
CLIPS = OUT + "/clips"
os.makedirs(CLIPS, exist_ok=True)

results = {"run_id": PAYLOAD["run_id"], "scenes": {}}


def save():
    with open(OUT + "/results.json", "w") as f:
        json.dump(results, f)


save()

try:
    subprocess.check_call([
        sys.executable, "-m", "pip", "install", "-q", "-U",
        "diffusers", "accelerate", "bitsandbytes", "imageio-ffmpeg", "sentencepiece",
    ])
    import numpy as np
    import torch
    from PIL import Image
    from diffusers import BitsAndBytesConfig as DiffusersBnB
    from diffusers import LTXImageToVideoPipeline, LTXVideoTransformer3DModel
    from diffusers.utils import export_to_video
    from transformers import BitsAndBytesConfig, T5EncoderModel

    results["gpus"] = torch.cuda.device_count()
    W, H = PAYLOAD["width"], PAYLOAD["height"]
    FRAMES, STEPS = PAYLOAD["num_frames"], PAYLOAD["steps"]
    NEG = "worst quality, inconsistent motion, blurry, jittery, distorted, text, watermark, extra limbs"

    text_encoder = T5EncoderModel.from_pretrained(
        "Lightricks/LTX-Video", subfolder="text_encoder",
        quantization_config=BitsAndBytesConfig(load_in_8bit=True), torch_dtype=torch.float16,
    )
    transformer = LTXVideoTransformer3DModel.from_pretrained(
        "Lightricks/LTX-Video", subfolder="transformer",
        quantization_config=DiffusersBnB(load_in_8bit=True), torch_dtype=torch.float16,
    )
    pipe = LTXImageToVideoPipeline.from_pretrained(
        "Lightricks/LTX-Video", text_encoder=text_encoder, transformer=transformer,
        torch_dtype=torch.float16, device_map="balanced",
    )
    try:
        pipe.vae.enable_tiling()
    except Exception:
        pass
except Exception as exc:
    results["fatal"] = repr(exc)[:500]
    save()
    raise SystemExit(0)

t0 = time.time()
for sc in PAYLOAD["scenes"]:
    sid = str(sc["id"])
    if time.time() - t0 > PAYLOAD["budget_sec"]:
        results["scenes"][sid] = {"ok": False, "err": "time budget reached"}
        save()
        continue
    started = time.time()
    try:
        image = Image.open(io.BytesIO(base64.b64decode(sc["image_b64"]))).convert("RGB").resize((W, H))
        frames = pipe(
            image=image, prompt=sc["prompt"], negative_prompt=NEG,
            width=W, height=H, num_frames=FRAMES, num_inference_steps=STEPS,
            guidance_scale=3.0, generator=torch.Generator("cpu").manual_seed(sc["seed"]),
        ).frames[0]
        mid = np.asarray(frames[len(frames) // 2]).astype("float32")
        if not np.isfinite(mid).all() or mid.std() < 4:
            raise RuntimeError("blank or NaN frames")
        export_to_video(frames, f"{CLIPS}/scene_{int(sc['id']):02d}.mp4", fps=24)
        results["scenes"][sid] = {"ok": True, "sec": round(time.time() - started)}
    except Exception as exc:
        results["scenes"][sid] = {"ok": False, "err": repr(exc)[:300]}
        torch.cuda.empty_cache()
    save()
    print("scene", sid, results["scenes"][sid], flush=True)

print("done", json.dumps(results)[:2000])
"""


# ============================================================
# GENERAL FUNCTIONS
# ============================================================

def run_cmd(args, timeout=300, env=None):
    try:
        return subprocess.run(
            args,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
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
    if LANGUAGE.lower() in ("hindi", "gujarati") and not features.check("raqm"):
        print("WARNING: Pillow has no RAQM support. Install libraqm0 libfribidi0 libharfbuzz0b, "
              "otherwise Hindi/Gujarati captions will render with broken letters.")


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
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(3):
            try:
                r = requests.post(url, json=body, headers={"x-goog-api-key": GEMINI_KEY}, timeout=120)
                if r.status_code == 404:
                    last_error = f"model {model} not found"
                    print("Gemini model not found:", model)
                    break
                if r.status_code in (429, 500, 502, 503, 504):
                    last_error = f"HTTP {r.status_code}"
                    wait = 20 * (attempt + 1)
                    print(f"Gemini {model} busy ({r.status_code}), waiting {wait}s")
                    time.sleep(wait)
                    continue
                r.raise_for_status()
                parts = r.json()["candidates"][0]["content"]["parts"]
                raw = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                raw = re.sub(r"^```(?:json)?\s*", "", raw.strip())
                raw = re.sub(r"\s*```$", "", raw)
                print("Gemini model used:", model)
                data = json.loads(raw)
                if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
                    data = data[0]
                return data
            except Exception as exc:
                last_error = exc
                print(f"Gemini attempt {attempt + 1} failed: {str(exc)[:250]}")
                time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Gemini request failed: {last_error}")


_SCRIPTS = "\u0900-\u097F\u0A80-\u0AFF\u200c\u200d"


def sanitize_caption_text(text):
    txt = str(text or "")
    txt = re.sub("(?<![" + _SCRIPTS + "])(?:फीट|एरा)(?![" + _SCRIPTS + "])", "ऑरा", txt)
    txt = re.sub("[^" + _SCRIPTS + r"A-Za-z0-9\s.,!?'\"\-।+]", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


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
        sc["badge"] = re.sub(r"[^A-Za-z0-9+ ]", "", str(sc.get("badge", ""))).strip().upper()[:14]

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


def generate_validated(prompt, part_no, tries=3):
    last = None
    for attempt in range(tries):
        try:
            return validate_part(gemini_json(prompt), part_no)
        except Exception as exc:
            last = exc
            print(f"Story part invalid (try {attempt + 1}/{tries}): {str(exc)[:200]}")
            time.sleep(5)
    raise RuntimeError(f"Could not get a valid story part: {last}")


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
  {{"narration":"","badge":"AURA 10","is_speaking":true,"image_prompt":"","motion_prompt":""}},
  {{"narration":"","badge":"AURA 10","is_speaking":true,"image_prompt":"","motion_prompt":""}},
  {{"narration":"","badge":"AURA 10","is_speaking":true,"image_prompt":"","motion_prompt":""}},
  {{"narration":"","badge":"AURA 10","is_speaking":true,"image_prompt":"","motion_prompt":""}}
 ]
}}"""


def pick_look():
    fixed = os.environ.get("FIXED_LOOK", "").strip()
    if fixed:
        return fixed
    rnd = random.SystemRandom()
    return (
        f"Protagonist: {rnd.choice(HAIR)} hair, {rnd.choice(EYES)} eyes, {rnd.choice(OUTFIT)}. "
        f"Main setting: {rnd.choice(SETTING)}."
    )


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
        if past_titles else ""
    )
    look = pick_look()
    print("Look for this story:", look)
    prompt = f"""
Create Part 1 of a viral, gripping Korean manhwa/webtoon anime story series
with floating AURA badges, rivalry/humiliation drama, a mystical discovery,
and a cliffhanger cut around 50-58 seconds.

Blueprint (structure only): {REFERENCE_BLUEPRINT}
MANDATORY protagonist look and setting, use exactly and repeat in story_bible: {look}
Genre: {NICHE}
Narration language: {LANGUAGE}
Visual style: {STYLE}
{avoid_clause}

Invent fresh character names and dramatic scenes.
The complete story MUST span {MIN_PARTS_PER_STORY} to {MAX_PARTS_PER_STORY} parts.
Part 1 MUST set is_final=false and end on a major cliffhanger cut leading into Part 2.
Each part has 4 scenes. Each scene narration MUST be 2 short, punchy sentences
(~22-28 words per scene, ~11-13s speech each) in {LANGUAGE}, with NO emojis,
always spelling aura as "ऑरा".

In story_bible, define the protagonist's exact look, outfit, and floating AURA badge
so every scene and part stays consistent.
image_prompt: English, vertical 9:16, manhwa/webtoon anime art with bold ink outlines, the main
character centered with the head in the upper-middle of the frame and empty space above it,
clear expression and action. Never ask for any text, letters or badges inside the image.
badge: the main character's current rank text shown in a badge above his head, like "AURA 10",
"AURA 12", "AURA 700+" (changes as the story progresses; empty string if he is not visible).
motion_prompt: English, describe animated character movement (walking, running,
turning, reacting, glowing aura energy waves, and dynamic camera movement).
title: viral catchy title under 55 characters (include Part 1). hook_text: at most 5 words in {LANGUAGE}.

Return ONLY JSON:
{JSON_SHAPE.format(title='""', is_final_str="false")}
"""
    return generate_validated(prompt, 1)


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
Do not start a new story and do not replay earlier plot beats.
Target total part duration around 50-58 seconds.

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
image_prompt and motion_prompt are English (character centered, head upper-middle, empty space above, no text in image). badge: main character's current rank text like "AURA 700+" (empty if not visible). Visual style: {STYLE}
title: catchy title under 55 characters (include Part {next_no}).
hook_text: at most 5 words in {LANGUAGE}.

Return ONLY JSON:
{JSON_SHAPE.format(title=json.dumps(state['story_title'], ensure_ascii=False), is_final_str="true" if must_end else "false")}
"""
    return generate_validated(prompt, next_no)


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
        print("Previous story completed. Archiving it before starting a new story...")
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


def _throttle_images():
    wait = IMAGE_MIN_INTERVAL - (time.time() - LAST_IMAGE_REQ[0])
    if wait > 0:
        time.sleep(wait)
    LAST_IMAGE_REQ[0] = time.time()


def add_badge(path, text):
    text = str(text or "").strip()
    if not text:
        return
    with Image.open(path) as im:
        base = im.convert("RGBA")
    font = get_latin_font(68)
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    tw = d.textbbox((0, 0), text, font=font)[2]
    bw, bh = tw + 90, 120
    x, y = (W - bw) // 2, int(H * 0.17)
    d.rounded_rectangle([(x - 10, y - 10), (x + bw + 10, y + bh + 10)], radius=34, fill=(255, 200, 40, 70))
    d.rounded_rectangle([(x, y), (x + bw, y + bh)], radius=26, fill=(18, 14, 6, 235),
                        outline=(212, 175, 55, 255), width=7)
    d.text((W // 2, y + bh // 2), text, font=font, fill=(255, 215, 90, 255), anchor="mm")
    Image.alpha_composite(base, layer).convert("RGB").save(path, quality=94)


def generate_image(prompt, output_path, seed, bible="", badge=""):
    out = Path(output_path).resolve()
    bible_txt = f" Character guide: {str(bible).strip()}." if str(bible or "").strip() else ""
    full_prompt = (
        f"{STYLE}.{bible_txt} {prompt}. Single manhwa webtoon anime frame, vertical 9:16, "
        "consistent character design, main character centered with the head in the upper-middle and empty space above it, "
        "no text, no letters, no watermark."
    )
    headers = {"Authorization": f"Bearer {POLLINATIONS_TOKEN}"} if POLLINATIONS_TOKEN else {}
    for attempt in range(5):
        model = "flux" if attempt % 2 == 0 else "turbo"
        url = (
            "https://image.pollinations.ai/prompt/"
            + urllib.parse.quote(full_prompt)
            + f"?width=768&height=1365&model={model}&nologo=true&seed={seed + attempt * 17}"
        )
        try:
            print(f"Generating image attempt {attempt + 1}")
            _throttle_images()
            r = requests.get(url, timeout=120, headers=headers)
            if r.status_code == 429:
                wait = 20 + 10 * attempt
                print(f"Image API rate limit, waiting {wait}s")
                time.sleep(wait)
                continue
            r.raise_for_status()
            out.write_bytes(r.content)
            with Image.open(out) as img:
                img = img.convert("RGB")
                cw, ch = int(img.width * 0.94), int(img.height * 0.94)
                img = img.crop((0, 0, cw, ch)).resize((W, H), Image.Resampling.LANCZOS)
                img.save(out, quality=94)
            if validate_image(out):
                add_badge(out, badge)
                return str(out)
            print("Image was blank, retrying")
        except Exception as exc:
            print("Image try failed:", str(exc)[:150])
        time.sleep(8 + 5 * attempt)
    raise RuntimeError("Image generation failed")


def make_scene_image(prompt, index, seed, bible="", badge=""):
    path = (WORK / f"scene_{index + 1}.jpg").resolve()
    if validate_image(path):
        return str(path)
    try:
        return generate_image(prompt, path, seed, bible=bible, badge=badge)
    except Exception:
        prev = (WORK / f"scene_{index}.jpg").resolve()
        if index > 0 and prev.exists():
            print("Reusing previous scene image with a different crop")
            with Image.open(prev) as im:
                im = im.convert("RGB")
                z = 1.25
                cw, ch = int(W / z), int(H / z)
                x0, y0 = (seed * 53) % max(1, W - cw), (seed * 31) % max(1, H - ch)
                im.crop((x0, y0, x0 + cw, y0 + ch)).resize((W, H)).save(path, quality=92)
            return str(path)
        if not ALLOW_FALLBACK_IMAGES:
            raise RuntimeError("Scene 1 image failed. Not uploading a gradient placeholder video.")
        gradient_image(path, seed)
        return str(path)


# ============================================================
# MOTION PROMPTS + KAGGLE LTX-VIDEO + HF SPACES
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


def _kaggle_env_and_username():
    env = dict(os.environ)
    kaggle_json = Path.home() / ".kaggle" / "kaggle.json"
    username = KAGGLE_USERNAME
    key = KAGGLE_KEY

    if kaggle_json.exists() and (not username or not key):
        try:
            kj = json.loads(kaggle_json.read_text(encoding="utf-8"))
            username = username or str(kj.get("username", "")).strip()
            key = key or str(kj.get("key", "")).strip()
        except Exception:
            pass

    if username and key:
        env["KAGGLE_USERNAME"] = username
        env["KAGGLE_KEY"] = key
        kaggle_json.parent.mkdir(parents=True, exist_ok=True)
        if not kaggle_json.exists():
            kaggle_json.write_text(json.dumps({"username": username, "key": key}), encoding="utf-8")
            os.chmod(kaggle_json, 0o600)
    return env, username


def _encode_scene_b64(image_path):
    with Image.open(image_path) as im:
        rgb = im.convert("RGB").resize((KAGGLE_VIDEO_W, KAGGLE_VIDEO_H), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=90)
        return base64.b64encode(buf.getvalue()).decode("ascii")


def _load_kaggle_template():
    if KAGGLE_SCRIPT_FILE and Path(KAGGLE_SCRIPT_FILE).exists():
        return Path(KAGGLE_SCRIPT_FILE).read_text(encoding="utf-8")
    return KAGGLE_WORKER_TEMPLATE


def _run_kaggle_ltx_batch(scene_specs, story_seed):
    """Pushes all scenes in a single Kaggle GPU kernel run and downloads generated scene_XX.mp4 clips."""
    if not ENABLE_KAGGLE_LTX or not scene_specs:
        return {}
    if shutil.which("kaggle") is None:
        print("Kaggle CLI not installed; skipping Kaggle LTX-Video.")
        return {}

    env, username = _kaggle_env_and_username()
    if not username or not env.get("KAGGLE_KEY"):
        print("KAGGLE_USERNAME / KAGGLE_KEY not configured; skipping Kaggle LTX-Video.")
        return {}

    run_id = f"manhwa_{int(time.time())}_{story_seed}"
    slug = re.sub(r"[^a-z0-9-]+", "-", KAGGLE_KERNEL_SLUG.lower()).strip("-") or "ltx-manhwa-i2v-worker"
    kernel_ref = f"{username}/{slug}"
    k_dir = (WORK / "kaggle_job").resolve()
    out_dir = (WORK / "kaggle_out").resolve()
    k_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    payload_scenes = []
    for item in scene_specs:
        idx = int(item["index"])
        payload_scenes.append({
            "id": idx + 1,
            "image_b64": _encode_scene_b64(item["image_path"]),
            "prompt": item["motion_prompt"],
            "seed": int(item["seed"]),
        })

    payload = {
        "run_id": run_id,
        "width": KAGGLE_VIDEO_W,
        "height": KAGGLE_VIDEO_H,
        "num_frames": KAGGLE_NUM_FRAMES,
        "steps": KAGGLE_STEPS,
        "budget_sec": KAGGLE_BUDGET_SEC,
        "scenes": payload_scenes,
    }
    payload_b64 = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    template_code = _load_kaggle_template()
    if "__PAYLOAD_B64__" not in template_code:
        print("Kaggle worker template missing __PAYLOAD_B64__ placeholder.")
        return {}

    script_py = k_dir / "worker.py"
    script_py.write_text(template_code.replace("__PAYLOAD_B64__", payload_b64), encoding="utf-8")

    meta = {
        "id": kernel_ref,
        "title": f"LTX Manhwa I2V {run_id}",
        "code_file": "worker.py",
        "language": "python",
        "kernel_type": "script",
        "is_private": True,
        "enable_gpu": True,
        "enable_internet": True,
        "dataset_sources": [],
        "competition_sources": [],
        "kernel_sources": [],
    }
    (k_dir / "kernel-metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    try:
        print(f"Pushing Kaggle GPU kernel: {kernel_ref}")
        push_res = run_cmd(["kaggle", "kernels", "push", "-p", str(k_dir)], timeout=120, env=env)
        print("Kaggle push:", (push_res.stdout or "").strip()[:200])
    except Exception as exc:
        print("Kaggle kernel push failed:", str(exc)[:240])
        return {}

    deadline = time.time() + KAGGLE_MAX_WAIT_SEC
    status_text = ""
    while time.time() < deadline:
        time.sleep(KAGGLE_POLL_SEC)
        try:
            st = run_cmd(["kaggle", "kernels", "status", kernel_ref], timeout=60, env=env)
            status_text = (st.stdout or "").strip()
            print("Kaggle status:", status_text[:180])
            low = status_text.lower()
            if any(k in low for k in ("complete", "error", "cancel", "failed")):
                break
        except Exception as exc:
            print("Kaggle status check warning:", str(exc)[:140])

    try:
        run_cmd(["kaggle", "kernels", "output", kernel_ref, "-p", str(out_dir)], timeout=120, env=env)
    except Exception as exc:
        print("Kaggle output download failed:", str(exc)[:240])
        return {}

    results_json = out_dir / "results.json"
    if results_json.exists():
        try:
            res_data = json.loads(results_json.read_text(encoding="utf-8"))
            if res_data.get("fatal"):
                print("Kaggle worker fatal error:", res_data["fatal"])
        except Exception:
            pass

    recovered = {}
    for item in scene_specs:
        idx = int(item["index"])
        scene_num = idx + 1
        for cand in (
            out_dir / "clips" / f"scene_{scene_num:02d}.mp4",
            out_dir / f"scene_{scene_num:02d}.mp4",
            out_dir / "clips" / f"scene_{scene_num}.mp4",
        ):
            if validate_media(cand):
                recovered[idx] = str(cand.resolve())
                break
    print(f"Kaggle LTX-Video clips ready: {len(recovered)}/{len(scene_specs)}")
    return recovered


def generate_kaggle_scene_video(index, image_path, motion_prompt, seed, story_seed, all_scenes=None, bible=""):
    if index in KAGGLE_CLIPS_CACHE:
        return KAGGLE_CLIPS_CACHE[index]
    if KAGGLE_BATCH_DONE[0]:
        return None

    KAGGLE_BATCH_DONE[0] = True
    specs = all_scenes if all_scenes else [{
        "index": index,
        "image_path": image_path,
        "motion_prompt": motion_prompt,
        "seed": seed,
    }]
    found = _run_kaggle_ltx_batch(specs, story_seed)
    KAGGLE_CLIPS_CACHE.update(found)
    return KAGGLE_CLIPS_CACHE.get(index)


def _prepare_gradio_file(local_path):
    src = Path(local_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source media missing: {src}")
    staged = (WORK / f"staged_{int(time.time() * 1000)}_{random.randint(100, 999)}{src.suffix}").resolve()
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
        numeric_default = isinstance(default, (int, float)) and not isinstance(default, bool)
        if "negative" in name:
            args.append("blur, flicker, frozen pose, static image, distorted face, extra limbs, watermark, text")
        elif "height" in name and numeric_default:
            args.append(HF_VIDEO_H)
        elif "width" in name and numeric_default:
            args.append(HF_VIDEO_W)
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


def _run_hf(label, spaces, builder, builder_args, output_path):
    started = time.time()
    errors = []

    def over_budget():
        return HF_SPENT[0] + (time.time() - started) > HF_BUDGET_SECONDS

    try:
        for space_id in spaces:
            key = (label, space_id)
            if HF_FAILS.get(key, 0) >= 2:
                errors.append(f"{space_id}: skipped (failed earlier)")
                continue
            if over_budget():
                errors.append("HF time budget used up")
                break
            t0 = time.time()
            try:
                print(f"Trying HF {label} Space:", space_id)
                client = _connect_gradio(space_id)
                api = client.view_api(return_format="dict", print_info=False)
                for endpoint, info in api.get("named_endpoints", {}).items():
                    if time.time() - t0 > HF_PER_SPACE_TIMEOUT or over_budget():
                        break
                    args = builder(info, *builder_args)
                    if args is None:
                        continue
                    print(f"Submitting {label} -> {space_id} [{endpoint}]")
                    job = client.submit(*args, api_name=endpoint)
                    try:
                        result = job.result(timeout=HF_PER_SPACE_TIMEOUT)
                    except Exception:
                        try:
                            job.cancel()
                        except Exception:
                            pass
                        raise
                    got = _extract_media_from_result(result, output_path)
                    if got:
                        HF_FAILS[key] = 0
                        print(f"Success on {label} Space: {space_id}")
                        return got
                errors.append(f"{space_id}: no valid video")
            except Exception as exc:
                errors.append(f"{space_id}: {str(exc)[:140]}")
                print(f"{label} Space failed ({space_id}):", str(exc)[:200])
            HF_FAILS[key] = HF_FAILS.get(key, 0) + 1
    finally:
        HF_SPENT[0] += time.time() - started
    raise RuntimeError(f"HF {label} unavailable: " + "; ".join(errors))


def generate_ai_video(image_path, motion_prompt, output_path):
    if not HF_I2V_SPACES:
        raise RuntimeError("No HF I2V Spaces configured.")
    staged = _prepare_gradio_file(image_path)
    try:
        return _run_hf("I2V", HF_I2V_SPACES, _build_i2v_args, (staged, motion_prompt), output_path)
    finally:
        staged.unlink(missing_ok=True)


def generate_lip_sync_video(visual_source_path, voice_path, output_path):
    if not ENABLE_LIPSYNC or not HF_TALK_SPACES:
        return None
    staged_vis = _prepare_gradio_file(visual_source_path)
    staged_aud = _prepare_gradio_file(voice_path)
    try:
        return _run_hf("LipSync", HF_TALK_SPACES, _build_talk_args, (staged_vis, staged_aud), output_path)
    except Exception as exc:
        print("Lip-sync skipped:", str(exc)[:200])
        return None
    finally:
        staged_vis.unlink(missing_ok=True)
        staged_aud.unlink(missing_ok=True)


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
# VIDEO PROCESSING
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
        f"scale=1620:2880:flags=lanczos,"
        f"zoompan=z='min(zoom+0.0018,1.25)':x='{x_expr}':y='{y_expr}':"
        f"d={frames}:s={W}x{H}:fps={FPS},format=yuv420p"
    )
    run_cmd([
        "ffmpeg", "-y", "-i", str(Path(image_path).resolve()), "-vf", vf,
        "-t", f"{duration:.2f}", "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-pix_fmt", "yuv420p", str(out),
    ], timeout=240)
    if not validate_media(out):
        raise RuntimeError(f"Dynamic clip failed verification: {out}")
    return str(out)


def multi_pose_animation(base_image_path, scene, index, seed, output_path, duration, bible=""):
    out = Path(output_path).resolve()
    pose_prompts = [
        f"{scene['image_prompt']}, character walking or running forward in dynamic action pose, flowing clothes and hair",
        f"{scene['image_prompt']}, dramatic close-up emotional expression",
        f"{scene['image_prompt']}, intense aura energy wave and dramatic camera angle, manhwa action lines",
    ][:EXTRA_POSES]
    pose_imgs = [str(Path(base_image_path).resolve())]
    for idx, pprompt in enumerate(pose_prompts, start=2):
        p_path = (WORK / f"scene_{index + 1}_pose{idx}.jpg").resolve()
        try:
            pose_imgs.append(generate_image(pprompt, p_path, seed, bible=bible, badge=scene.get("badge", "")))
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
            "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(mp_raw),
            "-t", f"{duration:.2f}", "-vf", VF_FILL, "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
            "-pix_fmt", "yuv420p", str(out),
        ], timeout=240)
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
            "-filter_complex", f"[0:v]fps={FPS},split[a][b];[b]reverse[r];[a][r]concat=n=2:v=1:a=0[v]",
            "-map", "[v]", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
            "-pix_fmt", "yuv420p", str(pp),
        ], timeout=240)
        run_cmd([
            "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(pp),
            "-t", f"{duration:.2f}", "-vf", VF_FILL, "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
            "-pix_fmt", "yuv420p", str(out),
        ], timeout=240)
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


# ============================================================
# FONTS & CAPTIONS
# ============================================================

@lru_cache(maxsize=None)
def get_font(size):
    name = {"hindi": "NotoSansDevanagari", "gujarati": "NotoSansGujarati"}.get(LANGUAGE.lower(), "NotoSans")
    engine = ImageFont.Layout.RAQM if features.check("raqm") else ImageFont.Layout.BASIC
    for pat in (f"/usr/share/fonts/**/{name}*Bold*.ttf", "/usr/share/fonts/**/DejaVuSans-Bold.ttf"):
        found = sorted(glob.glob(pat, recursive=True), key=len)
        if found:
            return ImageFont.truetype(found[0], size, layout_engine=engine)
    return ImageFont.load_default()


@lru_cache(maxsize=None)
def get_latin_font(size):
    for pat in ("/usr/share/fonts/**/NotoSans-Bold.ttf", "/usr/share/fonts/**/NotoSans*Bold*.ttf",
                "/usr/share/fonts/**/DejaVuSans-Bold.ttf"):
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
    clean_text = sanitize_caption_text(text)
    for size in (62, 54, 46, 40):
        font = get_font(size)
        lines = wrap_lines(draw, clean_text, font, W - 120)
        if len(lines) <= 3:
            break
    step = int(size * 1.35)
    y = int(H * 0.74)
    for line in lines:
        w = draw.textbbox((0, 0), line, font=font)[2]
        draw.text(((W - w) // 2, y), line, font=font, fill="white", stroke_width=6, stroke_fill="black")
        y += step
    img.save(out)
    return str(out)


def split_caption_chunks(text, max_words=5):
    words = sanitize_caption_text(text).split()
    chunks = [" ".join(words[i:i + max_words]) for i in range(0, len(words), max_words)]
    return chunks or [""]


def add_caption(video_path, text, output_path, index, speech_dur):
    out = Path(output_path).resolve()
    chunks = split_caption_chunks(text)
    weights = [max(1, len(c)) for c in chunks]
    total_w = sum(weights)

    inputs, segs, t = ["-i", str(Path(video_path).resolve())], [], 0.0
    for k, (c, w) in enumerate(zip(chunks, weights)):
        d = speech_dur * w / total_w
        png = (WORK / f"caption_{index}_{k}.png").resolve()
        make_caption_image(c, png)
        inputs += ["-i", str(png)]
        segs.append((t, t + d))
        t += d

    filt, prev = [], "0:v"
    for k, (a, b) in enumerate(segs, start=1):
        end = 9999.0 if k == len(segs) else b
        label = "vout" if k == len(segs) else f"v{k}"
        filt.append(f"[{prev}][{k}:v]overlay=0:0:enable='between(t,{a:.2f},{end:.2f})'[{label}]")
        prev = label

    run_cmd([
        "ffmpeg", "-y", *inputs, "-filter_complex", ";".join(filt),
        "-map", "[vout]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
        "-c:a", "copy", "-pix_fmt", "yuv420p", str(out),
    ], timeout=240)
    if not validate_media(out):
        raise RuntimeError("Captioned clip is invalid.")
    return str(out)


def make_end_cta_image(part_no, is_final, output_path):
    out = Path(output_path).resolve()
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    box_top, box_bot = int(H * 0.55), int(H * 0.70)
    draw.rounded_rectangle([(60, box_top), (W - 60, box_bot)], radius=36,
                           fill=(15, 15, 25, 225), outline=(255, 215, 0, 255), width=5)

    if is_final:
        line1, line2 = "Story Complete!", "Comment your thoughts below"
    else:
        next_part = int(part_no) + 1
        line1 = f"Cut -> Comment 'Part {next_part}' for Part {next_part}"
        line2 = "Next part coming soon"

    f1, f2 = get_latin_font(50), get_latin_font(44)
    y = box_top + 28
    for ln in wrap_lines(draw, line1, f1, W - 160)[:2]:
        tw = draw.textbbox((0, 0), ln, font=f1)[2]
        draw.text(((W - tw) // 2, y), ln, font=f1, fill=(255, 225, 0), stroke_width=4, stroke_fill="black")
        y += 62
    for ln in wrap_lines(draw, line2, f2, W - 160)[:2]:
        tw = draw.textbbox((0, 0), ln, font=f2)[2]
        draw.text(((W - tw) // 2, y), ln, font=f2, fill="white", stroke_width=3, stroke_fill="black")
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
        "-c:a", "copy", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out),
    ], timeout=240)
    if not validate_media(out):
        raise RuntimeError("CTA video is invalid.")
    return str(out)


def concatenate_videos(video_paths, output_path):
    out = Path(output_path).resolve()
    lst = (WORK / f"concat_{out.stem}.txt").resolve()
    with open(lst, "w", encoding="utf-8") as f:
        for p in video_paths:
            f.write("file '" + str(Path(p).resolve()).replace("'", "'\\''") + "'\n")
    run_cmd([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out),
    ], timeout=300)
    if not validate_media(out):
        raise RuntimeError("Concatenated video is invalid.")
    return str(out)


def add_background_music(video_path, output_path):
    vp = Path(video_path).resolve()
    out = Path(output_path).resolve()
    if not Path(MUSIC_FILE).exists():
        shutil.copyfile(vp, out)
        return str(out)
    total = get_duration(vp)
    run_cmd([
        "ffmpeg", "-y", "-i", str(vp), "-stream_loop", "-1", "-i", str(Path(MUSIC_FILE).resolve()),
        "-filter_complex",
        f"[1:a]volume=0.10,afade=t=out:st={max(0, total - 1.5):.2f}:d=1.5[m];"
        "[0:a][m]amix=inputs=2:duration=first:normalize=0[a]",
        "-map", "0:v:0", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-shortest",
        "-movflags", "+faststart", str(out),
    ], timeout=240)
    if not validate_media(out):
        raise RuntimeError("Music-mixed video is invalid.")
    return str(out)


# ============================================================
# THUMBNAIL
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
    draw.rounded_rectangle([(36, 30), (255, 102)], radius=18, fill=(220, 20, 40), outline=(255, 225, 0), width=4)
    bw = draw.textbbox((0, 0), badge_txt, font=badge_font)[2]
    draw.text((36 + (219 - bw) // 2, 39), badge_txt, font=badge_font, fill=(255, 255, 255),
              stroke_width=3, stroke_fill="black")

    font = get_font(96)
    lines = wrap_lines(draw, sanitize_caption_text(text), font, 1160)
    y = 360 - 58 * len(lines[:2])
    for line in lines[:2]:
        w = draw.textbbox((0, 0), line, font=font)[2]
        draw.text(((1280 - w) // 2, y), line, font=font, fill=(255, 225, 0), stroke_width=8, stroke_fill="black")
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
            raise RuntimeError("No YouTube login: set YT_REFRESH_TOKEN, YT_CLIENT_ID, YT_CLIENT_SECRET secrets.")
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
        + "\n\nAI-generated story and visuals."
        + "\n\n#Shorts #manhwa #webtoon #aura #anime #story #Part" + str(part_no)
    )
    tags = data.get("tags", [])
    if not isinstance(tags, list):
        tags = []
    default_tags = ["manhwa", "webtoon", "aura", "anime story", "shorts", f"part {part_no}"]
    merged_tags = [str(t)[:100] for t in (tags + default_tags) if str(t).strip()][:15]
    body = {
        "snippet": {"title": title, "description": description[:4900], "tags": merged_tags, "categoryId": "24"},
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

def build_scene(scene, index, part_no, bible="", story_seed=0, all_scenes=None):
    seed = story_seed + index * 3
    image_path = make_scene_image(scene["image_prompt"], index, seed, bible=bible, badge=scene.get("badge", ""))
    if not validate_image(image_path):
        raise RuntimeError(f"Scene {index + 1} image failed verification.")

    voice_path = (WORK / f"scene_{index + 1}.mp3").resolve()
    generate_voice(scene["narration"], voice_path)
    if not validate_media(voice_path, min_bytes=1000):
        raise RuntimeError(f"Scene {index + 1} voice failed verification.")

    voice_dur = get_duration(voice_path)
    dur = max(MIN_SCENE_SECONDS, voice_dur + 0.4)

    video_path = (WORK / f"scene_{index + 1}_video.mp4").resolve()
    rich_motion = enrich_motion_prompt(scene["motion_prompt"], scene)

    anim_ok = False

    # 1) Try Kaggle GPU LTX-Video first
    try:
        k_clip = generate_kaggle_scene_video(
            index=index,
            image_path=image_path,
            motion_prompt=rich_motion,
            seed=seed,
            story_seed=story_seed,
            all_scenes=all_scenes,
            bible=bible,
        )
        if k_clip and validate_media(k_clip):
            normalize_video(k_clip, video_path, dur)
            print(f"Scene {index + 1}: Kaggle LTX-Video animation OK")
            anim_ok = True
    except Exception as exc:
        print(f"Scene {index + 1}: Kaggle LTX-Video skipped ({str(exc)[:160]})")

    # 2) Fallback to HuggingFace I2V Spaces
    if not anim_ok:
        try:
            raw = (WORK / f"scene_{index + 1}_raw.mp4").resolve()
            generate_ai_video(image_path, rich_motion, raw)
            normalize_video(raw, video_path, dur)
            print(f"Scene {index + 1}: HF AI video animation OK")
            anim_ok = True
        except Exception as exc:
            if STRICT_HF_ONLY:
                raise
            print(f"Scene {index + 1}: HF unavailable ({str(exc)[:160]}), using multi-pose animation")

    # 3) Fallback to Multi-Pose Zoom/Pan
    if not anim_ok:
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
    add_caption(audio_path, scene["narration"], final_path, index, voice_dur)
    if not validate_media(final_path):
        raise RuntimeError(f"Scene {index + 1} final clip failed verification.")
    return str(final_path), str(image_path)


def create_final_video(data, bible="", story_seed=0):
    KAGGLE_CLIPS_CACHE.clear()
    KAGGLE_BATCH_DONE[0] = False

    scenes = data["scenes"]
    prepared_specs = []
    for index, scene in enumerate(scenes):
        seed = story_seed + index * 3
        img_p = make_scene_image(scene["image_prompt"], index, seed, bible=bible, badge=scene.get("badge", ""))
        prepared_specs.append({
            "index": index,
            "image_path": img_p,
            "motion_prompt": enrich_motion_prompt(scene["motion_prompt"], scene),
            "seed": seed,
        })

    clips, first_image = [], None
    for index, scene in enumerate(scenes):
        print(f"Scene {index + 1}/{len(scenes)}")
        clip, image = build_scene(
            scene,
            index,
            int(data["part_no"]),
            bible=bible,
            story_seed=story_seed,
            all_scenes=prepared_specs,
        )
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
    if duration > MAX_SHORT_SECONDS:
        raise RuntimeError(f"Video is {duration:.0f}s, longer than the {MAX_SHORT_SECONDS}s limit.")
    if duration > 60:
        print("Note: over 60s. This is fine, YouTube Shorts allow up to 3 minutes.")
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

    story_seed = zlib.crc32(str(state["story_title"]).encode("utf-8")) % 100000
    video_path, first_image = create_final_video(
        data, bible=state.get("story_bible", ""), story_seed=story_seed
    )
    thumbnail_path = make_thumbnail(
        first_image, data.get("hook_text") or state["story_title"], part_no=int(data["part_no"])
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
    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True, exist_ok=True)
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
