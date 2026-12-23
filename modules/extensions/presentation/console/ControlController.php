<?php

declare(strict_types=1);

namespace modules\extensions\presentation\console;

use modules\extensions\domain\service\IExtensionRuntime;
use modules\extensions\domain\valueObject\ExtensionStatus;
use RuntimeException;
use modules\extensions\domain\repository\IExtensionRepository;
use yii\console\ExitCode;
use Yii;

abstract class ControlController extends NamedController
{
    /**
     * @param 'start'|'stop'|'restart' $operation
     */
    protected function control(string $operation): int
    {
        $repository = Yii::$container->get(IExtensionRepository::class);
        if ($repository->findByName($this->name) === null) {
            $this->stderr("Расширение '{$this->name}' не найдено.\n");

            return ExitCode::DATAERR;
        }
        try {
            Yii::$container->get(IExtensionRuntime::class)->control($this->name, $operation);
        } catch (RuntimeException $e) {
            $repository->updateStatus($this->name, ExtensionStatus::Error, $e->getMessage());
            $this->stderr($e->getMessage() . "\n");

            return ExitCode::UNSPECIFIED_ERROR;
        }
        $status = $operation === 'stop' ? ExtensionStatus::Inactive : ExtensionStatus::Active;
        $repository->updateStatus($this->name, $status);
        $this->stdout("{$this->name}: {$status->value}\n");

        return ExitCode::OK;
    }
}
