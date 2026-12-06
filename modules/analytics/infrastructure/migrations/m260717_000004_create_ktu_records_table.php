<?php

declare(strict_types=1);

namespace modules\analytics\infrastructure\migrations;

use yii\db\Migration;

/**
 * Handles the creation of table `{{%analytics_ktu_records}}`.
 */
class m260717_000004_create_ktu_records_table extends Migration
{
    /**
     * {@inheritdoc}
     */
    public function safeUp(): bool
    {
        $this->createTable('{{%analytics_ktu_records}}', [
            'id'            => $this->bigPrimaryKey()->unsigned(),
            'user_id'       => $this->bigInteger()->notNull(),
            'project_id'    => $this->integer()->notNull()->unsigned(),
            'period_start'  => $this->date()->notNull(),
            'period_end'    => $this->date()->notNull(),
            'user_sp_sum'   => $this->decimal(12, 2)->notNull(),
            'total_sp_sum'  => $this->decimal(12, 2)->notNull(),
            'ktu_value'     => $this->decimal(5, 2)->notNull(),
            'calculated_at' => $this->dateTime()->notNull(),
        ]);

        $this->createIndex('unique_ktu_period', '{{%analytics_ktu_records}}', ['user_id', 'project_id', 'period_start', 'period_end'], true);
        $this->createIndex('idx_ktu_project_period', '{{%analytics_ktu_records}}', ['project_id', 'period_start']);

        return true;
    }

    /**
     * {@inheritdoc}
     */
    public function safeDown(): bool
    {
        $this->dropTable('{{%analytics_ktu_records}}');

        return true;
    }
}
