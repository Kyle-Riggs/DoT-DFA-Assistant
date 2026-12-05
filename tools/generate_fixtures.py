"""Render the synthetic fixture documents named in fixtures/manifest.yaml.

Every document is fictitious and stamped as a synthetic test document (NFR-01).
Layouts are loosely modeled on public form templates; no real form, record, or
person is reproduced. Output is deterministic for a given Pillow version: the
bundled Pillow font is used instead of system fonts, and every random choice is
seeded from the fixture id and file name.

Usage:  python tools/generate_fixtures.py [--manifest fixtures/manifest.yaml]
"""

from __future__ import annotations

import argparse
import hashlib
import random
from datetime import date, timedelta
from pathlib import Path

import yaml
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
PAGE = (1275, 1650)  # US Letter at 150 dpi
MARGIN = 90

CARRIER = "Sample Freight Lines LLC (fictitious)"
DRIVER_NAMES = [
    "Avery Lindqvist", "Jordan Okafor", "Casey Moreau", "Riley Haddad", "Morgan Petrov",
    "Taylor Nakamura", "Quinn Abernathy", "Rowan Castellanos", "Emerson Vance", "Hayden Oyelaran",
    "Parker Szabo", "Reese Delacroix", "Sawyer Lindgren", "Dakota Ferreira", "Logan Achterberg",
]

# Dates printed on documents that are NOT declared date fields (distractors for extraction).
HIRE_DATE = date(2024, 3, 1)
ROAD_TEST_DATE = date(2024, 3, 2)
REGISTRY_VERIFIED = date(2025, 1, 22)
VARIANCE_ISSUED = date(2025, 9, 1)


def fmt(d: date) -> str:
    return d.strftime("%m/%d/%Y")


def font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.load_default(size=size)


def _fields(doc: dict, ctx: dict) -> tuple[str, str, list[tuple[str, str]]]:
    t, d, name, lic = doc["type"], doc["dates"], ctx["name"], ctx["license"]
    if t == "application":
        return "Application for Employment - Driver", "Applicant information", [
            ("Applicant name", name),
            ("Address", "100 Example Road, Testville, FL 00000"),
            ("Driver license number", lic),
            ("License state", "FL"),
            ("Position applied for", "Tractor-trailer driver"),
            ("Previous employers (3 years)", "None listed (synthetic record)"),
            ("Date signed", fmt(HIRE_DATE)),
            ("Applicant signature", f"/s/ {name}"),
        ]
    if t == "motor_vehicle_record":
        cdl = "medical_certification_expiration_date" in d
        rows = [
            ("Driver name", name),
            ("License number", lic),
            ("License class", "Class A commercial (CDL)" if cdl else "Class E (non-commercial)"),
            ("Date of inquiry", fmt(d["inquiry_date"])),
        ]
        if cdl:
            rows += [
                ("Self-certification", "Non-excepted interstate (NI)"),
                ("Medical certification status", "CERTIFIED"),
                ("Medical certificate expiration date", fmt(d["medical_certification_expiration_date"])),
            ]
        rows += [("Convictions", "None reported"), ("Accidents", "None reported")]
        return "Motor Vehicle Record - Driver History", "State Department of Motor Vehicles (synthetic)", rows
    if t == "road_test_certificate":
        return "Certification of Road Test", "Format modeled on 49 CFR 391.31(e)", [
            ("Driver name", name),
            ("License number", lic),
            ("Type of power unit", "Tractor"),
            ("Type of trailer(s)", "Semitrailer"),
            ("Date of road test", fmt(ROAD_TEST_DATE)),
            ("Examiner", "R. Example, Safety Director"),
            ("Examiner signature", "/s/ R. Example"),
        ]
    if t == "annual_review_note":
        return "Annual Review of Driving Record", "Format modeled on 49 CFR 391.25(b)", [
            ("Driver name", name),
            ("Date of review", fmt(d["review_date"])),
            ("Reviewed by", "R. Example, Safety Director"),
            ("Determination", "Meets minimum requirements for safe driving"),
            ("Reviewer signature", "/s/ R. Example"),
        ]
    if t == "medical_examiner_certificate":
        exp = d["expiration_date"]
        return "Medical Examiner's Certificate", "Commercial driver fitness determination (synthetic)", [
            ("Driver name", name),
            ("Date of examination", fmt(exp.replace(year=exp.year - 2))),
            ("Certificate expiration date", fmt(exp)),
            ("Medical examiner", "Dr. Morgan Example"),
            ("National Registry number", "SYN-0001234"),
            ("Determination", "Meets standards in 49 CFR 391.41"),
        ]
    if t == "registry_verification_note":
        return "National Registry Verification", "Medical examiner listing check (synthetic)", [
            ("Driver name", name),
            ("Medical examiner", "Dr. Morgan Example"),
            ("National Registry number", "SYN-0001234"),
            ("Listing status", "Listed"),
            ("Date verified", fmt(REGISTRY_VERIFIED)),
            ("Verified by", "R. Example, Safety Director"),
        ]
    if t == "variance_certificate":
        return "Skill Performance Evaluation Certificate", "Medical variance documentation (synthetic)", [
            ("Driver name", name),
            ("Certificate number", "SYN-SPE-0042"),
            ("Date issued", fmt(VARIANCE_ISSUED)),
            ("Issuing office", "Example Service Center (fictitious)"),
        ]
    raise ValueError(f"no template for document type {t!r}")


def render(doc: dict, ctx: dict) -> Image.Image:
    title, subtitle, rows = _fields(doc, ctx)
    img = Image.new("L", PAGE, 255)
    dr = ImageDraw.Draw(img)
    stamp = "SYNTHETIC TEST DOCUMENT - NOT A REAL RECORD"
    dr.text((MARGIN, 40), stamp, font=font(22), fill=110)
    dr.text((MARGIN, PAGE[1] - 70), stamp, font=font(22), fill=110)
    dr.text((MARGIN, 110), CARRIER, font=font(26), fill=0)
    dr.text((MARGIN, 170), title, font=font(46), fill=0)
    dr.text((MARGIN, 235), subtitle, font=font(26), fill=60)
    dr.line((MARGIN, 285, PAGE[0] - MARGIN, 285), fill=0, width=3)
    y = 340
    for label, value in rows:
        dr.text((MARGIN, y), f"{label}:", font=font(28), fill=40)
        dr.text((MARGIN + 520, y), value, font=font(30), fill=0)
        dr.line((MARGIN + 510, y + 40, PAGE[0] - MARGIN, y + 40), fill=170, width=1)
        y += 80
    return img


def degrade(img: Image.Image, kinds: list[str], rng: random.Random) -> Image.Image:
    for kind in kinds:
        if kind == "skew":
            img = img.rotate(rng.choice([-1, 1]) * rng.uniform(2.0, 4.0), resample=Image.BICUBIC, expand=True, fillcolor=255)
        elif kind == "low_resolution":
            w, h = img.size
            img = img.resize((int(w * 0.4), int(h * 0.4)), Image.BILINEAR)
        elif kind == "occlusion_partial":
            w, h = img.size
            x0 = int(w * rng.uniform(0.45, 0.6))
            ImageDraw.Draw(img).rectangle((x0, int(h * 0.08), w, int(h * 0.16)), fill=90)
        else:
            raise ValueError(f"unknown degradation {kind!r}")
    return img


def illegible(img: Image.Image) -> Image.Image:
    img = img.filter(ImageFilter.GaussianBlur(14))
    return img.point(lambda v: 200 + v // 5)


def write_document(path: Path, doc: dict, ctx: dict) -> None:
    state = doc["read_state"]
    if state == "zero_byte":
        path.write_bytes(b"")
        return
    seed = int.from_bytes(hashlib.sha256(f"{ctx['fixture']}/{doc['file']}".encode()).digest()[:8], "big")
    img = degrade(render(doc, ctx), doc.get("degradation", []), random.Random(seed))
    if state == "illegible":
        img = illegible(img)
    if state == "corrupt":
        from io import BytesIO
        buf = BytesIO()
        img.save(buf, format="PNG")
        path.write_bytes(buf.getvalue()[:64])  # valid signature, truncated body
        return
    img.save(path, format="PNG", optimize=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--manifest", type=Path, default=ROOT / "fixtures" / "manifest.yaml")
    args = ap.parse_args()
    manifest = yaml.safe_load(args.manifest.read_text(encoding="utf-8"))
    out_root = args.manifest.parent
    for i, fx in enumerate(manifest["fixtures"]):
        ctx = {"fixture": fx["id"], "name": DRIVER_NAMES[i % len(DRIVER_NAMES)], "license": f"SYN{i + 1:04d}0000"}
        folder = out_root / fx["id"]
        folder.mkdir(parents=True, exist_ok=True)
        for doc in fx["documents"]:
            write_document(folder / doc["file"], doc, ctx)
        print(f"{fx['id']}: {len(fx['documents'])} documents")


if __name__ == "__main__":
    main()
