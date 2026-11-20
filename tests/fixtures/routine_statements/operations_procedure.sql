CREATE OR REPLACE PROCEDURE app.p_operate(IN p_id bigint)
 LANGUAGE plpgsql
AS $procedure$
BEGIN
	PERFORM 1 FROM app.account a JOIN app.ledger l ON l.account_id = a.account_id WHERE a.account_id = p_id FOR UPDATE OF a;
	WITH created AS (INSERT INTO app.account (account_id) VALUES (p_id) RETURNING account_id) SELECT c.account_id FROM created c;
	INSERT INTO app.balance (account_id, amount) VALUES (p_id, 0) ON CONFLICT (account_id) DO UPDATE SET amount = 0;
	INSERT INTO app.audit (account_id) VALUES (p_id) ON CONFLICT DO NOTHING;
	LOCK TABLE app.ledger IN EXCLUSIVE MODE;
	TRUNCATE app.scratch;
	MERGE INTO app.balance AS b USING app.ledger AS l ON b.account_id = l.account_id WHEN MATCHED THEN UPDATE SET amount = l.amount WHEN NOT MATCHED THEN INSERT (account_id, amount) VALUES (l.account_id, l.amount);
	DELETE FROM app.ledger WHERE account_id = p_id;
	DROP TABLE app.scratch;
	DROP TABLE IF EXISTS work_area;
END;
$procedure$
