<?php

declare(strict_types=1);

namespace modules\extensions\presentation\console;

use yii\base\InlineAction;
use yii\console\Controller;

/**
 * Поддержка формы extensions/<команда>/<name>.
 */
abstract class NamedController extends Controller
{
    protected string $name = '';

    public function createAction($id)
    {
        if ($id === '') {
            $this->stderr("Укажите имя расширения.\n");

            return null;
        }
        $this->name = $id;

        return new InlineAction($id, $this, 'actionRun');
    }

    abstract public function actionRun(): int;
}
