"""Make up land certificates for the made-up Gen 1 farmers, through Odoo.

Run inside an Odoo shell of the Gen 1 instance (see README.md):

    APPLY=1 odoo shell -d <database> --no-http < synthetic_gen1_documents.py

Without APPLY=1 it only says what it would do and writes nothing.

Each land of a made-up farmer (res_partner.comment = 'synthetic: openg2p-data') that
says a certificate was provided (certficate_provided) and has none yet gets one, the
way Gen 1's ODK importer adds it (g2p_odk_importer_ati, process_land_certificate):

- a storage.file in the document store Gen 1 uses for registry documents, tagged
  "Land Certificate", on the farmer (registrant_id, so in supporting_documents_ids);
- the land's land_certificate pointing at it.

The file is a picture of a made-up certificate, marked SYNTHETIC, as WebP or JPEG in
about the shares production has (by file name, about 60% WebP and 40% JPEG), and a
few hundred KB like a phone photo. Everything goes through the ORM, so the document
store writes the file (filesystem or S3/MinIO) and Gen 1's change log logs the land's
change when it has a rule for lands.

Settings (environment variables):
  APPLY=1            write; otherwise a dry run
  SHARE=0.76         also give a certificate to this share of lands that don't say one
                     was provided (default 0: only lands with certficate_provided)
  WEBP_SHARE=0.6     share of certificates saved as WebP, the rest as JPEG
  SEED=1             the same seed makes the same choices
  LIMIT=n            at most n certificates
"""

import base64
import io
import os
import random

from PIL import Image, ImageDraw, ImageFont
from PIL import WebPImagePlugin  # noqa: F401  Odoo stops Pillow loading plugins on its own (tools/image.py)

MARK = "synthetic: openg2p-data"
TAG = "Land Certificate"

apply = os.environ.get("APPLY") == "1"
share = float(os.environ.get("SHARE", "0"))
webp_share = float(os.environ.get("WEBP_SHARE", "0.6"))
limit = int(os.environ["LIMIT"]) if os.environ.get("LIMIT") else None
rng = random.Random(int(os.environ.get("SEED", "1")))

# Odoo's shell gives env; the ATI websub module would otherwise queue each land
# change for the datashare subscribers
env = env(context=dict(env.context, ati_skip_websub_enqueue=True))  # noqa: F821 (Odoo shell)


def document_store():
    store = env["ir.config_parameter"].sudo().get_param("g2p_registry_documents.document_store")
    if store:
        return env["storage.backend"].browse(int(store))
    default = env.ref("storage_backend.default_storage_backend", raise_if_not_found=False)
    return default or env["storage.backend"].search([], limit=1)


def font(size):
    for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def certificate(land, farmer):
    """The made-up certificate as (bytes, extension, mimetype)."""
    w, h = 1600, 1200
    # a paper-coloured page with grain, so it compresses like a photo, not a flat drawing
    noise = Image.effect_noise((w, h), rng.uniform(18, 30)).convert("L")
    paper = Image.merge("RGB", [noise.point(lambda v, o=o: min(255, 175 + v // 3 + o)) for o in (12, 6, -8)])
    d = ImageDraw.Draw(paper)
    d.rectangle([40, 40, w - 40, h - 40], outline=(60, 50, 30), width=6)
    d.text((w // 2, 120), "LAND HOLDING CERTIFICATE", font=font(64), fill=(40, 30, 20), anchor="mm")
    rows = [
        ("Holder", farmer.name or ""),
        ("Farmer ID", farmer.farmer_id or ""),
        ("Land ID", land.land_id or ""),
        ("Kebele", land.land_kebele.name if land.land_kebele else (farmer.kebele.name if farmer.kebele else "")),
        ("Area", f"{land.total_land_area or 0:g} ha"),
        ("Ownership", land.ownership_type or ""),
    ]
    for i, (label, value) in enumerate(rows):
        y = 260 + i * 110
        d.text((140, y), f"{label}:", font=font(42), fill=(70, 60, 40))
        d.text((560, y), str(value), font=font(42), fill=(20, 20, 20))
    stamp = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(stamp).text((w // 2, h // 2), "SYNTHETIC", font=font(220), fill=(200, 30, 30, 90), anchor="mm")
    page = Image.alpha_composite(paper.convert("RGBA"), stamp.rotate(rng.uniform(15, 30), center=(w // 2, h // 2)))
    page = page.convert("RGB").rotate(rng.uniform(-3, 3), expand=True, fillcolor=(90, 80, 70))
    buf = io.BytesIO()
    if rng.random() < webp_share:
        page.save(buf, "WEBP", quality=rng.randint(75, 90))
        return buf.getvalue(), "webp", "image/webp"
    page.save(buf, "JPEG", quality=rng.randint(80, 92))
    return buf.getvalue(), "jpg", "image/jpeg"


store = document_store()
Tag = env["g2p.document.tag"].sudo()
tag = Tag.search([("name", "=", TAG)], limit=1) or (Tag.create({"name": TAG}) if apply else Tag)

env.cr.execute(
    """SELECT l.id FROM g2p_land_information l JOIN res_partner p ON p.id = l.partner_id
        WHERE p.comment = %s AND l.land_certificate IS NULL ORDER BY l.id""",
    [MARK],
)
lands = env["g2p.land.information"].browse([r[0] for r in env.cr.fetchall()])
todo = lands.filtered(lambda land: land.certficate_provided or rng.random() < share)
if limit is not None:
    todo = todo[:limit]

print(f"Document store: {store.name} ({store.backend_type})")
print(f"Made-up lands without a certificate: {len(lands)}; to get one: {len(todo)}"
      + ("" if apply else "  (dry run: APPLY=1 to write)"))

made = {"webp": 0, "jpg": 0}
size = 0
for n, land in enumerate(todo, 1):
    farmer = land.partner_id
    data, ext, mimetype = certificate(land, farmer)
    made[ext] += 1
    size += len(data)
    if not apply:
        continue
    doc = env["storage.file"].sudo().create({
        # lower case: g2p_documents serves /storage.file/<slug> only when the slug, which
        # is lower case, starts with the file name
        "name": f"{(land.land_id or f'land-{land.id}').lower()}.{ext}",
        "backend_id": store.id,
        "data": base64.b64encode(data),
        "tags_ids": [(4, tag.id)],
        "registrant_id": farmer.id,
    })
    land.write({"land_certificate": doc.id, "certficate_provided": True})
    if n % 50 == 0:
        env.cr.commit()
        print(f"  {n} done")

if apply:
    env.cr.commit()
else:
    env.cr.rollback()
print(f"{'Made' if apply else 'Would make'} {sum(made.values())} certificates "
      f"({made['webp']} WebP, {made['jpg']} JPEG), {size / 1024 / 1024:.1f} MB in all")
