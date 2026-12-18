import { open, type FileHandle } from "node:fs/promises";
import type { Turn } from "./turn-trace.js";

// Keep provider text separate from the serializable trace and progress events.
export class ReasoningLog {
  #text = "";
  #start: number | null = null;
  #end: number | null = null;
  #file?: FileHandle;
  #pending = Promise.resolve();
  #failed = false;

  constructor(private path: string, private onFailure: () => void) {}

  chunk(text: string, now: number) {
    if (this.#failed) return;
    this.#start ??= now;
    this.#end = now;
    this.#text += text;
  }

  finish(turn: Turn, tokens: number | null) {
    if (this.#failed) return;
    const line = JSON.stringify({
      turn: turn.index, retry_attempt: turn.retry_attempt ?? null, stop_reason: turn.stop_reason,
      interrupted: turn.ended_ms === null || turn.stop_reason === "aborted" || turn.stop_reason === "error",
      status: this.#text ? "text" : tokens === null ? "unknown" : tokens === 0 ? "zero" : "tokens_only",
      reasoning_tokens: tokens, reasoning_text: this.#text || null, reasoning_chars: [...this.#text].length,
      reasoning_start_ms: this.#start, reasoning_end_ms: this.#end,
      tools: turn.tools.map(({ tool, args }) => ({ tool, args })),
    }) + "\n";
    this.#text = "";
    this.#start = this.#end = null;

    // Pi subscribers are synchronous. Serialize appends without blocking the next request.
    this.#pending = this.#pending.then(async () => {
      if (this.#failed) return;
      this.#file ??= await open(this.path, "ax", 0o600);
      await this.#file.appendFile(line);
    }).catch(() => {
      this.#failed = true;
      this.onFailure();
    });
  }

  async close() {
    await this.#pending;
    await this.#file?.close().catch(() => this.onFailure());
  }
}
