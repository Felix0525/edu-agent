import { createHash } from "node:crypto";
import { constants } from "node:fs";
import { lstat, mkdir, readdir, readFile, realpath, stat, writeFile } from "node:fs/promises";
import { basename, dirname, extname, isAbsolute, relative, sep, join } from "node:path";
import {
  createReadToolDefinition, createWriteToolDefinition, detectSupportedImageMimeTypeFromFile, type ToolDefinition,
} from "@earendil-works/pi-coding-agent";
import { draftEditTool } from "./draft-edit.js";

const readErrors = {
  READ_PATH_DENIED: "Path is outside allowed directories",
  READ_NOT_FOUND: "File not found. Use a path relative to the Skill root for references, such as references/tools.md.",
  READ_NOT_A_FILE: "Path does not point to a regular file",
  READ_AMBIGUOUS_PATH: "More than one Skill reference has this name. Use a path relative to the Skill root.",
  READ_ABORTED: "Operation aborted",
  READ_FAILED: "Could not read the file",
};
type ReadErrorCode = keyof typeof readErrors;

class ReadError extends Error {
  constructor(readonly code: ReadErrorCode) {
    super(readErrors[code]);
  }
}

export function readErrorCode(result: unknown): ReadErrorCode {
  const code = (result as { details?: { error_code?: unknown } } | undefined)?.details?.error_code;
  return typeof code === "string" && Object.hasOwn(readErrors, code) ? code as ReadErrorCode : "READ_FAILED";
}

export function within(root: string, path: string) {
  const rel = relative(root, path);
  return !(isAbsolute(rel) || rel === ".." || rel.startsWith(`..${sep}`));
}

export async function skillVersion(root: string, documents?: Set<string>) {
  const hash = createHash("sha256");
  async function visit(dir: string) {
    const entries = await readdir(dir, { withFileTypes: true });
    for (const entry of entries.sort((a, b) => a.name.localeCompare(b.name, "en"))) {
      const path = join(dir, entry.name);
      if (entry.isDirectory() && entry.name !== "__pycache__") await visit(path);
      if (entry.isFile() && !entry.name.endsWith(".pyc")) {
        // Only names present in the installed Skill may be recorded for read calls.
        if (entry.name === "SKILL.md" || within(join(root, "references"), path)) documents?.add(entry.name);
        hash.update(relative(root, path).split(sep).join("/")).update("\0");
        hash.update(createHash("sha256").update(await readFile(path)).digest());
      }
    }
  }
  await visit(root);
  return hash.digest("hex");
}

export function fileTools(run: string, skill: string): ToolDefinition[] {
  const work = join(run, "work");
  const answerSources = join(work, "answer_sources.json");
  const readable = [skill, work, join(run, "input"), join(run, "delivery")];
  const references = join(skill, "references");
  const referenceFolders = [references, join(references, "grading"), join(references, "examples")];
  const repoSkillPath = join(run, "skills", basename(skill));

  async function skillLink(path: string) {
    if (within(repoSkillPath, path)) return join(skill, relative(repoSkillPath, path).split("#", 1)[0]);
    if (!within(run, path)) return path;
    const link = relative(run, path).split("#", 1)[0];
    const root = link.split(sep, 1)[0];
    if (link === "SKILL.md" || root === "references") return join(skill, link);
    if (root === "grading" || root === "examples") return join(references, link);
    if (basename(link) === link && [".md", ".txt", ".png", ".jpg", ".jpeg"].includes(extname(link))) {
      const matches = await Promise.all(referenceFolders.map(async (folder) => {
        const candidate = join(folder, link);
        const info = await lstat(candidate).catch((error: NodeJS.ErrnoException) => {
          if (error.code !== "ENOENT") throw error;
        });
        return info?.isFile() ? candidate : undefined;
      }));
      const found = matches.filter((candidate) => candidate !== undefined);
      if (found.length > 1) throw new ReadError("READ_AMBIGUOUS_PATH");
      return found[0] ?? join(references, link);
    }
    return path;
  }

  async function checkRead(path: string) {
    // Absolute Skill paths bypass skillLink, but Markdown fragments still refer to the same file.
    if (within(skill, path)) path = path.replace(/\.md#[^/\\]*$/, ".md");
    const candidate = readable.some((root) => within(root, path)) ? path : await skillLink(path);
    if (!readable.some((root) => within(root, candidate))) throw new ReadError("READ_PATH_DENIED");
    const actual = await realpath(candidate);
    if (!readable.some((root) => within(root, actual))) throw new ReadError("READ_PATH_DENIED");
    return actual;
  }

  const read = createReadToolDefinition(run, {
    operations: {
      access: async (path) => {
        if (!(await stat(await checkRead(path))).isFile()) throw new ReadError("READ_NOT_A_FILE");
      },
      readFile: async (path) => readFile(await checkRead(path)),
      detectImageMimeType: async (path) => detectSupportedImageMimeTypeFromFile(await checkRead(path)),
    },
  });

  return [
    {
      ...read,
      promptGuidelines: [
        ...(read.promptGuidelines ?? []),
        "For Skill resources, use the Skill path or a path relative to the Skill root, such as references/tools.md.",
      ],
      async execute(...args: Parameters<typeof read.execute>) {
        try {
          // Markdown links in grading/ and examples/ refer to documents in references/.
          // Map only a single document name, never resolve a parent of the run directory.
          const parentDoc = /^\.\.\/([a-zA-Z0-9_-]+\.md)(?:#[^/\\]*)?$/.exec(args[1].path);
          if (parentDoc) args[1] = { ...args[1], path: "references/" + parentDoc[1] };
          return await read.execute(...args);
        } catch (error) {
          let code: ReadErrorCode = "READ_FAILED";
          if (args[2]?.aborted) code = "READ_ABORTED";
          else if (error instanceof ReadError) code = error.code;
          else if (error instanceof Error && "code" in error && ["ENOENT", "ENOTDIR"].includes(String(error.code))) {
            code = "READ_NOT_FOUND";
          }
          const message = code === "READ_FAILED" && error instanceof Error ? error.message : readErrors[code];
          return { content: [{ type: "text" as const, text: message }], details: { error_code: code }, isError: true };
        }
      },
    },
    draftEditTool(run),
    createWriteToolDefinition(run, {
      operations: {
        mkdir: async (dir) => {
          if (!within(work, dir)) throw new Error("Writes must stay inside work/");
          if (within(answerSources, dir)) throw new Error("answer_sources.json is reserved for export_final_result");
          let parent = dir;
          while (true) {
            const actual = await realpath(parent).catch((error: NodeJS.ErrnoException) => {
              if (error.code !== "ENOENT") throw error;
            });
            if (actual) {
              if (!within(work, actual)) throw new Error("Writes must stay inside work/");
              break;
            }
            parent = dirname(parent);
          }
          await mkdir(dir, { recursive: true });
        },
        writeFile: async (path, content) => {
          if (!within(work, path) || !within(work, await realpath(dirname(path)))) {
            throw new Error("Writes must stay inside work/");
          }
          const actual = await realpath(path).catch((error: NodeJS.ErrnoException) => {
            if (error.code !== "ENOENT") throw error;
          });
          if (actual && !within(work, actual)) throw new Error("Writes must stay inside work/");
          if (within(answerSources, actual ?? path)) throw new Error("answer_sources.json is reserved for export_final_result");
          const flags = constants.O_WRONLY | constants.O_CREAT | constants.O_TRUNC | (constants.O_NOFOLLOW ?? 0);
          await writeFile(path, content, { flag: flags });
        },
      },
    }),
  ].map(({ renderCall: _call, renderResult: _result, ...tool }) => tool);
}
