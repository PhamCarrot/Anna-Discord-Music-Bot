import asyncio
import io
from pathlib import Path

import aiohttp
from PIL import Image, ImageDraw, ImageFont, ImageOps

from bot.models import SourceKind, TrackReference

FONT_CANDIDATES = [
    "assets/fonts/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
]
SOURCE_LABELS = {SourceKind.YOUTUBE: "YouTube", SourceKind.SOUNDCLOUD: "SoundCloud"}
SOURCE_COLOURS = {SourceKind.YOUTUBE: (130, 216, 195), SourceKind.SOUNDCLOUD: (255, 161, 117)}


def _fit_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, width: int) -> str:
    text = " ".join(text.split())[:260]
    if draw.textlength(text, font=font) <= width:
        return text
    while draw.textlength(f"{text}…", font=font) > width:
        text = text[:-1]
    return f"{text.rstrip()}…"


class BannerRenderer:
    def __init__(self, session: aiohttp.ClientSession | None = None, font_path: str | None = None):
        self.session = session
        self.font_path = font_path
        self._render_lock = asyncio.Lock()

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()

    async def render(self, track: TrackReference, requested_by: str = "") -> bytes:
        artwork = await self._download_artwork(track.artwork_url)
        async with self._render_lock:
            return await asyncio.to_thread(self.render_sync, track, artwork, requested_by)

    async def _download_artwork(self, url: str | None) -> bytes | None:
        if not url or self.session is None or self.session.closed:
            return None
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=6)) as response:
                if response.status != 200 or int(response.headers.get("Content-Length", "0") or 0) > 3_000_000:
                    return None
                data = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    data.extend(chunk)
                    if len(data) > 3_000_000:
                        return None
                return bytes(data)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return None

    def _font(self, size: int, bold: bool = False) -> ImageFont.ImageFont:
        candidates = [self.font_path] if self.font_path else FONT_CANDIDATES
        for candidate in candidates:
            if candidate and Path(candidate).exists():
                try:
                    return ImageFont.truetype(candidate, size=size)
                except OSError:
                    continue
        return ImageFont.load_default(size=size)

    def render_sync(self, track: TrackReference, artwork: bytes | None, requested_by: str = "") -> bytes:
        width, height = 1040, 286
        accent = SOURCE_COLOURS.get(track.source, (130, 216, 195))
        image = Image.new("RGB", (width, height), (20, 26, 34))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((8, 8, width - 9, height - 9), radius=22, outline=(56, 70, 80), width=2)
        draw.rounded_rectangle((26, 29, 254, 257), radius=16, fill=(37, 48, 58), outline=accent, width=2)
        draw.rounded_rectangle((284, 42, 332, 47), radius=2, fill=accent)
        if artwork:
            try:
                with Image.open(io.BytesIO(artwork)) as original:
                    cover = ImageOps.fit(ImageOps.exif_transpose(original).convert("RGB"), (216, 216))
                mask = Image.new("L", cover.size, 0)
                ImageDraw.Draw(mask).rounded_rectangle((0, 0, 215, 215), radius=12, fill=255)
                image.paste(cover, (32, 35), mask)
            except (OSError, ValueError, Image.DecompressionBombError):
                artwork = None
        if not artwork:
            draw.text((140, 139), "♪", font=self._font(82), fill=accent, anchor="mm")
        title_font = self._font(46, True)
        artist_font = self._font(32)
        small_font = self._font(27)
        title = _fit_text(draw, track.title, title_font, 720) or "Unknown track"
        artist = _fit_text(draw, track.artist, artist_font, 720) or "Unknown artist"
        draw.text((284, 66), title, font=title_font, fill=(244, 247, 248))
        draw.text((284, 135), artist, font=artist_font, fill=(191, 203, 209))
        source_label = SOURCE_LABELS.get(track.source, track.source.value.replace("_", " ").title())
        duration = "Unknown duration"
        if track.duration_seconds is not None:
            minutes, seconds = divmod(track.duration_seconds, 60)
            duration = f"{minutes}:{seconds:02d}"
        details = f"{source_label}  ·  {duration}"
        if requested_by:
            details += f"  ·  Requested by {requested_by}"
        draw.text((284, 208), _fit_text(draw, details, small_font, 720), font=small_font, fill=accent)
        output = io.BytesIO()
        image.save(output, format="PNG", optimize=True)
        return output.getvalue()
