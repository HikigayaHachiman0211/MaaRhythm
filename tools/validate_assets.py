"""Validate MaaRhythm Project Interface V2, pipeline schemas, graph links, and plugins."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from jsonschema import Draft7Validator, Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

ROOT_DIR = Path(__file__).resolve().parents[1]
ASSETS_DIR = ROOT_DIR / "assets"
SCHEMAS_DIR = ROOT_DIR / "schemas"
AGENT_DIR = ROOT_DIR / "agent"


def _ensure_agent_on_path() -> None:
    if str(AGENT_DIR) not in sys.path:
        sys.path.insert(0, str(AGENT_DIR))


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _merge_node_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_node_dicts(merged[key], val)
        else:
            merged[key] = val
    return merged


def _extract_target_node_name(ref: str) -> str | None:
    text = str(ref).strip()
    if not text:
        return None
    if text.startswith("[") and "]" in text:
        prefix, rest = text.split("]", 1)
        if prefix.lstrip("[") == "Anchor":
            return None
        return rest.strip() or None
    return text


def _iter_node_refs(node: dict[str, Any]) -> list[str]:
    refs: list[str] = []
    for field in ("next", "on_error", "interrupt"):
        raw = node.get(field)
        if isinstance(raw, str):
            refs.append(raw)
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, str):
                    refs.append(item)
                elif isinstance(item, dict) and isinstance(item.get("name"), str):
                    refs.append(item["name"])
    return refs


def validate_all(
    assets_dir: Path = ASSETS_DIR,
    schemas_dir: Path = SCHEMAS_DIR,
) -> list[str]:
    """Validate interface.json, all pipeline JSONs, resource graphs, templates, and plugins."""
    errors: list[str] = []

    _ensure_agent_on_path()
    from maarhythm.maa_plugins import REGISTERED_ACTIONS, REGISTERED_RECOGNITIONS

    interface_path = assets_dir / "interface.json"
    interface_schema_path = schemas_dir / "interface.schema.json"
    pipeline_schema_path = schemas_dir / "pipeline.schema.json"

    if not interface_path.exists():
        return [f"Missing interface.json at {interface_path}"]
    if not interface_schema_path.exists():
        return [f"Missing interface.schema.json at {interface_schema_path}"]
    if not pipeline_schema_path.exists():
        return [f"Missing pipeline.schema.json at {pipeline_schema_path}"]

    interface_data = _load_json(interface_path)
    interface_schema = _load_json(interface_schema_path)
    pipeline_schema = _load_json(pipeline_schema_path)
    if "$id" not in pipeline_schema:
        pipeline_schema["$id"] = pipeline_schema_path.resolve().as_uri()

    resources_map: list[tuple[str, Resource]] = []
    for sfile in sorted(schemas_dir.glob("*.schema.json")):
        sdata = _load_json(sfile)
        res = Resource.from_contents(sdata, default_specification=DRAFT202012)
        resources_map.append((sfile.resolve().as_uri(), res))
        resources_map.append((sfile.name, res))
        resources_map.append((f"./{sfile.name}", res))
    schema_registry = Registry().with_resources(resources_map)

    iface_validator = Draft7Validator(interface_schema)
    for err in sorted(iface_validator.iter_errors(interface_data), key=lambda e: list(e.path)):
        loc = ".".join(str(p) for p in err.path) or "<root>"
        errors.append(f"[interface.json @ {loc}] {err.message}")

    pipe_validator = Draft202012Validator(pipeline_schema, registry=schema_registry)
    pipeline_files = sorted((assets_dir / "resource").rglob("pipeline/*.json"))
    if not pipeline_files:
        errors.append(f"No pipeline JSON files found under {assets_dir / 'resource'}")

    for pfile in pipeline_files:
        pdata = _load_json(pfile)
        for err in sorted(pipe_validator.iter_errors(pdata), key=lambda e: list(e.path)):
            loc = ".".join(str(p) for p in err.path) or "<root>"
            rel = pfile.relative_to(assets_dir)
            errors.append(f"[{rel} @ {loc}] {err.message}")

    # Validate internal references in interface.json.
    controllers_map = {c["name"]: c for c in interface_data.get("controller", []) if "name" in c}
    controllers = set(controllers_map.keys())
    resources = {r["name"]: r for r in interface_data.get("resource", []) if "name" in r}
    groups = {g["name"] for g in interface_data.get("group", []) if "name" in g}
    options = interface_data.get("option", {})
    tasks = {t["name"]: t for t in interface_data.get("task", []) if "name" in t}

    for cname, ctrl_cfg in controllers_map.items():
        for opt in ctrl_cfg.get("option", []):
            if opt not in options:
                errors.append(f"[interface.json controller:{cname}] unknown option '{opt}'")
        for rel_path in ctrl_cfg.get("attach_resource_path", []):
            attach_dir = (interface_path.parent / rel_path).resolve()
            if not attach_dir.exists():
                errors.append(
                    f"[interface.json controller:{cname}] missing attach_resource_path: {rel_path}"
                )

    for rname, res_cfg in resources.items():
        for cname in res_cfg.get("controller", []):
            if cname not in controllers:
                errors.append(f"[interface.json resource:{rname}] unknown controller '{cname}'")

    for oname, opt_cfg in options.items():
        for cname in opt_cfg.get("controller", []):
            if cname not in controllers:
                errors.append(f"[interface.json option:{oname}] unknown controller '{cname}'")
        for rname in opt_cfg.get("resource", []):
            if rname not in resources:
                errors.append(f"[interface.json option:{oname}] unknown resource '{rname}'")

    for tname, task in tasks.items():
        for opt in task.get("option", []):
            if opt not in options:
                errors.append(f"[interface.json task:{tname}] unknown option '{opt}'")
        for grp in task.get("group", []):
            if grp not in groups:
                errors.append(f"[interface.json task:{tname}] unknown group '{grp}'")
        for ctrl in task.get("controller", []):
            if ctrl not in controllers:
                errors.append(f"[interface.json task:{tname}] unknown controller '{ctrl}'")
        for res in task.get("resource", []):
            if res not in resources:
                errors.append(f"[interface.json task:{tname}] unknown resource '{res}'")

    for preset in interface_data.get("preset", []):
        pname = preset.get("name", "<unnamed>")
        for ptask in preset.get("task", []):
            pt_name = ptask.get("name")
            if pt_name not in tasks:
                errors.append(f"[interface.json preset:{pname}] unknown task '{pt_name}'")
            for opt_key in ptask.get("option", {}):
                if opt_key not in options:
                    errors.append(f"[interface.json preset:{pname}] unknown option '{opt_key}'")

    def _validate_resource_stack(stack_label: str, rname: str, rel_paths: list[str]) -> None:
        merged_nodes: dict[str, dict[str, Any]] = {}
        image_dirs: list[Path] = []
        ocr_dirs: list[Path] = []

        for rel_path in rel_paths:
            res_dir = (interface_path.parent / rel_path).resolve()
            if not res_dir.exists():
                errors.append(f"[{stack_label}] missing path: {rel_path}")
                continue
            img_dir = res_dir / "image"
            if img_dir.exists():
                image_dirs.append(img_dir)
            ocr_dir = res_dir / "model" / "ocr"
            if ocr_dir.exists():
                ocr_dirs.append(ocr_dir)
            pipe_dir = res_dir / "pipeline"
            if not pipe_dir.exists():
                continue
            for pfile in sorted(pipe_dir.rglob("*.json")):
                pdata = _load_json(pfile)
                for node_name, node_body in pdata.items():
                    if node_name.startswith("$") or not isinstance(node_body, dict):
                        continue
                    if node_name in merged_nodes:
                        merged_nodes[node_name] = _merge_node_dicts(merged_nodes[node_name], node_body)
                    else:
                        merged_nodes[node_name] = dict(node_body)

        for tname, task in tasks.items():
            allowed_res = task.get("resource")
            if allowed_res and rname not in allowed_res:
                continue
            entry = task.get("entry")
            if entry not in merged_nodes:
                errors.append(f"[{stack_label}] missing task entry node '{entry}' for task '{tname}'")

        uses_ocr = any(body.get("recognition") == "OCR" for body in merged_nodes.values())
        if uses_ocr:
            for ocr_file in ("det.onnx", "rec.onnx", "keys.txt"):
                if not any((d / ocr_file).is_file() and (d / ocr_file).stat().st_size > 0 for d in ocr_dirs):
                    errors.append(f"[{stack_label}] missing required OCR asset 'model/ocr/{ocr_file}'")

        for node_name, node_body in merged_nodes.items():
            if "interrupt" in node_body:
                errors.append(
                    f"[{stack_label} node:{node_name}] deprecated v4 'interrupt' field; use '[JumpBack]...' in 'next'"
                )
            for ref in _iter_node_refs(node_body):
                target = _extract_target_node_name(ref)
                if target and target not in merged_nodes:
                    errors.append(f"[{stack_label} node:{node_name}] unresolved target node '{target}'")

            templates = node_body.get("template")
            if isinstance(templates, str):
                templates = [templates]
            if isinstance(templates, list):
                for tpl in templates:
                    if not any((d / tpl).exists() for d in image_dirs):
                        errors.append(f"[{stack_label} node:{node_name}] missing template file '{tpl}'")

            c_reco = node_body.get("custom_recognition")
            if isinstance(c_reco, str) and c_reco not in REGISTERED_RECOGNITIONS:
                errors.append(
                    f"[{stack_label} node:{node_name}] unregistered custom_recognition '{c_reco}'"
                )

            c_act = node_body.get("custom_action")
            if isinstance(c_act, str) and c_act not in REGISTERED_ACTIONS:
                errors.append(
                    f"[{stack_label} node:{node_name}] unregistered custom_action '{c_act}'"
                )

    # Validate each resource bundle layer-by-layer (base + attached controller overlays).
    for rname, res_cfg in resources.items():
        base_paths = list(res_cfg.get("path", []))
        _validate_resource_stack(f"resource:{rname}", rname, base_paths)
        for cname in res_cfg.get("controller", []):
            ctrl_cfg = controllers_map.get(cname)
            if not ctrl_cfg:
                continue
            attach_paths = list(ctrl_cfg.get("attach_resource_path", []))
            if attach_paths:
                _validate_resource_stack(
                    f"resource:{rname}+controller:{cname}",
                    rname,
                    base_paths + attach_paths,
                )

    return errors


def main() -> int:
    errors = validate_all()
    if errors:
        print(f"Asset validation FAILED with {len(errors)} error(s):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    iface = _load_json(ASSETS_DIR / "interface.json")
    print(
        f"Asset validation PASSED: {len(iface.get('resource', []))} resource profiles, "
        f"{len(iface.get('task', []))} tasks validated against official MaaFramework schemas."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
