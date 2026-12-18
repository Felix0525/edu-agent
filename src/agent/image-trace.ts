// Observe Pi's image pipeline without decoding pixels or changing the content it sends.
// Only inspect bounded headers. A missing/unsupported header must never fail a run.
function dimensions(data: string, mime: string) {
  if (mime === "image/png") {
    const b = Buffer.from(data.slice(0, 32), "base64");
    if (b.length === 24 && b.readUInt32BE(0) === 0x89504e47 && b.readUInt32BE(12) === 0x49484452) {
      return [b.readUInt32BE(16), b.readUInt32BE(20)];
    }
  } else if (mime === "image/jpeg") {
    // JPEG metadata can precede SOF. Stop if the frame is beyond the first 48 KiB.
    const b = Buffer.from(data.slice(0, 65536), "base64");
    if (b[0] !== 0xff || b[1] !== 0xd8) return;
    let i = 2;
    while (i < b.length && b[i] === 0xff) {
      while (b[i] === 0xff) i++;
      const marker = b[i++];
      if (marker === 0xda || marker === 0xd9 || i + 2 > b.length) break;
      const length = b.readUInt16BE(i);
      if (length < 2 || i + length > b.length) break;
      if (length >= 8 && marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker)) {
        return [b.readUInt16BE(i + 5), b.readUInt16BE(i + 3)];
      }
      i += length;
    }
  }
}

function images(content: unknown) {
  if (!Array.isArray(content)) return [];
  return content.flatMap(part => {
    if (part?.type !== "image" || typeof part.data !== "string") return [];
    const mime = ["image/png", "image/jpeg", "image/gif", "image/webp"].includes(part.mimeType)
      ? String(part.mimeType) : "other";
    return [{ mime, size: dimensions(part.data, mime), base64_bytes: part.data.length }];
  });
}

export interface ImageBatch {
  started_ms: number;
  duration_ms?: number;
  before: ReturnType<typeof images>;
  after?: ReturnType<typeof images>;
  preview_ms?: number;
  reference_ms?: { crop: number; resize: number; encode: number };
}

export function imageStart(content: unknown, started_ms: number, metrics?: { reference?: unknown; preview?: unknown }): ImageBatch | undefined {
  const before = images(content);
  if (!before.length) return;
  const batch: ImageBatch = { started_ms, before };
  const { reference, preview } = metrics ?? {};
  if (typeof preview === "number" && Number.isFinite(preview) && preview >= 0) batch.preview_ms = preview;
  if (reference && typeof reference === "object") {
    const { crop, resize, encode } = reference as Record<string, unknown>;
    const time = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v) && v >= 0;
    if (time(crop) && time(resize) && time(encode)) batch.reference_ms = { crop, resize, encode };
  }
  return batch;
}

export function imageEnd(batch: ImageBatch | undefined, content: unknown, ended_ms: number) {
  if (!batch || batch.duration_ms !== undefined) return;
  batch.duration_ms = ended_ms - batch.started_ms;
  // Pi can omit an unprocessable prompt image. Don't pair the remaining ones by index.
  batch.after = images(content);
}

// Measure inline images in the actual Ark request, including repeated history.
// Count only the ASCII Base64 payload, without copying or serializing the full request.
export function requestImages(payload: unknown) {
  const messages = (payload as { messages?: unknown } | null)?.messages;
  if (!Array.isArray(messages)) return;
  let count = 0, base64_bytes = 0;
  for (const message of messages) {
    if (!Array.isArray(message?.content)) continue;
    for (const part of message.content) {
      if (part?.type !== "image_url") continue;
      const url = part.image_url?.url;
      if (typeof url !== "string") continue;
      const prefix = /^data:image\/(?:jpeg|png|webp|gif);base64,/.exec(url);
      if (!prefix) continue;
      count++;
      base64_bytes += url.length - prefix[0].length;
    }
  }
  return { count, base64_bytes };
}
