import { timingSafeEqual } from "node:crypto";
import express, { RequestHandler, Router } from "express";
import { z } from "zod";

export const eventSchema = z.object({
  eventId: z.string().min(1),
  eventType: z.string().min(1),
  timestamp: z.string(),
  payload: z.record(z.unknown()),
});
export type EventEnvelope = z.infer<typeof eventSchema>;

export const requireToken: RequestHandler = (req, res, next) => {
  const expected = Buffer.from(process.env.EXTENSION_TOKEN ?? "");
  const given = Buffer.from(req.header("X-Extension-Token") ?? "");
  if (expected.length === 0 || expected.length !== given.length || !timingSafeEqual(expected, given)) {
    res.status(401).json({ error: "Unauthorized" });
    return;
  }
  next();
};

export function eventsRouter(handler: (event: EventEnvelope) => Promise<void> | void, limit = 10000): Router {
  const router = Router();
  const done = new Set<string>();
  const running = new Set<string>();

  router.post("/__events", requireToken, express.json(), async (req, res) => {
    const parsed = eventSchema.safeParse(req.body);
    if (!parsed.success) {
      res.status(422).json({ error: "Invalid event" });
      return;
    }
    const { eventId } = parsed.data;
    if (done.has(eventId)) {
      res.json({ status: "duplicate" });
      return;
    }
    if (running.has(eventId)) {
      res.status(409).json({ error: "Event is being processed" });
      return;
    }
    running.add(eventId);
    try {
      await handler(parsed.data);
      done.add(eventId);
      if (done.size > limit) done.delete(done.values().next().value as string);
      res.json({ status: "ok" });
    } catch (error) {
      console.error(error);
      res.status(500).json({ error: "Handler failed" });
    } finally {
      running.delete(eventId);
    }
  });

  return router;
}
