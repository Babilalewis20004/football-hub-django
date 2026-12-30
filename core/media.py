"""Uploaded-image validation and re-encoding (TM-22).

Every user-supplied image (avatars, post featured images) goes through
`process_image()` before it is stored. Models declare such a field as
UploadedImageField, whose form field does it, so the site's forms and the
Django admin cannot differ:

* size: at most IMAGE_UPLOAD_MAX_BYTES, checked before decoding;
* format: must be JPEG, PNG or WebP (GIF is accepted and stored as a
  single-frame PNG). Pillow is given only those four decoders, so a file of
  any other kind is never parsed. The file name, extension and the browser's
  Content-Type are ignored: only the decoded content counts;
* dimensions: each side at most IMAGE_UPLOAD_MAX_DIMENSION and the pixel
  count at most IMAGE_UPLOAD_MAX_PIXELS. Pillow's decompression-bomb guard
  is raised to an error, so a small file that expands to a huge bitmap is
  refused before it is decoded;
* the image is re-encoded from its pixels: EXIF (GPS position, camera
  serials), ICC profiles, XMP and text chunks, comments and anything appended
  after the image data are dropped; orientation is applied first so photos
  keep looking right, and EXIF that is damaged does not matter;
* it is stored under a random name with the extension of its real format;
* one image at a time: a large one takes 130 MB of memory and up to five
  seconds, and a few at once were enough to exhaust the web container.
"""
import io
import threading
import uuid
import warnings

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import models
from PIL import ExifTags, Image, UnidentifiedImageError

ALLOWED_FORMATS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}
CONVERTED_FORMATS = {"GIF": "PNG", "MPO": "JPEG"}
# The decoders an upload may reach. MPO (several JPEGs in one file, from some
# cameras) is opened by the JPEG one.
DECODERS = ("JPEG", "PNG", "WEBP", "GIF")
# What makes a picture upright, by its EXIF orientation. 1 is upright.
TURNS = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}
# Also keeps apart what _re_encoded() sets for the whole process: Pillow's
# pixel limit and the warnings filter.
_ONE_AT_A_TIME = threading.Lock()
WAIT_SECONDS = 20


def _limits():
    return (
        int(getattr(settings, "IMAGE_UPLOAD_MAX_BYTES", 5 * 1024 * 1024)),
        int(getattr(settings, "IMAGE_UPLOAD_MAX_DIMENSION", 4096)),
        int(getattr(settings, "IMAGE_UPLOAD_MAX_PIXELS", 16_000_000)),
    )


def _upright(image):
    """ImageOps.exif_transpose() without its second half: that writes the EXIF
    block anew, which fails in many ways on a damaged one, and none of it is
    kept here. If not even the orientation can be read, the picture stays as
    it is."""
    try:
        turn = TURNS.get(image.getexif().get(ExifTags.Base.Orientation))
    except Exception:  # noqa: BLE001 - no fixed list of errors for damaged EXIF
        turn = None
    return image.copy() if turn is None else image.transpose(turn)


def process_image(upload, *, prefix="img"):
    """Return a ContentFile with the cleaned image, or raise ValidationError."""
    max_bytes = _limits()[0]
    if upload.size is None or upload.size > max_bytes:
        raise ValidationError(
            f"Images must be {max_bytes // (1024 * 1024)} MB or smaller.", code="image_too_large",
        )
    upload.seek(0)
    data = upload.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValidationError("Image too large.", code="image_too_large")

    if not _ONE_AT_A_TIME.acquire(timeout=WAIT_SECONDS):
        raise ValidationError("Other images are being processed. Please try again in a moment.", code="image_busy")
    try:
        return _re_encoded(data, prefix)
    finally:
        _ONE_AT_A_TIME.release()


def _re_encoded(data, prefix):
    _, max_side, max_pixels = _limits()
    previous_limit = Image.MAX_IMAGE_PIXELS
    try:
        Image.MAX_IMAGE_PIXELS = max_pixels
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            try:
                probe = Image.open(io.BytesIO(data), formats=DECODERS)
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
                image = Image.open(io.BytesIO(data), formats=DECODERS)
                image.seek(0)
                image.load()
                image = _upright(image)
            except Exception as exc:  # noqa: BLE001 - nor for damaged pixels
                raise ValidationError("Upload a valid image.", code="invalid_image") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = previous_limit

    # Pillow copies some of this into the new file by itself: a JPEG's comment,
    # a PNG's ICC profile. Transparency is part of the picture.
    image.info = {k: v for k, v in image.info.items() if k == "transparency"}

    target = CONVERTED_FORMATS.get(source_format, source_format)
    out = io.BytesIO()
    if target == "JPEG":
        if image.mode not in ("RGB", "L"):
            image = image.convert("RGB")
        image.save(out, format="JPEG", quality=85, optimize=True)
    elif target == "PNG":
        if image.mode not in ("RGB", "RGBA", "L", "LA", "P"):
            image = image.convert("RGBA")
        # Not optimize=True: that saves next to nothing, and a picture of
        # random dots in two colours took more than 45 seconds with it.
        image.save(out, format="PNG")
    else:
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA" if "A" in image.mode else "RGB")
        image.save(out, format="WEBP", quality=85)
    name = f"{prefix}-{uuid.uuid4().hex}.{ALLOWED_FORMATS[target]}"
    return ContentFile(out.getvalue(), name=name)


class ProcessedImageFormField(forms.ImageField):
    """Runs process_image() on a new upload. Django's own check is left out:
    it opens the file with every decoder Pillow has."""

    def __init__(self, *, prefix="img", **kwargs):
        self.prefix = prefix
        super().__init__(**kwargs)

    def to_python(self, data):
        upload = forms.FileField.to_python(self, data)
        return None if upload is None else process_image(upload, prefix=self.prefix)


class UploadedImageField(models.ImageField):
    """An ImageField whose every form - a ModelForm, the admin - processes
    uploads. `prefix` starts the stored file's name."""

    def __init__(self, *args, prefix="img", **kwargs):
        self.prefix = prefix
        super().__init__(*args, **kwargs)

    def deconstruct(self):
        # The column and the files are those of Django's own field.
        name, _, args, kwargs = super().deconstruct()
        return name, "django.db.models.ImageField", args, kwargs

    def formfield(self, **kwargs):
        return super().formfield(**{"form_class": ProcessedImageFormField, "prefix": self.prefix, **kwargs})
