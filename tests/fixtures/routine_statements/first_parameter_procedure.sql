CREATE OR REPLACE PROCEDURE app.p_first_parameter(INOUT p_first bigint, INOUT p_second bigint)
 LANGUAGE plpgsql
AS $procedure$
BEGIN
	INSERT INTO app.item (item_id) VALUES (1) RETURNING item_id INTO p_first;
	INSERT INTO app.item (item_id) VALUES (2) RETURNING item_id INTO p_second;
	SELECT 1, 2 INTO p_first, p_second;
	UPDATE app.item SET qty = p_first WHERE item_id = p_second;
END;
$procedure$
