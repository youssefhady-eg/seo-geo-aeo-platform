"""Downloads existing Site Brain product/brand images (no AI image gen) and converts to WebP."""

from io import BytesIO
import httpx
from PIL import Image


def fetch_and_convert_webp(
    image_url: str,
    max_width: int = 1200,
    quality: int = 82,
) -> tuple[bytes, int, int]:
    """Fetches an existing image URL, resizes if wider than max_width, and encodes as WebP."""
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        resp = client.get(image_url)
        resp.raise_for_status()
        raw_bytes = resp.content

    with Image.open(BytesIO(raw_bytes)) as img:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            converted = img.convert("RGBA")
        else:
            converted = img.convert("RGB")

        if converted.width > max_width:
            ratio = max_width / float(converted.width)
            new_height = int(float(converted.height) * ratio)
            converted = converted.resize((max_width, new_height), Image.Resampling.LANCZOS)

        out = BytesIO()
        converted.save(out, format="WEBP", quality=quality, method=6)
        return out.getvalue(), converted.width, converted.height