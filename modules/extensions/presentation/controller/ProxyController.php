<?php

declare(strict_types=1);

namespace modules\extensions\presentation\controller;

use modules\extensions\domain\repository\IExtensionRepository;
use Yii;
use yii\httpclient\Client;
use yii\web\Controller;
use yii\web\NotFoundHttpException;
use yii\web\Response;

/** Forwards CRM extension API requests to the registered extension service. */
final class ProxyController extends Controller {
    /**
     * Proxies the incoming request to the selected extension.
     *
     * @param string $name Registered extension name.
     * @param string $path Extension-relative path.
     */
    public function actionRequest(string $name, string $path = ''): Response {
        /** @var IExtensionRepository $repository */
        $repository = Yii::$container->get(IExtensionRepository::class);
        $extension = $repository->findByName($name);
        if ($extension === null) {
            throw new NotFoundHttpException('Extension not found.');
        }

        $request = Yii::$app->request;
        $targetUrl = rtrim($extension->getBaseUrl(), '/') . '/' . ltrim($path, '/');
        $queryString = http_build_query($request->getQueryParams());
        if ($queryString !== '') {
            $targetUrl .= '?' . $queryString;
        }
        $headers = [];
        foreach (['Authorization', 'Accept', 'Content-Type'] as $headerName) {
            $headerValue = $request->headers->get($headerName);
            if ($headerValue !== null) {
                $headers[$headerName] = $headerValue;
            }
        }

        $client = new Client(['transport' => 'yii\\httpclient\\CurlTransport']);
        $outgoing = $client->createRequest()
            ->setMethod($request->method)
            ->setUrl($targetUrl)
            ->addHeaders($headers);

        if (!in_array(strtoupper($request->method), ['GET', 'HEAD'], true)) {
            $outgoing->setContent($request->getRawBody());
        }

        $upstream = $outgoing->send();
        $response = Yii::$app->response;
        $response->statusCode = $upstream->statusCode;
        $response->format = Response::FORMAT_RAW;
        $contentType = $upstream->headers->get('Content-Type');
        if ($contentType !== null) {
            $response->headers->set('Content-Type', $contentType);
        }
        $response->content = $upstream->content;

        return $response;
    }
}
