<?php

declare(strict_types=1);

namespace modules\extensions\domain\exception;

use RuntimeException;

final class ManifestValidationException extends RuntimeException
{
    /**
     * @param string[] $errors
     */
    public function __construct(public readonly array $errors)
    {
        parent::__construct('Ошибка манифеста: ' . implode('; ', $errors));
    }
}
