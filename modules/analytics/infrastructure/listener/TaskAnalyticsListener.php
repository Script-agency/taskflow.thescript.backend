<?php

declare(strict_types=1);

namespace modules\analytics\infrastructure\listener;

use modules\analytics\infrastructure\queue\RedisEventPublisher;
use modules\analytics\infrastructure\persistence\ActionLogAR;
use modules\tasks\infrastructure\persistence\TaskAR;
use modules\projects\infrastructure\persistence\BoardAR;
use modules\projects\infrastructure\persistence\ProjectAR;
use modules\company\infrastructure\persistence\CompanyAR;
use modules\company\infrastructure\persistence\CompanyMemberAR;
use modules\tasks\domain\event\TaskCreatedEvent;
use modules\tasks\domain\event\TaskMovedToColumnEvent;
use modules\tasks\domain\event\TaskRestoredEvent;
use modules\tasks\domain\event\TaskAssignedEvent;
use modules\tasks\domain\event\TaskUpdatedEvent;
use modules\tasks\domain\event\TaskSoftDeletedEvent;
use modules\tasks\domain\event\CommentAddedEvent;
use modules\tasks\domain\event\CommentUpdatedEvent;
use modules\tasks\domain\event\StickerAttachedToTaskEvent;
use modules\tasks\domain\event\TimerStartedEvent;
use modules\tasks\domain\event\TimerStoppedEvent;
use modules\tasks\domain\event\IntervalLoggedEvent;

class TaskAnalyticsListener
{
    /**
     * Resolve [project_id, company_id, board_id] from a task id.
     * Company is resolved only for corporate projects, via the project
     * owner's membership in company_member (same rule as ProjectAccess::getUserCompanyId).
     *
     * @return array{project_id: ?int, company_id: ?int, board_id: ?int}
     */
    private static function resolveProjectAndCompany(int $taskId): array
    {
        static $cache = [];

        if (array_key_exists($taskId, $cache)) {
            return $cache[$taskId];
        }

        $empty = ['project_id' => null, 'company_id' => null, 'board_id' => null];

        try {
            $boardId = TaskAR::findOne($taskId)?->board_id;

            if ($boardId === null) {
                return $cache[$taskId] = $empty;
            }

            $projectId = BoardAR::findOne($boardId)?->project_id;
            $companyId = null;

            if ($projectId !== null) {
                $project = ProjectAR::findOne($projectId);

                if ($project !== null && $project->type === 'corporate') {
                    $companyId = CompanyMemberAR::find()
                        ->where(['user_id' => $project->owner_id])
                        ->orderBy(['joined_at' => SORT_ASC])
                        ->one()?->company_id;
                }
            }

            return $cache[$taskId] = ['project_id' => $projectId, 'company_id' => $companyId, 'board_id' => $boardId];
        } catch (\Throwable $e) {
            \Yii::error('unable to resolve project/company: ' . $e->getMessage(), 'resolveProjectAndCompany');
            return $cache[$taskId] = $empty;
        }
    }

    /**
     * @param array<string, mixed> $data
     */
    private static function saveToActionLogAndRedis(array $data): void
    {
        try {
            $log = new ActionLogAR();
            $log->user_id = $data['user_id'];
            $log->action_type = $data['action_type'];
            $log->entity_type = $data['entity_type'];
            $log->entity_id = $data['entity_id'];
            $log->project_id = $data['project_id'];
            $log->board_id = $data['board_id'];
            $log->company_id = $data['company_id'];
            $log->metadata = $data['metadata'];
            $log->created_at = $data['created_at'];

            if (!$log->save()) {
                \Yii::error('unable to save action log active record', 'saveToActionLogAndRedis');
                return;
            }

            $data['action_log_id'] = $log->id;

            $publisher = new RedisEventPublisher(\Yii::$container->get(\Redis::class));

            if (!$publisher->publish($data)) {
                \Yii::error('unable to send action log to redis', 'saveToActionLogAndRedis');
                return;
            }
        } catch (\Throwable $e) {
            \Yii::error('unable to send action log to redis: ' . $e->getMessage(), 'saveToActionLogAndRedis');
            return;
        }
    }

    public static function handleTaskCreated(TaskCreatedEvent $event): void
    {
        $resolved = self::resolveProjectAndCompany($event->getAggregateId());

        $metadata = [
            'column_id' => $event->getColumnId(),
        ];

        $data = [
            'user_id' => $event->getCreatedBy(),
            'action_type' => 'TaskCreated',
            'entity_type' => 'Task',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $resolved['project_id'],
            'board_id'   => $resolved['board_id'],
            'company_id' => $resolved['company_id'],
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleTaskMovedToColumn(TaskMovedToColumnEvent $event): void
    {
        $resolved = self::resolveProjectAndCompany($event->getAggregateId());

        $metadata = [
            'oldColumnId' => $event->getOldColumnId(),
            'newColumnId' => $event->getNewColumnId(),
        ];

        $data = [
            'user_id' => $event->getMovedBy() ?? 0,
            'action_type' => 'TaskMovedToColumn',
            'entity_type' => 'Task',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $resolved['project_id'],
            'board_id'   => $resolved['board_id'],
            'company_id' => $resolved['company_id'],
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleTaskRestored(TaskRestoredEvent $event): void
    {
        $resolved = self::resolveProjectAndCompany($event->getAggregateId());

        $metadata = [];

        $data = [
            'user_id' => $event->getRestoredBy(),
            'action_type' => 'TaskRestored',
            'entity_type' => 'Task',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $resolved['project_id'],
            'board_id'   => $resolved['board_id'],
            'company_id' => $resolved['company_id'],
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleTaskAssigned(TaskAssignedEvent $event): void
    {
        $resolved = self::resolveProjectAndCompany($event->getAggregateId());

        $metadata = [
            'assignedTo' => $event->getNewAssigneeId(),
        ];

        $data = [
            'user_id' => $event->getAssignedBy(),
            'action_type' => 'TaskAssigned',
            'entity_type' => 'Task',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $resolved['project_id'],
            'board_id'   => $resolved['board_id'],
            'company_id' => $resolved['company_id'],
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleTaskUpdated(TaskUpdatedEvent $event): void
    {
        $resolved = self::resolveProjectAndCompany($event->getAggregateId());

        $metadata = [
            'fields' => $event->getChangedFields(),
        ];

        $data = [
            'user_id' => $event->getUpdatedBy(),
            'action_type' => 'TaskUpdated',
            'entity_type' => 'Task',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $resolved['project_id'],
            'board_id'   => $resolved['board_id'],
            'company_id' => $resolved['company_id'],
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleTaskSoftDeleted(TaskSoftDeletedEvent $event): void
    {
        $resolved = self::resolveProjectAndCompany($event->getAggregateId());

        $metadata = [];

        $data = [
            'user_id' => $event->getDeletedBy(),
            'action_type' => 'TaskSoftDeleted',
            'entity_type' => 'Task',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $resolved['project_id'],
            'board_id'   => $resolved['board_id'],
            'company_id' => $resolved['company_id'],
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleCommentAdded(CommentAddedEvent $event): void
    {
        $resolved = self::resolveProjectAndCompany($event->getAggregateId());

        $metadata = [
            'commentId' => $event->getCommentId(),
        ];

        $data = [
            'user_id' => $event->getUserId(),
            'action_type' => 'CommentAdded',
            'entity_type' => 'Task',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $resolved['project_id'],
            'board_id'   => $resolved['board_id'],
            'company_id' => $resolved['company_id'],
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleCommentUpdated(CommentUpdatedEvent $event): void
    {
        $resolved = self::resolveProjectAndCompany($event->getAggregateId());

        $metadata = [
            'commentId' => $event->getCommentId(),
        ];

        $data = [
            'user_id' => $event->getUserId(),
            'action_type' => 'CommentUpdated',
            'entity_type' => 'Task',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $resolved['project_id'],
            'board_id'   => $resolved['board_id'],
            'company_id' => $resolved['company_id'],
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleStickerAttachedToTask(StickerAttachedToTaskEvent $event): void
    {
        $resolved = self::resolveProjectAndCompany($event->getAggregateId());

        $metadata = [
            'stickerId' => $event->getStickerId(),
        ];

        $data = [
            'user_id' => $event->getAttachedBy(),
            'action_type' => 'StickerAttachedToTask',
            'entity_type' => 'Task',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $resolved['project_id'],
            'board_id'   => $resolved['board_id'],
            'company_id' => $resolved['company_id'],
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleTimerStarted(TimerStartedEvent $event): void
    {
        $resolved = self::resolveProjectAndCompany($event->getAggregateId());

        $metadata = [
            'intervalId' => $event->getIntervalId(),
            'startedAt' => $event->getStartedAt(),
        ];

        $data = [
            'user_id' => $event->getUserId(),
            'action_type' => 'TimerStarted',
            'entity_type' => 'Task',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $resolved['project_id'],
            'board_id'   => $resolved['board_id'],
            'company_id' => $resolved['company_id'],
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleTimerStopped(TimerStoppedEvent $event): void
    {
        $resolved = self::resolveProjectAndCompany($event->getAggregateId());

        $metadata = [
            'intervalId' => $event->getIntervalId(),
            'startedAt' => $event->getStartedAt(),
            'stoppedAt' => $event->getStoppedAt(),
            'duration' => $event->getDuration(),
            'comment' => $event->getComment(),
        ];

        $data = [
            'user_id' => $event->getUserId(),
            'action_type' => 'TimerStopped',
            'entity_type' => 'Task',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $resolved['project_id'],
            'board_id'   => $resolved['board_id'],
            'company_id' => $resolved['company_id'],
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleIntervalLogged(IntervalLoggedEvent $event): void
    {
        $resolved = self::resolveProjectAndCompany($event->getAggregateId());

        $metadata = [
            'intervalId' => $event->getIntervalId(),
            'startedAt' => $event->getStartedAt(),
            'stoppedAt' => $event->getStoppedAt(),
            'duration' => $event->getDuration(),
            'comment' => $event->getComment(),
        ];

        $data = [
            'user_id' => $event->getUserId(),
            'action_type' => 'IntervalLogged',
            'entity_type' => 'Task',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $resolved['project_id'],
            'board_id'   => $resolved['board_id'],
            'company_id' => $resolved['company_id'],
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }
}
