"""Turn one master image into every icon file the app and the installer need.

Windows wants the same mark at wildly different sizes, from a 16px tray glyph to a 256px
desktop tile, and it will not do the resizing well on your behalf — a logo downscaled to
16px in one step is mush. So this renders each size from the master separately and writes:

    src/sf6_scout/presets/app-icon.ico        <- the EXECUTABLE's icon (multi-size)
    src/sf6_scout/presets/app-icon-16.png     <- the WINDOW and TRAY icon, per size
    src/sf6_scout/presets/app-icon-24.png       (Qt picks the closest and the small ones
    ...                                          have to be their own files to survive)
    src/sf6_scout/presets/app-icon-256.png

Both destinations are already shipped: ``presets/`` is bundled by the PyInstaller spec, and
the spec picks up ``app-icon.ico`` automatically once it exists.

Usage
-----
    python tools/make_icons.py path/to/master.png
    python tools/make_icons.py master.svg --check    # report only, write nothing

The master should be **square**, at least 512px (1024 preferred), with a transparent
background. SVG needs cairosvg installed; otherwise export a large PNG first.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PRESETS = Path(__file__).resolve().parent.parent / "src" / "sf6_scout" / "presets"
STEM = "app-icon"

# What Windows actually asks for. 16 is the tray and the title bar, 32 the taskbar, 48 the
# Explorer list, 256 the desktop and the Alt-Tab card at high DPI.
PNG_SIZES = (16, 24, 32, 48, 64, 128, 256)
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)

# Below this the mark stops being a mark and starts being four grey pixels.
_MIN_MASTER = 256


def _load(path: Path):
    from PIL import Image

    if path.suffix.lower() == ".svg":
        try:
            import cairosvg  # noqa: PLC0415
        except ImportError:
            raise SystemExit(
                "SVG master needs cairosvg (pip install cairosvg), or export a "
                "1024x1024 PNG and pass that instead."
            ) from None
        import io

        png = cairosvg.svg2png(url=str(path), output_width=1024, output_height=1024)
        return Image.open(io.BytesIO(png)).convert("RGBA")
    return Image.open(path).convert("RGBA")


def trim_matte(master, thresh: int = 40):
    """Make the flat background *outside* the artwork transparent.

    Logos are routinely exported onto a white card, which then travels with them: the
    rounded corners a designer drew turn into a white L-shape framing the icon on every
    dark taskbar. The matte is flood-filled from the four corners rather than matched by
    colour globally, so highlights of the same colour *inside* the artwork — a white
    glint, a sparkle — survive, which a global replace would punch holes in.
    """
    from PIL import Image, ImageDraw

    rgb = master.convert("RGB")
    w, h = rgb.size
    scratch = rgb.copy()
    sentinel = (255, 0, 255)
    for xy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
        if scratch.getpixel(xy) != sentinel:
            ImageDraw.floodfill(scratch, xy, sentinel, thresh=thresh)
    alpha = master.getchannel("A").copy()
    px, ap = scratch.load(), alpha.load()
    cleared = 0
    for y in range(h):
        for x in range(w):
            if px[x, y] == sentinel:
                ap[x, y] = 0
                cleared += 1
    out = Image.merge("RGBA", (*master.convert("RGB").split(), alpha))
    return out, cleared / (w * h)


def _warn(master) -> list[str]:
    """Things that will look wrong later, said now while they are cheap to fix."""
    out = []
    w, h = master.size
    if w != h:
        out.append(f"master is {w}x{h}, not square — Windows will letterbox or stretch it")
    if min(w, h) < _MIN_MASTER:
        out.append(f"master is only {min(w, h)}px; 512+ (1024 ideal) keeps 256px crisp")
    alpha = master.getchannel("A")
    if alpha.getextrema()[0] == 255:
        out.append("master has no transparency — the icon will be a solid square, which "
                   "reads as a placeholder on both the taskbar and the desktop")
    # A mark that is one flat colour disappears into a taskbar of the same shade. Windows
    # 11 ships light and dark and the user can switch at any time.
    rgb = master.convert("RGB").getcolors(maxcolors=1 << 24) or []
    if len(rgb) <= 2:
        out.append("master is essentially one colour — it will vanish on a taskbar of "
                   "that shade; give it an outline or a second tone")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("master", type=Path, help="square PNG (or SVG) to render from")
    ap.add_argument("--check", action="store_true",
                    help="report what would be written, and any problems, then stop")
    ap.add_argument("--trim-matte", action="store_true",
                    help="flood-fill the flat background from the corners to transparent "
                         "(for a logo exported onto a white or solid card)")
    args = ap.parse_args()

    if not args.master.exists():
        print(f"no such file: {args.master}", file=sys.stderr)
        return 2

    from PIL import Image

    master = _load(args.master)
    print(f"master : {args.master}  {master.size[0]}x{master.size[1]}")
    if args.trim_matte:
        master, share = trim_matte(master)
        print(f"  trimmed matte: {share:.0%} of the canvas is now transparent")
    for w in _warn(master):
        print(f"  WARNING: {w}")

    if args.check:
        print(f"\nwould write to {PRESETS}:")
        print(f"  {STEM}.ico  ({', '.join(str(s) for s in ICO_SIZES)})")
        for s in PNG_SIZES:
            print(f"  {STEM}-{s}.png")
        return 0

    PRESETS.mkdir(parents=True, exist_ok=True)
    # Each size rendered from the MASTER, never from a previous step: chained downscales
    # compound their softening, and 16px has no pixels to spare.
    for s in PNG_SIZES:
        out = PRESETS / f"{STEM}-{s}.png"
        master.resize((s, s), Image.LANCZOS).save(out)
        print(f"  wrote {out.name}")
    ico = PRESETS / f"{STEM}.ico"
    master.save(ico, format="ICO", sizes=[(s, s) for s in ICO_SIZES])
    print(f"  wrote {ico.name}  ({', '.join(str(s) for s in ICO_SIZES)})")

    print("\nDone. The window and tray pick the PNGs up on next launch; the .exe icon "
          "needs a rebuild (python packaging/build.py --zip).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
