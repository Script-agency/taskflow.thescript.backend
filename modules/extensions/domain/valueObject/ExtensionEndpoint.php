<?php

declare(strict_types=1);

namespace modules\extensions\domain\valueObject;

use InvalidArgumentException;

final class ExtensionEndpoint
{
    public function __construct(
        public readonly string $health,
        public readonly string $events,
        public readonly ?string $api = null,
    ) {
        foreach ([$health, $events, $api] as $path) {
            if ($path !== null && !str_starts_with($path, '/')) {
                throw new InvalidArgumentException("Путь эндпоинта должен начинаться с '/': '{$path}'.");
            }
        }
    }
}
