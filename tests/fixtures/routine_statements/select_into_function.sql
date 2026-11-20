CREATE OR REPLACE FUNCTION app.f_copy()
 RETURNS void
 LANGUAGE sql
AS $function$
	SELECT t.trade_id INTO app.trade_copy FROM app.trade t;
$function$
