-- VIP ET / xauusd-signal-bot — run this in Supabase → SQL Editor → New query → Run
-- Bot connects with DATABASE_URL (Session pooler), not the anon key alone.

CREATE TABLE IF NOT EXISTS trades (
    id TEXT PRIMARY KEY,
    scan_id TEXT,
    opened_at TIMESTAMPTZ NOT NULL,
    closed_at TIMESTAMPTZ,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    grade TEXT,
    entry DOUBLE PRECISION,
    sl DOUBLE PRECISION,
    tp1 DOUBLE PRECISION,
    tp2 DOUBLE PRECISION,
    tp3 DOUBLE PRECISION,
    sl_points DOUBLE PRECISION,
    tp1_points DOUBLE PRECISION,
    tp2_points DOUBLE PRECISION,
    tp3_points DOUBLE PRECISION,
    agree DOUBLE PRECISION,
    rr DOUBLE PRECISION,
    reason TEXT,
    lot DOUBLE PRECISION,
    gold_band TEXT,
    risk_tier TEXT,
    outcome TEXT,
    tp1_hit BOOLEAN DEFAULT FALSE,
    tp2_hit BOOLEAN DEFAULT FALSE,
    sl_locked BOOLEAN DEFAULT FALSE,
    exit_price DOUBLE PRECISION,
    result_pts DOUBLE PRECISION,
    result_usd DOUBLE PRECISION,
    -- Excursion / near-miss analytics
    mfe_price DOUBLE PRECISION,          -- best price seen (favor of trade)
    mae_price DOUBLE PRECISION,          -- worst price seen (against trade)
    mfe_pips DOUBLE PRECISION,           -- max favorable excursion in pips
    mae_pips DOUBLE PRECISION,           -- max adverse excursion in pips
    pips_from_tp1 DOUBLE PRECISION,      -- how far from TP1 at close (0 = tagged)
    pips_from_tp2 DOUBLE PRECISION,
    pips_from_tp3 DOUBLE PRECISION,
    peak_pips_to_tp1 DOUBLE PRECISION,   -- closest we ever got toward TP1 (pips remaining; 0 = touched)
    peak_pips_to_tp2 DOUBLE PRECISION,
    peak_pips_to_tp3 DOUBLE PRECISION
);

CREATE TABLE IF NOT EXISTS trade_events (
    id TEXT PRIMARY KEY,
    trade_id TEXT NOT NULL,
    at TIMESTAMPTZ NOT NULL,
    event TEXT NOT NULL,
    price DOUBLE PRECISION,
    sl DOUBLE PRECISION,
    mfe_pips DOUBLE PRECISION,
    mae_pips DOUBLE PRECISION,
    pips_from_tp1 DOUBLE PRECISION,
    note TEXT
);

CREATE TABLE IF NOT EXISTS scans (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    run_id TEXT,
    symbol TEXT NOT NULL,
    tf_min INTEGER,
    pred_len INTEGER,
    bar_time TIMESTAMPTZ NOT NULL,
    start_at TIMESTAMPTZ NOT NULL,
    side TEXT NOT NULL,
    entry DOUBLE PRECISION,
    sl DOUBLE PRECISION,
    tp1 DOUBLE PRECISION,
    tp2 DOUBLE PRECISION,
    tp3 DOUBLE PRECISION,
    sl_points DOUBLE PRECISION,
    tp1_points DOUBLE PRECISION,
    tp2_points DOUBLE PRECISION,
    end_pts DOUBLE PRECISION,
    agree DOUBLE PRECISION,
    adverse_pts DOUBLE PRECISION,
    move_pts DOUBLE PRECISION,
    rr DOUBLE PRECISION,
    candle_ok BOOLEAN,
    grade TEXT,
    grade_if_candle TEXT,
    skip_reason TEXT,
    gold_band TEXT,
    risk_tier TEXT,
    taken BOOLEAN DEFAULT FALSE,
    outcome TEXT,
    tp1_hit BOOLEAN,
    exit_price DOUBLE PRECISION,
    exit_at TIMESTAMPTZ,
    result_pts DOUBLE PRECISION,
    minutes_held DOUBLE PRECISION,
    mfe_pips DOUBLE PRECISION,
    mae_pips DOUBLE PRECISION,
    pips_from_tp1 DOUBLE PRECISION,
    peak_pips_to_tp1 DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS scans_pending_idx ON scans (source, symbol, outcome);
CREATE INDEX IF NOT EXISTS scans_run_idx ON scans (run_id);
CREATE INDEX IF NOT EXISTS scans_start_idx ON scans (start_at);
CREATE INDEX IF NOT EXISTS trades_opened_idx ON trades (opened_at);
CREATE INDEX IF NOT EXISTS trade_events_trade_idx ON trade_events (trade_id);

CREATE TABLE IF NOT EXISTS backtest_runs (
    id TEXT PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL,
    symbol TEXT NOT NULL,
    tf_min INTEGER,
    pred_len INTEGER,
    days DOUBLE PRECISION,
    stride INTEGER,
    n_scans INTEGER,
    summary TEXT
);

CREATE TABLE IF NOT EXISTS bot_state (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TIMESTAMPTZ
);

-- Optional: if tables already existed from an older bot, add missing columns safely.
ALTER TABLE trades ADD COLUMN IF NOT EXISTS tp3 DOUBLE PRECISION;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS tp3_points DOUBLE PRECISION;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS lot DOUBLE PRECISION;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS gold_band TEXT;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS risk_tier TEXT;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS tp2_hit BOOLEAN DEFAULT FALSE;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS exit_price DOUBLE PRECISION;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS mfe_price DOUBLE PRECISION;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS mae_price DOUBLE PRECISION;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS mfe_pips DOUBLE PRECISION;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS mae_pips DOUBLE PRECISION;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS pips_from_tp1 DOUBLE PRECISION;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS pips_from_tp2 DOUBLE PRECISION;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS pips_from_tp3 DOUBLE PRECISION;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS peak_pips_to_tp1 DOUBLE PRECISION;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS peak_pips_to_tp2 DOUBLE PRECISION;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS peak_pips_to_tp3 DOUBLE PRECISION;

ALTER TABLE trade_events ADD COLUMN IF NOT EXISTS sl DOUBLE PRECISION;
ALTER TABLE trade_events ADD COLUMN IF NOT EXISTS mfe_pips DOUBLE PRECISION;
ALTER TABLE trade_events ADD COLUMN IF NOT EXISTS mae_pips DOUBLE PRECISION;
ALTER TABLE trade_events ADD COLUMN IF NOT EXISTS pips_from_tp1 DOUBLE PRECISION;
ALTER TABLE trade_events ADD COLUMN IF NOT EXISTS note TEXT;
