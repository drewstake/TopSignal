import { lazy } from "react";
import { Navigate, createBrowserRouter, redirect } from "react-router-dom";
import { AppShell } from "./AppShell";
import { RouteErrorPage } from "./RouteErrorPage";
import { AccountAccess } from "./AccountAccess";
import { ScannerAlerts } from "../pages/scanner/ScannerAlerts";

const ScannerPage = lazy(() => import("../pages/scanner/ScannerPage").then(m => ({ default: m.ScannerPage })));
const HealthPage = lazy(() => import("../pages/health/HealthPage"));
const TerminalPage = lazy(() => import("../pages/terminal/TerminalPage"));
const RecordersPage = lazy(() => import("../pages/recorders/RecordersPage").then(m => ({ default: m.RecordersPage })));

const DashboardPage = lazy(() =>
  import("../pages/dashboard/DashboardPage").then((module) => ({ default: module.DashboardPage })),
);
const TradesPage = lazy(() =>
  import("../pages/trades/TradesPage").then((module) => ({ default: module.TradesPage })),
);
const ExpensesPage = lazy(() =>
  import("../pages/expenses/ExpensesPage").then((module) => ({ default: module.ExpensesPage })),
);
const BotPage = lazy(() =>
  import("../pages/bot/BotPage").then((module) => ({ default: module.BotPage })),
);
const BotForwardResultsPage = lazy(() =>
  import("../pages/bot/BotForwardResultsPage").then((module) => ({ default: module.BotForwardResultsPage })),
);
const AppearancePage = lazy(() =>
  import("../pages/themes/ThemePage").then((module) => ({ default: module.AppearancePage })),
);
export const router = createBrowserRouter([
  {
    path: "/bot-results/:botId",
    element: <AccountAccess><ScannerAlerts /><BotForwardResultsPage /></AccountAccess>,
    errorElement: <RouteErrorPage fullScreen />,
  },
  {
    path: "/",
    element: <AccountAccess><AppShell /></AccountAccess>,
    errorElement: <RouteErrorPage fullScreen />,
    children: [
      {
        index: true,
        element: <DashboardPage />,
        errorElement: <RouteErrorPage />,
      },
      {
        path: "dashboard",
        element: <DashboardPage />,
        errorElement: <RouteErrorPage />,
      },
      {
        path: "accounts",
        loader: ({ request }) => redirect(`/dashboard${new URL(request.url).search}`),
      },
      {
        path: "trades",
        element: <TradesPage />,
        errorElement: <RouteErrorPage />,
      },
      {
        path: "expenses",
        element: <ExpensesPage />,
        errorElement: <RouteErrorPage />,
      },
      {
        path: "terminal",
        element: <TerminalPage />,
        errorElement: <RouteErrorPage />,
      },
      {
        path: "bot",
        element: <BotPage />,
        errorElement: <RouteErrorPage />,
      },
      {
        path: "scanner",
        element: <ScannerPage />,
        errorElement: <RouteErrorPage />,
      },
      {
        path: "health",
        element: <HealthPage />,
        errorElement: <RouteErrorPage />,
      },
      {
        path: "recorders",
        element: <RecordersPage />,
        errorElement: <RouteErrorPage />,
      },
      {
        path: "backtesting",
        loader: ({ request }) => {
          const query = new URL(request.url).searchParams;
          query.set("view", "signals");
          return redirect(`/recorders?${query}`);
        },
      },
      {
        path: "logs",
        loader: ({ request }) => {
          const query = new URL(request.url).searchParams;
          query.set("view", "logs");
          return redirect(`/bot?${query}`);
        },
      },
      {
        path: "appearance",
        element: <AppearancePage />,
        errorElement: <RouteErrorPage />,
      },
      {
        path: "themes",
        loader: ({ request }) => redirect(`/appearance${new URL(request.url).search}`),
      },
      {
        path: "data",
        loader: ({ request }) => redirect(`/dashboard${new URL(request.url).search}`),
      },
    ],
  },
  {
    path: "*",
    element: <Navigate to="/" replace />,
  },
]);
