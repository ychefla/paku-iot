-- Heat pump alert inputs for Grafana alerting.
-- Idempotent: safe to run on every deploy.

-- Heat pump rows reuse alert_thresholds (device_id = 'heatpump'):
--   temp_min_c     = alert when the heat pump is OFF and its room
--                    temperature is below this
--   nodata_minutes = alert when the controller has not reported
INSERT INTO alert_thresholds (site_id, device_id, temp_min_c, nodata_minutes)
VALUES ('honkaranta', 'heatpump', 12, 15)
ON CONFLICT (site_id, device_id) DO NOTHING;

-- Latest heat pump report per site (paku-core HEATPUMP_ENABLED devices).
CREATE OR REPLACE VIEW alert_heatpump_status AS
WITH latest AS (
    SELECT DISTINCT ON (site_id, device_id)
        site_id, device_id, ts, metrics
    FROM measurements
    WHERE system = 'climate'
      AND device_id = 'heatpump'
      AND ts > now() - interval '14 days'
    ORDER BY site_id, device_id, ts DESC
)
SELECT
    l.site_id,
    l.device_id,
    l.ts AS last_seen,
    extract(epoch FROM now() - l.ts) / 60 AS minutes_since_seen,
    (l.metrics->>'connected')::int AS connected,
    (l.metrics->>'power')::int AS power,
    (l.metrics->>'room_temp_c')::float8 AS room_temp_c,
    (l.metrics->>'target_temp_c')::float8 AS target_temp_c,
    t.temp_min_c AS off_temp_min_c,
    t.nodata_minutes
FROM latest l
LEFT JOIN alert_thresholds t ON t.site_id = l.site_id AND t.device_id = l.device_id;
