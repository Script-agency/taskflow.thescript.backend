<?php

declare(strict_types=1);

namespace modules\projects\application\handler;

use core\domain\exception\ValidationException;
use modules\projects\application\assembler\ProjectDtoAssembler;
use modules\projects\application\dto\ProjectDto;
use modules\projectRbac\application\port\IProjectAccessService;
use modules\projects\application\query\GetProjectQuery;
use modules\projects\domain\repository\IProjectRepository;
use modules\projects\domain\valueObject\ProjectId;
use RuntimeException;

class GetProjectHandler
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
    public function handle(GetProjectQuery $query): ProjectDto
    {
        $projectId = new ProjectId($query->id);
        $project = $this->projectRepository->findById($projectId);

        if ($project === null) {
            throw new RuntimeException("Project with ID {$query->id} not found");
        }

        if (!$this->projectAccess->canViewProject($query->userId, $query->id)) {
            throw new RuntimeException('You are not allowed to view this project');
        }

        return $this->projectDtoAssembler->toDto($project);
    }
}
