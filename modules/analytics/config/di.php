<?php

declare(strict_types=1);

use core\application\port\IEventDispatcher as GlobalEventDispatcher;
use yii\di\Container;
use modules\analytics\infrastructure\listener\TaskAnalyticsListener;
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

$container = Yii::$container;
$globalDispatcher = Yii::$container->get(GlobalEventDispatcher::class);

$globalDispatcher->addListener(TaskCreatedEvent::class, [TaskAnalyticsListener::class, 'handleTaskCreated']);
$globalDispatcher->addListener(TaskMovedToColumnEvent::class, [TaskAnalyticsListener::class, 'handleTaskMovedToColumn']);
$globalDispatcher->addListener(TaskRestoredEvent::class, [TaskAnalyticsListener::class, 'handleTaskRestored']);
$globalDispatcher->addListener(TaskAssignedEvent::class, [TaskAnalyticsListener::class, 'handleTaskAssigned']);
$globalDispatcher->addListener(TaskUpdatedEvent::class, [TaskAnalyticsListener::class, 'handleTaskUpdated']);
$globalDispatcher->addListener(TaskSoftDeletedEvent::class, [TaskAnalyticsListener::class, 'handleTaskSoftDeleted']);
$globalDispatcher->addListener(CommentAddedEvent::class, [TaskAnalyticsListener::class, 'handleCommentAdded']);
$globalDispatcher->addListener(CommentUpdatedEvent::class, [TaskAnalyticsListener::class, 'handleCommentUpdated']);
$globalDispatcher->addListener(StickerAttachedToTaskEvent::class, [TaskAnalyticsListener::class, 'handleStickerAttachedToTask']);
$globalDispatcher->addListener(TimerStartedEvent::class, [TaskAnalyticsListener::class, 'handleTimerStarted']);
$globalDispatcher->addListener(TimerStoppedEvent::class, [TaskAnalyticsListener::class, 'handleTimerStopped']);
$globalDispatcher->addListener(IntervalLoggedEvent::class, [TaskAnalyticsListener::class, 'handleIntervalLogged']);

// TODO: php-05
