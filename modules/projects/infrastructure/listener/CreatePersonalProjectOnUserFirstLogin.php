<?php

declare(strict_types=1);

namespace modules\projects\infrastructure\listener;

use core\domain\event\UserFirstLoginEvent;
use core\domain\exception\ValidationException;
use core\domain\valueObject\UserId;
use modules\projects\application\command\CreateProjectCommand;
use modules\projects\application\handler\CreateProjectHandler;
use modules\projects\domain\repository\IProjectRepository;
use RuntimeException;
use Yii;

class CreatePersonalProjectOnUserFirstLogin
{
    public function __construct(
        private readonly CreateProjectHandler $createProjectHandler,
        private readonly IProjectRepository   $projectRepository,
    ) {
    }

    /**
     * @throws ValidationException
     */
    public function handle(UserFirstLoginEvent $event): void
    {
        $userId = new UserId($event->getUserId());

        // Идемпотентность: проверяем, есть ли уже personal-проект у пользователя
        $existing = $this->projectRepository->findPersonalByOwner($userId);
        if ($existing !== null) {
            Yii::info(
                "Personal project already exists for user {$event->getUserId()} (project #{$existing->getId()->value()}), skipping creation",
                'projects',
            );
            return;
        }

        $command = new CreateProjectCommand(
            name: 'Личный проект пользователя #'.$event->getUserId(),
            type: 'personal',
            ownerId: $event->getUserId(),
            settings: [],
        );

        try {
            $this->createProjectHandler->handle($command);
            Yii::info("Personal project created for user {$event->getUserId()}", 'projects');
        } catch (RuntimeException $e) {
            Yii::error("Failed to create personal project for user {$event->getUserId()}: " . $e->getMessage(), 'projects');
        }
    }
}
