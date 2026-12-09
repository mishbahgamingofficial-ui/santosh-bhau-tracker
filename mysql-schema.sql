CREATE TABLE IF NOT EXISTS santosh_tracker_clicks (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    click_id VARCHAR(64) NOT NULL UNIQUE,
    ts VARCHAR(19) NOT NULL,
    day VARCHAR(10) NOT NULL,
    campaign VARCHAR(1024) NOT NULL DEFAULT 'direct',
    ad VARCHAR(1024) NOT NULL DEFAULT 'default',
    fbp VARCHAR(1024) NOT NULL DEFAULT '',
    fbc VARCHAR(1024) NOT NULL DEFAULT '',
    ip VARCHAR(64) NOT NULL DEFAULT '',
    user_agent VARCHAR(1024) NOT NULL DEFAULT '',
    invite_link VARCHAR(1024) NOT NULL DEFAULT '',
    is_unique_link BIGINT NOT NULL DEFAULT 0,
    joined BIGINT NOT NULL DEFAULT 0,
    joined_at VARCHAR(19),
    capi_status VARCHAR(20) NOT NULL DEFAULT 'pending'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS santosh_tracker_joins (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    ts VARCHAR(19) NOT NULL,
    day VARCHAR(10) NOT NULL,
    time VARCHAR(8) NOT NULL,
    user_id BIGINT NOT NULL,
    member_name VARCHAR(1024) NOT NULL DEFAULT '',
    event VARCHAR(16) NOT NULL,
    campaign VARCHAR(1024) NOT NULL DEFAULT 'organic',
    ad VARCHAR(1024) NOT NULL DEFAULT 'direct',
    invite_link VARCHAR(1024) NOT NULL DEFAULT '',
    click_id VARCHAR(64),
    capi_status VARCHAR(20) NOT NULL DEFAULT 'pending',
    update_id BIGINT,
    UNIQUE(user_id, day, event),
    UNIQUE(update_id, event)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS santosh_tracker_meta (
    `key` VARCHAR(64) PRIMARY KEY,
    value VARCHAR(1024) NOT NULL DEFAULT '',
    updated_at VARCHAR(19) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS santosh_tracker_capi_outbox (
    join_id BIGINT PRIMARY KEY,
    click_id VARCHAR(64) NOT NULL UNIQUE,
    event_time BIGINT NOT NULL,
    attempts BIGINT NOT NULL DEFAULT 0,
    next_attempt BIGINT NOT NULL DEFAULT 0
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS santosh_tracker_approved_clicks (
    user_id BIGINT PRIMARY KEY,
    invite_link VARCHAR(1024) NOT NULL,
    approved_at BIGINT NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
