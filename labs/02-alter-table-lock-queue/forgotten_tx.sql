-- A transaction someone opened and forgot: it read one order and went quiet, like a colleague's
-- psql or a DBeaver tab in manual-commit mode left open over lunch.
SET application_name = 'forgotten-tx';
BEGIN;
SELECT id, status, amount FROM orders WHERE id = 1;
\echo 'Транзакція відкрита й нічого не робить (у стані бази: state = idle in transaction).'
\prompt 'Enter — завершити її: ' answer
ROLLBACK;
