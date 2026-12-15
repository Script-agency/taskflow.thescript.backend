<?php

declare(strict_types=1);

namespace modules\tasks\domain\event;

use modules\tasks\domain\entity\Task;
use DateTimeImmutable;

class TaskCreatedEvent implements ITaskDomainEvent
{
    private int $taskId;
    private int $createdBy;
    private ?int $assignedTo;
    private int $columnId;
    private DateTimeImmutable $occurredAt;

    public function __construct(Task $task)
    {
        $this->taskId       = $task->getId()->value();
        $this->createdBy    = $task->getCreatedBy()->value();
        $this->assignedTo   = $task->getAssignedTo()?->value();
        $this->columnId     = $task->getColumnId()->value();
        $this->occurredAt   = new DateTimeImmutable();
    }

    public function getAggregateId(): int
    {
        return $this->taskId;
    }

    public function getCreatedBy(): int
    {
        return $this->createdBy;
    }

    public function getAssignedTo(): ?int
    {
        return $this->assignedTo;
    }

    public function getColumnId(): int
    {
        return $this->columnId;
    }

    public function getOccurredAt(): DateTimeImmutable
    {
        return $this->occurredAt;
    }
}
