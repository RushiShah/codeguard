import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/api";
import { useApi } from "@/lib/useApi";

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("useApi", () => {
  it("returns data", async () => {
    const { result } = renderHook(() => useApi(async () => 5, []));
    expect(result.current.loading).toBe(true);
    await waitFor(() => expect(result.current.data).toBe(5));
    expect(result.current.loading).toBe(false);
    expect(result.current.error).toBeUndefined();
  });

  it("exposes ApiError", async () => {
    const { result } = renderHook(() =>
      useApi(async () => {
        throw new ApiError(404, "gone");
      }, []),
    );
    await waitFor(() => expect(result.current.error?.detail).toBe("gone"));
    expect(result.current.loading).toBe(false);
    expect(result.current.data).toBeUndefined();
  });

  it("wraps unknown errors", async () => {
    const { result } = renderHook(() =>
      useApi(async () => {
        throw new Error("boom");
      }, []),
    );
    await waitFor(() => expect(result.current.error).toBeInstanceOf(ApiError));
    expect(result.current.error?.detail).toBe("Request failed");
  });

  it("ignores a stale response after deps change", async () => {
    const first = deferred<string>();
    const second = deferred<string>();
    const { result, rerender } = renderHook(({ k }) => useApi(() => (k === 1 ? first.promise : second.promise), [k]), {
      initialProps: { k: 1 },
    });
    rerender({ k: 2 });
    await act(async () => second.resolve("new"));
    await waitFor(() => expect(result.current.data).toBe("new"));
    await act(async () => first.resolve("old"));
    expect(result.current.data).toBe("new");
  });

  it("does not update after unmount", async () => {
    const d = deferred<string>();
    const err = vi.spyOn(console, "error").mockImplementation(() => {});
    const { result, unmount } = renderHook(() => useApi(() => d.promise, []));
    unmount();
    await act(async () => d.resolve("x"));
    expect(result.current.data).toBeUndefined();
    err.mockRestore();
  });

  it("reload refetches", async () => {
    let n = 0;
    const fn = vi.fn(async () => ++n);
    const { result } = renderHook(() => useApi(fn, []));
    await waitFor(() => expect(result.current.data).toBe(1));
    act(() => result.current.reload());
    await waitFor(() => expect(result.current.data).toBe(2));
    expect(fn).toHaveBeenCalledTimes(2);
  });
});
