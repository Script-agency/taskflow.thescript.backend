<?php

declare(strict_types=1);

namespace modules\projects\infrastructure\listener;

use core\domain\exception\ValidationException;
use modules\projects\application\command\CreateBoardCommand;
use modules\projects\application\handler\CreateBoardHandler;
use modules\projects\domain\event\ProjectCreatedEvent;
use modules\tasks\domain\entity\BoardColumn;
use modules\tasks\domain\repository\IBoardColumnRepository;
use modules\tasks\domain\valueObject\BoardId;
use modules\tasks\domain\valueObject\ColumnId;
use modules\projects\domain\valueObject\ProjectType;
use DateTimeImmutable;
use Yii;
use Throwable;

class SetupPersonalProjectBoardListener
{
    public function __construct(
        private readonly CreateBoardHandler     $createBoardHandler,
        private readonly IBoardColumnRepository $boardColumnRepository,
    ) {
    }

    /**
     * @throws ValidationException
     * @throws Throwable
     */
    public function handle(ProjectCreatedEvent $event): void
    {
        if ($event->getType() !== ProjectType::PERSONAL) {
            return;
        }
        try {
            $boardDto = $this->createBoardHandler->handle(new CreateBoardCommand(
                projectId: $event->getAggregateId(),
                name: 'default',
                createdBy: $event->getOwnerId(),
                description: null,
                settings: [],
            ));
            $boardId = new BoardId($boardDto->id);
            $columns = [
                ['name' => 'backlog', 'label' => 'Backlog', 'sortOrder' => 0, 'isFinal' => false],
                ['name' => 'in_progress', 'label' => 'In Progress', 'sortOrder' => 1, 'isFinal' => false],
                ['name' => 'done', 'label' => 'Done', 'sortOrder' => 2, 'isFinal' => true],
            ];

            foreach ($columns as $colData) {
                $column = new BoardColumn(
                    new ColumnId(0),
                    $boardId,
                    $colData['name'],
                    $colData['label'],
                    $colData['sortOrder'],
                    true,
                    $colData['isFinal'],
                    null,
                    null,
                    new DateTimeImmutable(),
                    new DateTimeImmutable(),
                );
                $this->boardColumnRepository->save($column);
            }

            Yii::info(
                "Personal project board and columns created for project {$event->getAggregateId()}",
                'projects',
            );
        } catch (Throwable $e) {
            Yii::error(
                "Failed to set up personal project board for project {$event->getAggregateId()}: " . $e->getMessage(),
                'projects',
            );
            throw $e;
        }
    }
}
