"""Pictures sent over IPP are turned into PDF files by the gateway (CUPS is replaced by a recorder)."""

import gzip
import io
import zlib

import httpx
import pytest
from pypdf import PdfReader
from sqlalchemy import select

from spoolsteward.config import settings
from spoolsteward.db.models import JobLog
from spoolsteward.ipp import codec as c
from tests.conftest import make_user
from tests.pictures import picture

URI = "ipp://gw.test/printers/hall"


def attr(name, tag, value):
    return c.Attr(name, [c.Val(tag, value)])


@pytest.fixture
async def ipp(portal, monkeypatch):
    monkeypatch.setattr(settings, "ipp_auth", "keys+radius")
    seen, job_media = [], []

    def cups(req: httpx.Request) -> httpx.Response:
        msg = c.decode(req.content)
        ok = c.make_error_response(0, msg.request_id)
        if msg.code == c.GET_JOB_ATTRIBUTES:
            ok.groups.append(c.Group(c.TAG_JOB, list(job_media)))
        else:
            seen.append(msg)
            ok.groups.append(c.Group(c.TAG_JOB, [attr("job-id", c.TAG_INTEGER, 7)]))
        return httpx.Response(200, content=c.encode(ok), headers={"content-type": "application/ipp"})

    portal.app.state.upstream = httpx.AsyncClient(base_url="http://cups", transport=httpx.MockTransport(cups))
    portal.app.state.queues_cache = (__import__("time").monotonic(),
                                     [{"name": "hall", "media_default": "na_letter_8.5x11in", "device_uri": "ipp://x"}])
    make_user(portal.sm, "rad", provider="radius")
    portal.seen, portal.job_media = seen, job_media
    yield portal
    del portal.app.state.upstream


async def submit(cl, data, op=c.PRINT_JOB, fmt="image/jpeg", op_attrs=(), job_attrs=()):
    req = c.make_request(op, 1, printer_uri=URI, job_name="photo", document_format=fmt)
    req.groups[0].attrs += list(op_attrs)
    if job_attrs:
        req.groups.append(c.Group(c.TAG_JOB, list(job_attrs)))
    req.data = data
    r = await cl.post("/printers/hall", content=c.encode(req), auth=("rad", "radpw"),
                      headers={"Content-Type": "application/ipp"})
    return c.decode(r.content)


def page_size(msg) -> tuple[int, int]:
    [page] = PdfReader(io.BytesIO(msg.data)).pages
    return round(float(page.mediabox.width)), round(float(page.mediabox.height))


def audit(cl):
    with cl.sm() as s:
        return list(s.scalars(select(JobLog)))


@pytest.mark.parametrize("fmt", ["image/jpeg", "application/octet-stream"])
async def test_a_jpeg_print_job_reaches_cups_as_a_pdf_whatever_it_declares(ipp, fmt):
    assert (await submit(ipp, picture(progressive=True), fmt=fmt)).code == 0
    [msg] = ipp.seen
    assert msg.get(c.TAG_OPERATION, "document-format") == "application/pdf" and msg.data.startswith(b"%PDF-")
    assert page_size(msg) == (792, 612)                                       # the printer's own paper, wide as the picture
    [row] = audit(ipp)
    assert row.options_json["document_format"] == fmt                        # the audit keeps what the client said


async def test_paper_and_orientation_of_the_job_are_used_for_the_page(ipp):
    await submit(ipp, picture("PNG"), fmt="image/png",
                 job_attrs=[attr("media", c.TAG_KEYWORD, "iso_a4_210x297mm"), attr("orientation-requested", c.TAG_ENUM, 3)])
    [msg] = ipp.seen
    assert page_size(msg) == (595, 842)
    assert msg.get(c.TAG_JOB, "orientation-requested") is None and msg.get(c.TAG_JOB, "media") == "iso_a4_210x297mm"


async def test_media_col_gives_the_paper_too(ipp):
    size = [attr("x-dimension", c.TAG_INTEGER, 10000), attr("y-dimension", c.TAG_INTEGER, 15000)]
    col = [attr("media-size", c.TAG_BEG_COLLECTION, size)]
    await submit(ipp, picture(size=(40, 60)), job_attrs=[attr("media-col", c.TAG_BEG_COLLECTION, col)])
    assert page_size(ipp.seen[0]) == (283, 425)


async def test_send_document_takes_the_paper_of_the_job_made_before(ipp):
    ipp.job_media.append(attr("media", c.TAG_KEYWORD, "iso_a3_297x420mm"))
    await submit(ipp, picture(size=(40, 60)), op=c.SEND_DOCUMENT,
                 op_attrs=[attr("job-id", c.TAG_INTEGER, 7), attr("last-document", c.TAG_BOOLEAN, True)])
    [msg] = ipp.seen
    assert page_size(msg) == (842, 1191) and msg.get(c.TAG_OPERATION, "job-id") == 7


@pytest.mark.parametrize("name,pack", [
    ("gzip", gzip.compress),
    ("deflate", lambda d: zlib.compress(d)[2:-4]),
])
async def test_a_compressed_picture_is_unpacked_and_converted(ipp, name, pack):
    await submit(ipp, pack(picture()), op_attrs=[attr("compression", c.TAG_KEYWORD, name)])
    [msg] = ipp.seen
    assert msg.data.startswith(b"%PDF-") and msg.get(c.TAG_OPERATION, "compression") is None


@pytest.mark.parametrize("data,extra", [
    (b"%PDF-1.4 pretend", ()),
    (b"hello\n", ()),
    (b"", ()),
    (gzip.compress(b"%PDF-1.4 pretend"), (attr("compression", c.TAG_KEYWORD, "gzip"),)),
])
async def test_other_documents_pass_unchanged(ipp, data, extra):
    await submit(ipp, data, fmt="application/octet-stream", op_attrs=extra)
    [msg] = ipp.seen
    assert msg.data == data and msg.get(c.TAG_OPERATION, "document-format") == "application/octet-stream"
    assert (msg.get(c.TAG_OPERATION, "compression") == "gzip") == bool(extra)


async def test_a_damaged_picture_is_refused_and_takes_no_quota(ipp):
    out = await submit(ipp, b"\xff\xd8\xff\xe0" + b"\x00" * 40)
    assert out.code == c.STATUS_FORMAT_ERROR and ipp.seen == []
    [row] = audit(ipp)
    assert row.state.value == "failed" and "image refused" in row.denied_reason      # a failed job does not count


async def test_the_file_name_and_format_of_a_send_document_are_audited(ipp):
    await submit(ipp, b"", op=c.CREATE_JOB)
    await submit(ipp, picture(), op=c.SEND_DOCUMENT,
                 op_attrs=[attr("job-id", c.TAG_INTEGER, 7), attr("document-name", c.TAG_NAME, "holiday.jpg")])
    [row] = audit(ipp)
    assert row.options_json["document_format"] == "image/jpeg" and row.options_json["document_name"] == "holiday.jpg"


@pytest.mark.parametrize("compressed", [False, True])
async def test_a_picture_over_the_size_limit_is_refused(ipp, monkeypatch, compressed):
    monkeypatch.setattr(settings, "page_count_max_mb", 1)
    data = b"\xff\xd8\xff\xe0" + b"\x00" * (2 << 20)
    extra = [attr("compression", c.TAG_KEYWORD, "gzip")] if compressed else []
    out = await submit(ipp, gzip.compress(data) if compressed else data, op_attrs=extra)
    assert out.code == c.STATUS_TOO_LARGE and ipp.seen == []
