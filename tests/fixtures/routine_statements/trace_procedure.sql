CREATE OR REPLACE PROCEDURE app.p_trace(IN p_id bigint, INOUT o_total numeric)
 LANGUAGE plpgsql
AS $procedure$
DECLARE
	v_count integer := 0;
	v_rec record;
	v_rows integer;
BEGIN
	SELECT count(*) INTO v_count FROM app.trade t WHERE t.account_id = p_id;
	IF v_count > 10 THEN
		v_count := 10;
	ELSE
		v_count := v_count + 1;
	END IF;
	FOR v_rec IN SELECT t.trade_id FROM app.trade t WHERE t.n < v_count LOOP
		UPDATE app.position SET qty = v_count WHERE trade_id = v_rec.trade_id;
		v_count := v_count - 1;
	END LOOP;
	GET DIAGNOSTICS v_rows = ROW_COUNT;
	CALL app.p_fill(v_rows, o_total);
	o_total := o_total + v_count;
END;
$procedure$
