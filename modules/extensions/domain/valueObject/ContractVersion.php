<?php

declare(strict_types=1);

namespace modules\extensions\domain\valueObject;

use InvalidArgumentException;

final class ContractVersion
{
    private function __construct(
        public readonly int $major,
        public readonly int $minor,
    ) {
    }

    public static function fromString(string $version): self
    {
        if (preg_match('/^(\d+)\.(\d+)$/D', $version, $m) !== 1) {
            throw new InvalidArgumentException("Неверная версия контракта: '{$version}', ожидается major.minor.");
        }

        return new self((int)$m[1], (int)$m[2]);
    }

    /**
     * Приложение G: major должен совпадать, minor может отличаться.
     */
    public function isCompatibleWith(self $core): bool
    {
        return $this->major === $core->major;
    }

    public function toString(): string
    {
        return "{$this->major}.{$this->minor}";
    }
}
