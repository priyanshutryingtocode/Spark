import { lazy, Suspense } from "react";
import type { ReactNode } from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";

import { AuthProvider } from "./auth/AuthProvider";
import { ProtectedRoute } from "./auth/ProtectedRoute";
import { BackendProvider } from "./backend/BackendProvider";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { Layout } from "./components/Layout";
import { PAGES, PANELS, panelPath } from "./panels";
import "./styles.css";

const ComparePage = lazy(() => import("./pages/ComparePage").then(({ ComparePage: page }) => ({ default: page })));
const HistoryPage = lazy(() => import("./pages/HistoryPage").then(({ HistoryPage: page }) => ({ default: page })));
const LoginPage = lazy(() => import("./pages/LoginPage").then(({ LoginPage: page }) => ({ default: page })));
const LandingPage = lazy(() => import("./pages/LandingPage").then(({ LandingPage: page }) => ({ default: page })));
const SearchPage = lazy(() => import("./pages/SearchPage").then(({ SearchPage: page }) => ({ default: page })));
const SavedMatchesPage = lazy(() => import("./pages/SavedMatchesPage").then(({ SavedMatchesPage: page }) => ({ default: page })));

export function App() {
  return (
    <AuthProvider>
      <BackendProvider>
        <BrowserRouter>
          <ErrorBoundary>
            <Routes>
              <Route path="/" element={<LazyPage><LandingPage /></LazyPage>} />
              <Route path="/login" element={<LazyPage><LoginPage /></LazyPage>} />
              <Route path="/signup" element={<LazyPage><LoginPage initialMode="signup" /></LazyPage>} />
              <Route element={<ProtectedRoute />}>
                <Route element={<Layout />}>
                  {/* Panel pages have shareable URLs; bare panel paths redirect to Search. */}
                  {Object.values(PANELS).map((panel) => (
                    <Route key={panel.slug} path={panel.slug}>
                      <Route index element={<Navigate to={panelPath(panel.kind)} replace />} />
                      {PAGES.map((page) => (
                        <Route key={page.slug} path={page.slug} element={<PageFor slug={page.slug} />} />
                      ))}
                    </Route>
                  ))}

                  {/* Preserve legacy URLs; pre-panel runs belong to Creators. */}
                  <Route path="search" element={<Navigate to={panelPath("creator", "search")} replace />} />
                  <Route path="history" element={<Navigate to={panelPath("creator", "history")} replace />} />
                  <Route path="compare" element={<Navigate to={panelPath("creator", "compare")} replace />} />

                  <Route path="*" element={<Navigate to={panelPath("creator")} replace />} />
                </Route>
              </Route>
            </Routes>
          </ErrorBoundary>
        </BrowserRouter>
      </BackendProvider>
    </AuthProvider>
  );
}

function PageFor({ slug }: { slug: (typeof PAGES)[number]["slug"] }) {
  return (
    <LazyPage>
      {slug === "saved" ? <SavedMatchesPage />
        : slug === "history" ? <HistoryPage />
          : slug === "compare" ? <ComparePage />
            : <SearchPage />}
    </LazyPage>
  );
}

function LazyPage({ children }: { children: ReactNode }) {
  return <Suspense fallback={<div className="route-loading" role="status">Loading page…</div>}>{children}</Suspense>;
}
