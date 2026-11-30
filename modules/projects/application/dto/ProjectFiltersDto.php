<?php

declare(strict_types=1);

namespace modules\projects\application\dto;

class ProjectFiltersDto
{
    public function __construct(
        public ?string $ids             = null,
        public ?int $limit              = null,
        public ?int $offset             = null,
        public ?string $orderBy         = null,
        public ?string $name            = null,
        public ?string $type            = null,
        public ?int $owner_id           = null,
        public ?string $createdFrom     = null,
        public ?string $createdTo       = null,
        public ?string $updatedFrom     = null,
        public ?string $updatedTo       = null,
    ) {
    }
}
