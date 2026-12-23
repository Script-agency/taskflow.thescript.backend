<?php

declare(strict_types=1);

namespace modules\extensions\domain\event;

use DateTimeImmutable;

final class ExtensionRegisteredEvent
{
    public function __construct(
        public readonly string $name,
        public readonly string $version,
        public readonly DateTimeImmutable $occurredAt = new DateTimeImmutable(),
    ) {
    }
}
