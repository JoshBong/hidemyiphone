"""Build standalone HideMyiPhone desktop bundles for macOS and Windows.

Usage:
    python packaging/build.py
"""

from pathlib import Path
import platform
import plistlib
import shutil
import subprocess
import sys

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "packaging"
DIST = ROOT / "dist"
BUILD = ROOT / "build"

# Heavy optional/CLI-only dependencies not imported by hidemyiphone or app.py.
EXCLUDES = [
    "IPython",
    "ipykernel",
    "jedi",
    "parso",
    "matplotlib",
    "numpy",
    "scipy",
    "pandas",
    "fastapi",
    "uvicorn",
    "starlette",
    "typer",
    "tkinter",
    "unittest",
    "pydoc",
]


def draw_icon(size: int = 1024) -> Image.Image:
    """Draw a crisp squircle icon matching hidemyiphone's pulsing blue location pin."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = int(size * 0.08)
    radius = int(size * 0.22)
    # Deep map-slate squircle background
    d.rounded_rectangle((pad, pad, size - pad, size - pad), radius=radius, fill=(32, 39, 58, 255))
    # Subtle road grid lines
    road_col = (56, 68, 96, 255)
    w = max(2, int(size * 0.018))
    d.line((pad + int(size * 0.14), pad, pad + int(size * 0.36), size - pad), fill=road_col, width=w)
    d.line((pad, int(size * 0.62), size - pad, int(size * 0.44)), fill=road_col, width=w)
    d.line((pad + int(size * 0.68), pad, pad + int(size * 0.56), size - pad), fill=road_col, width=w)
    # Outer pulse halo
    cx, cy = size // 2, size // 2
    r_halo = int(size * 0.29)
    d.ellipse((cx - r_halo, cy - r_halo, cx + r_halo, cy + r_halo), fill=(10, 132, 255, 62))
    # White border + Apple-blue pin core
    r_outer = int(size * 0.175)
    r_inner = int(size * 0.13)
    d.ellipse((cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer), fill=(255, 255, 255, 255))
    d.ellipse((cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner), fill=(10, 132, 255, 255))
    return img


def generate_icons() -> Path:
    PKG.mkdir(exist_ok=True)
    png_path = PKG / "icon.png"
    base = draw_icon(1024)
    base.save(png_path)

    if sys.platform == "darwin":
        iconset = PKG / "HideMyiPhone.iconset"
        if iconset.exists():
            shutil.rmtree(iconset)
        iconset.mkdir()
        for sz in (16, 32, 128, 256, 512):
            base.resize((sz, sz), Image.Resampling.LANCZOS).save(iconset / f"icon_{sz}x{sz}.png")
            base.resize((sz * 2, sz * 2), Image.Resampling.LANCZOS).save(iconset / f"icon_{sz}x{sz}@2x.png")
        icns_path = PKG / "icon.icns"
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(icns_path)], check=True)
        shutil.rmtree(iconset)
        return icns_path

    ico_path = PKG / "icon.ico"
    base.save(ico_path, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    return ico_path


def patch_macos_plist(app_path: Path) -> None:
    sys.path.insert(0, str(ROOT))
    import hidemyiphone as core

    plist_path = app_path / "Contents" / "Info.plist"
    with plist_path.open("rb") as f:
        info = plistlib.load(f)
    info["CFBundleDisplayName"] = "HideMyiPhone"
    info["CFBundleName"] = "HideMyiPhone"
    info["CFBundleShortVersionString"] = core.VERSION
    info["CFBundleVersion"] = core.VERSION
    info["LSMinimumSystemVersion"] = "12.0"
    info["CFBundleURLTypes"] = [
        {
            "CFBundleURLName": "me.joshhuang.hidemyiphone",
            "CFBundleURLSchemes": ["hidemyiphone"],
        }
    ]
    info["NSLocalNetworkUsageDescription"] = (
        "HideMyiPhone uses your local Wi-Fi network to reconnect to your iPhone after you unplug the USB cable."
    )
    info["NSLocationWhenInUseUsageDescription"] = (
        "HideMyiPhone can center the map on your current location before you pick a spoofed spot."
    )
    with plist_path.open("wb") as f:
        plistlib.dump(info, f)


def run_smoke_test(binary: Path) -> None:
    out_file = BUILD / "smoke-test.log"
    if out_file.exists():
        out_file.unlink()
    res = subprocess.run([str(binary), f"--smoke-test={out_file}"], timeout=60)
    log = out_file.read_text(encoding="utf-8", errors="replace").strip() if out_file.exists() else ""
    if log:
        print(log)
    if res.returncode != 0 or not log.startswith("SMOKE OK"):
        raise RuntimeError(f"Frozen smoke test failed (rc={res.returncode})")


def main() -> None:
    icon_path = generate_icons()
    sep = ";" if sys.platform == "win32" else ":"

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        f"--icon={icon_path}",
        f"--add-data={ROOT / 'index.html'}{sep}.",
        f"--add-data={ROOT / 'router.js'}{sep}.",
        f"--add-data={ROOT / 'places.tsv.gz'}{sep}.",
        f"--add-data={ROOT / 'site' / 'map.js'}{sep}site",
        "--collect-data=pymobiledevice3",
        "--collect-data=certifi",
        "--collect-data=developer_disk_image",
        "--collect-data=pmd_pytcp",
        "--collect-all=pytun_pmd3",
        "--collect-data=webview",
        "--collect-submodules=webview.platforms",
        "--recursive-copy-metadata=pymobiledevice3",
        "--copy-metadata=pywebview",
        "--hidden-import=ifaddr",
        "--hidden-import=pmd_pytcp",
        "--hidden-import=pymobiledevice3.services.dvt.instruments.dvt_provider",
        "--hidden-import=pymobiledevice3.services.dvt.instruments.location_simulation",
    ]
    for mod in EXCLUDES:
        cmd.append(f"--exclude-module={mod}")

    if sys.platform == "darwin":
        arch = "arm64" if platform.machine() in ("arm64", "aarch64") else "x64"
        cmd += [
            "--onedir",
            "--name=HideMyiPhone",
            "--osx-bundle-identifier=me.joshhuang.hidemyiphone",
            str(ROOT / "app.py"),
        ]
        subprocess.run(cmd, cwd=ROOT, check=True)
        app_path = DIST / "HideMyiPhone.app"
        patch_macos_plist(app_path)

        # Ad-hoc sign so Apple Silicon accepts the modified Info.plist cleanly.
        subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(app_path)], check=True)
        # Smoke-test the actual frozen binary before packaging.
        run_smoke_test(app_path / "Contents" / "MacOS" / "HideMyiPhone")

        zip_path = DIST / f"HideMyiPhone-mac-{arch}.zip"
        if zip_path.exists():
            zip_path.unlink()
        subprocess.run(
            ["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app_path), str(zip_path)],
            check=True,
        )

        dmg_path = DIST / f"HideMyiPhone-mac-{arch}.dmg"
        if dmg_path.exists():
            dmg_path.unlink()
        dmg_stage = BUILD / "dmg-stage"
        if dmg_stage.exists():
            shutil.rmtree(dmg_stage)
        dmg_stage.mkdir(parents=True)
        subprocess.run(["ditto", str(app_path), str(dmg_stage / "HideMyiPhone.app")], check=True)
        (dmg_stage / "Applications").symlink_to("/Applications")
        subprocess.run(
            [
                "hdiutil", "create", "-volname", "HideMyiPhone",
                "-srcfolder", str(dmg_stage), "-ov", "-format", "UDZO", str(dmg_path),
            ],
            check=True,
        )
        print(f"Built {zip_path.name} ({zip_path.stat().st_size / 1e6:.1f} MB) and {dmg_path.name} ({dmg_path.stat().st_size / 1e6:.1f} MB)")
    elif sys.platform == "win32":
        cmd += [
            "--onefile",
            "--name=HideMyiPhone-win-x64",
            "--collect-submodules=pystray",
            str(ROOT / "app.py"),
        ]
        subprocess.run(cmd, cwd=ROOT, check=True)
        exe = DIST / "HideMyiPhone-win-x64.exe"
        run_smoke_test(exe)
        print(f"Built {exe.name} ({exe.stat().st_size / 1e6:.1f} MB)")
    else:
        cmd += ["--onefile", "--name=hidemyiphone-linux", str(ROOT / "app.py")]
        subprocess.run(cmd, cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
