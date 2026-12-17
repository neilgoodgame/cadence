-- One OAuth client per AI ("virtual") coach, created with it in Preferences, for MCP clients that
-- sign in over OAuth (ChatGPT, Claude). cadence-first-party and cadence-mcp stay in configuration.
-- Deleting the coach's account deletes its client. The Django backend uses its toolkit's own
-- oauth2_provider_application table for the same thing.
CREATE TABLE oauth_client (
    client_id          VARCHAR(40)  PRIMARY KEY,
    client_secret_hash VARCHAR(100) NOT NULL,
    coach_id           VARCHAR(40)  NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    created            TIMESTAMPTZ  NOT NULL DEFAULT now()
);
