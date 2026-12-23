<?php

declare(strict_types=1);

namespace modules\extensions\infrastructure\persistence;

use yii\db\ActiveRecord;

/**
 * @property int $id
 * @property string $name
 * @property string $version
 * @property string|null $description
 * @property string $language
 * @property string $entrypoint
 * @property int $port
 * @property string $contract_version
 * @property string $status
 * @property string|null $endpoints_api
 * @property string|null $endpoints_health
 * @property string|null $endpoints_events
 * @property string[]|null $subscribed_events
 * @property array<string, bool>|null $permissions
 * @property string|null $container_id
 * @property string|null $health_last_check
 * @property string|null $health_last_ok
 * @property string|null $error_message
 * @property string $created_at
 * @property string $updated_at
 */
class ExtensionAR extends ActiveRecord
{
    public static function tableName(): string
    {
        return '{{%ext_extension}}';
    }
}
