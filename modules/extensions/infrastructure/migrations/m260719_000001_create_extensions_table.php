<?php

declare(strict_types=1);

namespace modules\extensions\infrastructure\migrations;

use yii\db\Migration;

class m260719_000001_create_extensions_table extends Migration
{
    public function safeUp(): void
    {
        $this->createTable('{{%ext_extension}}', [
            'id'                => $this->primaryKey()->unsigned(),
            'name'              => $this->string(128)->notNull()->unique(),
            'version'           => $this->string(32)->notNull(),
            'description'       => $this->text()->null(),
            'language'          => $this->string(16)->notNull(),
            'entrypoint'        => $this->string(256)->notNull(),
            'port'              => $this->integer()->unsigned()->notNull(),
            'contract_version'  => $this->string(16)->notNull(),
            'status'            => $this->string(16)->notNull()->defaultValue('inactive')
                ->check("status IN ('inactive','active','error')"),
            'endpoints_api'     => $this->string(512)->null(),
            'endpoints_health'  => $this->string(512)->null(),
            'endpoints_events'  => $this->string(512)->null(),
            'subscribed_events' => $this->json()->null(),
            'permissions'       => $this->json()->null(),
            'container_id'      => $this->string(128)->null(),
            'health_last_check' => $this->dateTime()->null(),
            'health_last_ok'    => $this->dateTime()->null(),
            'error_message'     => $this->text()->null(),
            'created_at'        => $this->dateTime()->notNull(),
            'updated_at'        => $this->dateTime()->notNull(),
        ]);

        $this->createIndex('idx-ext_extension-status', '{{%ext_extension}}', 'status');
        $this->createIndex('idx-ext_extension-name', '{{%ext_extension}}', 'name');
    }

    public function safeDown(): void
    {
        $this->dropTable('{{%ext_extension}}');
    }
}
