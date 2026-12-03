<?php

declare(strict_types=1);

use core\domain\event\UserFirstLoginEvent;
use modules\projectRbac\application\port\IProjectAccessService;
use core\application\port\IEventDispatcher as GlobalEventDispatcher;
use modules\projects\domain\event\BoardCreatedEvent;
use modules\projects\domain\event\IEventDispatcher as ProjectEventDispatcher;
use modules\projects\domain\event\InvitationAcceptedEvent;
use modules\projects\domain\event\InvitationCancelledEvent;
use modules\projects\domain\event\InvitationCreatedEvent;
use modules\projects\domain\event\ProjectCreatedEvent;
use modules\projects\domain\event\ProjectMemberAddedEvent;
use modules\projects\domain\event\ProjectMemberRemovedEvent;
use modules\projects\domain\repository\IInvitationRepository;
use modules\projects\domain\repository\IProjectRepository;
use modules\projects\domain\repository\IBoardRepository;
use modules\projects\domain\repository\IProjectUserRepository;
use modules\projects\infrastructure\access\ProjectAccess;
use modules\projects\infrastructure\event\DispatchingEventDecorator;
use modules\projects\infrastructure\listener\AddOwnerAsMemberListener;
use modules\projects\infrastructure\listener\CreatePersonalProjectOnUserFirstLogin;
use modules\projects\infrastructure\listener\ProjectLoggerListener;
use modules\projects\infrastructure\listener\SendInvitationEmailListener;
use modules\projects\infrastructure\listener\SetupPersonalProjectBoardListener;
use modules\projects\infrastructure\repository\DbInvitationRepository;
use modules\projects\infrastructure\repository\DbProjectRepository;
use modules\projects\infrastructure\repository\DbBoardRepository;
use modules\projects\infrastructure\repository\DbProjectUserRepository;
use modules\projects\application\assembler\ProjectDtoAssembler;
use modules\projects\application\assembler\BoardDtoAssembler;
use modules\projects\infrastructure\event\ModuleEventDispatcher;
use modules\projects\application\assembler\ProjectUserDtoAssembler;
use yii\di\Container;

Yii::$container->set(IProjectRepository::class, function () {
    return new DbProjectRepository();
});

Yii::$container->set(IBoardRepository::class, function () {
    return new DbBoardRepository();
});

Yii::$container->set(IProjectUserRepository::class, function () {
    return new DbProjectUserRepository();
});

Yii::$container->set(IInvitationRepository::class, function () {
    return new DbInvitationRepository();
});

Yii::$container->set(ProjectDtoAssembler::class);
Yii::$container->set(BoardDtoAssembler::class);
Yii::$container->set(ProjectUserDtoAssembler::class);

Yii::$container->set(
    IProjectAccessService::class,
    ProjectAccess::class,
);

Yii::$container->set(AddOwnerAsMemberListener::class);
Yii::$container->set(ProjectLoggerListener::class);
Yii::$container->set(SendInvitationEmailListener::class);
Yii::$container->set(SetupPersonalProjectBoardListener::class);

Yii::$container->set(ModuleEventDispatcher::class, function (Container $container) {
    return new ModuleEventDispatcher(function (string $eventClass) use ($container): array {
        if ($eventClass === ProjectCreatedEvent::class) {
            return [
                [$container->get(AddOwnerAsMemberListener::class), 'handleProjectCreated'],
                [$container->get(ProjectLoggerListener::class), 'handleProjectCreated'],
                [$container->get(SetupPersonalProjectBoardListener::class), 'handle'],
            ];
        }
        if ($eventClass === ProjectMemberAddedEvent::class) {
            return [
                [$container->get(ProjectLoggerListener::class), 'handleProjectMemberAdded'],
            ];
        }
        if ($eventClass === ProjectMemberRemovedEvent::class) {
            return [
                [$container->get(ProjectLoggerListener::class), 'handleProjectMemberRemoved'],
            ];
        }
        if ($eventClass === BoardCreatedEvent::class) {
            return [
                [$container->get(ProjectLoggerListener::class), 'handleBoardCreated'],
            ];
        }
        if ($eventClass === InvitationCreatedEvent::class) {
            return [
                [$container->get(ProjectLoggerListener::class), 'handleInvitationCreated'],
                [$container->get(SendInvitationEmailListener::class), 'handle'],
            ];
        }
        if ($eventClass === InvitationAcceptedEvent::class) {
            return [
                [$container->get(ProjectLoggerListener::class), 'handleInvitationAccepted'],
            ];
        }
        if ($eventClass === InvitationCancelledEvent::class) {
            return [
                [$container->get(ProjectLoggerListener::class), 'handleInvitationCancelled'],
            ];
        }
        return [];
    });
});

$forwardEvents = [
    ProjectCreatedEvent::class,
    ProjectMemberAddedEvent::class,
    ProjectMemberRemovedEvent::class,
    BoardCreatedEvent::class,
    InvitationCreatedEvent::class,
    InvitationAcceptedEvent::class,
    InvitationCancelledEvent::class,
];

Yii::$container->set(ProjectEventDispatcher::class, function (Container $container) use ($forwardEvents) {
    return new DispatchingEventDecorator(
        $container->get(ModuleEventDispatcher::class),
        $container->get(GlobalEventDispatcher::class),
        $forwardEvents,
    );
});

$globalDispatcher = Yii::$container->get(GlobalEventDispatcher::class);
$globalDispatcher->addListener(UserFirstLoginEvent::class, CreatePersonalProjectOnUserFirstLogin::class);
