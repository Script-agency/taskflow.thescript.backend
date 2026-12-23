import express from "express";
import { eventsRouter, healthRouter, requireToken, respond } from "taskflow-ext";

const NAME = "simple-extension";
const VERSION = "1.0.0";
const app = express();

app.use(healthRouter(NAME, VERSION));
app.use(eventsRouter((event) => console.log("Событие", event.eventType, event.eventId)));
app.get(`/api/ext/${NAME}/ping`, requireToken, (_req, res) => {
  res.json(respond(NAME, VERSION, Date.now(), { pong: true }));
});

app.listen(8083, "0.0.0.0");
