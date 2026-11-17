-- Lab 2 data: the customers and orders of lab 1. When they are there already they are kept, since
-- seeding takes minutes; DROP TABLE orders, customers first to seed them anew.
-- make seed LAB=labs/02-alter-table-lock-queue  →  psql -v rows=20000000 -f seed.sql
\set ON_ERROR_STOP on

SELECT to_regclass('orders') IS NOT NULL AND to_regclass('customers') IS NOT NULL AS have_tables \gset
\if :have_tables
\echo 'orders and customers are there already: keeping them'
\else
\ir ../01-index-on-busy-table/seed.sql
\endif

-- Undo what this lab adds, so that it can be started again. If something holds orders, the ALTER
-- gives up after 5 s instead of holding the load up behind it until then, which is what this lab
-- is about.
SET lock_timeout = '5s';
SET client_min_messages = warning;
DROP INDEX IF EXISTS orders_promo_code_idx;
ALTER TABLE orders DROP COLUMN IF EXISTS promo_code, DROP COLUMN IF EXISTS utm_source;
