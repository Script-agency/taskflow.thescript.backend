<?php

declare(strict_types=1);

namespace modules\projects\infrastructure\repository;

use core\domain\exception\ValidationException;
use core\domain\valueObject\IdRange;
use core\domain\valueObject\UserId;
use DateTimeImmutable;
use modules\projects\application\dto\ProjectFiltersDto;
use modules\projects\domain\entity\Project;
use modules\projects\domain\repository\IProjectRepository;
use modules\projects\domain\valueObject\ProjectId;
use modules\projects\domain\valueObject\ProjectType;
use modules\projects\domain\valueObject\Settings;
use modules\projects\infrastructure\persistence\ProjectAR;
use modules\projects\infrastructure\persistence\ProjectUserAR;
use RuntimeException;
use Exception;
use yii\db\Exception as DbException;
use yii\db\Query;

class DbProjectRepository implements IProjectRepository
{
    /**
     * @throws ValidationException
     * @throws DbException
     */
    public function save(Project $project): Project
    {
        $ar = $this->findOrCreateAR($project->getId());

        $ar->name       = $project->getName();
        $ar->type       = $project->getType()->value();
        $ar->owner_id   = $project->getOwnerId()->value();
        $ar->settings   = $project->getSettings()->toArray();

        if (!$ar->save()) {
            throw new RuntimeException(
                'Failed to save project: ' . json_encode($ar->getErrors(), JSON_UNESCAPED_UNICODE),
            );
        }

        if ($project->getId()->value() !== (int)$ar->id) {
            $project->setId(new ProjectId((int)$ar->id));
        }

        return $project;
    }

    /**
     * @throws ValidationException
     */
    public function findById(ProjectId $id): ?Project
    {
        $row = (new Query())
            ->from(ProjectAR::tableName())
            ->where(['id' => $id->value()])
            ->one();

        return $row ? $this->hydrate($row) : null;
    }

    public function findByOwner(UserId $ownerId): array
    {
        $rows = (new Query())
            ->from(ProjectAR::tableName())
            ->where(['owner_id' => $ownerId->value()])
            ->all();

        return array_map([$this, 'hydrate'], $rows);
    }

    /**
     * @throws ValidationException
     */
    public function findByUserWithFilters(UserId $userId, ProjectFiltersDto $filters): array
    {
        $query = $this->buildFilterQuery($userId, $filters);
        $query->orderBy($filters->orderBy ?? ['p.id' => SORT_ASC]);
        $query->limit($filters->limit)->offset($filters->offset);

        return array_map([$this, 'hydrate'], $query->all());
    }

    public function countByUserWithFilters(UserId $userId, ProjectFiltersDto $filters): int
    {
        $query = $this->buildFilterQuery($userId, $filters);
        return (int) $query->count();
    }

    public function countByOwner(UserId $ownerId): int
    {
        return (int) (new Query())
            ->from(ProjectAR::tableName())
            ->where(['owner_id' => $ownerId->value()])
            ->count();
    }

    /**
     * @throws ValidationException
     */
    public function findPersonalByOwner(UserId $ownerId): ?Project
    {
        $row = (new Query())
            ->from(ProjectAR::tableName())
            ->where([
                'owner_id' => $ownerId->value(),
                'type' => ProjectType::PERSONAL,
            ])
            ->one();

        return $row ? $this->hydrate($row) : null;
    }

    public function remove(Project $project): void
    {
        ProjectAR::deleteAll(['id' => $project->getId()->value()]);
    }

    public function findIdsByUser(UserId $userId): array
    {
        $ids = (new Query())
            ->select('p.id')
            ->distinct()
            ->from(['p' => ProjectAR::tableName()])
            ->leftJoin(
                ['pu' => ProjectUserAR::tableName()],
                'p.id = pu.project_id AND pu.is_left = 0',
            )
            ->where([
                'or',
                ['p.owner_id' => $userId->value()],
                ['pu.user_id' => $userId->value()],
            ])
            ->column();

        return array_map('intval', $ids);
    }

    /**
     * @throws DbException
     */
    public function updateOwner(ProjectId $projectId, UserId $newOwnerId): void
    {
        $ar = ProjectAR::findOne(['id' => $projectId->value()]);
        if (!$ar) {
            throw new RuntimeException('Project not found.');
        }

        $ar->owner_id = $newOwnerId->value();

        if (!$ar->save()) {
            throw new RuntimeException(
                'Failed to update project owner: ' . json_encode($ar->getErrors(), JSON_UNESCAPED_UNICODE),
            );
        }
    }

    private function buildFilterQuery(UserId $userId, ProjectFiltersDto $filters): Query
    {
        $query = (new Query())
            ->select('p.*')
            ->distinct()
            ->from(['p' => ProjectAR::tableName()])
            ->leftJoin(
                ['pu' => ProjectUserAR::tableName()],
                'p.id = pu.project_id AND pu.is_left = 0',
            )
            ->where([
                'or',
                ['p.owner_id' => $userId->value()],
                ['pu.user_id' => $userId->value()],
            ]);

        if ($filters->ids !== null) {
            $ids = (new IdRange($filters->ids))->toArray();
            if (!empty($ids)) {
                $query->andWhere(['p.id' => $ids]);
            }
        }
        if ($filters->ownerId !== null) {
            $query->andWhere(['p.owner_id' => $filters->ownerId]);
        }
        if ($filters->type !== null) {
            $query->andWhere(['p.type' => $filters->type]);
        }

        // LIKE searches
        if ($filters->name !== null) {
            $query->andWhere(['like', 'p.name', $filters->name]);
        }

        // Date ranges
        if ($filters->createdFrom !== null) {
            $query->andWhere(['>=', 'p.created_at', $filters->createdFrom]);
        }
        if ($filters->createdTo !== null) {
            $query->andWhere(['<=', 'p.created_at', $filters->createdTo]);
        }
        if ($filters->updatedFrom !== null) {
            $query->andWhere(['>=', 'p.updated_at', $filters->updatedFrom]);
        }
        if ($filters->updatedTo !== null) {
            $query->andWhere(['<=', 'p.updated_at', $filters->updatedTo]);
        }

        return $query;
    }

    private function findOrCreateAR(ProjectId $id): ProjectAR
    {
        $ar = ProjectAR::findOne(['id' => $id->value()]);
        return $ar ?? new ProjectAR();
    }

    /**
     * @throws ValidationException
     * @throws Exception
     */
    private function hydrate(array $row): Project
    {
        $settings = is_string($row['settings'])
            ? (json_decode($row['settings'], true) ?? [])
            : ($row['settings'] ?? []);

        return new Project(
            new ProjectId((int)$row['id']),
            $row['name'],
            new ProjectType($row['type']),
            new UserId((int)$row['owner_id']),
            new Settings($settings),
            new DateTimeImmutable($row['created_at']),
            new DateTimeImmutable($row['updated_at']),
        );
    }
}
