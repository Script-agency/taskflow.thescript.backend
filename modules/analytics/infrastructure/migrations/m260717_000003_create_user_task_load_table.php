<?php

declare(strict_types=1);

namespace modules\analytics\infrastructure\migrations;

use yii\db\Migration;

/**
 * Handles the creation of table `{{%analytics_user_task_load}}`.
 */
class m260717_000003_create_user_task_load_table extends Migration
{
    /**
     * {@inheritdoc}
     */
    public function safeUp(): bool
    {
        $this->createTable('{{%analytics_user_task_load}}', [
            'id'              => $this->bigPrimaryKey()->unsigned(),
            'user_id'         => $this->bigInteger()->notNull(),
            'project_id'      => $this->integer()->null()->unsigned(),
            'date'            => $this->date()->notNull(),
            'total_tasks'     => $this->integer()->notNull()->unsigned(),
            'active_tasks'    => $this->integer()->notNull()->unsigned(),
            'completed_tasks' => $this->integer()->notNull()->unsigned(),
        ]);

        $this->createIndex('unique_user_project_date', '{{%analytics_user_task_load}}', ['user_id', 'project_id', 'date'], true);
        $this->createIndex('idx_task_load_user', '{{%analytics_user_task_load}}', ['user_id']);

        return true;
    }

    /**
     * {@inheritdoc}
     */
    public function safeDown(): bool
    {
        $this->dropTable('{{%analytics_user_task_load}}');

        return true;
    }
}
