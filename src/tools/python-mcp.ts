import { execFile, spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { RunError } from "../agent/errors.js";

const childVariables = new Set([
  "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LD_LIBRARY_PATH",
  "APPDATA", "USERPROFILE", "HOME",
  "PAPER_ANALYSIS_MINERU_URL", "PAPER_ANALYSIS_YOLO_URL", "PAPER_ANALYSIS_YOLO_WORKERS",
  "PAPER_ANALYSIS_YOLO_TIMEOUT", "PAPER_ANALYSIS_YOLO_META_JSON", "PAPER_MCP_IMAGE_BYTES",
]);

export class PythonMcp {
  private readonly child: ChildProcessWithoutNullStreams;
  private readonly exited: Promise<void>;
  private pending?: { id: number; resolve(value: unknown): void; reject(error: Error): void };
  private nextId = 1;
  private closed = false;
  private closing?: Promise<void>;

  constructor(python: string, args: string[], run: string, private readonly signal: AbortSignal) {
    const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => childVariables.has(key.toUpperCase())));
    this.child = spawn(python, args, {
      cwd: run, env, windowsHide: true, detached: process.platform !== "win32",
      stdio: ["pipe", "pipe", "pipe"],
    });
    this.exited = new Promise((resolve) => {
      this.child.once("close", (code) => {
        this.closed = true;
        this.fail(code === 2
          ? new RunError(400, "INVALID_IMAGE", "Unable to decode an input image or its pixel limit was exceeded")
          : new RunError(502, "TOOL_HOST_FAILED", "Python MCP exited. Check Python, Pillow and NumPy installation"));
        resolve();
      });
    });
    this.child.on("error", () => this.fail(new RunError(502, "TOOL_HOST_FAILED", "Unable to start Python MCP")));
    this.child.stdin.on("error", () => this.fail(new RunError(502, "TOOL_HOST_FAILED", "Python MCP input closed")));
    this.child.stderr.resume();
    createInterface({ input: this.child.stdout }).on("line", (line) => {
      try {
        const reply = JSON.parse(line) as { id: number; result?: unknown; error?: unknown };
        if (this.pending && reply.id === this.pending.id) {
          const pending = this.pending;
          this.pending = undefined;
          if (reply.error || reply.result === undefined) pending.reject(new Error("Python MCP rejected the request"));
          else pending.resolve(reply.result);
        }
      } catch {
        this.fail(new Error("Invalid Python MCP response"));
      }
    });
    signal.addEventListener("abort", this.abort, { once: true });
    if (signal.aborted) this.abort();
  }

  private fail(error: Error) {
    this.pending?.reject(error);
    this.pending = undefined;
  }

  private abort = () => {
    this.fail(this.signal.reason);
    void this.close();
  };

  request<T>(method: string, params?: unknown): Promise<T> {
    this.signal.throwIfAborted();
    if (this.closed || this.closing) throw new RunError(502, "TOOL_HOST_FAILED", "Python MCP is closed");
    if (this.pending) throw new Error("Python MCP already has a request in progress");
    const id = this.nextId++;
    return new Promise<unknown>((resolve, reject) => {
      this.pending = { id, resolve, reject };
      this.child.stdin.write(JSON.stringify({ jsonrpc: "2.0", id, method, params }) + "\n");
    }) as Promise<T>;
  }

  close(): Promise<void> {
    this.closing ??= this.stop();
    return this.closing;
  }

  private async stop() {
    this.signal.removeEventListener("abort", this.abort);
    const pid = this.child.pid;
    if (pid && !this.closed) {
      if (this.signal.aborted || this.pending) {
        if (process.platform === "win32") {
          const taskkill = join(process.env.SystemRoot ?? "C:\\Windows", "System32", "taskkill.exe");
          await new Promise<void>((resolve) => {
            execFile(taskkill, ["/PID", String(pid), "/T", "/F"], { windowsHide: true }, (error) => {
              if (error) this.child.kill();
              resolve();
            });
          });
        } else {
          try {
            process.kill(-pid, "SIGKILL");
          } catch {
            this.child.kill("SIGKILL");
          }
        }
      } else {
        this.child.stdin.end();
      }
    }
    await this.exited;
  }
}
