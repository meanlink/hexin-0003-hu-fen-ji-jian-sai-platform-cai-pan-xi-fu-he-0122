-- 计时基准撤回：撤回记录、校准停用状态，以及校准/撤回之间的串行闸门。
-- 封存计分簿里的原判（calls）保持原样留档，撤回只在新表留痕。
CREATE TABLE IF NOT EXISTS reference_withdrawals (
    id BIGSERIAL PRIMARY KEY,
    bout_code VARCHAR(20) NOT NULL REFERENCES bouts(code),
    touch INTEGER NOT NULL CHECK (touch BETWEEN 1 AND 30),
    reason VARCHAR(400) NOT NULL,
    corrected_reference_ms INTEGER CHECK (corrected_reference_ms BETWEEN -250 AND 250),
    withdrawn_by VARCHAR(150) NOT NULL,
    withdrawn_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    restored_by VARCHAR(150),
    restored_at TIMESTAMP,
    UNIQUE (bout_code, touch)
);

ALTER TABLE calibrations ADD COLUMN IF NOT EXISTS status VARCHAR(12) NOT NULL DEFAULT 'active'
    CHECK (status IN ('active','disabled'));
ALTER TABLE calibrations ADD COLUMN IF NOT EXISTS disabled_reason VARCHAR(24);
ALTER TABLE calibrations ADD COLUMN IF NOT EXISTS disabled_at TIMESTAMP;

-- 校准拟合与基准撤回共用一行闸门，行锁把两类事务串行化，
-- 保证「撤回与拟合同时提交 / 任务排队或开算」时撤回的基准不会进入上线校准。
CREATE TABLE IF NOT EXISTS calibration_gates (
    gate_key VARCHAR(20) PRIMARY KEY,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
INSERT INTO calibration_gates(gate_key) VALUES ('reference') ON CONFLICT (gate_key) DO NOTHING;
