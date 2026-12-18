import assert from "node:assert/strict";
import { mkdtemp, readFile, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { ReasoningLog } from "../src/agent/reasoning-log.js";
import { TurnRecorder } from "../src/agent/turn-trace.js";
import { imageEnd, imageStart, requestImages } from "../src/agent/image-trace.js";
import { paperArgs, paperResult } from "../src/tools/paper-trace.js";

const secret = "不可写入记录";
const tokens = { input: 100, output: 20, cacheRead: 300, cacheWrite: 2, totalTokens: 422 };
const usage = { ...tokens, reasoning: 0, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } };

test("image timing handles overlapping calls, incomplete results and private metadata", () => {
  let now = 0;
  const recorder = new TurnRecorder(() => now);
  const data = Buffer.from(secret).toString("base64");
  const image = { type: "image", mimeType: secret, data };
  const jpeg = { type: "image", mimeType: "image/jpeg", data: "/9j/4AAEAwT/wgAICABkAMgA" };
  const pending = imageStart([image, jpeg], 1)!;
  imageEnd(pending, [jpeg], 7);
  assert.deepEqual(pending.before[1].size, [200, 100]);
  assert.equal(pending.before[0].mime, "other");
  assert.equal(pending.after?.length, 1);
  assert.equal(pending.duration_ms, 6);
  assert.equal(imageStart([{ type: "text", text: secret }], 0), undefined);
  assert.equal(imageStart([{ ...jpeg, data: "/9j//w==" }], 0)?.before[0].size, undefined);
  assert.equal(imageStart([jpeg], 0, { preview: NaN })?.preview_ms, undefined);
  assert.equal(imageStart([jpeg], 0, { preview: secret })?.preview_ms, undefined);
  recorder.start();
  for (const id of ["a", "b"]) recorder.toolStart(id, "read_reference_image", {});
  now = 5;
  recorder.toolResult("b", [image], { crop: 1, resize: 0, encode: 0.55, extra: secret });
  now = 6;
  recorder.toolResult("a", [jpeg], { crop: -1, resize: 2, encode: secret });
  now = 11;
  recorder.toolEnd("b", { tool: "read_reference_image", is_error: false }, { content: [jpeg] });
  recorder.toolStart("c", "mark_and_compare_image", {});
  recorder.toolResult("c", [jpeg], 12.345);
  recorder.toolEnd("c", { tool: "mark_and_compare_image", is_error: false }, { content: [jpeg] });
  recorder.end();
  const [a, b, c] = recorder.turns[0].tools;
  assert.equal(c.images?.preview_ms, 12.345);
  assert.equal(c.images?.reference_ms, undefined);
  assert.equal(a.images?.duration_ms, undefined);
  assert.equal(a.images?.reference_ms, undefined);
  assert.deepEqual(b.images?.reference_ms, { crop: 1, resize: 0, encode: 0.55 });
  assert.equal(b.images?.duration_ms, 6);
  assert.deepEqual(b.images?.after?.[0].size, [200, 100]);
  const inline = { type: "image_url", image_url: { url: "data:image/png;base64," + data } };
  assert.deepEqual(requestImages({ messages: [{ content: [inline, inline,
    { type: "image_url", image_url: { url: "https://example.invalid/" + secret } }] }] }),
  { count: 2, base64_bytes: data.length * 2 });
  assert.equal(requestImages(null), undefined);
  const trace = JSON.stringify([pending, recorder.turns]);
  assert(!trace.includes(secret) && !trace.includes(data) && !trace.includes(jpeg.data));
});

test("turn timing uses a single clock, matching parallel tools by ID and ignoring empty deltas", () => {
  let now = 5;
  const recorder = new TurnRecorder(() => now);
  recorder.start();
  now = 10;
  recorder.request();
  recorder.response(429);
  recorder.response(200);
  recorder.chunk({ choices: [{ delta: { content: "", role: "assistant" } }] });
  now = 15;
  recorder.chunk({ choices: [{ delta: { reasoning_content: secret } }] });
  now = 35;
  recorder.chunk({ choices: [{ usage: { prompt_tokens: 402, completion_tokens: 20, reasoning_tokens: 7 } }] });
  recorder.assistant({ stopReason: "toolUse", usage: { ...usage, reasoning: 7 } });
  recorder.toolStart(secret, "read", { limit: 1 });
  recorder.toolStart("b", "read", { limit: 2 });
  now = 40;
  recorder.toolEnd("b", { tool: "read", is_error: true, error_code: "READ_FAILED" }, { content: [{ text: secret }] });
  now = 45;
  recorder.toolEnd(secret, { tool: "read", is_error: false, duration_ms: 9 }, {});
  recorder.end();
  const [turn] = recorder.turns;
  assert.deepEqual(turn.http_statuses, [429, 200]);
  assert.equal(turn.first_output_ms, 15);
  assert.equal(turn.model_duration_ms, 25);
  assert.equal(turn.duration_ms, 40);
  assert.deepEqual(turn.usage, { ...tokens, reasoning: 7 });
  assert.deepEqual(turn.tools.map(tool => [tool.args, tool.duration_ms, tool.ended_ms, tool.error_code]), [
    [{ limit: 1 }, 9, 45, undefined], [{ limit: 2 }, undefined, 40, "READ_FAILED"],
  ]);
  assert(!JSON.stringify(turn).includes(secret));
});

test("failed and retried turns distinguish missing usage, missing reasoning and explicit zero", () => {
  const recorder = new TurnRecorder(() => 0);
  recorder.start();
  recorder.request();
  recorder.chunk({ usage: {} });
  recorder.assistant({ stopReason: "error", usage });
  recorder.end();
  recorder.retry(1);
  recorder.start();
  recorder.request();
  recorder.chunk({ choices: [{ delta: { tool_calls: [{ function: { name: "read" } }] } }],
    usage: { completion_tokens: 20, completion_tokens_details: { reasoning_tokens: 0 } } });
  recorder.assistant({ stopReason: "toolUse", usage });
  recorder.end();
  recorder.start();
  recorder.request();
  recorder.chunk({ usage: { completion_tokens: 20 } });
  recorder.assistant({ stopReason: "stop", usage });
  recorder.end();
  const [error, retry, last] = recorder.turns;
  assert.equal(error.first_output_ms, null);
  assert(!error.usage_reported);
  assert.equal(error.usage, null);
  assert.equal(retry.retry_attempt, 1);
  assert.equal(retry.first_output_ms, 0);
  assert.equal(retry.usage?.reasoning, 0);
  assert.equal(last.retry_attempt, undefined);
  assert.equal(last.usage?.reasoning, null);
});

test("reasoning rows isolate retries, prefer one alias per chunk and retain a partial last turn", async t => {
  const dir = await mkdtemp(join(tmpdir(), "edu-agent-reasoning-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const path = join(dir, "reasoning.jsonl");
  let now = 10;
  const recorder = new TurnRecorder(() => now, new ReasoningLog(path, () => assert.fail("write failed")));
  recorder.start();
  recorder.request();
  recorder.chunk({ choices: [{ delta: { reasoning_content: "甲", reasoning: "duplicate" } }] });
  now = 20;
  recorder.chunk({ choices: [{ delta: { reasoning: "乙", reasoning_text: "duplicate" } }] });
  recorder.assistant({ stopReason: "error", usage });
  recorder.end();
  recorder.retry(1);
  recorder.start();
  recorder.request();
  recorder.chunk({ usage: { completion_tokens: 2, reasoning_tokens: 0 } });
  recorder.assistant({ stopReason: "stop", usage });
  recorder.end();
  recorder.start();
  recorder.request();
  recorder.chunk({ choices: [{ delta: { reasoning_content: {}, reasoning_opaque: secret, content: secret } }] });
  recorder.assistant({ stopReason: "stop", usage });
  recorder.end();
  recorder.start();
  recorder.request();
  recorder.chunk({ choices: [{ delta: { reasoning_text: "🧪" } }] });
  await recorder.close();
  const file = await readFile(path, "utf8");
  if (process.platform !== "win32") assert.equal((await stat(path)).mode & 0o077, 0);
  assert(!file.includes(secret) && !file.includes("duplicate"));
  const rows = file.trimEnd().split("\n").map(line => JSON.parse(line));
  assert.deepEqual(rows.map(row => [row.turn, row.status, row.retry_attempt, row.interrupted, row.reasoning_text]), [
    [1, "text", null, true, "甲乙"], [2, "zero", 1, false, null],
    [3, "unknown", null, false, null], [4, "text", null, true, "🧪"],
  ]);
  assert.equal(rows[0].reasoning_start_ms, 10);
  assert.equal(rows[0].reasoning_end_ms, 20);
  assert.equal(rows[1].reasoning_tokens, 0);
  assert.equal(rows[2].reasoning_tokens, null);
  assert.equal(rows[3].reasoning_chars, 1);
  assert.equal(rows[3].stop_reason, null);
  assert(!JSON.stringify(recorder.turns).includes("甲"));

  // An existing file should be left untouched and a debug I/O failure reported only once.
  let failures = 0;
  const second = new TurnRecorder(() => now, new ReasoningLog(path, () => { failures++; }));
  for (let i = 0; i < 2; i++) {
    second.start();
    second.end();
  }
  await second.close();
  assert.equal(failures, 1);
  assert.equal(await readFile(path, "utf8"), file);
});

test("paper summaries keep allowlisted structure and counts, even with malformed parameters", () => {
  const args = (name: string, raw: unknown) => paperArgs(name, raw, process.cwd(), new Set(["tools.md"]));
  const result = (name: string, value: unknown) => paperResult(name, { content: [
    { type: "text", text: JSON.stringify(value) }, { type: "image", data: secret },
  ] }, false);
  const evidence = result("collect_input_aux_evidence", { input_images: [
    { input_image_index: 3, ocr: { compact_lines: [secret, secret] }, yolo: { candidates: [secret] } },
  ] });
  assert.deepEqual(evidence.input_images, [{ input_image_index: 3, ocr_lines: 2, ocr_tables: 0, yolo_candidates: 1 }]);
  assert.equal(evidence.image_count, 1);
  const detected = result("detect_image", { measurements: [{ candidates: [{ kind: "frame" }, { kind: secret }] }] });
  const detectArgs = args("detect_image", { kinds: ["frame", secret],
    plan: [{ input_image_index: 2 }, { kinds: ["line"], region: [0, 0, 5, secret] }, null] });
  assert.deepEqual(JSON.parse(JSON.stringify(detectArgs)).plan,
    [{ input_image_index: 2, kinds: ["frame"] }, { kinds: ["line"] }, { kinds: ["frame"] }]);
  assert.deepEqual(JSON.parse(JSON.stringify(detected)).regions, [{ candidate_count: 2, candidate_counts: { frame: 1 } }]);
  const patch = args("patch_draft", { updates: [
    { question_id: 1, answer_index: 2, fields: { standard_answer: secret, [secret]: secret } },
    { question_id: 21, question_fields: { type: secret, [secret]: secret } },
  ] });
  assert.deepEqual(patch.updates, [
    { question_id: 1, answer_index: 2, fields: ["standard_answer"] },
    { question_id: 21, question_fields: ["type"] },
  ]);
  const validation = result("validate_draft", { status: "invalid", errors: [
    secret, { code: "missing_essay_type", reason: secret, update: { question_id: 21 } },
    { code: "missing_essay_type", update: { question_id: secret } },
  ], error_count: 30 });
  assert.equal(validation.error_count, 30);
  assert.deepEqual(validation.missing_essay_type, [21]);
  const write = args("write", { path: "work/draft.json", content: secret });
  assert.deepEqual(write, { is_draft: true, content_bytes: Buffer.byteLength(secret) });
  const edit = args("edit", { path: secret, edits: [
    { oldText: secret, newText: secret }, { oldText: "。，", newText: "。" }, null,
  ] });
  assert.deepEqual(edit, {
    is_draft: false, edit_count: 3, old_text_bytes: Buffer.byteLength(secret) + 6, new_text_bytes: Buffer.byteLength(secret) + 3,
  });
  const read = args("read", { path: secret + ".md", offset: secret });
  const reference = args("read_reference_image", { role: secret, page: secret, zoom: secret });
  assert(!JSON.stringify([evidence, patch, validation, write, read, reference]).includes(secret));
});

test("malformed provider counters never reach the trace or aggregate usage", () => {
  const recorder = new TurnRecorder(() => 0);
  recorder.start();
  recorder.request();
  recorder.chunk({ usage: { prompt_tokens: 120, completion_tokens: secret } });
  const malformed = JSON.parse(JSON.stringify({ ...usage, output: secret }));
  assert.equal(recorder.assistant({ stopReason: "error", usage: malformed }), undefined);
  recorder.end();
  assert.equal(recorder.turns[0].usage, null);
  assert(!JSON.stringify(recorder.turns).includes(secret));
});
