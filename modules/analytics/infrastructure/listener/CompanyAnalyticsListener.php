<?php

declare(strict_types=1);

namespace modules\analytics\infrastructure\listener;

use modules\analytics\infrastructure\queue\RedisEventPublisher;
use modules\analytics\infrastructure\persistence\ActionLogAR;
use modules\company\domain\event\CompanyCreatedEvent;
use modules\company\domain\event\CompanyMemberAddedEvent;
use modules\company\domain\event\CompanyMemberRemovedEvent;
use modules\company\domain\event\CompanyInvitationAcceptedEvent;

class CompanyAnalyticsListener
{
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

    public static function handleCompanyCreated(CompanyCreatedEvent $event): void
    {
        $metadata = [];

        $data = [
            'user_id' => $event->getOwnerId(),
            'action_type' => 'CompanyCreated',
            'entity_type' => 'Company',
            'entity_id' => $event->getAggregateId(),
            'project_id' => null,
            'board_id'   => null,
            'company_id' => $event->getAggregateId(),
            'metadata' => $metadata,
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleCompanyMemberAdded(CompanyMemberAddedEvent $event): void
    {
        $metadata = [];

        $data = [
            'user_id' => $event->getUserId(),
            'action_type' => 'CompanyMemberAdded',
            'entity_type' => 'Company',
            'entity_id' => $event->getAggregateId(),
            'project_id' => null,
            'board_id'   => null,
            'company_id' => $event->getAggregateId(),
            'metadata' => $metadata,
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleCompanyMemberRemoved(CompanyMemberRemovedEvent $event): void
    {
        $metadata = [];

        $data = [
            'user_id' => $event->getUserId(),
            'action_type' => 'CompanyMemberRemoved',
            'entity_type' => 'Company',
            'entity_id' => $event->getAggregateId(),
            'project_id' => null,
            'board_id'   => null,
            'company_id' => $event->getAggregateId(),
            'metadata' => $metadata,
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }

    public static function handleCompanyInvitationAccepted(CompanyInvitationAcceptedEvent $event): void
    {
        $metadata = [];

        $data = [
            'user_id' => $event->getUserId(),
            'action_type' => 'CompanyInvitationAccepted',
            'entity_type' => 'Company',
            'entity_id' => $event->getAggregateId(),
            'project_id' => null,
            'board_id'   => null,
            'company_id' => $event->getAggregateId(),
            'metadata' => $metadata,
            'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s'),
        ];

        self::saveToActionLogAndRedis($data);
    }
}
