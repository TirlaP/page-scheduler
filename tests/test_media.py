from io import BytesIO

import pytest
from PIL import Image, ImageCms, ImageFilter

from app import config, scheduling


def _encoded(image, fmt, **options):
    source = BytesIO()
    image.save(source, fmt, **options)
    source.seek(0)
    return source


def _stored_jpeg(source, name):
    filename = scheduling.store_media(source, name)
    assert filename.endswith(".jpg")
    with Image.open(config.MEDIA / filename) as result:
        assert result.format == "JPEG"
        assert result.mode == "RGB"
        return result.copy()


def test_png_alpha_composited_over_white():
    image = Image.new("RGBA", (96, 32), (0, 0, 255, 0))
    image.paste((0, 0, 255, 128), (32, 0, 64, 32))
    image.paste((0, 0, 255, 255), (64, 0, 96, 32))
    result = _stored_jpeg(_encoded(image, "PNG"), "alpha.PNG")

    assert result.size == image.size
    assert result.getpixel((16, 16)) == pytest.approx((255, 255, 255), abs=4)
    assert result.getpixel((48, 16)) == pytest.approx((127, 127, 255), abs=4)
    assert result.getpixel((80, 16)) == pytest.approx((0, 0, 255), abs=4)


def test_exif_orientation_rotates_pixels_clockwise_once():
    image = Image.new("RGB", (64, 32), "red")
    image.paste("blue", (32, 0, 64, 32))
    exif = Image.Exif()
    exif[274] = 6
    result = _stored_jpeg(_encoded(image, "JPEG", exif=exif), "camera.jpeg")

    assert result.size == (32, 64)
    assert result.getexif().get(274, 1) == 1
    assert result.getpixel((16, 16)) == pytest.approx((255, 0, 0), abs=5)
    assert result.getpixel((16, 48)) == pytest.approx((0, 0, 255), abs=5)


@pytest.mark.parametrize(
    "name, fmt, mode, color, expected",
    [
        ("color.webp", "WEBP", "RGB", (42, 84, 126), (42, 84, 126)),
        ("print.jpg", "JPEG", "CMYK", (255, 0, 0, 0), (0, 255, 255)),
        ("palette.png", "PNG", "P", 1, (220, 100, 40)),
        ("grey.png", "PNG", "L", 104, (104, 104, 104)),
    ],
)
def test_image_modes_preserve_color(name, fmt, mode, color, expected):
    image = Image.new(mode, (32, 16), color)
    if mode == "P":
        image.putpalette([0, 0, 0, 220, 100, 40])
    result = _stored_jpeg(_encoded(image, fmt), name)

    assert result.size == image.size
    assert result.getpixel((16, 8)) == pytest.approx(expected, abs=5)


def test_16_bit_png_preserves_midtones():
    row = b"".join(value.to_bytes(2, "little") * 32 for value in (16384, 32768, 49152))
    image = Image.frombytes("I;16", (96, 32), row * 32)
    result = _stored_jpeg(_encoded(image, "PNG"), "gradient.png")

    # Converting straight to RGBA clips everything above 255 to white.
    for x, grey in ((16, 64), (48, 128), (80, 192)):
        assert result.getpixel((x, 16)) == pytest.approx((grey,) * 3, abs=3)


@pytest.mark.parametrize("name", ["corrupt.png", "truncated.jpg", "unsupported.gif"])
def test_rejected_upload_leaves_no_output(name):
    if name == "truncated.jpg":
        jpeg = _encoded(Image.new("RGB", (512, 512), "red"), "JPEG").getvalue()
        source = BytesIO(jpeg[: len(jpeg) // 2])
    elif name == "unsupported.gif":
        source = _encoded(Image.new("L", (16, 16)), "GIF")
    else:
        source = BytesIO(b"corrupt image")

    before = set(config.MEDIA.iterdir())
    with pytest.raises(scheduling.InputError) as error:
        scheduling.store_media(source, name)
    assert name in str(error.value)
    assert set(config.MEDIA.iterdir()) == before


@pytest.mark.parametrize("suffix", [".mp4", ".MOV"])
def test_video_copied_byte_for_byte(suffix):
    payload = bytes(range(256)) * 300
    name = scheduling.store_media(BytesIO(payload), "video" + suffix)
    assert name.endswith(suffix.lower())
    assert (config.MEDIA / name).read_bytes() == payload


def test_wide_colour_photo_keeps_its_colours():
    """Phone photos carry a colour profile. Keep it or convert to sRGB, but don't just drop it."""
    srgb = ImageCms.createProfile("sRGB")
    swapped = ImageCms.ImageCmsProfile(srgb).tobytes()
    # Red and blue primaries swapped, so pure red in this file means blue on screen.
    swapped = swapped.replace(b"rXYZ", b"tmpX", 1).replace(b"bXYZ", b"rXYZ", 1).replace(b"tmpX", b"bXYZ", 1)
    source = _encoded(Image.new("RGB", (32, 32), "red"), "JPEG", icc_profile=swapped)
    result = _stored_jpeg(source, "phone.jpg")

    profile = result.info.get("icc_profile")
    if profile:
        result = ImageCms.profileToProfile(result, ImageCms.ImageCmsProfile(BytesIO(profile)), srgb)
    red, _, blue = result.getpixel((16, 16))
    assert blue > 200 > red


def test_detailed_large_photo_fits_metas_size_limits():
    noise = Image.effect_noise((5712, 4284), 40).filter(ImageFilter.GaussianBlur(0.7)).convert("RGB")
    # A detailed 24-megapixel phone photo: about 8.5 MB before the conversion, about 13 MB after it.
    name = scheduling.store_media(_encoded(noise, "JPEG", quality=85), "big.jpg")

    # Meta documents 8 MB for Instagram and 10 MB for Page photos.
    assert (config.MEDIA / name).stat().st_size <= 8_000_000


def test_png_with_a_broken_chunk_is_an_input_error():
    png = bytearray(_encoded(Image.effect_noise((200, 200), 50).convert("RGB"), "PNG").getvalue())
    png[png.index(b"IDAT") - 1] ^= 0x5A  # wrong length, so the next chunk is read from the wrong place

    before = set(config.MEDIA.iterdir())
    # Pillow raises SyntaxError here, which store_media has to catch as well.
    with pytest.raises(scheduling.InputError):
        scheduling.store_media(BytesIO(bytes(png)), "broken.png")
    assert set(config.MEDIA.iterdir()) == before


def test_full_disk_while_saving_an_image_leaves_no_partial_file(monkeypatch):
    def disk_full(self, target, *args, **kwargs):
        target.write_bytes(b"half a jpeg")
        raise OSError(28, "No space left on device")

    source = _encoded(Image.new("RGB", (16, 16)), "PNG")
    monkeypatch.setattr(Image.Image, "save", disk_full)
    with pytest.raises((OSError, scheduling.InputError)):
        scheduling.store_media(source, "photo.png")

    assert list(config.MEDIA.iterdir()) == []
