<?php

declare(strict_types=1);

namespace modules\projects\infrastructure\repository;

use core\domain\exception\ValidationException;
use core\domain\valueObject\UserId;
use DateTimeImmutable;
use modules\projects\domain\entity\ProjectUser;
use modules\projects\domain\repository\IProjectUserRepository;
use modules\projects\domain\valueObject\ProjectId;
use modules\projects\domain\valueObject\UserRole;
use modules\projects\infrastructure\persistence\ProjectUserAR;
use RuntimeException;
use yii\db\Exception as DbException;
use Exception;
use yii\db\Query;

class DbProjectUserRepository implements IProjectUserRepository
{
    /**
     * @throws DbException
     */
    public function save(ProjectUser $projectUser): void
    {
        $ar = $this->findOrCreateAR($projectUser->getProjectId(), $projectUser->getUserId());

        $ar->project_id     = $projectUser->getProjectId()->value();
        $ar->user_id        = $projectUser->getUserId()->value();
        $ar->role           = $projectUser->getRole()->value();
        $ar->role_id        = $projectUser->getRoleId();
        $ar->invited_by     = $projectUser->getInvitedBy()?->value();
        $ar->invited_at     = $projectUser->getInvitedAt()?->format('Y-m-d H:i:s');
        $ar->accepted_at    = $projectUser->getAcceptedAt()?->format('Y-m-d H:i:s');
        $ar->joined_at      = $projectUser->getJoinedAt()->format('Y-m-d H:i:s');
        $ar->is_left        = 0;
        $ar->left_at        = null;

        if (!$ar->save()) {
            throw new RuntimeException(
                'Failed to save project user: ' . json_encode($ar->getErrors(), JSON_UNESCAPED_UNICODE),
            );
        }
    }

    public function remove(ProjectUser $projectUser): void
    {
        ProjectUserAR::deleteAll([
            'project_id' => $projectUser->getProjectId()->value(),
            'user_id'    => $projectUser->getUserId()->value(),
        ]);
    }

    public function markLeft(ProjectId $projectId, UserId $userId): void
    {
        ProjectUserAR::updateAll(
            [
                'is_left' => 1,
                'left_at' => (new DateTimeImmutable())->format('Y-m-d H:i:s'),
            ],
            [
                'project_id' => $projectId->value(),
                'user_id'    => $userId->value(),
                'is_left'    => 0,
            ],
        );
    }

    /**
     * @throws ValidationException
     */
    public function find(ProjectId $projectId, UserId $userId): ?ProjectUser
    {
        $row = (new Query())
            ->from(ProjectUserAR::tableName())
            ->where([
                'project_id' => $projectId->value(),
                'user_id'    => $userId->value(),
                'is_left'    => 0,
            ])
            ->one();

        return $row ? $this->hydrate($row) : null;
    }

    public function findByProject(ProjectId $projectId): array
    {
        $rows = (new Query())
            ->from(ProjectUserAR::tableName())
            ->where([
                'project_id' => $projectId->value(),
                'is_left'    => 0,
            ])
            ->all();

        return array_map([$this, 'hydrate'], $rows);
    }

    public function findByUser(UserId $userId): array
    {
        $rows = (new Query())
            ->from(ProjectUserAR::tableName())
            ->where([
                'user_id' => $userId->value(),
                'is_left' => 0,
            ])
            ->all();

        return array_map([$this, 'hydrate'], $rows);
    }

    private function findOrCreateAR(ProjectId $projectId, UserId $userId): ProjectUserAR
    {
        $ar = ProjectUserAR::findOne([
            'project_id' => $projectId->value(),
            'user_id'    => $userId->value(),
        ]);

        return $ar ?? new ProjectUserAR();
    }

    /**
     * @throws ValidationException
     * @throws Exception
     */
    private function hydrate(array $row): ProjectUser
    {
        return new ProjectUser(
            new ProjectId((int)$row['project_id']),
            new UserId((int)$row['user_id']),
            new UserRole($row['role']),
            $row['role_id'] !== null ? (int)$row['role_id'] : null,
            $row['invited_by'] !== null ? new UserId((int)$row['invited_by']) : null,
            $row['invited_at'] !== null ? new DateTimeImmutable($row['invited_at']) : null,
            $row['accepted_at'] !== null ? new DateTimeImmutable($row['accepted_at']) : null,
            $row['joined_at'] !== null ? new DateTimeImmutable($row['joined_at']) : null,
        );
    }
}
