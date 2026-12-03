<?php

declare(strict_types=1);

namespace modules\projects\infrastructure\repository;

use core\domain\exception\ValidationException;
use core\domain\valueObject\UserId;
use DateTimeImmutable;
use Exception;
use modules\projects\domain\entity\Invitation;
use modules\projects\domain\repository\IInvitationRepository;
use modules\projects\domain\valueObject\InvitationStatus;
use modules\projects\domain\valueObject\ProjectId;
use modules\projects\infrastructure\persistence\InvitationAR;
use RuntimeException;
use yii\db\Exception as DbException;
use yii\db\Query;

class DbInvitationRepository implements IInvitationRepository
{
    /**
     * @throws DbException
     */
    public function save(Invitation $invitation): Invitation
    {
        $ar = $this->findOrCreateAR($invitation->getId());

        $ar->project_id = $invitation->getProjectId()->value();
        $ar->email      = $invitation->getEmail();
        $ar->invited_by = $invitation->getInvitedBy()->value();
        $ar->token      = $invitation->getToken();
        $ar->status     = $invitation->getStatus()->value();
        $ar->expires_at = $invitation->getExpiresAt()->format('Y-m-d H:i:s');

        if (!$ar->save()) {
            throw new RuntimeException(
                'Failed to save invitation: ' . json_encode($ar->getErrors(), JSON_UNESCAPED_UNICODE),
            );
        }

        if (!$invitation->getId()) {
            $invitation->setId((int)$ar->id);
        }

        return $invitation;
    }

    /**
     * @throws ValidationException
     */
    public function findById(int $id): ?Invitation
    {
        $row = (new Query())
            ->from(InvitationAR::tableName())
            ->where(['id' => $id])
            ->one();

        return $row ? $this->hydrate($row) : null;
    }

    /**
     * @throws ValidationException
     */
    public function findByToken(string $token): ?Invitation
    {
        $row = (new Query())
            ->from(InvitationAR::tableName())
            ->where(['token' => $token])
            ->one();

        return $row ? $this->hydrate($row) : null;
    }

    /**
     * @throws ValidationException
     */
    public function findPendingByProjectAndEmail(ProjectId $projectId, string $email): ?Invitation
    {
        $row = (new Query())
            ->from(InvitationAR::tableName())
            ->where([
                'project_id' => $projectId->value(),
                'email'      => $email,
                'status'     => InvitationStatus::PENDING,
            ])
            ->andWhere(['>', 'expires_at', date('Y-m-d H:i:s')])
            ->one();

        return $row ? $this->hydrate($row) : null;
    }

    public function deleteExpired(): int
    {
        return InvitationAR::deleteAll([
            'and',
            ['status' => InvitationStatus::PENDING],
            ['<', 'expires_at', date('Y-m-d H:i:s')],
        ]);
    }

    public function remove(Invitation $invitation): void
    {
        InvitationAR::deleteAll(['id' => $invitation->getId()]);
    }

    private function findOrCreateAR(?int $id): InvitationAR
    {
        if ($id === null) {
            return new InvitationAR();
        }

        $ar = InvitationAR::findOne(['id' => $id]);
        return $ar ?? new InvitationAR();
    }

    /**
     * @throws ValidationException
     * @throws Exception
     */
    private function hydrate(array $row): Invitation
    {
        return new Invitation(
            (int)$row['id'],
            new ProjectId((int)$row['project_id']),
            $row['email'],
            new UserId((int)$row['invited_by']),
            $row['token'],
            new InvitationStatus($row['status']),
            new DateTimeImmutable($row['created_at']),
            new DateTimeImmutable($row['expires_at']),
            new DateTimeImmutable($row['updated_at']),
        );
    }
}
