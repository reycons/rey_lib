CREATE OR REPLACE PROCEDURE app.p_paths(IN p_id bigint)
 LANGUAGE plpgsql
AS $procedure$
DECLARE
	v_a integer := 1;
BEGIN
	IF p_id IS NULL THEN
		v_a := 2;
		RETURN;
	END IF;
	PERFORM app.f_use(v_a);
	LOOP
		v_a := v_a + 1;
		EXIT WHEN v_a > 5;
	END LOOP;
	BEGIN
		v_a := 0;
		PERFORM 1 / v_a;
	EXCEPTION WHEN division_by_zero THEN
		RAISE NOTICE 'divided by %', v_a;
	END;
	RAISE NOTICE 'ended at %', v_a;
	DECLARE
		v_a text := 'inner';
	BEGIN
		RAISE NOTICE 'inner %', v_a;
	END;
END;
$procedure$
