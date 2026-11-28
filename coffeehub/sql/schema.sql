-- =============================================================================
-- 连锁咖啡店「突发请假与动态排班」智能体 —— SQLite 数据库 Schema
-- 版本: 1.0    方言: SQLite >= 3.35 (窗口/CTE/JSON1)
-- 配套: 《系统数据架构与数据库设计》文档；seed_demo.sql；validate_schema.py
--
-- 全局约定
--   1) 时间戳: UTC ISO-8601 文本 YYYY-MM-DDTHH:MM:SSZ；
--      排班参照日 business_date 为门店本地日期 YYYY-MM-DD；
--      班次起止 start_at/end_at 为 UTC 瞬间，便于跨店/跨时区做区间比较。
--   2) 金额: 整数分（cents）；时长: 整数分钟（minutes）。
--   3) 主键: 稳定的主数据用业务编码 TEXT；事务性数据用 INTEGER 自增。
--   4) 枚举: 使用 TEXT + CHECK 约束，取值见文档附录 C。
--   5) 删除策略: 历史业务数据不物理删除，用 status 表达生命周期。
-- =============================================================================

PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;
PRAGMA user_version = 1;

-- =============================================================================
-- 一、组织与人员
-- =============================================================================

-- 门店
CREATE TABLE store (
    store_id                TEXT PRIMARY KEY,                 -- 门店编码，如 'SZ-NS-01'
    store_name              TEXT NOT NULL,
    city                    TEXT NOT NULL,
    district                TEXT,
    timezone                TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    open_time               TEXT NOT NULL DEFAULT '07:00'
                            CHECK (open_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    close_time              TEXT NOT NULL DEFAULT '22:00'
                            CHECK (close_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    weekly_labor_budget_cents INTEGER
                            CHECK (weekly_labor_budget_cents IS NULL
                                   OR weekly_labor_budget_cents >= 0),
    status                  TEXT NOT NULL DEFAULT 'OPEN'
                            CHECK (status IN ('OPEN', 'TEMP_CLOSED', 'CLOSED')),
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (open_time < close_time)
);

-- 员工档案（含全职/兼职、时薪、合同周工时）
CREATE TABLE employee (
    employee_id             TEXT PRIMARY KEY,                 -- 如 'EMP001'
    home_store_id           TEXT NOT NULL REFERENCES store (store_id),
    name                    TEXT NOT NULL,
    employment_type         TEXT NOT NULL
                            CHECK (employment_type IN ('FULL_TIME', 'PART_TIME')),
    hourly_rate_cents       INTEGER NOT NULL
                            CHECK (hourly_rate_cents BETWEEN 0 AND 100000),
    weekly_contract_minutes INTEGER NOT NULL
                            CHECK (weekly_contract_minutes BETWEEN 0 AND 10080),
    phone_masked            TEXT,                             -- 脱敏手机号，演示用
    status                  TEXT NOT NULL DEFAULT 'ACTIVE'
                            CHECK (status IN ('ACTIVE', 'ON_LEAVE', 'RESIGNED')),
    hired_on                TEXT,
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX idx_employee_store ON employee (home_store_id, status);

-- 技能字典（技能是能力维度，等级 1-5，高级认证通过 employee_skill.certified 表达）
CREATE TABLE skill (
    skill_code              TEXT PRIMARY KEY,                 -- 'BARISTA'、'CASHIER'...
    skill_name              TEXT NOT NULL,
    max_level               INTEGER NOT NULL DEFAULT 3
                            CHECK (max_level BETWEEN 1 AND 5),
    is_certifiable          INTEGER NOT NULL DEFAULT 0
                            CHECK (is_certifiable IN (0, 1)),
    description             TEXT
);

-- 不要
-- 员工技能与证书（“持证资深咖啡师”= BARISTA level>=3 且 certified=1 且证书未过期）
CREATE TABLE employee_skill (
    employee_id             TEXT NOT NULL
                            REFERENCES employee (employee_id) ON DELETE CASCADE,
    skill_code              TEXT NOT NULL REFERENCES skill (skill_code),
    level                   INTEGER NOT NULL CHECK (level BETWEEN 1 AND 5),
    certified               INTEGER NOT NULL DEFAULT 0
                            CHECK (certified IN (0, 1)),
    certified_on            TEXT,
    cert_expires_on         TEXT,
    PRIMARY KEY (employee_id, skill_code),
    CHECK (certified = 0 OR certified_on IS NOT NULL)
);

CREATE INDEX idx_employee_skill_skill ON employee_skill (skill_code, level, certified);

-- 员工可用时间（周模板 + 指定日期例外；FULL_TIME 无记录 = 默认可排班）
CREATE TABLE availability (
    availability_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id             TEXT NOT NULL
                            REFERENCES employee (employee_id) ON DELETE CASCADE,
    weekday                 INTEGER CHECK (weekday BETWEEN 1 AND 7), -- ISO: 1=周一
    specific_date           TEXT CHECK (specific_date IS NULL
                            OR specific_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    start_time              TEXT NOT NULL
                            CHECK (start_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    end_time                TEXT NOT NULL
                            CHECK (end_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    availability_type       TEXT NOT NULL DEFAULT 'AVAILABLE'
                            CHECK (availability_type IN ('AVAILABLE', 'PREFERRED', 'UNAVAILABLE')),
    reason                  TEXT,
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (weekday IS NOT NULL OR specific_date IS NOT NULL),
    CHECK (start_time < end_time)
);

CREATE INDEX idx_availability_emp ON availability (employee_id, weekday);

-- =============================================================================
-- 二、规则与配置（机器参数 + 可引用规则条文 + 全局配置）
-- =============================================================================

-- 工时/休息/加班参数（求解器使用的数值；与合规条文解耦）
CREATE TABLE workload_policy (
    employment_type         TEXT PRIMARY KEY
                            CHECK (employment_type IN ('FULL_TIME', 'PART_TIME')),
    weekly_regular_minutes  INTEGER NOT NULL CHECK (weekly_regular_minutes >= 0),
    weekly_cap_minutes      INTEGER NOT NULL CHECK (weekly_cap_minutes >= 0),
    daily_cap_minutes       INTEGER NOT NULL CHECK (daily_cap_minutes >= 0),
    overtime_multiplier     REAL NOT NULL DEFAULT 1.5
                            CHECK (overtime_multiplier >= 1.0),
    min_rest_minutes        INTEGER NOT NULL DEFAULT 660
                            CHECK (min_rest_minutes >= 0),
    max_consecutive_days    INTEGER NOT NULL DEFAULT 6
                            CHECK (max_consecutive_days BETWEEN 1 AND 7),
    CHECK (weekly_regular_minutes <= weekly_cap_minutes)
);

-- 可选
-- 合规规则库（可引用、可分级的规则条文；评估证据落 rule_evaluation）
CREATE TABLE compliance_rule (
    rule_code               TEXT PRIMARY KEY,                 -- 'R-LABOR-WEEKLY-CAP'
    rule_name               TEXT NOT NULL,
    category                TEXT NOT NULL
                            CHECK (category IN ('LABOR', 'STAFFING', 'COST', 'PROCESS')),
    severity                TEXT NOT NULL
                            CHECK (severity IN ('HARD', 'SOFT', 'INFO')),
    statement               TEXT NOT NULL,                    -- 面向店长的规则表述
    params_json             TEXT,                             -- 阈值/引用参数
    citation                TEXT,                             -- 法条或门店制度出处
    evaluation_point        TEXT,                             -- 规则在哪个环节生效
    enabled                 INTEGER NOT NULL DEFAULT 1
                            CHECK (enabled IN (0, 1)),
    effective_from          TEXT,
    effective_to            TEXT,
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- 可选
-- 系统配置（候补评分权重、协商超时等；变更走 audit_log）
CREATE TABLE config_item (
    config_key              TEXT PRIMARY KEY,
    config_value            TEXT NOT NULL,
    value_type              TEXT NOT NULL DEFAULT 'STRING'
                            CHECK (value_type IN ('STRING', 'INT', 'BOOL', 'JSON')),
    description             TEXT,
    updated_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- =============================================================================
-- 三、排班域：模板 → 周排班 → 班次 → 岗位需求 → 排班明细
-- =============================================================================

-- 班次模板（门店营业时段的标准切分，含高峰标记）
CREATE TABLE shift_template (
    store_id                TEXT NOT NULL REFERENCES store (store_id),
    template_code           TEXT NOT NULL,                    -- 'MORNING'
    template_name           TEXT NOT NULL,
    start_time              TEXT NOT NULL
                            CHECK (start_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    end_time                TEXT NOT NULL
                            CHECK (end_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    break_minutes           INTEGER NOT NULL DEFAULT 0
                            CHECK (break_minutes BETWEEN 0 AND 120),
    traffic_level           TEXT NOT NULL DEFAULT 'NORMAL'
                            CHECK (traffic_level IN ('LOW', 'NORMAL', 'PEAK')),
    weekday_scope           TEXT NOT NULL DEFAULT 'ALL'
                            CHECK (weekday_scope IN ('ALL', 'MON_FRI', 'WEEKEND')),
    is_active               INTEGER NOT NULL DEFAULT 1
                            CHECK (is_active IN (0, 1)),
    PRIMARY KEY (store_id, template_code),
    CHECK (start_time < end_time)
);

-- 排班周期（自然周，用于周工时聚合与发布版本）
CREATE TABLE schedule_period (
    period_id               INTEGER PRIMARY KEY AUTOINCREMENT,
    store_id                TEXT NOT NULL REFERENCES store (store_id),
    week_start              TEXT NOT NULL,                    -- 周一（本地日期）
    week_end                TEXT NOT NULL,                    -- 周日（本地日期）
    status                  TEXT NOT NULL DEFAULT 'DRAFT'
                            CHECK (status IN ('DRAFT', 'PUBLISHED', 'LOCKED')),
    published_at            TEXT,
    published_by            TEXT,
    version                 INTEGER NOT NULL DEFAULT 0,
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (store_id, week_start),
    CHECK (week_start < week_end)
);

-- 具体班次（某门店某天某模板，时间为 UTC 瞬间）
CREATE TABLE shift (
    shift_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    store_id                TEXT NOT NULL REFERENCES store (store_id),
    period_id               INTEGER NOT NULL
                            REFERENCES schedule_period (period_id),
    template_code           TEXT NOT NULL,
    business_date           TEXT NOT NULL
                            CHECK (business_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    start_at                TEXT NOT NULL,
    end_at                  TEXT NOT NULL,
    break_minutes           INTEGER NOT NULL DEFAULT 0
                            CHECK (break_minutes BETWEEN 0 AND 120),
    traffic_level           TEXT NOT NULL
                            CHECK (traffic_level IN ('LOW', 'NORMAL', 'PEAK')),
    status                  TEXT NOT NULL DEFAULT 'PLANNED'
                            CHECK (status IN ('PLANNED', 'PUBLISHED', 'IN_PROGRESS', 'CLOSED', 'CANCELLED')),
    note                    TEXT,
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    FOREIGN KEY (store_id, template_code)
        REFERENCES shift_template (store_id, template_code),
    UNIQUE (store_id, business_date, template_code),
    CHECK (start_at < end_at)
);

CREATE INDEX idx_shift_store_date ON shift (store_id, business_date);
CREATE INDEX idx_shift_period ON shift (period_id);

-- 班次岗位需求（“高峰至少 1 名持证资深咖啡师 + 2 名兼职”等）
CREATE TABLE shift_requirement (
    requirement_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_id                INTEGER NOT NULL
                            REFERENCES shift (shift_id) ON DELETE CASCADE,
    seq                     INTEGER NOT NULL,
    role_label              TEXT NOT NULL,                    -- 人类可读岗位名
    skill_code              TEXT REFERENCES skill (skill_code),
    min_skill_level         INTEGER CHECK (min_skill_level BETWEEN 1 AND 5),
    require_certified       INTEGER NOT NULL DEFAULT 0
                            CHECK (require_certified IN (0, 1)),
    employment_type         TEXT
                            CHECK (employment_type IN ('FULL_TIME', 'PART_TIME')),
    min_count               INTEGER NOT NULL CHECK (min_count >= 1),
    priority                TEXT NOT NULL DEFAULT 'MUST'
                            CHECK (priority IN ('MUST', 'SHOULD')),
    window_start_at         TEXT,                             -- 仅约束班次内子窗口
    window_end_at           TEXT,
    UNIQUE (shift_id, seq),
    UNIQUE (requirement_id, shift_id),
    CHECK ((window_start_at IS NULL) = (window_end_at IS NULL)),
    CHECK (window_start_at IS NULL OR window_start_at < window_end_at)
);

CREATE INDEX idx_shift_requirement_shift ON shift_requirement (shift_id);

-- 排班明细（一行 = 一名员工在某班次/某时间段的出勤承诺）
CREATE TABLE assignment (
    assignment_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_id                INTEGER NOT NULL REFERENCES shift (shift_id),
    employee_id             TEXT NOT NULL REFERENCES employee (employee_id),
    planned_start_at        TEXT NOT NULL,
    planned_end_at          TEXT NOT NULL,
    break_minutes           INTEGER NOT NULL DEFAULT 0
                            CHECK (break_minutes BETWEEN 0 AND 120),
    planned_minutes         INTEGER NOT NULL CHECK (planned_minutes > 0),
    hourly_rate_cents_snapshot INTEGER NOT NULL
                            CHECK (hourly_rate_cents_snapshot >= 0),
    employment_type_snapshot TEXT NOT NULL
                            CHECK (employment_type_snapshot IN ('FULL_TIME', 'PART_TIME')),
    status                  TEXT NOT NULL DEFAULT 'PLANNED'
                            CHECK (status IN ('PLANNED', 'CONFIRMED', 'REPLACED', 'CANCELLED', 'NO_SHOW')),
    source                  TEXT NOT NULL DEFAULT 'BASE'
                            CHECK (source IN ('BASE', 'REPLACEMENT', 'SPLIT', 'BORROW')),
    change_id               INTEGER REFERENCES schedule_change (change_id),
    version                 INTEGER NOT NULL DEFAULT 0,
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (planned_start_at < planned_end_at)
);

-- 同一班次同一员工只能有一条“有效”排班；REPLACED/CANCELLED 等历史行不占用唯一性，
-- 以支持请假撤回、员工反悔后重新排班、现场切换演示等场景。
CREATE UNIQUE INDEX ux_assignment_active
    ON assignment (shift_id, employee_id)
    WHERE status IN ('PLANNED', 'CONFIRMED');

CREATE INDEX idx_assignment_employee ON assignment (employee_id, status);
CREATE INDEX idx_assignment_shift ON assignment (shift_id, status);
CREATE INDEX idx_assignment_change ON assignment (change_id);

-- =============================================================================
-- 四、事件与协调域：事件 → 请假 → 缺口 → 候补 → 协商
-- =============================================================================

-- 原始变动事件（自然语言入口；幂等键防重复消费）
CREATE TABLE change_event (
    event_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type              TEXT NOT NULL
                            CHECK (event_type IN ('LEAVE_REQUEST', 'NO_SHOW', 'SHIFT_SWAP', 'DEMAND_CHANGE', 'MANUAL')),
    store_id                TEXT REFERENCES store (store_id),
    employee_id             TEXT REFERENCES employee (employee_id),
    channel                 TEXT NOT NULL DEFAULT 'IM'
                            CHECK (channel IN ('IM', 'CLI', 'WEB', 'SYSTEM')),
    raw_text                TEXT,                             -- 员工原话 / 系统原文
    payload_json            TEXT,                             -- 解析后的结构化事件
    status                  TEXT NOT NULL DEFAULT 'RECEIVED'
                            CHECK (status IN ('RECEIVED', 'PARSED', 'PROCESSING',
                                              'COMPLETED', 'FAILED', 'REJECTED',
                                              'NEED_CLARIFICATION')),
    parse_confidence        REAL CHECK (parse_confidence IS NULL
                                        OR (parse_confidence >= 0 AND parse_confidence <= 1)),
    parse_error             TEXT,
    idempotency_key         TEXT NOT NULL UNIQUE,
    occurred_at             TEXT NOT NULL,
    received_at             TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    processed_at            TEXT,
    correlation_id          TEXT NOT NULL,
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX idx_event_status ON change_event (status, occurred_at);
CREATE INDEX idx_event_store_time ON change_event (store_id, occurred_at);

-- 请假申请（时间区间；与班次通过时间重叠关联，可覆盖部分班次）
CREATE TABLE leave_request (
    leave_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id                INTEGER UNIQUE REFERENCES change_event (event_id),
    employee_id             TEXT NOT NULL REFERENCES employee (employee_id),
    store_id                TEXT NOT NULL REFERENCES store (store_id),
    leave_type              TEXT NOT NULL DEFAULT 'PERSONAL'
                            CHECK (leave_type IN ('SICK', 'PERSONAL', 'EMERGENCY', 'ANNUAL', 'OTHER')),
    start_at                TEXT NOT NULL,
    end_at                  TEXT NOT NULL,
    reason_text             TEXT,
    status                  TEXT NOT NULL DEFAULT 'SUBMITTED'
                            CHECK (status IN ('SUBMITTED', 'APPROVED', 'REJECTED', 'CANCELLED')),
    approved_by             TEXT,
    approved_at             TEXT,
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (start_at < end_at)
);

CREATE INDEX idx_leave_employee_time ON leave_request (employee_id, status, start_at);
CREATE INDEX idx_leave_store_status ON leave_request (store_id, status);

-- 补位案件（一次请假/缺勤事件对应一个协调案件，可含多个缺口）
CREATE TABLE replacement_case (
    case_id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id                INTEGER NOT NULL UNIQUE REFERENCES change_event (event_id),
    leave_id                INTEGER REFERENCES leave_request (leave_id),
    store_id                TEXT NOT NULL REFERENCES store (store_id),
    business_date           TEXT NOT NULL,
    status                  TEXT NOT NULL DEFAULT 'OPEN'
                            CHECK (status IN ('OPEN', 'ANALYZING', 'NEGOTIATING',
                                              'PARTIALLY_FILLED', 'RESOLVED',
                                              'ESCALATED', 'CLOSED')),
    strategy                TEXT
                            CHECK (strategy IS NULL OR strategy IN
                                   ('SEQUENTIAL_FALLBACK', 'SPLIT_RELAY', 'BORROW',
                                    'MENU_DEGRADE', 'MIXED')),
    ranking_profile_json    TEXT,                             -- 本次排序使用的权重快照
    summary                 TEXT,
    opened_at               TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    closed_at               TEXT,
    correlation_id          TEXT NOT NULL
);

CREATE INDEX idx_case_store_date ON replacement_case (store_id, business_date, status);

-- 覆盖缺口（相对岗位需求少几个人/多少人时）
CREATE TABLE coverage_gap (
    gap_id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id                 INTEGER NOT NULL
                            REFERENCES replacement_case (case_id) ON DELETE CASCADE,
    shift_id                INTEGER NOT NULL REFERENCES shift (shift_id),
    requirement_id          INTEGER NOT NULL
                            REFERENCES shift_requirement (requirement_id),
    seq                     INTEGER NOT NULL,
    gap_count               INTEGER NOT NULL CHECK (gap_count >= 1),
    gap_minutes             INTEGER NOT NULL CHECK (gap_minutes > 0),  -- 人时（人×分钟）
    window_start_at         TEXT NOT NULL,
    window_end_at           TEXT NOT NULL,
    covered_minutes         INTEGER NOT NULL DEFAULT 0
                            CHECK (covered_minutes >= 0),
    status                  TEXT NOT NULL DEFAULT 'OPEN'
                            CHECK (status IN ('OPEN', 'SEARCHING', 'NEGOTIATING',
                                              'FILLED', 'ESCALATED')),
    resolved_change_id      INTEGER REFERENCES schedule_change (change_id),
    resolved_at             TEXT,
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (case_id, requirement_id),
    FOREIGN KEY (requirement_id, shift_id)
        REFERENCES shift_requirement (requirement_id, shift_id),
    CHECK (window_start_at < window_end_at),
    CHECK (covered_minutes <= gap_minutes)
);

CREATE INDEX idx_gap_case ON coverage_gap (case_id);
CREATE INDEX idx_gap_status ON coverage_gap (status, shift_id);

-- 候补排序结果（每缺口一行/人，保留评分依据与合规结论）
CREATE TABLE candidate_option (
    option_id               INTEGER PRIMARY KEY AUTOINCREMENT,
    gap_id                  INTEGER NOT NULL
                            REFERENCES coverage_gap (gap_id) ON DELETE CASCADE,
    employee_id             TEXT NOT NULL REFERENCES employee (employee_id),
    rank_no                 INTEGER NOT NULL CHECK (rank_no >= 1),
    total_score             REAL NOT NULL CHECK (total_score >= 0),
    score_detail_json       TEXT NOT NULL,                    -- 各维度得分与权重快照
    eligibility             TEXT NOT NULL DEFAULT 'ELIGIBLE'
                            CHECK (eligibility IN ('ELIGIBLE', 'BLOCKED', 'SKIPPED')),
    blocked_rule_code       TEXT REFERENCES compliance_rule (rule_code),
    block_reason            TEXT,
    coverage_start_at       TEXT,
    coverage_end_at         TEXT,
    coverage_minutes        INTEGER CHECK (coverage_minutes IS NULL OR coverage_minutes > 0),
    cost_estimate_cents     INTEGER CHECK (cost_estimate_cents IS NULL OR cost_estimate_cents >= 0),
    status                  TEXT NOT NULL DEFAULT 'RANKED'
                            CHECK (status IN ('RANKED', 'NOTIFIED', 'ACCEPTED', 'DECLINED',
                                              'EXPIRED', 'WITHDRAWN', 'SELECTED')),
    reason_text             TEXT,                             -- 面向店长的排序依据说明
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (gap_id, employee_id),
    UNIQUE (gap_id, rank_no),
    CHECK (eligibility <> 'BLOCKED' OR blocked_rule_code IS NOT NULL),
    CHECK (eligibility <> 'ELIGIBLE' OR blocked_rule_code IS NULL),
    CHECK (coverage_start_at IS NULL OR coverage_end_at IS NULL
                                      OR coverage_start_at < coverage_end_at)
);

CREATE INDEX idx_option_gap_rank ON candidate_option (gap_id, rank_no);
CREATE INDEX idx_option_employee ON candidate_option (employee_id, status);

-- 协商记录（每一轮一次通知/回复；支持“拒绝→顺延”的完整证据链）
CREATE TABLE negotiation (
    negotiation_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    option_id               INTEGER NOT NULL
                            REFERENCES candidate_option (option_id) ON DELETE CASCADE,
    round_no                INTEGER NOT NULL DEFAULT 1 CHECK (round_no >= 1),
    channel                 TEXT NOT NULL DEFAULT 'IM'
                            CHECK (channel IN ('IM', 'PHONE', 'IN_PERSON', 'CLI', 'SIMULATED')),
    status                  TEXT NOT NULL DEFAULT 'PENDING'
                            CHECK (status IN ('PENDING', 'SENT', 'ACCEPTED',
                                              'DECLINED', 'EXPIRED', 'CANCELLED')),
    request_text            TEXT,
    reply_text              TEXT,
    decline_reason_code     TEXT
                            CHECK (decline_reason_code IS NULL OR decline_reason_code IN
                                   ('CLASS', 'OTHER_JOB', 'HEALTH', 'DISTANCE',
                                    'FAMILY', 'HOURS', 'UNKNOWN')),
    decline_reason_text     TEXT,
    sent_at                 TEXT,
    replied_at              TEXT,
    expires_at              TEXT,
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (option_id, round_no)
);

CREATE INDEX idx_negotiation_option ON negotiation (option_id);
CREATE INDEX idx_negotiation_status ON negotiation (status, expires_at);

-- =============================================================================
-- 五、变更与兜底域：变更单 → 明细 → 审批 → 应急预案 → 跨店借调
-- =============================================================================

-- 排班变更单（调整前后聚合快照 + 依据；cost_delta = after - before）
CREATE TABLE schedule_change (
    change_id               INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id                 INTEGER REFERENCES replacement_case (case_id),
    store_id                TEXT NOT NULL REFERENCES store (store_id),
    change_type             TEXT NOT NULL
                            CHECK (change_type IN ('REPLACE_ASSIGNMENT', 'SPLIT_RELAY',
                                                   'BORROW_STAFF', 'MENU_SIMPLIFY',
                                                   'ADD_ASSIGNMENT', 'CANCEL_ASSIGNMENT')),
    status                  TEXT NOT NULL DEFAULT 'DRAFT'
                            CHECK (status IN ('DRAFT', 'PENDING_APPROVAL', 'APPROVED',
                                              'APPLIED', 'REJECTED', 'CANCELLED')),
    business_date           TEXT NOT NULL,
    title                   TEXT NOT NULL,
    reason_text             TEXT,
    basis_json              TEXT,                             -- 候选排序/规则校验/协商快照
    cost_before_cents       INTEGER NOT NULL DEFAULT 0 CHECK (cost_before_cents >= 0),
    cost_after_cents        INTEGER NOT NULL DEFAULT 0 CHECK (cost_after_cents >= 0),
    cost_delta_cents        INTEGER NOT NULL DEFAULT 0,
    minutes_before          INTEGER NOT NULL DEFAULT 0 CHECK (minutes_before >= 0),
    minutes_after           INTEGER NOT NULL DEFAULT 0 CHECK (minutes_after >= 0),
    minutes_delta           INTEGER NOT NULL DEFAULT 0,
    approval_id             INTEGER REFERENCES approval (approval_id),
    applied_at              TEXT,
    created_by              TEXT NOT NULL DEFAULT 'AGENT'
                            CHECK (created_by IN ('AGENT', 'MANAGER', 'SYSTEM')),
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (cost_after_cents = cost_before_cents + cost_delta_cents),
    CHECK (minutes_after = minutes_before + minutes_delta)
);

CREATE INDEX idx_change_store_date ON schedule_change (store_id, business_date);
CREATE INDEX idx_change_status ON schedule_change (status);

-- 变更明细（ADD/REMOVE/REPLACE/ADJUST，含前后快照与增量）
CREATE TABLE change_item (
    item_id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    change_id               INTEGER NOT NULL
                            REFERENCES schedule_change (change_id) ON DELETE CASCADE,
    action                  TEXT NOT NULL
                            CHECK (action IN ('ADD', 'REMOVE', 'REPLACE', 'ADJUST')),
    shift_id                INTEGER NOT NULL REFERENCES shift (shift_id),
    employee_id             TEXT NOT NULL REFERENCES employee (employee_id),
    assignment_id           INTEGER REFERENCES assignment (assignment_id),
    before_json             TEXT,
    after_json              TEXT,
    minutes_delta           INTEGER NOT NULL DEFAULT 0,
    cost_delta_cents        INTEGER NOT NULL DEFAULT 0,
    explanation             TEXT
);

CREATE INDEX idx_change_item_change ON change_item (change_id);

-- 审批单（变更、应急预案、借调共用；多态 subject）
CREATE TABLE approval (
    approval_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_type            TEXT NOT NULL
                            CHECK (subject_type IN ('SCHEDULE_CHANGE', 'EMERGENCY_PLAN', 'BORROW')),
    subject_id              INTEGER NOT NULL,
    store_id                TEXT NOT NULL REFERENCES store (store_id),
    requested_by            TEXT NOT NULL DEFAULT 'AGENT',
    approver_role           TEXT NOT NULL DEFAULT 'STORE_MANAGER'
                            CHECK (approver_role IN ('STORE_MANAGER', 'AREA_MANAGER')),
    status                  TEXT NOT NULL DEFAULT 'PENDING'
                            CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED', 'EXPIRED')),
    request_summary         TEXT,
    decision_comment        TEXT,
    requested_at            TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    decided_at              TEXT,
    UNIQUE (subject_type, subject_id)
);

CREATE INDEX idx_approval_status ON approval (status, subject_type);

-- 应急预案（极端缺人兜底：不硬排违规班，转人工审批）
CREATE TABLE emergency_plan (
    plan_id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id                 INTEGER NOT NULL REFERENCES replacement_case (case_id),
    store_id                TEXT NOT NULL REFERENCES store (store_id),
    plan_type               TEXT NOT NULL
                            CHECK (plan_type IN ('CROSS_STORE_BORROW', 'MENU_SIMPLIFY',
                                                 'REDUCE_SERVICE', 'CLOSE_AREA')),
    severity                TEXT NOT NULL DEFAULT 'HIGH'
                            CHECK (severity IN ('MEDIUM', 'HIGH', 'CRITICAL')),
    shortage_json           TEXT NOT NULL,                    -- 缺口快照
    actions_json            TEXT NOT NULL,                    -- 具体动作（暂停饮品清单/借调对象等）
    expected_impact         TEXT,
    risk_text               TEXT,
    cost_estimate_cents     INTEGER NOT NULL DEFAULT 0 CHECK (cost_estimate_cents >= 0),
    status                  TEXT NOT NULL DEFAULT 'DRAFT'
                            CHECK (status IN ('DRAFT', 'PENDING_APPROVAL', 'APPROVED',
                                              'REJECTED', 'EXECUTED', 'CANCELLED')),
    approval_id             INTEGER REFERENCES approval (approval_id),
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    decided_at              TEXT,
    executed_at             TEXT
);

CREATE INDEX idx_plan_case ON emergency_plan (case_id);

-- 跨店借调申请（应急预案的执行载体）
CREATE TABLE inter_store_loan (
    loan_id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id                 INTEGER NOT NULL
                            REFERENCES emergency_plan (plan_id) ON DELETE CASCADE,
    employee_id             TEXT NOT NULL REFERENCES employee (employee_id),
    from_store_id           TEXT NOT NULL REFERENCES store (store_id),
    to_store_id             TEXT NOT NULL REFERENCES store (store_id),
    start_at                TEXT NOT NULL,
    end_at                  TEXT NOT NULL,
    transport_subsidy_cents INTEGER NOT NULL DEFAULT 0
                            CHECK (transport_subsidy_cents >= 0),
    status                  TEXT NOT NULL DEFAULT 'REQUESTED'
                            CHECK (status IN ('REQUESTED', 'APPROVED', 'DECLINED',
                                              'CANCELLED', 'COMPLETED')),
    note                    TEXT,
    CHECK (from_store_id <> to_store_id),
    CHECK (start_at < end_at)
);

CREATE INDEX idx_loan_plan ON inter_store_loan (plan_id);

-- =============================================================================
-- 六、审计与可观测域
-- =============================================================================

-- 规则评估证据（每次硬约束校验的输入快照与结论）
CREATE TABLE rule_evaluation (
    evaluation_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_code               TEXT NOT NULL REFERENCES compliance_rule (rule_code),
    subject_type            TEXT NOT NULL
                            CHECK (subject_type IN ('EMPLOYEE', 'ASSIGNMENT', 'CANDIDATE',
                                                    'GAP', 'SHIFT', 'CASE', 'CHANGE', 'PLAN')),
    subject_id              TEXT NOT NULL,                    -- 统一存业务主键文本
    result                  TEXT NOT NULL CHECK (result IN ('PASS', 'FAIL', 'WARN')),
    detail_text             TEXT,
    snapshot_json           TEXT,                             -- 计算输入（工时/工时差等）
    evaluated_at            TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    correlation_id          TEXT,
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX idx_rule_eval_subject ON rule_evaluation (subject_type, subject_id);
CREATE INDEX idx_rule_eval_rule ON rule_evaluation (rule_code, result);

-- 审计日志（关键状态变化的 before/after；按 correlation_id 串起一次处理）
CREATE TABLE audit_log (
    log_id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    correlation_id          TEXT,
    actor_type              TEXT NOT NULL
                            CHECK (actor_type IN ('AGENT', 'EMPLOYEE', 'MANAGER', 'SYSTEM')),
    actor_id                TEXT,
    action                  TEXT NOT NULL,                    -- 'assignment.replace'
    entity_type             TEXT NOT NULL,
    entity_id               TEXT,
    before_json             TEXT,
    after_json              TEXT,
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX idx_audit_correlation ON audit_log (correlation_id);
CREATE INDEX idx_audit_entity ON audit_log (entity_type, entity_id);
CREATE INDEX idx_audit_time ON audit_log (created_at);

-- 智能体运行（一次事件处理 = 一次 run，便于回放与评估）
CREATE TABLE agent_run (
    run_id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id                INTEGER REFERENCES change_event (event_id),
    case_id                 INTEGER REFERENCES replacement_case (case_id),
    goal                    TEXT NOT NULL,
    status                  TEXT NOT NULL DEFAULT 'RUNNING'
                            CHECK (status IN ('RUNNING', 'SUCCEEDED', 'NEED_APPROVAL', 'FAILED')),
    model                   TEXT,
    summary                 TEXT,
    correlation_id          TEXT NOT NULL,
    started_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    finished_at             TEXT
);

CREATE INDEX idx_run_event ON agent_run (event_id);
CREATE INDEX idx_run_correlation ON agent_run (correlation_id);

-- 智能体步骤（工具调用/LLM/决策轨迹，支撑“可追溯 + 现场演示验证”）
CREATE TABLE agent_step (
    step_id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id                  INTEGER NOT NULL
                            REFERENCES agent_run (run_id) ON DELETE CASCADE,
    seq                     INTEGER NOT NULL CHECK (seq >= 1),
    step_type               TEXT NOT NULL
                            CHECK (step_type IN ('LLM', 'TOOL_CALL', 'DECISION', 'HANDOFF')),
    tool_name               TEXT,
    input_json              TEXT,
    output_json             TEXT,
    status                  TEXT NOT NULL DEFAULT 'OK'
                            CHECK (status IN ('OK', 'ERROR')),
    latency_ms              INTEGER CHECK (latency_ms IS NULL OR latency_ms >= 0),
    created_at              TEXT NOT NULL
                            DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (run_id, seq)
);

-- =============================================================================
-- 七、只读视图（给智能体工具/演示看板复用，避免重复口径）
-- =============================================================================

-- 员工周工时与成本（按“员工 × 排班周 × 门店”聚合，供门店成本对比使用；
-- 周工时上限请使用 v_employee_week_total，避免跨店借调绕过单人上限）
CREATE VIEW v_employee_week_load AS
SELECT
    a.employee_id,
    e.name                                              AS employee_name,
    a.employment_type_snapshot                          AS employment_type,
    sp.period_id,
    sp.store_id,
    sp.week_start,
    SUM(a.planned_minutes)                              AS assigned_minutes,
    MIN(SUM(a.planned_minutes), wp.weekly_regular_minutes)
                                                        AS regular_minutes,
    wp.weekly_regular_minutes,
    MAX(SUM(a.planned_minutes) - wp.weekly_regular_minutes, 0)
                                                        AS overtime_minutes,
    wp.weekly_cap_minutes,
    wp.weekly_cap_minutes - SUM(a.planned_minutes)      AS headroom_minutes,
    MAX(a.hourly_rate_cents_snapshot)                   AS hourly_rate_cents,
    wp.overtime_multiplier,
    CAST(ROUND(
        (MIN(SUM(a.planned_minutes), wp.weekly_regular_minutes)
             * MAX(a.hourly_rate_cents_snapshot)
         + MAX(SUM(a.planned_minutes) - wp.weekly_regular_minutes, 0)
             * MAX(a.hourly_rate_cents_snapshot) * wp.overtime_multiplier
        ) / 60.0
    ) AS INTEGER)                                       AS estimated_cost_cents
FROM assignment a
JOIN shift s            ON s.shift_id = a.shift_id
JOIN schedule_period sp ON sp.period_id = s.period_id
JOIN employee e         ON e.employee_id = a.employee_id
JOIN workload_policy wp ON wp.employment_type = a.employment_type_snapshot
WHERE a.status IN ('PLANNED', 'CONFIRMED')
GROUP BY a.employee_id, e.name, a.employment_type_snapshot, sp.period_id,
         sp.store_id, sp.week_start, wp.weekly_regular_minutes,
         wp.weekly_cap_minutes, wp.overtime_multiplier;

-- 员工周工时合计（跨门店合并，按自然周；周工时上限与候选筛选统一用此视图）
CREATE VIEW v_employee_week_total AS
SELECT
    a.employee_id,
    e.name                                              AS employee_name,
    a.employment_type_snapshot                          AS employment_type,
    sp.week_start,
    SUM(a.planned_minutes)                              AS assigned_minutes,
    MIN(SUM(a.planned_minutes), wp.weekly_regular_minutes)
                                                        AS regular_minutes,
    wp.weekly_regular_minutes,
    MAX(SUM(a.planned_minutes) - wp.weekly_regular_minutes, 0)
                                                        AS overtime_minutes,
    wp.weekly_cap_minutes,
    wp.weekly_cap_minutes - SUM(a.planned_minutes)      AS headroom_minutes,
    MAX(a.hourly_rate_cents_snapshot)                   AS hourly_rate_cents,
    wp.overtime_multiplier,
    CAST(ROUND(
        (MIN(SUM(a.planned_minutes), wp.weekly_regular_minutes)
             * MAX(a.hourly_rate_cents_snapshot)
         + MAX(SUM(a.planned_minutes) - wp.weekly_regular_minutes, 0)
             * MAX(a.hourly_rate_cents_snapshot) * wp.overtime_multiplier
        ) / 60.0
    ) AS INTEGER)                                       AS estimated_cost_cents
FROM assignment a
JOIN shift s            ON s.shift_id = a.shift_id
JOIN schedule_period sp ON sp.period_id = s.period_id
JOIN employee e         ON e.employee_id = a.employee_id
JOIN workload_policy wp ON wp.employment_type = a.employment_type_snapshot
WHERE a.status IN ('PLANNED', 'CONFIRMED')
GROUP BY a.employee_id, e.name, a.employment_type_snapshot, sp.week_start,
         wp.weekly_regular_minutes, wp.weekly_cap_minutes, wp.overtime_multiplier;

-- 班次岗位覆盖（净额：排除已批准请假；count 为去重人数）
CREATE VIEW v_shift_requirement_coverage AS
WITH coverage AS (
    SELECT r.requirement_id, COUNT(DISTINCT a.employee_id) AS covered_count
    FROM shift_requirement r
    JOIN shift s      ON s.shift_id = r.shift_id
    JOIN assignment a ON a.shift_id = r.shift_id
                     AND a.status IN ('PLANNED', 'CONFIRMED')
    JOIN employee e   ON e.employee_id = a.employee_id
    WHERE (r.employment_type IS NULL OR e.employment_type = r.employment_type)
      AND (r.skill_code IS NULL OR EXISTS (
            SELECT 1 FROM employee_skill es
            WHERE es.employee_id = a.employee_id
              AND es.skill_code = r.skill_code
              AND es.level >= COALESCE(r.min_skill_level, 1)
              AND (r.require_certified = 0
                   OR (es.certified = 1
                       AND (es.cert_expires_on IS NULL
                            OR es.cert_expires_on >= s.business_date)))))
      AND (r.window_start_at IS NULL
           OR (a.planned_start_at < r.window_end_at
               AND a.planned_end_at > r.window_start_at))
      AND NOT EXISTS (
            SELECT 1 FROM leave_request lr
            WHERE lr.employee_id = a.employee_id
              AND lr.status = 'APPROVED'
              AND a.planned_start_at < lr.end_at
              AND a.planned_end_at > lr.start_at)
    GROUP BY r.requirement_id
)
SELECT
    r.requirement_id,
    r.shift_id,
    s.store_id,
    s.business_date,
    s.start_at                                          AS shift_start_at,
    s.end_at                                            AS shift_end_at,
    s.traffic_level,
    r.role_label,
    r.skill_code,
    r.min_skill_level,
    r.require_certified,
    r.employment_type,
    r.min_count,
    r.priority,
    COALESCE(c.covered_count, 0)                        AS covered_count,
    MAX(0, r.min_count - COALESCE(c.covered_count, 0))  AS gap_count
FROM shift_requirement r
JOIN shift s ON s.shift_id = r.shift_id
LEFT JOIN coverage c ON c.requirement_id = r.requirement_id;

-- 未闭合缺口（给“补位看板/待办”用）
CREATE VIEW v_open_gap AS
SELECT
    g.gap_id,
    g.case_id,
    g.shift_id,
    g.requirement_id,
    g.gap_count,
    g.gap_minutes,
    g.covered_minutes,
    g.gap_minutes - g.covered_minutes                    AS remaining_minutes,
    g.window_start_at,
    g.window_end_at,
    g.status                                            AS gap_status,
    s.store_id,
    s.business_date,
    s.traffic_level,
    r.role_label,
    r.skill_code,
    r.min_skill_level,
    r.require_certified,
    r.employment_type,
    r.min_count,
    rc.status                                           AS case_status,
    rc.strategy
FROM coverage_gap g
JOIN shift s            ON s.shift_id = g.shift_id
JOIN shift_requirement r ON r.requirement_id = g.requirement_id
JOIN replacement_case rc ON rc.case_id = g.case_id
WHERE g.status IN ('OPEN', 'SEARCHING', 'NEGOTIATING');

-- 排班明细可读视图
CREATE VIEW v_assignment_detail AS
SELECT
    a.assignment_id,
    a.shift_id,
    s.store_id,
    s.business_date,
    s.template_code,
    a.employee_id,
    e.name,
    e.employment_type,
    a.planned_start_at,
    a.planned_end_at,
    a.planned_minutes,
    a.hourly_rate_cents_snapshot,
    a.status,
    a.source,
    a.change_id
FROM assignment a
JOIN shift s    ON s.shift_id = a.shift_id
JOIN employee e ON e.employee_id = a.employee_id;

-- 门店周成本汇总（变更单前后对比口径）
CREATE VIEW v_schedule_cost AS
SELECT
    period_id,
    store_id,
    week_start,
    SUM(assigned_minutes)                               AS total_minutes,
    SUM(overtime_minutes)                               AS overtime_minutes,
    SUM(estimated_cost_cents)                           AS total_cost_cents,
    COUNT(DISTINCT employee_id)                         AS employee_count
FROM v_employee_week_load
GROUP BY period_id, store_id, week_start;
