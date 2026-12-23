<?php

declare(strict_types=1);

namespace modules\extensions\domain\service;

interface IExtensionDiscovery
{
    /**
     * @return string[] каталоги расширений, содержащие manifest.json
     */
    public function directories(): array;
}
