-- #16191. Point pass 2/6. A file boundary commits progress and releases row locks.
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '15min';
SELECT public._skos_16191_points(50000);
