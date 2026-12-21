"""Set the installed app's label and primary icon in the upstream Bazel sources."""
import json
from pathlib import Path
import re
import shutil
import sys

APP_NAME = "TranslateGram"
ICON_DIR = Path(__file__).resolve().parents[1] / "telegram-ios" / "icons"


def update_names(telegram):
    # Bazel generates the application and extension plists from Telegram/BUILD.
    build = telegram / "BUILD"
    source = build.read_text()
    for key in ("CFBundleDisplayName", "CFBundleName"):
        pattern = rf"(<key>{key}</key>\s*<string>)(?:Telegram|{APP_NAME})(</string>)"
        source, count = re.subn(pattern, rf"\g<1>{APP_NAME}\g<2>", source)
        if not count:
            raise ValueError(f"Missing {key} in {build}")
    build.write_text(source)

    # Localized names override the main plist on devices using those languages.
    for path in (telegram / "Telegram-iOS").glob("*.lproj/InfoPlist.strings"):
        original = path.read_text()
        updated = re.sub(
            r'("(?:CFBundleDisplayName|CFBundleName)"\s*=\s*)"[^"]*"',
            rf'\g<1>"{APP_NAME}"', original,
        )
        if updated != original:
            path.write_text(updated)


def update_icons(ios):
    catalog = ios / "DefaultAppIcon.xcassets" / "AppIconLLC.appiconset"
    metadata = catalog / "Contents.json"
    manifest = json.loads(metadata.read_text())
    for slot in manifest["images"]:
        width, height = slot["size"].split("x")
        pixels = float(width) * int(slot["scale"].removesuffix("x"))
        if width != height or not pixels.is_integer():
            raise ValueError(f"Unsupported icon slot: {slot}")
        filename = slot.setdefault("filename", f"TranslateGram-{int(pixels)}.png")
        shutil.copyfile(ICON_DIR / f"{int(pixels)}.png", catalog / filename)
    metadata.write_text(json.dumps(manifest, indent=2) + "\n")

    # The original blue icon can also be explicitly selected in Appearance.
    for target in (ios / "BlueIcon.alticon").glob("*.png"):
        header = target.read_bytes()[:24]
        if header[12:16] != b"IHDR" or header[16:20] != header[20:24]:
            raise ValueError(f"Expected a square PNG: {target}")
        pixels = int.from_bytes(header[16:20], "big")
        shutil.copyfile(ICON_DIR / f"{pixels}.png", target)


if __name__ == "__main__":
    telegram = Path(sys.argv[1]) / "Telegram"
    update_names(telegram)
    update_icons(telegram / "Telegram-iOS")
