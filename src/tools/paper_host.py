"""Start the existing MCP server with validated input and EXIF-aligned prompt images."""

import sys
from pathlib import Path

from PIL import Image, ImageOps

skill, run = map(Path, sys.argv[1:3])
sys.path.insert(0, str(skill / "runtime"))
from paper_reset_mcp import ResetTools, serve


def prepare_images():
    pixels = 0
    for group in ("image", "paper", "answer"):
        folder = run / "input" / group
        if group != "image" and not folder.is_dir():
            continue
        for path in sorted(folder.iterdir()):
            with Image.open(path) as image:
                if image.format != {".jpg": "JPEG", ".png": "PNG"}.get(path.suffix):
                    raise ValueError("Image format differs from the declared MIME type")
                pixels += image.width * image.height
                if image.width * image.height > 32_000_000 or pixels > 100_000_000:
                    raise ValueError("Input pixel limit exceeded")
                if group != "image":
                    # ResetTools fully decodes only the localization images at startup.
                    image.load()
                if image.getexif().get(274, 1) in range(2, 9):
                    dest = run / "work" / "prompt" / group / path.name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    options = {"quality": 95, "subsampling": 0} if path.suffix == ".jpg" else {}
                    ImageOps.exif_transpose(image).convert("RGB").save(dest, **options)


try:
    prepare_images()
    tools = ResetTools(skill, run, sys.argv[3:])
except (Image.DecompressionBombError, OSError, ValueError, SyntaxError):
    # Distinct exit code allows the HTTP layer to report invalid input without raw stderr.
    raise SystemExit(2)

serve(tools, tools.specs)
