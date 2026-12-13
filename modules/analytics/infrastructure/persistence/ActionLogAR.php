<?php

declare(strict_types=1);

namespace modules\analytics\infrastructure\persistence;

use yii\db\ActiveRecord;

/**
 * @property int $id
 * @property int $user_id
 * @property string $action_type
 * @property string $entity_type
 * @property int $entity_id
 * @property int|null $project_id
 * @property int|null $board_id
 * @property int|null $company_id
 * @property string|null $metadata
 * @property string $created_at
 */
class ActionLogAR extends ActiveRecord
{
    public static function tableName(): string
    {
        return '{{%analytics_action_log}}';
    }
}
