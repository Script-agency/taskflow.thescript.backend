<?php

declare(strict_types=1);

namespace modules\extensions\domain\valueObject;

use InvalidArgumentException;

final class SemanticVersion
{
    private function __construct(public readonly string $value)
    {
    }

    public static function fromString(string $version): self
    {
        if (preg_match('/^\d+\.\d+\.\d+$/D', $version) !== 1) {
            throw new InvalidArgumentException("Неверная версия: '{$version}', ожидается X.Y.Z.");
        }

        return new self($version);
    }
}
