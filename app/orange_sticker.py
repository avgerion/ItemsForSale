from __future__ import annotations

import base64
import io
import re
from collections import deque

from PIL import Image, ImageOps

from .providers import ProviderError, _tesseract_path


def _sticker_bounds(image: Image.Image) -> tuple[int, int, int, int]:
    preview = image.copy()
    preview.thumbnail((600, 600))
    width, height = preview.size
    pixels = preview.convert("RGB").tobytes()
    best: tuple[int, int, int, int, int] | None = None
    for saturation in (0.90, 0.78):
        mask = bytearray(
            1 if r > 80 and g > 20 and r > g * 1.05 and r - b > r * saturation and g - b > r * 0.12 else 0
            for r, g, b in zip(pixels[::3], pixels[1::3], pixels[2::3])
        )
        for index in range(len(mask)):
            if not mask[index]:
                continue
            mask[index] = 0
            queue = deque([index])
            left = right = index % width
            top = bottom = index // width
            count = 0
            while queue:
                current = queue.popleft()
                x, y = current % width, current // width
                left, right = min(left, x), max(right, x)
                top, bottom = min(top, y), max(bottom, y)
                count += 1
                for neighbor in (
                    current - 1 if x else -1,
                    current + 1 if x + 1 < width else -1,
                    current - width if y else -1,
                    current + width if y + 1 < height else -1,
                ):
                    if neighbor >= 0 and mask[neighbor]:
                        mask[neighbor] = 0
                        queue.append(neighbor)
            component_width, component_height = right - left + 1, bottom - top + 1
            aspect = max(component_width, component_height) / min(component_width, component_height)
            density = count / (component_width * component_height)
            touching_edges = sum((left == 0, right == width - 1, top == 0, bottom == height - 1))
            if (
                count >= width * height * 0.002
                and 1.15 <= aspect <= 2.25
                and density >= 0.20
                and touching_edges < 2
                and (best is None or count > best[0])
            ):
                best = (count, left, top, right + 1, bottom + 1)
        if best is not None:
            break
    if best is None:
        raise ProviderError("No orange sticker was found. Try a closer, well-lit photo or enter the number manually.")
    _, left, top, right, bottom = best
    if min(right - left, bottom - top) < 20:
        raise ProviderError("The orange sticker is too small to scan. Try a closer photo.")
    return (
        max(0, int(left * image.width / width)),
        max(0, int(top * image.height / height)),
        min(image.width, int((right + 1) * image.width / width)),
        min(image.height, int((bottom + 1) * image.height / height)),
    )


def scan_orange_sticker(data: bytes) -> dict:
    tesseract = _tesseract_path()
    warning = ""
    ocr = None
    if tesseract:
        try:
            import pytesseract
        except ImportError:
            warning = "Install pytesseract to enable OCR; enter the number from the crop manually."
        else:
            pytesseract.pytesseract.tesseract_cmd = tesseract
            ocr = pytesseract.image_to_string
    else:
        warning = "Tesseract OCR is unavailable. Install it and set TESSERACT_CMD, or enter the number from the crop manually."
    try:
        with Image.open(io.BytesIO(data)) as original:
            image = ImageOps.exif_transpose(original).convert("RGB")
        sticker = image.crop(_sticker_bounds(image))
        if sticker.height > sticker.width:
            sticker = sticker.transpose(Image.Transpose.ROTATE_90)
        results = []
        for rotation in (0, 180):
            oriented = sticker if rotation == 0 else sticker.transpose(Image.Transpose.ROTATE_180)
            width, height = oriented.size
            crop = oriented.crop((int(width * 0.025), int(height * 0.60), int(width * 0.36), int(height * 0.74)))
            readings: list[str] = []
            if ocr:
                tight_crop = oriented.crop(
                    (int(width * 0.025), int(height * 0.613), int(width * 0.242), int(height * 0.717))
                )
                for region, config in (
                    (crop, "--psm 6 -c tessedit_char_whitelist=0123456789-"),
                    (tight_crop, "--psm 7 -c tessedit_char_whitelist=0123456789"),
                ):
                    enhanced = ImageOps.autocontrast(region.getchannel("R"))
                    enhanced = enhanced.resize((enhanced.width * 4, enhanced.height * 4))
                    text = ocr(enhanced, config=config, timeout=8)
                    match = re.search(r"(?<!\d)\d{8,12}(?!\d)", text)
                    if match and match.group(0) not in readings:
                        readings.append(match.group(0))
            output = io.BytesIO()
            crop.save(output, format="PNG")
            results.append({
                "number": readings[0] if len(readings) == 1 else "",
                "alternatives": readings if len(readings) > 1 else [],
                "crop": base64.b64encode(output.getvalue()).decode("ascii"),
            })
        return {"results": results, "warning": warning}
    except RuntimeError as exc:
        raise ProviderError("Sticker OCR timed out or failed. The staged photo remains available.") from exc
    except (OSError, ValueError) as exc:
        raise ProviderError("Could not read the selected sticker photo.") from exc
