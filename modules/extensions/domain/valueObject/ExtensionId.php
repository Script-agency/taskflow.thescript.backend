<?php

declare(strict_types=1);

namespace modules\extensions\domain\valueObject;

use InvalidArgumentException;

final class ExtensionId
{
    public function __construct(public readonly int $value)
    {
        if ($value < 1) {
            throw new InvalidArgumentException('ExtensionId должен быть положительным числом.');
        }
    }
}
