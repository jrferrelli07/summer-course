#!/usr/bin/env python3
"""Generate a compact declared-plan index from committed plan documents only."""
import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path, PurePosixPath
from urllib.parse import quote

import yaml

ROOT = Path(__file__).resolve().parents[2]
STATES = ("completed", "in_progress", "pending", "cancelled")
EXCLUDED = {"archive", "archives", "vendor", "node_modules", ".git", "_scratch", "fixtures"}

def tracked_paths(root, roots):
    if not roots:
        return []
    raw = subprocess.check_output(["git", "ls-files", "-z", "--", *roots], cwd=root)
    paths = set()
    for path in raw.decode("utf-8").split("\0"):
        p = PurePosixPath(path)
        if not path or not path.endswith(".plan.md") or any(x.lower() in EXCLUDED for x in p.parts):
            continue
        if p.is_absolute() or ".." in p.parts:
            raise ValueError("Unsafe tracked path")
        if any(path.startswith(r.rstrip("/") + "/") for r in roots):
            paths.add(path)
    return sorted(paths)

def parse_plan(path, raw):
    text = raw.decode("utf-8-sig")
    result = {"path": path, "kind": "unclassified", "declared_status": None,
              "counts": None, "open_todos": []}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        if re.search(r"(?im)^# .*pointer|do not execute this stub", text[:2000]):
            result["kind"] = "pointer"
            return result
        legacy = re.search(r"(?im)^\*\*Status:\*\*\s*([a-z_]+)\b", text[:4000])
        if legacy and legacy.group(1).lower() in {"executed", "executed_with_blockers", "in_progress", "pending", "completed", "cancelled"}:
            result["kind"] = "legacy"
            result["declared_status"] = legacy.group(1).lower()
        return result
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
        meta = yaml.safe_load("\n".join(lines[1:end]))
    except (StopIteration, yaml.YAMLError):
        result["kind"] = "invalid"
        return result
    if not isinstance(meta, dict):
        result["kind"] = "invalid"
        return result
    declared = meta.get("status")
    if isinstance(declared, str) and declared in {"executed", "executed_with_blockers", "completed", "in_progress", "pending", "cancelled", "open", "draft", "planned", "approved"}:
        result["declared_status"] = declared
    if meta.get("execution_authority") == "pointer" or meta.get("kind") == "pointer":
        result["kind"] = "pointer"
        return result
    if meta.get("kind") in {"historical", "historical_execution_record"}:
        result["kind"] = "historical"
        return result
    todos = meta.get("todos")
    if not isinstance(todos, list) or not todos:
        return result
    counts = dict.fromkeys(STATES, 0)
    ids = set()
    opened = []
    for t in todos:
        if not isinstance(t, dict) or not isinstance(t.get("id"), str) or not t["id"].strip() or t["id"] in ids or t.get("status") not in STATES:
            result["kind"] = "invalid"
            return result
        ids.add(t["id"])
        counts[t["status"]] += 1
        if t["status"] in {"pending", "in_progress"}:
            opened.append({"id": t["id"], "status": t["status"]})
    result.update(kind="tracked", counts=counts, open_todos=opened)
    return result

def summarize(plans):
    counted = [p for p in plans if p["kind"] == "tracked"]
    return {"plan_documents": len(plans), "tracked_plans": len(counted),
            "open_plans": sum(bool(p["open_todos"]) for p in counted),
            "todo_counts": {s: sum(p["counts"][s] for p in counted) for s in STATES},
            "unclassified_plans": sum(p["kind"] in {"invalid", "unclassified", "legacy"} for p in plans),
            "pointer_or_historical": sum(p["kind"] in {"pointer", "historical"} for p in plans)}

def generate(root, config):
    paths = tracked_paths(root, config["plan_roots"])
    digest = hashlib.sha256()
    plans = []
    for path in paths:
        p = root / path
        if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(root.resolve()):
            raise ValueError("Plan is not a regular in-repository file")
        raw = p.read_bytes()
        if len(raw) > 8_000_000:
            raise ValueError("Plan exceeds size bound")
        digest.update(path.encode("utf-8") + b"\0" + hashlib.sha256(raw).digest())
        plans.append(parse_plan(path, raw))
    return {"schema_version": 1, "repository": config["repository"],
            "default_branch": config["default_branch"], "coverage": "configured_roots" if config["plan_roots"] else "no_configured_plan_roots",
            "plan_roots": config["plan_roots"], "input_sha256": digest.hexdigest(),
            "summary": summarize(plans), "plans": plans}

def md(value):
    return str(value).replace("|", "&#124;").replace("\r", " ").replace("\n", " ").replace("<", "&lt;").replace(">", "&gt;")

def render(data):
    s = data["summary"]
    lines = ["# Current status", "", "Generated from declared plan metadata by .github/status/generate.py; not verified acceptance, production readiness, or local worktree status.", "",
             "Coverage: " + data["coverage"], "",
             f"Plan documents: {s['plan_documents']} | Tracked: {s['tracked_plans']} | Open: {s['open_plans']} | Unclassified/legacy: {s['unclassified_plans']}", "",
             "| Plan | Kind | Declared status | Completed | In progress | Pending | Cancelled |", "|---|---|---|---:|---:|---:|---:|"]
    for p in data["plans"]:
        counts = p["counts"] or {}
        label = md(p["path"]).replace("[", "&#91;").replace("]", "&#93;")
        lines.append("| [" + label + "](" + quote(p["path"], safe="/") + ") | " + p["kind"] + " | " + md(p["declared_status"] or "—") + " | " + " | ".join(str(counts.get(k, "—")) for k in STATES) + " |")
    lines += ["", "Machine-readable source: [STATUS_MANIFEST.json](STATUS_MANIFEST.json).", ""]
    return "\n".join(lines)

def self_test():
    p = parse_plan("plans/test.plan.md", b"---\nname: demo\ntodos:\n  - id: a\n    status: completed\n  - id: b\n    status: pending\n---\n")
    assert p["kind"] == "tracked" and p["counts"]["completed"] == 1 and p["open_todos"] == [{"id":"b","status":"pending"}]
    assert parse_plan("p", b"# Hub pointer\nDo not execute this stub")["kind"] == "pointer"
    assert parse_plan("p", b"---\ntodos: [bad]\n---\n")["kind"] == "invalid"
    assert summarize([p])["open_plans"] == 1

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    self_test()
    if args.self_test:
        return
    config = json.loads((ROOT / ".github/status/config.json").read_text(encoding="utf-8"))
    data = generate(ROOT, config)
    (ROOT / "STATUS_MANIFEST.json").write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (ROOT / "CURRENT_STATUS.md").write_text(render(data), encoding="utf-8")

if __name__ == "__main__":
    main()
