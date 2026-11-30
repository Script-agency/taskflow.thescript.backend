<?php

declare(strict_types=1);

namespace modules\projects\application\query;

use modules\projects\application\dto\ProjectFiltersDto;

class ListUserProjectsQuery
{
    public int $userId;
    public ?ProjectFiltersDto $filters;

    public function __construct(int $userId, ProjectFiltersDto $filters)
    {
        $this->userId   = $userId;
        $this->filters  = $filters;
    }
}
