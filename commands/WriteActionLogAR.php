<?php

declare(strict_types=1);

namespace app\commands;

use Throwable;
use yii\console\Controller;
use yii\console\ExitCode;
use yii\helpers\Console;
use modules\analytics\infrastructure\persistence\ActionLogAR;
use modules\analytics\infrastructure\queue\RedisEventPublisher;

class WriteActionLogAR extends Controller
{
    public function __construct($id, $module, $config = [])
    {
        parent::__construct($id, $module, $config);
    }

    public function actionIndex(): int
    {
        $redis = \Yii::$container->get(\Redis::class);
        $publisher = new RedisEventPublisher($redis);

        $log = new ActionLogAR();
        $log->user_id = 0;
        $log->action_type = "testaction";
        $log->entity_type = "testentity";
        $log->entity_id = 0;
        $log->project_id = 0;
        $log->board_id = 0;
        $log->company_id = 0;
        $log->metadata = json_encode(["test" => "test"]);
        $log->created_at = date('Y-m-d H:i:s');

        if (!$log->save()) {
            $this->stderr(json_encode($log->errors, JSON_UNESCAPED_UNICODE) . PHP_EOL);
            return ExitCode::UNSPECIFIED_ERROR;
        }

        $eventData = [
            'action_log_id' => $log->id,
            'event_type' => $log->action_type,
            'entity_type' => $log->entity_type,
            'entity_id' => $log->entity_id,
            'user_id' => $log->user_id,
            'project_id' => $log->project_id,
            'board_id' => $log->board_id,
            'company_id' => $log->company_id,
            'payload' => json_encode(["test" => "test"]),
            'occurred_at' => date('Y-m-d H:i:s'),
        ];

        if (!$publisher->publish($eventData)) {
            $this->stderr("Не удалось запихнуть инфу в редис\n");
            return ExitCode::UNSPECIFIED_ERROR;
        }

        $this->stdout("Запись создана, id: {$log->id}\n");

        $log->delete();

        return ExitCode::OK;
    }
}
