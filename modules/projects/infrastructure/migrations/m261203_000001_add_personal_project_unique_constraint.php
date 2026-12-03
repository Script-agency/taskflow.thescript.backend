<?php

declare(strict_types=1);

namespace modules\projects\infrastructure\migrations;

use yii\db\Migration;

/**
 * Добавляет гарантию на уровне базы данных, что пользователь может иметь не более одного личного проекта.
 *
 * MySQL не поддерживает partial (filtered) unique indexes, поэтому используем
 * виртуальную генерируемую колонку, которая содержит owner_id только при type='personal'
 * (иначе NULL), и ставим UNIQUE-индекс на неё. MySQL игнорирует NULL-ы в unique-constraints,
 * поэтому ограничение срабатывает только для personal-проектов.
 *
 * Также удаляет дублирующиеся личные проекты (с каскадной очисткой связанных данных),
 * оставляя самый старый для каждого owner_id.
 */
class m261203_000001_add_personal_project_unique_constraint extends Migration
{
    public function safeUp(): void
    {
        // 1. Находим ID дублирующихся personal-проектов (все, кроме самого старого на owner_id)
        $duplicateIds = $this->db->createCommand('
            SELECT p1.id FROM {{%project}} p1
            INNER JOIN {{%project}} p2
                ON p1.owner_id = p2.owner_id
                AND p1.type = \'personal\'
                AND p2.type = \'personal\'
                AND p1.id > p2.id
        ')->queryColumn();

        if (!empty($duplicateIds)) {
            $ids = implode(',', array_map('intval', $duplicateIds));

            // 2. Удаляем связанные данные в порядке FK-зависимостей.
            //    Порядок важен: нельзя удалить parent, пока на него ссылаются child-записи.
            //    Для таблиц с CASCADE (task_comments, task_time_intervals, task_daily_time_summary)
            //    достаточно удалить родительскую запись — каскад сработает сам.

            // project_role_permissions → role_id → project_roles (CASCADE)
            $this->execute("DELETE FROM {{%project_role_permissions}}
                WHERE role_id IN (SELECT id FROM {{%project_roles}} WHERE project_id IN ($ids))");

            // project_user_permissions → (project_id, user_id) → project_user (CASCADE)
            $this->execute("DELETE FROM {{%project_user_permissions}}
                WHERE project_id IN ($ids)");

            // task_sticker_map — без FK к tasks, чистим явно
            $this->execute("DELETE FROM {{%task_sticker_map}}
                WHERE task_id IN (SELECT id FROM {{%tasks}} WHERE board_id IN (SELECT id FROM {{%board}} WHERE project_id IN ($ids)))");

            // tasks → column_id → board_columns (RESTRICT) — удаляем tasks первыми,
            // task_comments, task_time_intervals, task_daily_time_summary удалятся CASCADE
            $this->execute("DELETE FROM {{%tasks}}
                WHERE board_id IN (SELECT id FROM {{%board}} WHERE project_id IN ($ids))");

            // board_columns → board_id — board_id без FK, удаляем после tasks
            $this->execute("DELETE FROM {{%board_columns}}
                WHERE board_id IN (SELECT id FROM {{%board}} WHERE project_id IN ($ids))");

            // project_user → role_id → project_roles (RESTRICT) — удаляем перед project_roles
            $this->execute("DELETE FROM {{%project_user}}
                WHERE project_id IN ($ids)");

            // project_roles → project_id → project (CASCADE) — удаляем перед board из-за project_user.role_id (RESTRICT)
            $this->execute("DELETE FROM {{%project_roles}}
                WHERE project_id IN ($ids)");

            // board → project_id → project (CASCADE)
            $this->execute("DELETE FROM {{%board}}
                WHERE project_id IN ($ids)");

            // project_invitation → project_id → project (CASCADE)
            $this->execute("DELETE FROM {{%project_invitation}}
                WHERE project_id IN ($ids)");

            // 3. Удаляем сами дублирующиеся проекты
            $this->execute("DELETE FROM {{%project}}
                WHERE id IN ($ids)");
        }

        // 4. Добавляем виртуальную генерируемую колонку: owner_id для personal, NULL для остальных
        $this->execute('
            ALTER TABLE {{%project}}
            ADD COLUMN personal_owner_id int AS (
                CASE WHEN `type` = \'personal\' THEN `owner_id` ELSE NULL END
            ) VIRTUAL
        ');

        // 5. Уникальный индекс на виртуальной колонке — NULL-ы игнорируются,
        //    поэтому ограничение срабатывает только для personal-проектов
        $this->createIndex(
            'idx-project-personal-owner',
            '{{%project}}',
            'personal_owner_id',
            true,
        );
    }

    public function safeDown(): void
    {
        $this->dropIndex('idx-project-personal-owner', '{{%project}}');
        $this->execute('ALTER TABLE {{%project}} DROP COLUMN personal_owner_id');
    }
}
