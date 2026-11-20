CREATE OR REPLACE FUNCTION app.f_settle(p_batch bigint)
 RETURNS bigint
 LANGUAGE sql
AS $function$
    UPDATE app.position SET settled = true WHERE batch_id = p_batch;
    SELECT count(*) FROM app.position WHERE batch_id = p_batch;
$function$
