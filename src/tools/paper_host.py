"""Start the existing MCP server with validated input and EXIF-aligned prompt images."""

import sys
from pathlib import Path

from PIL import Image, UnidentifiedImageError

skill, run = map(Path, sys.argv[1:3])
sys.path.insert(0, str(skill / "runtime"))
from paper_reset_mcp import ResetTools, serve

source = sorted((run / "input" / "image").iterdir())
rotated = []
pixels = 0
try:
    for path in source:
        with Image.open(path) as image:
            if image.format != {".jpg": "JPEG", ".png": "PNG"}[path.suffix]:
                raise ValueError("Image format differs from the declared MIME type")
            pixels += image.width * image.height
            if image.width * image.height > 32_000_000 or pixels > 100_000_000:
                raise ValueError("Input pixel limit exceeded")
            if image.getexif().get(274, 1) in range(2, 9):
                rotated.append(path)
    tools = ResetTools(skill, run, sys.argv[3:])
except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
    # Distinct exit code allows the HTTP layer to report invalid input without raw stderr.
    raise SystemExit(2)

for path in rotated:
    image = tools.v4.images[path.stem]
    image.save(run / "work" / path.name,
               **({"quality": 95, "subsampling": 0} if path.suffix == ".jpg" else {}))
serve(tools, tools.specs)
