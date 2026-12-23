<?php

declare(strict_types=1);

namespace modules\extensions\domain\service;

use RuntimeException;

interface IExtensionRuntime
{
    /**
     * @param 'start'|'stop'|'restart' $operation
     * @throws RuntimeException
     */
    public function control(string $name, string $operation): void;
}
