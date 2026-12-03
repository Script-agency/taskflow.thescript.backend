<?php

declare(strict_types=1);

namespace modules\projects\application\handler;

use core\domain\exception\ValidationException;
use modules\projects\application\assembler\BoardDtoAssembler;
use modules\projects\application\dto\BoardDto;
use modules\projectRbac\application\port\IProjectAccessService;
use modules\projects\application\query\GetBoardQuery;
use modules\projects\domain\repository\IBoardRepository;
use modules\projects\domain\valueObject\BoardId;
use RuntimeException;

class GetBoardHandler
{
    public function __construct(
        private readonly IBoardRepository      $boardRepository,
        private readonly BoardDtoAssembler     $boardDtoAssembler,
        private readonly IProjectAccessService $projectAccess,
    ) {
    }

    /**
     * @throws ValidationException
     */
    public function handle(GetBoardQuery $query): BoardDto
    {
        $boardId = new BoardId($query->id);
        $board = $this->boardRepository->findById($boardId);

        if ($board === null) {
            throw new RuntimeException("Board with ID {$query->id} not found");
        }

        if (!$this->projectAccess->canViewBoard($query->userId, $query->id)) {
            throw new RuntimeException('You are not allowed to view this board');
        }

        return $this->boardDtoAssembler->toDto($board);
    }
}
