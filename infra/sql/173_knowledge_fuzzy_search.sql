-- Add typo-tolerant lexical matching to the existing hybrid knowledge search.
-- This enables fuzzy matching only; publication, audience and tenant filters
-- remain enforced by the search query.
begin;
create extension if not exists pg_trgm;
commit;
