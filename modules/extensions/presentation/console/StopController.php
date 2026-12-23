<?php

declare(strict_types=1);

namespace modules\extensions\presentation\console;

class StopController extends ControlController
{
    public function actionRun(): int
    {
        return $this->control('stop');
    }
}
