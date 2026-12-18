import assert from "node:assert/strict";
import { link, mkdir, mkdtemp, readFile, readdir, realpath, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import { fileTools } from "../src/agent/workspace.js";

const path = "work/draft.json";
const edit = (oldText: string, newText: string) => ({ oldText, newText });

async function fixture(t: TestContext) {
  const run = await realpath(await mkdtemp(join(tmpdir(), "edu-edit-")));
  t.after(() => rm(run, { recursive: true, force: true }));
  const work = join(run, "work");
  const draft = join(run, path);
  const tool = fileTools(run, join(run, "skills")).find(t => t.name === "edit")!;
  function apply(edits: ReturnType<typeof edit>[], target = path) {
    return tool.execute("test", { path: target, edits }, undefined, undefined, undefined!);
  }
  return { run, work, draft, apply };
}

test("Pi edits a malformed draft in one batch without rewriting Unicode, escapes, BOM or CRLF", async t => {
  const { draft, work, apply } = await fixture(t);
  await mkdir(work);
  const head = '\uFEFF{"text":"① L₁ x² “1—5” \\"例: \\\\frac{1}{2}\\"","id" :17';
  const tail = '"bbox":[1,2,3,4]}';
  await writeFile(draft, head.replace('"id" :17', '"id" 17') + ',\r\n' + tail + ']}');
  const result = await apply([edit(tail + "]}", tail), edit('"id" 17', '"id" :17')]);
  assert.equal(await readFile(draft, "utf8"), head + ',\r\n' + tail);
  assert.deepEqual(await readdir(work), ["draft.json"]);
  assert(!JSON.stringify(result).includes("①"));
  await assert.rejects(apply([edit("17,", "18,")]), /已能解析/);
  assert.equal(await readFile(draft, "utf8"), head + ',\r\n' + tail);
});

test("Pi rejects fuzzy, ambiguous, overlapping or partial repairs and preserves the entire draft", async t => {
  const { draft, work, apply } = await fixture(t);
  await mkdir(work);
  const source = '{"text":"① x² 1—5",,"boxes":[[1,2],[3,4]]]}';
  const first = edit('1—5",,', '1—5",');
  const last = edit("4]]]}", "4]]}");
  await writeFile(draft, source);
  for (const [batch, error] of [
    [[edit('1-5",,', '1-5",'), last], /精确/],
    [[first, edit("]]", "]")], /唯一/],
    [[first, last, edit("3,4]", "3,4")], /overlap/],
    [[first], /仍无法解析/],
    [[first, edit("not present", "")], /精确/],
  ] as const) {
    await assert.rejects(apply([...batch]), error);
    assert.equal(await readFile(draft, "utf8"), source);
    assert.deepEqual(await readdir(work), ["draft.json"]);
  }
  const mixed = '{"q":[1,\n,\n,\r\n2]}';
  await writeFile(draft, mixed);
  await assert.rejects(apply([edit(",\n,\r\n", "\n\r\n")]), /唯一/);
  assert.equal(await readFile(draft, "utf8"), mixed);
});

test("a parseable candidate cannot silently drop fields or change answer and coordinate tokens", async t => {
  const { draft, work, apply } = await fixture(t);
  await mkdir(work);
  for (const [before, after, error] of [
    ['{"a":"x,[]:{}",}', '{"a":"x[]:{}"}', /不得修改/],
    ['{"a":"① L₁ x²",}', '{"a":"1 L1 x2"}', /不得修改/],
    ['{"bbox":[1,2,3,4],}', '{"bbox":[12,3,4]}', /不得修改/],
    ['{"score":2,}', '{"score":3}', /不得修改/],
    ['{"flag":true,}', '{"flag":false}', /不得修改/],
    ['{"a":1,}', '{"b":1}', /不得修改/],
    ['{"a":1,"b":2,}', '{"a":[1,"b",2]}', /不得修改/],
    ['{"a":1,}', '{"a": 1}', /不得修改/],
    ['{"a":1,"\\u0061":2,}', '{"a":1,"\\u0061":2}', /重复字段/],
    ['[1,]', '[1]', /单个 JSON 对象/],
  ] as const) {
    await writeFile(draft, before);
    await assert.rejects(apply([edit(before, after)]), error);
    assert.equal(await readFile(draft, "utf8"), before);
  }
});

test("only the current run's regular draft can be edited, including through filesystem aliases", async t => {
  const { run, draft, work, apply } = await fixture(t);
  const other = join(run, "input");
  await mkdir(other);
  const protectedFile = join(other, "draft.json");
  const broken = '{"a":1,}';
  const fix = [edit("1,}", "1}")];
  await writeFile(protectedFile, broken);
  await symlink(other, work, "junction");
  await assert.rejects(apply(fix), /仅允许/);
  await rm(work);
  await mkdir(work);
  await link(protectedFile, draft);
  await assert.rejects(apply(fix), /仅允许/);
  for (const target of ["work/other.json", "work/answer_sources.json", protectedFile, "work/../input/draft.json"]) {
    await assert.rejects(apply(fix, target), /仅允许/);
  }
  assert.equal(await readFile(protectedFile, "utf8"), broken);
});
