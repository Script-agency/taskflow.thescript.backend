<?php

declare(strict_types=1);

namespace modules\analytics\infrastructure\migrations;

use yii\db\Migration;

/**
 * Handles the creation of table `{{{%analytics_summary}}`.
 */
class m260717_000005_create_analytics_summary_table extends Migration
{
    /**
     * {@inheritdoc}
     */
    public function safeUp(): bool
    {
        $this->createTable('{{%analytics_summary}}', [
            'id'            => $this->bigPrimaryKey()->unsigned(),
            'scope_type'    => $this->string(32)->notNull(),
            'scope_id'      => $this->integer()->notNull()->unsigned(),
            'metric_key'    => $this->string(64)->notNull(),
            'metric_value'  => $this->decimal(16, 4)->notNull(),
            'period_start'  => $this->date()->null(),
            'period_end'    => $this->date()->null(),
            'calculated_at' => $this->dateTime()->notNull(),
        ]);

        $this->createIndex('unique_summary', '{{%analytics_summary}}', ['scope_type', 'scope_id', 'metric_key', 'period_start', 'period_end'], true);

        return true;
    }

    /**
     * {@inheritdoc}
     */
    public function safeDown(): bool
    {
        $this->dropTable('{{%analytics_summary}}');

        return true;
    }
}
