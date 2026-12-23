import { Router } from "express";
import { ContractError, ContractResponse } from "./types";

export function respond<T>(
  extension: string,
  version: string,
  started: number,
  data: T | null,
  error: ContractError | null = null,
): ContractResponse<T> {
  const meta = { extension, version, processingTime: Date.now() - started };
  return { success: error === null, data, error, meta };
}

export function healthRouter(extension: string, version: string): Router {
  return Router().get("/health", (_req, res) => {
    res.json({ status: "ok", extension, version });
  });
}
