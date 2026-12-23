<?php

declare(strict_types=1);

namespace modules\extensions\domain\entity;

use DateTimeImmutable;
use modules\extensions\domain\valueObject\ContractVersion;
use modules\extensions\domain\valueObject\ExtensionEndpoint;
use modules\extensions\domain\valueObject\ExtensionId;
use modules\extensions\domain\valueObject\ExtensionStatus;

final class Extension
{
    /**
     * @param string[] $subscribedEvents
     * @param array<string, bool> $permissions
     */
    public function __construct(
        public readonly string $name,
        public readonly string $version,
        public readonly string $language,
        public readonly string $entrypoint,
        public readonly int $port,
        public readonly ContractVersion $contractVersion,
        public readonly ExtensionEndpoint $endpoint,
        public readonly array $subscribedEvents = [],
        public readonly array $permissions = [],
        public readonly ?string $description = null,
        public readonly ExtensionStatus $status = ExtensionStatus::Inactive,
        public readonly ?ExtensionId $id = null,
        public readonly ?string $containerId = null,
        public readonly ?DateTimeImmutable $healthLastCheck = null,
        public readonly ?DateTimeImmutable $healthLastOk = null,
        public readonly ?string $errorMessage = null,
        public readonly ?DateTimeImmutable $createdAt = null,
        public readonly ?DateTimeImmutable $updatedAt = null,
    ) {
    }
}
