<?php

declare(strict_types=1);

namespace modules\extensions\domain\repository;

use DateTimeImmutable;
use modules\extensions\domain\entity\Extension;
use modules\extensions\domain\valueObject\ExtensionStatus;

interface IExtensionRepository
{
    public function findByName(string $name): ?Extension;

    /**
     * @return Extension[]
     */
    public function findPage(int $page = 1, int $perPage = 20): array;

    public function count(): int;

    /**
     * Создаёт запись или обновляет метаданные по name, не трогая состояние выполнения.
     */
    public function save(Extension $extension): Extension;

    public function delete(string $name): bool;

    public function updateStatus(string $name, ExtensionStatus $status, ?string $error = null): bool;

    public function updateHealthCheck(string $name, DateTimeImmutable $checkedAt, bool $ok, ?string $error = null): bool;
}
