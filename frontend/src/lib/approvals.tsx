// The approval requests waiting for the signed-in user, live: one stream for the whole app. It drives
// the bell (count and list), a toast when a new request arrives, and the tab title ("(2) Flowforge").
import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { useNavigate } from "react-router";
import { api, readEvents, type Approval } from "../api";
import { useToast } from "../components/ui";

const CHANGED = "flowforge:approvals";
const BASE_TITLE = "Flowforge";

/** Something here decided a request: refresh now (the stream also says so, a moment later). */
export function approvalsChanged(): void {
  window.dispatchEvent(new Event(CHANGED));
}

interface Pending {
  list: Approval[];
  /** False until the first list arrived. */
  ready: boolean;
}

const Ctx = createContext<Pending>({ list: [], ready: false });
export const usePending = () => useContext(Ctx);

export function ApprovalsProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<Pending>({ list: [], ready: false });
  // (refs: the stream stays open across navigations)
  const pushToast = useToast();
  const nav = useNavigate();
  const toast = useRef(pushToast);
  const navigate = useRef(nav);
  toast.current = pushToast;
  navigate.current = nav;
  const known = useRef<Set<string> | null>(null); // ids seen so far; null before the first list

  useEffect(() => {
    const ctrl = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const apply = (list: Approval[]) => {
      if (known.current) {
        const fresh = list.filter((a) => !known.current!.has(a.id));
        if (fresh.length === 1) {
          const a = fresh[0];
          toast.current(`${a.workflow_title}${a.requested_by ? ` · run by ${a.requested_by}` : ""}`, "info", {
            title: `Approval needed: ${a.title}`, ms: 15_000,
            action: { label: "Review", onClick: () => navigate.current(`/approvals/${a.id}`) },
          });
        } else if (fresh.length > 1) {
          toast.current(fresh.map((a) => a.title).join("\n"), "info", {
            title: `${fresh.length} new approval requests`, ms: 15_000,
            action: { label: "Review", onClick: () => navigate.current("/approvals") },
          });
        }
      }
      known.current = new Set(list.map((a) => a.id));
      setState({ list, ready: true });
    };
    const fetchOnce = () => api.get<Approval[]>("/approvals?mine=true").then(apply).catch(() => {});
    const connect = async (attempt: number) => {
      try {
        await readEvents("/approvals/events", (e) => e.event === "pending" && apply(e.data as Approval[]), ctrl.signal);
        if (!ctrl.signal.aborted) timer = setTimeout(() => connect(0), 1000); // closed by the server: reopen
      } catch {
        if (ctrl.signal.aborted) return;
        fetchOnce(); // meanwhile, a plain read
        timer = setTimeout(() => connect(attempt + 1), Math.min(30_000, 2000 * 2 ** attempt));
      }
    };
    connect(0);
    window.addEventListener(CHANGED, fetchOnce);
    return () => {
      ctrl.abort();
      clearTimeout(timer);
      window.removeEventListener(CHANGED, fetchOnce);
    };
  }, []);

  const count = state.list.length;
  useEffect(() => {
    document.title = count ? `(${count}) ${BASE_TITLE}` : BASE_TITLE;
  }, [count]);
  useEffect(() => () => { document.title = BASE_TITLE; }, []);

  return <Ctx.Provider value={state}>{children}</Ctx.Provider>;
}

/** "in 3 h", "in 2 days", "expiring". */
export function timeLeft(iso: string | null): string | null {
  if (!iso) return null;
  const s = (new Date(iso).getTime() - Date.now()) / 1000;
  if (s <= 0) return "expiring";
  if (s < 3600) return `in ${Math.max(1, Math.round(s / 60))} min`;
  if (s < 2 * 86400) return `in ${Math.round(s / 3600)} h`;
  return `in ${Math.round(s / 86400)} days`;
}
