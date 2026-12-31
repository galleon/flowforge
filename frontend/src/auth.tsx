import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { api, getToken, setToken, TOKEN_KEY, unauthorized, type Role, type User } from "./api";

interface AuthState {
  user: User | null;
  ready: boolean;
  login: (email: string, password: string) => Promise<void>;
  logout: () => void;
  /** Ask the server who the stored token signs in, and show that account. */
  refresh: () => Promise<void>;
}

const AuthCtx = createContext<AuthState>(null!);
export const useAuth = () => useContext(AuthCtx);

const RANK: Record<Role, number> = { viewer: 0, editor: 1, admin: 2 };
export const atLeast = (user: User | null, role: Role) => !!user && RANK[user.role] >= RANK[role];
/** Same rule as the backend (deps.can_edit). */
export const canEdit = (user: User | null, ownerId: string | null) =>
  !!user && (user.role === "admin" || (user.role === "editor" && ownerId === user.id));

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [ready, setReady] = useState(false);
  // Each change of who is signed in (first load, refresh, sign-in, sign-out) takes a new number,
  // and an answer from /auth/me counts only if no newer change started while it was on its way:
  // otherwise a slow answer for an earlier account would replace the one signed in since.
  const generation = useRef(0);

  const logout = useCallback(() => {
    generation.current++;
    setToken(null);
    setUser(null);
    setReady(true);
  }, []);

  /** Ask the server who the stored token signs in. Until it answers, nothing is shown, so a page
   * never shows one account while acting as another. */
  const refresh = useCallback(async () => {
    const mine = ++generation.current;
    if (!getToken()) {
      setUser(null);
      setReady(true);
      return;
    }
    setReady(false);
    let me: User | null = null;
    try {
      me = await api.get<User>("/auth/me");
    } catch {
      /* a 401 signs out through the unauthorized event; other errors show the sign-in page */
    }
    if (mine !== generation.current) return;
    setUser(me);
    setReady(true);
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    // Only a 401 for the token stored now signs out: one for a token replaced since (an answer
    // still on its way when another tab signed in) must not remove the new one.
    const onUnauthorized = (e: Event) => {
      if ((e as CustomEvent<string | null>).detail === getToken()) logout();
    };
    unauthorized.addEventListener("unauthorized", onUnauthorized);
    return () => unauthorized.removeEventListener("unauthorized", onUnauthorized);
  }, [logout]);

  // Every tab shares the stored token: a sign-in or sign-out in another tab changes who this tab
  // acts as, so it shows that account too instead of the one it loaded with.
  useEffect(() => {
    const onStorage = (e: StorageEvent) => {
      if (e.key === null || e.key === TOKEN_KEY) void refresh();
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [refresh]);

  const login = useCallback(async (email: string, password: string) => {
    // Numbered before the request: if another tab signs in while it is on its way, that newer
    // sign-in stands, and this one's token is never stored.
    const mine = ++generation.current;
    const { access_token } = await api.post<{ access_token: string }>("/auth/login", { email, password });
    if (mine !== generation.current) return;
    setToken(access_token);
    try {
      const me = await api.get<User>("/auth/me");
      if (mine === generation.current) setUser(me);
    } finally {
      if (mine === generation.current) setReady(true);
    }
  }, []);

  return <AuthCtx.Provider value={{ user, ready, login, logout, refresh }}>{children}</AuthCtx.Provider>;
}
