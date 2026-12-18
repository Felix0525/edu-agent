import { isUtf8 } from "node:buffer";
import { randomUUID } from "node:crypto";
import { lstat, readFile, realpath, rename, rm, writeFile } from "node:fs/promises";
import { relative, resolve } from "node:path";
import { createEditToolDefinition, type EditToolInput } from "@earendil-works/pi-coding-agent";

function isJson(text: string) {
  try {
    JSON.parse(text);
    return true;
  } catch {
    return false;
  }
}

function unique(text: string, part: string) {
  const start = text.indexOf(part);
  return part.length > 0 && start >= 0 && text.indexOf(part, start + 1) < 0;
}

function checkSource(text: string, edits: EditToolInput["edits"]) {
  if (isJson(text)) throw new Error("草稿已能解析。请用 validate_draft 检查，按需调用 patch_draft 或 move_draft_questions。");

  // Pi matches with LF line endings, then falls back to Unicode normalization
  // on a miss. Require a single exact match in both views, including overlaps.
  const lf = text.replace(/\r\n?/g, "\n");
  for (const [i, { oldText }] of edits.entries()) {
    if (!unique(text, oldText) || (text !== lf && !unique(lf, oldText.replace(/\r\n?/g, "\n")))) {
      throw new Error("edits[" + i + "].oldText 须精确且唯一匹配原稿。请读取相邻原文，保留标点和换行。");
    }
  }
}

// Keep each quoted string (including its escapes), unquoted literal, and
// whitespace verbatim. Treat 1,2 and 12 as different even after ignoring commas.
function payload(text: string) {
  const tokens: string[] = [];
  const keys = new Set<number>();
  let lastString = -1;
  for (const [token] of text.matchAll(/"(?:[^"\\]|\\.)*"|[^\s"{}\[\],:]+|./gs)) {
    if (token === ":" && lastString >= 0) keys.add(lastString);
    if (!"{}[],:".includes(token)) tokens.push(token);
    if (!/^\s$/.test(token)) lastString = token.startsWith('"') ? tokens.length - 1 : -1;
  }
  return { tokens, keys };
}

function checkRepair(before: string, after: string) {
  let parsed: unknown;
  let fields = 0;
  try {
    parsed = JSON.parse(after, (_key, value) => {
      if (value && typeof value === "object" && !Array.isArray(value)) fields += Object.keys(value).length;
      return value;
    });
  } catch (error) {
    const position = error instanceof SyntaxError && error.message.match(/line \d+ column \d+/)?.[0];
    throw new Error("修复后 JSON 仍无法解析" + (position ? "（候选稿 " + position + "）" : "")
      + "。原稿未改，请基于原稿一次提交全部修复。");
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("草稿须为单个 JSON 对象。");
  const candidate = payload(after);
  // JSON.parse silently keeps the last duplicate key. Count the original
  // key positions as well so a field cannot become an array value.
  if (candidate.keys.size !== fields) throw new Error("修复后出现重复字段，原稿未改。");
  const original = payload(before);
  if (original.tokens.length !== candidate.tokens.length
    || original.tokens.some((token, i) => token !== candidate.tokens[i])
    || [...original.keys].some(i => !candidate.keys.has(i))) {
    throw new Error("edit 只能修复字符串外的 {}[],:，不得修改字段、值或空白。原稿未改。");
  }
}

export function draftEditTool(run: string): ReturnType<typeof createEditToolDefinition> {
  const draft = resolve(run, "work", "draft.json");
  const denied = "edit 仅允许修复本轮 work/draft.json 普通文件。";
  async function readDraft() {
    const info = await lstat(draft);
    if (!info.isFile() || info.nlink !== 1 || relative(draft, await realpath(draft)) !== "") throw new Error(denied);
    return readFile(draft);
  }

  return {
    ...createEditToolDefinition(run),
    description: "仅修复 work/draft.json 无法解析的 JSON。每个 oldText 须精确、唯一匹配原稿，互不重叠。"
      + "只改字符串外的 {}[],:，一次提交全部修复。整份可解析后才写回，再用 validate_draft 校验。",
    promptSnippet: "修复 work/draft.json 的 JSON 结构标点错误",
    promptGuidelines: [],
    executionMode: "sequential",
    async execute(id, input, signal, update, ctx) {
      if (resolve(run, input.path) !== draft) throw new Error(denied);
      // Scope the snapshot to one invocation. All checks and the final rename
      // run inside Pi's file mutation queue, shared with write.
      let original: Buffer;
      let source: string;
      const edit = createEditToolDefinition(run, {
        operations: {
          async access(path) {
            if (path !== draft) throw new Error(denied);
          },
          async readFile() {
            original = await readDraft();
            if (!isUtf8(original)) throw new Error("草稿须为 UTF-8。");
            source = original.toString("utf8").replace(/^\uFEFF/, "");
            checkSource(source, input.edits);
            return original;
          },
          async writeFile(_path, content) {
            checkRepair(source, content.replace(/^\uFEFF/, ""));
            const staged = draft + "." + randomUUID() + ".tmp";
            try {
              await writeFile(staged, content, { flag: "wx", signal });
              if (!(await readDraft()).equals(original)) throw new Error("草稿已变化，请重新读取后修复。");
              signal?.throwIfAborted();
              await rename(staged, draft);
            } finally {
              await rm(staged, { force: true });
            }
          },
        },
      });
      const { content } = await edit.execute(id, input, signal, update, ctx);
      return { content, details: undefined };
    },
  };
}
