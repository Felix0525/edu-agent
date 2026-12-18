import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { createServer as httpServer, type IncomingMessage, type ServerResponse } from "node:http";
import { mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { createServer } from "../src/server.js";
import { loadConfig, type Config } from "../src/config.js";
import { paperSkill } from "../src/tools/paper.js";
import { skillVersion } from "../src/agent/workspace.js";

const png = "iVBORw0KGgoAAAANSUhEUgAAACgAAAAoCAIAAAADnC86AAAATElEQVR4nO3NsQHAMAzDMIf//+yu0QPMUOEBnN2dF3iyTmMRZnZrrMGrUmMNXpUaa/Cq1FiDV6XGGrwqNdbgVamxBq9KjTV41fw8/gCD6wNNCJl4CAAAAABJRU5ErkJggg==";
const tall = "iVBORw0KGgoAAAANSUhEUgAAACgAAAbaAQAAAACfDwjoAAAAKUlEQVR4nO3EMQ0AAAwDoPo33WY2FjhIT2zbtm3btm3btm3btm3btl88t/8hvfSaVH8AAAAASUVORK5CYII=";
const request = {
  task_id: "same-task",
  skill: "paper-analysis",
  input: { paper_images: [{ mime_type: "image/png", data: png }], instruction: "fixture A" },
};
const url = "/api/v1/paper-analysis/run";
const usage = { prompt_tokens: 19, completion_tokens: 7, total_tokens: 26 };
const testKey = "local-test-credential";
type ToolCall = [name: string, args: object];
type MockBody = {
  messages: Array<{
    role: string;
    content: string | Array<{ type: string; image_url?: { url: string } }>;
    tool_calls?: { function: { name: string } }[];
  }>;
  tools: Array<{ function: { name: string; parameters: unknown } }>;
  max_tokens: number;
};

function sendSse(reply: ServerResponse, result: string | ToolCall[], reportedUsage: object = usage, reasoning: string[] = []) {
  reply.setHeader("content-type", "text/event-stream");
  const isText = typeof result === "string";
  const delta = isText ? { role: "assistant", content: result } : {
    role: "assistant",
    tool_calls: result.map(([name, args], index) => ({
      index, id: `call_${name}_${index}`, type: "function",
      function: { name, arguments: JSON.stringify(args) },
    })),
  };
  const base = { id: "local", object: "chat.completion.chunk", created: 1, model: "fixture-model" };
  for (const chunk of [
    ...reasoning.map(reasoning_content => ({
      ...base, choices: [{ index: 0, delta: { reasoning_content }, finish_reason: null }],
    })),
    { ...base, choices: [{ index: 0, delta, finish_reason: null }] },
    { ...base, choices: [{ index: 0, delta: {}, finish_reason: isText ? "stop" : "tool_calls" }] },
    { ...base, choices: [], usage: reportedUsage },
  ]) reply.write(`data: ${JSON.stringify(chunk)}\n\n`);
  reply.end("data: [DONE]\n\n");
}

async function fixture(t: TestContext, settings: Partial<Config> = {},
  handler?: (body: MockBody, reply: ServerResponse, req: IncomingMessage) => void | Promise<void>,
  logger?: Parameters<typeof createServer>[1],
) {
  const runRoot = await mkdtemp(join(tmpdir(), "edu-agent-test-"));
  const failures: unknown[] = [];
  const mock = httpServer(async (req, reply) => {
    try {
      assert.equal(req.url, "/chat/completions");
      assert.equal(req.headers.authorization, `Bearer ${testKey}`);
      const buffers: Buffer[] = [];
      for await (const chunk of req) buffers.push(chunk);
      const body = JSON.parse(Buffer.concat(buffers).toString()) as MockBody;
      if (handler) await handler(body, reply, req);
      else sendSse(reply, "done");
    } catch (error) {
      failures.push(error);
      reply.writeHead(400).end();
    }
  });
  mock.listen(0, "127.0.0.1");
  await once(mock, "listening");
  const address = mock.address();
  assert(address && typeof address === "object");
  const app = await createServer({
    ...loadConfig({ PYTHON: process.env.PYTHON }), key: testKey, modelId: "fixture-model",
    baseUrl: `http://127.0.0.1:${address.port}`, runRoot, timeout: 10000, ...settings,
  }, logger);
  t.after(async () => {
    await app.close();
    mock.closeAllConnections();
    await new Promise<void>((resolve) => mock.close(() => resolve()));
    await rm(runRoot, { recursive: true, force: true });
    assert.deepEqual(failures, []);
  });
  return { app, runRoot };
}

test("health, request validation and missing model configuration", async (t) => {
  const { app } = await fixture(t, { key: undefined });
  const health = await app.inject("/health");
  assert.deepEqual(health.json(), { status: "ok", model_configured: false });
  assert.equal((await app.inject({ method: "POST", url: "/api/v1/run", payload: request })).statusCode, 404);
  for (const payload of [
    { ...request, task_id: "../unsafe" },
    { ...request, task_id: "CON" },
    { ...request, skill: "unknown-skill" },
    { ...request, input: { images: request.input.paper_images } },
    { ...request, input: { ...request.input, images: request.input.paper_images } },
    { ...request, input: { paper_images: [], question_card_images: request.input.paper_images } },
    { ...request, input: { ...request.input, answer_images: null } },
    { ...request, input: { ...request.input, question_card_images: [{ data: png, mime_type: "image/gif" }] } },
    { ...request, input: { ...request.input, question_boxes: "false" } },
    { ...request, input: { ...request.input, mineru: { "0": {} } } },
    { ...request, input: { ...request.input, yolo: { "1": { "7": {} } } } },
  ]) assert.equal((await app.inject({ method: "POST", url, payload })).statusCode, 400);
  assert.equal((await app.inject({ method: "POST", url, payload: request })).statusCode, 503);
  const input = { ...request.input, question_card_images: [], answer_images: [] };
  assert.equal((await app.inject({ method: "POST", url, payload: { ...request, input } })).statusCode, 503);
});

/** 将辅助接口指向本机替身，记录调用路径并在用例结束时恢复环境。 */
async function monitorAuxiliaryCalls(t: TestContext) {
  const serviceCalls: string[] = [];
  const auxiliary = httpServer((req, reply) => {
    serviceCalls.push(req.url ?? "");
    req.resume();
    reply.writeHead(400).end();
  });
  auxiliary.listen(0, "127.0.0.1");
  await once(auxiliary, "listening");
  const address = auxiliary.address();
  assert(address && typeof address === "object");
  const auxiliaryUrl = `http://127.0.0.1:${address.port}`;
  const keys = ["PAPER_ANALYSIS_MINERU_URL", "PAPER_ANALYSIS_YOLO_URL"] as const;
  const previous = keys.map((key) => process.env[key]);
  for (const key of keys) process.env[key] = auxiliaryUrl;
  t.after(async () => {
    for (const [index, key] of keys.entries()) {
      const value = previous[index];
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    auxiliary.closeAllConnections();
    await new Promise<void>((resolve) => auxiliary.close(() => resolve()));
  });
  return serviceCalls;
}

test("question cards reuse YOLO categories 0, 5 and 6 without auxiliary requests", async (t) => {
  const serviceCalls = await monitorAuxiliaryCalls(t);
  const image_sha256 = createHash("sha256").update(Buffer.from(png, "base64")).digest("hex");
  const cache = (category: number, boxes: number[][] = []) => ({
    key: { schema: 1, image_sha256, size: [40, 40], category }, boxes,
  });
  const bbox = [3, 8, 37, 19];
  const options = cache(6, [bbox]);
  const input = {
    paper_images: [{ mime_type: "image/png", data: tall }],
    question_card_images: request.input.paper_images,
    mineru: { "1": { image_sha256, image_size: [40, 40], lines: [], skipped_lines: 0 } },
    yolo: { "1": { "0": cache(0), "5": cache(5), "6": options } },
  };
  let step = 0;
  const { app, runRoot } = await fixture(t, {}, (body, reply) => {
    if (++step === 1) return sendSse(reply, [["collect_input_aux_evidence", {}]]);
    const result = body.messages.findLast(m => m.role === "tool")?.content;
    const { yolo } = JSON.parse(String(result)).input_images[0];
    assert.deepEqual(yolo.categories.map((row: { category: number; cache_hit: boolean; requests: number }) =>
      [row.category, row.cache_hit, row.requests]), [[0, true, 0], [5, true, 0], [6, true, 0]]);
    assert.deepEqual(yolo.candidates, [{ id: "O1-1", kind: "answer_sheet_option", bbox }]);
    sendSse(reply, "done");
  });
  const ordinary = { ...request.input, yolo: input.yolo };
  for (const invalid of [ordinary, { ...ordinary, question_card_images: [] }]) {
    const response = await app.inject({ method: "POST", url, payload: { ...request, input: invalid } });
    assert.equal(response.statusCode, 400, response.body);
  }
  assert.equal(step, 0);
  const response = await app.inject({ method: "POST", url, payload: { ...request, input } });
  // 模型替身仅采集证据，不导出正式结果。
  assert.equal(response.statusCode, 422, response.body);
  assert.equal(response.json().error.code, "NO_DELIVERY");
  assert.equal(step, 2);
  assert.deepEqual(serviceCalls, []);
  const file = join(runRoot, request.task_id, response.json().run_id, "input", "yolo", "000001-6.json");
  assert.deepEqual(JSON.parse(await readFile(file, "utf8")), options);
});

test("preloaded MinerU and YOLO caches are reused by page and invalid entries fall back individually", async (t) => {
  const serviceCalls = await monitorAuxiliaryCalls(t);
  const image_sha256 = createHash("sha256").update(Buffer.from(png, "base64")).digest("hex");
  const line = { id: "L1", text: "cached line", bbox: [1, 2, 15, 10] };
  const mineru = { image_sha256, image_size: [40, 40], lines: [line], skipped_lines: 0 };
  const brackets = { key: { schema: 1, image_sha256, size: [40, 40], category: 0 }, boxes: [[2, 4, 20, 14]] };
  const underlines = { key: { schema: 1, image_sha256, size: [40, 40], category: 5 }, boxes: [] };
  let step = 0;
  const { app, runRoot } = await fixture(t, {}, (body, reply) => {
    if (++step === 1) {
      sendSse(reply, [["collect_input_aux_evidence", {}]]);
      return;
    }
    const response = body.messages.find(({ role }) => role === "tool");
    assert.equal(typeof response?.content, "string");
    const collected = JSON.parse(String(response?.content));
    assert.equal(collected.status, "collected");
    const [first, second] = collected.input_images;
    assert.equal(first.input_image_index, 1);
    assert.equal(first.ocr.cache_hit, true);
    assert.deepEqual(first.ocr.compact_lines, [line]);
    assert.deepEqual(first.yolo.candidates[0].bbox, brackets.boxes[0]);
    assert.deepEqual(first.yolo.categories.map((row: { cache_hit: boolean; requests: number }) =>
      [row.cache_hit, row.requests]), [[true, 0], [true, 0]]);
    assert.equal(second.input_image_index, 2);
    assert.equal(second.ocr.status, "unavailable");
    assert.equal(second.yolo.categories[0].requests, 1);
    assert.equal(second.yolo.categories[1].cache_hit, true);
    assert.equal(second.yolo.categories[1].status, "no_candidates");
    sendSse(reply, "done");
  });
  const response = await app.inject({
    method: "POST", url,
    payload: {
      ...request, input: {
        ...request.input, paper_images: [...request.input.paper_images, ...request.input.paper_images],
        mineru: { "1": mineru, "2": { ...mineru, image_sha256: "0".repeat(64) } },
        yolo: {
          "1": { "0": brackets, "5": underlines },
          "2": { "0": { ...brackets, key: { ...brackets.key, size: [41, 40] } }, "5": underlines },
        },
      },
    },
  });
  assert.equal(response.statusCode, 422, response.body);
  assert.equal(response.json().error.code, "NO_DELIVERY");
  assert.deepEqual(serviceCalls.sort(), ["/file_parse", "/model-svc/svc/infer_all/get_page_detect_boxes"]);
  const inputDir = join(runRoot, request.task_id, response.json().run_id, "input");
  assert.deepEqual(JSON.parse(await readFile(join(inputDir, "mineru", "000001.json"), "utf8")), mineru);
  assert.deepEqual(JSON.parse(await readFile(join(inputDir, "yolo", "000002-5.json"), "utf8")), underlines);

  const outOfRange = await app.inject({
    method: "POST", url, payload: { ...request, input: { ...request.input, mineru: { "2": mineru } } },
  });
  assert.equal(outOfRange.statusCode, 400);
  assert.equal(outOfRange.json().error.code, "INVALID_EVIDENCE_PAGE");
  assert.equal(step, 2);
});

test("turns record effective frame measurements and provider tokens without logging image or prompt data", async (t) => {
  const data = await readFile(join(paperSkill, "references/examples/picture-options-frame.jpg"), "base64");
  const plan = [{ input_image_index: 1 }, { input_image_index: 1, region: [10, 30, 200, 212], kinds: ["line"] }];
  let step = 0;
  const { app, runRoot } = await fixture(t, { progressLog: false }, (body, reply) => {
    if (++step === 1) {
      return sendSse(reply, [["detect_image", { plan, kinds: ["frame"], images: "none" }]], {
        ...usage, prompt_tokens_details: { cached_tokens: 12 }, completion_tokens_details: { reasoning_tokens: 4 },
      });
    }
    const { measurements } = JSON.parse(String(body.messages.findLast(m => m.role === "tool")?.content));
    assert.deepEqual(measurements[0].candidates.map((row: { kind: string }) => row.kind), ["frame", "frame", "frame"]);
    assert(measurements[1].candidates.every((row: { kind: string }) => row.kind === "line"));
    sendSse(reply, "private-model-output", { ...usage, completion_tokens_details: { reasoning_tokens: 0 } }, ["private-debug"]);
  });
  const input = { ...request.input, paper_images: [{ mime_type: "image/jpeg", data }] };
  const response = await app.inject({ method: "POST", url, payload: { ...request, input } });
  assert.equal(response.statusCode, 422, response.body);
  assert.equal(response.json().error.code, "NO_DELIVERY");
  assert(!("turns" in response.json()));
  const file = join(runRoot, request.task_id, response.json().run_id, "trace/run.json");
  const text = await readFile(file, "utf8");
  assert.deepEqual(await readdir(join(file, "..")), ["run.json"]);
  for (const value of [data.slice(0, 64), "private-model-output", "private-debug", request.input.instruction, testKey, "marked_view"]) {
    assert(!text.includes(value));
  }
  const trace = JSON.parse(text);
  assert.equal(trace.turns.length, 2);
  const [measurement, last] = trace.turns;
  assert.deepEqual(measurement.usage, { input: 7, cacheRead: 12, cacheWrite: 0, output: 7, reasoning: 4, totalTokens: 26 });
  assert.equal(last.usage.reasoning, 0);
  assert.equal(trace.usage.totalTokens, 52);
  for (const turn of trace.turns) {
    assert.deepEqual(turn.http_statuses, [200]);
    assert.equal(turn.usage_reported, true);
    const times = [turn.started_ms, turn.request_ms, turn.first_output_ms, turn.model_end_ms, turn.ended_ms];
    assert(times.every(Number.isInteger));
    assert.deepEqual(times, times.toSorted((a, b) => a - b));
    assert.equal(turn.duration_ms, turn.ended_ms - turn.started_ms);
    assert.equal(turn.model_duration_ms, turn.model_end_ms - turn.request_ms);
  }
  assert.equal(measurement.tools.length, 1);
  const [detect] = measurement.tools;
  assert.equal(detect.tool, "detect_image");
  assert.equal(detect.images, undefined);
  assert.equal(trace.startup.images.before[0].mime, "image/jpeg");
  assert(trace.startup.images.before[0].size.every((side: number) => side > 0));
  assert.deepEqual(detect.args.plan, [{ ...plan[0], kinds: ["frame"] }, plan[1]]);
  assert.deepEqual(detect.result.regions[0].candidate_counts, { frame: 3 });
  assert(detect.started_ms >= measurement.model_end_ms && detect.ended_ms <= measurement.ended_ms);
  assert.deepEqual(last.tools, []);
});

test("reasoning debug log is opt-in, separate and available before the next turn ends", async (t) => {
  assert.equal(loadConfig({}).reasoningLog, false);
  assert.throws(() => loadConfig({ RUN_REASONING_LOG: "yes" }), /Invalid RUN_REASONING_LOG/);
  const lines: string[] = [];
  const secondRequest = Promise.withResolvers<ServerResponse>();
  let step = 0;
  const { app, runRoot } = await fixture(t, {
    reasoningLog: loadConfig({ RUN_REASONING_LOG: "true" }).reasoningLog, progressLog: true,
  }, (_body, reply) => {
    if (++step === 1) {
      sendSse(reply, [["write", { path: "work/debug.txt", content: "private-tool" }]],
        { ...usage, completion_tokens_details: { reasoning_tokens: 5 } }, ["private-debug\n", "第二段"]);
    } else secondRequest.resolve(reply);
  }, { stream: { write: (line: string) => { lines.push(line); } } });

  const pending = app.inject({ method: "POST", url, payload: request });
  const reply = await Promise.race([secondRequest.promise, pending.then(response => assert.fail(response.body))]);
  const run = lines.map(line => JSON.parse(line)).find(event => event.run_id);
  const dir = join(runRoot, request.task_id, run.run_id, "trace");
  const file = join(dir, "reasoning.jsonl");
  try {
    // The append runs independently of the Pi request loop.
    let first = "";
    for (let i = 0; i < 100 && !first.endsWith("\n"); i++) {
      first = await readFile(file, "utf8").catch(() => "");
      if (!first.endsWith("\n")) await delay(10);
    }
    assert.equal(JSON.parse(first).reasoning_text, "private-debug\n第二段");
  } finally {
    sendSse(reply, "private-answer", { ...usage, completion_tokens_details: { reasoning_tokens: 3 } });
  }
  const response = await pending;
  assert.equal(response.statusCode, 422); // No delivery. Both turns must survive.
  const serialized = await readFile(file, "utf8");
  const trace = await readFile(join(dir, "run.json"), "utf8");
  const rows = serialized.trimEnd().split("\n").map(line => JSON.parse(line));
  assert.equal(rows.length, 2);
  const [first, second] = rows;
  assert.equal(first.turn, 1);
  assert.equal(first.status, "text");
  assert.equal(first.stop_reason, "toolUse");
  assert.equal(first.reasoning_tokens, 5);
  assert.equal(first.reasoning_chars, 17);
  assert.deepEqual(first.tools, [{ tool: "write", args: { is_draft: false, content_bytes: 12 } }]);
  const turn = JSON.parse(trace).turns[0];
  assert(first.reasoning_start_ms >= turn.request_ms && first.reasoning_end_ms >= first.reasoning_start_ms);
  assert(first.reasoning_end_ms <= turn.model_end_ms);
  assert.equal(second.turn, 2);
  assert.equal(second.status, "tokens_only");
  assert.equal(second.reasoning_tokens, 3);
  assert.equal(second.reasoning_text, null);
  assert.equal(second.reasoning_start_ms, null);
  assert.equal(second.reasoning_end_ms, null);
  assert.deepEqual(second.tools, []);
  for (const output of [trace, response.body, lines.join("")]) assert(!output.includes("private-debug"));
  for (const value of [testKey, png, "private-tool", "private-answer", request.input.instruction]) {
    assert(!serialized.includes(value));
  }
});

test("image trace separates startup, Python, Pi and repeated provider attachments", async (t) => {
  const sent: number[][] = [];
  const { app, runRoot } = await fixture(t, {}, (body, reply) => {
    const urls = body.messages.flatMap(m => Array.isArray(m.content)
      ? m.content.flatMap(part => part.image_url ? [part.image_url.url] : []) : []);
    sent.push(urls.map(url => url.split(",")[1].length));
    assert(!JSON.stringify(body.messages).includes("reference_ms"));
    assert(!JSON.stringify(body.messages).includes('"_meta"'));
    if (sent.length === 1) return sendSse(reply, [
      ["read_reference_image", { role: "answer", page: 1, zoom: 2 }],
      ["read_reference_image", { role: "answer", page: 1, region: [0, 0, 20, 30] }],
      ["read_image", { plan: [{ input_image_index: 1, zoom: 2 }] }],
    ]);
    const notes = JSON.stringify(body.messages).match(/\[Image: original 80x3508, displayed at 46x2000[^\]]+\]/g);
    assert.equal(notes?.length, 2);
    assert.equal(notes?.[0], notes?.[1]);
    sendSse(reply, "done");
  });
  const pages = [{ mime_type: "image/png", data: tall }];
  const input = { paper_images: pages, answer_images: pages };
  const response = await app.inject({ method: "POST", url, payload: { ...request, input } });
  assert.equal(response.statusCode, 422, response.body);
  const file = join(runRoot, request.task_id, response.json().run_id, "trace/run.json");
  const text = await readFile(file, "utf8");
  assert(!text.includes(tall) && !text.includes(png) && !text.includes("base64,"));
  const { startup, turns } = JSON.parse(text);
  assert.deepEqual(startup.images.before, startup.images.after);
  assert.deepEqual(startup.images.before[1], { mime: "image/png", size: [40, 1754], base64_bytes: tall.length });
  assert(startup.images.started_ms + startup.images.duration_ms <= turns[0].started_ms);
  assert(startup.workspace_ms + startup.prepare_ms + startup.session_ms <= startup.images.started_ms);
  assert.deepEqual(sent.map(a => a.length), [2, 5]);
  for (const [i, sizes] of sent.entries()) {
    assert.deepEqual(turns[i].request_images, { count: sizes.length, base64_bytes: sizes.reduce((a, b) => a + b) });
  }
  const [big, small, original] = turns[0].tools;
  assert.deepEqual(big.result.image_size, [80, 3508]);
  assert.deepEqual(big.images.before, big.images.after);
  assert.deepEqual(big.images.after[0].size, [46, 2000]);
  assert.deepEqual(original.images.before[0].size, [80, 3508]);
  assert.deepEqual(original.images.after[0].size, [46, 2000]);
  assert.equal(original.images.reference_ms, undefined);
  assert.equal(big.images.after[0].base64_bytes, sent[1][2]);
  assert.deepEqual(small.images.before, small.images.after);
  assert.deepEqual(small.images.before[0].size, [20, 30]);
  for (const tool of [big, small]) {
    assert(tool.images.started_ms >= tool.started_ms);
    assert.equal(tool.images.started_ms + tool.images.duration_ms, tool.ended_ms);
    const { crop, resize, encode } = tool.images.reference_ms;
    assert(crop >= 0 && resize >= 0 && encode >= 0);
  }
});

test("Pi loads the skill, sends images through the provider, and accepts a real Python export", async (t) => {
  const before = await skillVersion(paperSkill);
  let step = 0;
  const draft = {
    question_groups: [{ name: "一、填空题", question_ids: [1] }],
    subject: "数学", materials: [], input_images: [{
      input_image_index: 1, questions: [{
        id: 1, input_image_index: 1, question_code: "1", question_stem: "1 + 1 = ___",
        question_parts: [],
        answers: [{
          index: 1, input_image_index: 1, type: "填空题", answer_stem: "1 + 1 = 【第1作答位】",
          standard_answer: "2", answer_parts: [{ input_image_index: 1, bbox: [1, 1, 15, 13] }],
        }],
      }],
    }],
  };
  const { app, runRoot } = await fixture(t, {}, (body, reply) => {
    step += 1;
    assert.equal(body.max_tokens, 65536);
    const images = body.messages.flatMap((message) =>
      Array.isArray(message.content) ? message.content.filter(({ type }) => type === "image_url") : []);
    if (step === 1) {
      const system = body.messages.find(({ role }) => role === "system")?.content;
      assert.equal(typeof system, "string");
      assert.match(String(system), /<name>paper-analysis<\/name>/);
      assert.equal(String(system).match(/<name>/g)?.length, 1);
      assert(images.some(({ image_url }) => image_url?.url === `data:image/png;base64,${png}`));
      const prompt = JSON.stringify(body.messages.find(m => m.role === "user")?.content);
      assert.match(prompt, /手写.*只辅助定位/);
      assert.match(prompt, /没有答案卷.*自主求解/);
      assert.match(prompt, /紧凑 JSON 对象.*每道题和每个作答项另起一行/);
      assert(prompt.includes("每个公式两端各写一个 $，格式为 $...$"));
      assert(!JSON.stringify(body.tools.find(t => t.function.name === "patch_draft")).includes("answer_location_desc"));
      assert(!body.tools.some(({ function: f }) => f.name === "read_reference_image"));
      assert(!body.tools.some(({ function: f }) => /^(bash|powershell)$/.test(f.name)));
      const editors = body.tools.filter(({ function: f }) => f.name === "edit");
      assert.equal(editors.length, 1);
      assert.deepEqual((editors[0].function.parameters as { required: string[] }).required, ["path", "edits"]);
      const reader = body.tools.find(({ function: f }) => f.name === "read_image");
      assert(reader);
      assert.deepEqual((reader.function.parameters as { required: string[] }).required, ["plan"]);
      sendSse(reply, [
        ["read", { path: join(paperSkill, "SKILL.md") }],
        ["read_image", { plan: [{ input_image_index: 1, region: [0, 0, 20, 20] }] }],
      ]);
    } else if (step === 2) {
      assert(body.messages.some(({ role, content }) => role === "tool" && String(content).includes("试卷分析")));
      assert(images.some(({ image_url }) => image_url?.url.startsWith("data:image/")
        && image_url.url !== `data:image/png;base64,${png}`));
      sendSse(reply, [["write", { path: "work/draft.json", content: JSON.stringify(draft) + "]}" }]]);
    } else if (step === 3) {
      const newText = JSON.stringify(draft).slice(-25);
      sendSse(reply, [["edit", { path: "work/draft.json", edits: [{ oldText: newText + "]}", newText }] }]]);
    } else if (step === 4) {
      sendSse(reply, [["export_final_result", {
        draft: "work/draft.json",
        review: { input_images: [{ input_image_index: 1, coverage_evidence: "Synthetic fixture coverage" }] },
      }]]);
    } else {
      assert(body.messages.some(({ role, content }) => role === "tool" && String(content).includes('"status":"ready"')));
      sendSse(reply, "done");
    }
  });
  const response = await app.inject({
    method: "POST", url, payload: { ...request, input: { ...request.input, delivery_mode: "low", question_boxes: false } },
  });
  assert.equal(response.statusCode, 200, response.body);
  const output = response.json();
  assert.equal(output.result.input_images[0].questions[0].answers[0].standard_answer, "2");
  assert(!("answer_location_desc" in output.result.input_images[0].questions[0].answers[0]));
  assert(!("essay_genre" in output.result.input_images[0].questions[0]));
  assert(!("essay_title" in output.result.input_images[0].questions[0]));
  assert.deepEqual(output.result.question_groups, draft.question_groups);
  assert.deepEqual(JSON.parse(await readFile(output.artifacts.json, "utf8")).question_groups, draft.question_groups);
  assert.equal(output.model_requests, 5);
  assert.equal(output.usage.totalTokens, 130);
  assert(!("turns" in output));
  const traceText = await readFile(join(runRoot, request.task_id, output.run_id, "trace/run.json"), "utf8");
  assert(!traceText.includes("Synthetic fixture coverage") && !traceText.includes("1 + 1") && !traceText.includes(png));
  const { turns } = JSON.parse(traceText);
  assert.equal(turns.length, 5);
  assert.equal(turns[0].usage.reasoning, null);
  assert.equal(turns[0].tools.length, 2);
  assert.equal(turns[0].tools[0].args.document, "SKILL.md");
  assert.equal(turns[0].tools[1].result.image_count, 1);
  assert.deepEqual(turns[1].tools[0].args, { is_draft: true, content_bytes: Buffer.byteLength(JSON.stringify(draft)) + 2 });
  assert.equal(turns[2].tools[0].tool, "edit");
  assert.deepEqual(turns[2].tools[0].args, { is_draft: true, edit_count: 1, old_text_bytes: 27, new_text_bytes: 25 });
  assert.equal(turns[3].tools[0].result.status, "ready");
  assert.match(await readFile(output.artifacts.html, "utf8"), /data:image\/jpeg;base64/);
  assert.equal(await skillVersion(paperSkill), before);
});

test("essay questions and answers both return 作文题 with genre and title on the question", async (t) => {
  const examples = [
    ["记叙文", "那一次，我____", "请以《那一次，我____》为题写一篇记叙文。"],
    ["想象文", "未来的家乡", "以《未来的家乡》为题写一篇想象作文。"],
    ["应用文", "", "给朋友写一封信。"],
    ["不限文", "", "以春天为话题，题目自拟，文体不限。"],
  ];
  const questions = examples.map(([essay_genre, essay_title, question_stem], i) => ({
    id: i + 1, input_image_index: 1, question_code: String(i + 1), question_stem, question_parts: [],
    type: "作文题", essay_genre, essay_title,
    answers: [{
      index: 1, input_image_index: 1, type: "作文题", answer_stem: question_stem, standard_answer: "",
      answer_parts: [{ input_image_index: 1, bbox: [i * 10, 1, i * 10 + 9, 25] }],
    }],
  }));
  const invalid = [
    { ...questions[0], essay_genre: "议论文", answers: [{ ...questions[0].answers[0], type: "" }] },
    { ...questions[1], essay_genre: undefined, essay_title: undefined },
    { ...questions[2], essay_title: null, answers: [{ ...questions[2].answers[0], type: "开放题" }] },
    { ...questions[3], type: undefined },
  ];
  const draft = "work/draft.json";
  const writeDraft = (items: object[]): ToolCall => ["write", { path: draft, content: JSON.stringify({
    subject: "语文", materials: [], input_images: [{ input_image_index: 1, questions: items }],
  }) }];
  const review = { input_images: [{ input_image_index: 1, coverage_evidence: "fixture" }] };
  const update = { question_id: 4, question_fields: { type: "作文题" } };
  const steps: ToolCall[] = [
    writeDraft(invalid), ["validate_draft", { draft }], ["export_final_result", { draft, review }],
    writeDraft([...questions.slice(0, 3), invalid[3]]), ["validate_draft", { draft }],
    ["patch_draft", { draft, updates: [{ ...update, question_id: 4.7 }] }],
    ["patch_draft", { draft, updates: [update] }], ["export_final_result", { draft, review }],
  ];
  let step = 0;
  const { app } = await fixture(t, {}, (body, reply) => {
    if (step === 2 || step === 3 || step === 5) {
      const report = JSON.parse(String(body.messages.findLast(m => m.role === "tool")?.content));
      assert.equal(report.status, "invalid");
      const otherErrors = step === 5 ? [] : [
        "questions[0].answers[0].type", "questions[0].essay_genre",
        "questions[1].essay_genre", "questions[1].essay_title",
        "questions[2].answers[0].type", "questions[2].essay_title",
      ];
      assert.deepEqual(report.errors.map((error: { path: string }) => error.path),
        [...otherErrors, "questions[3].type"].map(path => `input_images[0].${path}`));
      const missing = report.errors.at(-1);
      assert.equal(missing.code, "missing_essay_type");
      assert.deepEqual(missing.update, update);
    }
    if (step === 6) {
      assert.match(String(body.messages.findLast(m => m.role === "tool")?.content), /question_id.*正整数/);
    }
    if (step === 7) {
      const report = JSON.parse(String(body.messages.findLast(m => m.role === "tool")?.content));
      assert.equal(report.status, "patched");
      assert.deepEqual(report.changes, [{ question_id: 4, question_fields: ["type"] }]);
    }
    sendSse(reply, step < steps.length ? [steps[step++]] : "done");
  });
  const response = await app.inject({
    method: "POST", url, payload: { ...request, input: { ...request.input, question_boxes: false } },
  });
  assert.equal(response.statusCode, 200, response.body);
  const { result, artifacts } = response.json();
  assert.deepEqual(JSON.parse(await readFile(artifacts.json, "utf8")), result);
  for (const [i, [genre, title, stem]] of examples.entries()) {
    const question = result.input_images[0].questions[i];
    assert.deepEqual([question.essay_genre, question.essay_title, question.question_stem], [genre, title, stem]);
    assert.equal(question.type, "作文题");
    assert.equal(question.answers.length, 1);
    assert.equal(question.answers[0].type, "作文题");
    assert.equal(question.answers[0].standard_answer, "");
  }
  const html = await readFile(artifacts.html, "utf8");
  assert.match(html, /"answer_types":\s*\["作文题"\]/);
  assert.match(html, /"essay_genre":\s*"想象文"/);
  assert.match(html, /"essay_title":\s*"未来的家乡"/);
});

test("validation and export require 12 px for each answer part regardless of image height", async (t) => {
  // Both the 40×40 and the 40×1754 image use the same threshold.
  const first = { input_image_index: 1, bbox: [1, 20, 30, 31] };
  const second = { input_image_index: 2, bbox: [1, 99, 30, 110] };
  const corrected = [
    { input_image_index: 1, bbox: [1, 19, 30, 31] },
    { input_image_index: 2, bbox: [1, 98, 30, 110] },
  ];
  const draft = "work/draft.json";
  const content = JSON.stringify({
    subject: "英语", materials: [], input_images: [{
      input_image_index: 1, questions: [{
        id: 1, input_image_index: 1, question_code: "1", question_stem: "Fill in the blank.",
        question_parts: [{ input_image_index: 1, bbox: [1, 1, 30, 10] }],
        figure_parts: [{ input_image_index: 2, bbox: [1, 10, 30, 11] }],
        answers: [{
          index: 1, input_image_index: 1, type: "填空题", answer_stem: "Fill in the blank.",
          standard_answer: "a word", answer_parts: [first, second],
        }],
      }],
    }, { input_image_index: 2, questions: [] }],
  });
  const review = { input_images: [1, 2].map(input_image_index => ({ input_image_index, coverage_evidence: "fixture" })) };
  const steps: ToolCall[] = [
    ["write", { path: draft, content }],
    ["validate_draft", { draft }],
    ["export_final_result", { draft, review }],
    ["patch_draft", { draft, updates: [{ question_id: 1, answer_index: 1, fields: { answer_parts: corrected } }] }],
    ["export_final_result", { draft, review }],
  ];
  let step = 0;
  const { app } = await fixture(t, {}, (body, reply) => {
    if (step === 2 || step === 3) {
      const report = JSON.parse(String(body.messages.findLast(m => m.role === "tool")?.content));
      assert.equal(report.status, "invalid");
      assert.equal(report.errors.length, 2);
      for (const [index, error] of report.errors.entries()) {
        assert.equal(error.path, `input_images[0].questions[0].answers[0].answer_parts[${index}].bbox`);
        assert.match(error.reason, /11 px.*12 px/);
      }
    }
    sendSse(reply, step < steps.length ? [steps[step++]] : "done");
  });
  const response = await app.inject({
    method: "POST", url, payload: { ...request, input: {
      paper_images: [...request.input.paper_images, { mime_type: "image/png", data: tall }],
    } },
  });
  assert.equal(response.statusCode, 200, response.body);
  assert.deepEqual(response.json().result.input_images[0].questions[0].answers[0].answer_parts, corrected);
});

test("answer sheets preserve verified transcriptions and enforce per-slot fallback and missing evidence", async (t) => {
  const draft = "work/draft.json";
  const source = (status: string, pages: number[], raw_answer: string) => ({
    status, answer_image_indices: pages, raw_answer, evidence: "按栏目及印刷空号逐项核对",
  });
  const sources = [
    source("matched", [1, 2], "E"), source("not_found", [], ""),
    source("unclear", [2], "B?"), source("conflict", [1, 2], "A 或 B"),
  ];
  const answers = sources.map((answer_source, i) => ({
    index: i + 1, input_image_index: 1, answer_source, standard_answer: ["E", "B", "", ""][i],
    type: "选择题", answer_stem: "第" + (i + 1) + "空选字母",
    choice_options: ["A", "B"].map(code => ({ code, content: code })),
    answer_parts: [{ input_image_index: 1, bbox: [0, 20 * i, 30, 20 * i + 16] }],
  }));
  const content = JSON.stringify({
    subject: "英语", materials: [], input_images: [{ input_image_index: 1, questions: [{
      id: 1, question_code: "I", question_stem: "选字母", input_image_index: 1,
      question_parts: [], answers,
    }] }],
  });
  const review = {
    input_images: [{ input_image_index: 1, coverage_evidence: "四空均在试卷上" }],
    missing_answer_evidence: [3, 4].map(answer_index => ({ question_id: 1, answer_index, evidence: "复核仍不确定" })),
  };
  const change = (answer_index: number, fields: object): ToolCall =>
    ["patch_draft", { draft, updates: [{ question_id: 1, answer_index, fields }] }];
  const steps: ToolCall[] = [
    ["write", { path: draft, content }],
    change(1, { standard_answer: "A" }),
    change(1, { answer_source: source("matched", [3], "E") }),
    change(2, { standard_answer: "E" }),
    change(3, { standard_answer: "B" }),
    change(4, { standard_answer: "A" }),
    change(2, { choice_options: [] }),
    ["export_final_result", { draft, review }],
  ];
  let step = 0;
  const { app, runRoot } = await fixture(t, {}, (body, reply) => {
    if (step >= 2 && step <= 7) {
      const report = JSON.parse(String(body.messages.findLast(m => m.role === "tool")?.content));
      assert.equal(report.status, "invalid");
      assert.match(report.errors[0].reason, [/raw_answer/, /页码/, /选项代码/, /须留空/, /须留空/, /缺少印刷选项/][step - 2]);
    }
    sendSse(reply, step < steps.length ? [steps[step++]] : "done");
  });
  const input = {
    paper_images: [{ mime_type: "image/png", data: tall }], question_card_images: [],
    answer_images: [...request.input.paper_images, ...request.input.paper_images], question_boxes: false,
  };
  const response = await app.inject({ method: "POST", url, payload: { ...request, input } });
  assert.equal(response.statusCode, 200, response.body);
  const { result, artifacts, run_id, digest } = response.json();
  const slots = result.input_images[0].questions[0].answers;
  assert.deepEqual(slots.map((a: { standard_answer: string }) => a.standard_answer), ["E", "B", "", ""]);
  assert(!JSON.stringify(result).includes("answer_source"));
  assert.deepEqual(JSON.parse(await readFile(artifacts.json, "utf8")), result);
  const log = JSON.parse(await readFile(join(runRoot, request.task_id, run_id, "work", "answer_sources.json"), "utf8"));
  assert.equal(log.digest, digest);
  assert.deepEqual(log.answers.map((a: { source: string }) => a.source), ["answer_image", "model", "missing", "missing"]);
  assert.deepEqual(log.answers[0].answer_image_indices, [1, 2]);
});

test("score points validate draft values, preserve step marks and default legacy marks to null", async (t) => {
  const draft = "work/draft.json";
  const legacy = { name: "列式", correct_rule: "列出正确方程" };
  const invalid = [{ score: -1 }, { score: "2" }, { score: true }, { score: null, extra: 1 }];
  const writeDraft = (fields: object[]): ToolCall => ["write", { path: draft, content: JSON.stringify({
    subject: "数学", materials: [], input_images: [{ input_image_index: 1, questions: [{
      id: 1, question_code: "1", question_stem: "解方程", input_image_index: 1, question_parts: [],
      answers: fields.map((field, i) => ({
        index: i + 1, input_image_index: 1, type: "解答题", answer_stem: "小问" + (i + 1),
        standard_answer: "x=2", score_points: [{ ...legacy, ...field }],
        answer_source: i === 0
          ? { status: "not_found", answer_image_indices: [], raw_answer: "", evidence: "答案卷缺第一问" }
          : { status: "matched", answer_image_indices: [1], raw_answer: "x=2", evidence: "列式 1.5 分，检验 0 分" },
        answer_parts: [{ input_image_index: 1, bbox: [10 * i, 1, 10 * i + 9, 25] }],
      })),
    }] }],
  }) }];
  const score_points = [
    { ...legacy, score: 1.5 }, { name: "计算", correct_rule: "解得 x=2", score: null },
    { name: "检验", correct_rule: "代回原方程验证", score: 0 },
  ];
  const review = { input_images: [{ input_image_index: 1, coverage_evidence: "已核对各小问" }] };
  const setPoints = (answer_index: number): ToolCall =>
    ["patch_draft", { draft, updates: [{ question_id: 1, answer_index, fields: { score_points } }] }];
  const steps: ToolCall[] = [
    writeDraft(invalid), ["validate_draft", { draft }], writeDraft([{}, {}]),
    setPoints(1), setPoints(2), ["export_final_result", { draft, review }],
  ];
  let step = 0;
  const { app } = await fixture(t, {}, (body, reply) => {
    if (step === 2 || step === 4 || step === 5) {
      const report = JSON.parse(String(body.messages.findLast(m => m.role === "tool")?.content));
      assert.equal(report.status, step === 5 ? "patched" : "invalid");
      if (step === 4) assert.match(report.errors[0].reason, /未命中答案卷/);
      if (step === 2) {
        assert.equal(report.errors.length, invalid.length);
        report.errors.forEach(({ path }: { path: string }, i: number) => assert(path.includes(`answers[${i}]`)));
      }
    }
    sendSse(reply, step < steps.length ? [steps[step++]] : "done");
  });
  const input = { ...request.input, answer_images: request.input.paper_images, question_boxes: false };
  const response = await app.inject({ method: "POST", url, payload: { ...request, input } });
  assert.equal(response.statusCode, 200, response.body);
  const { result, artifacts } = response.json();
  const [first, second] = result.input_images[0].questions[0].answers;
  assert.deepEqual(first.score_points, [{ ...legacy, score: null }]);
  assert.deepEqual(second.score_points, score_points);
  assert.deepEqual(JSON.parse(await readFile(artifacts.json, "utf8")), result);
});

for (const withKey of [false, true]) {
  test("card-only geometry, caches, shared slots and report, answer_images=" + withKey, async (t) => {
    const draft = "work/draft.json";
    const part = { input_image_index: 1, bbox: [1, 1, 39, 39] };
    const location = "右栏第24题号下方至栏底的整块解答区";
    const answers = [1, 2].map(index => ({
      index, input_image_index: 1, type: "填空题", answer_stem: "小问" + index,
      answer_position_type: "large_answer_area", option_codes: [], material_ids: ["M1"],
      answer_location_desc: index === 1 ? location : "左栏第24题解答区",
      standard_answer: String(index), answer_parts: [part],
      ...(withKey ? { answer_source: { status: "matched", answer_image_indices: [1],
        raw_answer: String(index), evidence: "第24题小问" + index } } : {}),
    }));
    const content = JSON.stringify({
      subject: "数学", materials: [{ id: "M1", content: "试卷材料正文", parts: [] }],
      input_images: [{ input_image_index: 1, questions: [{
        id: 1, question_code: "24", question_stem: "试卷上的两小问", input_image_index: 1,
        question_parts: [], figure_parts: [], answers,
      }] }],
    });
    const review = {
      input_images: [{ input_image_index: 1, coverage_evidence: "答题卡大区" }],
      shared_areas: [{ answers: [1, 2].map(answer_index => ({ question_id: 1, answer_index })), evidence: "共用大区" }],
    };
    const steps: ToolCall[] = [
      ["collect_input_aux_evidence", {}],
      ["read_reference_image", { role: "paper", page: 2, region: [0, 500, 20, 530] }],
      ["write", { path: draft, content }],
      ["patch_draft", { draft, updates: [{ question_id: 1, answer_index: 1, fields: {
        answer_parts: [{ input_image_index: 1, bbox: [1, 100, 39, 150] }],
      } }] }],
      ["export_final_result", { draft, review: { input_images: review.input_images } }],
    ];
    if (withKey) steps.push(["read_reference_image", { role: "answer", page: 1, zoom: 2 }]);
    steps.push(["patch_draft", { draft, updates: [
      { question_id: 1, answer_index: 2, fields: { answer_location_desc: location } },
    ] }]);
    steps.push(["export_final_result", { draft, review }]);
    let step = 0;
    const { app, runRoot } = await fixture(t, {}, (body, reply) => {
      const last = body.messages.findLast(m => m.role === "tool")?.content;
      if (step === 0) {
        const initial = body.messages.find(m => m.role === "user")?.content;
        assert(Array.isArray(initial));
        assert.match(JSON.stringify(initial), /唯一定位图为答题卡/);
        assert.match(JSON.stringify(initial), /answer_location_desc/);
        const attached = initial.filter(b => b.type === "image_url").map(b => b.image_url?.url);
        assert.deepEqual(attached, [tall, tall, png, ...(withKey ? [png] : [])].map(v => "data:image/png;base64," + v));
      } else if (step === 1) {
        const evidence = JSON.parse(String(last));
        assert.equal(evidence.input_images.length, 1);
        assert.equal(evidence.input_images[0].ocr.cache_hit, true);
        assert.deepEqual(evidence.input_images[0].yolo.categories.map((r: { cache_hit: boolean }) => r.cache_hit), [true, true]);
      } else if (step === 2 || (withKey && step === 6)) {
        assert.match(JSON.stringify(body.messages), step === 2 ? /image_size.{1,8}\[20,30\]/ : /image_size.{1,8}\[80,80\]/);
      } else if (step === 4 || step === 5) {
        const report = JSON.parse(String(last));
        assert.equal(report.status, "invalid");
        assert.match(report.errors[0].path, step === 4 ? /bbox/ : /shared_areas/);
      } else if (step === steps.length - 1) {
        assert.equal(JSON.parse(String(last)).status, "patched");
      }
      sendSse(reply, step < steps.length ? [steps[step++]] : "done");
    });
    const image_sha256 = createHash("sha256").update(Buffer.from(png, "base64")).digest("hex");
    const cache = (category: number) => ({ key: { schema: 1, image_sha256, size: [40, 40], category }, boxes: [] });
    const input = {
      paper_images: Array(2).fill({ mime_type: "image/png", data: tall }),
      question_card_images: request.input.paper_images, answer_images: withKey ? request.input.paper_images : [],
      mineru: { "1": { image_sha256, image_size: [40, 40], lines: [], skipped_lines: 0 } },
      yolo: { "1": { "0": cache(0), "5": cache(5) } },
    };
    const invalid = await app.inject({
      method: "POST", url, payload: { ...request, input: { ...input, mineru: { "2": input.mineru[1] } } },
    });
    assert.equal(invalid.json().error.code, "INVALID_EVIDENCE_PAGE");
    const response = await app.inject({ method: "POST", url, payload: { ...request, input } });
    assert.equal(response.statusCode, 200, response.body);
    const { result, artifacts, run_id } = response.json();
    assert.equal(result.input_images.length, 1);
    const question = result.input_images[0].questions[0];
    assert.deepEqual(question.question_parts, []);
    assert.deepEqual(result.materials[0].parts, []);
    for (const answer of question.answers) {
      assert.deepEqual(answer.answer_parts, [part]);
      assert.equal(answer.answer_position_type, "large_answer_area");
      assert.equal(answer.answer_location_desc, location);
      assert.equal(answer.answer_stem, "小问" + answer.index);
      assert(!("answer_source" in answer));
    }
    const root = join(runRoot, request.task_id, run_id, "input");
    assert.equal((await readFile(join(root, "image", "000001.png"))).toString("base64"), png);
    assert.equal((await readFile(join(root, "paper", "000001.png"))).toString("base64"), tall);
    const html = await readFile(artifacts.html, "utf8");
    assert.match(html, /答题卡分析/);
    assert(html.includes(location));
    assert.match(html, /作答位置/);
    assert.equal(html.match(/data:image\/jpeg;base64,/g)?.length, 2);
  });
}

test("concurrent same-task runs isolate sessions and work directories and reject excess runs", async (t) => {
  const pending: ServerResponse[] = [];
  const instructions: string[] = [];
  const entered = Promise.withResolvers<void>();
  const { app, runRoot } = await fixture(t, { concurrency: 2 }, (body, reply) => {
    assert.equal(body.messages.filter(({ role }) => role === "user").length, 1);
    const user = body.messages.find(({ role }) => role === "user");
    const prompt = Array.isArray(user?.content)
      ? user.content.map((block) => "text" in block ? block.text : "").join("") : user?.content;
    const instruction = /(?:first|second)$/.exec(prompt ?? "")?.[0];
    assert(instruction);
    instructions.push(instruction);
    pending.push(reply);
    if (pending.length === 2) entered.resolve();
  });
  const run = (instruction: string) => app.inject({
    method: "POST", url, payload: { ...request, input: { ...request.input, instruction } },
  });
  const first = run("first");
  const second = run("second");
  await Promise.race([entered.promise, Promise.all([first, second])]);
  assert.equal(pending.length, 2);
  assert.deepEqual(instructions.sort(), ["first", "second"]);
  const excess = await run("excess");
  assert.equal(excess.statusCode, 429);
  for (const reply of pending) sendSse(reply, "done");
  const results = await Promise.all([first, second]);
  const ids: string[] = [];
  for (const response of results) {
    assert.equal(response.statusCode, 422, response.body);
    const { run_id, error } = response.json();
    assert.equal(error.code, "NO_DELIVERY");
    ids.push(run_id);
    const dir = join(runRoot, request.task_id, run_id);
    assert.deepEqual((await readdir(dir)).sort(), ["input", "trace", "work"]);
    assert.equal(JSON.parse(await readFile(join(dir, "trace/run.json"), "utf8")).model_requests, 1);
  }
  assert.notEqual(ids[0], ids[1]);
});

test("provider failure releases the slot and records only safe error metadata", async (t) => {
  let requestCount = 0;
  const { app, runRoot } = await fixture(t, { concurrency: 1 }, (_body, reply) => {
    if (++requestCount === 1) reply.writeHead(400).end(testKey);
    else sendSse(reply, "done");
  });
  const invoke = () => app.inject({ method: "POST", url, payload: request });
  const failed = await invoke();
  assert.equal(failed.statusCode, 502, failed.body);
  assert.equal(failed.json().error.code, "MODEL_FAILED");
  const trace = await readFile(join(runRoot, request.task_id, failed.json().run_id, "trace/run.json"), "utf8");
  assert(!trace.includes(testKey));
  const [turn] = JSON.parse(trace).turns;
  assert.deepEqual(turn.http_statuses, [400]);
  assert.equal(turn.usage_reported, false);
  assert.equal(turn.usage, null);
  assert.equal(turn.first_output_ms, null);
  assert(!failed.body.includes(testKey));
  assert.equal((await invoke()).statusCode, 422);
});

test("Pi reads skill-relative references and distinguishes missing files from blocked paths", async (t) => {
  let step = 0;
  const { app, runRoot } = await fixture(t, {}, (body, reply) => {
    if (++step === 1) {
      sendSse(reply, [
        ["read", { path: "./references/tools.md" }],
        ["read", { path: "grading/quick-guide.txt" }],
        ["read", { path: "references/examples/cloze-answer-bracket.jpg" }],
        ["read", { path: "cloze-option-row.jpg" }],
        ["read", { path: "../answer-images.md" }],
        ["read", { path: "../answer-images.md#分值约定" }],
        ["read", { path: join(paperSkill, "references/answer-images.md") + "#分值约定" }],
        ["read", { path: "references/missing-fixture.md" }],
        ["read", { path: "../another-run/work/draft.json" }],
        ["read", { path: "../../answer-images.md" }],
      ]);
      return;
    }
    const toolMessages = body.messages.filter(({ role }) => role === "tool");
    assert.match(String(toolMessages[0].content), /工具手册/);
    assert.match(String(toolMessages[1].content), /书面作答评阅参考/);
    assert.match(String(toolMessages[2].content), /Read image file/);
    assert.match(String(toolMessages[3].content), /Read image file/);
    assert.match(String(toolMessages[4].content), /答案卷与逐项取答/);
    assert.match(String(toolMessages[5].content), /## 分值约定/);
    assert.equal(toolMessages[6].content, toolMessages[5].content);
    assert(body.messages.some(({ content }) => Array.isArray(content)
      && content.some(({ image_url }) => image_url?.url.startsWith("data:image/")
        && image_url.url !== `data:image/png;base64,${png}`)));
    sendSse(reply, "done");
  });
  const response = await app.inject({ method: "POST", url, payload: request });
  assert.equal(response.statusCode, 422, response.body);
  const trace = JSON.parse(await readFile(join(
    runRoot, request.task_id, response.json().run_id, "trace/run.json",
  ), "utf8"));
  const records = trace.tools as Array<{ is_error: boolean; error_code?: string }>;
  assert.equal(records.filter(({ is_error }) => !is_error).length, 7);
  assert.deepEqual(records.filter(({ is_error }) => is_error).map(({ error_code }) => error_code).sort(),
    ["READ_NOT_FOUND", "READ_PATH_DENIED", "READ_PATH_DENIED"]);
});

test("progress logs appear before the run returns and exclude tool payloads", async (t) => {
  const lines: string[] = [];
  const secondRequest = Promise.withResolvers<ServerResponse>();
  const toolText = "private-fixture-content";
  let step = 0;
  const { app } = await fixture(t, { progressLog: true }, (_body, reply) => {
    if (++step === 1) sendSse(reply, [["write", { path: "work/progress.txt", content: toolText }]]);
    else secondRequest.resolve(reply);
  }, { stream: { write: (line: string) => { lines.push(line); } } });

  const pending = app.inject({ method: "POST", url, payload: request });
  const reply = await Promise.race([
    secondRequest.promise,
    pending.then((response) => assert.fail(response.body)),
  ]);
  try {
    const events = lines.map((line) => JSON.parse(line));
    const run = events.filter(({ task_id }) => task_id === request.task_id);
    assert.deepEqual(run.map(({ msg }) => msg), [
      "agent run started",
      "agent model request started",
      "agent model turn ended",
      "agent tool started",
      "agent tool ended",
      "agent model request started",
    ]);
    assert(run.every(({ run_id }) => run_id && run_id === run[0].run_id));
    const finished = run.find(({ msg }) => msg === "agent tool ended");
    assert.equal(finished.tool, "write");
    assert.equal(finished.is_error, false);
    assert.equal(typeof finished.duration_ms, "number");
    assert(!lines.join("").includes(toolText));
    assert(!lines.join("").includes(testKey));
  } finally {
    sendSse(reply, "done");
  }
  assert.equal((await pending).statusCode, 422);
});

test("run timeout aborts the open provider request and releases the slot", async (t) => {
  let requests = 0;
  const cancelled = Promise.withResolvers<void>();
  const { app, runRoot } = await fixture(t, { concurrency: 1, timeout: 2200 }, (_body, reply) => {
    if (++requests === 1) reply.once("close", () => cancelled.resolve());
    else sendSse(reply, "done");
  });
  const invoke = () => app.inject({ method: "POST", url, payload: request });
  const timedOut = await invoke();
  assert.equal(timedOut.statusCode, 504, timedOut.body);
  assert.equal(timedOut.json().status, "timed_out");
  const tracePath = join(runRoot, request.task_id, timedOut.json().run_id, "trace/run.json");
  const { turns } = JSON.parse(await readFile(tracePath, "utf8"));
  assert.equal(turns.length, 1);
  assert.equal(turns[0].usage, null);
  assert.equal(turns[0].first_output_ms, null);
  assert.equal(requests, 1);
  await cancelled.promise;
  assert.equal((await invoke()).statusCode, 422);
});

test("filled card choices need real boxes, printed codes and a consistent answer source", async (t) => {
  const draft = "work/draft.json";
  const card = { input_image_index: 1, bbox: [2, 5, 38, 30] };
  const slot = {
    input_image_index: 1, index: 1, type: "选择题", answer_stem: "选出正确项",
    answer_position_type: "answer_sheet_option", option_codes: ["A", "B", "C", "D"],
    answer_location_desc: "左栏第1题号右侧的 A、B、C、D 整组选项框",
    choice_options: ["A", "B"].map(code => ({ code, content: "试卷选项" + code })),
    answer_parts: [card], standard_answer: "B",
    answer_source: { status: "matched", answer_image_indices: [1], raw_answer: "B", evidence: "答案表第1题" },
  };
  const review = { input_images: [{ input_image_index: 1, coverage_evidence: "已核对整组填涂区" }] };
  const cases: Array<[object, RegExp?]> = [
    [{ option_codes: [] }, /填涂区/],
    [{ option_codes: ["A", "A"] }, /不重复/],
    [{ answer_parts: [] }, /填涂区域/],
    [{ answer_location_desc: undefined }, /缺少字段/],
    [{ answer_location_desc: "  " }, /非空字符串/],
    [{ answer_location_desc: 1 }, /非空字符串/],
    [{ answer_source: undefined }, /缺少字段/],
    [{ standard_answer: "A" }, /raw_answer/],
    [{}],
  ];
  const steps: ToolCall[] = [];
  for (const [changes] of cases) {
    const content = JSON.stringify({ subject: "英语", materials: [], input_images: [{
      input_image_index: 1, questions: [{
        id: 1, question_code: "1", input_image_index: 1, question_stem: "选出正确项",
        question_parts: [], answers: [{ ...slot, ...changes }],
      }],
    }] });
    steps.push(["write", { path: draft, content }], ["export_final_result", { draft, review }]);
  }
  let step = 0;
  const { app } = await fixture(t, {}, (body, reply) => {
    if (step && step % 2 === 0) {
      const report = JSON.parse(String(body.messages.findLast(m => m.role === "tool")?.content));
      const expected = cases[step / 2 - 1][1];
      assert.equal(report.status, expected ? "invalid" : "ready");
      if (expected) assert.match(report.errors[0].reason, expected);
    }
    sendSse(reply, step < steps.length ? [steps[step++]] : "done");
  });
  const input = { ...request.input, question_card_images: request.input.paper_images, answer_images: request.input.paper_images };
  const response = await app.inject({ method: "POST", url, payload: { ...request, input } });
  assert.equal(response.statusCode, 200, response.body);
  const answer = response.json().result.input_images[0].questions[0].answers[0];
  assert.deepEqual(answer.option_codes, slot.option_codes);
  assert.equal(answer.answer_location_desc, slot.answer_location_desc);
  assert.deepEqual(answer.choice_options, slot.choice_options);
  assert.deepEqual(answer.answer_parts, [card]);
});

test("rejects malformed base64, wrong MIME types and undecodable images in all groups", async (t) => {
  const { app } = await fixture(t);
  for (const [group, data, mime_type] of [
    ["paper_images", "!!!", "image/png"], ["paper_images", "AAAA", "image/png"],
    ["question_card_images", png, "image/jpeg"], ["answer_images", "AAAA", "image/png"],
  ]) {
    const response = await app.inject({
      method: "POST", url, payload: { ...request, input: { ...request.input, [group]: [{ data, mime_type }] } },
    });
    assert.equal(response.statusCode, 400, response.body);
    assert.equal(response.json().error.code, "INVALID_IMAGE");
  }
});

test("agent file tools reject access outside the assigned directories", async (t) => {
  let step = 0;
  let outsideFile: string;
  const { app, runRoot } = await fixture(t, {}, (body, reply) => {
    if (++step === 1) {
      sendSse(reply, [
        ["read", { path: outsideFile }],
        ["write", { path: outsideFile, content: "overwritten" }],
        ["write", { path: "work/answer_sources.json", content: "overwritten" }],
        ["edit", { path: outsideFile, edits: [{ oldText: "protected", newText: "changed" }] }],
      ]);
    } else {
      const results = body.messages.filter(({ role }) => role === "tool").map(({ content }) => String(content));
      assert(results.some((value) => value.includes("Path is outside allowed directories")));
      assert(results.some((value) => value.includes("Writes must stay inside work/")));
      assert(results.some((value) => value.includes("reserved for export_final_result")));
      assert(results.some((value) => value.includes("edit 仅允许修复本轮 work/draft.json")));
      sendSse(reply, "done");
    }
  });
  outsideFile = join(runRoot, "other-file.txt");
  await writeFile(outsideFile, "protected value");
  const response = await app.inject({ method: "POST", url, payload: request });
  assert.equal(response.statusCode, 422, response.body);
  assert.equal(await readFile(outsideFile, "utf8"), "protected value");
});

test("client disconnect stops the Python MCP subprocess tree and releases the HTTP slot", { timeout: 15000 }, async (t) => {
  const mineruStarted = Promise.withResolvers<void>();
  const mineruClosed = Promise.withResolvers<void>();
  const mineru = httpServer((req, reply) => {
    assert.equal(req.url, "/file_parse");
    req.resume();
    reply.once("close", () => mineruClosed.resolve());
    mineruStarted.resolve();
  });
  mineru.listen(0, "127.0.0.1");
  await once(mineru, "listening");
  const address = mineru.address();
  assert(address && typeof address === "object");
  const previous = process.env.PAPER_ANALYSIS_MINERU_URL;
  const previousYolo = process.env.PAPER_ANALYSIS_YOLO_URL;
  process.env.PAPER_ANALYSIS_MINERU_URL = `http://127.0.0.1:${address.port}`;
  delete process.env.PAPER_ANALYSIS_YOLO_URL;
  t.after(async () => {
    if (previous === undefined) delete process.env.PAPER_ANALYSIS_MINERU_URL;
    else process.env.PAPER_ANALYSIS_MINERU_URL = previous;
    if (previousYolo !== undefined) process.env.PAPER_ANALYSIS_YOLO_URL = previousYolo;
    mineru.closeAllConnections();
    await new Promise<void>((resolve) => mineru.close(() => resolve()));
  });
  let modelRequests = 0;
  const { app, runRoot } = await fixture(t, { concurrency: 1 }, (_body, reply) => {
    sendSse(reply, ++modelRequests === 1 ? [["collect_input_aux_evidence", {}]] : "done");
  });
  const endpoint = await app.listen({ host: "127.0.0.1", port: 0 });
  const controller = new AbortController();
  const submit = () => fetch(endpoint + url, {
    method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify(request), signal: controller.signal,
  });
  const pending = submit();
  await Promise.race([mineruStarted.promise, pending.then(async (response) => {
    assert.fail(await response.text());
  })]);
  controller.abort();
  await assert.rejects(pending, { name: "AbortError" });
  await mineruClosed.promise;

  const task = join(runRoot, request.task_id);
  const [id] = await readdir(task);
  const tracePath = join(task, id, "trace", "run.json");
  let trace: string | undefined;
  for (let attempt = 0; attempt < 50 && !trace; attempt += 1) {
    trace = await readFile(tracePath, "utf8").catch((error: NodeJS.ErrnoException) => {
      if (error.code !== "ENOENT") throw error;
      return undefined;
    });
    if (!trace) await delay(50);
  }
  assert(trace);
  assert.equal(JSON.parse(trace).status, "cancelled");
  const response = await app.inject({ method: "POST", url, payload: request });
  assert.equal(response.statusCode, 422, response.body);
});
