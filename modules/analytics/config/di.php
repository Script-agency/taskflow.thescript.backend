<?php

declare(strict_types=1);

use core\application\port\IEventDispatcher as GlobalEventDispatcher;
use yii\di\Container;

$container = Yii::$container;

$globalDispatcher = Yii::$container->get(GlobalEventDispatcher::class);

// TODO: php-04, php-05
