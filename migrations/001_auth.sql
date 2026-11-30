CREATE TABLE users (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username text NOT NULL UNIQUE,
    password_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT username_format CHECK (username ~ '^[a-z0-9_]{3,30}$'),
    CONSTRAINT password_hash_not_empty CHECK (length(password_hash) > 0)
);

CREATE TABLE login_attempts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username text NOT NULL,
    remote_ip inet NOT NULL,
    attempted_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX login_attempts_limit_idx
    ON login_attempts (username, remote_ip, attempted_at DESC);
