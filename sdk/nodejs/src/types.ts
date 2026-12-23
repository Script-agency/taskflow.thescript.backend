export interface ContractError { code: string; message: string }

export interface ContractResponse<T = unknown> {
  success: boolean;
  data: T | null;
  error: ContractError | null;
  meta: { extension: string; version: string; processingTime: number };
}
