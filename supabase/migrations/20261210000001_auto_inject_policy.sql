-- #15816: Organization and per-Graph automatic memory injection ceiling.
-- Organization default is ON (true); setting organizations.auto_inject = false
-- acts as an unoverridable ceiling (Org-OFF > Graph-ON).
-- graphs.auto_inject = NULL inherits the Organization setting.

ALTER TABLE public.organizations
  ADD COLUMN IF NOT EXISTS auto_inject BOOLEAN NOT NULL DEFAULT true;

ALTER TABLE public.graphs
  ADD COLUMN IF NOT EXISTS auto_inject BOOLEAN DEFAULT NULL;

GRANT SELECT (auto_inject) ON public.organizations TO authenticated;
GRANT SELECT (auto_inject) ON public.graphs TO authenticated;
