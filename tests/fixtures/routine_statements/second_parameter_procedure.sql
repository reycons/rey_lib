CREATE OR REPLACE PROCEDURE app.p_second_parameter(IN p_first bigint, INOUT p_second bigint, INOUT p_third bigint)
 LANGUAGE plpgsql
AS $procedure$
BEGIN
	INSERT INTO app.item (item_id) VALUES (p_first) RETURNING item_id INTO p_second;
	p_third := p_second + 1;
	SELECT 1, 2 INTO p_second, p_third;
END;
$procedure$
