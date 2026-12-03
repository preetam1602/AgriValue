"""Frozen version-1 backfill SQL shared by migration 0005 and full rebuilds.

Keep this version stable for migration replay; introduce a new version if the
derived schema changes. Only derived tables are written by these statements.
"""

CURRENT_COLUMNS = ('observation_id', 'record_key', 'run_id', 'source_id', 'market_id',
                   'commodity_id', 'variety_id', 'price_date', 'state_key', 'district_key')
AVAILABILITY_DIMENSIONS = ('source_id', 'market_id', 'commodity_id', 'variety_id', 'state_key', 'district_key')


def backfill_current_sql(dialect):
    materialized = 'MATERIALIZED' if dialect == 'postgresql' else ''
    def label(key):
        return (f"p.standardized_record ->> '{key}_original'" if dialect == 'postgresql'
                else f"json_extract(p.standardized_record, '$.{key}_original')")
    return f"""WITH candidates AS {materialized} (
        SELECT p.id AS observation_id, p.record_key, p.source_id, p.market_id,
               p.commodity_id, p.variety_id, p.price_date,
               lower(trim({label('state')})) AS state_key,
               lower(trim({label('district')})) AS district_key
        FROM price_observations p
    ), ranked AS (
        SELECT c.*, r.id AS run_id,
               dense_rank() OVER (PARTITION BY c.record_key
                   ORDER BY r.finished_at DESC, r.id DESC) AS position
        FROM candidates c JOIN market_import_rows l ON l.observation_id = c.observation_id
        JOIN market_import_runs r ON r.id = l.run_id WHERE r.status = 'completed'
    ) INSERT INTO market_current_observations ({', '.join(CURRENT_COLUMNS)})
      SELECT DISTINCT {', '.join(CURRENT_COLUMNS)} FROM ranked WHERE position = 1"""


BACKFILL_AVAILABILITY_SQL = f"""INSERT INTO market_availability
    ({', '.join(AVAILABILITY_DIMENSIONS)}, first_date, last_date, observation_count)
    SELECT {', '.join(AVAILABILITY_DIMENSIONS)}, min(price_date), max(price_date), count(*)
    FROM market_current_observations GROUP BY {', '.join(AVAILABILITY_DIMENSIONS)}"""
