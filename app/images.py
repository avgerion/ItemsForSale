import io

from fastapi import HTTPException, UploadFile
from PIL import Image, UnidentifiedImageError


async def read_valid_image(file: UploadFile) -> bytes:
    payload = await file.read(10 * 1024 * 1024 + 1)
    if not payload:
        raise HTTPException(status_code=422, detail="The uploaded image is empty")
    if len(payload) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Image exceeds the 10 MB limit")
    if file.content_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise HTTPException(status_code=415, detail="Upload a JPEG, PNG, or WebP image")
    try:
        with Image.open(io.BytesIO(payload)) as image:
            if image.width * image.height > 40_000_000:
                raise HTTPException(status_code=413, detail="Image dimensions exceed the supported limit")
            image.verify()
    except (UnidentifiedImageError, OSError) as exc:
        raise HTTPException(status_code=415, detail="The upload is not a valid image") from exc
    return payload
