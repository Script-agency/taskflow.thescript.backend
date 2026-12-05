<?php

declare(strict_types=1);

namespace modules\analytics\infrastructure\migrations;

use yii\db\Migration;

/**
 * Handles the creation of table `{{%analytics_task_dwell_time}}`.
 */
class m260717_000002_create_task_dwell_time_table extends Migration
{
    /**
     * {@inheritdoc}
     */
    public function safeUp(): bool
    {
        $this->createTable('{{%analytics_task_dwell_time}}', [
            'id'            => $this->bigPrimaryKey()->unsigned(),
            'task_id'       => $this->integer()->notNull()->unsigned(),
            'column_id'     => $this->integer()->notNull()->unsigned(),
            'project_id'    => $this->integer()->notNull()->unsigned(),
            'board_id'      => $this->integer()->notNull()->unsigned(),
            'entered_at'    => $this->dateTime()->notNull(),
            'left_at'       => $this->dateTime()->null(),
            'dwell_seconds' => $this->integer()->null()->unsigned(),
            'user_id'       => $this->bigInteger()->null(),
        ]);

        $this->createIndex('idx_dwell_task', '{{%analytics_task_dwell_time}}', ['task_id']);
        $this->createIndex('idx_dwell_column_entered', '{{%analytics_task_dwell_time}}', ['column_id', 'entered_at']);

        return true;
    }

    /**
     * {@inheritdoc}
     */
    public function safeDown(): bool
    {
        $this->dropTable('{{%analytics_task_dwell_time}}');

        return true;
    }
}
