-- A transaction that changed one order and went quiet: until it ends, it holds
-- RowExclusiveLock on orders, as every writer does.
\ir ../../tools/lang.sql
SET application_name = 'forgotten-write-tx';
BEGIN;
UPDATE orders SET updated_at = now() WHERE id = 1;
\if :lang_en
\echo 'The transaction changed order 1 and holds RowExclusiveLock on orders (in the database: idle in transaction).'
\prompt 'Enter to end it: ' answer
\else
\echo 'Транзакція змінила замовлення 1 і тримає RowExclusiveLock на orders (у стані бази: idle in transaction).'
\prompt 'Enter — завершити її: ' answer
\endif
ROLLBACK;
