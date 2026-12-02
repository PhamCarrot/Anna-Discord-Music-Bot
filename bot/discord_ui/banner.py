import asyncio
import io
import textwrap
from pathlib import Path

import aiohttp
from PIL import Image, ImageDraw, ImageFont, ImageOps

from bot.models import TrackReference

FONT_CANDIDATES = [
    "assets/fonts/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
]


class BannerRenderer:
    def __init__(self, session: aiohttp.ClientSession | None = None, font_path: str | None = None):
        self.session = session
        self.font_path = font_path
        self._render_lock = asyncio.Lock()

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()

    async def render(self, track: TrackReference) -> bytes:
        artwork = await self._download_artwork(track.artwork_url)
        async with self._render_lock:
            return await asyncio.to_thread(self.render_sync, track, artwork)

    async def _download_artwork(self, url: str | None) -> bytes | None:
        if not url or self.session is None or self.session.closed:
            return None
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=6)) as response:
                if response.status != 200 or int(response.headers.get("Content-Length", "0") or 0) > 3_000_000:
                    return None
                data = await response.content.read(3_000_001)
                if len(data) > 3_000_000:
                    return None
                return data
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

    def render_sync(self, track: TrackReference, artwork: bytes | None) -> bytes:
        width, height = 960, 360
        image = Image.new("RGB", (width, height), (18, 20, 28))
        draw = ImageDraw.Draw(image)
        for x in range(width):
            shade = int(24 + 28 * x / width)
            draw.line((x, 0, x, height), fill=(shade // 2, shade // 2 + 8, shade + 20))
        cover_box = (42, 42, 318, 318)
        if artwork:
            try:
                cover = Image.open(io.BytesIO(artwork)).convert("RGB")
                cover = ImageOps.fit(cover, (276, 276), method=Image.Resampling.LANCZOS)
                mask = Image.new("L", (276, 276), 0)
                mask_draw = ImageDraw.Draw(mask)
                mask_draw.rounded_rectangle((0, 0, 276, 276), radius=28, fill=255)
                image.paste(cover, (42, 42), mask)
            except (OSError, ValueError):
                artwork = None
        if not artwork:
            draw.rounded_rectangle(cover_box, radius=28, fill=(42, 48, 64), outline=(95, 105, 130), width=2)
            draw.text((180, 170), "♪", font=self._font(96), fill=(150, 160, 190), anchor="mm")
        title_font = self._font(48, True)
        artist_font = self._font(32)
        small_font = self._font(24)
        title_lines = textwrap.wrap(track.title, width=28, max_lines=2, placeholder="…") or ["Unknown track"]
        y = 78
        for line in title_lines:
            draw.text((370, y), line, font=title_font, fill=(245, 247, 252))
            y += 58
        draw.text((370, y + 10), track.artist, font=artist_font, fill=(188, 196, 214))
        draw.text((370, 292), "SoundCloud", font=small_font, fill=(255, 119, 66))
        output = io.BytesIO()
        image.save(output, format="PNG", optimize=True)
        return output.getvalue()
