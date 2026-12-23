import axios from "axios";
import { ApiError } from "./errors";

export class CoreClient {
  constructor(
    private readonly baseUrl = process.env.CORE_API_URL ?? "http://webserver",
    private readonly token = process.env.EXTENSION_TOKEN ?? "",
  ) {}

  async request<T>(method: string, url: string, authorization?: string, data?: unknown): Promise<T> {
    const headers: Record<string, string> = { "X-Extension-Token": this.token };
    if (authorization) headers.Authorization = authorization;
    try {
      const response = await axios.request<T>({ method, url, baseURL: this.baseUrl, headers, data, timeout: 5000 });
      return response.data;
    } catch (error) {
      if (axios.isAxiosError(error)) throw new ApiError(error.response?.status ?? 0, error.message);
      throw error;
    }
  }
}
