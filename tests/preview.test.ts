import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import { formatDimensionNote } from "@earendil-works/pi-coding-agent";
import { imageStart } from "../src/agent/image-trace.js";
import { paperSkill, preparePaper, type PaperInput } from "../src/tools/paper.js";

const python = process.env.PYTHON || "python";
const [paper, small, card, answer, rotated, transparent] = execFileSync(python, ["-B", "-c", `
from PIL import Image
import base64, io
def emit(im, **options):
    out = io.BytesIO()
    im.save(out, "PNG", **options)
    print(base64.b64encode(out.getvalue()).decode())
for size in [(2500, 125), (80, 40), (120, 2400), (2200, 220)]:
    emit(Image.new("RGB", size, "white"))
exif = Image.Exif()
exif[274] = 6
emit(Image.new("RGB", (2500, 125), "white"), exif=exif)
emit(Image.new("RGBA", (2100, 120), (255, 255, 255, 50)))
`], { encoding: "utf8" }).trim().split(/\s+/).map(data => ({ data, mime_type: "image/png" as const }));

function note(originalWidth: number, originalHeight: number, width: number, height: number) {
  return formatDimensionNote({
    originalWidth, originalHeight, width, height, wasResized: true, mimeType: "image/png", data: "",
  });
}

async function prepare(t: TestContext, input: PaperInput, defaultResize: boolean) {
  const run = await mkdtemp(join(tmpdir(), "edu-preview-"));
  const signal = new AbortController().signal;
  const prepared = await preparePaper(python, run, paperSkill, input, signal, defaultResize);
  t.after(async () => {
    await prepared.close();
    await rm(run, { recursive: true, force: true });
  });
  async function call(name: string, args: object) {
    const tool = prepared.tools.find(tool => tool.name === name)!;
    return (await tool.execute(name, args, signal, undefined, undefined!)).content;
  }
  return { run, call, images: prepared.images, prompt: prepared.prompt, previewMs: prepared.previewMs };
}

test("prompt previews preserve paper/card/answer order, original inputs and Pi hints", async t => {
  const { run, prompt, images } = await prepare(t, {
    paper_images: [paper, small], question_card_images: [card], answer_images: [answer],
  }, true);
  assert.deepEqual(imageStart(images, 0)?.before.map(i => i.size), [[2000, 100], [80, 40], [100, 2000], [2000, 200]]);
  assert.equal(images[1].data, small.data);
  assert.deepEqual(prompt.split("\n\n").at(-1)?.split("\n"), [
    note(2500, 125, 2000, 100), note(120, 2400, 100, 2000), note(2200, 220, 2000, 200),
  ]);
  for (const [dir, page] of [["paper", paper], ["image", card], ["answer", answer]] as const) {
    assert.equal(await readFile(join(run, "input", dir, "000001.png"), "base64"), page.data);
  }
});

test("startup coordinates are based on the EXIF-corrected dimensions", async t => {
  const { run, images, prompt, previewMs } = await prepare(t, { paper_images: [rotated] }, true);
  assert.deepEqual(imageStart(images, 0)?.before[0].size, [100, 2000]);
  assert(prompt.endsWith(note(125, 2500, 100, 2000)!));
  assert(typeof previewMs === "number" && previewMs >= 0);
  assert.equal(await readFile(join(run, "input/image/000001.png"), "base64"), rotated.data);
});

test("mixed batch defers all hints to Pi if transparency or the strict byte limit requires it", async t => {
  // Valid PNG followed by padding to exactly 4.5 MiB of Base64, within the pixel limit.
  const padded = Buffer.alloc(4.5 * 1024 * 1024 * 3 / 4);
  Buffer.from(small.data, "base64").copy(padded);
  for (const other of [transparent, { ...small, data: padded.toString("base64") }]) {
    const batch = [paper, other, card];
    const { images, prompt, previewMs } = await prepare(t, { paper_images: batch }, true);
    assert.equal(previewMs, undefined);
    assert(!prompt.includes("[Image: original"));
    assert(images.every((im, i) => im.data === batch[i].data));
  }
});

for (const enabled of [true, false]) {
  test(`comparison uses original coordinates and per-image hints with defaultResize=${enabled}`, async t => {
    const { run, call, images, prompt } = await prepare(t, { paper_images: [paper] }, enabled);
    const size = enabled ? [2000, 100] : [2500, 125];
    const hint = note(2500, 125, 2000, 100);
    assert.deepEqual(imageStart(images, 0)?.before[0].size, size);
    assert.equal(prompt.includes("[Image: original"), enabled);
    if (!enabled) assert.equal(images[0].data, paper.data);

    // Both the box and the local crop start beyond the preview's right edge.
    const draft = "work/draft.json";
    const page = { input_image_index: 1 };
    await writeFile(join(run, draft), JSON.stringify({
      subject: "数学", materials: [], input_images: [{ ...page, questions: [{
        ...page, id: 1, question_code: "1", question_stem: "1 + 1 = ___",
        question_parts: [{ ...page, bbox: [2110, 2, 2300, 35] }],
        answers: [{ ...page, index: 1, type: "填空题", answer_stem: "1 + 1 = 【第1作答位】",
          standard_answer: "2", answer_parts: [{ ...page, bbox: [2225, 5, 2295, 30] }] }],
      }] }],
    }));
    const region = [2220, 0, 2300, 80];
    const plan = [page, { ...page, region }];
    const result = await call("mark_and_compare_image", { draft, plan, images: "both" });
    const [first, ...attachments] = result;
    assert(first.type === "text");
    const { attachment_items: items } = JSON.parse(first.text);
    assert(Array.isArray(items), first.text);
    assert.deepEqual(items.map((i: { kind: string }) => i.kind), ["marked", "marked", "original", "original"]);
    assert.deepEqual(items[0].region, [0, 0, 2500, 125]);
    assert.deepEqual(items[1].region, region);
    assert.deepEqual(imageStart(attachments, 0)?.before.map(i => i.size), [size, [80, 80], size, [80, 80]]);
    const pair = enabled ? ["image", hint, "image"] : ["image", "image"];
    assert.deepEqual(attachments.map(b => b.type === "text" ? b.text : b.type), [...pair, ...pair]);
    const original = await call("read_image", { plan: [page] });
    assert.deepEqual(imageStart(original, 0)?.before[0].size, [2500, 125]);
  });
}
