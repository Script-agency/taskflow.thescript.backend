<?php

declare(strict_types=1);

namespace modules\analytics;

use yii\base\Module as BaseModule;

class Module extends BaseModule
{
    public function bootstrap($app): void
    {
        parent::bootstrap($app);
        $globalDispatcher = Yii::$container->get(\core\application\port\IEventDispatcher::class);
        // TODO: php-04, php-05
    }
}
