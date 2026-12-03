<?php

declare(strict_types=1);

namespace modules\projects\application\handler;

use core\domain\exception\ValidationException;
use core\domain\valueObject\UserId;
use modules\projects\application\assembler\ProjectDtoAssembler;
use modules\projects\application\command\CreateProjectCommand;
use modules\projects\application\dto\ProjectDto;
use modules\projectRbac\application\port\IProjectAccessService;
use modules\projects\domain\entity\Project;
use modules\projects\domain\event\IEventDispatcher;
use modules\projects\domain\event\ProjectCreatedEvent;
use modules\projects\domain\repository\IProjectRepository;
use modules\projects\domain\valueObject\ProjectId;
use modules\projects\domain\valueObject\ProjectType;
use modules\projects\domain\valueObject\Settings;
use DateTimeImmutable;
use RuntimeException;

class CreateProjectHandler
{
    public function __construct(
        private readonly IProjectRepository    $projectRepository,
        private readonly ProjectDtoAssembler   $projectDtoAssembler,
        private readonly IProjectAccessService $projectAccess,
        private readonly IEventDispatcher      $eventDispatcher,
    ) {
    }

    /**
     * @throws ValidationException
     */
    public function handle(CreateProjectCommand $command): ProjectDto
    {
        if (!$this->projectAccess->canCreateProject($command->ownerId)) {
            throw new RuntimeException('You have reached the maximum number of projects');
        }

        $project = new Project(
            new ProjectId(0),
            $command->name,
            new ProjectType($command->type),
            new UserId($command->ownerId),
            new Settings($command->settings),
            new DateTimeImmutable(),
            new DateTimeImmutable(),
        );

        $savedProject = $this->projectRepository->save($project);

        $this->eventDispatcher->dispatch(new ProjectCreatedEvent($savedProject));

        return $this->projectDtoAssembler->toDto($savedProject);
    }
}
