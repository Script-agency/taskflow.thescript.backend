<?php

declare(strict_types=1);

namespace modules\extensions\application\service;

use modules\extensions\application\dto\ExtensionDto;
use modules\extensions\domain\exception\IncompatibleContractException;
use modules\extensions\domain\service\IExtensionManifestParser;
use modules\extensions\domain\service\IExtensionRegistry;
use modules\extensions\domain\valueObject\ContractVersion;

final class ExtensionCommandService
{
    public function __construct(
        private readonly IExtensionManifestParser $parser,
        private readonly IExtensionRegistry $registry,
        private readonly ContractVersion $coreVersion,
    ) {
    }

    public function register(string $directory): ExtensionDto
    {
        $extension = $this->parser->parse($directory);

        if (!$extension->contractVersion->isCompatibleWith($this->coreVersion)) {
            throw new IncompatibleContractException(
                "Контракт {$extension->contractVersion->toString()} несовместим с ядром {$this->coreVersion->toString()}."
            );
        }

        return ExtensionDto::fromEntity($this->registry->register($extension));
    }
}
