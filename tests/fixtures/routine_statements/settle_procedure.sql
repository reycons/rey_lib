CREATE OR REPLACE PROCEDURE app.p_settle(IN p_batch bigint)
 LANGUAGE plpgsql
AS $procedure$
DECLARE
    v_count integer;
BEGIN
    IF p_batch IS NULL THEN
        RAISE EXCEPTION 'A batch is required';
    ELSIF p_batch < 0 THEN
        RETURN;
    ELSE
        SELECT count(*) INTO v_count FROM app.trade WHERE batch_id = p_batch;
    END IF;
    FOR i IN 1 .. v_count LOOP
        UPDATE app.position SET settled = true WHERE slot = i;
    END LOOP;
    CASE v_count
        WHEN 0 THEN
            DELETE FROM app.pending WHERE batch_id = p_batch;
        ELSE
            INSERT INTO app.settled (batch_id) VALUES (p_batch);
    END CASE;
    CALL app.p_notify(p_batch);
    PERFORM app.f_touch(p_batch);
    EXECUTE format('TRUNCATE %I', 'app_scratch');
    v_count := app.f_count(p_batch);
EXCEPTION
    WHEN unique_violation THEN
        INSERT INTO app.failure (batch_id) VALUES (p_batch);
END;
$procedure$
