<?php

declare(strict_types=1);

namespace modules\projects\application\query;

use modules\projects\application\dto\ProjectFiltersDto;

class ListUserProjectsQuery
{
    public function __construct(
        public readonly int $userId,
        public readonly ProjectFiltersDto $filters,
    ) {
    }
}
