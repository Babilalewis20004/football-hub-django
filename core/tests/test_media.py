"""Consolidated brief C / TM-22: uploaded images are validated by their
decoded content and re-encoded before storage (core.media)."""
import io

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from PIL import Image

from core import media


def image_bytes(fmt, size=(8, 6), mode="RGB", **save_kwargs):
    out = io.BytesIO()
    Image.new(mode, size, "red" if mode != "1" else 1).save(out, format=fmt, **save_kwargs)
    return out.getvalue()


def upload(data, name="photo.png", content_type="image/png"):
    return SimpleUploadedFile(name, data, content_type=content_type)


def decoded(content_file):
    return Image.open(io.BytesIO(content_file.read()))


class ProcessImageTests(SimpleTestCase):
    def test_png_is_re_encoded_under_a_random_name(self):
        first = media.process_image(upload(image_bytes("PNG")), prefix="avatar")
        second = media.process_image(upload(image_bytes("PNG")), prefix="avatar")
        self.assertRegex(first.name, r"^avatar-[0-9a-f]{32}\.png$")
        self.assertNotEqual(first.name, second.name)
        self.assertEqual(decoded(first).format, "PNG")

    def test_name_and_content_type_are_ignored(self):
        # A PNG sent as photo.jpg / image/jpeg is stored as what it really is.
        result = media.process_image(upload(image_bytes("PNG"), "photo.jpg", "image/jpeg"), prefix="img")
        self.assertTrue(result.name.endswith(".png"))

    def test_exif_metadata_is_dropped(self):
        exif = Image.Exif()
        exif[0x010F] = "SecretCam"            # Make
        exif[0x8825] = {2: (51.0, 30.0, 0.0)}  # GPS IFD: latitude
        data = image_bytes("JPEG", exif=exif.tobytes())
        self.assertIn(b"SecretCam", data)
        result = media.process_image(upload(data, "p.jpg", "image/jpeg"), prefix="img")
        raw = result.read()
        self.assertNotIn(b"SecretCam", raw)
        self.assertEqual(len(Image.open(io.BytesIO(raw)).getexif()), 0)

    def test_data_appended_after_the_image_is_dropped(self):
        data = image_bytes("PNG") + b"<script>alert(1)</script>"
        result = media.process_image(upload(data), prefix="img")
        self.assertNotIn(b"<script>", result.read())

    def test_gif_is_stored_as_png(self):
        result = media.process_image(upload(image_bytes("GIF", mode="P"), "a.gif", "image/gif"), prefix="img")
        self.assertTrue(result.name.endswith(".png"))
        self.assertEqual(decoded(result).format, "PNG")

    def test_webp_is_kept_as_webp(self):
        result = media.process_image(upload(image_bytes("WEBP"), "a.webp", "image/webp"), prefix="img")
        self.assertTrue(result.name.endswith(".webp"))

    def test_not_an_image_is_refused(self):
        with self.assertRaises(ValidationError) as ctx:
            media.process_image(upload(b"<svg onload=alert(1)>", "x.png"), prefix="img")
        self.assertEqual(ctx.exception.code, "invalid_image")

    def test_disallowed_format_is_refused(self):
        # TIFF can carry mode-I images (the unfixed Pillow ImageMath advisory
        # needs one) and is never accepted.
        with self.assertRaises(ValidationError) as ctx:
            media.process_image(upload(image_bytes("TIFF"), "x.tif", "image/tiff"), prefix="img")
        self.assertEqual(ctx.exception.code, "image_format")

    @override_settings(IMAGE_UPLOAD_MAX_BYTES=1024)
    def test_too_many_bytes_is_refused_before_decoding(self):
        with self.assertRaises(ValidationError) as ctx:
            media.process_image(upload(b"\x89PNG" + b"0" * 2048), prefix="img")
        self.assertEqual(ctx.exception.code, "image_too_large")

    @override_settings(IMAGE_UPLOAD_MAX_DIMENSION=100)
    def test_too_large_a_side_is_refused(self):
        with self.assertRaises(ValidationError) as ctx:
            media.process_image(upload(image_bytes("PNG", size=(101, 10))), prefix="img")
        self.assertEqual(ctx.exception.code, "image_dimensions")

    @override_settings(IMAGE_UPLOAD_MAX_PIXELS=10_000, IMAGE_UPLOAD_MAX_DIMENSION=4096)
    def test_decompression_bomb_is_refused(self):
        # A small file that decodes to far more pixels than allowed.
        data = image_bytes("PNG", size=(4000, 4000), mode="1")
        self.assertLess(len(data), 100_000)
        with self.assertRaises(ValidationError):
            media.process_image(upload(data), prefix="img")
        self.assertNotEqual(Image.MAX_IMAGE_PIXELS, 10_000)  # the global limit is restored

    def test_existing_file_is_kept_unchanged(self):
        sentinel = "avatars/existing.png"
        self.assertEqual(media.clean_image_field(sentinel, prefix="avatar"), sentinel)
        self.assertIsNone(media.clean_image_field(None, prefix="avatar"))
