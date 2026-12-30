import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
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

  const logout = useCallback(() => {
    setToken(null);
    setUser(null);
  }, []);

  useEffect(() => {
    if (!getToken()) {
      setReady(true);
      return;
    }
    api.get<User>("/auth/me").then(setUser).catch(() => setToken(null)).finally(() => setReady(true));
  }, []);

  useEffect(() => {
    const onUnauthorized = () => logout();
    unauthorized.addEventListener("unauthorized", onUnauthorized);
    return () => unauthorized.removeEventListener("unauthorized", onUnauthorized);
  }, [logout]);

  const refresh = useCallback(async () => {
    if (!getToken()) return setUser(null);
    try {
      setUser(await api.get<User>("/auth/me"));
    } catch {
      /* a 401 signs out through the unauthorized event */
    }
  }, []);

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
    const { access_token } = await api.post<{ access_token: string }>("/auth/login", { email, password });
    setToken(access_token);
    setUser(await api.get<User>("/auth/me"));
  }, []);

  return <AuthCtx.Provider value={{ user, ready, login, logout, refresh }}>{children}</AuthCtx.Provider>;
}
