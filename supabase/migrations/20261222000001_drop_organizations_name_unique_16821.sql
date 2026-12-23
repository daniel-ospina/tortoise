-- #16821 / #2779: move organization uniqueness from the display name to the
-- physical graph namespace.
--
-- 0011_teams_name_unique.sql added UNIQUE (teams.name) so two orgs could not
-- share the physical namespace org_{name}. Since #1903 (Supabase lane) and
-- #16812 (registry/SDK lane) every org's physical graph namespace derives
-- from its opaque id (org_{org_id} / org_{tid}). Per the product-owner ruling
-- on #2779 (2026-09-11), the display name is free text and duplicates are
-- allowed across organizations; uniqueness belongs to graph_name instead.
--
-- uq_teams_name was renamed to uq_organizations_name by
-- 20260915000001_tenancy_team_to_org.sql; drop both names defensively so the
-- migration is correct against any schema state.

-- Preflight: refuse (without partial DDL) if existing rows already share a
-- graph_name — creating the unique index would fail opaquely otherwise.
DO $$
DECLARE dupes int;
BEGIN
    SELECT count(*) INTO dupes FROM (
        SELECT graph_name
          FROM public.organizations
         GROUP BY graph_name
        HAVING count(*) > 1
    ) d;
    IF dupes > 0 THEN
        RAISE EXCEPTION 'uq_organizations_graph_name: % duplicate graph_name group(s) — resolve before applying (#16821/#2779)', dupes;
    END IF;
END $$;

DROP INDEX IF EXISTS public.uq_organizations_name;
DROP INDEX IF EXISTS public.uq_teams_name;

CREATE UNIQUE INDEX IF NOT EXISTS uq_organizations_graph_name
    ON public.organizations (graph_name);
