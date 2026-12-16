-- Retire only the migration helpers. Legacy writers still need the bridge
-- throughout the index builds and until the new application is live.
SET LOCAL lock_timeout = '500ms';
SET LOCAL statement_timeout = '3s';
DROP FUNCTION IF EXISTS public._skos_16191_points(integer);
DROP FUNCTION IF EXISTS public._skos_16191_whitespace();
