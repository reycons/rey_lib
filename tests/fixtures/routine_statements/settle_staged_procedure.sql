CREATE OR REPLACE PROCEDURE app.p_settle_staged()
 LANGUAGE plpgsql
AS $procedure$
BEGIN
	INSERT INTO app.settled (trade_id, amount) SELECT s.trade_id, s.amount FROM staged s;
END;
$procedure$
