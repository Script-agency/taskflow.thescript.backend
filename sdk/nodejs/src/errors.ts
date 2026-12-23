export class TaskflowError extends Error {}

export class ApiError extends TaskflowError {
  constructor(public readonly status: number, message: string) {
    super(message);
  }
}
