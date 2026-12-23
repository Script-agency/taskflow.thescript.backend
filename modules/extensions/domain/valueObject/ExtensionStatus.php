<?php

declare(strict_types=1);

namespace modules\extensions\domain\valueObject;

enum ExtensionStatus: string
{
    case Inactive = 'inactive';
    case Active = 'active';
    case Error = 'error';
}
