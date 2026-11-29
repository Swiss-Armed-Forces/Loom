import { ResponseError } from "@app/api";

/**
 * Unwraps whatever a failed API call threw into something worth showing a user.
 *
 * A `ResponseError` carries the response rather than the message, so the body is
 * read for FastAPI's `detail`; everything else falls back to the message, and then
 * to the value itself.
 */
export const getErrorMessage = async (error: unknown): Promise<string> => {
    if (error instanceof ResponseError) {
        try {
            const errorData = await error.response.json();
            return errorData?.detail ?? JSON.stringify(errorData);
        } catch {
            return error.message || "Unknown error";
        }
    }
    return error instanceof Error ? error.message : String(error);
};
