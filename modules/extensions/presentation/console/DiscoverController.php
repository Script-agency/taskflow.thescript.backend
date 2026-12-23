<?php

declare(strict_types=1);

namespace modules\extensions\presentation\console;

use modules\extensions\application\service\ExtensionCommandService;
use modules\extensions\domain\service\IExtensionDiscovery;
use Throwable;
use yii\console\Controller;
use yii\console\ExitCode;
use Yii;

class DiscoverController extends Controller
{
    public function actionRun(): int
    {
        $service = Yii::$container->get(ExtensionCommandService::class);
        $ok = 0;
        $failed = 0;
        foreach (Yii::$container->get(IExtensionDiscovery::class)->directories() as $directory) {
            try {
                $dto = $service->register($directory);
                $this->stdout("OK     {$dto->name} {$dto->version}\n");
                $ok++;
            } catch (Throwable $e) {
                $this->stderr("ERROR  {$directory}: {$e->getMessage()}\n");
                $failed++;
            }
        }
        $this->stdout("Успешно: {$ok}, ошибок: {$failed}\n");

        return $failed === 0 ? ExitCode::OK : ExitCode::DATAERR;
    }
}
