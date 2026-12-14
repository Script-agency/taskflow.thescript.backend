<?php

declare(strict_types=1);

namespace modules\analytics\infrastructure\listener;

use modules\analytics\infrastructure\queue\RedisEventPublisher;
use modules\analytics\infrastructure\persistence\ActionLogAR;
use modules\projects\domain\event\ProjectCreatedEvent;
use modules\projects\domain\event\ProjectMemberAddedEvent;
use modules\projects\domain\event\ProjectMemberRemovedEvent;
use modules\projects\domain\event\BoardCreatedEvent;
use modules\projects\domain\event\InvitationAcceptedEvent;

class ProjectAnalyticsListener
{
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

    public static function handleProjectCreated(ProjectCreatedEvent $event): void
    {
        $metadata = [];

        $data = [
            'user_id' => $event->getOwnerId(),
            'action_type' => 'ProjectCreated',
            'entity_type' => 'Project',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $event->getAggregateId(),
            'board_id'   => null,
            'company_id' => null,
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleProjectMemberAdded(ProjectMemberAddedEvent $event): void
    {
        $metadata = [
            'user_id' => $event->getUserId(),
            'role' => $event->getRole(),
        ];

        $data = [
            'user_id' => $event->getAddedBy(),
            'action_type' => 'ProjectMemberAdded',
            'entity_type' => 'Project',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $event->getAggregateId(),
            'board_id'   => null,
            'company_id' => null,
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleProjectMemberRemoved(ProjectMemberRemovedEvent $event): void
    {
        $metadata = [
            'user_id' => $event->getUserId(),
        ];

        $data = [
            'user_id' => $event->getRemovedBy(),
            'action_type' => 'ProjectMemberRemoved',
            'entity_type' => 'Project',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $event->getAggregateId(),
            'board_id'   => null,
            'company_id' => null,
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleBoardCreated(BoardCreatedEvent $event): void
    {
        $metadata = [];

        $data = [
            'user_id' => $event->getcreatedBy(),
            'action_type' => 'BoardCreated',
            'entity_type' => 'Board',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $event->getProjectId(),
            'board_id'   => $event->getAggregateId(),
            'company_id' => null,
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleInvitationAccepted(InvitationAcceptedEvent $event): void
    {
        $metadata = [];

        $data = [
            'user_id' => $event->getUserId(),
            'action_type' => 'InvitationAccepted',
            'entity_type' => 'Invitation',
            'entity_id' => $event->getAggregateId(),
            'project_id' => $event->getProjectId(),
            'board_id'   => null,
            'company_id' => null,
            'metadata' => json_encode($metadata),
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }
}
