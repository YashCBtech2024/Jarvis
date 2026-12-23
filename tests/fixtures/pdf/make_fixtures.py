"""Builds the small PDFs the PDF tests read. Run once with PyMuPDF installed:

    python tests/fixtures/pdf/make_fixtures.py

The PDFs are committed, so the tests themselves need only pypdfium2.
Every picture is drawn here, so its exact contents are known to the tests.
"""

import io
from pathlib import Path

import fitz  # PyMuPDF: only for building the fixtures (it can write and encrypt)
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
FONT = "C:/Windows/Fonts/arial.ttf"


def font(size):
    try:
        return ImageFont.truetype(FONT, size)
    except OSError:
        return ImageFont.load_default()


def png(img) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=82)
    return buf.getvalue()


def block_diagram() -> bytes:
    """Battery (48 V) -> DC Chopper (PWM) -> DC Motor, with a feedback arrow."""
    img = Image.new("RGB", (900, 360), "white")
    d = ImageDraw.Draw(img)
    f = font(30)
    boxes = [(30, "Battery", "(48 V)"), (330, "DC Chopper", "(PWM)"), (630, "DC Motor", "(1.5 kW)")]
    for x, a, b in boxes:
        d.rectangle((x, 90, x + 240, 230), outline="black", width=4)
        d.text((x + 120, 135), a, fill="black", font=f, anchor="mm")
        d.text((x + 120, 185), b, fill="black", font=f, anchor="mm")
    for x in (270, 570):
        d.line((x, 160, x + 60, 160), fill="black", width=4)
        d.polygon([(x + 60, 160), (x + 45, 150), (x + 45, 170)], fill="black")
    d.line((750, 230, 750, 300, 450, 300, 450, 230), fill="black", width=3)
    d.polygon([(450, 230), (440, 245), (460, 245)], fill="black")
    d.text((600, 320), "speed feedback", fill="black", font=font(24), anchor="mm")
    d.text((450, 40), "Fig. 1: DC motor drive", fill="black", font=font(28), anchor="mm")
    return png(img)


def scanned_note() -> bytes:
    """A 'scan': text only as pixels, on a slightly grey page."""
    img = Image.new("RGB", (1240, 1754), (236, 234, 228))
    d = ImageDraw.Draw(img)
    lines = ["Lab note 7 - Induction motor", "",
             "Q1. Synchronous speed: Ns = 120 f / P", "f = 50 Hz, P = 4  ->  Ns = 1500 rpm", "",
             "Q2. Slip s = (Ns - N) / Ns", "N = 1440 rpm  ->  s = 0.04", "",
             "Result: the motor runs at 4 % slip."]
    y = 150
    for line in lines:
        d.text((120, y), line, fill=(30, 30, 60), font=font(44))
        y += 80
    return png(img.rotate(0.6, fillcolor=(236, 234, 228)))


def main():
    # 1. Ordinary text PDF, two pages, headings and paragraphs.
    doc = fitz.open()
    p = doc.new_page()
    p.insert_text((72, 90), "Electric Vehicle Batteries", fontsize=20)
    p.insert_textbox(fitz.Rect(72, 120, 520, 400),
                     "Lithium-ion cells store energy chemically and deliver it as direct current. "
                     "A battery management system monitors voltage, current and temperature, "
                     "balances the cells and protects the pack from overcharge.", fontsize=11)
    p = doc.new_page()
    p.insert_text((72, 90), "Charging", fontsize=20)
    p.insert_textbox(fitz.Rect(72, 120, 520, 400),
                     "An on-board charger converts AC from the grid to DC. Fast chargers bypass it "
                     "and supply DC directly to the pack.", fontsize=11)
    doc.save(HERE / "text.pdf")

    # 2. Mixed: a paragraph about a drive plus its diagram as a picture; a ruled
    #    table drawn as lines; a plain text page.
    doc = fitz.open()
    p = doc.new_page()
    p.insert_text((72, 80), "DC Motor Drive", fontsize=18)
    p.insert_textbox(fitz.Rect(72, 100, 520, 200),
                     "The chopper switches the battery voltage on and off. Changing the duty cycle "
                     "changes the average armature voltage and therefore the speed. Figure 1 shows "
                     "the arrangement.", fontsize=11)
    p.insert_image(fitz.Rect(72, 220, 522, 400), stream=block_diagram())
    p = doc.new_page()
    p.insert_text((72, 80), "Measured speeds", fontsize=18)
    rows = [("Duty cycle", "Voltage (V)", "Speed (rpm)"), ("25 %", "12", "380"),
            ("50 %", "24", "760"), ("75 %", "36", "1140"), ("100 %", "48", "1520")]
    x0, y0, cw, rh = 72, 110, 150, 26
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            p.draw_rect(fitz.Rect(x0 + c * cw, y0 + r * rh, x0 + (c + 1) * cw, y0 + (r + 1) * rh),
                        color=(0, 0, 0), width=0.8)
    # Values drawn as vector outlines, not text: only the page image shows them.
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            p.insert_text((x0 + c * cw + 8, y0 + r * rh + 18), cell, fontsize=11, render_mode=0)
    for i in range(30):       # grid detail so the page counts as a drawing
        p.draw_line((x0, 300 + i * 2), (x0 + 450, 300 + i * 2), color=(0.85, 0.85, 0.85), width=0.3)
    p = doc.new_page()
    p.insert_text((72, 80), "Conclusion", fontsize=18)
    p.insert_textbox(fitz.Rect(72, 100, 520, 300),
                     "Speed is proportional to the average armature voltage set by the duty cycle.",
                     fontsize=11)
    doc.save(HERE / "mixed.pdf")

    # 3. Scanned: one page that is only a picture.
    doc = fitz.open()
    p = doc.new_page(width=595, height=842)
    p.insert_image(p.rect, stream=scanned_note())
    doc.save(HERE / "scanned.pdf")

    # 4. Password-protected (user password "jarvis").
    doc = fitz.open(HERE / "text.pdf")
    doc.save(HERE / "encrypted.pdf", encryption=fitz.PDF_ENCRYPT_AES_256,
             user_pw="jarvis", owner_pw="owner-jarvis")

    # 5. Corrupted: a PDF header followed by damage.
    data = (HERE / "text.pdf").read_bytes()
    (HERE / "corrupted.pdf").write_bytes(data[:60] + b"\x00garbage" * 40)

    # 6. Not a PDF at all, named .pdf.
    (HERE / "not_a_pdf.pdf").write_bytes(b"PK\x03\x04 this is a zip file, not a PDF\n")


if __name__ == "__main__":
    main()
