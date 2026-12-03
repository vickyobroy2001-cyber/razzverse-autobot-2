#!/usr/bin/env python3
"""
RAAZVERSE STUDIO V3 — Offline-first animated Shorts creator
===========================================================

Creates original cartoon-style vertical videos without stock-footage APIs:
- Script: Gemini -> Groq/OpenAI-compatible -> built-in story bank
- Visuals: procedural cartoon scenes generated locally with Pillow
- Motion: animated character/scene elements + gentle camera movement
- Voice: Edge-TTS -> gTTS -> silent timed audio
- Captions: burned-in, readable captions + optional SRT sidecar
- Render: FFmpeg, normalized audio, H.264/AAC, 1080x1920 output
- Extras: thumbnail, metadata JSON, optional Make.com webhook

Requirements:
  Python 3.10+
  FFmpeg + FFprobe on PATH
  pip install -r requirements.txt

Examples:
  python bot.py --offline
  python bot.py --topic "self respect" --language hi
  python bot.py --topic "discipline" --language en --voice en-US-AndrewNeural
  python bot.py --offline --no-voice
  python bot.py --offline --style cinematic-cartoon --quality high

This makes animated illustrated videos, not AI-generated full-motion 3D animation.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import random
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import requests
except ImportError:
    requests = None

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    print("Pillow is missing. Run: python -m pip install -r requirements.txt")
    raise

APP = "RAAZVERSE STUDIO"
VERSION = "3.0"
LOG = logging.getLogger("raazverse")
FPS = 24
WIDTH, HEIGHT = 720, 1280
FINAL_WIDTH, FINAL_HEIGHT = 1080, 1920
OUT_DIR = Path("output")
WORK_DIR = Path("work")

VOICE_BY_LANG = {
    "en": "en-US-AndrewNeural",
    "hi": "hi-IN-MadhurNeural",
    "ur": "ur-PK-AsadNeural",
}

STORY_BANK = [
    {
        "title": "Stop Waiting for Motivation",
        "topic": "discipline",
        "scenes": [
            {"text": "Motivation fades, but strong habits keep you moving.", "visual": "sunrise"},
            {"text": "You will not feel ready every single morning.", "visual": "bedroom"},
            {"text": "Start with five minutes, not a perfect plan.", "visual": "clock"},
            {"text": "Small actions repeated daily create powerful results.", "visual": "stairs"},
            {"text": "Keep one promise to yourself today.", "visual": "mountain"},
        ],
    },
    {
        "title": "Your Attention Is Your Real Wealth",
        "topic": "focus",
        "scenes": [
            {"text": "Your attention is more valuable than your time.", "visual": "glowing-light"},
            {"text": "Every notification asks for a piece of it.", "visual": "phone"},
            {"text": "Constant switching makes simple work feel difficult.", "visual": "floating-windows"},
            {"text": "Choose one important task and give it your best.", "visual": "target"},
            {"text": "Protect your focus, and your progress will follow.", "visual": "growing-plant"},
        ],
    },
    {
        "title": "The Quiet Power of Starting Again",
        "topic": "mindset",
        "scenes": [
            {"text": "A difficult day does not define your whole life.", "visual": "rain"},
            {"text": "Pause, breathe, and give yourself permission to restart.", "visual": "restart"},
            {"text": "Learn from the mistake without living inside it.", "visual": "open-book"},
            {"text": "Progress belongs to people who return after setbacks.", "visual": "bridge"},
            {"text": "Take the next small step. That is enough today.", "visual": "path"},
        ],
    },
    {
        "title": "Three Habits That Quietly Waste Your Day",
        "topic": "productivity",
        "scenes": [
            {"text": "Your day can disappear through tiny distractions.", "visual": "hourglass"},
            {"text": "First, checking your phone before making a plan.", "visual": "phone"},
            {"text": "Second, starting many tasks but finishing none.", "visual": "floating-windows"},
            {"text": "Third, saying yes to everything except your priorities.", "visual": "calendar"},
            {"text": "Choose one priority, silence distractions, and finish it.", "visual": "target"},
        ],
    },
    {
        "title": "Never Beg for Basic Respect",
        "topic": "self-respect",
        "scenes": [
            {"text": "You should never have to beg someone to value you.", "visual": "lonely-person"},
            {"text": "Real respect is shown through actions, not promises.", "visual": "broken-chain"},
            {"text": "Stop shrinking yourself to keep someone comfortable.", "visual": "standing-tall"},
            {"text": "Choose peace over the need to prove your worth.", "visual": "calm-sea"},
            {"text": "The right people will never ask you to abandon yourself.", "visual": "sunrise"},
        ],
    },
]


@dataclass
class SceneResult:
    text: str
    image_path: Path
    audio_path: Path
    clip_path: Path
    duration: float


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )


def binary(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise RuntimeError(
            f"'{name}' was not found. Install FFmpeg (which includes ffprobe) "
            "and add it to PATH, then reopen your terminal."
        )
    return found


def run_cmd(args: list[str], timeout: int = 360) -> subprocess.CompletedProcess:
    LOG.debug("Running: %s", subprocess.list2cmdline(args))
    p = subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )
    if p.returncode:
        details = (p.stderr or p.stdout or "No diagnostic output")[-6000:]
        raise RuntimeError(f"Command failed ({p.returncode}): {args[0]}\n{details}")
    return p


def ffprobe_duration(path: Path) -> float:
    p = run_cmd([
        binary("ffprobe"), "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ], timeout=30)
    try:
        return max(0.5, float(p.stdout.strip()))
    except (TypeError, ValueError):
        return 3.5


def load_font(size: int, bold: bool = True):
    names = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    ]
    for name in names:
        if name and Path(name).exists():
            try:
                return ImageFont.truetype(name, size)
            except OSError:
                pass
    return ImageFont.load_default()


def wrap_lines(draw, text: str, fnt, max_width: int) -> list[str]:
    result, current = [], ""
    for word in text.split():
        candidate = (current + " " + word).strip()
        if not current or draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
            current = candidate
        else:
            result.append(current)
            current = word
    if current:
        result.append(current)
    return result


def parse_json_response(raw: str) -> dict | None:
    match = re.search(r"\{[\s\S]*\}", raw)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
        raw_scenes = data.get("scenes")
        if not isinstance(raw_scenes, list):
            return None
        scenes = []
        for item in raw_scenes[:7]:
            if not isinstance(item, dict):
                continue
            txt = str(item.get("text", "")).strip()
            if txt:
                scenes.append({
                    "text": txt[:220],
                    "visual": str(item.get("visual", item.get("keyword", "story"))).strip()[:100],
                })
        if len(scenes) < 3:
            return None
        return {
            "title": str(data.get("title", "A Daily Reminder")).strip()[:90],
            "topic": str(data.get("topic", "mindset")).strip()[:40],
            "scenes": scenes,
        }
    except (json.JSONDecodeError, TypeError, AttributeError):
        return None


def generate_script(topic: str, language: str, offline: bool) -> dict:
    if not offline and requests:
        prompt = (
            f"Write an original, engaging 30-45 second vertical video script in "
            f"{'Hindi' if language == 'hi' else 'Urdu' if language == 'ur' else 'English'} "
            f"about: {topic}. Return only JSON with title, topic and scenes. "
            "Use 5 scenes. Each scene must contain a concise spoken sentence and "
            "a visual field describing a simple drawable cartoon scene. Avoid fake statistics, "
            "medical claims, fabricated quotes and copyrighted song/film dialogue."
        )

        gemini = os.getenv("GEMINI_API_KEY", "").strip()
        if gemini:
            try:
                endpoint = (
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    "gemini-2.5-flash:generateContent"
                )
                r = requests.post(
                    endpoint,
                    params={"key": gemini},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {
                            "responseMimeType": "application/json",
                            "temperature": 0.8,
                        },
                    },
                    timeout=30,
                )
                r.raise_for_status()
                raw = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                parsed = parse_json_response(raw)
                if parsed:
                    LOG.info("Script generated with Gemini.")
                    return parsed
            except Exception as exc:
                LOG.warning("Gemini script generation failed: %s", exc)

        api_key = (
            os.getenv("GROQ_API_KEY", "").strip()
            or os.getenv("OPENAI_API_KEY", "").strip()
        )
        if api_key:
            is_groq = bool(os.getenv("GROQ_API_KEY", "").strip())
            base_url = os.getenv(
                "OPENAI_BASE_URL",
                "https://api.groq.com/openai/v1"
                if is_groq else "https://api.openai.com/v1",
            ).rstrip("/")
            model = os.getenv(
                "OPENAI_MODEL",
                "llama-3.3-70b-versatile" if is_groq else "gpt-4o-mini",
            )
            try:
                r = requests.post(
                    base_url + "/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.8,
                    },
                    timeout=35,
                )
                r.raise_for_status()
                parsed = parse_json_response(
                    r.json()["choices"][0]["message"]["content"]
                )
                if parsed:
                    LOG.info("Script generated with OpenAI-compatible API.")
                    return parsed
            except Exception as exc:
                LOG.warning("LLM script generation failed: %s", exc)

    item = random.choice(STORY_BANK)
    if topic and topic.lower() not in {"random", "auto"}:
        title = (
            item["title"] if len(topic) > 55
            else f"{topic.strip().title()}: {item['title']}"
        )
    else:
        title = item["title"]

    scenes = []
    for s in item["scenes"]:
        text = s["text"]
        if language == "hi":
            pass
        scenes.append({"text": text, "visual": s["visual"]})

    return {
        "title": title[:90],
        "topic": item["topic"],
        "scenes": scenes,
    }


def gradient(size: tuple[int, int], index: int) -> Image.Image:
    palettes = [
        ((9, 17, 39), (36, 78, 126)),
        ((30, 17, 48), (111, 48, 100)),
        ((8, 39, 48), (22, 111, 103)),
        ((40, 23, 32), (145, 72, 49)),
        ((17, 24, 54), (72, 60, 132)),
    ]
    top, bottom = palettes[index % len(palettes)]
    w, h = size
    strip = Image.new("RGB", (1, h))
    strip.putdata([
        tuple(round(top[i] * (1 - y / max(1, h - 1)) + bottom[i] * (y / max(1, h - 1))) for i in range(3))
        for y in range(h)
    ])
    return strip.resize((w, h), Image.Resampling.NEAREST)


def draw_person(
    draw,
    cx: int,
    cy: int,
    scale: float = 1.0,
    shirt=(248, 177, 78),
    phase: float = 0.0,
    pose: str = "stand",
):
    s = scale
    outline = (20, 27, 45)
    skin = (244, 190, 148)
    head_r = int(40 * s)

    draw.ellipse(
        (cx - head_r, cy - 3 * head_r, cx + head_r, cy - head_r),
        fill=skin,
        outline=outline,
        width=max(2, int(4 * s)),
    )
    draw.pieslice(
        (cx - head_r, cy - 3 * head_r - 3, cx + head_r, cy - head_r + 8),
        180, 355, fill=(38, 30, 36),
    )
    draw.ellipse(
        (cx - 13 * s, cy - 2 * head_r, cx - 6 * s, cy - 2 * head_r + 7 * s),
        fill=outline,
    )
    draw.ellipse(
        (cx + 6 * s, cy - 2 * head_r, cx + 13 * s, cy - 2 * head_r + 7 * s),
        fill=outline,
    )
    draw.arc(
        (cx - 13 * s, cy - 1.75 * head_r, cx + 13 * s, cy - 1.35 * head_r),
        5, 175, fill=(125, 63, 54), width=max(2, int(2 * s)),
    )
    draw.rounded_rectangle(
        (cx - 48 * s, cy - head_r + 8 * s, cx + 48 * s, cy + 105 * s),
        radius=int(20 * s), fill=shirt, outline=outline,
        width=max(2, int(4 * s)),
    )

    swing = math.sin(phase) * 28 * s
    if pose == "reach":
        draw.line(
            (cx - 36 * s, cy + 4 * s, cx - 85 * s, cy - 55 * s),
            fill=skin, width=max(7, int(15 * s)),
        )
        draw.line(
            (cx + 36 * s, cy + 4 * s, cx + 85 * s, cy - 55 * s),
            fill=skin, width=max(7, int(15 * s)),
        )
    else:
        draw.line(
            (cx - 36 * s, cy + 5 * s, cx - 72 * s + swing, cy + 75 * s),
            fill=skin, width=max(7, int(15 * s)),
        )
        draw.line(
            (cx + 36 * s, cy + 5 * s, cx + 72 * s - swing, cy + 75 * s),
            fill=skin, width=max(7, int(15 * s)),
        )

    leg_swing = math.sin(phase) * 20 * s
    draw.line(
        (cx - 20 * s, cy + 100 * s, cx - 30 * s + leg_swing, cy + 185 * s),
        fill=outline, width=max(8, int(19 * s)),
    )
    draw.line(
        (cx + 20 * s, cy + 100 * s, cx + 30 * s - leg_swing, cy + 185 * s),
        fill=outline, width=max(8, int(19 * s)),
    )
    draw.line(
        (cx - 30 * s + leg_swing, cy + 185 * s,
         cx - 65 * s + leg_swing, cy + 190 * s),
        fill=(245, 245, 250), width=max(6, int(13 * s)),
    )
    draw.line(
        (cx + 30 * s - leg_swing, cy + 185 * s,
         cx + 65 * s - leg_swing, cy + 190 * s),
        fill=(245, 245, 250), width=max(6, int(13 * s)),
    )


def draw_scene_frame(
    scene: dict,
    idx: int,
    title: str,
    frame_no: int,
    frame_count: int,
    language: str = "en",
) -> Image.Image:
    img = gradient((WIDTH, HEIGHT), idx).convert("RGBA")
    d = ImageDraw.Draw(img, "RGBA")
    progress = frame_no / max(1, frame_count - 1)
    phase = progress * math.pi * 4

    for j in range(22):
        x = int((j * 97 + frame_no * (1 + j % 3) * 2) % WIDTH)
        y = int((j * 173 + frame_no * (2 + j % 2)) % HEIGHT)
        r = 3 + j % 5
        d.ellipse((x - r, y - r, x + r, y + r), fill=(255, 255, 255, 65))

    d.rounded_rectangle(
        (35, 42, WIDTH - 35, 112),
        radius=24, fill=(5, 10, 22, 175),
    )
    d.text(
        (58, 62), "RAAZVERSE  •  STORY STUDIO",
        font=load_font(24), fill=(255, 221, 153, 255),
    )

    v = str(scene.get("visual", "story")).lower()
    cx, cy = WIDTH // 2, 590
    gold = (255, 207, 105)
    navy = (21, 30, 50)

    if any(k in v for k in [
        "sunrise", "mountain", "path", "rain", "sea", "lonely", "standing"
    ]):
        sun_x = int(510 + 18 * math.sin(phase / 2))
        d.ellipse(
            (sun_x - 78, 290, sun_x + 78, 446),
            fill=gold + (245,),
        )
        d.polygon(
            [(0, 760), (170, 510), (350, 760)],
            fill=(38, 82, 105, 255),
        )
        d.polygon(
            [(190, 770), (480, 440), (720, 770)],
            fill=(25, 62, 91, 255),
        )
        draw_person(
            d, 345, 620 + int(4 * math.sin(phase)), 0.72,
            phase=phase, pose="reach" if "standing" in v else "stand",
        )

    elif any(k in v for k in ["phone", "bedroom", "notification"]):
        d.rounded_rectangle(
            (255, 290, 465, 760), radius=35,
            fill=(10, 16, 30, 255),
            outline=(230, 235, 255, 255), width=8,
        )
        d.rounded_rectangle(
            (273, 330, 447, 715), radius=22,
            fill=(65, 100, 150, 255),
        )
        for j in range(3):
            yy = 390 + j * 92
            pulse = int(8 * math.sin(phase + j))
            d.rounded_rectangle(
                (292, yy, 428, yy + 52), radius=13,
                fill=(255, 204 - pulse, 110, 255),
            )
        draw_person(d, 140, 690, 0.48, phase=phase)

    elif any(k in v for k in ["clock", "hourglass"]):
        d.ellipse(
            (190, 330, 530, 670),
            fill=(255, 255, 255, 245),
            outline=gold + (255,), width=12,
        )
        d.text((260, 465), "5:00", font=load_font(75), fill=navy + (255,))
        d.arc(
            (265, 400, 455, 600),
            int(20 + progress * 90), int(165 + progress * 90),
            fill=(255, 172, 75, 255), width=15,
        )

    elif any(k in v for k in ["target", "focus", "glowing-light", "plant"]):
        for r, col in [
            (170, (255, 219, 132, 255)),
            (125, (232, 106, 107, 255)),
            (78, (255, 245, 220, 255)),
        ]:
            d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=col)

        if "plant" in v:
            d.line(
                (cx, cy + 100, cx, cy - 90),
                fill=(43, 125, 76, 255), width=16,
            )
            d.ellipse(
                (cx - 95, cy - 30, cx, cy + 35),
                fill=(72, 175, 102, 255),
            )
            d.ellipse(
                (cx, cy - 100, cx + 95, cy - 30),
                fill=(72, 175, 102, 255),
            )
        else:
            d.line(
                (cx + 190, cy - 210, cx + 25, cy - 25),
                fill=navy + (255,), width=13,
            )
            d.polygon(
                [(cx + 190, cy - 210), (cx + 145, cy - 198),
                 (cx + 178, cy - 170)],
                fill=gold + (255,),
            )

    elif any(k in v for k in ["stairs", "bridge"]):
        for j in range(5):
            x = 65 + j * 118
            y = 790 - j * 83
            d.rectangle(
                (x, y, x + 122, 860),
                fill=(255, 190 - j * 15, 100, 255),
            )
        draw_person(d, 335, 530, 0.62, phase=phase, pose="reach")

    elif any(k in v for k in [
        "restart", "broken-chain", "open-book", "calendar", "floating"
    ]):
        d.rounded_rectangle(
            (160, 330, 560, 760), radius=35,
            fill=(245, 229, 196, 255),
            outline=gold + (255,), width=10,
        )
        d.line((360, 360, 360, 730), fill=(115, 85, 65, 255), width=7)
        for j in range(5):
          yy = 420 + j * 55
            d.line((205, yy, 325, yy), fill=(130, 105, 90, 255), width=6)
            d.line((395, yy, 515, yy), fill=(130, 105, 90, 255), width=6)
        draw_person(d, 355, 840, 0.40, phase=phase)

    else:
        d.ellipse((210, 360, 510, 660), fill=(255, 213, 112, 220))
        draw_person(d, 360, 660, 0.70, phase=phase, pose="reach")

    caption = str(scene.get("text", "")).strip()
    fnt = load_font(38)
    lines = wrap_lines(d, caption, fnt, WIDTH - 100)
    if len(lines) > 4:
        fnt = load_font(32)
        lines = wrap_lines(d, caption, fnt, WIDTH - 100)

    line_h = 51
    box_h = len(lines) * line_h + 48
    top = HEIGHT - box_h - 100

    d.rounded_rectangle(
        (28, top, WIDTH - 28, top + box_h),
        radius=26,
        fill=(4, 8, 17, 224),
        outline=(255, 210, 125, 180),
        width=2,
    )

    yy = top + 22
    for line in lines:
        bb = d.textbbox((0, 0), line, font=fnt)
        xx = (WIDTH - (bb[2] - bb[0])) // 2
        d.text((xx + 2, yy + 3), line, font=fnt, fill=(0, 0, 0, 255))
        d.text((xx, yy), line, font=fnt, fill=(255, 255, 255, 255))
        yy += line_h

    d.text(
        (WIDTH - 82, HEIGHT - 60),
        f"{idx + 1:02d}",
        font=load_font(27),
        fill=(255, 225, 170, 230),
    )
    return img.convert("RGB")


def create_animated_scene(
    scene: dict,
    idx: int,
    title: str,
    folder: Path,
    duration: float,
    quality: str,
) -> Path:
    fps = 18 if quality == "fast" else FPS
    frame_count = max(36, int(duration * fps))
    frames_dir = folder / f"frames_{idx:02d}"
    frames_dir.mkdir(parents=True, exist_ok=True)

    for frame_no in range(frame_count):
        frame = draw_scene_frame(
            scene, idx, title, frame_no, frame_count
        )
        frame.save(
            frames_dir / f"frame_{frame_no:05d}.jpg",
            "JPEG",
            quality=82 if quality == "fast" else 88,
            optimize=True,
        )

    return frames_dir


async def edge_tts_save(
    text: str,
    path: Path,
    voice: str,
    rate: str,
) -> bool:
    try:
        import edge_tts
        await edge_tts.Communicate(
            text, voice, rate=rate
        ).save(str(path))
        return path.exists() and path.stat().st_size > 1000
    except Exception as exc:
        LOG.warning("Edge-TTS unavailable: %s", exc)
        return False


def make_voice(
    text: str,
    path: Path,
    voice: str,
    language: str,
    enabled: bool,
    rate: str,
) -> float:
    if enabled:
        try:
            if asyncio.run(edge_tts_save(text, path, voice, rate)):
                return ffprobe_duration(path)
        except Exception as exc:
            LOG.warning("Edge-TTS failed: %s", exc)

        try:
            from gtts import gTTS
            lang = {"en": "en", "hi": "hi", "ur": "ur"}.get(language, "en")
            gTTS(text=text, lang=lang, slow=False).save(str(path))
            if path.exists() and path.stat().st_size > 1000:
                return ffprobe_duration(path)
        except Exception as exc:
            LOG.warning("gTTS unavailable: %s", exc)

    seconds = max(3.0, min(8.5, len(text.split()) / 2.25))
    run_cmd([
        binary("ffmpeg"), "-y", "-f", "lavfi", "-i",
        "anullsrc=r=44100:cl=stereo",
        "-t", f"{seconds:.2f}",
        "-c:a", "libmp3lame", "-q:a", "5", str(path),
    ])
    return seconds


def create_scene_clip(
    frames_dir: Path,
    audio: Path,
    output: Path,
    duration: float,
    quality: str,
) -> None:
    fps = 18 if quality == "fast" else FPS
    preset = "ultrafast" if quality == "fast" else "veryfast"
    crf = "26" if quality == "fast" else "23"

    run_cmd([
        binary("ffmpeg"), "-y",
        "-framerate", str(fps),
        "-i", str(frames_dir / "frame_%05d.jpg"),
        "-i", str(audio),
        "-vf",
        f"scale={WIDTH}:{HEIGHT}:flags=fast_bilinear,fps={fps},format=yuv420p",
        "-t", f"{duration:.3f}",
        "-c:v", "libx264",
        "-preset", preset,
        "-crf", crf,
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "44100",
        "-ac", "2",
        "-shortest",
        "-movflags", "+faststart",
        str(output),
    ], timeout=300)


def concat_clips(
    clips: list[Path],
    target: Path,
    folder: Path,
) -> None:
    listing = folder / "concat.txt"

    with listing.open("w", encoding="utf-8") as f:
        for clip in clips:
            path = str(clip.resolve()).replace("'", r"'\''")
            f.write(f"file '{path}'\n")

    run_cmd([
        binary("ffmpeg"), "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(listing),
        "-c", "copy",
        "-movflags", "+faststart",
        str(target),
    ], timeout=300)


def make_srt(
    scenes: list[dict],
    durations: list[float],
    path: Path,
) -> None:
    def stamp(seconds: float) -> str:
        ms = int(round(seconds * 1000))
        hh, rem = divmod(ms, 3_600_000)
        mm, rem = divmod(rem, 60_000)
        ss, msec = divmod(rem, 1000)
        return f"{hh:02}:{mm:02}:{ss:02},{msec:03}"

    current = 0.0
    rows = []

    for i, (scene, dur) in enumerate(zip(scenes, durations), 1):
        rows.extend([
            str(i),
            f"{stamp(current)} --> {stamp(current + dur)}",
            scene["text"],
            "",
        ])
        current += dur

    path.write_text("\n".join(rows), encoding="utf-8")


def create_thumbnail(
    scene: dict,
    title: str,
    path: Path,
) -> None:
    img = draw_scene_frame(
        scene, 0, title, 0, 1
    ).resize(
        (FINAL_WIDTH, FINAL_HEIGHT),
        Image.Resampling.LANCZOS,
    )
    img.save(path, "JPEG", quality=92, optimize=True)


def normalize_and_export(
    joined: Path,
    final: Path,
    quality: str,
) -> None:
    preset = "veryfast" if quality == "fast" else "medium"
    crf = "23" if quality == "fast" else "21"

    run_cmd([
        binary("ffmpeg"), "-y",
        "-i", str(joined),
        "-vf",
        f"scale={FINAL_WIDTH}:{FINAL_HEIGHT}:flags=lanczos,fps=30,format=yuv420p",
        "-c:v", "libx264",
        "-preset", preset,
        "-crf", crf,
        "-c:a", "aac",
        "-b:a", "160k",
        "-ar", "44100",
        "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
        "-movflags", "+faststart",
        str(final),
    ], timeout=900)


def send_webhook(video: Path, title: str) -> None:
    url = os.getenv("MAKE_WEBHOOK_URL", "").strip()
    if not url:
        return

    if not requests:
        LOG.warning("requests not installed; webhook skipped.")
        return

    try:
        with video.open("rb") as f:
            r = requests.post(
                url,
                data={"title": title},
                files={"file": (video.name, f, "video/mp4")},
                timeout=240,
            )
        r.raise_for_status()
        LOG.info("Make.com webhook delivered (HTTP %s).", r.status_code)
    except Exception as exc:
        LOG.error(
            "Webhook failed; local video remains available: %s", exc
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=f"{APP} v{VERSION}"
    )

    parser.add_argument(
        "--topic", default="random",
        help="Story topic, or random",
    )
    parser.add_argument(
        "--language", choices=["en", "hi", "ur"], default="en",
        help="Narration language; built-in fallback scripts are English",
    )
    parser.add_argument(
        "--voice", default=None,
        help="Edge-TTS voice name",
    )
    parser.add_argument(
        "--rate", default="+0%",
        help="TTS speed, e.g. +5% or -5%",
    )
    parser.add_argument(
        "--offline", action="store_true",
        help="Use local script bank; no AI API",
    )
    parser.add_argument(
        "--no-voice", action="store_true",
        help="Use silent timed audio",
    )
    parser.add_argument(
        "--quality", choices=["fast", "high"], default="fast",
        help="fast = quicker render; high = higher quality",
    )
    parser.add_argument(
        "--style", default="cinematic-cartoon",
        help="Visual style preset",
    )
    parser.add_argument(
        "--output-dir", default=str(OUT_DIR),
        help="Directory where final video and assets will be saved",
    )
    parser.add_argument(
        "--keep-work", action="store_true",
        help="Keep temporary frames and clips",
    )
    parser.add_argument("--verbose", action="store_true")

    args = parser.parse_args()

    setup_logging(args.verbose)
    binary("ffmpeg")
    binary("ffprobe")

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    WORK_DIR.mkdir(parents=True, exist_ok=True)

    voice = args.voice or VOICE_BY_LANG[args.language]
    stamp = time.strftime("%Y%m%d_%H%M%S")

    work = Path(
        tempfile.mkdtemp(
            prefix="raazverse_v3_",
            dir=str(WORK_DIR),
        )
    )

    try:
        LOG.info(
            "%s v%s — topic: %s",
            APP, VERSION, args.topic,
        )

        script = generate_script(
            args.topic,
            args.language,
            args.offline,
        )

        scenes = script["scenes"]

        if len(scenes) < 3:
            raise RuntimeError(
                "Script must contain at least three scenes."
            )

        clips = []
        durations = []

        for i, scene in enumerate(scenes):
            LOG.info(
                "Scene %d/%d: preparing narration and cartoon animation",
                i + 1, len(scenes),
            )

            audio = work / f"voice_{i:02d}.mp3"

            duration = make_voice(
                scene["text"],
                audio,
                voice,
                args.language,
                enabled=not args.no_voice,
                rate=args.rate,
            )

            duration = min(
                9.5,
                max(3.2, duration + 0.25),
            )

            frames = create_animated_scene(
                scene,
                i,
                script["title"],
                work,
                duration,
                args.quality,
            )

            clip = work / f"scene_{i:02d}.mp4"

            create_scene_clip(
                frames,
                audio,
                clip,
                duration,
                args.quality,
            )

            clips.append(clip)
            durations.append(duration)

        joined = work / "joined.mp4"

        concat_clips(
            clips,
            joined,
            work,
        )

        safe_title = re.sub(
            r"[^A-Za-z0-9_-]+",
            "_",
            script["title"],
        ).strip("_")[:55] or "short"

        final = out_dir / f"{stamp}_{safe_title}.mp4"

        normalize_and_export(
            joined,
            final,
            args.quality,
        )

        srt = final.with_suffix(".srt")
        metadata = final.with_suffix(".json")
        thumbnail = final.with_name(
            final.stem + "_thumbnail.jpg"
        )

        make_srt(
            scenes,
            durations,
            srt,
        )

        create_thumbnail(
            scenes[0],
            script["title"],
            thumbnail,
)
      metadata.write_text(
            json.dumps(
                {
                    "title": script["title"],
                    "topic": script["topic"],
                    "language": args.language,
                    "duration_seconds": round(
                        ffprobe_duration(final), 2
                    ),
                    "resolution": "1080x1920",
                    "fps": 30,
                    "generated_by": f"{APP} {VERSION}",
                    "scenes": scenes,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        if not final.exists() or final.stat().st_size < 50_000:
            raise RuntimeError(
                "Final MP4 failed output validation."
            )

        duration_final = ffprobe_duration(final)

        if duration_final < 8:
            raise RuntimeError(
                f"Output is unexpectedly short ({duration_final:.1f}s)."
            )

        LOG.info(
            "SUCCESS: %s",
            final.resolve(),
        )

        LOG.info(
            "Duration %.1fs | %.2f MB | 1080x1920 | 30 fps",
            duration_final,
            final.stat().st_size / (1024 * 1024),
        )

        LOG.info(
            "Supporting files: %s | %s | %s",
            srt.name,
            thumbnail.name,
            metadata.name,
        )

        send_webhook(
            final,
            script["title"],
        )

        print("\nRAAZVERSE VIDEO READY")
        print(f"MP4:       {final.resolve()}")
        print(f"SUBTITLES: {srt.resolve()}")
        print(f"THUMBNAIL: {thumbnail.resolve()}")
        print(f"METADATA:  {metadata.resolve()}")
        print(f"TITLE:     {script['title']}")

        return 0

    except Exception:
        LOG.exception("Video generation failed.")
        return 1

    finally:
        if args.keep_work:
            LOG.info(
                "Temporary files preserved: %s",
                work.resolve(),
            )
        else:
            shutil.rmtree(
                work,
                ignore_errors=True,
            )


if __name__ == "__main__":
    raise SystemExit(main())
    
