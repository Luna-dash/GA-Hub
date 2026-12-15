"""ACP version helpers, prompt attachment block builder, and model/effort selection."""
from __future__ import annotations

import base64
import mimetypes
import re
from contextlib import suppress
from pathlib import Path
from typing import Any

from .agy_profile import AgyProfileError

EFFORT_VARIANTS = frozenset({"low", "medium", "high", "xhigh", "max"})

_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_MAX_TEXT_ATTACHMENT_BYTES = 1024 * 1024
_MAX_AUDIO_ATTACHMENT_BYTES = 20 * 1024 * 1024
_MAX_TOTAL_ATTACHMENT_BYTES = 50 * 1024 * 1024

_IMAGE_MIME_TYPES = frozenset({"image/bmp", "image/jpeg", "image/png", "image/webp"})
_IMAGE_EXT_MIMES: dict[str, str] = {
    ".bmp": "image/bmp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
_AUDIO_MIME_TYPES = frozenset({
    "audio/aac", "audio/flac", "audio/mp3", "audio/mpeg", "audio/mp4",
    "audio/m4a", "audio/x-m4a", "audio/ogg", "audio/wav", "audio/x-wav", "audio/webm",
})
_AUDIO_EXT_MIMES: dict[str, str] = {
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".weba": "audio/webm",
}
_TEXT_MIME_TYPES = frozenset({
    "application/json", "application/ld+json", "application/javascript",
    "application/typescript", "application/xml", "application/yaml",
    "application/x-yaml", "application/x-sh",
})
_TEXT_EXT_MIMES: dict[str, str] = {
    ".ts": "text/typescript",
    ".tsx": "text/typescript",
    ".js": "text/javascript",
    ".jsx": "text/javascript",
    ".mjs": "text/javascript",
    ".cjs": "text/javascript",
    ".md": "text/markdown",
    ".mdx": "text/markdown",
    ".json": "application/json",
    ".jsonl": "application/json",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".toml": "text/plain",
    ".py": "text/x-python",
    ".rs": "text/plain",
    ".go": "text/plain",
    ".sh": "application/x-sh",
    ".bash": "application/x-sh",
    ".zsh": "application/x-sh",
}
_TEXT_EXTENSIONS = frozenset({
    ".txt", ".md", ".mdx", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".xml",
    ".csv", ".tsv", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".html",
    ".css", ".scss", ".less", ".py", ".rs", ".go", ".java", ".kt", ".swift",
    ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php", ".sh", ".bash",
    ".zsh", ".sql", ".graphql", ".svelte", ".vue", ".log", ".diff", ".patch",
    ".ini", ".conf",
})

def parse_version(version: str | None) -> tuple[int, int, int] | None:
    if not version:
        return None
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", version.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def client_info_for_version(version: str | None) -> dict[str, str]:
    """Older agy releases (<1.5.1) allowlist editor names like zed for non-Gemini models."""
    parsed = parse_version(version)
    if parsed is not None and parsed >= (1, 5, 1):
        return {"name": "ga-hub", "title": "GA-Hub", "version": "1.0.0"}
    return {"name": "zed", "version": "0.0.0"}


def supports_prompt_steering(init_result: dict[str, Any]) -> bool:
    info = init_result.get("agentInfo")
    parsed = parse_version(info.get("version") if isinstance(info, dict) else None)
    return parsed is not None and parsed >= (1, 5, 0)



class AgyModelSelectionError(AgyProfileError):
    """Raised when the active profile rejects or lacks the requested model without breaking the ACP session."""

    def __init__(self, model: str, detail: str | None = None):
        self.model = model
        super().__init__(422, detail or f"当前账号不支持模型「{model}」，请切换其他可用模型后重试。")



def build_prompt_blocks(
    prompt_text: str,
    staged_paths: list[Path],
    attachments: list[dict[str, Any]],
    prompt_capabilities: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build ACP content blocks (`text`, `image`, `audio`, `resource`, `resource_link`)."""
    caps = prompt_capabilities if isinstance(prompt_capabilities, dict) else {}
    blocks: list[dict[str, Any]] = []
    if prompt_text.strip():
        blocks.append({"type": "text", "text": prompt_text})

    # Staged files already referenced in prompt_text stay available via workspace/add-dir,
    # while explicit images/audio/PDFs/small text attachments are embedded natively when supported.
    total_bytes = 0
    seen_paths: set[str] = set()

    def _mark_seen(p: Path, raw: str = "") -> None:
        if raw:
            seen_paths.add(raw)
        seen_paths.add(str(p))
        with suppress(OSError):
            seen_paths.add(str(p.resolve()))

    def _is_seen(p: Path, raw: str = "") -> bool:
        if raw and raw in seen_paths:
            return True
        if str(p) in seen_paths:
            return True
        try:
            return str(p.resolve()) in seen_paths
        except OSError:
            return False

    def _append_file_block(p: Path, name: str, *, allow_text: bool) -> None:
        nonlocal total_bytes
        if not p.is_file():
            return
        ext = p.suffix.lower()
        guessed_mime, _ = mimetypes.guess_type(name)
        guessed_mime = (guessed_mime or "").lower()
        if ext in _IMAGE_EXT_MIMES:
            mime = _IMAGE_EXT_MIMES[ext]
        elif ext in _AUDIO_EXT_MIMES:
            mime = _AUDIO_EXT_MIMES[ext]
        elif ext == ".pdf":
            mime = "application/pdf"
        elif ext in _TEXT_EXT_MIMES:
            mime = _TEXT_EXT_MIMES[ext]
        else:
            mime = guessed_mime
        size = p.stat().st_size

        is_img = mime in _IMAGE_MIME_TYPES
        is_aud = mime in _AUDIO_MIME_TYPES
        is_pdf = mime == "application/pdf" or ext == ".pdf"
        is_txt = mime.startswith("text/") or mime in _TEXT_MIME_TYPES or ext in _TEXT_EXTENSIONS

        if is_img and caps.get("image") is True and size <= _MAX_IMAGE_BYTES and total_bytes + size <= _MAX_TOTAL_ATTACHMENT_BYTES:
            total_bytes += size
            data = base64.b64encode(p.read_bytes()).decode("ascii")
            blocks.append({"type": "image", "data": data, "mimeType": mime})
        elif is_aud and caps.get("audio") is True and size <= _MAX_AUDIO_ATTACHMENT_BYTES and total_bytes + size <= _MAX_TOTAL_ATTACHMENT_BYTES:
            total_bytes += size
            data = base64.b64encode(p.read_bytes()).decode("ascii")
            blocks.append({"type": "audio", "data": data, "mimeType": mime})
        elif caps.get("embeddedContext") is True and is_pdf and total_bytes + size <= _MAX_TOTAL_ATTACHMENT_BYTES:
            total_bytes += size
            blocks.append({
                "type": "resource_link",
                "uri": p.resolve().as_uri(),
                "name": name,
                "mimeType": "application/pdf",
                "size": size,
            })
        elif allow_text and caps.get("embeddedContext") is True and is_txt and size <= _MAX_TEXT_ATTACHMENT_BYTES and total_bytes + size <= _MAX_TOTAL_ATTACHMENT_BYTES:
            try:
                raw_bytes = p.read_bytes()
                if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
                    decoded = raw_bytes.decode("utf-16")
                else:
                    decoded = raw_bytes.decode("utf-8")
                if "\0" not in decoded:
                    total_bytes += size
                    text_mime = mime if (mime.startswith("text/") or mime in _TEXT_MIME_TYPES) else "text/plain"
                    blocks.append({
                        "type": "resource",
                        "resource": {
                            "uri": p.resolve().as_uri(),
                            "mimeType": text_mime,
                            "text": decoded,
                        },
                    })
            except (OSError, UnicodeDecodeError):
                pass

    for att in attachments:
        raw_path = str(att.get("path") or "").strip()
        if not raw_path:
            continue
        p = Path(raw_path)
        if att.get("is_path_only") or att.get("source_tag") == "pasted-text":
            _mark_seen(p, raw_path)
            continue
        if _is_seen(p, raw_path):
            continue
        _mark_seen(p, raw_path)
        _append_file_block(p, str(att.get("name") or p.name), allow_text=True)

    for staged in staged_paths:
        p = Path(staged)
        if _is_seen(p):
            continue
        _mark_seen(p)
        _append_file_block(p, p.name, allow_text=False)

    if not blocks:
        if staged_paths:
            blocks.append({"type": "text", "text": "请查看已附带的文件。"})
        else:
            raise AgyProfileError(422, "请输入内容或添加附件")
    return blocks


def is_orchestrator_model_id(model_id: str) -> bool:
    return "orchestrator" in (model_id or "").lower()


def find_model_config_option(config_options: Any) -> dict[str, Any] | None:
    if not isinstance(config_options, list):
        return None
    for opt in config_options:
        if isinstance(opt, dict) and (opt.get("id") == "model" or opt.get("category") == "model"):
            return opt
    return None


def find_thought_level_option(config_options: Any) -> tuple[str, list[str], str | None] | None:
    if not isinstance(config_options, list):
        return None
    for opt in config_options:
        if not isinstance(opt, dict) or opt.get("category") != "thought_level":
            continue
        cid = opt.get("id")
        if not isinstance(cid, str) or not cid:
            continue
        values: list[str] = []
        seen: set[str] = set()
        for entry in opt.get("options") or []:
            if not isinstance(entry, dict):
                continue
            if "options" in entry and isinstance(entry["options"], list):
                for sub in entry["options"]:
                    val = sub.get("value") if isinstance(sub, dict) else None
                    if isinstance(val, str) and val and val not in seen:
                        seen.add(val)
                        values.append(val)
            else:
                val = entry.get("value")
                if isinstance(val, str) and val and val not in seen:
                    seen.add(val)
                    values.append(val)
        cur = opt.get("currentValue")
        return cid, values, (cur if isinstance(cur, str) else None)
    return None


def _advertised_model_config_values(config_options: Any) -> set[str]:
    opt = find_model_config_option(config_options)
    if not isinstance(opt, dict):
        return set()
    values: set[str] = set()
    for entry in opt.get("options") or []:
        if not isinstance(entry, dict):
            continue
        if "options" in entry and isinstance(entry["options"], list):
            for sub in entry["options"]:
                val = sub.get("value") if isinstance(sub, dict) else None
                if isinstance(val, str) and val:
                    values.add(val)
        else:
            val = entry.get("value")
            if isinstance(val, str) and val:
                values.add(val)
    return values


def _extract_concrete_efforts_by_family(setup_result: dict[str, Any]) -> tuple[dict[str, list[str]], str | None]:
    models_block = setup_result.get("models")
    by_family: dict[str, list[str]] = {}
    current_id: str | None = None
    if not isinstance(models_block, dict):
        return by_family, None
    raw_cur = models_block.get("currentModelId")
    if isinstance(raw_cur, str) and raw_cur.strip():
        current_id = raw_cur.strip()
    for m in models_block.get("availableModels") or []:
        if not isinstance(m, dict) or m.get("isInternal") is True:
            continue
        mid = m.get("modelId")
        if not isinstance(mid, str) or not mid.strip():
            continue
        mid = mid.strip()
        if is_orchestrator_model_id(mid):
            continue
        family, _, suffix = mid.rpartition("-")
        if family and suffix.lower() in EFFORT_VARIANTS:
            levels = by_family.setdefault(family, [])
            lvl = suffix.lower()
            if lvl not in levels:
                levels.append(lvl)
    return by_family, current_id


def _is_entry_deprecated(entry: dict[str, Any]) -> bool:
    if entry.get("deprecated") is True or entry.get("isDeprecated") is True:
        return True
    meta = entry.get("_meta") or entry.get("meta")
    return isinstance(meta, dict) and (meta.get("deprecated") is True or meta.get("isDeprecated") is True)


def extract_model_catalog_from_setup(setup_result: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract normalized `{id, display_name}` models from ACP `session/new` or `session/resume`."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    config_options = setup_result.get("configOptions")
    if isinstance(config_options, list):
        for opt in config_options:
            if not isinstance(opt, dict) or (opt.get("id") != "model" and opt.get("category") != "model"):
                continue
            for entry in opt.get("options") or []:
                if not isinstance(entry, dict):
                    continue
                if "options" in entry and isinstance(entry["options"], list):
                    for sub in entry["options"]:
                        if not isinstance(sub, dict):
                            continue
                        val = sub.get("value")
                        if isinstance(val, str) and val and val not in seen:
                            seen.add(val)
                            row: dict[str, Any] = {"id": val, "display_name": str(sub.get("name") or val)}
                            if _is_entry_deprecated(sub):
                                row["deprecated"] = True
                            items.append(row)
                else:
                    val = entry.get("value")
                    if isinstance(val, str) and val and val not in seen:
                        seen.add(val)
                        row = {"id": val, "display_name": str(entry.get("name") or val)}
                        if _is_entry_deprecated(entry):
                            row["deprecated"] = True
                        items.append(row)
    models_block = setup_result.get("models")
    if not items and isinstance(models_block, dict):
        for m in models_block.get("availableModels") or []:
            if not isinstance(m, dict) or m.get("isInternal") is True:
                continue
            if isinstance(m.get("modelId"), str) and m["modelId"] and m["modelId"] not in seen:
                seen.add(m["modelId"])
                row = {"id": m["modelId"], "display_name": str(m.get("name") or m["modelId"])}
                if _is_entry_deprecated(m):
                    row["deprecated"] = True
                items.append(row)
    return items


def extract_enriched_model_catalog_from_setup(setup_result: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract models with per-family efforts, default flags, and orchestrator markers."""
    base_items = extract_model_catalog_from_setup(setup_result)
    efforts_by_family, current_model_id = _extract_concrete_efforts_by_family(setup_result)
    model_opt = find_model_config_option(setup_result.get("configOptions"))
    current_opt_val = model_opt.get("currentValue") if isinstance(model_opt, dict) else None
    cur_family = current_opt_val if isinstance(current_opt_val, str) else None
    if cur_family is None and isinstance(current_model_id, str):
        fam, _, suf = current_model_id.rpartition("-")
        cur_family = fam if fam and suf.lower() in EFFORT_VARIANTS else current_model_id

    enriched: list[dict[str, Any]] = []
    for item in base_items:
        mid = item["id"]
        entry: dict[str, Any] = {
            "id": mid,
            "display_name": item["display_name"],
        }
        if item.get("deprecated"):
            entry["deprecated"] = True
        if is_orchestrator_model_id(mid):
            entry["is_orchestrator"] = True
        elif mid in efforts_by_family:
            entry["efforts"] = list(efforts_by_family[mid])
        if cur_family and mid == cur_family:
            entry["is_default"] = True
        enriched.append(entry)
    return enriched


def _match_in_available(model: str, available_set: set[str]) -> tuple[str, str | None] | None:
    if model in available_set:
        return model, None
    family, _, suffix = model.rpartition("-")
    if family and suffix.lower() in EFFORT_VARIANTS and family in available_set:
        return family, suffix.lower()
    return None


def resolve_model_target(
    setup_result: dict[str, Any],
    model: str,
    effort: str,
    *,
    default_model: str | None = None,
    aliases: dict[str, str] | None = None,
    allow_auto_fallback: bool = True,
) -> dict[str, Any]:
    """Resolve alias + upstream target model + auto-fallback candidates against live ACP setup."""
    requested = (model or "").strip()
    alias_from: str | None = None
    resolved_req = requested
    if isinstance(aliases, dict) and requested:
        seen = {requested}
        for _ in range(4):
            nxt = aliases.get(resolved_req)
            if not isinstance(nxt, str) or not nxt.strip() or nxt.strip() in seen:
                break
            alias_from = requested
            resolved_req = nxt.strip()
            seen.add(resolved_req)

    catalog = extract_model_catalog_from_setup(setup_result)
    available_order = [m["id"] for m in catalog]
    available_set = set(available_order)
    config_options = setup_result.get("configOptions")
    model_opt = find_model_config_option(config_options)
    model_cfg_values = _advertised_model_config_values(config_options)

    models_block = setup_result.get("models") if isinstance(setup_result.get("models"), dict) else {}
    current_candidates: list[str] = []
    if default_model and default_model.strip():
        current_candidates.append(default_model.strip())
    if isinstance(model_opt, dict) and isinstance(model_opt.get("currentValue"), str) and model_opt["currentValue"].strip():
        current_candidates.append(model_opt["currentValue"].strip())
    if isinstance(models_block.get("currentModelId"), str) and models_block["currentModelId"].strip():
        current_candidates.append(models_block["currentModelId"].strip())
    if available_order:
        current_candidates.append(available_order[0])

    resolved_effort = effort
    fallback_reason: str | None = None

    matched = _match_in_available(resolved_req, available_set) if available_set else (resolved_req, None)
    if matched is not None:
        target_model, suffix_effort = matched
        if suffix_effort:
            resolved_effort = suffix_effort
    else:
        if not allow_auto_fallback:
            raise AgyModelSelectionError(resolved_req)
        chosen: tuple[str, str | None] | None = None
        for cand in current_candidates:
            hit = _match_in_available(cand, available_set)
            if hit is not None:
                chosen = hit
                break
        if chosen is None:
            raise AgyModelSelectionError(resolved_req)
        target_model, suffix_effort = chosen
        if suffix_effort:
            resolved_effort = suffix_effort
        fallback_reason = f"当前账号不支持模型「{resolved_req}」"

    fallback_candidates: list[str] = []
    for cand in current_candidates:
        hit = _match_in_available(cand, available_set) if available_set else (cand, None)
        if hit is not None and hit[0] != target_model and hit[0] not in fallback_candidates:
            fallback_candidates.append(hit[0])

    use_config_option_id = (
        str(model_opt["id"])
        if isinstance(model_opt, dict) and isinstance(model_opt.get("id"), str) and target_model in model_cfg_values
        else None
    )

    return {
        "requested_model": requested,
        "alias_from": alias_from,
        "target_model": target_model,
        "resolved_effort": resolved_effort,
        "use_config_option_id": use_config_option_id,
        "fallback_reason": fallback_reason,
        "fallback_candidates": fallback_candidates,
    }


def select_effort_call_for_config(
    config_options: Any,
    target_model: str,
    effort: str,
) -> tuple[tuple[str, dict[str, Any]] | None, str | None]:
    """Build `session/set_config_option` for `thought_level` using live post-model configOptions."""
    if is_orchestrator_model_id(target_model):
        return None, None
    thought = find_thought_level_option(config_options)
    if thought is None:
        return None, None
    cid, values, current_val = thought
    if not values:
        return None, None
    desired = (effort or "high").strip().lower()
    if desired in values:
        return ("session/set_config_option", {"configId": cid, "value": desired}), None
    chosen = "high" if "high" in values else (current_val if isinstance(current_val, str) and current_val in values else values[0])
    return (
        ("session/set_config_option", {"configId": cid, "value": chosen}),
        f"模型「{target_model}」不支持思考档位「{desired}」，已自动调整为「{chosen}」",
    )


def select_model_and_effort_calls(
    setup_result: dict[str, Any],
    model: str,
    effort: str,
    *,
    validate: bool = False,
) -> list[tuple[str, dict[str, Any]]]:
    """Compute ACP RPC calls to apply model + thought_level across agy 1.3..1.5+."""
    calls: list[tuple[str, dict[str, Any]]] = []
    config_options = setup_result.get("configOptions")
    available = {m["id"] for m in extract_model_catalog_from_setup(setup_result)}

    family, _, suffix = model.rpartition("-")
    has_variant_suffix = bool(family and suffix.lower() in EFFORT_VARIANTS)

    target_model = model
    resolved_effort = suffix.lower() if has_variant_suffix else effort
    if available and model not in available and has_variant_suffix and family in available:
        target_model = family
    elif validate and available and model not in available:
        raise AgyModelSelectionError(model)

    calls.append(("session/set_model", {"modelId": target_model}))

    if isinstance(config_options, list) and not is_orchestrator_model_id(target_model):
        for opt in config_options:
            if not isinstance(opt, dict) or opt.get("category") != "thought_level":
                continue
            cid = opt.get("id")
            values = {
                str(o.get("value"))
                for o in (opt.get("options") or [])
                if isinstance(o, dict) and o.get("value") is not None
            }
            if isinstance(cid, str) and resolved_effort in values:
                calls.append(("session/set_config_option", {"configId": cid, "value": resolved_effort}))
            break
    return calls

