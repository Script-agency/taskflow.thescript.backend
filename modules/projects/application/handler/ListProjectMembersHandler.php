<?php

declare(strict_types=1);

namespace modules\projects\application\handler;

use core\domain\exception\ValidationException;
use modules\projects\application\assembler\ProjectUserDtoAssembler;
use modules\projects\application\dto\ProjectUserDto;
use modules\projectRbac\application\port\IProjectAccessService;
use modules\projects\application\query\ListProjectMembersQuery;
use modules\projects\domain\repository\IProjectUserRepository;
use modules\projects\domain\valueObject\ProjectId;
use RuntimeException;

class ListProjectMembersHandler
{
    public function __construct(
        private readonly IProjectUserRepository  $projectUserRepository,
        private readonly ProjectUserDtoAssembler $projectUserDtoAssembler,
        private readonly IProjectAccessService   $projectAccess,
    ) {
    }

    /**
     * @return ProjectUserDto[]
     * @throws ValidationException
     */
    public function handle(ListProjectMembersQuery $query): array
    {
        if (!$this->projectAccess->canViewProject($query->userId, $query->projectId)) {
            throw new RuntimeException('You are not allowed to view members of this project');
        }

        $members = $this->projectUserRepository->findByProject(new ProjectId($query->projectId));
        return $this->projectUserDtoAssembler->toDtoList($members);
    }
}
