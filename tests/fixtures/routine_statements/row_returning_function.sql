CREATE OR REPLACE FUNCTION app.f_trade_get(p_book bigint)
 RETURNS SETOF app.trade_vw
 LANGUAGE sql
AS $function$
	SELECT v.* FROM app.trade_vw AS v WHERE v.book_id = p_book;
$function$
