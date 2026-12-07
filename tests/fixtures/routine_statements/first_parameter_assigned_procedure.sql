CREATE OR REPLACE PROCEDURE app.p_first_parameter_assigned(INOUT p_first bigint, INOUT p_second bigint)
 LANGUAGE plpgsql
AS $procedure$
BEGIN
	p_first := 1;
	p_second := p_first + 1;
	p_first := p_second + p_first;
END;
$procedure$
