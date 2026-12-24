-- Reverse 004_voice_kot_execution.sql.
--
-- Also remove the two matching statements from app/db/database.py (search for
-- "004_voice_kot_execution"), otherwise the next startup re-applies them.
--
-- The UNIQUE constraint can only come back if no order has two rows for the
-- same dish. Voice commands create such rows (split partial quantities). This
-- script refuses to run while any exist, and lists how to find them:
--
--   SELECT order_id, menu_item_id, name, count(*)
--   FROM order_items GROUP BY 1, 2, 3 HAVING count(*) > 1;
--
-- Merge or settle those orders first (e.g. once they are served), then re-run.

DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM order_items
    GROUP BY order_id, menu_item_id, name HAVING count(*) > 1
  ) THEN
    RAISE EXCEPTION 'order_items has split rows (same order_id, menu_item_id, name); merge them before restoring the UNIQUE constraint';
  END IF;
END $$;

ALTER TABLE order_items
    ADD CONSTRAINT order_items_order_id_menu_item_id_name_key UNIQUE (order_id, menu_item_id, name);

DROP TABLE IF EXISTS voice_command_executions;
