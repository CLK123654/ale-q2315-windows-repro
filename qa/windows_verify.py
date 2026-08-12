from __future__ import annotations

import csv
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "task"
EVIDENCE = ROOT / "evidence"
RUN_ROOT = ROOT / ".qa-run"


def run(command: list[str]):
    return subprocess.run(command, text=True, capture_output=True, check=False, timeout=300)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): sha(p) for p in sorted(root.rglob("*")) if p.is_file()}


def reset(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)


def extract(archive: Path, target: Path) -> None:
    target.mkdir(parents=True)
    with zipfile.ZipFile(archive) as package:
        package.extractall(target)


def build(input_root: Path, output_root: Path, psql: str):
    return run([
        sys.executable, str(ROOT / "implementation/run_review.py"),
        "--input", str(input_root / "input_data"), "--output", str(output_root),
        "--psql", psql, "--sql", str(ROOT / "implementation/lineage_review.sql"),
    ])


def main() -> None:
    reset(EVIDENCE)
    reset(RUN_ROOT)
    psql = os.getenv("PSQL_PATH") or shutil.which("psql")
    if not psql:
        raise RuntimeError("psql is unavailable")
    version = run([psql, "--version"])
    if version.returncode != 0 or "17." not in version.stdout:
        raise RuntimeError("PostgreSQL17 psql is required")
    expected = json.loads((ROOT / "qa/expected_hashes.json").read_text(encoding="utf-8"))
    actual = {name: sha(TASK / name) for name in expected}
    if actual != expected:
        raise AssertionError("attachment hash mismatch")
    (EVIDENCE / "attachment-hashes.json").write_text(json.dumps(actual, ensure_ascii=False, indent=2), encoding="utf-8")
    reference = RUN_ROOT / "reference"
    extract(TASK / "reference.zip", reference)
    reference_tree = tree(reference)
    records = []
    for root_id in ["clean-a", "clean-b"]:
        base = RUN_ROOT / root_id
        input_root = base / "input"
        extract(TASK / "输入数据包.zip", input_root)
        before = tree(input_root)
        for index in [1, 2]:
            output = base / f"run-{index}"
            process = build(input_root, output, psql)
            if process.returncode != 0:
                raise RuntimeError(process.stdout + process.stderr)
            if tree(output) != reference_tree:
                raise AssertionError(f"Reference mismatch in {root_id} run {index}")
            records.append({"root_id": root_id, "process_index": index, "return_code": 0, "generated_paths": sorted(reference_tree), "reference_match": True})
        if tree(input_root) != before:
            raise AssertionError("input changed")

    positive = RUN_ROOT / "positive"
    positive_input = positive / "input"
    extract(TASK / "输入数据包.zip", positive_input)
    policy = positive_input / "input_data/review_policy.csv"
    rows = list(csv.DictReader(policy.open(encoding="utf-8", newline="")))
    for row in rows:
        if row["policy_key"] == "block_fraction":
            row["policy_value"] = "0.550000"
    with policy.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["policy_key", "policy_value"], lineterminator="\n")
        writer.writeheader(); writer.writerows(rows)
    positive_output = positive / "output"
    process = build(positive_input, positive_output, psql)
    if process.returncode != 0:
        raise RuntimeError(process.stdout + process.stderr)
    affected = (positive_output / "exports/affected_lots.csv").read_text(encoding="utf-8")
    if "P01,pack,0.540000,MONITOR" not in affected:
        raise AssertionError("positive mutation did not change the action")
    (EVIDENCE / "positive-case.json").write_text(json.dumps({"field": "block_fraction", "before": "0.500000", "after": "0.550000", "P01_action": "MONITOR"}, ensure_ascii=False, indent=2), encoding="utf-8")

    negative = RUN_ROOT / "negative"
    negative_input = negative / "input"
    extract(TASK / "输入数据包.zip", negative_input)
    lots = negative_input / "input_data/lots.csv"
    values = lots.read_text(encoding="utf-8").splitlines()
    values.append(values[1])
    lots.write_text("\n".join(values) + "\n", encoding="utf-8")
    negative_output = negative / "output"
    process = build(negative_input, negative_output, psql)
    if process.returncode == 0 or (negative_output.exists() and any(negative_output.rglob("*"))):
        raise AssertionError("duplicate lot did not fail closed")
    (EVIDENCE / "negative-case.log").write_text(process.stdout + process.stderr, encoding="utf-8")
    node = shutil.which("node")
    node_version = run([node, "--version"]).stdout.strip() if node else "not available"
    summary = {
        "result": "PASS", "commit_sha": os.getenv("GITHUB_SHA", "local"), "workflow_run_id": os.getenv("GITHUB_RUN_ID", "local"),
        "runner_image": "windows-2025" if os.name == "nt" else "local", "runner_image_os": os.getenv("ImageOS", "local"),
        "platform": platform.platform(), "python_version": platform.python_version(), "node_version": node_version,
        "psql_version": version.stdout.strip(), "attachment_sha256": actual, "reference_path_count": len(reference_tree),
        "clean_directory_count": 2, "process_runs_per_directory": 2, "clean_runs": records,
        "positive_mutation": "PASS", "negative_case": "PASS"
    }
    (EVIDENCE / "windows-summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
