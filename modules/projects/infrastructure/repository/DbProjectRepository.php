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
use RuntimeException;
use Throwable;
use yii\db\ActiveQuery;
use yii\db\Connection;
use Exception;
use yii\db\Query;
use yii\db\StaleObjectException;

class DbProjectRepository implements IProjectRepository
{
    private Connection $db;

    public function __construct(Connection $db)
    {
        $this->db = $db;
    }

    private const SORTABLE_FIELDS = ['id', 'name', 'type', 'created_at', 'updated_at'];
    private const DEFAULT_ORDER = ['id' => SORT_ASC];

    /**
     * "name,-created_at" => ['name' => SORT_ASC, 'created_at' => SORT_DESC]
     * TODO: переделать
     * @throws ValidationException
     */
    private function parseOrderBy(?string $raw): array
    {
        if ($raw === null || $raw === '') {
            return self::DEFAULT_ORDER;
        }

        $order = [];
        foreach (explode(',', $raw) as $part) {
            $part = trim($part);
            $desc = str_starts_with($part, '-');
            $field = ltrim($part, '-');

            if (!in_array($field, self::SORTABLE_FIELDS, true)) {
                throw new ValidationException("Cannot sort by field: {$field}");
            }
            $order[$field] = $desc ? SORT_DESC : SORT_ASC;
        }
        return $order;
    }

    /**
     * @throws \yii\db\Exception
     */
    public function save(Project $project): Project
    {
        $ar = $this->findARById($project->getId()) ?? new ProjectAR();
        $this->mapEntityToAR($project, $ar);

        if (!$ar->save()) {
            throw new RuntimeException('Failed to save project: ' . implode(', ', $ar->getFirstErrors()));
        }

        if (!$project->getId()->value() <= 0 || $project->getId()->value() !== (int)$ar->id) {
            $project->setId(new ProjectId((int)$ar->id));
        }

        return $project;
    }

    /**
     * @throws Exception
     */
    public function findById(ProjectId $id): ?Project
    {
        $ar = $this->findARById($id);
        return $ar ? $this->mapARToEntity($ar) : null;
    }

    public function findByOwner(UserId $ownerId): array
    {
        $ars = ProjectAR::find()
            ->where(['owner_id' => $ownerId->value()])
            ->all();
        return array_map([$this, 'mapARToEntity'], $ars);
    }

    /**
     * @throws ValidationException
     */
    public function findByUserWithFilters(UserId $userId, ProjectFiltersDto $filters): array
    {
        // Проекты, где пользователь владелец ИЛИ участник
        $query = ProjectAR::find()
            ->distinct()
            ->leftJoin(
                '{{%project_user}} pu',
                '{{%project}}.[[id]] = pu.[[project_id]] AND pu.[[is_left]] = 0',
            )
            ->where(['or',
                ['{{%project}}.[[owner_id]]' => $userId->value()],
                ['pu.[[user_id]]' => $userId->value()],
            ]);

        $this->applyFilters($query, $filters);
        $query->orderBy($this->parseOrderBy($filters->orderBy));
        $query->limit($filters->limit)->offset($filters->offset);
        return array_map([$this, 'mapARToEntity'], $query->all());
    }

    private function findARById(ProjectId $id): ?ProjectAR
    {
        return ProjectAR::findOne($id->value());
    }

    public function countByOwner(UserId $ownerId): int
    {
        return ProjectAR::find()->where(['owner_id' => $ownerId->value()])->count();
    }

    /**
     * @throws Throwable
     * @throws StaleObjectException
     */
    public function remove(Project $project): void
    {
        $ar = $this->findARById($project->getId());
        $ar?->delete();
    }

    /**
     * {@inheritdoc}
     */
    public function updateOwner(ProjectId $projectId, UserId $newOwnerId): void
    {
        $ar = $this->findARById($projectId);
        if (!$ar) {
            throw new RuntimeException('Project not found');
        }
        $ar->owner_id = $newOwnerId->value();
        if (!$ar->save()) {
            throw new RuntimeException(
                'Failed to update project owner: ' . implode(', ', $ar->getFirstErrors()),
            );
        }
    }

    private function mapEntityToAR(Project $project, ProjectAR $ar): void
    {
        $ar->name       = $project->getName();
        $ar->type       = $project->getType()->value();
        $ar->owner_id   = $project->getOwnerId()->value();
        $ar->settings   = $project->getSettings()->toArray();
    }

    /**
     * @throws Exception
     */
    private function mapARToEntity(ProjectAR $ar): Project
    {
        return new Project(
            new ProjectId((int)$ar->id),
            $ar->name,
            new ProjectType($ar->type),
            new UserId((int)$ar->owner_id),
            new Settings($ar->settings ?? []),
            new DateTimeImmutable($ar->created_at),
            new DateTimeImmutable($ar->updated_at),
        );
    }

    private function applyFilters(ActiveQuery $query, ProjectFiltersDto $filters): void
    {
        if ($filters->ids !== null) {
            $ids = (new IdRange($filters->ids))->toArray();
            if (!empty($ids)) {
                $query->andWhere(['id' => $ids]);
            }
        }
        if ($filters->owner_id !== null) {
            $query->andWhere(['passport_id' => $filters->owner_id]);
        }
        if ($filters->type !== null) {
            $query->andWhere(['type' => $filters->type]);
        }

        // LIKE searches
        if ($filters->name !== null) {
            $query->andWhere(['like', 'name', $filters->name]);
        }

        // Date ranges
        if ($filters->createdFrom !== null) {
            $query->andWhere(['>=', 'created_at', $filters->createdFrom]);
        }
        if ($filters->createdTo !== null) {
            $query->andWhere(['<=', 'created_at', $filters->createdTo]);
        }
        if ($filters->updatedFrom !== null) {
            $query->andWhere(['>=', 'updated_at', $filters->updatedFrom]);
        }
        if ($filters->updatedTo !== null) {
            $query->andWhere(['<=', 'updated_at', $filters->updatedTo]);
        }

    }
}
