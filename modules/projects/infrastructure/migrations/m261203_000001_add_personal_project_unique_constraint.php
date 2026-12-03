<?php

declare(strict_types=1);

namespace modules\projects\infrastructure\migrations;

use yii\db\Migration;

/**
 * Добавляет гарантию на уровне базы данных, что пользователь может иметь не более одного личного проекта.
 * мы используем виртуально сгенерированный столбец, который содержит owner_id только при type='личный'.
 * Также удаляет существующие дублирующиеся личные проекты, сохраняя самые старые.
 */
class m261203_000001_add_personal_project_unique_constraint extends Migration
{
    public function safeUp(): void
    {
        $this->execute('
            DELETE p1 FROM {{%project}} p1
            INNER JOIN {{%project}} p2
                ON p1.owner_id = p2.owner_id
                AND p1.type = \'personal\'
                AND p2.type = \'personal\'
                AND p1.id > p2.id
        ');

        $this->execute('
            ALTER TABLE {{%project}}
            ADD COLUMN personal_owner_id int AS (
                CASE WHEN `type` = \'personal\' THEN `owner_id` ELSE NULL END
            ) VIRTUAL
        ');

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
