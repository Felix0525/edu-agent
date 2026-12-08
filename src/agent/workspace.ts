import { createHash } from "node:crypto";
import { constants } from "node:fs";
import { mkdir, readdir, readFile, realpath, writeFile } from "node:fs/promises";
import { dirname, isAbsolute, relative, sep, join } from "node:path";
import { createReadToolDefinition, createWriteToolDefinition, type ToolDefinition } from "@earendil-works/pi-coding-agent";

export function within(root: string, path: string) {
  const rel = relative(root, path);
  return !(isAbsolute(rel) || rel === ".." || rel.startsWith(`..${sep}`));
}

export async function skillVersion(root: string) {
  const hash = createHash("sha256");
  async function visit(dir: string) {
    const entries = await readdir(dir, { withFileTypes: true });
    for (const entry of entries.sort((a, b) => a.name.localeCompare(b.name, "en"))) {
      const path = join(dir, entry.name);
      if (entry.isDirectory() && entry.name !== "__pycache__") await visit(path);
      if (entry.isFile() && !entry.name.endsWith(".pyc")) {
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
  const readable = [skill, work, join(run, "input"), join(run, "delivery")];

  async function checkRead(path: string) {
    if (!readable.some((root) => within(root, path))) throw new Error("Path is outside allowed directories");
    const actual = await realpath(path);
    if (!readable.some((root) => within(root, actual))) throw new Error("Path is outside allowed directories");
    return actual;
  }

  return [
    createReadToolDefinition(run, {
      operations: {
        access: async (path) => { await checkRead(path); },
        readFile: async (path) => readFile(await checkRead(path)),
      },
    }),
    createWriteToolDefinition(run, {
      operations: {
        mkdir: async (dir) => {
          if (!within(work, dir)) throw new Error("Writes must stay inside work/");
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
          const flags = constants.O_WRONLY | constants.O_CREAT | constants.O_TRUNC | (constants.O_NOFOLLOW ?? 0);
          await writeFile(path, content, { flag: flags });
        },
      },
    }),
  ].map(({ renderCall: _call, renderResult: _result, ...tool }) => tool);
}
