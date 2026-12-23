<?php

declare(strict_types=1);

namespace modules\extensions\application\dto;

final class ExtensionEventDto
{
    /**
     * @param array<string, mixed> $payload
     */
    public function __construct(
        public readonly string $eventId,
        public readonly string $eventType,
        public readonly string $timestamp,
        public readonly array $payload,
    ) {
    }
}
