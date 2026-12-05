<?php

declare(strict_types=1);

namespace modules\analytics\infrastructure\migrations;

use yii\db\Migration;

/**
 * Handles the creation of table `{{%analytics_action_log}}`.
 */
class m260717_000001_create_action_log_table extends Migration
{
    /**
     * {@inheritdoc}
     */
    public function safeUp(): bool
    {
        $this->createTable('{{%analytics_action_log}}', [
            'id'          => $this->bigPrimaryKey()->unsigned(),
            'user_id'     => $this->bigInteger()->notNull(),
            'action_type' => $this->string(64)->notNull(),
            'entity_type' => $this->string(64)->notNull(),
            'entity_id'   => $this->integer()->notNull()->unsigned(),
            'project_id'  => $this->integer()->unsigned(),
            'board_id'    => $this->integer()->unsigned(),
            'company_id'  => $this->integer()->unsigned(),
            'metadata'    => $this->json()->null(),
            'created_at'  => $this->dateTime()->notNull(),
        ]);

        $this->createIndex('idx_action_log_user_created', '{{%analytics_action_log}}', ['user_id', 'created_at']);
        $this->createIndex('idx_action_log_project_created', '{{%analytics_action_log}}', ['project_id', 'created_at']);
        $this->createIndex('idx_action_log_company_created', '{{%analytics_action_log}}', ['company_id', 'created_at']);
        $this->createIndex('idx_action_log_action_type', '{{%analytics_action_log}}', ['action_type']);

        return true;
    }

    /**
     * {@inheritdoc}
     */
    public function safeDown(): bool
    {
        $this->dropTable('{{%analytics_action_log}}');

        return true;
    }
}
