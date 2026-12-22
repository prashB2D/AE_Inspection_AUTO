"""Rules for PDFs added by hand. No real report is needed."""
import io

import pymupdf
import pytest

from ae_compare import uploads
from ae_compare.parse import side_of


@pytest.fixture(autouse=True)
def own_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(uploads, "FOLDER", tmp_path / "uploads")
    monkeypatch.setattr(uploads, "KNOWN", {})


def meta(**k):
    return {"unit": "D1004", "site": "Rohan Vasanta", "title": "D1004", "inspection_type": "",
            "conducted": "2025-07-13T09:57:00", **k}


def add(uid, **k):
    uploads.FOLDER.mkdir(exist_ok=True)
    p = uploads.FOLDER / f"{uid}.pdf"
    p.write_bytes(uid.encode())
    uploads.KNOWN[uid] = {"path": p, "meta": meta(**k)}


def refused(*ids):
    with pytest.raises(uploads.BadUpload) as e:
        uploads.pair(*ids)
    return str(e.value)


def test_side_is_read_from_type_or_file_name():
    assert side_of("Final Move-out Inspection") == "move-out"
    assert side_of("move_in_2025-10-05.pdf") == "move-in"
    assert side_of("Renewal Inspection") is None and side_of("") is None


@pytest.mark.parametrize("data, why", [(b"", "empty"), (b"hello", "not a PDF"), (b"%PDF-1.7 broken", "PDF")])
def test_bad_files_are_refused_and_not_kept(data, why):
    with pytest.raises(uploads.BadUpload, match=why):
        uploads.save(io.BytesIO(data), len(data))
    assert not uploads.KNOWN and not list(uploads.FOLDER.glob("*"))


def test_a_pdf_that_is_not_an_inspection_is_refused():
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 100), "An invoice")
    data = doc.tobytes()
    with pytest.raises(uploads.BadUpload, match="inspection report"):
        uploads.save(io.BytesIO(data), len(data))


def test_cut_off_upload_is_refused():
    with pytest.raises(uploads.BadUpload, match="cut off"):
        uploads.save(io.BytesIO(b"%PDF-"), 100)
    assert not list(uploads.FOLDER.glob("*"))


def test_good_pair():
    add("a", inspection_type="Move-in Inspection")
    add("b", inspection_type="Final Move-out Inspection")
    files, flat, site = uploads.pair("a", "b")
    assert (files["move-in"].stem, files["move-out"].stem, flat, site) == ("a", "b", "D1004", "Rohan Vasanta")


def test_the_slot_decides_when_the_report_does_not_say():
    add("a")
    add("b", inspection_type="Renewal Inspection")
    assert uploads.pair("a", "b")[1] == "D1004"


def test_pairs_that_cannot_be_compared():
    add("a", inspection_type="Move-in Inspection")
    add("a2", inspection_type="Move-in Inspection")
    add("flat", unit="D901")
    add("site", site="Other")
    assert "same report" in refused("a", "a")
    assert "different flats" in refused("a", "flat")
    assert "different sites" in refused("a", "site")
    assert "missing" in refused("a", "gone")
    assert "missing" in refused(None, "a")


def test_flat_without_a_recognised_unit_gets_a_plain_folder_name():
    add("a", unit="", title="G06 / move in")
    add("b", unit="", title="G06")
    assert uploads.pair("a", "b")[1] == "G06"


def test_any_two_kinds_can_be_compared():
    add("a", inspection_type="Move-in Inspection")
    add("a2", inspection_type="Move-in Inspection")
    add("h", inspection_type="Half-yearly Inspection")
    add("o", inspection_type="Final Move-out Inspection")
    for x, y in (("a", "a2"), ("h", "o"), ("o", "a"), ("a", "h")):
        assert uploads.pair(x, y)[1] == "D1004"
