<?php

declare(strict_types=1);

namespace modules\extensions\application\dto;

use modules\extensions\domain\entity\Extension;

final class ExtensionDto
{
    /**
     * @param string[] $subscribedEvents
     * @param array<string, bool> $permissions
     */
    public function __construct(
        public readonly ?int $id,
        public readonly string $name,
        public readonly string $version,
        public readonly ?string $description,
        public readonly string $language,
        public readonly int $port,
        public readonly string $contractVersion,
        public readonly string $status,
        public readonly array $subscribedEvents,
        public readonly array $permissions,
    ) {
    }

    public static function fromEntity(Extension $e): self
    {
        return new self(
            $e->id?->value,
            $e->name,
            $e->version,
            $e->description,
            $e->language,
            $e->port,
            $e->contractVersion->toString(),
            $e->status->value,
            $e->subscribedEvents,
            $e->permissions,
        );
    }
}
