<?php

declare(strict_types=1);

namespace modules\extensions\presentation\console;

use modules\extensions\application\dto\ExtensionStatusDto;
use modules\extensions\domain\repository\IExtensionRepository;
use yii\console\ExitCode;
use Yii;

class StatusController extends NamedController
{
    public function actionRun(): int
    {
        $extension = Yii::$container->get(IExtensionRepository::class)->findByName($this->name);
        if ($extension === null) {
            $this->stderr("Расширение '{$this->name}' не найдено.\n");

            return ExitCode::DATAERR;
        }
        foreach (get_object_vars(ExtensionStatusDto::fromEntity($extension)) as $field => $value) {
            $this->stdout(str_pad($field, 18) . ($value ?? '-') . "\n");
        }

        return ExitCode::OK;
    }
}
