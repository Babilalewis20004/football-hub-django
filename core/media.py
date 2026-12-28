"""Uploaded-image validation and re-encoding (TM-22).

Every user-supplied image (avatars, post featured images) goes through
`process_image()` before it is stored:

* size: at most IMAGE_UPLOAD_MAX_BYTES, checked before decoding;
* format: decoded by Pillow and must be JPEG, PNG or WebP (GIF is accepted
  and stored as a single-frame PNG). The file name, extension and the
  browser's Content-Type are ignored: only the decoded content counts;
* dimensions: each side at most IMAGE_UPLOAD_MAX_DIMENSION and the pixel
  count at most IMAGE_UPLOAD_MAX_PIXELS. Pillow's decompression-bomb guard
  is raised to an error, so a small file that expands to a huge bitmap is
  refused before it is decoded;
* the image is re-encoded from its pixels: EXIF (GPS position, camera
  serials), ICC/XMP text chunks, comments and anything appended after the
  image data are dropped; orientation is applied first so photos keep
  looking right;
* it is stored under a random name with the extension of its real format.
"""
import io
import uuid
import warnings

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import UploadedFile
from PIL import Image, ImageOps, UnidentifiedImageError

ALLOWED_FORMATS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}
CONVERTED_FORMATS = {"GIF": "PNG", "MPO": "JPEG"}


def _limits():
    return (
        int(getattr(settings, "IMAGE_UPLOAD_MAX_BYTES", 5 * 1024 * 1024)),
        int(getattr(settings, "IMAGE_UPLOAD_MAX_DIMENSION", 4096)),
        int(getattr(settings, "IMAGE_UPLOAD_MAX_PIXELS", 16_000_000)),
    )


def is_new_upload(value):
    return isinstance(value, UploadedFile)


def process_image(upload, *, prefix="img"):
    """Return a ContentFile with the cleaned image, or raise ValidationError."""
    max_bytes, max_side, max_pixels = _limits()
    if upload.size is None or upload.size > max_bytes:
        raise ValidationError(
            f"Images must be {max_bytes // (1024 * 1024)} MB or smaller.", code="image_too_large",
        )
    upload.seek(0)
    data = upload.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValidationError("Image too large.", code="image_too_large")

    previous_limit = Image.MAX_IMAGE_PIXELS
    try:
        Image.MAX_IMAGE_PIXELS = max_pixels
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            try:
                probe = Image.open(io.BytesIO(data))
                source_format = probe.format
                width, height = probe.size
                probe.verify()  # structure check; the probe is unusable afterwards
            except (UnidentifiedImageError, Image.DecompressionBombError,
                    Image.DecompressionBombWarning, OSError, SyntaxError, ValueError) as exc:
                raise ValidationError("Upload a valid JPEG, PNG or WebP image.", code="invalid_image") from exc

            if source_format not in ALLOWED_FORMATS and source_format not in CONVERTED_FORMATS:
                raise ValidationError("Upload a JPEG, PNG or WebP image.", code="image_format")
            if width < 1 or height < 1 or width > max_side or height > max_side or width * height > max_pixels:
                raise ValidationError(
                    f"Images must be at most {max_side}×{max_side} pixels.", code="image_dimensions",
                )
            try:
                image = Image.open(io.BytesIO(data))
                image.seek(0)
                image.load()
                image = ImageOps.exif_transpose(image)
            except (Image.DecompressionBombError, Image.DecompressionBombWarning, OSError, ValueError) as exc:
                raise ValidationError("Upload a valid image.", code="invalid_image") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = previous_limit

    target = CONVERTED_FORMATS.get(source_format, source_format)
    out = io.BytesIO()
    if target == "JPEG":
        if image.mode not in ("RGB", "L"):
            image = image.convert("RGB")
        image.save(out, format="JPEG", quality=85, optimize=True)
    elif target == "PNG":
        if image.mode not in ("RGB", "RGBA", "L", "LA", "P"):
            image = image.convert("RGBA")
        image.save(out, format="PNG", optimize=True)
    else:
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA" if "A" in image.mode else "RGB")
        image.save(out, format="WEBP", quality=85)
    name = f"{prefix}-{uuid.uuid4().hex}.{ALLOWED_FORMATS[target]}"
    return ContentFile(out.getvalue(), name=name)


def clean_image_field(value, *, prefix):
    """For a form's clean_<field>: process a new upload, keep an existing
    file (or a cleared field) unchanged."""
    if value and is_new_upload(value):
        return process_image(value, prefix=prefix)
    return value
