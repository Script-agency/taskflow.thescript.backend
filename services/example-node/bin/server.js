const express = require("express");
const { eventsRouter, healthRouter, requireToken, respond } = require("taskflow-ext");

const NAME = "example-node";
const VERSION = "1.0.0";
const app = express();

app.use(healthRouter(NAME, VERSION));
app.use(eventsRouter((event) => console.log("Событие", event.eventType, event.eventId)));
app.get(`/api/ext/${NAME}/ping`, requireToken, (_req, res) => {
  res.json(respond(NAME, VERSION, Date.now(), { pong: true }));
});

app.listen(8082, "0.0.0.0");
