<?php

declare(strict_types=1);

namespace core\infrastructure\migrations;

use yii\db\Migration;

/**
 * Замена MySQL "ON UPDATE CURRENT_TIMESTAMP" для PostgreSQL.
 */
class m261231_000001_add_updated_at_triggers extends Migration
{
    public function safeUp(): void
    {
        $this->execute(<<<'SQL'
            CREATE OR REPLACE FUNCTION set_updated_at() RETURNS trigger AS $$
            BEGIN
                IF NEW::text IS DISTINCT FROM OLD::text AND NEW.updated_at IS NOT DISTINCT FROM OLD.updated_at THEN
                    NEW.updated_at = CURRENT_TIMESTAMP;
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
            SQL);
        $this->execute(<<<'SQL'
            DO $$
            DECLARE t text;
            BEGIN
                FOR t IN SELECT c.table_name FROM information_schema.columns c
                    JOIN information_schema.tables i USING (table_schema, table_name)
                    WHERE c.table_schema = current_schema() AND c.column_name = 'updated_at'
                        AND c.data_type LIKE 'timestamp%' AND i.table_type = 'BASE TABLE'
                LOOP
                    EXECUTE format('CREATE TRIGGER trg_set_updated_at BEFORE UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION set_updated_at()', t);
                END LOOP;
            END $$
            SQL);
    }

    public function safeDown(): void
    {
        $this->execute('DROP FUNCTION IF EXISTS set_updated_at() CASCADE');
    }
}
