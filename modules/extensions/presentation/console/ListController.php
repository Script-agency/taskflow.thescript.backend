<?php

declare(strict_types=1);

namespace modules\extensions\presentation\console;

use modules\extensions\domain\repository\IExtensionRepository;
use yii\console\ExitCode;
use Yii;
use yii\console\Controller;
use yii\console\widgets\Table;

class ListController extends Controller
{
    public function actionIndex(): int
    {
        $repository = Yii::$container->get(IExtensionRepository::class);
        $rows = [];
        foreach ($repository->findPage(1, max(1, $repository->count())) as $e) {
            $rows[] = [$e->name, $e->version, $e->language, (string)$e->port, $e->status->value];
        }
        if ($rows === []) {
            $this->stdout("Расширения не зарегистрированы.\n");

            return ExitCode::OK;
        }
        $this->stdout(Table::widget(['headers' => ['name', 'version', 'language', 'port', 'status'], 'rows' => $rows]));

        return ExitCode::OK;
    }
}
