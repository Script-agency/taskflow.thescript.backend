<?php

declare(strict_types=1);

use modules\extensions\domain\repository\IExtensionRepository;
use modules\extensions\infrastructure\repository\DbExtensionRepository;
use modules\extensions\application\service\ExtensionCommandService;
use modules\extensions\domain\service\IExtensionDiscovery;
use modules\extensions\domain\service\IExtensionManifestParser;
use modules\extensions\domain\service\IExtensionRegistry;
use modules\extensions\domain\valueObject\ContractVersion;
use modules\extensions\infrastructure\service\ExtensionDiscovery;
use modules\extensions\infrastructure\service\ExtensionRegistry;
use modules\extensions\infrastructure\service\FileSystemManifestParser;
use modules\extensions\domain\service\IExtensionRuntime;
use modules\extensions\infrastructure\service\DockerExtensionRuntime;

$container = Yii::$container;

$container->setSingleton(IExtensionRepository::class, DbExtensionRepository::class);
$container->setSingleton(IExtensionManifestParser::class, FileSystemManifestParser::class);
$container->setSingleton(IExtensionRegistry::class, ExtensionRegistry::class);
$container->setSingleton(IExtensionDiscovery::class, fn () => new ExtensionDiscovery(
    Yii::getAlias('@app/services'),
));
$container->setSingleton(ExtensionCommandService::class, fn () => new ExtensionCommandService(
    $container->get(IExtensionManifestParser::class),
    $container->get(IExtensionRegistry::class),
    ContractVersion::fromString('1.0'),
));
$container->setSingleton(IExtensionRuntime::class, DockerExtensionRuntime::class);
