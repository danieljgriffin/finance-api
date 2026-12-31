-- Additive only. Existing plans, cash, valuations and history remain untouched.
-- The API creates the same two missing tables on startup via Base.metadata.
CREATE TABLE IF NOT EXISTS planned_purchase_receipts (
    user_id INTEGER NOT NULL REFERENCES users(id),
    entry_key VARCHAR(100) NOT NULL,
    purchase JSON NOT NULL,
    result JSON NOT NULL,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    PRIMARY KEY (user_id, entry_key)
);

CREATE TABLE IF NOT EXISTS monthly_plans (
    user_id INTEGER NOT NULL REFERENCES users(id),
    month DATE NOT NULL,
    recurring BOOLEAN NOT NULL,
    details JSON NOT NULL,
    PRIMARY KEY (user_id, month, recurring)
);
