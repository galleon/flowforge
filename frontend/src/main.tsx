import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { createBrowserRouter, Navigate, NavLink, Outlet, RouterProvider, useLocation } from "react-router";
import "@xyflow/react/dist/style.css";
import "./styles.css";
import { AuthProvider, atLeast, useAuth } from "./auth";
import { Icon, ToastProvider } from "./components/ui";
import { ApprovalBell } from "./components/ApprovalBell";
import { ApprovalsProvider } from "./lib/approvals";
import { Account } from "./pages/Account";
import { Approvals } from "./pages/Approvals";
import { Chat } from "./pages/Chat";
import { Connect } from "./pages/Connect";
import { PublicChat } from "./pages/PublicChat";
import { Login } from "./pages/Login";
import { Models } from "./pages/Models";
import { Overview } from "./pages/Overview";
import { Instances } from "./pages/Instances";
import { InstanceView } from "./pages/InstanceView";
import { Runs } from "./pages/Runs";
import { RunView } from "./pages/RunView";
import { ServiceDetail } from "./pages/ServiceDetail";
import { Services } from "./pages/Services";
import { Users } from "./pages/Users";
import { WorkflowEditor } from "./pages/WorkflowEditor";
import { Storage } from "./pages/Storage";
import { Workflows } from "./pages/Workflows";

function Shell() {
  const { user, ready, logout } = useAuth();
  const location = useLocation();
  if (!ready) return null;
  if (!user) return <Navigate to="/login" state={{ from: location.pathname + location.search }} replace />;
  // Keyed by account: a sign-in change starts every page afresh, so nothing the previous account
  // loaded or created (a new API token on show, say) stays on screen.
  return (
    <ApprovalsProvider key={user.id}>
    <div className="shell">
      <nav className="sidebar" aria-label="Main">
        <div className="brand">
          <span className="brand-mark">F</span> Flowforge
          <ApprovalBell />
        </div>
        <NavLink to="/overview" className="nav-link"><Icon name="grid" /> Overview</NavLink>
        <NavLink to="/chat" className="nav-link"><Icon name="chat" /> Chat</NavLink>
        <NavLink to="/services" className="nav-link"><Icon name="services" /> Services</NavLink>
        <NavLink to="/workflows" className="nav-link"><Icon name="workflows" /> Workflows</NavLink>
        <NavLink to="/instances" className="nav-link"><Icon name="instances" /> Instances</NavLink>
        <NavLink to="/runs" className="nav-link"><Icon name="runs" /> Runs</NavLink>
        {atLeast(user, "editor") && <NavLink to="/storage" className="nav-link"><Icon name="database" /> Storage</NavLink>}
        <NavLink to="/models" className="nav-link"><Icon name="sliders" /> Models</NavLink>
        {atLeast(user, "admin") && <NavLink to="/users" className="nav-link"><Icon name="users" /> Users</NavLink>}
        <div className="sidebar-foot">
          <small className="small-text" title={import.meta.env.VITE_GIT_SHA}>
            v{import.meta.env.VITE_VERSION} · {(import.meta.env.VITE_GIT_SHA || "dev").slice(0, 8)}
          </small>
          <div className="whoami">
            <strong>{user.full_name || user.email}</strong>
            {user.role}
          </div>
          <NavLink to="/account" className="nav-link"><Icon name="account" /> Account</NavLink>
          <button className="nav-link ghost" style={{ width: "100%", justifyContent: "flex-start", height: "auto" }} onClick={logout}>
            <Icon name="logout" /> Sign out
          </button>
        </div>
      </nav>
      <main className="main">
        <Outlet />
      </main>
    </div>
    </ApprovalsProvider>
  );
}

const router = createBrowserRouter([
  { path: "/login", element: <Login /> },
  { path: "/c/:key", element: <PublicChat /> },
  { path: "/connect", element: <Connect /> },
  {
    element: <Shell />,
    children: [
      { index: true, element: <Navigate to="/overview" replace /> },
      { path: "/approvals", element: <Approvals /> },
      { path: "/approvals/:id", element: <Approvals /> },
      { path: "/overview", element: <Overview /> },
      { path: "/chat", element: <Chat /> },
      { path: "/chat/:id", element: <Chat /> },
      { path: "/services", element: <Services /> },
      { path: "/services/:id", element: <ServiceDetail /> },
      { path: "/workflows", element: <Workflows /> },
      { path: "/workflows/:id", element: <WorkflowEditor /> },
      { path: "/instances", element: <Instances /> },
      { path: "/instances/:id", element: <InstanceView /> },
      { path: "/runs", element: <Runs /> },
      { path: "/runs/:id", element: <RunView /> },
      { path: "/users", element: <Users /> },
      { path: "/models", element: <Models /> },
      { path: "/storage", element: <Storage /> },
      { path: "/account", element: <Account /> },
      { path: "*", element: <Navigate to="/overview" replace /> },
    ],
  },
]);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <ToastProvider>
      <AuthProvider>
        <RouterProvider router={router} />
      </AuthProvider>
    </ToastProvider>
  </StrictMode>,
);
