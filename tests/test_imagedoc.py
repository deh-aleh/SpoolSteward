"""Pictures become one-page PDF files before CUPS gets them (no CUPS needed)."""

import io

import pytest
from PIL import Image
from pypdf import PdfReader

from spoolsteward.policy import imagedoc
from tests.pictures import picture

A4 = (595, 842)


def page_of(pdf: bytes):
    [page] = PdfReader(io.BytesIO(pdf)).pages
    return page


def size_of(pdf: bytes) -> tuple[int, int]:
    box = page_of(pdf).mediabox
    return round(float(box.width)), round(float(box.height))


def image_in(pdf: bytes) -> Image.Image:
    [found] = page_of(pdf).images
    return found.image


@pytest.mark.parametrize("data", [
    picture("JPEG"),
    picture("JPEG", progressive=True),
    picture("JPEG", mode="CMYK", color=(0, 255, 255, 0)),
    picture("JPEG", mode="L", color=128),
    picture("PNG"),
    picture("PNG", mode="RGBA", color=(255, 0, 0, 128)),
    picture("PNG", mode="P", color=3),
    picture("PNG", mode="1", color=1),
    picture("GIF", mode="P", color=3),
], ids=["baseline", "progressive", "cmyk", "grey", "png", "png-alpha", "png-palette", "png-1bit", "gif"])
def test_every_kind_of_picture_becomes_one_page_in_grey_or_rgb(data):
    pdf = imagedoc.to_pdf(data, "iso_a4_210x297mm")
    assert pdf.startswith(b"%PDF-")
    assert image_in(pdf).mode in ("RGB", "L")


def test_a_jpeg_stays_a_baseline_jpeg_inside_the_page():
    pdf = imagedoc.to_pdf(picture("JPEG", progressive=True))
    inside = image_in(pdf)
    assert inside.format == "JPEG" and not inside.info.get("progressive")


def test_cmyk_colours_are_converted_not_inverted():
    r, g, b = image_in(imagedoc.to_pdf(picture("JPEG", mode="CMYK", color=(0, 255, 255, 0)))).getpixel((5, 5))
    assert r > 200 and g < 60 and b < 60


def test_transparency_is_white_paper():
    pdf = imagedoc.to_pdf(picture("PNG", mode="RGBA", color=(0, 0, 0, 0)))
    assert image_in(pdf).getpixel((5, 5)) == (255, 255, 255)


def test_sixteen_bit_grey_keeps_its_shade():
    pdf = imagedoc.to_pdf(picture("PNG", mode="I;16", color=32768))
    assert 120 <= image_in(pdf).getpixel((5, 5)) <= 136


@pytest.mark.parametrize("size,orientation,expected", [
    ((60, 40), "", (842, 595)), ((40, 60), "", A4),
    ((60, 40), "portrait", A4), ((40, 60), "landscape", (842, 595)),
])
def test_the_page_follows_the_picture_unless_an_orientation_is_asked(size, orientation, expected):
    assert size_of(imagedoc.to_pdf(picture(size=size), "iso_a4_210x297mm", orientation)) == expected


def test_exif_rotation_is_applied():
    exif = Image.Exif()
    exif[0x0112] = 6                                                   # shown a quarter turn from how it is stored
    pdf = imagedoc.to_pdf(picture(size=(60, 40), exif=exif))
    assert size_of(pdf) == A4 and image_in(pdf).size == (40, 60)


@pytest.mark.parametrize("media,expected", [
    ("na_letter_8.5x11in", (612, 792)), ("iso_a3_297x420mm", (842, 1191)), ("na_index-4x6_4x6in", (288, 432)),
    ("custom_media_100.00x150.00mm", (283, 425)), ("", A4), ("something-else", A4), (None, A4), ("x_1x1mm", A4),
])
def test_the_paper_size_comes_from_its_name(media, expected):
    assert size_of(imagedoc.to_pdf(picture(size=(40, 60)), media)) == expected


@pytest.mark.parametrize("kind", ["JPEG", "PNG"])
def test_a_big_picture_is_reduced_to_what_the_sheet_can_show(kind):
    inside = image_in(imagedoc.to_pdf(picture(kind, size=(6000, 4000)), "iso_a4_210x297mm"))
    assert max(inside.size) <= 842 * imagedoc.DPI / 72 and inside.width > 3000


def test_a_small_picture_is_not_enlarged_in_pixels():
    assert image_in(imagedoc.to_pdf(picture(size=(60, 40)))).size == (60, 40)


def test_a_jpeg_beyond_the_decoding_limit_is_read_at_a_reduced_size(monkeypatch):
    monkeypatch.setattr(imagedoc, "MAX_DECODED", 20_000_000)
    assert imagedoc.to_pdf(picture(size=(8000, 6000)))                 # 48 million pixels, reduced while read
    with pytest.raises(imagedoc.ImageError):
        imagedoc.to_pdf(picture("PNG", size=(8000, 6000)))             # PNG can not be: refused


def test_a_picture_declaring_too_many_pixels_is_not_opened(monkeypatch):
    monkeypatch.setattr(imagedoc, "MAX_PIXELS", 1000)
    with pytest.raises(imagedoc.ImageError):
        imagedoc.to_pdf(picture())


@pytest.mark.parametrize("data", [
    b"", b"not a picture", b"\xff\xd8\xff\xe0" + b"\x00" * 40, picture("JPEG", size=(400, 400))[:200], b"\x89PNG\r\n\x1a\n" + b"\x00" * 40,
    picture("BMP"),
], ids=["empty", "text", "fake-jpeg", "cut-jpeg", "fake-png", "bmp"])
def test_damaged_or_unexpected_files_raise_one_error(data):
    with pytest.raises(imagedoc.ImageError):
        imagedoc.to_pdf(data)
