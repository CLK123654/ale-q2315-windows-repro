from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path


QUERIES = {
    "exports/edge_decisions.csv": """
SELECT candidate_id, decision_priority, parent_lot_id, child_lot_id,
       to_char(allocation_fraction, 'FM0.000000') AS allocation_fraction,
       decision,
       to_char(running_fraction, 'FM0.000000') AS running_fraction
FROM lineage.edge_decision
ORDER BY candidate_id
""",
    "exports/affected_lots.csv": """
SELECT lot_id, stage,
       to_char(exposure_fraction, 'FM0.000000') AS exposure_fraction,
       action
FROM lineage.affected_lot
ORDER BY lot_id
""",
    "exports/customer_impact.csv": """
SELECT customer_id, shipment_count, shipped_units, at_risk_units, pack_lot_ids
FROM lineage.customer_impact
ORDER BY customer_id
""",
    "reports/review_summary.csv": """
SELECT metric, value
FROM (
  VALUES
    (1, 'lot_count', (SELECT count(*)::text FROM lineage.lot)),
    (2, 'candidate_count', (SELECT count(*)::text FROM lineage.edge_candidate)),
    (3, 'accepted_edge_count', (SELECT count(*)::text FROM lineage.edge_decision WHERE decision = 'ACCEPTED')),
    (4, 'rejected_edge_count', (SELECT count(*)::text FROM lineage.edge_decision WHERE decision <> 'ACCEPTED')),
    (5, 'active_hold_count', (SELECT count(*)::text FROM lineage.active_hold)),
    (6, 'affected_lot_count', (SELECT count(*)::text FROM lineage.affected_lot)),
    (7, 'customer_count', (SELECT count(*)::text FROM lineage.customer_impact)),
    (8, 'shipped_units', (SELECT coalesce(sum(shipped_units), 0)::text FROM lineage.customer_impact)),
    (9, 'at_risk_units', (SELECT coalesce(sum(at_risk_units), 0)::text FROM lineage.customer_impact))
) AS summary(sort_key, metric, value)
ORDER BY sort_key
""",
}


def run(command: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(command, capture_output=True, check=False)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--psql", required=True)
    parser.add_argument("--sql", required=True)
    args = parser.parse_args()

    input_root = Path(args.input).resolve()
    output_root = Path(args.output).resolve()
    psql = Path(args.psql).resolve()
    sql = Path(args.sql).resolve()
    if output_root.exists() and any(output_root.iterdir()):
        raise ValueError("output directory must be empty")
    output_root.mkdir(parents=True, exist_ok=True)

    process = run(
        [
            str(psql),
            "--no-psqlrc",
            "--set=ON_ERROR_STOP=1",
            f"--set=input_root={input_root.as_posix()}",
            f"--file={sql}",
        ]
    )
    if process.returncode != 0:
        raise RuntimeError((process.stdout + process.stderr).decode("utf-8", errors="replace"))

    sql_target = output_root / "sql/lineage_review.sql"
    sql_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(sql, sql_target)
    for relative, query in QUERIES.items():
        query_process = run(
            [
                str(psql),
                "--no-psqlrc",
                "--set=ON_ERROR_STOP=1",
                "--csv",
                "--command",
                query,
            ]
        )
        if query_process.returncode != 0:
            raise RuntimeError((query_process.stdout + query_process.stderr).decode("utf-8", errors="replace"))
        target = output_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        normalized = query_process.stdout.replace(b"\r\n", b"\n")
        target.write_bytes(normalized)


if __name__ == "__main__":
    main()
