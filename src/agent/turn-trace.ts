import type { AssistantMessage, Usage } from "@earendil-works/pi-ai";
import { paperResult } from "../tools/paper-trace.js";
import { imageEnd, imageStart, requestImages, type ImageBatch } from "./image-trace.js";
import type { ReasoningLog } from "./reasoning-log.js";

export type ToolRecord = { tool: string; duration_ms?: number; is_error: boolean; error_code?: string };
interface ToolTrace extends Partial<ToolRecord> {
  tool: string;
  started_ms: number;
  ended_ms: number | null;
  args: object;
  result?: object;
  images?: ImageBatch;
}
export interface Turn {
  index: number;
  started_ms: number;
  request_ms: number | null;
  request_images?: ReturnType<typeof requestImages>;
  first_output_ms: number | null;
  model_end_ms: number | null;
  ended_ms: number | null;
  model_duration_ms: number | null;
  duration_ms: number | null;
  http_statuses: number[];
  retry_attempt?: number;
  stop_reason: AssistantMessage["stopReason"] | null;
  usage_reported: boolean;
  usage: (Pick<Usage, "input" | "output" | "cacheRead" | "cacheWrite" | "totalTokens">
    & { reasoning: number | null }) | null;
  tools: ToolTrace[];
}

interface RawUsage {
  prompt_tokens?: number;
  completion_tokens?: number;
  completion_tokens_details?: { reasoning_tokens?: number };
  reasoning_tokens?: number;
}
interface StreamChunk {
  usage?: RawUsage;
  choices?: Array<{
    usage?: RawUsage;
    delta?: {
      content?: string;
      reasoning_content?: string;
      reasoning?: string;
      reasoning_text?: string;
      tool_calls?: { function?: { name?: string; arguments?: string } }[];
    };
  }>;
}

function isCount(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

// Pi emits one turn per assistant request and waits for every tool before
// turn_end. Use the same monotonic clock for all offsets, including parallel calls.
export class TurnRecorder {
  readonly turns: Turn[] = [];
  private current?: Turn;
  private retryAttempt?: number;
  private reasoning: number | null = null;
  private pending = new Map<string, ToolTrace>();

  constructor(private elapsed: () => number, private reasoningLog?: ReasoningLog) {}

  retry(attempt: number) {
    this.retryAttempt = attempt;
  }

  start() {
    if (this.current) this.reasoningLog?.finish(this.current, this.reasoning);
    this.current = {
      index: this.turns.length + 1, started_ms: this.elapsed(), request_ms: null, first_output_ms: null,
      model_end_ms: null, ended_ms: null, model_duration_ms: null, duration_ms: null, http_statuses: [],
      retry_attempt: this.retryAttempt, stop_reason: null, usage_reported: false, usage: null, tools: [],
    };
    this.turns.push(this.current);
    this.retryAttempt = undefined;
    this.reasoning = null;
    this.pending.clear();
  }

  request(payload?: unknown) {
    if (!this.current) return;
    this.current.request_ms = this.elapsed();
    this.current.request_images = requestImages(payload);
  }

  response(status: number) {
    this.current?.http_statuses.push(status);
  }

  // Pi's OpenAI-compatible parser folds missing reasoning into zero. Check the
  // original field before normalization. Neither chunks nor tool IDs are saved.
  chunk(raw: unknown) {
    const turn = this.current;
    if (!turn) return;
    const chunk = raw as StreamChunk;
    const choice = chunk?.choices?.[0];
    const usage = chunk?.usage ?? choice?.usage;
    if (usage && typeof usage === "object") {
      turn.usage_reported = isCount(usage.prompt_tokens) || isCount(usage.completion_tokens);
      const value = usage.completion_tokens_details?.reasoning_tokens ?? usage.reasoning_tokens;
      this.reasoning = isCount(value) ? value : null;
    }
    const delta = choice?.delta;
    if (this.reasoningLog && delta) {
      // Match Pi's field precedence when a provider sends multiple aliases.
      const text = [delta.reasoning_content, delta.reasoning, delta.reasoning_text]
        .find(value => typeof value === "string" && value.length > 0);
      if (text) this.reasoningLog.chunk(text, this.elapsed());
    }
    if (turn.first_output_ms === null && delta && (delta.content || delta.reasoning_content
      || delta.reasoning || delta.reasoning_text || (Array.isArray(delta.tool_calls)
        && delta.tool_calls.some(call => call?.function?.name || call?.function?.arguments)))) {
      turn.first_output_ms = this.elapsed();
    }
  }

  assistant(message: Pick<AssistantMessage, "stopReason" | "usage">) {
    const turn = this.current;
    const { input, output, cacheRead, cacheWrite, totalTokens } = message.usage;
    // Some compatible providers pass through malformed counts. Only numeric
    // counters may reach the persisted trace, aggregate usage or progress log.
    const counts = { input, output, cacheRead, cacheWrite, totalTokens };
    const valid = Object.values(counts).every(isCount);
    if (!turn) return valid ? counts : undefined;
    turn.stop_reason = message.stopReason;
    turn.model_end_ms = this.elapsed();
    if (turn.request_ms !== null) turn.model_duration_ms = turn.model_end_ms - turn.request_ms;
    turn.usage_reported &&= valid;
    if (turn.usage_reported) turn.usage = { ...counts, reasoning: this.reasoning };
    return valid ? counts : undefined;
  }

  toolStart(id: string, tool: string, args: object) {
    if (!this.current) return;
    const call = { tool, started_ms: this.elapsed(), ended_ms: null, args };
    this.current.tools.push(call);
    this.pending.set(id, call);
  }

  // The extension sees the tool's own output before Pi normalizes any attachments.
  toolResult(id: string, content: unknown, details: unknown) {
    const call = this.pending.get(id);
    if (!call) return;
    const batch = imageStart(content, this.elapsed(), {
      reference: call.tool === "read_reference_image" ? details : undefined,
      preview: call.tool === "mark_and_compare_image" ? details : undefined,
    });
    if (batch) call.images = batch;
  }

  toolEnd(id: string, record: ToolRecord, result: unknown) {
    const call = this.pending.get(id);
    if (!call) return;
    this.pending.delete(id);
    const ended_ms = this.elapsed();
    imageEnd(call.images, (result as { content?: unknown } | null)?.content, ended_ms);
    Object.assign(call, record, { ended_ms, result: paperResult(record.tool, result, record.is_error) });
  }

  end() {
    if (!this.current) return;
    this.current.ended_ms = this.elapsed();
    this.current.duration_ms = this.current.ended_ms - this.current.started_ms;
    this.reasoningLog?.finish(this.current, this.reasoning);
    this.current = undefined;
    this.pending.clear();
  }

  async close() {
    // A cancelled stream may have no message_end or turn_end.
    if (this.current) this.reasoningLog?.finish(this.current, this.reasoning);
    await this.reasoningLog?.close();
  }
}
