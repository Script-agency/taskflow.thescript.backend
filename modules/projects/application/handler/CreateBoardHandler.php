<?php

declare(strict_types=1);

namespace modules\projects\application\handler;

use core\domain\exception\ValidationException;
use core\domain\valueObject\UserId;
use modules\projects\application\assembler\BoardDtoAssembler;
use modules\projects\application\command\CreateBoardCommand;
use modules\projects\application\dto\BoardDto;
use modules\projectRbac\application\port\IProjectAccessService;
use modules\projects\domain\entity\Board;
use modules\projects\domain\event\BoardCreatedEvent;
use modules\projects\domain\event\IEventDispatcher;
use modules\projects\domain\repository\IBoardRepository;
use modules\projects\domain\repository\IProjectRepository;
use modules\projects\domain\valueObject\BoardId;
use modules\projects\domain\valueObject\ProjectId;
use modules\projects\domain\valueObject\Settings;
use DateTimeImmutable;
use RuntimeException;

class CreateBoardHandler
{
    public function __construct(
        private readonly IBoardRepository      $boardRepository,
        private readonly IProjectRepository    $projectRepository,
        private readonly BoardDtoAssembler     $boardDtoAssembler,
        private readonly IProjectAccessService $projectAccess,
        private readonly IEventDispatcher      $eventDispatcher,
    ) {
    }

    /**
     * @throws ValidationException
     */
    public function handle(CreateBoardCommand $command): BoardDto
    {
        $projectId = new ProjectId($command->projectId);
        $project = $this->projectRepository->findById($projectId);

        if ($project === null) {
            throw new RuntimeException("Project with ID {$command->projectId} not found");
        }

        if (!$this->projectAccess->canCreateBoard($command->createdBy, $command->projectId)) {
            throw new RuntimeException('You are not allowed to create a board in this project');
        }

        $board = new Board(
            new BoardId(0),
            $projectId,
            $command->name,
            new UserId($command->createdBy),
            $command->description,
            new Settings($command->settings),
            new DateTimeImmutable(),
            new DateTimeImmutable(),
        );

        $savedBoard = $this->boardRepository->save($board);

        $this->eventDispatcher->dispatch(new BoardCreatedEvent($savedBoard));

        return $this->boardDtoAssembler->toDto($savedBoard);
    }
}
