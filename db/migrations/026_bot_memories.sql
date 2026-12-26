-- Phase B: durable, tenant-scoped bot memory facts (no chat transcript storage).
CREATE TABLE IF NOT EXISTS bot_memories (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    user_id UUID NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    site_id UUID REFERENCES sites(site_id) ON DELETE CASCADE,
    memory_key TEXT NOT NULL CHECK (char_length(memory_key) BETWEEN 1 AND 80),
    memory_value TEXT NOT NULL CHECK (char_length(memory_value) BETWEEN 1 AND 500),
    source TEXT NOT NULL DEFAULT 'user' CHECK (source IN ('user', 'agent')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_bot_memories_key
    ON bot_memories (
        tenant_id,
        user_id,
        COALESCE(site_id, '00000000-0000-0000-0000-000000000000'::uuid),
        memory_key
    );

CREATE INDEX IF NOT EXISTS idx_bot_memories_user_updated
    ON bot_memories (tenant_id, user_id, updated_at DESC);

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE bot_memories TO seo_app, seo_worker;
