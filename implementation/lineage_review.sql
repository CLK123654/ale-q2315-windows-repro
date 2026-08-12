\set ON_ERROR_STOP on
SET client_min_messages TO warning;
SET TIME ZONE 'UTC';

DROP SCHEMA IF EXISTS lineage CASCADE;
CREATE SCHEMA lineage;

CREATE TABLE lineage.lot (
  lot_id text PRIMARY KEY,
  stage text NOT NULL CHECK (stage IN ('supplier','cell','module','pack')),
  stage_rank integer NOT NULL CHECK (stage_rank BETWEEN 1 AND 4),
  created_at timestamptz NOT NULL
);

CREATE TABLE lineage.edge_candidate (
  candidate_id text PRIMARY KEY,
  decision_priority integer NOT NULL CHECK (decision_priority > 0),
  parent_lot_id text NOT NULL,
  child_lot_id text NOT NULL,
  allocation_fraction numeric(12,6) NOT NULL,
  received_at timestamptz NOT NULL
);

CREATE TABLE lineage.quality_hold (
  hold_id text PRIMARY KEY,
  lot_id text NOT NULL,
  severity text NOT NULL,
  status text NOT NULL,
  recorded_at timestamptz NOT NULL
);

CREATE TABLE lineage.shipment (
  shipment_id text PRIMARY KEY,
  customer_id text NOT NULL,
  pack_lot_id text NOT NULL,
  shipped_units integer NOT NULL CHECK (shipped_units > 0),
  shipped_at timestamptz NOT NULL
);

CREATE TABLE lineage.review_policy (
  policy_key text PRIMARY KEY,
  policy_value text NOT NULL
);

SELECT format('COPY lineage.lot FROM %L WITH (FORMAT csv, HEADER true)', :'input_root' || '/lots.csv') \gexec
SELECT format('COPY lineage.edge_candidate FROM %L WITH (FORMAT csv, HEADER true)', :'input_root' || '/edge_candidates.csv') \gexec
SELECT format('COPY lineage.quality_hold FROM %L WITH (FORMAT csv, HEADER true)', :'input_root' || '/quality_holds.csv') \gexec
SELECT format('COPY lineage.shipment FROM %L WITH (FORMAT csv, HEADER true)', :'input_root' || '/shipments.csv') \gexec
SELECT format('COPY lineage.review_policy FROM %L WITH (FORMAT csv, HEADER true)', :'input_root' || '/review_policy.csv') \gexec

CREATE TABLE lineage.edge_decision AS
WITH enriched AS (
  SELECT
    e.*,
    p.stage_rank AS parent_stage_rank,
    c.stage_rank AS child_stage_rank,
    p.created_at AS parent_created_at,
    c.created_at AS child_created_at,
    row_number() OVER (
      PARTITION BY e.parent_lot_id, e.child_lot_id
      ORDER BY e.decision_priority, e.candidate_id
    ) AS pair_rank
  FROM lineage.edge_candidate e
  LEFT JOIN lineage.lot p ON p.lot_id = e.parent_lot_id
  LEFT JOIN lineage.lot c ON c.lot_id = e.child_lot_id
), running AS (
  SELECT
    enriched.*,
    sum(allocation_fraction) FILTER (
      WHERE parent_stage_rank IS NOT NULL
        AND child_stage_rank IS NOT NULL
        AND allocation_fraction > 0
        AND allocation_fraction <= 1
        AND parent_stage_rank < child_stage_rank
        AND parent_created_at <= child_created_at
        AND pair_rank = 1
    ) OVER (
      PARTITION BY child_lot_id
      ORDER BY decision_priority, candidate_id
      ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
    ) AS eligible_running_fraction
  FROM enriched
)
SELECT
  candidate_id,
  decision_priority,
  parent_lot_id,
  child_lot_id,
  allocation_fraction,
  CASE
    WHEN parent_stage_rank IS NULL OR child_stage_rank IS NULL THEN 'MISSING_LOT'
    WHEN allocation_fraction <= 0 OR allocation_fraction > 1 THEN 'INVALID_FRACTION'
    WHEN parent_stage_rank >= child_stage_rank OR parent_created_at > child_created_at THEN 'STAGE_OR_TIME_REGRESSION'
    WHEN pair_rank > 1 THEN 'DUPLICATE_EDGE'
    WHEN eligible_running_fraction > (SELECT policy_value::numeric FROM lineage.review_policy WHERE policy_key = 'max_child_fraction') THEN 'CHILD_OVERALLOCATED'
    ELSE 'ACCEPTED'
  END AS decision,
  coalesce(eligible_running_fraction, 0)::numeric(12,6) AS running_fraction
FROM running;

ALTER TABLE lineage.edge_decision ADD PRIMARY KEY (candidate_id);

CREATE TABLE lineage.genealogy_edge (
  candidate_id text PRIMARY KEY REFERENCES lineage.edge_candidate(candidate_id),
  parent_lot_id text NOT NULL REFERENCES lineage.lot(lot_id),
  child_lot_id text NOT NULL REFERENCES lineage.lot(lot_id),
  allocation_fraction numeric(12,6) NOT NULL CHECK (allocation_fraction > 0 AND allocation_fraction <= 1),
  UNIQUE (parent_lot_id, child_lot_id)
);

INSERT INTO lineage.genealogy_edge
SELECT candidate_id, parent_lot_id, child_lot_id, allocation_fraction
FROM lineage.edge_decision
WHERE decision = 'ACCEPTED';

CREATE INDEX genealogy_edge_parent_idx ON lineage.genealogy_edge(parent_lot_id);
CREATE INDEX genealogy_edge_child_idx ON lineage.genealogy_edge(child_lot_id);
CREATE INDEX quality_hold_active_idx ON lineage.quality_hold(severity, status, recorded_at);
CREATE INDEX shipment_pack_idx ON lineage.shipment(pack_lot_id);

CREATE TABLE lineage.active_hold AS
SELECT h.*
FROM lineage.quality_hold h
WHERE h.severity = (SELECT policy_value FROM lineage.review_policy WHERE policy_key = 'active_severity')
  AND h.status = (SELECT policy_value FROM lineage.review_policy WHERE policy_key = 'active_status')
  AND h.recorded_at <= (SELECT policy_value::timestamptz FROM lineage.review_policy WHERE policy_key = 'cutoff_utc');

ALTER TABLE lineage.active_hold ADD PRIMARY KEY (hold_id);

CREATE TABLE lineage.lineage_path AS
WITH RECURSIVE walk AS (
  SELECT
    h.hold_id,
    h.lot_id AS source_lot_id,
    h.lot_id AS target_lot_id,
    0 AS depth,
    1.000000::numeric AS exposure_fraction,
    ARRAY[h.lot_id]::text[] AS visited
  FROM lineage.active_hold h
  UNION ALL
  SELECT
    w.hold_id,
    w.source_lot_id,
    e.child_lot_id,
    w.depth + 1,
    w.exposure_fraction * e.allocation_fraction,
    w.visited || e.child_lot_id
  FROM walk w
  JOIN lineage.genealogy_edge e ON e.parent_lot_id = w.target_lot_id
  WHERE NOT e.child_lot_id = ANY(w.visited)
)
SELECT
  hold_id,
  source_lot_id,
  target_lot_id,
  min(depth) AS min_depth,
  count(*) AS path_count,
  least(sum(exposure_fraction), 1)::numeric(12,6) AS exposure_fraction
FROM walk
GROUP BY hold_id, source_lot_id, target_lot_id;

CREATE TABLE lineage.affected_lot AS
SELECT
  p.target_lot_id AS lot_id,
  l.stage,
  least(sum(p.exposure_fraction), 1)::numeric(12,6) AS exposure_fraction,
  CASE
    WHEN least(sum(p.exposure_fraction), 1) >= (SELECT policy_value::numeric FROM lineage.review_policy WHERE policy_key = 'block_fraction') THEN 'BLOCK'
    ELSE 'MONITOR'
  END AS action
FROM lineage.lineage_path p
JOIN lineage.lot l ON l.lot_id = p.target_lot_id
GROUP BY p.target_lot_id, l.stage;

ALTER TABLE lineage.affected_lot ADD PRIMARY KEY (lot_id);

CREATE TABLE lineage.customer_impact AS
SELECT
  s.customer_id,
  count(*) AS shipment_count,
  sum(s.shipped_units) AS shipped_units,
  sum(ceil(s.shipped_units * a.exposure_fraction))::integer AS at_risk_units,
  string_agg(DISTINCT s.pack_lot_id, '|' ORDER BY s.pack_lot_id) AS pack_lot_ids
FROM lineage.shipment s
JOIN lineage.affected_lot a ON a.lot_id = s.pack_lot_id AND a.stage = 'pack'
GROUP BY s.customer_id;

ALTER TABLE lineage.customer_impact ADD PRIMARY KEY (customer_id);
