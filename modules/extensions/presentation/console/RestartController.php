<?php

declare(strict_types=1);

namespace modules\extensions\presentation\console;

class RestartController extends ControlController
{
    public function actionRun(): int
    {
        return $this->control('restart');
    }
}
