-- A transaction someone opened and forgot: it read one order and went quiet, like a colleague's
-- psql or a DBeaver tab in manual-commit mode left open over lunch.
\ir ../../tools/lang.sql
SET application_name = 'forgotten-tx';
BEGIN;
SELECT id, status, amount FROM orders WHERE id = 1;
\if :lang_en
\echo 'The transaction is open and does nothing (in the database: state = idle in transaction).'
\prompt 'Enter to end it: ' answer
\else
\echo 'Транзакція відкрита й нічого не робить (у стані бази: state = idle in transaction).'
\prompt 'Enter — завершити її: ' answer
\endif
ROLLBACK;
