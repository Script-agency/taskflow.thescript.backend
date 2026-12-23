import express from 'express';
import pino from 'pino';
import { createEventMiddleware, health, success } from '@taskflow/extensions-sdk';

const app = express();
const logger = pino();
const port = Number(process.env.PORT ?? 8082);
const extensionToken = process.env.EXTENSION_TOKEN ?? 'local-node-extension-token';
app.use(express.json({ limit: '1mb' }));

app.get('/health', (_request, response) => {
    response.status(200).json(health('example-node', '1.0.0'));
});

app.post('/__events', createEventMiddleware({
    token: extensionToken,
    onEvent: async (event) => {
        logger.info({ eventId: event.eventId, eventType: event.eventType }, 'Processed extension event');
    },
}));

app.get('/api/example', (_request, response) => {
    response.json(success({ extension: 'example-node', message: 'Node extension is ready' }));
});

app.use((_request, response) => {
    response.status(404).json({
        success: false,
        data: null,
        error: { code: 'NOT_FOUND', message: 'Route not found' },
        meta: null,
    });
});

app.use((error: unknown, _request: express.Request, response: express.Response, _next: express.NextFunction) => {
    logger.error({ error }, 'Unhandled extension error');
    response.status(500).json({
        success: false,
        data: null,
        error: { code: 'INTERNAL_ERROR', message: 'Internal extension error' },
        meta: null,
    });
});

app.listen(port, '0.0.0.0', () => logger.info({ port }, 'example-node listening'));
