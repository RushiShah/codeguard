"use client";

import { useEffect, useState } from "react";

export const SCAN_POLL_INTERVAL_MS = 5000;
export const SCAN_POLL_MAX = 120;

/**
 * While `active`, calls `refresh` every 5 s, at most 120 times. Returns true once the limit was
 * hit. Stops when `active` turns false and on unmount.
 */
export function usePolling(active: boolean, refresh: () => void): boolean {
  const [exhausted, setExhausted] = useState(false);

  useEffect(() => {
    if (!active) return;
    let count = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const step = () => {
      count += 1;
      refresh();
      if (count >= SCAN_POLL_MAX) {
        timer = undefined;
        setExhausted(true);
        return;
      }
      timer = setTimeout(step, SCAN_POLL_INTERVAL_MS);
    };
    setExhausted(false);
    timer = setTimeout(step, SCAN_POLL_INTERVAL_MS);
    return () => {
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [active, refresh]);

  return exhausted;
}

export function isFinalScan(status: string): boolean {
  return status !== "queued" && status !== "running";
}
