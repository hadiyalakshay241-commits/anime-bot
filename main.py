import os, json, glob, textwrap, time, subprocess, asyncio, urllib.parse
import requests
import edge_tts
from PIL import Image, ImageDraw, ImageFont
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

W, H = 1080, 1920
WORK = "work"
os.makedirs(WORK, exist_ok=True)

GEMINI_KEY = os.environ["GEMINI_API_KEY"]
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
LANGUAGE = os.environ.get("LANGUAGE", "Hindi")
VOICE = os.environ.get("VOICE", "hi-IN-MadhurNeural")
PRIVACY = os.environ.get("PRIVACY", "private")
NICHE = os.environ.get("NICHE", "an original anime-style short story with a twist ending")
TOPICS_FILE = "used_topics.json"


def load_topics():
    try:
        return json.load(open(TOPICS_FILE, encoding="utf-8"))
    except Exception:
        return []


def save_topics(topics):
    json.dump(topics[-200:], open(TOPICS_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


# ---------- 1. Script, hook, title ----------
def get_script(used):
    prompt = (
        "Create ONE original YouTube Short (under 55 seconds) about: " + NICHE + ".\n"
        "Language of narration, title and description: " + LANGUAGE + ".\n"
        "Do NOT repeat these earlier titles: " + json.dumps(used[-40:], ensure_ascii=False) + "\n"
        "Rules: 6 scenes. Scene 1 narration MUST be a strong hook (shocking line or question). "
        "Each narration is 1-2 short sentences. Original characters only, no copyrighted anime characters. "
        "image_prompt must be in English, describe the anime scene, and repeat the same character look in every scene.\n"
        'Return ONLY JSON: {"title": "", "description": "", "tags": [""], '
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


def make_image(prompt, seed):
    full = "anime style, vibrant colors, cinematic lighting, highly detailed, vertical, " + prompt
    url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(full)
           + f"?width={W}&height={H}&nologo=true&seed={seed}")
    for _ in range(3):
        try:
            r = requests.get(url, timeout=180)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image"):
                tmp = os.path.join(WORK, "tmp.img")
                open(tmp, "wb").write(r.content)
                return cover(Image.open(tmp), W, H)
        except Exception:
            pass
        time.sleep(10)
    return fallback_image(seed)


# ---------- 3. Fonts + captions ----------
def pick_font(size):
    name = {"hindi": "NotoSansDevanagari", "gujarati": "NotoSansGujarati"}.get(LANGUAGE.lower(), "NotoSans")
    for pat in (f"/usr/share/fonts/**/{name}*Bold*.ttf", "/usr/share/fonts/**/DejaVuSans-Bold.ttf"):
        found = sorted(glob.glob(pat, recursive=True), key=len)
        if found:
            return ImageFont.truetype(found[0], size)
    return ImageFont.load_default()


def draw_text_block(img, text, font, y_center, width_chars, max_w):
    d = ImageDraw.Draw(img)
    lines = textwrap.wrap(text, width=width_chars)
    heights = [d.textbbox((0, 0), l, font=font)[3] + 14 for l in lines]
    y = y_center - sum(heights) // 2
    for l, h in zip(lines, heights):
        w = d.textbbox((0, 0), l, font=font)[2]
        d.text(((img.width - w) // 2, y), l, font=font, fill="white",
               stroke_width=5, stroke_fill="black")
        y += h


def caption(img, text):
    out = img.copy()
    draw_text_block(out, text, pick_font(62), int(H * 0.78), 20, W)
    return out


# ---------- 4. Voice + video (ffmpeg) ----------
async def tts(text, path):
    try:
        await edge_tts.Communicate(text, VOICE).save(path)
    except Exception as e:
        print("edge-tts failed, using gTTS:", e)
        from gtts import gTTS
        lang = {"hindi": "hi", "gujarati": "gu"}.get(LANGUAGE.lower(), "en")
        gTTS(text=text, lang=lang).save(path)


def duration(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", path], capture_output=True, text=True, check=True)
    return float(r.stdout.strip())


def make_clip(img_path, aud_path, out_path):
    dur = duration(aud_path) + 0.3
    frames = int(dur * 30)
    vf = (f"scale=1296:2304,zoompan=z='min(zoom+0.0007,1.15)':x='iw/2-(iw/zoom/2)':"
          f"y='ih/2-(ih/zoom/2)':d={frames}:s={W}x{H}:fps=30,format=yuv420p")
    subprocess.run(["ffmpeg", "-y", "-i", img_path, "-i", aud_path, "-vf", vf,
                    "-af", "apad=pad_dur=0.3", "-t", f"{dur:.2f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-r", "30",
                    "-c:a", "aac", "-ar", "44100", "-ac", "2", out_path],
                   check=True, capture_output=True)


def build_video(scenes, seed0):
    clips, first_clean = [], None
    for i, sc in enumerate(scenes):
        print(f"Scene {i + 1}/{len(scenes)}")
        img = make_image(sc["image_prompt"], seed0 + i)
        if i == 0:
            first_clean = img
        img_path = os.path.join(WORK, f"img{i}.jpg")
        caption(img, sc["narration"]).save(img_path, quality=92)
        aud_path = os.path.join(WORK, f"aud{i}.mp3")
        asyncio.run(tts(sc["narration"], aud_path))
        clip = os.path.join(WORK, f"clip{i}.mp4")
        make_clip(img_path, aud_path, clip)
        clips.append(os.path.abspath(clip))
    lst = os.path.join(WORK, "list.txt")
    open(lst, "w").write("".join(f"file '{c}'\n" for c in clips))
    out = os.path.join(WORK, "final.mp4")
    subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", lst,
                    "-c", "copy", out], check=True, capture_output=True)
    return out, first_clean


# ---------- 5. Thumbnail ----------
def make_thumbnail(img, hook):
    crop_h = int(W * 9 / 16)
    top = (H - crop_h) // 2
    t = img.crop((0, top, W, top + crop_h)).resize((1280, 720))
    draw_text_block(t, hook, pick_font(80), 360, 16, 1280)
    path = os.path.join(WORK, "thumb.jpg")
    t.save(path, quality=90)
    return path


# ---------- 6. Upload ----------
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
                    "description": data.get("description", "") + "\n\n#Shorts #anime #AIgenerated",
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
    video, first = build_video(data["scenes"], seed0=int(time.time()) % 100000)
    thumb = make_thumbnail(first, data["scenes"][0]["narration"])
    upload(video, thumb, data)
    used.append(data["title"])
    save_topics(used)


if __name__ == "__main__":
    main()
