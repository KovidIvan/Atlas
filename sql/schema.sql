-- ============================================================================
-- Схема базы данных платформы «Атлас» (СУБД PostgreSQL 15+)
-- Архитектура Zero-PII в соответствии с Законом Республики Беларусь № 99-З
-- «О защите персональных данных» (хранение только обезличенных параметров).
-- ============================================================================

-- 1. Справочник поддерживаемых стран (синхронизируется из data/countries/*.json)
CREATE TABLE IF NOT EXISTS countries (
    code        VARCHAR(8)   PRIMARY KEY,
    name        VARCHAR(128) NOT NULL,
    flag        VARCHAR(16)  NOT NULL DEFAULT '',
    languages   TEXT[]       NOT NULL DEFAULT '{}',
    cards_count INTEGER      NOT NULL DEFAULT 0 CHECK (cards_count >= 0),
    synced_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- 2. Справочник подключённых УВО (синхронизируется из data/universities/*.json)
CREATE TABLE IF NOT EXISTS universities (
    id           VARCHAR(64)  PRIMARY KEY,
    country_code VARCHAR(8)   NOT NULL REFERENCES countries(code)
                              ON UPDATE CASCADE ON DELETE RESTRICT,
    name         VARCHAR(256) NOT NULL,
    short_name   VARCHAR(64)  NOT NULL,
    city         VARCHAR(128) NOT NULL,
    points_count INTEGER      NOT NULL DEFAULT 0 CHECK (points_count >= 0),
    synced_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- 3. Обезличенные профили поездок пользователей (Zero-PII)
-- BIGINT используется для tg_id, так как идентификаторы Telegram превышают 2^31 - 1.
CREATE TABLE IF NOT EXISTS users (
    tg_id         BIGINT      PRIMARY KEY,
    consent_given BOOLEAN     NOT NULL DEFAULT FALSE,
    lang          VARCHAR(8)  NOT NULL DEFAULT 'ru',
    citizenship   VARCHAR(8)  NOT NULL DEFAULT 'UZ'
                              CHECK (char_length(citizenship) BETWEEN 2 AND 8),
    destination   VARCHAR(8)  NOT NULL DEFAULT 'BY'
                              CHECK (char_length(destination) BETWEEN 2 AND 8),
    university_id VARCHAR(64) REFERENCES universities(id)
                              ON UPDATE CASCADE ON DELETE SET NULL,
    purpose       VARCHAR(32) NOT NULL DEFAULT 'study'
                              CHECK (purpose IN ('study', 'tourism', 'work', 'visit', 'other')),
    housing_type  VARCHAR(32) NOT NULL DEFAULT 'dorm'
                              CHECK (housing_type IN ('dorm', 'hotel', 'private', 'other')),
    entry_via_rf  BOOLEAN     NOT NULL DEFAULT FALSE,
    arrival_date  DATE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 4. Прогресс выполнения персонального чек-листа адаптации
CREATE TABLE IF NOT EXISTS checklist_progress (
    tg_id       BIGINT       NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    step_id     VARCHAR(64)  NOT NULL,
    completed   BOOLEAN      NOT NULL DEFAULT FALSE,
    reminded_at TIMESTAMPTZ,
    updated_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tg_id, step_id)
);

-- 5. Обезличенные обращения в международный отдел вуза
CREATE TABLE IF NOT EXISTS tickets (
    id                BIGSERIAL   PRIMARY KEY,
    tg_id             BIGINT      NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    university_id     VARCHAR(64) REFERENCES universities(id)
                                  ON UPDATE CASCADE ON DELETE SET NULL,
    question_scrubbed TEXT        NOT NULL CHECK (char_length(btrim(question_scrubbed)) > 0),
    status            VARCHAR(16) NOT NULL DEFAULT 'open'
                                  CHECK (status IN ('open', 'answered')),
    reply_text        TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    replied_at        TIMESTAMPTZ
);

-- 6. Обезличенная событийная аналитика (не содержит tg_id и персональных данных)
CREATE TABLE IF NOT EXISTS analytics_events (
    id            BIGSERIAL   PRIMARY KEY,
    event_type    VARCHAR(32) NOT NULL,
    university_id VARCHAR(64) REFERENCES universities(id)
                              ON UPDATE CASCADE ON DELETE SET NULL,
    country_code  VARCHAR(8),
    topic         VARCHAR(64),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 7. Контрольные снимки официальных страниц НПА (мониторинг изменений)
CREATE TABLE IF NOT EXISTS nla_snapshots (
    url          TEXT         PRIMARY KEY,
    country_code VARCHAR(8)   NOT NULL REFERENCES countries(code)
                              ON UPDATE CASCADE ON DELETE CASCADE,
    name         VARCHAR(256) NOT NULL,
    content_hash VARCHAR(64),
    http_status  INTEGER      NOT NULL DEFAULT 0,
    changed      BOOLEAN      NOT NULL DEFAULT FALSE,
    last_checked TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- ============================================================================
-- Индексы для ускорения типовых выборок и фонового мониторинга
-- ============================================================================

-- Частичный индекс для фонового поиска пользователей с активной датой приезда
CREATE INDEX IF NOT EXISTS idx_users_active_arrivals
    ON users (arrival_date)
    WHERE consent_given = TRUE AND arrival_date IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_tickets_status_created
    ON tickets (status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_tickets_tg_id
    ON tickets (tg_id, id DESC);

CREATE INDEX IF NOT EXISTS idx_analytics_event_topic
    ON analytics_events (event_type, topic);

-- ============================================================================
-- Триггерная функция автоматического обновления штампа времени updated_at
-- ============================================================================

CREATE OR REPLACE FUNCTION fn_touch_updated_at()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    NEW.updated_at := NOW();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_users_touch_updated_at ON users;
CREATE TRIGGER trg_users_touch_updated_at
    BEFORE UPDATE ON users
    FOR EACH ROW
    EXECUTE FUNCTION fn_touch_updated_at();

DROP TRIGGER IF EXISTS trg_checklist_touch_updated_at ON checklist_progress;
CREATE TRIGGER trg_checklist_touch_updated_at
    BEFORE UPDATE ON checklist_progress
    FOR EACH ROW
    EXECUTE FUNCTION fn_touch_updated_at();

-- ============================================================================
-- Аналитические представления (VIEW) для кабинета международного отдела УВО
-- ============================================================================

CREATE OR REPLACE VIEW v_topic_popularity AS
SELECT
    COALESCE(topic, 'general') AS topic,
    university_id,
    country_code,
    COUNT(*)                   AS questions_count
FROM analytics_events
WHERE event_type = 'ask'
GROUP BY COALESCE(topic, 'general'), university_id, country_code;

CREATE OR REPLACE VIEW v_university_ticket_summary AS
SELECT
    u.id                                                       AS university_id,
    u.short_name                                               AS university_name,
    COUNT(t.id)                                                AS total_tickets,
    COUNT(t.id) FILTER (WHERE t.status = 'open')               AS open_tickets,
    COUNT(t.id) FILTER (WHERE t.status = 'answered')           AS answered_tickets,
    ROUND(
        AVG(EXTRACT(EPOCH FROM (t.replied_at - t.created_at)) / 3600.0)
        FILTER (WHERE t.replied_at IS NOT NULL)::numeric,
        2
    )                                                          AS avg_reply_hours
FROM universities u
LEFT JOIN tickets t ON t.university_id = u.id
GROUP BY u.id, u.short_name;
