"""Turn a picture (JPEG, PNG, GIF) into a one-page PDF before CUPS gets it.

On a driverless queue whose printer says it takes JPEG, CUPS hands the file over untouched and the printer's own
decoder has to cope with it. Many can not read progressive or CMYK files, drop very large ones without a word, or print
a good one much more slowly than the same page rendered by CUPS. A PDF always goes through the filters of CUPS, so the
result does not depend on the printer.
"""

import io
import re
import warnings

from PIL import Image, ImageCms, ImageOps

IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif")
DPI = 300                     # the picture is reduced to this resolution on the sheet: more only costs memory and time
MARGIN = 12.0                 # points (about 4 mm) left white around the picture
MAX_PIXELS = 400_000_000      # a picture that declares more than this is not opened at all
MAX_DECODED = 80_000_000      # pixels actually held in memory (JPEG files are reduced while they are read)
A4 = (595.28, 841.89)         # points; used when the paper size is not known
_MEDIA = re.compile(r"_(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)(mm|in)$")   # PWG 5101.1 self-describing names: iso_a4_210x297mm

Image.MAX_IMAGE_PIXELS = None  # replaced by the two limits above, which let a big JPEG be read at a reduced size


class ImageError(ValueError):
    """The picture can not be turned into a page (damaged, not really an image, or too big)."""


def media_size(media: str | None) -> tuple[float, float]:
    """(width, height) in points of a paper size keyword, short side first; A4 if it says nothing."""
    m = _MEDIA.search(media or "")
    if not m:
        return A4
    unit = 72 / 25.4 if m.group(3) == "mm" else 72.0
    w, h = float(m.group(1)) * unit, float(m.group(2)) * unit
    return (min(w, h), max(w, h)) if min(w, h) > 2 * MARGIN else A4


def to_pdf(data: bytes, media: str | None = None, orientation: str = "") -> bytes:
    """The picture fitted on one page of the given paper. `orientation` is "portrait", "landscape" or "" (the one
    that suits the picture). Of an animated GIF the first frame is printed."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)   # odd metadata is not a reason to refuse a picture
            return _convert(data, media_size(media), orientation)
    except ImageError:
        raise
    except Exception as exc:  # Pillow raises many different errors on damaged files
        raise ImageError(str(exc) or type(exc).__name__) from exc


def _convert(data: bytes, size: tuple[float, float], orientation: str) -> bytes:
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "GIF")) as src:
        w, h = src.size
        if w * h > MAX_PIXELS:
            raise ImageError("too many pixels")
        turned = src.getexif().get(0x0112) in (5, 6, 7, 8)      # EXIF: shown a quarter turn away from how it is stored
        shown_w, shown_h = (h, w) if turned else (w, h)
        landscape = orientation == "landscape" or (not orientation and shown_w > shown_h)
        page_w, page_h = (size[1], size[0]) if landscape else size
        box_w, box_h = page_w - 2 * MARGIN, page_h - 2 * MARGIN
        # the pixels that box can use at DPI, as a share of the picture (never more than all of it)
        share = min(1.0, min(box_w / shown_w, box_h / shown_h) * DPI / 72)
        lossy = src.format in ("JPEG", "MPO")
        if lossy and share < 1:
            src.draft(src.mode, (max(1, int(w * share)), max(1, int(h * share))))
        if src.size[0] * src.size[1] > MAX_DECODED:
            raise ImageError("too many pixels")
        src.load()
        img = ImageOps.exif_transpose(src)
        img = _printable(img)
    target = (max(1, round(shown_w * share)), max(1, round(shown_h * share)))
    if img.width > target[0] or img.height > target[1]:
        img.thumbnail(target, Image.Resampling.LANCZOS)

    if lossy:  # stays a JPEG inside the PDF: a photograph stored without loss would be many times bigger
        packed = io.BytesIO()
        img.save(packed, "JPEG", quality=95)
        packed.seek(0)
        picture = ImageReader(packed)
    else:
        picture = ImageReader(img)
    out = io.BytesIO()
    page = canvas.Canvas(out, pagesize=(page_w, page_h))
    page.drawImage(picture, MARGIN, MARGIN, box_w, box_h, preserveAspectRatio=True, anchor="c")
    page.showPage()
    page.save()
    return out.getvalue()


def _printable(img: Image.Image) -> Image.Image:
    """Grey or sRGB without transparency: what every filter and printer understands."""
    if img.mode.startswith("I"):  # 16 bits per channel: scaled down, a plain conversion would turn it almost white
        return img.convert("I").point(lambda v: v * (1 / 256)).convert("L")
    if img.mode == "P" or "transparency" in img.info:
        img = img.convert("RGBA")
    if img.mode in ("RGBA", "LA"):  # transparent areas are paper, not black
        img = img.convert("RGBA")
        sheet = Image.new("RGBA", img.size, "white")
        sheet.alpha_composite(img)
        return sheet.convert("RGB")
    profile = img.info.get("icc_profile")
    if profile and img.mode in ("RGB", "CMYK"):  # colours of a wide-gamut camera or a print shop, brought to sRGB
        try:
            return ImageCms.profileToProfile(img, ImageCms.ImageCmsProfile(io.BytesIO(profile)),
                                             ImageCms.createProfile("sRGB"), outputMode="RGB")
        except (ImageCms.PyCMSError, OSError, ValueError):
            pass  # unreadable profile: the plain conversion below
    if img.mode == "1":
        return img.convert("L")
    return img if img.mode in ("RGB", "L") else img.convert("RGB")
