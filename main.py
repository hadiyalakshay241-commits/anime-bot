import os, json, glob, time, subprocess, asyncio, urllib.parse, math, random, functools
import requests
import numpy as np
import edge_tts
from PIL import Image, ImageDraw, ImageFont
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

W, H, FPS = 1080, 1920, 30
WORK = "work"
os.makedirs(WORK, exist_ok=True)

GEMINI_KEY = os.environ["GEMINI_API_KEY"]
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
LANGUAGE = os.environ.get("LANGUAGE", "Hindi")
VOICE = os.environ.get("VOICE", "hi-IN-SwaraNeural")
if "Madhur" in VOICE:
    VOICE = "hi-IN-SwaraNeural"
KOKORO_VOICE = os.environ.get("KOKORO_VOICE", "hf_alpha")
PRIVACY = os.environ.get("PRIVACY", "public")
NICHE = os.environ.get("NICHE", "an original funny 3D cartoon story with a twist ending")
STYLE = os.environ.get("STYLE", "3D cartoon animation style, Pixar-like, expressive big eyes, vibrant colors")
MUSIC = os.environ.get("MUSIC_FILE", "music.mp3")  # optional: put a royalty-free mp3 in the repo
TOPICS_FILE = "used_topics.json"
HF_TOKEN = os.environ.get("HF_TOKEN")
HF_SPACES = [x.strip() for x in os.environ.get("HF_SPACES", "Lightricks/ltx-video-distilled").split(",") if x.strip()]
HF_MAX_CLIPS = int(os.environ.get("HF_MAX_CLIPS", "3"))   # free GPU quota is limited per day


def load_topics():
    try:
        return json.load(open(TOPICS_FILE, encoding="utf-8"))
    except Exception:
        return []


def save_topics(topics):
    json.dump(topics[-200:], open(TOPICS_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


# ---------- 1. Script ----------
def get_script(used):
    prompt = (
        "You write viral YouTube Shorts scripts. Create ONE original cartoon story "
        "(under 50 seconds) about: " + NICHE + ".\n"
        "Write narration, title, description and hook_text in " + LANGUAGE + ".\n"
        "Do NOT repeat these earlier titles: " + json.dumps(used[-40:], ensure_ascii=False) + "\n"
        "HOOK RULES: scene 1 narration is at most 12 words and starts in the middle of the action "
        "or with a shocking claim or question. Never a greeting. hook_text is at most 5 words.\n"
        "STORY RULES: exactly 6 scenes, 1-2 very short sentences each, fast pace, a twist in scene 5, "
        "and the last scene ends with a cliffhanger question that makes viewers comment.\n"
        "TITLE RULES: curiosity-driven, under 60 characters, no lies.\n"
        "Original characters only. image_prompt must be in English, describe ONE main character "
        "facing the camera in a medium shot with the face clearly visible, and repeat the exact same "
        "character look (hair, clothes, colors) in every scene.\n"
        "ENDING RULES: the last scene echoes scene 1 so the video loops and people rewatch. "
        "cta_text is at most 4 words asking viewers to comment their answer.\n"
        'Return ONLY JSON: {"title": "", "hook_text": "", "cta_text": "", "description": "", "tags": [""], '
        '"scenes": [{"narration": "", "image_prompt": ""}]}'
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"}}
    last = None
    for _ in range(3):
        try:
            r = requests.post(url, json=body, headers={"x-goog-api-key": GEMINI_KEY}, timeout=90)
            r.raise_for_status()
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            text = text.strip().removeprefix("```json").removesuffix("```").strip()
            data = json.loads(text)
            assert len(data["scenes"]) >= 3
            return data
        except Exception as e:
            last = e
            time.sleep(5)
    raise RuntimeError(f"Gemini failed: {last}")


# ---------- 2. Images ----------
def cover(img, w, h):
    img = img.convert("RGB")
    s = max(w / img.width, h / img.height)
    img = img.resize((int(img.width * s) + 1, int(img.height * s) + 1))
    x, y = (img.width - w) // 2, (img.height - h) // 2
    return img.crop((x, y, x + w, y + h))


def fallback_image(seed):
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    for y in range(H):
        c = int(30 + 90 * y / H)
        d.line([(0, y), (W, y)], fill=(c, 20 + seed * 7 % 60, 120 - c // 2))
    return img


_last_good = None


def _is_real(img):
    """Reject blank / uniform images."""
    return float(np.asarray(img.resize((64, 64)).convert("L")).std()) > 12


def _hf_flux(prompt, seed):
    from gradio_client import Client
    try:
        c = Client("black-forest-labs/FLUX.1-schnell", token=HF_TOKEN)
    except TypeError:
        c = Client("black-forest-labs/FLUX.1-schnell", hf_token=HF_TOKEN)
    res = c.predict(prompt, seed, False, 768, 1344, 4, api_name="/infer")
    path = res[0] if isinstance(res, (list, tuple)) else res
    if isinstance(path, dict):
        path = path.get("path") or path.get("url")
    return cover(Image.open(path), W, H)


def make_image(prompt, seed):
    """Never returns a blank screen: 3 free sources, then reuses a previous scene's picture."""
    global _last_good
    full = STYLE + ", cinematic lighting, highly detailed, vertical, " + prompt
    models = ["flux", "turbo", "flux", "turbo", "flux"]
    for k, model in enumerate(models):
        try:
            url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(full)
                   + f"?width={W}&height={H}&nologo=true&model={model}&seed={seed + k * 17}")
            r = requests.get(url, timeout=180)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image"):
                tmp = os.path.join(WORK, "tmp.img")
                open(tmp, "wb").write(r.content)
                img = cover(Image.open(tmp), W, H)
                if _is_real(img):
                    _last_good = img
                    return img
        except Exception as e:
            print("image try failed:", str(e)[:120])
        time.sleep(15 + 10 * k)   # free site allows few requests, wait and retry
    try:
        img = _hf_flux(full[:500], seed)
        if _is_real(img):
            print("image from HF FLUX")
            _last_good = img
            return img
    except Exception as e:
        print("HF image failed:", str(e)[:150])
    if _last_good is not None:   # reuse previous picture, different crop, instead of an empty screen
        print("reusing previous image")
        z = 1.35
        cw, ch = int(W / z), int(H / z)
        x0 = (seed * 53) % max(1, W - cw)
        y0 = (seed * 31) % max(1, H - ch)
        return _last_good.crop((x0, y0, x0 + cw, y0 + ch)).resize((W, H), Image.LANCZOS)
    return fallback_image(seed)


# ---------- 3. Fonts ----------
@functools.lru_cache(maxsize=None)
def pick_font(size):
    name = {"hindi": "NotoSansDevanagari", "gujarati": "NotoSansGujarati"}.get(LANGUAGE.lower(), "NotoSans")
    for pat in (f"/usr/share/fonts/**/{name}*Bold*.ttf", "/usr/share/fonts/**/DejaVuSans-Bold.ttf"):
        found = sorted(glob.glob(pat, recursive=True), key=len)
        if found:
            return ImageFont.truetype(found[0], size)
    return ImageFont.load_default()


# ---------- 4. Voice ----------
USE_EDGE = None
_kokoro = None


async def edge_try(text, path):
    for _ in range(2):
        try:
            await edge_tts.Communicate(text, VOICE, rate="+6%").save(path)
            return True
        except Exception as e:
            print("edge-tts failed:", e)
            await asyncio.sleep(3)
    return False


def kokoro_tts(text, path):
    global _kokoro
    import soundfile as sf
    if _kokoro is None:
        from kokoro import KPipeline
        _kokoro = KPipeline(lang_code="h")
    chunks = []
    for r in _kokoro(text, voice=KOKORO_VOICE, speed=1.0, split_pattern=r"[।\.\?\!]\s*"):
        a = r.audio if hasattr(r, "audio") else r[2]
        if a is None:
            continue
        if hasattr(a, "detach"):
            a = a.detach().cpu().numpy()
        chunks.append(a)
    wav = path + ".wav"
    sf.write(wav, np.concatenate(chunks), 24000)
    subprocess.run(["ffmpeg", "-y", "-i", wav, path], check=True, capture_output=True)


def tts_sync(text, path):
    global USE_EDGE
    if USE_EDGE is not False:
        if asyncio.run(edge_try(text, path)):
            USE_EDGE = True
            return
        if USE_EDGE is None:
            print("Microsoft voice blocked, using Kokoro voice")
        USE_EDGE = False
    kokoro_tts(text, path)


# ---------- 5. Animation engine ----------
def duration(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", path], capture_output=True, text=True, check=True)
    return float(r.stdout.strip())


def voice_envelope(aud_path, nframes):
    """Loudness per video frame (0..1). Drives the 'talking' motion."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", aud_path, "-f", "s16le",
                          "-ac", "1", "-ar", "16000", "-"],
                         capture_output=True, check=True).stdout
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    step = 16000 // FPS
    n = max(1, len(a) // step)
    rms = np.sqrt(np.mean(a[:n * step].reshape(n, step) ** 2, axis=1))
    rms = rms / (np.percentile(rms, 95) + 1e-6)
    rms = np.clip(rms, 0, 1)
    out = np.zeros(nframes, dtype=np.float32)
    out[:min(n, nframes)] = rms[:nframes]
    sm = out.copy()  # quick attack, slower release = natural mouth-like flap
    for i in range(1, nframes):
        sm[i] = max(out[i], sm[i - 1] * 0.55)
    return sm


def caption_layer(words, active):
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    font = pick_font(74)
    gap = 22
    widths = [d.textlength(w, font=font) for w in words]
    total = sum(widths) + gap * (len(words) - 1)
    x = (W - total) / 2
    y = int(H * 0.76)
    for i, w in enumerate(words):
        d.text((x, y), w, font=font, fill=(255, 225, 0) if i == active else (255, 255, 255),
               stroke_width=8, stroke_fill="black")
        x += widths[i] + gap
    return layer


def hook_layer(text):
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    font = pick_font(110)
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if d.textlength(t, font=font) > W - 120 and cur:
            lines.append(cur)
            cur = w
        else:
            cur = t
    lines.append(cur)
    y = int(H * 0.16)
    for l in lines:
        tw = d.textlength(l, font=font)
        d.text(((W - tw) / 2, y), l, font=font, fill=(255, 225, 0), stroke_width=9, stroke_fill="black")
        y += 140
    return layer


def split_chunks(narr, size=3):
    """Pick chunks of words that fit on screen."""
    words = narr.split()
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    font = pick_font(74)
    chunks, cur = [], []
    for w in words:
        trial = cur + [w]
        if cur and (len(trial) > size or probe.textlength(" ".join(trial), font=font) > W - 140):
            chunks.append(cur)
            cur = [w]
        else:
            cur = trial
    if cur:
        chunks.append(cur)
    return chunks



# ---------- 5a. Real AI animation (free Hugging Face Spaces, with retry) ----------
_hf_dead = False


def _find_video(x):
    if isinstance(x, str) and x.lower().endswith((".mp4", ".webm", ".mov")):
        return x
    if isinstance(x, dict):
        for v in x.values():
            r = _find_video(v)
            if r:
                return r
    if isinstance(x, (list, tuple)):
        for v in x:
            r = _find_video(v)
            if r:
                return r
    return None


def _hf_call(space, img_path, motion):
    from gradio_client import Client, handle_file
    try:
        c = Client(space, token=HF_TOKEN)
    except TypeError:
        c = Client(space, hf_token=HF_TOKEN)
    info = c.view_api(return_format="dict", print_info=False)
    for name, ep in info.get("named_endpoints", {}).items():
        params = ep.get("parameters", [])
        if not any("video" in str(r.get("component", "")).lower() for r in ep.get("returns", [])):
            continue
        if not any(str(p.get("component", "")).lower() == "image" for p in params):
            continue
        kwargs, used_prompt = {}, False
        for p in params:
            comp = str(p.get("component", "")).lower()
            pn = p["parameter_name"]
            if comp == "image" and (not kwargs or not p.get("parameter_has_default")):
                kwargs[pn] = handle_file(img_path)
            elif comp == "textbox" and not used_prompt and "negative" not in pn.lower():
                kwargs[pn] = motion
                used_prompt = True
        try:
            res = c.predict(api_name=name, **kwargs)
        except Exception as e:
            print("HF endpoint", name, "failed:", str(e)[:200])
            if any(k in str(e).lower() for k in ("quota", "gpu", "zerogpu")):
                raise
            continue
        v = _find_video(res)
        if v:
            return v
    return None


def hf_animate(img, motion, idx):
    """Image -> short real video clip. Returns mp4 path or None (then normal animation is used)."""
    global _hf_dead
    if _hf_dead or not HF_SPACES:
        return None
    small = img.resize((576, 1024))
    path = os.path.join(WORK, f"ai_in{idx}.jpg")
    small.save(path, quality=92)
    for space in HF_SPACES:
        for attempt in range(2):
            try:
                v = _hf_call(space, path, motion)
                if v:
                    dst = os.path.join(WORK, f"ai{idx}.mp4")
                    subprocess.run(["cp", v, dst], check=True)
                    print(f"AI animation OK (scene {idx + 1}, {space})")
                    return dst
            except Exception as e:
                msg = str(e).lower()
                print(f"AI animation failed ({space}, try {attempt + 1}):", str(e)[:200])
                if any(k in msg for k in ("quota", "exceeded your", "zerogpu")):
                    _hf_dead = True   # daily free GPU is over, stop wasting time
                    return None
            time.sleep(60)  # queue is busy, wait and retry
    return None


# ---------- 5b. Polish: vignette, sound effects, generated music ----------
SR = 44100
_vig = None


def vignette():
    global _vig
    if _vig is None:
        yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
        r = np.sqrt(((xx - W / 2) / (W / 2)) ** 2 + ((yy - H / 2) / (H / 2)) ** 2)
        a = np.clip((r - 0.7) / 0.8, 0, 1) * 150
        arr = np.zeros((H, W, 4), dtype=np.uint8)
        arr[..., 3] = a.astype(np.uint8)
        _vig = Image.fromarray(arr, "RGBA")
    return _vig


def write_wav(path, x):
    import wave
    x = np.clip(x, -1, 1)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((x * 32000).astype(np.int16).tobytes())


def whoosh():
    n = int(SR * 0.5)
    t = np.linspace(0, 1, n)
    noise = np.convolve(np.random.randn(n), np.ones(10) / 10, "same")
    return (noise * 0.9 + np.sin(2 * np.pi * (200 + 1800 * t ** 2) * t) * 0.15) * np.sin(np.pi * t) ** 2 * 0.55


def hit():
    n = int(SR * 0.7)
    t = np.arange(n) / SR
    return (np.sin(2 * np.pi * 55 * t) * np.exp(-t * 7) + 0.3 * np.random.randn(n) * np.exp(-t * 25)) * 0.9


def make_sfx(clip_durs, path):
    total = sum(clip_durs) + 1
    x = np.zeros(int(SR * total))
    pos = 0.0
    for i, d in enumerate(clip_durs):
        snd = hit() if i == 4 else (whoosh() if i > 0 else hit() * 0.6)
        a = int(pos * SR)
        x[a:a + len(snd)] += snd[:len(x) - a]
        pos += d
    write_wav(path, x)


def make_music(total, path):
    """Soft original background music (no copyright): pad chords + gentle plucks."""
    chords = [(220.0, 261.6, 329.6), (174.6, 220.0, 261.6), (261.6, 329.6, 392.0), (196.0, 246.9, 293.7)]
    n = int(SR * (total + 2))
    t = np.arange(n) / SR
    x = np.zeros(n)
    seg = 4.0
    for i in range(int(total / seg) + 2):
        a, b = int(i * seg * SR), min(n, int((i + 1) * seg * SR))
        if a >= n:
            break
        tt = t[a:b] - i * seg
        env = np.minimum(1, tt / 0.8) * np.minimum(1, (seg - tt) / 0.8)
        for f in chords[i % 4]:
            x[a:b] += np.sin(2 * np.pi * f * tt) * env * 0.12 + np.sin(2 * np.pi * f * 1.004 * tt) * env * 0.08
        for k in range(8):
            ta = tt - k * 0.5
            m = ta > 0
            f = chords[i % 4][k % 3] * 2
            x[a:b][m] += np.sin(2 * np.pi * f * ta[m]) * np.exp(-ta[m] * 6) * 0.10
    x *= 0.9 / (np.abs(x).max() + 1e-6)
    write_wav(path, x)


def make_clip(img, aud_path, out_path, narration, idx, hook_text, ai_clip=None, n_scenes=6, cta_text=""):
    dur = duration(aud_path) + 0.3
    nf = int(dur * FPS)
    env = voice_envelope(aud_path, nf)
    speech_end = max(0.5, dur - 0.3)

    BW, BH = int(W * 1.2), int(H * 1.2)
    big = img.resize((BW, BH), Image.LANCZOS)

    # word timing: spread words across speech by length
    chunks = split_chunks(narration)
    flat = [(ci, wi, w) for ci, c in enumerate(chunks) for wi, w in enumerate(c)]
    weights = [len(w) + 1 for _, _, w in flat]
    cum, acc = [], 0
    for wt in weights:
        acc += wt
        cum.append(acc / sum(weights) * speech_end)
    cache = {}
    hook = hook_layer(hook_text) if (idx == 0 and hook_text) else None
    cta = hook_layer(cta_text) if (idx == n_scenes - 1 and cta_text) else None
    vig = vignette()

    rnd = random.Random(idx * 97 + 5)
    pan_dir = rnd.choice([-1, 1])
    particles = [(rnd.random() * W, 120 + rnd.random() * 220, 6 + rnd.random() * 9, rnd.random() * 6.28)
                 for _ in range(22)]
    shake = idx == 4  # twist scene gets camera shake

    reader, last = None, None
    if ai_clip:  # loop real AI clip (forward+reverse) for the whole scene length
        try:
            pp = out_path + ".pp.mp4"
            subprocess.run(["ffmpeg", "-y", "-i", ai_clip, "-filter_complex",
                            "[0:v]split[a][b];[b]reverse[r];[a][r]concat=n=2:v=1:a=0[v]",
                            "-map", "[v]", "-an", pp], check=True, capture_output=True)
            reader = subprocess.Popen(
                ["ffmpeg", "-v", "error", "-stream_loop", "-1", "-i", pp, "-vf",
                 f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS}",
                 "-t", f"{dur:.2f}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except Exception as e:
            print("AI clip prep failed:", e)
            reader = None

    ff = subprocess.Popen(
        ["ffmpeg", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS),
         "-i", "-", "-i", aud_path, "-af", "apad=pad_dur=0.3",
         "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-r", str(FPS),
         "-c:a", "aac", "-ar", "44100", "-ac", "2", "-t", f"{dur:.2f}", out_path],
        stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)

    for f in range(nf):
        t = f / FPS
        p = f / max(1, nf - 1)
        a = float(env[f])
        fr = None
        if reader is not None:
            raw = reader.stdout.read(W * H * 3)
            if len(raw) == W * H * 3:
                last = raw
            if last is not None:
                fr = Image.frombytes("RGB", (W, H), last)
        if fr is None:  # fallback: zoom + talking pulse on the still image
            z = 1.0 + 0.16 * p + 0.04 * a
            vw, vh = W / z, H / z
            cx = BW / 2 + pan_dir * 100 * (p - 0.5) + 10 * math.sin(t * 2.3) * a
            cy = BH / 2 - 26 * a + 8 * math.sin(t * 1.7)
            if shake:
                cx += rnd.uniform(-9, 9)
                cy += rnd.uniform(-9, 9)
            box = (cx - vw / 2, cy - vh / 2, cx + vw / 2, cy + vh / 2)
            fr = big.resize((W, H), Image.BILINEAR, box=box)

        sp_ = 0.08 * math.exp(-t * 9)            # punch-in zoom at the start of every scene
        if sp_ > 0.004:
            z2 = 1 + sp_
            fr = fr.resize((W, H), Image.BILINEAR,
                           box=(W / 2 - W / (2 * z2), H / 2 - H / (2 * z2),
                                W / 2 + W / (2 * z2), H / 2 + H / (2 * z2)))
        d = ImageDraw.Draw(fr)
        for (x0, sp, sz, ph) in particles:  # falling petals
            px = (x0 + 40 * math.sin(t * 1.3 + ph)) % W
            py = (sp * 0 + (t * (110 + sz * 9) + ph * 300)) % (H + 60) - 30
            d.ellipse([px, py, px + sz, py + sz * 0.7], fill=(255, 205, 225))

        fr.paste(vig, (0, 0), vig)
        segw = (W - 80 - 8 * (n_scenes - 1)) / n_scenes   # story progress bar (keeps people watching)
        for k in range(n_scenes):
            x0 = 40 + k * (segw + 8)
            d.rectangle([x0, 64, x0 + segw, 72], fill=(110, 110, 110))
            if k < idx:
                d.rectangle([x0, 64, x0 + segw, 72], fill=(255, 255, 255))
            elif k == idx:
                d.rectangle([x0, 64, x0 + segw * p, 72], fill=(255, 225, 0))
        if hook is not None and t < 2.6:
            fr.paste(hook, (0, 0), hook)
        if cta is not None and t > 0.8:
            fr.paste(cta, (0, 0), cta)
        if t < speech_end:
            wi = next((i for i, c in enumerate(cum) if t <= c), len(flat) - 1)
            ci, pos, _ = flat[wi]
            key = (ci, pos)
            if key not in cache:
                cache[key] = caption_layer(chunks[ci], pos)
            fr.paste(cache[key], (0, 0), cache[key])

        edge = min(f, nf - 1 - f, 5) / 5.0   # quick fade in/out between scenes
        if edge < 1:
            fr = Image.blend(Image.new("RGB", (W, H)), fr, 0.15 + 0.85 * edge)
        ff.stdin.write(fr.tobytes())

    ff.stdin.close()
    ff.wait()
    if reader is not None:
        reader.kill()


def build_video(scenes, seed0, hook_text, cta_text=""):
    clips, first_clean, durs = [], None, []
    for i, sc in enumerate(scenes):
        print(f"Scene {i + 1}/{len(scenes)}")
        if i:
            time.sleep(10)
        img = make_image(sc["image_prompt"], seed0 + i)
        if i == 0:
            first_clean = img
        aud_path = os.path.join(WORK, f"aud{i}.mp3")
        tts_sync(sc["narration"], aud_path)
        clip = os.path.join(WORK, f"clip{i}.mp4")
        ai = None
        if i in [0, 4, 2, 1, 3, 5][:HF_MAX_CLIPS]:
            motion = ("the character talks and moves naturally, blinking, head and body movement, "
                      "hair and clothes moving, smooth cartoon animation. " + sc["image_prompt"])
            ai = hf_animate(img, motion[:400], i)
        make_clip(img, aud_path, clip, sc["narration"], i, hook_text, ai, len(scenes), cta_text)
        durs.append(duration(clip))
        clips.append(os.path.abspath(clip))
    lst = os.path.join(WORK, "list.txt")
    open(lst, "w").write("".join(f"file '{c}'\n" for c in clips))
    joined = os.path.join(WORK, "joined.mp4")
    subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", lst,
                    "-c", "copy", joined], check=True, capture_output=True)
    out = os.path.join(WORK, "final.mp4")
    sfx = os.path.join(WORK, "sfx.wav")
    make_sfx(durs, sfx)
    if os.path.exists(MUSIC):
        music_in = ["-stream_loop", "-1", "-i", MUSIC]
    else:
        mus = os.path.join(WORK, "music.wav")
        make_music(sum(durs), mus)
        music_in = ["-i", mus]
    subprocess.run(["ffmpeg", "-y", "-i", joined] + music_in + ["-i", sfx,
                    "-filter_complex",
                    "[1:a]volume=0.13[m];[2:a]volume=0.8[s];[0:a][m][s]amix=inputs=3:duration=first:normalize=0[a]",
                    "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-shortest", out],
                   check=True, capture_output=True)
    return out, first_clean


# ---------- 6. Thumbnail ----------
def make_thumbnail(img, hook):
    crop_h = int(W * 9 / 16)
    top = (H - crop_h) // 2
    t = img.crop((0, top, W, top + crop_h)).resize((1280, 720))
    d = ImageDraw.Draw(t)
    font = pick_font(110)
    tw = d.textlength(hook, font=font)
    d.text(((1280 - tw) / 2, 280), hook, font=font, fill=(255, 225, 0),
           stroke_width=8, stroke_fill="black")
    path = os.path.join(WORK, "thumb.jpg")
    t.save(path, quality=90)
    return path


# ---------- 7. Upload ----------
def upload(video, thumb, data):
    creds = Credentials(
        None,
        refresh_token=os.environ["YT_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    creds.refresh(Request())
    yt = build("youtube", "v3", credentials=creds)
    title = data["title"][:90]
    if "#shorts" not in title.lower():
        title += " #Shorts"
    body = {
        "snippet": {"title": title,
                    "description": data.get("description", "") + "\n\n#Shorts #cartoon #AIgenerated",
                    "tags": data.get("tags", [])[:15], "categoryId": "1"},
        "status": {"privacyStatus": PRIVACY, "selfDeclaredMadeForKids": False,
                   "containsSyntheticMedia": True},
    }
    req = yt.videos().insert(part="snippet,status", body=body,
                             media_body=MediaFileUpload(video, chunksize=-1, resumable=True))
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    vid = resp["id"]
    print("Uploaded:", f"https://youtu.be/{vid}")
    try:
        yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(thumb)).execute()
    except Exception as e:
        print("Thumbnail skipped:", e)
    return vid


def main():
    used = load_topics()
    data = get_script(used)
    print("Title:", data["title"])
    hook_text = data.get("hook_text") or data["scenes"][0]["narration"]
    video, first = build_video(data["scenes"], int(time.time()) % 100000, hook_text, data.get("cta_text", ""))
    thumb = make_thumbnail(first, hook_text)
    upload(video, thumb, data)
    used.append(data["title"])
    save_topics(used)


if __name__ == "__main__":
    main()
