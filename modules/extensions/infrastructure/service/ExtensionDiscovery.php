<?php

declare(strict_types=1);

namespace modules\extensions\infrastructure\service;

use modules\extensions\domain\service\IExtensionDiscovery;

final class ExtensionDiscovery implements IExtensionDiscovery
{
    public function __construct(private readonly string $path)
    {
    }

    public function directories(): array
    {
        $directories = glob(rtrim($this->path, '/') . '/*/bin', GLOB_ONLYDIR) ?: [];

        // Каталоги с префиксом '_' — шаблоны.
        return array_values(array_filter(
            $directories,
            static fn (string $d): bool => !str_starts_with(basename(dirname($d)), '_') && is_file($d . '/manifest.json'),
        ));
    }
}
