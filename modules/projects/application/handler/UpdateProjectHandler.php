<?php

declare(strict_types=1);

namespace modules\projects\application\handler;

use core\domain\exception\ValidationException;
use modules\projects\application\assembler\ProjectDtoAssembler;
use modules\projects\application\command\UpdateProjectCommand;
use modules\projects\application\dto\ProjectDto;
use modules\projectRbac\application\port\IProjectAccessService;
use modules\projects\domain\repository\IProjectRepository;
use modules\projects\domain\valueObject\ProjectId;
use RuntimeException;

class UpdateProjectHandler
{
    public function __construct(
        private readonly IProjectRepository    $projectRepository,
        private readonly ProjectDtoAssembler   $projectDtoAssembler,
        private readonly IProjectAccessService $projectAccess,
    ) {
    }

    /**
     * @throws ValidationException
     */
    public function handle(UpdateProjectCommand $command): ProjectDto
    {
        $projectId = new ProjectId($command->id);
        $project = $this->projectRepository->findById($projectId);

        if ($project === null) {
            throw new RuntimeException("Project with ID {$command->id} not found");
        }

        if (!$this->projectAccess->canManageProject($command->updatedBy, $command->id)) {
            throw new RuntimeException('You are not allowed to update this project');
        }

        if ($command->name !== null) {
            $project->rename($command->name);
        }

        if ($command->settings !== null) {
            $project->changeSettings($command->settings);
        }

        $savedProject = $this->projectRepository->save($project);

        return $this->projectDtoAssembler->toDto($savedProject);
    }
}
