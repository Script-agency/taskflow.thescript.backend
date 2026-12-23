<?php

declare(strict_types=1);

namespace modules\extensions\infrastructure\service;

use core\application\port\IEventDispatcher;
use modules\extensions\domain\entity\Extension;
use modules\extensions\domain\event\ExtensionRegisteredEvent;
use modules\extensions\domain\repository\IExtensionRepository;
use modules\extensions\domain\service\IExtensionRegistry;

final class ExtensionRegistry implements IExtensionRegistry
{
    public function __construct(
        private readonly IExtensionRepository $repository,
        private readonly IEventDispatcher $dispatcher,
    ) {
    }

    public function get(string $name): ?Extension
    {
        return $this->repository->findByName($name);
    }

    public function register(Extension $extension): Extension
    {
        $previous = $this->repository->findByName($extension->name);
        $saved = $this->repository->save($extension);

        // Повторная регистрация той же версии событие не порождает.
        if ($previous === null || $previous->version !== $saved->version) {
            $this->dispatcher->dispatch(new ExtensionRegisteredEvent($saved->name, $saved->version));
        }

        return $saved;
    }
}
