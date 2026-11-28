DROP VIEW IF EXISTS v_shift_requirement_coverage;

-- Evaluate coverage wherever the staffing can change, including a handoff between two replacements.
CREATE VIEW v_shift_requirement_coverage AS
WITH requirements AS (
    SELECT r.*, s.store_id, s.business_date, s.traffic_level,
           s.start_at AS shift_start_at, s.end_at AS shift_end_at,
           MAX(s.start_at, COALESCE(r.window_start_at, s.start_at)) AS coverage_start_at,
           MIN(s.end_at, COALESCE(r.window_end_at, s.end_at)) AS coverage_end_at
      FROM shift_requirement r JOIN shift s ON s.shift_id = r.shift_id
), qualified AS (
    SELECT r.requirement_id, a.employee_id, a.planned_start_at AS start_at, a.planned_end_at AS end_at
      FROM requirements r
      JOIN assignment a ON a.shift_id = r.shift_id AND a.status IN ('PLANNED', 'CONFIRMED')
      JOIN employee e ON e.employee_id = a.employee_id
     WHERE a.planned_start_at < r.coverage_end_at AND a.planned_end_at > r.coverage_start_at
       AND (r.employment_type IS NULL OR e.employment_type = r.employment_type)
       AND (r.skill_code IS NULL OR EXISTS (
           SELECT 1 FROM employee_skill es
            WHERE es.employee_id = a.employee_id AND es.skill_code = r.skill_code
              AND es.level >= COALESCE(r.min_skill_level, 1)
              AND (r.require_certified = 0 OR (es.certified = 1
                   AND (es.cert_expires_on IS NULL OR es.cert_expires_on >= r.business_date)))
       ))
       AND NOT EXISTS (
           SELECT 1 FROM leave_request l
            WHERE l.employee_id = a.employee_id AND l.status = 'APPROVED'
              AND a.planned_start_at < l.end_at AND a.planned_end_at > l.start_at
       )
), points AS (
    SELECT requirement_id, coverage_start_at AS at
      FROM requirements WHERE coverage_start_at < coverage_end_at
    UNION
    SELECT q.requirement_id, q.start_at FROM qualified q JOIN requirements r USING (requirement_id)
     WHERE q.start_at > r.coverage_start_at AND q.start_at < r.coverage_end_at
    UNION
    SELECT q.requirement_id, q.end_at FROM qualified q JOIN requirements r USING (requirement_id)
     WHERE q.end_at > r.coverage_start_at AND q.end_at < r.coverage_end_at
), headcounts AS (
    SELECT p.requirement_id, p.at, COUNT(DISTINCT q.employee_id) AS headcount
      FROM points p LEFT JOIN qualified q
        ON q.requirement_id = p.requirement_id AND q.start_at <= p.at AND p.at < q.end_at
     GROUP BY p.requirement_id, p.at
), coverage AS (
    SELECT requirement_id, MIN(headcount) AS covered_count FROM headcounts GROUP BY requirement_id
)
SELECT r.requirement_id, r.shift_id, r.store_id, r.business_date, r.shift_start_at, r.shift_end_at,
       r.traffic_level, r.role_label, r.skill_code, r.min_skill_level, r.require_certified,
       r.employment_type, r.min_count, r.priority, c.covered_count,
       MAX(0, r.min_count - c.covered_count) AS gap_count
  FROM requirements r JOIN coverage c USING (requirement_id);
