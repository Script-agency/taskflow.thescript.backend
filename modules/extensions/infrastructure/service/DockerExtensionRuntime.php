<?php

declare(strict_types=1);

namespace modules\extensions\infrastructure\service;

use modules\extensions\domain\service\IExtensionRuntime;
use RuntimeException;

/**
 * Управляет готовым контейнером taskflow-ext-<name> через Docker Engine API.
 */
final class DockerExtensionRuntime implements IExtensionRuntime
{
    public function control(string $name, string $operation): void
    {
        $curl = curl_init('http://localhost/containers/taskflow-ext-' . rawurlencode($name) . '/' . $operation);
        curl_setopt_array($curl, [
            CURLOPT_UNIX_SOCKET_PATH => '/var/run/docker.sock',
            CURLOPT_POST => true,
            CURLOPT_POSTFIELDS => '',
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_TIMEOUT => 30,
        ]);
        $body = curl_exec($curl);
        $code = (int)curl_getinfo($curl, CURLINFO_RESPONSE_CODE);
        $error = curl_error($curl);
        curl_close($curl);

        if ($body === false) {
            throw new RuntimeException("Docker недоступен: {$error}");
        }
        // 304: контейнер уже в нужном состоянии.
        if ($code !== 204 && $code !== 304) {
            throw new RuntimeException("Docker вернул {$code}: " . trim((string)$body));
        }
    }
}
