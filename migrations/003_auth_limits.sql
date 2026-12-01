-- The username/IP index handles targeted login throttling; this one handles
-- an attacker trying many usernames from one address.
CREATE INDEX login_attempts_ip_time_idx
    ON login_attempts (remote_ip, attempted_at DESC);

CREATE INDEX login_attempts_time_idx
    ON login_attempts (attempted_at);
