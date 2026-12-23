<?php

declare(strict_types=1);

namespace modules\extensions;

use yii\base\Application;
use yii\base\BootstrapInterface;
use yii\base\Module as BaseModule;

class Module extends BaseModule implements BootstrapInterface
{
    /**
     * Инициализация подписок модуля на события.
     *
     * @param Application $app
     */
    public function bootstrap($app): void
    {
        // Подписки добавляются здесь по мере появления событий и слушателей.
    }
}
