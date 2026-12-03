<?php

declare(strict_types=1);

namespace modules\projects\infrastructure\listener;

use core\domain\valueObject\UserId;
use modules\projects\domain\entity\Board;
use modules\projects\domain\event\BoardCreatedEvent;
use modules\projects\domain\event\IEventDispatcher;
use modules\projects\domain\event\ProjectCreatedEvent;
use modules\projects\domain\repository\IBoardRepository;
use modules\projects\domain\valueObject\BoardId;
use modules\projects\domain\valueObject\ProjectId;
use modules\projects\domain\valueObject\ProjectType;
use modules\tasks\domain\entity\BoardColumn;
use modules\tasks\domain\repository\IBoardColumnRepository;
use modules\tasks\domain\valueObject\BoardId as TaskBoardId;
use modules\tasks\domain\valueObject\ColumnId;
use DateTimeImmutable;
use Yii;
use Throwable;

/**
 * Listens for ProjectCreatedEvent (personal type only) and automatically
 * sets up the default board + columns for the new project.
 *
 * Uses infrastructure-level dependencies directly (IBoardRepository,
 * IBoardColumnRepository) rather than going through CreateBoardHandler,
 * to avoid circular DI resolution with IEventDispatcher.
 */
class SetupPersonalProjectBoardListener
{
    public function __construct(
        private readonly IBoardRepository       $boardRepository,
        private readonly IBoardColumnRepository $boardColumnRepository,
        private readonly IEventDispatcher       $eventDispatcher,
    ) {
    }

    /**
     * @throws Throwable
     */
    public function handle(ProjectCreatedEvent $event): void
    {
        if ($event->getType() !== ProjectType::PERSONAL) {
            return;
        }

        try {
            $board = new Board(
                new BoardId(0),
                new ProjectId($event->getAggregateId()),
                'default',
                new UserId($event->getOwnerId()),
                null,
                null,
            );

            $savedBoard = $this->boardRepository->save($board);

            $this->eventDispatcher->dispatch(new BoardCreatedEvent($savedBoard));

            // Create default columns for the new board
            $boardId = new TaskBoardId($savedBoard->getId()->value());
            $columns = [
                ['name' => 'backlog',     'label' => 'Backlog',     'sortOrder' => 0, 'isFinal' => false],
                ['name' => 'in_progress', 'label' => 'In Progress', 'sortOrder' => 1, 'isFinal' => false],
                ['name' => 'done',        'label' => 'Done',        'sortOrder' => 2, 'isFinal' => true],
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