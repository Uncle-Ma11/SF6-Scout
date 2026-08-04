# PyInstaller spec for the Windows build.  Driven by packaging/build.py, which also copies
# the Chromium and OCR-model trees in afterwards — see that file for the full sequence.
#
# One-FOLDER, deliberately, not one-file.  A one-file build re-extracts ~1.5 GB to a temp
# directory on every launch, which is slow, and a self-extracting executable of that shape
# is the pattern antivirus heuristics distrust most.  A folder also lets the two big asset
# trees sit beside the exe where the launcher can find them.
#
# collect_all() rather than a curated import list: paddle loads its own DLLs and imports
# submodules dynamically, so static analysis cannot see most of it, and there is no
# community hook for it.  The blunt instrument costs disk, which this build does not care
# about, and buys a far better chance of the thing actually running.

from pathlib import Path

from PyInstaller.utils.hooks import collect_all, copy_metadata

SPEC_DIR = Path(SPECPATH).resolve()
PROJECT = SPEC_DIR.parent
SRC = PROJECT / "src"

datas = []
binaries = []
hiddenimports = []

# The OCR stack, Playwright's node driver, and playwright_stealth's JS payload.  Missing
# any one of these produces a build that starts and then fails the moment it is asked to
# read a screen or open a page.
#
# playwright_stealth is the non-obvious one and it is not optional: its Python module gets
# frozen into the archive like any import, but the .js files it reads at runtime are data,
# and without them stealth silently declines to apply ("playwright-stealth not applied").
# Buckler's then 403s every profile route, so the app signs in perfectly and cannot fetch a
# single opponent.  Caught by running the first build with --self-test.
#
# Cython is here for the same reason and is just as non-obvious: paddle reaches for it at
# runtime, and its modules get frozen, but the 42 .cpp/.pyx files under Cython/Utility are
# data.  Without them the OCR engine raises FileNotFoundError on CppSupport.cpp the first
# time it is asked to read anything — i.e. on the first VS screen, not at startup.
for package in ("paddle", "paddleocr", "paddlex", "playwright", "playwright_stealth",
                "Cython"):
    pkg_datas, pkg_binaries, pkg_hidden = collect_all(package)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

# Installed-package METADATA, which is a separate thing from the package itself and is not
# collected with it.  paddlex gates every pipeline behind its own dependency audit, and that
# audit is built on importlib.metadata: it reads its own dist-info for the extras it
# declares, then asks importlib.metadata.version() about each dependency.  A frozen app has
# no dist-info at all, so every answer is PackageNotFoundError and the audit concludes that
# nothing is installed — "A dependency error occurred during pipeline creation", raised the
# first time OCR is used.  recursive=True brings the dependencies' metadata along too, which
# is what the version lookups actually read.
datas += copy_metadata("paddlex", recursive=True)
datas += copy_metadata("paddleocr", recursive=True)

# recursive=True follows Requires-Dist, but paddlex gates OCR behind an *extra*, and extras
# are not followed — so the packages it actually audits (shapely, pyclipper, pypdfium2 and
# the rest of ocr-core) arrive with no metadata and the audit fails.
#
# Rather than hand-maintain that list against a dependency's private grouping, copy the
# metadata of every dependency paddlex and paddleocr declare — required or extra — that is
# genuinely installed here.  Several of the extras are NOT installed in a working source
# install (einops, ftfy, sentencepiece and others are absent, and OCR runs fine regardless),
# so "installed in the build environment" is precisely the right filter: it reproduces the
# metadata view that the audit already passes against when running from source.
import importlib.metadata as _metadata
import re as _re

_declared = set()
for _dist in ("paddlex", "paddleocr"):
    for _spec in _metadata.requires(_dist) or []:
        _name = _re.split(r"[<>=!~\[;( ]", _spec.strip())[0]
        if _name:
            _declared.add(_name)

for _name in sorted(_declared):
    try:
        datas += copy_metadata(_name)
    except Exception:
        pass  # not installed — an optional extra the audit does not expect to find either

# The app's own presets — anchor templates, the normalized reading-area reference and the
# spinner icons.  These are found via Path(__file__).parent / "presets" at runtime, so they
# have to land inside the package directory, not at the bundle root.
datas += [(str(SRC / "sf6_scout" / "presets"), "sf6_scout/presets")]

# sf6_scout's own modules are NOT listed here, deliberately.  Static analysis finds all of
# them on its own: every import in this package is a literal statement — at module level or
# lazily inside a function, both of which PyInstaller follows — and there is no
# importlib.import_module, no __import__, no string-keyed module lookup anywhere in src/.
# cli.py's dispatch table holds direct function references, not names.
#
# This used to carry `collect_submodules("sf6_scout")` as insurance.  It was doing nothing:
# that helper walks the package through the build process's own import system, and
# sf6_scout is not installed in the build environment — pathex steers PyInstaller's graph
# search, not that call — so it silently returned [].  Worth keeping it gone rather than
# fixing it, for a reason that only showed up once it was investigated: had it worked, it
# would have force-included build_id.py, a module nothing imported, and hidden the fact
# that it was dead.  Leaving reachability to the analysis makes each build a free check on
# it.  If a dynamic import is ever introduced here, name the module explicitly below —
# and expect SF6Scout-selftest.exe to be what actually catches the omission, since it
# tests whether things load rather than guessing what might be needed.
hiddenimports += ["dxcam", "mss"]


a = Analysis(
    [str(SPEC_DIR / "launcher.py")],
    pathex=[str(SRC)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],          # nothing trimmed: size is not a constraint here, risk is
    noarchive=False,
)

pyz = PYZ(a.pure)

# The .exe's own icon — what Explorer, the taskbar and a Start-menu pin show, i.e. the
# app's identity *before* it is running and the only one a user sees while deciding
# whether to trust a 1.3GB download from a stranger. Windows reads it out of the binary,
# so unlike the window/tray icon it cannot be loaded at runtime and must be a real .ico
# with several sizes embedded (16 through 256; supply only 256 and Explorer's list views
# get a blurry downscale). Generate it with tools/make_icons.py.
#
# Optional on purpose: PyInstaller raises on a missing icon path, and a build that fails
# because nobody has drawn a logo yet would be a silly way to block a release. Without it
# both executables keep PyInstaller's default icon.
_app_icon = SRC / "sf6_scout" / "presets" / "app-icon.ico"
APP_ICON = str(_app_icon) if _app_icon.exists() else None

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SF6Scout",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,            # UPX compression is a reliable way to get flagged as malware
    console=False,        # windowed: the GUI is the interface, errors go to the log file
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=APP_ICON,
)

# A second executable from the same analysis, differing only in having a console.  The app
# above is windowed and therefore has no stdout, so it cannot report on itself; this one
# runs launcher.self_test() (selected by its filename) and prints the result where someone
# can read it.  It costs a bootloader — everything else is shared through COLLECT — and it
# is what turns "it just doesn't work" from a user into a diagnosis.
exe_selftest = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SF6Scout-selftest",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=APP_ICON,
)

coll = COLLECT(
    exe,
    exe_selftest,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="SF6Scout",
)
