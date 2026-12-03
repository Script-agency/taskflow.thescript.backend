<?php

declare(strict_types=1);

namespace modules\projects\domain\event;

use DateTimeImmutable;
use modules\projects\domain\entity\Project;

class ProjectCreatedEvent implements IProjectDomainEvent
{
    private int $projectId;
    private int $ownerId;
    private string $type;
    private DateTimeImmutable $occurredAt;

    public function __construct(Project $project)
    {
        $this->projectId    = $project->getId()->value();
        $this->ownerId      = $project->getOwnerId()->value();
        $this->type         = $project->getType()->value();
        $this->occurredAt   = new DateTimeImmutable();
    }

    public function getAggregateId(): int
    {
        return $this->projectId;
    }

    public function getOwnerId(): int
    {
        return $this->ownerId;
    }

    public function getType(): string
    {
        return $this->type;
    }

    public function getOccurredAt(): DateTimeImmutable
    {
        return $this->occurredAt;
    }
}
