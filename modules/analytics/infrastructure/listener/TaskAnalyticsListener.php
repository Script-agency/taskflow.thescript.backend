<?php

declare(strict_types=1);

namespace modules\analytics\infrastructure\listener;

use modules\analytics\infrastructure\queue\RedisEventPublisher;
use modules\analytics\infrastructure\persistence\ActionLogAR;
use modules\tasks\domain\event\TaskCreatedEvent;
use modules\tasks\domain\event\TaskMovedToColumnEvent;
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
	private static function saveToActionLogAndRedis(array $data): void
	{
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
	}

	public static function handleTaskCreated(TaskCreatedEvent $event): void
	{
		$metadata = [];

		$data = [
			'user_id' => $event->getCreatedBy(),
			'action_type' => 'TaskCreated',
			'entity_type' => 'Task',
			'entity_id' => $event->getAggregateId(),
			'project_id' => null,
			'board_id' => null,
			'company_id' => null,
			'metadata' => json_encode($metadata),
			'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s')
		];

		$this->saveToActionLogAndRedis($data);
	}

	public static function handleTaskMovedToColumn(TaskMovedToColumnEvent $event): void
	{
		$metadata = [
			'oldColumnId' => $event->getOldColumnId(),
			'newColumnId' => $event->getNewColumnId()
		];

		$data = [
			'user_id' => $event->getMovedBy() ?? 0,
			'action_type' => 'TaskMovedToColumn',
			'entity_type' => 'Task',
			'entity_id' => $event->getAggregateId(),
			'project_id' => null,
			'board_id' => null,
			'company_id' => null,
			'metadata' => json_encode($metadata),
			'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s')
		];

		$this->saveToActionLogAndRedis($data);
	}

	public static function handleTaskAssigned(TaskAssignedEvent $event): void
	{
		$metadata = [
			'assignedTo' => $event->getNewAssigneeId()
		];

		$data = [
			'user_id' => $event->getAssignedBy(),
			'action_type' => 'TaskAssigned',
			'entity_type' => 'Task',
			'entity_id' => $event->getAggregateId(),
			'project_id' => null,
			'board_id' => null,
			'company_id' => null,
			'metadata' => json_encode($metadata),
			'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s')
		];

		$this->saveToActionLogAndRedis($data);
	}

	public static function handleTaskUpdated(TaskUpdatedEvent $event): void
	{
		$metadata = [
			'fields' => $event->getChangedFields()
		];

		$data = [
			'user_id' => $event->getUpdatedBy(),
			'action_type' => 'TaskUpdated',
			'entity_type' => 'Task',
			'entity_id' => $event->getAggregateId(),
			'project_id' => null,
			'board_id' => null,
			'company_id' => null,
			'metadata' => json_encode($metadata),
			'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s')
		];

		$this->saveToActionLogAndRedis($data);
	}

	public static function handleTaskSoftDeleted(TaskSoftDeletedEvent $event): void
	{
		$metadata = [];

		$data = [
			'user_id' => $event->getDeletedBy(),
			'action_type' => 'TaskSoftDeleted',
			'entity_type' => 'Task',
			'entity_id' => $event->getAggregateId(),
			'project_id' => null,
			'board_id' => null,
			'company_id' => null,
			'metadata' => json_encode($metadata),
			'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s')
		];

		$this->saveToActionLogAndRedis($data);
	}

	public static function handleCommentAdded(CommentAddedEvent $event): void
	{
		$metadata = [
			'commentId' => $event->getCommentId()
		];

		$data = [
			'user_id' => $event->getUserId(),
			'action_type' => 'CommentAdded',
			'entity_type' => 'Task',
			'entity_id' => $event->getAggregateId(),
			'project_id' => null,
			'board_id' => null,
			'company_id' => null,
			'metadata' => json_encode($metadata),
			'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s')
		];

		$this->saveToActionLogAndRedis($data);
	}

	public static function handleCommentUpdated(CommentUpdatedEvent $event): void
	{
		$metadata = [
			'commentId' => $event->getCommentId()
		];

		$data = [
			'user_id' => $event->getUserId(),
			'action_type' => 'CommentUpdated',
			'entity_type' => 'Task',
			'entity_id' => $event->getAggregateId(),
			'project_id' => null,
			'board_id' => null,
			'company_id' => null,
			'metadata' => json_encode($metadata),
			'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s')
		];

		$this->saveToActionLogAndRedis($data);
	}

	public static function handleStickerAttachedToTask(StickerAttachedToTaskEvent $event): void
	{
		$metadata = [
			'stickerId' => $event->getStickerId()
		];

		$data = [
			'user_id' => $event->getAttachedBy(),
			'action_type' => 'StickerAttachedToTask',
			'entity_type' => 'Task',
			'entity_id' => $event->getAggregateId(),
			'project_id' => null,
			'board_id' => null,
			'company_id' => null,
			'metadata' => json_encode($metadata),
			'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s')
		];

		$this->saveToActionLogAndRedis($data);
	}

	public static function handleTimerStarted(TimerStartedEvent $event): void
	{
		$metadata = [
			'intervalId' => $event->getIntervalId(),
			'startedAt' => $event->getStartedAt()
		];

		$data = [
			'user_id' => $event->getUserId(),
			'action_type' => 'TimerStarted',
			'entity_type' => 'Task',
			'entity_id' => $event->getAggregateId(),
			'project_id' => null,
			'board_id' => null,
			'company_id' => null,
			'metadata' => json_encode($metadata),
			'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s')
		];

		$this->saveToActionLogAndRedis($data);
	}

	public static function handleTimerStopped(TimerStoppedEvent $event): void
	{
		$metadata = [
			'intervalId' => $event->getIntervalId(),
			'startedAt' => $event->getStartedAt(),
			'stoppedAt' => $event->getStoppedAt(),
			'duration' => $event->getDuration(),
			'comment' => $event->getComment()
		];

		$data = [
			'user_id' => $event->getUserId(),
			'action_type' => 'TimerStopped',
			'entity_type' => 'Task',
			'entity_id' => $event->getAggregateId(),
			'project_id' => null,
			'board_id' => null,
			'company_id' => null,
			'metadata' => json_encode($metadata),
			'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s')
		];

		$this->saveToActionLogAndRedis($data);
	}

	public static function handleIntervalLogged(IntervalLoggedEvent $event): void
	{
		$metadata = [
			'intervalId' => $event->getIntervalId(),
			'startedAt' => $event->getStartedAt(),
			'stoppedAt' => $event->getStoppedAt(),
			'duration' => $event->getDuration(),
			'comment' => $event->getComment()
		];

		$data = [
			'user_id' => $event->getUserId(),
			'action_type' => 'IntervalLogged',
			'entity_type' => 'Task',
			'entity_id' => $event->getAggregateId(),
			'project_id' => null,
			'board_id' => null,
			'company_id' => null,
			'metadata' => json_encode($metadata),
			'created_at' => $event->getOccurredAt()->format('Y-m-d H:i:s')
		];

		$this->saveToActionLogAndRedis($data);
	}
}
