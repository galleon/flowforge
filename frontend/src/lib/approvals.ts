// How many approval requests wait for the signed-in user (nav badge): polled, and refreshed at once
// when this tab decides one.
import { useEffect, useState } from "react";
import { api, type Approval } from "../api";

const CHANGED = "flowforge:approvals";

export function approvalsChanged(): void {
  window.dispatchEvent(new Event(CHANGED));
}

export function usePendingCount(enabled: boolean): number {
  const [count, setCount] = useState(0);
  useEffect(() => {
    if (!enabled) return;
    let live = true;
    const load = () => api.get<Approval[]>("/approvals?mine=true").then((a) => live && setCount(a.length)).catch(() => {});
    load();
    const t = setInterval(load, 20_000);
    window.addEventListener(CHANGED, load);
    return () => {
      live = false;
      clearInterval(t);
      window.removeEventListener(CHANGED, load);
    };
  }, [enabled]);
  return count;
}

/** "in 3 h", "in 2 days", "overdue". */
export function timeLeft(iso: string | null): string | null {
  if (!iso) return null;
  const s = (new Date(iso).getTime() - Date.now()) / 1000;
  if (s <= 0) return "expiring";
  if (s < 3600) return `in ${Math.max(1, Math.round(s / 60))} min`;
  if (s < 2 * 86400) return `in ${Math.round(s / 3600)} h`;
  return `in ${Math.round(s / 86400)} days`;
}
