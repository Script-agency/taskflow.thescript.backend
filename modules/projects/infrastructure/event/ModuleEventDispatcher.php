<?php

declare(strict_types=1);

namespace modules\projects\infrastructure\event;

use modules\projects\domain\event\IEventDispatcher;
use modules\projects\domain\event\IProjectDomainEvent;

/**
 * Рассылает доменные события зарегистрированным обработчикам (listener'ам)
 *
 * Обработчики можно передать двумя способами:
 * - готовый массив вида `[EventClass::class => [[object, methodName], ...]]`
 *   (обычный режим), либо
 * - **callable** `(string $eventClass): array`, который возвращает список
 *   обработчиков для указанного класса события (ленивый режим).
 *
 * **Ленивый режим** избавляет от жадного разрешения зависимостей (DI)
 * обработчиков в момент конструирования диспетчера. Это важно, потому что
 * граф зависимостей самого обработчика может ссылаться на этот же
 * диспетчер событий - и тогда получается циклическая зависимость.
 * Список обработчиков для каждого класса события разрешается не более
 * одного раза - при первом dispatch.
 */
class ModuleEventDispatcher implements IEventDispatcher
{
    /** @var array|callable */
    private mixed $listenerSource;

    /**
     * Кэш разрешённых обработчиков по классу события.
     * `null` до первого ленивого разрешения.
     *
     * @var ?array<string, array>
     */
    private ?array $listenerCache = null;

    /**
     * array: `[EventClass::class => [[object, 'methodName'], ...]]`
     * callable: `fn(string $eventClass): array` - вызывается один раз
     * на каждый класс события
     * @param array|callable $listeners
     */
    public function __construct(array|callable $listeners = [])
    {
        $this->listenerSource = $listeners;
    }

    public function dispatch(IProjectDomainEvent $event): void
    {
        $eventClass = get_class($event);
        $listeners  = $this->getListeners($eventClass);

        foreach ($listeners as $listener) {
            if (is_callable($listener)) {
                $listener($event);
            } elseif (is_object($listener) && method_exists($listener, 'handle')) {
                $listener->handle($event);
            }
        }
    }

    /**
     * Возвращает список обработчиков для $eventClass,
     * при необходимости разрешая его лениво.
     *
     * @param string $eventClass
     * @return array
     */
    private function getListeners(string $eventClass): array
    {
        // -------------------- Режим готового массива --------------------
        if (is_array($this->listenerSource)) {
            if ($this->listenerCache === null) {
                $this->listenerCache = $this->listenerSource;
            }
            return $this->listenerCache[$eventClass] ?? [];
        }

        // -------------------- Ленивый режим (callable) --------------------
        if ($this->listenerCache === null) {
            $this->listenerCache = [];
        }

        if (!array_key_exists($eventClass, $this->listenerCache)) {
            /** @var array $resolved */
            $resolved = ($this->listenerSource)($eventClass);
            $this->listenerCache[$eventClass] = $resolved;
        }

        return $this->listenerCache[$eventClass];
    }
}
