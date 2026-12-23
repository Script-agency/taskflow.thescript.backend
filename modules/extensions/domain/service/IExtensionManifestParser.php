<?php

declare(strict_types=1);

namespace modules\extensions\domain\service;

use modules\extensions\domain\entity\Extension;

interface IExtensionManifestParser
{
    /**
     * Читает manifest.json из каталога расширения.
     */
    public function parse(string $directory): Extension;
}
