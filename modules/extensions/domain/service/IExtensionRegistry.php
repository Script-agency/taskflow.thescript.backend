<?php

declare(strict_types=1);

namespace modules\extensions\domain\service;

use modules\extensions\domain\entity\Extension;

interface IExtensionRegistry
{
    public function get(string $name): ?Extension;

    public function register(Extension $extension): Extension;
}
