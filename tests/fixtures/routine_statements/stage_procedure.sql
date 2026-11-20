CREATE OR REPLACE PROCEDURE app.p_stage(IN p_batch bigint)
 LANGUAGE plpgsql
AS $procedure$
BEGIN
	CREATE TEMP TABLE staged ON COMMIT DROP AS
	SELECT t.trade_id, t.quantity * t.price AS amount
	FROM app.trade t
	WHERE t.batch_id = p_batch;
	INSERT INTO staged (trade_id, amount) SELECT l.trade_id, l.amount FROM app.late_trade l;
	CREATE TABLE app.trade_copy AS SELECT * FROM app.trade;
	CREATE TEMP TABLE pending (LIKE app.trade, note text);
END;
$procedure$
