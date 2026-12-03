<?php

declare(strict_types=1);

namespace modules\projects\application\handler;

use core\domain\exception\ValidationException;
use core\domain\valueObject\UserId;
use modules\projects\application\assembler\ProjectDtoAssembler;
use modules\projects\application\dto\ProjectDto;
use modules\projects\application\query\ListUserProjectsQuery;
use modules\projects\domain\repository\IProjectRepository;

class ListUserProjectsHandler
{
    public function __construct(
        private readonly IProjectRepository  $projectRepository,
        private readonly ProjectDtoAssembler $projectDtoAssembler,
    ) {
    }

    /**
     * @return ProjectDto[]
     * @throws ValidationException
     */
    public function handle(ListUserProjectsQuery $query): array
    {
        $projects = $this->projectRepository->findByUserWithFilters(new UserId($query->userId), $query->filters);
        return $this->projectDtoAssembler->toDtoList($projects);
    }
}
