<?php

declare(strict_types=1);

namespace modules\projects\domain\repository;

use core\domain\valueObject\UserId;
use modules\projects\application\dto\ProjectFiltersDto;
use modules\projects\domain\entity\Project;
use modules\projects\domain\valueObject\ProjectId;

interface IProjectRepository
{
    public function save(Project $project): Project;

    public function findById(ProjectId $id): ?Project;

    /**
     * @return Project[]
     */
    public function findByOwner(UserId $ownerId): array;

    /**
     * @return Project[]
     */
    public function findByUserWithFilters(UserId $userId, ProjectFiltersDto $filters): array; // проекты, где пользователь участник (включая владельца)
    public function countByUserWithFilters(UserId $userId, ProjectFiltersDto $filters): int;
    public function countByOwner(UserId $ownerId): int;

    public function findPersonalByOwner(UserId $ownerId): ?Project;
    public function remove(Project $project): void;

    /**
     * @return int[]
     */
    public function findIdsByUser(UserId $userId): array;

    /**
     * Transfer project ownership to another user.
     *
     * @param ProjectId $projectId
     * @param UserId    $newOwnerId
     * @return void
     */
    public function updateOwner(ProjectId $projectId, UserId $newOwnerId): void;
}
