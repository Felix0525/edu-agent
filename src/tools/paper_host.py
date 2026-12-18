"""Start the existing MCP server with validated input and EXIF-aligned prompt images."""

import base64
from contextlib import ExitStack
from io import BytesIO
import json
import os
import sys
from pathlib import Path
from time import perf_counter

from PIL import Image, ImageOps

skill, run = map(Path, sys.argv[1:3])
sys.path.insert(0, str(skill / "runtime"))
from paper_reset_mcp import ResetTools, encode_reference, reference_display_size, serve


def prepare_images():
    pixels = 0
    pages = []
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
                    path = dest
                pages.append(path)
    return pages


def preview(image, limits):
    """Produce a display copy only when Pi won't need a second resize."""
    side, budget = limits
    size = list(image.size)
    target = reference_display_size(size, side)
    if target == size or "transparency" in image.info or getattr(image, "is_animated", False):
        return None
    if image.mode not in ("RGB", "L", "1", "P"):
        if image.mode != "RGBA" or image.getchannel("A").getextrema() != (255, 255):
            return None
    rgb = image if image.mode == "RGB" else image.convert("RGB")
    data, mime, _ = encode_reference(rgb, target, True)
    if (data.tell() + 2) // 3 * 4 >= budget:
        return None
    return data.getvalue(), mime, {
        "originalWidth": size[0], "originalHeight": size[1], "width": target[0], "height": target[1],
    }


def prepare_previews(pages, limits, temporary):
    # Pi appends all prompt hints together. If it must handle any page itself,
    # leave the whole batch to Pi so mixed sizes cannot reorder those hints.
    started = perf_counter()
    root = run / "work" / "prompt"
    previews = {}

    def publish(path, data):
        # These files only bridge Python and Node. Never replace an input or
        # an EXIF-corrected image, or keep another set of pages after the run.
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as output:
            temporary.callback(path.unlink, missing_ok=True)
            output.write(data)

    for path in pages:
        with Image.open(path) as image:
            if max(image.size) <= limits[0]:
                if (path.stat().st_size + 2) // 3 * 4 >= limits[1]:
                    return
                continue
            result = preview(image, limits)
        if not result:
            return
        data, mime, dimensions = result
        key = f"{path.parent.name}/{path.name}"
        publish(root / (key + ".preview"), data)
        previews[key] = {"mimeType": mime, **dimensions}
    if previews:
        manifest = {"previews": previews, "preview_ms": round((perf_counter() - started) * 1000, 3)}
        publish(root / "previews.json", json.dumps(manifest).encode())


class PaperHost(ResetTools):
    def call(self, name, args):
        reply = super().call(name, args)
        if name == "mark_and_compare_image" and self.reference_limits:
            self.prepare_comparison(reply)
        return reply

    def prepare_comparison(self, reply):
        # Only touch the attachments already admitted by attach_regions. The
        # evidence files, drawing coordinates and original byte budget stay intact.
        started = perf_counter()
        previews = {}
        remaining = int(os.environ.get("PAPER_MCP_IMAGE_BYTES", "6000000"))
        blocks = reply["content"]
        for block in blocks:
            if block["type"] != "image":
                continue
            encoded = block["data"]
            remaining -= len(encoded) // 4 * 3 - encoded.count("=", -2)
        for i, block in enumerate(blocks):
            if block["type"] != "image":
                continue
            try:
                raw = base64.b64decode(block["data"])
                with Image.open(BytesIO(raw)) as image:
                    result = preview(image, self.reference_limits)
            except (OSError, ValueError):
                continue
            if not result:
                continue
            data, mime, dimensions = result
            if len(data) > len(raw) + remaining:
                continue
            remaining += len(raw) - len(data)
            blocks[i] = {"type": "image", "mimeType": mime, "data": base64.b64encode(data).decode("ascii")}
            previews[i] = dimensions
        if previews:
            reply["_meta"] = {"previews": previews, "preview_ms": round((perf_counter() - started) * 1000, 3)}


try:
    pages = prepare_images()
    tools = PaperHost(skill, run, sys.argv[3:])
except (Image.DecompressionBombError, OSError, ValueError, SyntaxError):
    # Distinct exit code allows the HTTP layer to report invalid input without raw stderr.
    raise SystemExit(2)

with ExitStack() as temporary:
    if tools.reference_limits:
        try:
            prepare_previews(pages, tools.reference_limits, temporary)
        except (OSError, ValueError):
            # Discard even a partially written manifest before the handshake.
            temporary.close()
    serve(tools, tools.specs)
