"""Placeholder media for the dev data set, generated on demand (Pillow + ffmpeg).

File ids follow ``<kind>-<key>[-<w>x<h>].<ext>`` and are generated the first time Telegram's
"file download" asks for them, so the seed only has to invent consistent ids.
"""

import colorsys
import hashlib
import json
import re
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from dev.env import DATA

MEDIA = DATA / "media"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
MIME = {
    "jpg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "mp4": "video/mp4",
    "webm": "video/webm",
    "ogg": "audio/ogg",
    "mp3": "audio/mpeg",
    "pdf": "application/pdf",
    "txt": "text/plain",
    "zip": "application/zip",
}


def _hue(key: str) -> float:
    return (int(hashlib.sha1(key.encode()).hexdigest()[:6], 16) % 360) / 360


def _rgb(h: float, s: float, v: float) -> tuple[int, int, int]:
    r, g, b = colorsys.hsv_to_rgb(h % 1, s, v)
    return int(r * 255), int(g * 255), int(b * 255)


def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONT, size)


def _gradient(w: int, h: int, hue: float) -> Image.Image:
    img = Image.new("RGB", (w, h))
    px = img.load()
    assert px is not None
    top, bottom = _rgb(hue, 0.55, 0.95), _rgb(hue + 0.12, 0.75, 0.6)
    for y in range(h):
        t = y / max(h - 1, 1)
        row = tuple(int(top[i] * (1 - t) + bottom[i] * t) for i in range(3))
        for x in range(w):
            px[x, y] = row
    return img


def _label(img: Image.Image, text: str, size: int | None = None) -> None:
    draw = ImageDraw.Draw(img)
    font = _font(size or max(10, img.width // 12))
    box = draw.textbbox((0, 0), text, font=font)
    pos = ((img.width - (box[2] - box[0])) / 2, (img.height - (box[3] - box[1])) / 2)
    draw.text(pos, text, font=font, fill=(255, 255, 255))


def _initials(key: str) -> str:
    """Initials of the chat or user whose numeric id is ``key`` (from the seeded world)."""
    world = DATA / "world.json"
    if world.exists() and key.isdigit():
        data = json.loads(world.read_text())
        for table in ("chats", "users"):
            for ident in (
                key,
                f"-{key}",
                f"-100{key[4:]}" if key.startswith("100") else key,
            ):
                entry = data[table].get(ident)
                if entry:
                    name = entry.get("title") or " ".join(
                        p
                        for p in (entry.get("first_name"), entry.get("last_name"))
                        if p
                    )
                    return "".join(w[0] for w in name.split()[:2]).upper()

    return key[:2].upper()


def _ffmpeg(*args: str) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", *args],
        check=True,
        stdin=subprocess.DEVNULL,
    )


def _make(path: Path, kind: str, key: str, w: int, h: int, ext: str) -> None:
    hue = _hue(key)
    if kind in ("photo", "thumb"):
        img = _gradient(w, h, hue)
        _label(img, f"{key}  {w}x{h}")
        img.save(path, quality=85)
    elif kind == "sticker":
        img = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.ellipse((16, 16, 496, 496), fill=_rgb(hue, 0.6, 0.95) + (255,))
        _label(img, key[:2].upper(), 220)
        img.save(path, "WEBP")
    elif kind in ("avatar", "avatarbig"):
        img = _gradient(160, 160, hue)
        _label(img, _initials(key), 64)
        img.save(path, quality=90)
    elif kind in ("video", "anim", "vnote"):
        seconds = 6 if kind == "video" else 3
        size = f"{w}x{h}"
        src = f"testsrc2=size={size}:rate=24:duration={seconds}"
        args = ["-f", "lavfi", "-i", src]
        if kind == "video":
            args += [
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={300 + int(hue * 500)}:duration={seconds}",
            ]
        args += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
        args += ["-c:a", "aac", "-shortest"] if kind == "video" else ["-an"]
        _ffmpeg(*args, str(path))
    elif kind in ("voice", "audio"):
        seconds = 7 if kind == "voice" else 30
        codec = ["-c:a", "libopus"] if ext == "ogg" else ["-c:a", "libmp3lame"]
        _ffmpeg(
            "-f", "lavfi", "-i", f"sine=frequency={220 + int(hue * 600)}:duration={seconds}",
            *codec, str(path),
        )  # fmt: skip
    elif kind == "doc":
        if ext == "pdf":
            body = f"BT /F1 24 Tf 72 700 Td ({key} - dev document) Tj ET"
            objs = [
                "<< /Type /Catalog /Pages 2 0 R >>",
                "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                (
                    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
                    " /Resources << /Font << /F1 5 0 R >> >> >>"
                ),
                f"<< /Length {len(body)} >>\nstream\n{body}\nendstream",
                "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            ]
            out = "%PDF-1.4\n"
            for i, obj in enumerate(objs, 1):
                out += f"{i} 0 obj\n{obj}\nendobj\n"
            out += "trailer\n<< /Root 1 0 R >>\n%%EOF\n"
            path.write_bytes(out.encode())
        else:
            path.write_text(f"{key}\n" + "dev placeholder\n" * 50)
    else:
        raise KeyError(kind)


PATTERN = re.compile(
    r"^(?P<kind>[a-z]+)-(?P<key>[A-Za-z0-9_]+?)(?:-(?P<w>\d+)x(?P<h>\d+))?\.(?P<ext>[a-z0-9]+)$"
)


def mime_of(file_id: str) -> str:
    return MIME.get(file_id.rsplit(".", 1)[-1], "application/octet-stream")


def ensure(file_id: str) -> Path | None:
    """Path of the (generated) file for ``file_id``; None when the id is unknown."""
    found = PATTERN.match(file_id)
    if not found:
        return None

    MEDIA.mkdir(parents=True, exist_ok=True)
    path = MEDIA / file_id
    if not path.exists():
        w, h = int(found["w"] or 640), int(found["h"] or 480)
        _make(path, found["kind"], found["key"], w, h, found["ext"])

    return path
