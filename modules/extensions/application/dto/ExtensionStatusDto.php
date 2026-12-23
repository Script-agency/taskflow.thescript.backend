<?php

declare(strict_types=1);

namespace modules\extensions\application\dto;

use modules\extensions\domain\entity\Extension;

final class ExtensionStatusDto
{
    public function __construct(
        public readonly string $name,
        public readonly string $version,
        public readonly string $status,
        public readonly ?string $healthLastCheck,
        public readonly ?string $healthLastOk,
        public readonly ?string $errorMessage,
    ) {
    }

    public static function fromEntity(Extension $e): self
    {
        return new self(
            $e->name,
            $e->version,
            $e->status->value,
            $e->healthLastCheck?->format(DATE_ATOM),
            $e->healthLastOk?->format(DATE_ATOM),
            $e->errorMessage,
        );
    }
}
