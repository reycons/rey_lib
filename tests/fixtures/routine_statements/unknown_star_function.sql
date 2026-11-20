CREATE OR REPLACE FUNCTION app.f_elsewhere_get()
 RETURNS SETOF app.trade_vw
 LANGUAGE sql
AS $function$
	SELECT * FROM other.unindexed;
$function$
