"""Optional extra listing images: a raw photo the team picks in the Studio Inspector, fitted to the listing format
(4:5, 1200x1500) and pushed to Shopify after the 4 generated shots. Never required."""
import io

from PIL import Image, ImageOps

W, H = 1200, 1500


def fit_45(data: bytes) -> tuple[bytes, str]:
    """Return (jpeg bytes, how). Close to 4:5 -> centre crop; otherwise the whole photo is kept and padded with its own
    edge colour, so the product is never cut off."""
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    r, want = im.width / im.height, W / H
    if abs(r - want) / want <= 0.12:
        out, how = ImageOps.fit(im, (W, H), Image.LANCZOS), "cropped to 4:5"
    else:
        px = [im.getpixel(xy) for xy in ((0, 0), (im.width - 1, 0), (0, im.height - 1), (im.width - 1, im.height - 1))]
        bg = tuple(sorted(c[i] for c in px)[2] for i in range(3))      # median corner colour
        fitted = ImageOps.contain(im, (int(W * 0.92), int(H * 0.92)), Image.LANCZOS)
        out = Image.new("RGB", (W, H), bg)
        out.paste(fitted, ((W - fitted.width) // 2, (H - fitted.height) // 2))
        how = "fitted to 4:5 with matching padding (nothing cropped)"
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=92)
    return buf.getvalue(), how
