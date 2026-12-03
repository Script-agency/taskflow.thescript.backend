<?php

declare(strict_types=1);

namespace modules\projects\application\handler;

use core\domain\exception\ValidationException;
use core\domain\valueObject\UserId;
use modules\projects\application\command\RemoveProjectMemberCommand;
use modules\projectRbac\application\port\IProjectAccessService;
use modules\projects\domain\event\IEventDispatcher;
use modules\projects\domain\event\ProjectMemberRemovedEvent;
use modules\projects\domain\repository\IProjectUserRepository;
use modules\projects\domain\valueObject\ProjectId;
use RuntimeException;

class RemoveProjectMemberHandler
{
    public function __construct(
        private readonly IProjectUserRepository $projectUserRepository,
        private readonly IProjectAccessService  $projectAccess,
        private readonly IEventDispatcher       $eventDispatcher,
    ) {
    }

    /**
     * @throws ValidationException
     */
    public function handle(RemoveProjectMemberCommand $command): void
    {
        $projectId = new ProjectId($command->projectId);
        $userId = new UserId($command->userId);

        if (!$this->projectAccess->canRemoveUser($command->removedBy, $command->userId, $command->projectId)) {
            throw new RuntimeException('You are not allowed to remove this user from the project');
        }

        $projectUser = $this->projectUserRepository->find($projectId, $userId);
        if ($projectUser === null) {
            throw new RuntimeException("User is not a member of this project");
        }

        $this->projectUserRepository->markLeft($projectId, $userId);

        $this->eventDispatcher->dispatch(new ProjectMemberRemovedEvent($projectId, $userId, $command->removedBy));
    }
}
