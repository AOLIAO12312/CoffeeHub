DROP VIEW IF EXISTS v_shift_requirement_coverage;
DROP VIEW IF EXISTS v_requirement_coverage_segments;
DROP VIEW IF EXISTS v_assignment_presence;

CREATE VIEW v_assignment_presence AS
WITH active AS (
    SELECT * FROM assignment WHERE status IN ('PLANNED', 'CONFIRMED')
), boundaries AS (
    SELECT assignment_id, planned_start_at AS at FROM active
    UNION SELECT assignment_id, planned_end_at FROM active
    UNION SELECT a.assignment_id, l.start_at
      FROM active a JOIN leave_request l USING (employee_id)
     WHERE l.status = 'APPROVED' AND l.start_at > a.planned_start_at AND l.start_at < a.planned_end_at
    UNION SELECT a.assignment_id, l.end_at
      FROM active a JOIN leave_request l USING (employee_id)
     WHERE l.status = 'APPROVED' AND l.end_at > a.planned_start_at AND l.end_at < a.planned_end_at
), segments AS (
    SELECT assignment_id, at AS segment_start,
           LEAD(at) OVER (PARTITION BY assignment_id ORDER BY at) AS segment_end
      FROM boundaries
)
SELECT a.*, s.segment_start, s.segment_end, EXISTS (
    SELECT 1 FROM leave_request l WHERE l.employee_id = a.employee_id AND l.status = 'APPROVED'
      AND l.start_at < s.segment_end AND l.end_at > s.segment_start
) AS on_leave
FROM active a JOIN segments s USING (assignment_id) WHERE s.segment_end IS NOT NULL;

-- Evaluate coverage wherever the staffing can change, including a handoff between two replacements.
CREATE VIEW v_requirement_coverage_segments AS
WITH requirements AS (
    SELECT r.*, s.store_id, s.business_date, s.traffic_level,
           s.start_at AS shift_start_at, s.end_at AS shift_end_at,
           MAX(s.start_at, COALESCE(r.window_start_at, s.start_at)) AS coverage_start_at,
           MIN(s.end_at, COALESCE(r.window_end_at, s.end_at)) AS coverage_end_at
      FROM shift_requirement r JOIN shift s ON s.shift_id = r.shift_id
), qualified AS (
    SELECT r.requirement_id, a.employee_id, a.segment_start AS start_at, a.segment_end AS end_at
      FROM requirements r
      JOIN v_assignment_presence a ON a.shift_id = r.shift_id AND a.on_leave = 0
      JOIN employee e ON e.employee_id = a.employee_id
     WHERE a.segment_start < r.coverage_end_at AND a.segment_end > r.coverage_start_at
       AND (r.employment_type IS NULL OR e.employment_type = r.employment_type)
       AND (r.skill_code IS NULL OR EXISTS (
           SELECT 1 FROM employee_skill es
            WHERE es.employee_id = a.employee_id AND es.skill_code = r.skill_code
              AND es.level >= COALESCE(r.min_skill_level, 1)
              AND (r.require_certified = 0 OR (es.certified = 1
                   AND (es.cert_expires_on IS NULL OR es.cert_expires_on >= r.business_date)))
       ))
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
)
SELECT r.requirement_id, r.shift_id, r.store_id, r.business_date, r.shift_start_at, r.shift_end_at,
       r.traffic_level, r.role_label, r.skill_code, r.min_skill_level, r.require_certified,
       r.employment_type, r.min_count, r.priority, c.headcount AS covered_count,
       MAX(0, r.min_count - c.headcount) AS gap_count, c.at AS segment_start,
       LEAD(c.at, 1, r.coverage_end_at) OVER (PARTITION BY r.requirement_id ORDER BY c.at) AS segment_end
  FROM requirements r JOIN headcounts c USING (requirement_id);

CREATE VIEW v_shift_requirement_coverage AS
SELECT requirement_id, shift_id, store_id, business_date, shift_start_at, shift_end_at,
       traffic_level, role_label, skill_code, min_skill_level, require_certified, employment_type,
       min_count, priority, MIN(covered_count) AS covered_count, MAX(gap_count) AS gap_count
  FROM v_requirement_coverage_segments GROUP BY requirement_id;
