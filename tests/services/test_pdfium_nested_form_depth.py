"""嵌套 Form XObject 里的图不能漏检。"""

from __future__ import annotations

from pathlib import Path

from services.pdfium_pdf import visual_page_numbers


def _nested_form_pdf(path: Path) -> None:
    image = bytes([128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128])
    form2 = b"q 612 0 0 792 0 0 cm /Im1 Do Q"
    form1 = b"q /Fm2 Do Q"
    page = b"q /Fm1 Do Q"
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        3: (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /XObject << /Fm1 5 0 R >> >> >>"
        ),
        4: b"<< /Length %d >>\nstream\n%s\nendstream" % (len(page), page),
        5: (
            b"<< /Type /XObject /Subtype /Form /BBox [0 0 612 792] /FormType 1 "
            b"/Resources << /XObject << /Fm2 6 0 R >> >> /Length %d >>\nstream\n%s\nendstream"
            % (len(form1), form1)
        ),
        6: (
            b"<< /Type /XObject /Subtype /Form /BBox [0 0 612 792] /FormType 1 "
            b"/Resources << /XObject << /Im1 7 0 R >> >> /Length %d >>\nstream\n%s\nendstream"
            % (len(form2), form2)
        ),
        7: (
            b"<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceRGB "
            b"/BitsPerComponent 8 /Length %d >>\nstream\n%s\nendstream" % (len(image), image)
        ),
    }
    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for number in range(1, 8):
        offsets[number] = len(out)
        out += f"{number} 0 obj\n".encode() + objects[number] + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 8\n"
    out += b"0000000000 65535 f \n"
    for number in range(1, 8):
        out += f"{offsets[number]:010d} 00000 n \n".encode()
    out += f"trailer << /Size 8 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(out)


def test_nested_form_image_is_visual_only_when_walk_is_deep_enough(tmp_path: Path) -> None:
    path = tmp_path / "nested.pdf"
    _nested_form_pdf(path)
    assert visual_page_numbers(str(path), [1], 0.5, max_depth=2) == []
    assert visual_page_numbers(str(path), [1], 0.5) == [1]

