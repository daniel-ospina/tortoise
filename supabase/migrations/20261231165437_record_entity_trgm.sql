-- Migration 20261231165437: GiST neighbours for scoped entity review (#17487).
-- Only the extension persists. Candidate rows and indexes live in pg_temp.
CREATE EXTENSION IF NOT EXISTS pg_trgm SCHEMA public;
