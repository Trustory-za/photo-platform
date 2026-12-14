#!/usr/bin/env python3
"""seed_demo.py — build deterministic, fully SYNTHETIC demo data.

Generates abstract stylised JPEGs with Pillow only (no photographs, no real
people, no real faces; all names are fictional), embeds IPTC with iptcinfo3,
then ingests each through the REAL pipeline (process_image.process_image, with
the tenant's watermark text) and demo_store.ingest_from_pipeline_result.

Idempotent: a SHA-256 of the generated file is checked against the tenant DB
first, so re-running creates no duplicates and rewrites nothing.

Usage:
    DEMO_DATA_DIR=/some/dir python scripts/seed_demo.py
    python scripts/seed_demo.py --data-dir /some/dir
"""

from __future__ import annotations

import argparse
import hashlib
import os
import random
import sys
import tempfile
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from iptcinfo3 import IPTCInfo  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

import demo_store  # noqa: E402
import demo_tenants  # noqa: E402
import process_image  # noqa: E402

WIDTH, HEIGHT = 1600, 1067
SOURCE = "Synthetic demo"
INGEST_ROLE = "Archive operator"
PUBLISH_ROLE = "Communications officer"
REVIEW_ROLE = "Rights officer"

# state: "published" | "private" | "dnp" (published but do-not-publish)
# Every name below is FICTIONAL. Learners in school-sportlens are fictional.
SEED: dict[str, dict] = {
    "pro-sportlens": {
        "photographer": "Sam Sample",  # default; events may override
        "rights": "Capeview Lions FC (Demo)",
        "usage": "Editorial use; sponsor assets cleared for the 2026 season",
        "events": [
            {
                "headline": "Capeview Lions v Harbour Hawks Round 4",
                "date": "20260314", "city": "Demo Park Stadium",
                "photos": [
                    ("Lions captain Ayanda Fictman lifts the match ball after the opening try.", ["Ayanda Fictman"], "Capeview Lions", ["rugby", "try", "sponsor:Northwind Energy (Demo)"], "published"),
                    ("Harbour Hawks fly-half Jabu Testwell kicks for touch under pressure.", ["Jabu Testwell"], "Harbour Hawks", ["rugby", "kick"], "published"),
                    ("Lions forwards drive a maul beneath the Northwind Energy (Demo) banner.", ["Pieter Mockberg", "Ayanda Fictman"], "Capeview Lions", ["rugby", "maul", "sponsor:Northwind Energy (Demo)"], "published"),
                    ("Sideline physio treats a player; image held back pending club approval.", ["Kagiso Placeholder"], "Capeview Lions", ["rugby", "medical"], "private"),
                ],
            },
            {
                "headline": "Northgate University Varsity Cup Semi-Final",
                "photographer": "Riley Sketchley",
                "date": "20260509", "city": "Northgate Demo Oval",
                "photos": [
                    ("Northgate University winger Lindiwe Exampleton sprints clear down the left touchline.", ["Lindiwe Exampleton"], "Northgate University", ["varsity", "rugby"], "published"),
                    ("Celebration in the stands as the final whistle blows.", ["Northgate supporters (synthetic)"], "Northgate University", ["varsity", "crowd"], "published"),
                    ("Player contract detail visible on tunnel board; removed from public view.", ["Themba Sampleton"], "Northgate University", ["varsity", "tunnel"], "dnp"),
                ],
            },
            {
                "headline": "Lions Pre-Season Training Camp",
                "date": "20260206", "city": "Capeview Demo Training Ground",
                "photos": [
                    ("Conditioning drills on the main field at sunrise.", ["Pieter Mockberg"], "Capeview Lions", ["training", "preseason"], "published"),
                    ("Coach Naledi Mockwood explains the new lineout call to the squad.", ["Naledi Mockwood"], "Capeview Lions", ["training", "coaching"], "published"),
                ],
            },
        ],
    },
    "school-sportlens": {
        "photographer": "Pat Placeholder",
        "rights": None,
        "usage": None,
        "events": [
            {
                "headline": "Fernbrook Inter-House Athletics Day",
                "date": "20260306", "city": "Fernbrook Primary (Demo)",
                "photos": [
                    ("Aiden Brightwater crosses the line first in the Under-12 100m.", ["Aiden Brightwater"], "Athletics U12", ["athletics", "sprint"], "published"),
                    ("Zanele Oakfield clears the bar in the high jump final.", ["Zanele Oakfield"], "Athletics U13", ["athletics", "high-jump"], "published"),
                    ("House captains hold the Inter-House trophy together.", ["Liam Stonebridge", "Naledi Riverton"], "Athletics U13", ["athletics", "trophy"], "published"),
                ],
            },
            {
                "headline": "U15A Cricket v Oakdale Demo College",
                "photographer": "Jordan Mockley",
                "date": "20260221", "city": "Fernbrook Demo Oval",
                "photos": [
                    ("Ruan Greywood plays a cover drive during the second innings.", ["Ruan Greywood"], "U15A Cricket", ["cricket", "batting"], "published"),
                    ("Amara Silverlake takes a diving catch at slip.", ["Amara Silverlake"], "U15A Cricket", ["cricket", "fielding"], "published"),
                    ("Learner Kabelo Hillcrest, whose guardian withdrew photo consent.", ["Kabelo Hillcrest"], "U15A Cricket", ["cricket", "consent-withdrawn"], "dnp"),
                    ("Team huddle before the toss; awaiting teacher sign-off.", ["Ruan Greywood", "Amara Silverlake"], "U15A Cricket", ["cricket", "huddle"], "private"),
                ],
            },
            {
                "headline": "Fernbrook Hockey Festival",
                "date": "20260516", "city": "Fernbrook Demo Astro",
                "photos": [
                    ("U14B Hockey players contest a short corner.", ["Zanele Oakfield", "Liam Stonebridge"], "U14B Hockey", ["hockey", "corner"], "published"),
                    ("Goalkeeper Naledi Riverton makes a reflex save.", ["Naledi Riverton"], "U14B Hockey", ["hockey", "goalkeeper"], "published"),
                ],
            },
        ],
    },
    "government-media-archive": {
        "photographer": "Gerrie Government-Sample",
        "rights": "Government Communication Unit (Demo)",
        "usage": "Editorial use; credit required",
        "events": [
            {
                "headline": "Community Sports Hall Opening",
                "date": "20260120", "city": "Demo Town",
                "dept": "Department of Public Works (Demo)",
                "photos": [
                    ("Deputy Minister Lerato Sample cuts the ribbon at the new community sports hall.", ["Lerato Sample"], "Cleared for release", "Editorial use; credit required", "published"),
                    ("Local learners and officials view the completed hall interior.", ["Mpho Fictional"], "Cleared for release", "Editorial use; credit required", "published"),
                    ("Site engineer briefs the delegation on the roof structure.", ["Johan Testerman"], "Cleared for release", "Editorial use; credit required", "published"),
                    ("Draft photo awaiting security clearance for restricted plant room.", ["Johan Testerman"], "Pending clearance", "Internal use only", "private"),
                ],
            },
            {
                "headline": "Municipal Road Upgrade Site Visit",
                "photographer": "Tumelo Demo-Sample",
                "date": "20260227", "city": "Sample Municipality",
                "dept": "Department of Transport (Demo)",
                "photos": [
                    ("Officials inspect resurfaced section of the regional road.", ["Lerato Sample", "Sipho Placeholder"], "Cleared for release", "Editorial use; credit required", "published"),
                    ("Survey team sets out markers beside the new drainage channel.", ["Sipho Placeholder"], "Cleared for release", "Editorial use; credit required", "published"),
                    ("Contractor representative named in an unresolved dispute; held under legal hold.", ["Dirk Examplestein"], "Embargoed", "Do not publish", "dnp"),
                ],
            },
            {
                "headline": "National Youth Day Briefing",
                "date": "20260616", "city": "Demo City Hall",
                "dept": "Department of Sport, Arts and Culture (Demo)",
                "photos": [
                    ("Spokesperson Thandi Mockfield addresses the media briefing.", ["Thandi Mockfield"], "Cleared for release", "Editorial use; credit required", "published"),
                    ("Journalists queue for accreditation at the briefing venue.", ["Press corps (synthetic)"], "Cleared for release", "Editorial use; credit required", "published"),
                ],
            },
        ],
    },
}


# ── Image synthesis ──────────────────────────────────────────────────

def _font(size: int):
    try:
        return process_image._find_best_font("SYNTHETIC DEMO", size)
    except Exception:
        return ImageFont.load_default()


def _mix(c1, c2, t):
    return tuple(int(a + (b - a) * t) for a, b in zip(c1, c2))


def _hex(h: str):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def synth_jpeg(path: Path, rng: random.Random, accent: str, label: str) -> None:
    """Draw an abstract stylised scene: gradient sky, field, shapes, faceless figures."""
    acc = _hex(accent)
    top = _mix(acc, (255, 255, 255), rng.uniform(0.35, 0.7))
    bottom = _mix(acc, (20, 30, 60), rng.uniform(0.1, 0.4))
    img = Image.new("RGB", (WIDTH, HEIGHT))
    draw = ImageDraw.Draw(img)
    horizon = int(HEIGHT * rng.uniform(0.38, 0.5))
    for y in range(HEIGHT):
        if y < horizon:
            draw.line([(0, y), (WIDTH, y)], fill=_mix(top, bottom, y / horizon * 0.5))
        else:
            ground = _mix((40, 120, 60), (20, 70, 40), (y - horizon) / (HEIGHT - horizon))
            draw.line([(0, y), (WIDTH, y)], fill=ground)
    # field lines
    for _ in range(rng.randint(3, 6)):
        y = rng.randint(horizon + 30, HEIGHT - 30)
        draw.line([(0, y), (WIDTH, y + rng.randint(-60, 60))], fill=(235, 240, 235), width=rng.randint(3, 8))
    # background abstract shapes
    for _ in range(rng.randint(6, 12)):
        x, y = rng.randint(0, WIDTH), rng.randint(0, horizon)
        w, h = rng.randint(60, 260), rng.randint(40, 180)
        col = _mix(acc, (255, 255, 255), rng.uniform(0, 0.8))
        if rng.random() < 0.5:
            draw.rectangle([x, y, x + w, y + h], fill=col)
        else:
            draw.ellipse([x, y, x + w, y + h], fill=col)
    # faceless figures: head circle + body capsule
    for _ in range(rng.randint(2, 5)):
        fx = rng.randint(150, WIDTH - 150)
        fy = rng.randint(horizon + 120, HEIGHT - 160)
        scale = 0.6 + (fy - horizon) / (HEIGHT - horizon)
        bw, bh = int(70 * scale), int(190 * scale)
        col = tuple(rng.randint(30, 230) for _ in range(3))
        draw.rounded_rectangle([fx - bw, fy, fx + bw, fy + bh], radius=bw, fill=col)
        hr = int(46 * scale)
        draw.ellipse([fx - hr, fy - 2 * hr, fx + hr, fy], fill=_mix(col, (255, 255, 255), 0.5))
    # ball / motif
    bx, by, br = rng.randint(200, WIDTH - 200), rng.randint(horizon, HEIGHT - 200), rng.randint(22, 44)
    draw.ellipse([bx - br, by - br, bx + br, by + br], fill=(250, 250, 250), outline=(30, 30, 30), width=4)
    # per-image noise dots keep bytes distinct even for similar scenes
    for _ in range(300):
        x, y = rng.randint(0, WIDTH - 3), rng.randint(0, HEIGHT - 3)
        draw.rectangle([x, y, x + 2, y + 2], fill=tuple(rng.randint(0, 255) for _ in range(3)))
    # label
    font = _font(28)
    text = f"SYNTHETIC DEMO  {label}"
    draw.rectangle([18, HEIGHT - 62, 18 + 520, HEIGHT - 18], fill=(0, 0, 0))
    draw.text((28, HEIGHT - 58), text, fill=(255, 255, 255), font=font)
    img.save(path, "JPEG", quality=88)


def _write_iptc(path: Path, *, byline, headline, caption, keywords, city, date, rights) -> None:
    info = IPTCInfo(str(path), force=True)
    info["by-line"] = byline
    info["headline"] = headline
    info["caption/abstract"] = caption
    info["keywords"] = keywords
    info["city"] = city
    info["date created"] = date
    info["source"] = SOURCE
    if rights:
        info["copyright notice"] = rights
    out = path.with_suffix(".iptc.jpg")
    info.save_as(str(out))
    out.replace(path)
    stray = Path(str(path) + "~")
    if stray.exists():
        stray.unlink()


# ── Seeding ──────────────────────────────────────────────────────────

def _sha(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def _keywords(tenant: str, spec: dict, photo: tuple) -> list[str]:
    kws: list[str] = []
    if tenant == "government-media-archive":
        caption, people, release, usage, _state = photo
        kws += [f"dept:{spec['dept']}", f"rights:{SEED[tenant]['rights']}", f"usage:{usage}", f"release:{release}"]
        kws += [f"person:{p}" for p in people] + ["government", "public-works"]
    else:
        caption, people, team, extra, _state = photo
        kws += [f"person:{p}" for p in people] + [f"team:{team}"] + list(extra)
        if SEED[tenant]["rights"]:
            kws += [f"rights:{SEED[tenant]['rights']}", f"usage:{SEED[tenant]['usage']}"]
    return kws


def seed_tenant(tenant: str, data_dir) -> dict:
    cfg = demo_tenants.require_tenant(tenant)
    plan = SEED[tenant]
    demo_store.init_tenant(tenant, data_dir)
    media = demo_store.tenant_media_dir(tenant, data_dir)
    created = existing = 0
    n = 0
    with tempfile.TemporaryDirectory(prefix="demo-seed-") as stage_dir:
        stage = Path(stage_dir)
        for spec in plan["events"]:
            for photo in spec["photos"]:
                n += 1
                caption, people, state = photo[0], photo[1], photo[-1]
                path = stage / f"{tenant}_{n:03d}.jpg"
                rng = random.Random(f"{tenant}:{n}")
                synth_jpeg(path, rng, cfg.accent, f"#{n:03d}")
                _write_iptc(
                    path, byline=spec.get("photographer", plan["photographer"]), headline=spec["headline"],
                    caption=caption, keywords=_keywords(tenant, spec, photo),
                    city=spec["city"], date=spec["date"], rights=plan["rights"],
                )
                if demo_store.photo_id_by_hash(tenant, _sha(path), data_dir=data_dir) is not None:
                    existing += 1
                    continue
                result = process_image.process_image(
                    str(path), str(media), watermark_text=cfg.watermark_text
                )
                photo_id = demo_store.ingest_from_pipeline_result(
                    tenant, result, data_dir=data_dir, actor_role=INGEST_ROLE
                )
                demo_store.add_audit_event(
                    tenant, photo_id, "metadata_reviewed", REVIEW_ROLE,
                    "Synthetic review of caption and rights fields", data_dir=data_dir,
                )
                if state in ("published", "dnp"):
                    demo_store.set_state(
                        tenant, photo_id, "published", state == "dnp", PUBLISH_ROLE,
                        data_dir=data_dir,
                    )
                created += 1
    return {"created": created, "existing": existing}


def seed_all(data_dir) -> dict:
    root = demo_store.data_root(data_dir)  # validates; refuses unsafe locations
    return {t.slug: seed_tenant(t.slug, root) for t in demo_tenants.list_tenants()}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", default=os.environ.get("DEMO_DATA_DIR"),
                        help="target directory (default: $DEMO_DATA_DIR)")
    args = parser.parse_args(argv)
    if not args.data_dir:
        parser.error("--data-dir or DEMO_DATA_DIR is required")
    try:
        summary = seed_all(args.data_dir)
    except demo_store.DemoConfigError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    for slug, counts in summary.items():
        print(f"{slug}: created={counts['created']} existing={counts['existing']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
