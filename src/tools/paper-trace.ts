import { basename, join, resolve } from "node:path";

// Both tool arguments and tool replies can contain exam text, arbitrary paths and
// credentials. Copy only structural data. Keep this independent of model history.
type Fields = Record<string, unknown>;
const defaultKinds = ["line", "brackets", "frame", "cell"];
const kinds = [...defaultKinds, "ink_row", "horizontal_ink", "vertical_ink", "curved_ink", "row_line",
  "printed_brackets", "short_line", "ruled_line", "tilted_line"];
const patchFields = ["standard_answer", "correct_rule", "answer_stem", "type", "score", "choice_options",
  "answer_parts", "fallibility_error_analysis", "solve_thought", "knowledge_points", "score_points",
  "material_ids", "answer_position_type", "option_codes", "answer_location_desc", "answer_source"];

function fields(value: unknown): Fields {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Fields : {};
}
function list(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}
function allowed(value: unknown, choices: string[]) {
  return typeof value === "string" && choices.includes(value) ? value : undefined;
}
function integer(value: unknown): value is number {
  return Number.isSafeInteger(value);
}
function numbers(obj: Fields, ...keys: string[]) {
  return Object.fromEntries(keys.filter(key => integer(obj[key])).map(key => [key, obj[key]]));
}
function dimensions(value: unknown, size: number) {
  return Array.isArray(value) && value.length === size && value.every(integer) ? value : undefined;
}
function region(row: Fields) {
  return {
    ...numbers(row, "input_image_index", "grid_step", "font_height"),
    region: dimensions(row.region, 4),
    zoom: typeof row.zoom === "number" && Number.isFinite(row.zoom) ? row.zoom : undefined,
  };
}

export function paperArgs(tool: string, raw: unknown, workspace: string, documents: ReadonlySet<string>): Fields {
  const args = fields(raw);
  const path = typeof args.path === "string" ? args.path : "";
  switch (tool) {
    case "read": {
      const name = basename(path.split("#", 1)[0]);
      return { document: documents.has(name) ? name : undefined, ...numbers(args, "offset", "limit") };
    }
    case "write":
      return {
        is_draft: resolve(workspace, path) === join(workspace, "work", "draft.json"),
        content_bytes: typeof args.content === "string" ? Buffer.byteLength(args.content) : undefined,
      };
    case "edit": {
      const edits = list(args.edits).map(fields);
      const bytes = (key: string) => edits.reduce((sum, row) =>
        sum + (typeof row[key] === "string" ? Buffer.byteLength(row[key]) : 0), 0);
      return {
        is_draft: resolve(workspace, path) === join(workspace, "work", "draft.json"),
        edit_count: edits.length, old_text_bytes: bytes("oldText"), new_text_bytes: bytes("newText"),
      };
    }
    case "read_reference_image":
      return { role: allowed(args.role, ["paper", "answer"]), ...numbers(args, "page"), ...region(args) };
    case "collect_input_aux_evidence":
      return { input_image_indices: list(args.input_image_indices).slice(0, 24).filter(integer) };
    case "read_image":
    case "read_aux_evidence":
    case "detect_image":
    case "mark_and_compare_image":
    case "validate_draft":
      return {
        images: allowed(args.images, ["original", "marked", "both", "none"]),
        ...numbers(args, "max_images"),
        evidence_count: Array.isArray(args.evidence_ids) ? args.evidence_ids.length : undefined,
        plan: list(args.plan).slice(0, 32).map(fields).map(row => ({
          ...region(row),
          kinds: tool === "detect_image"
            ? kinds.filter(kind => list(row.kinds ?? args.kinds ?? defaultKinds).includes(kind)) : undefined,
        })),
      };
    case "patch_draft":
      return {
        update_count: list(args.updates).length,
        updates: list(args.updates).slice(0, 64).map(fields).map(row =>
          Object.hasOwn(row, "question_fields")
            ? { ...numbers(row, "question_id"), question_fields: Object.hasOwn(fields(row.question_fields), "type") ? ["type"] : [] }
            : { ...numbers(row, "question_id", "answer_index"),
                fields: patchFields.filter(key => Object.hasOwn(fields(row.fields), key)) }),
      };
    case "move_draft_questions":
      return {
        move_count: list(args.moves).length,
        moves: list(args.moves).slice(0, 24).map(fields).map(row => ({
          ...numbers(row, "target_input_image_index"),
          question_ids: list(row.question_ids).slice(0, 64).filter(integer),
        })),
      };
    case "export_final_result":
      return { review_pages: list(fields(args.review).input_images).length };
    default:
      return {};
  }
}

export function paperResult(tool: string, raw: unknown, failed: boolean): Fields {
  const content = list(fields(raw).content).map(fields);
  const result: Fields = { text_bytes: content.reduce((sum, part) =>
    sum + (typeof part.text === "string" ? Buffer.byteLength(part.text) : 0), 0),
    image_count: content.filter(part => part.type === "image").length };
  // Only successful MCP calls return JSON. A successful tool can still report
  // an invalid draft. Never parse file contents or tool errors as MCP replies.
  if (failed || ["read", "write", "edit", "unknown"].includes(tool) || typeof content[0]?.text !== "string") return result;
  let body: Fields;
  try {
    body = fields(JSON.parse(content[0].text));
  } catch {
    return result;
  }
  result.status = allowed(body.status, ["invalid", "valid_structure", "ready", "collected", "evidence_only",
    "patched", "unchanged", "moved"]);
  if (body.status === "invalid" || ["validate_draft", "export_final_result"].includes(tool)) {
    Object.assign(result, numbers(body, "input_image_count", "questions", "answer_slots", "answer_parts"), {
      error_count: integer(body.error_count) ? body.error_count : list(body.errors).length,
      warning_count: list(body.warnings).length,
    });
    const missing = list(body.errors).slice(0, 25).map(fields)
      .filter(error => error.code === "missing_essay_type")
      .map(error => fields(error.update).question_id).filter(integer);
    if (missing.length) result.missing_essay_type = missing;
  }
  if (tool === "collect_input_aux_evidence") {
    result.input_images = list(body.input_images).map(fields).map(page => ({
      ...numbers(page, "input_image_index"),
      ocr_lines: list(fields(page.ocr).compact_lines).length,
      ocr_tables: list(fields(page.ocr).compact_tables).length,
      yolo_candidates: list(fields(page.yolo).candidates).length,
    }));
  }
  if (tool === "read_reference_image") result.image_size = dimensions(body.image_size, 2);
  if (typeof body.image_cache_hit === "boolean") result.image_cache_hit = body.image_cache_hit;
  const rows = body.measurements ?? body.regions ?? fields(body.views).regions;
  if (Array.isArray(rows)) {
    result.regions = rows.map(fields).map(row => {
      const summary: Fields = { ...region(row), image_size: dimensions(row.image_size, 2) };
      if (tool === "read_aux_evidence") summary.ocr_lines = list(row.ocr_lines).length;
      if (Array.isArray(row.candidates)) {
        summary.candidate_count = row.candidates.length;
        if (tool === "detect_image") {
          const counts: Record<string, number> = {};
          for (const candidate of row.candidates) {
            const kind = allowed(fields(candidate).kind, kinds);
            if (kind) counts[kind] = (counts[kind] ?? 0) + 1;
          }
          summary.candidate_counts = counts;
        }
      }
      return summary;
    });
  }
  return result;
}
