#!/usr/bin/env python3
"""
Razzverse Auto-Bot — Resilient YouTube Shorts Pipeline
======================================================
Waterfall Fallbacks:
  1. Script    : Gemini REST -> Groq/OpenAI REST -> Evergreen Bank
  2. Voiceover : Edge-TTS -> gTTS -> Timed Silent Track
  3. Media     : Pexels Video -> Pixabay Video -> Pexels Photo (Ken Burns)
                 -> Pixabay Photo (Ken Burns) -> Procedural Gradient
  4. Render    : Direct FFmpeg + Pillow (1080x1920, burned-in captions, loudnorm)
  5. Delivery  : Make.com Webhook + Local output/ Artifact
"""

import argparse
import asyncio
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

import requests
from PIL import Image, ImageDraw, ImageFont

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("razzverse_bot")

WIDTH = 1080
HEIGHT = 1920
FPS = 30
HTTP_TIMEOUT = 25
MAX_RETRIES = 3

DEFAULT_TOPICS = [
    "psychology facts about human behavior",
    "high-impact productivity habits",
    "mindset shifts that build discipline",
    "surprising facts about money and focus",
    "mental models for better decisions",
]

FALLBACK_SCRIPTS = [
    {
        "title": "Why 90% of People Quit Too Early",
        "topic": "mindset",
        "scenes": [
            {"text": "Most people quit right before things start working.", "keyword": "person climbing mountain"},
            {"text": "In the beginning, effort feels invisible and results seem zero.", "keyword": "dark office night work"},
            {"text": "That quiet phase is where your real foundation is built.", "keyword": "architecture blueprint"},
            {"text": "Keep showing up daily, even when nobody is watching.", "keyword": "runner sunrise city"},
            {"text": "One day, the compound effect hits all at once.", "keyword": "city skyline sunset"},
        ],
    },
    {
        "title": "3 Silent Habits That Drain Your Focus",
        "topic": "productivity",
        "scenes": [
            {"text": "Your focus is being stolen before 9 AM every day.", "keyword": "morning coffee phone"},
            {"text": "Habit one: checking notifications the second you wake up.", "keyword": "smartphone screen dark"},
            {"text": "Habit two: keeping ten browser tabs open for no reason.", "keyword": "laptop workspace minimal"},
            {"text": "Habit three: saying yes to tasks that do not move the needle.", "keyword": "calendar notebook pen"},
            {"text": "Protect your first hour, and the rest of the day follows.", "keyword": "focused person desk"},
        ],
    },
    {
        "title": "The 5-Second Rule for Instant Action",
        "topic": "discipline",
        "scenes": [
            {"text": "Your brain needs just five seconds to talk you out of anything.", "keyword": "clock ticking close up"},
            {"text": "When you hesitate, doubt fills the gap immediately.", "keyword": "person thinking window"},
            {"text": "Next time you feel stuck, count down: five, four, three, two, one.", "keyword": "countdown timer"},
            {"text": "Move your body physically before your mind negotiates.", "keyword": "walking city street"},
            {"text": "Action kills anxiety faster than overthinking ever will.", "keyword": "ocean waves aerial"},
        ],
    },
]


@dataclass
class SceneAsset:
    text: str
    keyword: str
    media_path: Path
    media_type: str
    audio_path: Path
    duration: float


def http_request_with_retry(
    method: str,
    url: str,
    *,
    retries: int = MAX_RETRIES,
    backoff: float = 2.0,
    timeout: int = HTTP_TIMEOUT,
    **kwargs,
) -> Optional[requests.Response]:
    for attempt in range(1, retries + 1):
        try:
            resp = requests.request(method, url, timeout=timeout, **kwargs)
            if resp.status_code == 429:
                wait = backoff ** attempt + random.uniform(0.5, 1.5)
                log.warning("Rate limited (429) on %s. Sleeping %.1fs...", url, wait)
                time.sleep(wait)
                continue
            if resp.status_code >= 500:
                wait = backoff ** attempt
                log.warning("Server error %d on %s. Retry %d/%d...", resp.status_code, url, attempt, retries)
                time.sleep(wait)
                continue
            return resp
        except requests.RequestException as exc:
            wait = backoff ** attempt
            log.warning("Request error on %s (%s). Retry %d/%d...", url, exc, attempt, retries)
            time.sleep(wait)
    return None


def download_file(url: str, dest: Path, min_bytes: int = 5_000) -> bool:
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with requests.get(url, stream=True, timeout=45) as r:
                if r.status_code != 200:
                    time.sleep(1.5 * attempt)
                    continue
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
            if dest.exists() and dest.stat().st_size >= min_bytes:
                return True
        except Exception as exc:
            log.warning("Download failed (%s), attempt %d/%d", exc, attempt, MAX_RETRIES)
            time.sleep(1.5 * attempt)
    return False


def run_cmd(cmd: List[str], timeout: int = 180) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"Timed out after {timeout}s"
    except Exception as exc:
        return 1, "", str(exc)


def get_audio_duration(audio_path: Path) -> float:
    code, out, _ = run_cmd(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(audio_path),
        ],
        timeout=15,
    )
    if code == 0:
        try:
            dur = float(out.strip())
            if dur > 0.2:
                return dur
        except ValueError:
            pass
    return 3.5


def find_bold_font(size: int) -> ImageFont.FreeTypeFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "C:/Windows/Fonts/arialbd.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def parse_script_json(raw_text: str) -> Optional[dict]:
    match = re.search(r"\{.*\}", raw_text, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
        scenes = data.get("scenes", [])
        if isinstance(scenes, list) and len(scenes) >= 3:
            cleaned = []
            for s in scenes[:7]:
                txt = str(s.get("text", "")).strip()
                kw = str(s.get("keyword", "abstract motion")).strip()
                if txt:
                    cleaned.append({"text": txt, "keyword": kw})
            if len(cleaned) >= 3:
                return {
                    "title": str(data.get("title", "Daily Insight")).strip()[:90],
                    "topic": str(data.get("topic", "general")).strip(),
                    "scenes": cleaned,
                }
    except json.JSONDecodeError:
        pass
    return None


def generate_script(topic_hint: str) -> dict:
    prompt = (
        f"Write a punchy, high-retention 30-to-40 second YouTube Shorts script about: '{topic_hint}'. "
        "Return ONLY valid JSON with this exact schema:\n"
        '{"title": "Short catchy title", "topic": "one word", "scenes": ['
        '{"text": "One short spoken sentence (8-14 words).", "keyword": "2-3 word stock video search query"}'
        "]}\n"
        "Include 5 scenes. No emojis, no hashtags, no markdown fences."
    )

    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    if gemini_key:
        log.info("Generating script via Gemini API...")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={gemini_key}"
        resp = http_request_with_retry(
            "POST",
            url,
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.85, "responseMimeType": "application/json"},
            },
        )
        if resp and resp.status_code == 200:
            try:
                text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                parsed = parse_script_json(text)
                if parsed:
                    log.info("Gemini script ready: %s", parsed["title"])
                    return parsed
            except Exception as exc:
                log.warning("Gemini parse failed: %s", exc)

    openai_key = os.getenv("OPENAI_API_KEY", "").strip() or os.getenv("GROQ_API_KEY", "").strip()
    openai_base = os.getenv(
        "OPENAI_BASE_URL",
        "https://api.groq.com/openai/v1" if os.getenv("GROQ_API_KEY") else "https://api.openai.com/v1",
    ).rstrip("/")
    openai_model = os.getenv(
        "OPENAI_MODEL",
        "llama-3.3-70b-versatile" if os.getenv("GROQ_API_KEY") else "gpt-4o-mini",
    )
    if openai_key:
        log.info("Generating script via OpenAI-compatible API (%s)...", openai_model)
        resp = http_request_with_retry(
            "POST",
            f"{openai_base}/chat/completions",
            headers={"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"},
            json={
                "model": openai_model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.85,
            },
        )
        if resp and resp.status_code == 200:
            try:
                text = resp.json()["choices"][0]["message"]["content"]
                parsed = parse_script_json(text)
                if parsed:
                    log.info("LLM script ready: %s", parsed["title"])
                    return parsed
            except Exception as exc:
                log.warning("LLM parse failed: %s", exc)

    log.warning("Using built-in evergreen fallback script.")
    return random.choice(FALLBACK_SCRIPTS)


async def _edge_tts_save(text: str, out_path: Path, voice: str) -> None:
    import edge_tts

    communicate = edge_tts.Communicate(text, voice, rate="+5%")
    await communicate.save(str(out_path))


def synthesize_voice(text: str, out_path: Path, voice: str = "en-US-AndrewNeural") -> float:
    try:
        asyncio.run(_edge_tts_save(text, out_path, voice))
        if out_path.exists() and out_path.stat().st_size > 1000:
            return get_audio_duration(out_path)
    except Exception as exc:
        log.warning("Edge-TTS failed (%s), falling back to gTTS...", exc)

    try:
        from gtts import gTTS

        tts = gTTS(text=text, lang="en", slow=False)
        tts.save(str(out_path))
        if out_path.exists() and out_path.stat().st_size > 1000:
            return get_audio_duration(out_path)
    except Exception as exc:
        log.warning("gTTS failed (%s), generating timed silent track...", exc)

    est_dur = max(2.5, min(6.0, len(text.split()) * 0.42))
    run_cmd(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-t", f"{est_dur:.2f}", "-c:a", "libmp3lame", str(out_path),
        ],
        timeout=20,
    )
    return est_dur


def fetch_pexels_video(keyword: str, dest: Path) -> bool:
    api_key = os.getenv("PEXELS_API_KEY", "").strip()
    if not api_key:
        return False
    resp = http_request_with_retry(
        "GET",
        "https://api.pexels.com/v1/videos/search",
        headers={"Authorization": api_key},
        params={"query": keyword, "orientation": "portrait", "per_page": 8},
    )
    if not resp or resp.status_code != 200:
        return False
    videos = resp.json().get("videos", [])
    if not videos:
        return False
    random.shuffle(videos)
    for vid in videos[:3]:
        files = vid.get("video_files", [])
        mp4s = [f for f in files if f.get("file_type") == "video/mp4" and f.get("link")]
        mp4s.sort(key=lambda x: abs((x.get("height") or 1080) - 1920))
        if mp4s and download_file(mp4s[0]["link"], dest):
            return True
    return False


def fetch_pixabay_video(keyword: str, dest: Path) -> bool:
    api_key = os.getenv("PIXABAY_API_KEY", "").strip()
    if not api_key:
        return False
    resp = http_request_with_retry(
        "GET",
        "https://pixabay.com/api/videos/",
        params={"key": api_key, "q": keyword, "per_page": 8, "safesearch": "true"},
    )
    if not resp or resp.status_code != 200:
        return False
    hits = resp.json().get("hits", [])
    if not hits:
        return False
    random.shuffle(hits)
    for hit in hits[:3]:
        vids = hit.get("videos", {})
        for quality in ("medium", "large", "small"):
            url = vids.get(quality, {}).get("url")
            if url and download_file(url, dest):
                return True
    return False


def fetch_pexels_photo(keyword: str, dest: Path) -> bool:
    api_key = os.getenv("PEXELS_API_KEY", "").strip()
    if not api_key:
        return False
    resp = http_request_with_retry(
        "GET",
        "https://api.pexels.com/v1/search",
        headers={"Authorization": api_key},
        params={"query": keyword, "orientation": "portrait", "per_page": 8},
    )
    if not resp or resp.status_code != 200:
        return False
    photos = resp.json().get("photos", [])
    if not photos:
        return False
    photo = random.choice(photos[:5])
    url = photo.get("src", {}).get("large2x") or photo.get("src", {}).get("large")
    return bool(url and download_file(url, dest))


def fetch_pixabay_photo(keyword: str, dest: Path) -> bool:
    api_key = os.getenv("PIXABAY_API_KEY", "").strip()
    if not api_key:
        return False
    resp = http_request_with_retry(
        "GET",
        "https://pixabay.com/api/",
        params={"key": api_key, "q": keyword, "image_type": "photo", "per_page": 8, "safesearch": "true"},
    )
    if not resp or resp.status_code != 200:
        return False
    hits = resp.json().get("hits", [])
    if not hits:
        return False
    hit = random.choice(hits[:5])
    url = hit.get("largeImageURL") or hit.get("webformatURL")
    return bool(url and download_file(url, dest))


def create_procedural_image(dest: Path, scene_idx: int) -> None:
    palettes = [
        ((15, 23, 42), (30, 58, 138)),
        ((24, 24, 27), (88, 28, 135)),
        ((17, 24, 39), (6, 95, 70)),
        ((30, 27, 75), (157, 23, 77)),
        ((12, 10, 9), (120, 53, 15)),
    ]
    c1, c2 = palettes[scene_idx % len(palettes)]
    img = Image.new("RGB", (WIDTH, HEIGHT))
    draw = ImageDraw.Draw(img)
    for y in range(HEIGHT):
        t = y / (HEIGHT - 1)
        r = int(c1[0] * (1 - t) + c2[0] * t)
        g = int(c1[1] * (1 - t) + c2[1] * t)
        b = int(c1[2] * (1 - t) + c2[2] * t)
        draw.line([(0, y), (WIDTH, y)], fill=(r, g, b))
    img.save(dest, "JPEG", quality=92)


def acquire_scene_media(keyword: str, work_dir: Path, scene_idx: int) -> Tuple[Path, str]:
    vid_path = work_dir / f"scene_{scene_idx}_raw.mp4"
    img_path = work_dir / f"scene_{scene_idx}_raw.jpg"

    if fetch_pexels_video(keyword, vid_path):
        log.info("Scene %d media: Pexels Video (%s)", scene_idx, keyword)
        return vid_path, "video"
    if fetch_pixabay_video(keyword, vid_path):
        log.info("Scene %d media: Pixabay Video (%s)", scene_idx, keyword)
        return vid_path, "video"
    if fetch_pexels_photo(keyword, img_path):
        log.info("Scene %d media: Pexels Photo + Ken Burns (%s)", scene_idx, keyword)
        return img_path, "image"
    if fetch_pixabay_photo(keyword, img_path):
        log.info("Scene %d media: Pixabay Photo + Ken Burns (%s)", scene_idx, keyword)
        return img_path, "image"

    log.warning("Scene %d media: Procedural fallback (%s)", scene_idx, keyword)
    create_procedural_image(img_path, scene_idx)
    return img_path, "image"


def render_caption_overlay(text: str, out_png: Path) -> None:
    overlay = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = find_bold_font(62)

    words = text.split()
    lines: List[str] = []
    current = ""
    for w in words:
        test = f"{current} {w}".strip()
        bbox = draw.textbbox((0, 0), test, font=font)
        if bbox[2] - bbox[0] <= 880:
            current = test
        else:
            if current:
                lines.append(current)
            current = w
    if current:
        lines.append(current)

    line_height = 82
    total_h = len(lines) * line_height
    start_y = int(HEIGHT * 0.68) - total_h // 2

    pad_x, pad_y = 36, 24
    max_line_w = max((draw.textbbox((0, 0), ln, font=font)[2] for ln in lines), default=200)
    box_left = (WIDTH - max_line_w) // 2 - pad_x
    box_right = (WIDTH + max_line_w) // 2 + pad_x
    box_top = start_y - pad_y
    box_bottom = start_y + total_h + pad_y - 10
    draw.rounded_rectangle([box_left, box_top, box_right, box_bottom], radius=26, fill=(10, 12, 18, 175))

    for idx, line in enumerate(lines):
        bbox = draw.textbbox((0, 0), line, font=font)
        lw = bbox[2] - bbox[0]
        x = (WIDTH - lw) // 2
        y = start_y + idx * line_height
        draw.text((x, y), line, font=font, fill=(255, 255, 255, 255), stroke_width=4, stroke_fill=(0, 0, 0, 230))

    overlay.save(out_png, "PNG")


def render_scene_clip(asset: SceneAsset, work_dir: Path, scene_idx: int) -> Optional[Path]:
    caption_png = work_dir / f"caption_{scene_idx}.png"
    render_caption_overlay(asset.text, caption_png)
    out_clip = work_dir / f"scene_{scene_idx}_final.mp4"
    dur = asset.duration + 0.25

    if asset.media_type == "video":
        filter_complex = (
            f"[0:v]scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
            f"crop={WIDTH}:{HEIGHT},setsar=1,fps={FPS},"
            f"eq=brightness=-0.04:contrast=1.06[bg];"
            f"[bg][1:v]overlay=0:0:shortest=1[v]"
        )
        cmd = [
            "ffmpeg", "-y",
            "-stream_loop", "-1", "-i", str(asset.media_path),
            "-loop", "1", "-i", str(caption_png),
            "-i", str(asset.audio_path),
            "-filter_complex", filter_complex,
            "-map", "[v]", "-map", "2:a",
            "-t", f"{dur:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
            str(out_clip),
        ]
    else:
        frames = max(30, int(dur * FPS))
        zoom_dir = "min(zoom+0.0012,1.18)" if scene_idx % 2 == 0 else "if(lte(zoom,1.0),1.18,max(1.0,zoom-0.0012))"
        filter_complex = (
            f"[0:v]scale=1440:2560:force_original_aspect_ratio=increase,"
            f"crop=1440:2560,setsar=1,"
            f"zoompan=z='{zoom_dir}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS},"
            f"eq=brightness=-0.03:contrast=1.05[bg];"
            f"[bg][1:v]overlay=0:0:shortest=1[v]"
        )
        cmd = [
            "ffmpeg", "-y",
            "-i", str(asset.media_path),
            "-loop", "1", "-i", str(caption_png),]
       
