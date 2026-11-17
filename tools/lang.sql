-- Sets :lang_en for the psql scripts of the labs: true when psql runs with -v lang=en, that is
-- make … LAB_LANG=en or a psql tab of the web UI in English.
\if :{?lang}
\else
\set lang uk
\endif
SELECT :'lang' = 'en' AS lang_en \gset
