"""Consolidated brief C / TM-22: uploaded images are validated by their
decoded content and re-encoded before storage (core.media)."""
import io
import struct
from unittest import mock

from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import FileField
from django.test import SimpleTestCase, override_settings
from PIL import ExifTags, Image, ImageOps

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

    def test_a_turned_photo_is_stored_upright(self):
        photo = Image.new("RGB", (8, 6))
        photo.putdata([(x * 30, y * 40, 5) for y in range(6) for x in range(8)])
        for orientation in range(1, 9):
            with self.subTest(orientation=orientation):
                exif = Image.Exif()
                exif[ExifTags.Base.Orientation] = orientation
                taken = io.BytesIO()
                photo.save(taken, "PNG", exif=exif)
                stored = decoded(media.process_image(upload(taken.getvalue()), prefix="img"))
                expected = ImageOps.exif_transpose(Image.open(taken))
                self.assertEqual((stored.size, stored.convert("RGB").tobytes()), (expected.size, expected.tobytes()))

    def test_damaged_exif_does_not_stop_an_upload(self):
        # None of it is kept. Pillow's exif_transpose writes it anew, though,
        # and each of these ended in an error 500 there (V-23).
        def exif(*entries, header=b"II*\x00\x08\x00\x00\x00"):
            return (b"Exif\x00\x00" + header + struct.pack("<H", len(entries))
                    + b"".join(struct.pack("<HHI4s", *entry) for entry in entries) + bytes(4))

        turned = (ExifTags.Base.Orientation, 3, 1, b"\x06\x00\x00\x00")
        for damage, block, size in (
            ("a resolution that is text", exif(turned, (ExifTags.Base.XResolution, 2, 4, b"abc\x00")), (6, 8)),
            ("a unit that is text", exif(turned, (ExifTags.Base.ResolutionUnit, 2, 4, b"abc\x00")), (6, 8)),
            ("not readable at all", exif(turned, header=b"nonsense"), (8, 6)),
        ):
            for fmt in ("JPEG", "PNG", "WEBP"):
                with self.subTest(damage=damage, format=fmt):
                    result = media.process_image(upload(image_bytes(fmt, exif=block)), prefix="img")
                    self.assertEqual(decoded(result).size, size)

    def test_whatever_a_decoder_raises_is_a_refused_upload(self):
        sample = image_bytes("WEBP")
        for error in (IndexError, TypeError, struct.error, OverflowError):
            with self.subTest(error=error.__name__), mock.patch.object(Image.Image, "load", side_effect=error), \
                    self.assertRaises(ValidationError) as ctx:
                media.process_image(upload(sample), prefix="img")
            self.assertEqual(ctx.exception.code, "invalid_image")

    def test_one_image_at_a_time(self):
        # Several large ones at once used up the web container's memory (V-27).
        with media._ONE_AT_A_TIME, mock.patch.object(media, "WAIT_SECONDS", 0.01), \
                self.assertRaises(ValidationError) as ctx:
            media.process_image(upload(image_bytes("PNG")), prefix="img")
        self.assertEqual(ctx.exception.code, "image_busy")
        with self.assertRaises(ValidationError):
            media.process_image(upload(b"no picture"), prefix="img")
        media.process_image(upload(image_bytes("PNG")), prefix="img")  # neither kept the lock

    def test_a_png_is_not_compressed_at_any_price(self):
        # The highest level took more than 45 seconds for some pictures (V-27).
        data = image_bytes("PNG")
        with mock.patch.object(Image.Image, "save", autospec=True) as save:
            media.process_image(upload(data), prefix="img")
        self.assertEqual(save.call_args.kwargs, {"format": "PNG"})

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

    def test_disallowed_format_never_reaches_a_decoder(self):
        # TIFF can carry mode-I images (the unfixed Pillow ImageMath advisory
        # needs one) and is never accepted. Since Stage 12-E Pillow is not
        # even asked to open it, hence "invalid_image", not "image_format".
        from PIL import TiffImagePlugin

        with mock.patch.object(TiffImagePlugin.TiffImageFile, "_open") as opened, \
                self.assertRaises(ValidationError) as ctx:
            media.process_image(upload(image_bytes("TIFF"), "x.tif", "image/tiff"), prefix="img")
        self.assertEqual(ctx.exception.code, "invalid_image")
        opened.assert_not_called()

    def test_every_kind_of_metadata_is_dropped(self):
        # Pillow writes a JPEG's comment and a PNG's ICC profile back by
        # itself when it saves an opened image (N-25).
        for fmt, saved_with in {
            "JPEG": {"comment": b"SecretNote", "icc_profile": b"SecretProfile"},
            "PNG": {"icc_profile": b"SecretProfile"},
            "WEBP": {"icc_profile": b"SecretProfile", "xmp": b"<x>SecretNote</x>"},
        }.items():
            with self.subTest(format=fmt):
                data = image_bytes(fmt, **saved_with)
                self.assertTrue(set(saved_with) & set(Image.open(io.BytesIO(data)).info), "the sample carries none")
                result = media.process_image(upload(data), prefix="img").read()
                self.assertNotIn(b"Secret", result)
                self.assertFalse({"comment", "icc_profile", "xmp", "exif"} & set(Image.open(io.BytesIO(result)).info))

    def test_transparency_survives(self):
        image = Image.new("P", (4, 4), 0)
        image.putpalette([255, 0, 0] * 256)
        out = io.BytesIO()
        image.save(out, format="PNG", transparency=0)
        result = Image.open(io.BytesIO(media.process_image(upload(out.getvalue()), prefix="img").read()))
        self.assertEqual(result.convert("RGBA").getpixel((0, 0))[3], 0)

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


class ImageFormFieldTests(SimpleTestCase):
    """What a form does with the field (was: media.clean_image_field)."""

    def field(self, **kwargs):
        return media.UploadedImageField(prefix="avatar", **kwargs).formfield()

    def test_new_upload_is_processed(self):
        cleaned = self.field().clean(upload(image_bytes("PNG"), "me.png"), None)
        self.assertRegex(cleaned.name, r"^avatar-[0-9a-f]{32}\.png$")

    def test_existing_file_is_kept_unchanged(self):
        self.assertEqual(self.field().clean(None, "avatars/existing.png"), "avatars/existing.png")
        self.assertIs(self.field(blank=True).clean(False, "avatars/existing.png"), False)  # "Clear" ticked

    def test_no_file_model_field_of_the_project_bypasses_the_checks(self):
        ours = {"assistant", "blog", "chat", "core", "pages", "users"}
        found = []
        for model in apps.get_models():
            if model._meta.app_label in ours:
                for field in model._meta.concrete_fields:
                    if isinstance(field, FileField):
                        found.append(field)
                        self.assertIsInstance(field, media.UploadedImageField, field)
        self.assertEqual(len(found), 2)

    def test_the_migrations_know_nothing_of_the_field(self):
        _, path, _, kwargs = media.UploadedImageField(prefix="avatar", upload_to="avatars/").deconstruct()
        self.assertEqual((path, kwargs), ("django.db.models.ImageField", {"upload_to": "avatars/"}))
