-- #16821 / #2779: drop the global organization-name unique index.
--
-- 0011_teams_name_unique.sql added UNIQUE (teams.name) so two orgs could not
-- share the physical namespace org_{name}. Since #1903 (Supabase lane) and
-- #16812 (registry/SDK lane) every org's physical graph namespace derives
-- from its opaque id (org_{org_id} / org_{tid}), so the index protects nothing.
-- Per the product-owner ruling on #2779 (2026-09-11), the display name is
-- free text and duplicates are allowed across organizations.
--
-- uq_teams_name was renamed to uq_organizations_name by
-- 20260915000001_tenancy_team_to_org.sql; drop both names defensively so the
-- migration is correct against any schema state.

DROP INDEX IF EXISTS public.uq_organizations_name;
DROP INDEX IF EXISTS public.uq_teams_name;
