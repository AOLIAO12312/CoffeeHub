-- =============================================================================
-- 演示种子数据（与 schema.sql 配套）
-- 场景: 2026-11-23(周一) ~ 2026-11-29(周日) 排班周；初始状态为已发布的干净排班
-- 说明: 本文件为 CoffeeHub Demo 的初始状态（干净的基础排班，无未处理请假）；
--       所有事件、缺口、候补、协商、变更单与应急预案由 Web 端触发后写入。
-- =============================================================================

-- ---------------------------------------------------------------------------
-- 1. 门店
-- ---------------------------------------------------------------------------
INSERT INTO store (store_id, store_name, city, district, timezone,
                   open_time, close_time, weekly_labor_budget_cents, status) VALUES
('SZ-NS-01', '深圳南山科技园店', '深圳', '南山区', 'Asia/Shanghai',
 '07:00', '22:00', 900000, 'OPEN'),
('SZ-FT-02', '深圳福田中心店', '深圳', '福田区', 'Asia/Shanghai',
 '07:00', '22:00', 850000, 'OPEN');

-- ---------------------------------------------------------------------------
-- 2. 技能字典
-- ---------------------------------------------------------------------------
INSERT INTO skill (skill_code, skill_name, max_level, is_certifiable, description) VALUES
('BARISTA',   '咖啡师出品', 3, 1, '意式/手冲出品能力，3 级为资深，可持证'),
('CASHIER',   '收银点单',   3, 0, '收银、会员与点单系统'),
('LATTE_ART', '拉花',       3, 0, '拉花与饮品呈现'),
('SHIFT_LEAD', '值班管理',  3, 0, '班次现场管理、开闭店'),
('TRAINER',   '带训',       3, 1, '新人带训资质');

-- ---------------------------------------------------------------------------
-- 3. 员工（主店 5 名全职 + 5 名兼职；另 2 名福田店员工作为跨店借调候选）
-- ---------------------------------------------------------------------------
INSERT INTO employee (employee_id, home_store_id, name, employment_type,
                      hourly_rate_cents, weekly_contract_minutes,
                      phone_masked, status, hired_on) VALUES
('EMP001', 'SZ-NS-01', '陈晓', 'FULL_TIME', 3200, 2400, '138****0001', 'ACTIVE', '2023-03-01'),
('EMP002', 'SZ-NS-01', '李雷', 'FULL_TIME', 2800, 2400, '138****0002', 'ACTIVE', '2024-05-20'),
('EMP003', 'SZ-NS-01', '王芳', 'FULL_TIME', 2700, 2400, '138****0003', 'ACTIVE', '2024-08-12'),
('EMP004', 'SZ-NS-01', '张伟', 'PART_TIME', 2200, 1440, '138****0004', 'ACTIVE', '2025-09-01'),
('EMP005', 'SZ-NS-01', '刘洋', 'PART_TIME', 2200, 1440, '138****0005', 'ACTIVE', '2025-06-15'),
('EMP006', 'SZ-NS-01', '赵敏', 'PART_TIME', 2100, 1440, '138****0006', 'ACTIVE', '2025-10-10'),
('EMP007', 'SZ-NS-01', '周杰', 'FULL_TIME', 4000, 2400, '138****0007', 'ACTIVE', '2022-11-01'),
('EMP008', 'SZ-NS-01', '孙丽', 'PART_TIME', 2100, 1440, '138****0008', 'ACTIVE', '2026-02-18'),
('EMP009', 'SZ-NS-01', '吴强', 'FULL_TIME', 3000, 2400, '138****0009', 'ACTIVE', '2024-01-08'),
('EMP010', 'SZ-NS-01', '郑爽', 'PART_TIME', 2000, 1440, '138****0010', 'ACTIVE', '2026-05-06'),
('EMP011', 'SZ-FT-02', '冯雪', 'FULL_TIME', 3200, 2400, '138****0011', 'ACTIVE', '2023-07-17'),
('EMP012', 'SZ-FT-02', '何静', 'PART_TIME', 2100, 1440, '138****0012', 'ACTIVE', '2025-12-01');

-- ---------------------------------------------------------------------------
-- 4. 员工技能与证书（“持证资深咖啡师” = BARISTA 3 级 + 证书有效）
-- ---------------------------------------------------------------------------
INSERT INTO employee_skill (employee_id, skill_code, level, certified,
                            certified_on, cert_expires_on) VALUES
('EMP001', 'BARISTA',  3, 1, '2024-01-15', '2027-01-14'),
('EMP001', 'LATTE_ART', 2, 0, NULL, NULL),
('EMP002', 'BARISTA',  2, 1, '2025-03-01', '2028-02-28'),
('EMP003', 'BARISTA',  2, 0, NULL, NULL),
('EMP004', 'BARISTA',  1, 0, NULL, NULL),
('EMP005', 'BARISTA',  2, 0, NULL, NULL),
('EMP006', 'CASHIER',  2, 0, NULL, NULL),
('EMP007', 'SHIFT_LEAD', 2, 0, NULL, NULL),
('EMP007', 'CASHIER',  3, 0, NULL, NULL),
('EMP007', 'TRAINER',  2, 0, NULL, NULL),
('EMP008', 'BARISTA',  2, 0, NULL, NULL),
('EMP009', 'BARISTA',  3, 1, '2023-06-01', '2026-12-31'),
('EMP009', 'LATTE_ART', 2, 0, NULL, NULL),
('EMP010', 'CASHIER',  1, 0, NULL, NULL),
('EMP011', 'BARISTA',  3, 1, '2022-09-01', '2026-12-31'),
('EMP011', 'TRAINER',  2, 0, NULL, NULL),
('EMP012', 'BARISTA',  2, 0, NULL, NULL);

-- ---------------------------------------------------------------------------
-- 5. 兼职员工可用时间（全职无记录 = 按合同默认可排班）
--    周六 07:00-12:00 对 EMP008 可用，是本次候选之一
-- ---------------------------------------------------------------------------
INSERT INTO availability (employee_id, weekday, specific_date, start_time, end_time,
                          availability_type, reason) VALUES
('EMP004', 2, NULL, '06:30', '12:00', 'AVAILABLE', '周二早班可到岗'),
('EMP004', 4, NULL, '06:30', '12:00', 'AVAILABLE', '周四早班可到岗'),
('EMP004', 6, NULL, '06:30', '12:00', 'AVAILABLE', '周六早班可到岗'),
('EMP004', 1, NULL, '06:30', '12:00', 'AVAILABLE', '周一早班可到岗'),
('EMP004', 3, NULL, '06:30', '12:00', 'AVAILABLE', '周三早班可到岗'),
('EMP004', 5, NULL, '06:30', '12:00', 'AVAILABLE', '周五早班可到岗'),
('EMP005', 1, NULL, '06:30', '12:00', 'AVAILABLE', '周一早班可到岗'),
('EMP005', 3, NULL, '06:30', '12:00', 'AVAILABLE', '周三早班可到岗'),
('EMP005', 5, NULL, '06:30', '12:00', 'AVAILABLE', '周五早班可到岗'),
('EMP005', 6, NULL, '06:30', '12:00', 'AVAILABLE', '周六早班可到岗'),
('EMP005', 4, NULL, '06:30', '12:00', 'AVAILABLE', '周四早班可到岗'),
('EMP006', 1, NULL, '15:30', '20:30', 'AVAILABLE', '周一晚班可到岗'),
('EMP006', 2, NULL, '15:30', '20:30', 'AVAILABLE', '周二晚班可到岗'),
('EMP006', 3, NULL, '15:30', '20:30', 'AVAILABLE', '周三晚班可到岗'),
('EMP006', 4, NULL, '15:30', '20:30', 'AVAILABLE', '周四晚班可到岗'),
('EMP008', 2, NULL, '10:30', '15:30', 'AVAILABLE', '周二午班可到岗'),
('EMP008', 4, NULL, '10:30', '15:30', 'AVAILABLE', '周四午班可到岗'),
('EMP008', 2, NULL, '06:30', '11:30', 'AVAILABLE', '周二早班可到岗'),
('EMP008', 4, NULL, '06:30', '11:30', 'AVAILABLE', '周四早班可到岗'),
('EMP008', 6, NULL, '07:00', '12:00', 'AVAILABLE', '周六早班可到岗'),
('EMP008', 7, NULL, '06:30', '12:00', 'UNAVAILABLE', '周日有课'),
('EMP010', 6, NULL, '10:30', '21:00', 'AVAILABLE', '周六全天可到岗'),
('EMP010', 7, NULL, '10:30', '20:00', 'AVAILABLE', '周日可到岗'),
('EMP010', 1, NULL, '20:00', '22:00', 'AVAILABLE', '周一闭店班可到岗'),
('EMP010', 2, NULL, '20:00', '22:00', 'AVAILABLE', '周二闭店班可到岗'),
('EMP010', 3, NULL, '20:00', '22:00', 'AVAILABLE', '周三闭店班可到岗'),
('EMP010', 4, NULL, '20:00', '22:00', 'AVAILABLE', '周四闭店班可到岗'),
('EMP010', 5, NULL, '20:00', '22:00', 'AVAILABLE', '周五闭店班可到岗');

-- ---------------------------------------------------------------------------
-- 6. 工时/加班策略（示例参数，可按门店制度调整）
-- ---------------------------------------------------------------------------
INSERT INTO workload_policy (employment_type, weekly_regular_minutes,
                             weekly_cap_minutes, daily_cap_minutes,
                             overtime_multiplier, min_rest_minutes,
                             max_consecutive_days) VALUES
('FULL_TIME', 2400, 2880, 600, 1.5, 660, 6),   -- 40h 标准 + 8h 加班上限
('PART_TIME', 1440, 1440, 480, 1.5, 660, 6);   -- 24h/周硬上限（非全日制）

-- ---------------------------------------------------------------------------
-- 7. 合规规则库（硬约束/软约束/审批边界）
-- ---------------------------------------------------------------------------
INSERT INTO compliance_rule (rule_code, rule_name, category, severity, statement,
                             params_json, citation, evaluation_point) VALUES
('R-LABOR-WEEKLY-CAP', '周工时上限', 'LABOR', 'HARD',
 '员工当周累计工时不得超过上限：全职含加班不超过48小时，兼职不超过24小时。',
 '{"source":"workload_policy.weekly_cap_minutes"}',
 '《劳动法》第36/41条；《劳动合同法》第68条（非全日制）', 'CANDIDATE_SCREEN'),
('R-LABOR-REST', '班间休息', 'LABOR', 'HARD',
 '相邻两个工作日之间至少休息11小时，禁止“闭店—次日开店”连排。',
 '{"min_rest_minutes":660}',
 '门店《排班合规与成本规则》§2.3（示例）', 'CANDIDATE_SCREEN'),
('R-LABOR-CONSECUTIVE', '连续出勤上限', 'LABOR', 'HARD',
 '单名员工连续出勤不得超过6天，第7天必须休息。',
 '{"max_consecutive_days":6}',
 '门店《排班合规与成本规则》§2.4（示例）', 'CANDIDATE_SCREEN'),
('R-STAFF-PEAK-SENIOR', '高峰持证资深咖啡师', 'STAFFING', 'HARD',
 '高峰班次至少配备1名持证且证书在有效期内的资深咖啡师（BARISTA 3级）。',
 '{"skill":"BARISTA","min_level":3,"certified":true,"min_count":1}',
 '门店运营标准 §4.1', 'GAP_ANALYSIS'),
('R-STAFF-PEAK-PARTTIME', '高峰兼职配置', 'STAFFING', 'HARD',
 '高峰班次至少配备2名兼职员工，保障出品与收银弹性。',
 '{"employment_type":"PART_TIME","min_count":2}',
 '门店运营标准 §4.2', 'GAP_ANALYSIS'),
('R-STAFF-PEAK-BARISTA', '高峰咖啡师人数', 'STAFFING', 'HARD',
 '高峰班次咖啡师（BARISTA 1级及以上）不少于4名。',
 '{"skill":"BARISTA","min_level":1,"min_count":4}',
 '门店运营标准 §4.3', 'GAP_ANALYSIS'),
('R-COST-OT', '加班计薪', 'COST', 'INFO',
 '周累计工时超过标准工时部分，按1.5倍时薪计薪并计入变更成本。',
 '{"multiplier":1.5}',
 '门店《排班合规与成本规则》§5.1（示例）', 'COST_CALC'),
('R-COST-BUDGET', '周人力预算', 'COST', 'SOFT',
 '排班周人力成本建议不超过门店周预算，超出时在变更单中提示店长。',
 '{"source":"store.weekly_labor_budget_cents"}',
 '门店《排班合规与成本规则》§5.2（示例）', 'COST_CALC'),
('R-PROCESS-FALLBACK', '候补顺延', 'PROCESS', 'HARD',
 '候补按综合评分顺位依次联系；被拒绝后自动顺延下一位，不得跳位插队。',
 '{"order":"total_score desc","on_decline":"next_candidate","max_rounds":3}',
 '门店《突发排班处理 SOP》§3.1（示例）', 'NEGOTIATION'),
('R-PROCESS-SPLIT', '拆班接力', 'PROCESS', 'SOFT',
 '允许拆班接力补位，但单段不少于60分钟，且必须保留交接时间。',
 '{"min_segment_minutes":60}',
 '门店《突发排班处理 SOP》§3.2（示例）', 'NEGOTIATION'),
('R-PROCESS-APPROVAL', '兜底审批', 'PROCESS', 'HARD',
 '合规人力无法满足最低配置时，禁止违规排班，必须生成应急预案并转店长审批。',
 '{"trigger":"no_compliant_solution"}',
 '门店《突发排班处理 SOP》§4.0（示例）', 'ESCALATION'),
('R-LEAVE-PRIORITY', '请假优先', 'PROCESS', 'HARD',
 '已批准请假的员工不参与排班与候补；其原班次视为缺口。',
 '{"scope":"APPROVED"}',
 '门店《排班合规与成本规则》§2.1（示例）', 'GAP_ANALYSIS'),
('R-STAFF-QUALIFICATION', '岗位资格匹配', 'STAFFING', 'HARD',
 '候选必须满足岗位技能等级、证书有效期与雇佣类型要求。',
 '{"source":"shift_requirement","fields":["skill_code","min_skill_level","require_certified","employment_type"]}',
 '门店运营标准 §4.4', 'CANDIDATE_SCREEN'),
('R-ASSIGN-CONFLICT', '排班冲突拦截', 'PROCESS', 'HARD',
 '同一员工在同一时段不得重复排班；已在目标班次或存在时间交集的员工不可作为候选。',
 '{"overlap":"[start_at,end_at)"}',
 '门店《排班合规与成本规则》§2.2（示例）', 'CANDIDATE_SCREEN'),
('R-AVAILABILITY', '可用时间约束', 'LABOR', 'HARD',
 '候选可用时间必须覆盖班次窗口；兼职以声明时段为准，全职无声明视为按合同可排。',
 '{"source":"availability"}',
 '门店《排班合规与成本规则》§2.5（示例）', 'CANDIDATE_SCREEN');

-- ---------------------------------------------------------------------------
-- 8. 系统配置（评分权重等；变更走 audit_log）
-- ---------------------------------------------------------------------------
INSERT INTO config_item (config_key, config_value, value_type, description) VALUES
('ranking_weights', '{"skill_match":25,"availability":20,"hours_headroom":15,"cost_efficiency":20,"reliability":10,"fairness":10}', 'JSON', '候补综合评分权重（合计100）'),
('ranking_tiebreak', '["cost_efficiency","employee_id"]', 'JSON', '同分排序规则'),
('negotiation_timeout_minutes', '10', 'INT', '单个候补等待回复时长'),
('fallback_max_rounds', '3', 'INT', '顺延联系的最大候补轮数'),
('split_min_segment_minutes', '60', 'INT', '拆班单段最小时长'),
('demo_week_start', '2026-11-23', 'STRING', '演示排班周起始日');

-- ---------------------------------------------------------------------------
-- 9. 班次模板
-- ---------------------------------------------------------------------------
INSERT INTO shift_template (store_id, template_code, template_name, start_time,
                            end_time, break_minutes, traffic_level, weekday_scope) VALUES
('SZ-NS-01', 'MORNING', '早高峰', '07:00', '11:00', 0, 'PEAK',   'ALL'),
('SZ-NS-01', 'MIDDAY',  '午间',   '11:00', '15:00', 0, 'NORMAL', 'ALL'),
('SZ-NS-01', 'EVENING', '晚高峰', '16:00', '20:00', 0, 'PEAK',   'ALL'),
('SZ-NS-01', 'CLOSE',   '闭店',   '20:00', '22:00', 0, 'NORMAL', 'ALL'),
('SZ-FT-02', 'MORNING', '早高峰', '07:00', '11:00', 0, 'PEAK',   'ALL'),
('SZ-FT-02', 'MIDDAY',  '午间',   '11:00', '15:00', 0, 'NORMAL', 'ALL'),
('SZ-FT-02', 'EVENING', '晚高峰', '16:00', '20:00', 0, 'PEAK',   'ALL'),
('SZ-FT-02', 'CLOSE',   '闭店',   '20:00', '22:00', 0, 'NORMAL', 'ALL');

-- ---------------------------------------------------------------------------
-- 10. 排班周（两家门店同一周）
-- ---------------------------------------------------------------------------
INSERT INTO schedule_period (store_id, week_start, week_end, status, published_at,
                             published_by, version) VALUES
('SZ-NS-01', '2026-11-23', '2026-11-29', 'PUBLISHED',
 '2026-11-20T10:00:00Z', 'MGR-NS-01', 1),
('SZ-FT-02', '2026-11-23', '2026-11-29', 'PUBLISHED',
 '2026-11-20T10:00:00Z', 'MGR-FT-02', 1);

-- ---------------------------------------------------------------------------
-- 11. 生成周一到周六的班次（门店本地时间 → UTC；Asia/Shanghai 无夏令时，-8h）
-- ---------------------------------------------------------------------------
WITH RECURSIVE days(n) AS (
    SELECT 0
    UNION ALL
    SELECT n + 1 FROM days WHERE n < 5
)
INSERT INTO shift (store_id, period_id, template_code, business_date,
                   start_at, end_at, break_minutes, traffic_level, status)
SELECT
    t.store_id,
    sp.period_id,
    t.template_code,
    date('2026-11-23', '+' || d.n || ' days'),
    strftime('%Y-%m-%dT%H:%M:%SZ',
             date('2026-11-23', '+' || d.n || ' days') || ' ' || t.start_time,
             '-8 hours'),
    strftime('%Y-%m-%dT%H:%M:%SZ',
             date('2026-11-23', '+' || d.n || ' days') || ' ' || t.end_time,
             '-8 hours'),
    t.break_minutes,
    t.traffic_level,
    'PUBLISHED'
FROM days d
CROSS JOIN shift_template t
JOIN schedule_period sp
  ON sp.store_id = t.store_id AND sp.week_start = '2026-11-23'
ORDER BY t.store_id, d.n, t.template_code;

-- ---------------------------------------------------------------------------
-- 12. 全周岗位需求（早高峰 / 午间 / 晚高峰 / 闭店，按工作日与周六差异化）
--     设计要点：岗位需求挂在具体班次上，而不是只配置周六；否则“无需求”会被误判为“无缺口”
--     早高峰：1 名持证资深、1 名兼职（周六 2 名）、4 名咖啡师
--     午间：工作日 2 名咖啡师 + 1 名收银；周六 1 名收银
--     晚高峰：1 名收银；周六额外 1 名咖啡师
--     闭店：工作日 1 名收银；周六 1 名咖啡师
-- ---------------------------------------------------------------------------
WITH req(template_code, seq, role_label, skill_code, min_level, require_certified,
         employment_type, min_count, day_scope) AS (
    VALUES
    ('MORNING', 1, '持证资深咖啡师', 'BARISTA', 3, 1, NULL,         1, 'ALL'),
    ('MORNING', 2, '兼职伙伴',       NULL,      NULL, 0, 'PART_TIME', 1, 'WEEKDAY'),
    ('MORNING', 2, '兼职伙伴',       NULL,      NULL, 0, 'PART_TIME', 2, 'SATURDAY'),
    ('MORNING', 3, '咖啡师',         'BARISTA', 1, 0, NULL,         4, 'ALL'),
    ('MIDDAY',  1, '咖啡师',         'BARISTA', 1, 0, NULL,         2, 'WEEKDAY'),
    ('MIDDAY',  2, '收银点单',       'CASHIER', 1, 0, NULL,         1, 'ALL'),
    ('EVENING', 1, '收银点单',       'CASHIER', 1, 0, NULL,         1, 'ALL'),
    ('EVENING', 2, '咖啡师',         'BARISTA', 1, 0, NULL,         1, 'SATURDAY'),
    ('CLOSE',   1, '收银点单',       'CASHIER', 1, 0, NULL,         1, 'WEEKDAY'),
    ('CLOSE',   1, '咖啡师',         'BARISTA', 1, 0, NULL,         1, 'SATURDAY')
)
INSERT INTO shift_requirement (shift_id, seq, role_label, skill_code,
                               min_skill_level, require_certified,
                               employment_type, min_count, priority)
SELECT s.shift_id, r.seq, r.role_label, r.skill_code, r.min_level,
       r.require_certified, r.employment_type, r.min_count, 'MUST'
FROM shift s
CROSS JOIN req r
WHERE s.store_id = 'SZ-NS-01'
  AND s.template_code = r.template_code
  AND (
       r.day_scope = 'ALL'
       OR (r.day_scope = 'WEEKDAY'  AND s.business_date <> '2026-11-28')
       OR (r.day_scope = 'SATURDAY' AND s.business_date =  '2026-11-28')
  );

-- 13. 基础排班（周一~周五轮转早晚班，周六为事件当日）
--     周工时: EMP001 44h, EMP002 24h, EMP003 46h, EMP009 40h, EMP007 40h,
--             EMP004 20h, EMP005 20h, EMP006 16h, EMP008 8h, EMP010 18h
--     设计意图：全职咖啡师不再每天固定早班，而是在早/午/晚班之间轮转；
--               早班由 2 名全职 + 2 名兼职搭班，下午/晚班由另一批伙伴接续。
-- ---------------------------------------------------------------------------
WITH plan(business_date, template_code, employee_id) AS (
    VALUES
    -- 周一：EMP001 早+午，EMP003 早+午，EMP009 午+晚
    ('2026-11-23','MORNING','EMP001'),('2026-11-23','MORNING','EMP003'),
    ('2026-11-23','MORNING','EMP004'),('2026-11-23','MORNING','EMP005'),
    ('2026-11-23','MIDDAY','EMP001'),('2026-11-23','MIDDAY','EMP003'),
    ('2026-11-23','MIDDAY','EMP007'),('2026-11-23','MIDDAY','EMP009'),
    ('2026-11-23','EVENING','EMP006'),('2026-11-23','EVENING','EMP007'),
    ('2026-11-23','EVENING','EMP009'),('2026-11-23','EVENING','EMP002'),
    ('2026-11-23','CLOSE','EMP010'),
    -- 周二：EMP009 早+午，EMP001/EMP003 午+晚，EMP002/EMP008 早班
    ('2026-11-24','MORNING','EMP009'),('2026-11-24','MORNING','EMP002'),
    ('2026-11-24','MORNING','EMP004'),('2026-11-24','MORNING','EMP008'),
    ('2026-11-24','MIDDAY','EMP009'),('2026-11-24','MIDDAY','EMP001'),
    ('2026-11-24','MIDDAY','EMP003'),('2026-11-24','MIDDAY','EMP007'),
    ('2026-11-24','EVENING','EMP001'),('2026-11-24','EVENING','EMP003'),
    ('2026-11-24','EVENING','EMP006'),('2026-11-24','EVENING','EMP007'),
    ('2026-11-24','CLOSE','EMP010'),
    -- 周三：EMP001/EMP009 早+午，EMP003/EMP009 晚班，EMP002 午班
    ('2026-11-25','MORNING','EMP001'),('2026-11-25','MORNING','EMP009'),
    ('2026-11-25','MORNING','EMP004'),('2026-11-25','MORNING','EMP005'),
    ('2026-11-25','MIDDAY','EMP001'),('2026-11-25','MIDDAY','EMP009'),
    ('2026-11-25','MIDDAY','EMP002'),('2026-11-25','MIDDAY','EMP003'),
    ('2026-11-25','MIDDAY','EMP007'),
    ('2026-11-25','EVENING','EMP003'),
    ('2026-11-25','EVENING','EMP006'),('2026-11-25','EVENING','EMP007'),
    ('2026-11-25','CLOSE','EMP010'),
    -- 周四：EMP009/EMP003 早+午，EMP001 午+晚，EMP002 晚班，EMP005/EMP008 早班
    ('2026-11-26','MORNING','EMP009'),('2026-11-26','MORNING','EMP003'),
    ('2026-11-26','MORNING','EMP005'),('2026-11-26','MORNING','EMP008'),
    ('2026-11-26','MIDDAY','EMP009'),('2026-11-26','MIDDAY','EMP003'),
    ('2026-11-26','MIDDAY','EMP001'),('2026-11-26','MIDDAY','EMP007'),
    ('2026-11-26','EVENING','EMP001'),('2026-11-26','EVENING','EMP002'),
    ('2026-11-26','EVENING','EMP006'),('2026-11-26','EVENING','EMP007'),
    ('2026-11-26','CLOSE','EMP010'),
    -- 周五：EMP001/EMP002 早班，EMP001/EMP009/EMP003 午班，EMP003/EMP009 晚班
    ('2026-11-27','MORNING','EMP001'),('2026-11-27','MORNING','EMP002'),
    ('2026-11-27','MORNING','EMP004'),('2026-11-27','MORNING','EMP005'),
    ('2026-11-27','MIDDAY','EMP001'),('2026-11-27','MIDDAY','EMP009'),
    ('2026-11-27','MIDDAY','EMP003'),('2026-11-27','MIDDAY','EMP007'),
    ('2026-11-27','EVENING','EMP003'),('2026-11-27','EVENING','EMP009'),
    ('2026-11-27','EVENING','EMP007'),
    ('2026-11-27','CLOSE','EMP010'),
    -- 周六（EMP002 的早班即将因请假被替换）
    ('2026-11-28','MORNING','EMP001'),('2026-11-28','MORNING','EMP002'),
    ('2026-11-28','MORNING','EMP004'),('2026-11-28','MORNING','EMP005'),
    ('2026-11-28','MIDDAY','EMP010'),
    ('2026-11-28','EVENING','EMP003'),('2026-11-28','EVENING','EMP010'),
    ('2026-11-28','CLOSE','EMP003')
)
INSERT INTO assignment (shift_id, employee_id, planned_start_at, planned_end_at,
                        break_minutes, planned_minutes, hourly_rate_cents_snapshot,
                        employment_type_snapshot, status, source)
SELECT
    s.shift_id,
    p.employee_id,
    s.start_at,
    s.end_at,
    s.break_minutes,
    CASE s.template_code WHEN 'CLOSE' THEN 120 ELSE 240 END,
    e.hourly_rate_cents,
    e.employment_type,
    'CONFIRMED',
    'BASE'
FROM plan p
JOIN shift s
  ON s.store_id = 'SZ-NS-01'
 AND s.business_date = p.business_date
 AND s.template_code = p.template_code
JOIN employee e ON e.employee_id = p.employee_id;
