<?php

declare(strict_types=1);

namespace modules\tasks\infrastructure\migrations;

use yii\db\Migration;

class m260316_152704_add_type_to_task_time_intervals extends Migration
{
    /**
     * {@inheritdoc}
     */
    public function safeUp()
    {
        $this->addColumn('{{%task_time_intervals}}', 'type', "VARCHAR(32) NOT NULL DEFAULT 'plan' CHECK (type IN ('timer','plan'))");
        $this->createIndex('idx-task_time_intervals-type', '{{%task_time_intervals}}', 'type');
    }

    /**
     * {@inheritdoc}
     */
    public function safeDown()
    {
        $this->dropColumn('{{%task_time_intervals}}', 'type');
    }
}
