<?php

declare(strict_types=1);

namespace modules\projects\infrastructure\repository;

use core\domain\exception\ValidationException;
use core\domain\valueObject\UserId;
use DateTimeImmutable;
use modules\projects\domain\entity\Board;
use modules\projects\domain\repository\IBoardRepository;
use modules\projects\domain\valueObject\BoardId;
use modules\projects\domain\valueObject\ProjectId;
use modules\projects\domain\valueObject\Settings;
use modules\projects\infrastructure\persistence\BoardAR;
use RuntimeException;
use yii\db\Query;
use Exception;
use yii\db\Exception as DbException;

class DbBoardRepository implements IBoardRepository
{
    /**
     * @throws ValidationException
     * @throws DbException
     */
    public function save(Board $board): Board
    {
        $ar = $this->findOrCreateAR($board->getId());

        $ar->project_id     = $board->getProjectId()->value();
        $ar->name           = $board->getName();
        $ar->description    = $board->getDescription();
        $ar->created_by     = $board->getCreatedBy()->value();
        $ar->settings       = $board->getSettings()->toArray();

        if (!$ar->save()) {
            throw new RuntimeException(
                'Failed to save board: ' . json_encode($ar->getErrors(), JSON_UNESCAPED_UNICODE),
            );
        }

        if ($board->getId()->value() !== (int)$ar->id) {
            $board->setId(new BoardId((int)$ar->id));
        }

        return $board;
    }

    /**
     * @throws ValidationException
     */
    public function findById(BoardId $id): ?Board
    {
        $row = (new Query())
            ->from(BoardAR::tableName())
            ->where(['id' => $id->value()])
            ->one();

        return $row ? $this->hydrate($row) : null;
    }

    public function findByProject(ProjectId $projectId): array
    {
        $rows = (new Query())
            ->from(BoardAR::tableName())
            ->where(['project_id' => $projectId->value()])
            ->orderBy(['created_at' => SORT_ASC])
            ->all();

        return array_map([$this, 'hydrate'], $rows);
    }

    public function countByProject(ProjectId $projectId): int
    {
        return (int) (new Query())
            ->from(BoardAR::tableName())
            ->where(['project_id' => $projectId->value()])
            ->count();
    }

    public function remove(Board $board): void
    {
        BoardAR::deleteAll(['id' => $board->getId()->value()]);
    }

    private function findOrCreateAR(BoardId $id): BoardAR
    {
        $ar = BoardAR::findOne(['id' => $id->value()]);
        return $ar ?? new BoardAR();
    }

    /**
     * @throws ValidationException
     * @throws Exception
     */
    private function hydrate(array $row): Board
    {
        $settings = is_string($row['settings'])
            ? (json_decode($row['settings'], true) ?? [])
            : ($row['settings'] ?? []);

        return new Board(
            new BoardId((int)$row['id']),
            new ProjectId((int)$row['project_id']),
            $row['name'],
            new UserId((int)$row['created_by']),
            $row['description'],
            new Settings($settings),
            new DateTimeImmutable($row['created_at']),
            new DateTimeImmutable($row['updated_at']),
        );
    }
}
