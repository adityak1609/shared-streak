CREATE TABLE telegram_links (
    user_id bigint PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    chat_id bigint NOT NULL UNIQUE CHECK (chat_id > 0),
    linked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    active boolean NOT NULL DEFAULT true
);

-- Only the digest is stored. Reissuing replaces the previous token.
CREATE TABLE telegram_link_tokens (
    user_id bigint PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    digest bytea NOT NULL UNIQUE CHECK (octet_length(digest) = 32),
    expires_at timestamptz NOT NULL
);
