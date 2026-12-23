# Контекст сборки — корень репозитория.
FROM node:20-slim
COPY sdk/nodejs /app/sdk/nodejs
RUN cd /app/sdk/nodejs && npm install && npm run build
COPY services/example-node/bin /app/services/example-node/bin
WORKDIR /app/services/example-node/bin
RUN npm install --omit=dev
USER node
EXPOSE 8082
CMD ["node", "server.js"]
