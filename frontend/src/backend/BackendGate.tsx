import { useBackend } from "./BackendProvider";

export function BackendGate() {
  const { status, error, wake } = useBackend();
  const isWaking = status === "waking";
  return (
    <section className="backend-gate" aria-labelledby="backend-gate-title">
      <header className="backend-gate-header">
        <a className="backend-gate-brand" href="/" aria-label="Spark home">
          <img src="/logo-mark.png" alt="" width="30" height="30" />
          <span>Spark</span>
        </a>
        <span className="backend-gate-edition">Creator and company intelligence</span>
      </header>
      <div className="backend-gate-main">
        <p className="eyebrow">Workspace status</p>
        <h1 id="backend-gate-title">Backend resting</h1>
        <p className="backend-gate-copy">
          The matching service sleeps when idle. Start it; it should be ready in about a minute.
        </p>
        <button
          type="button"
          className="btn btn-primary backend-gate-button"
          onClick={() => void wake()}
          disabled={isWaking}
          aria-busy={isWaking}
        >
          {isWaking ? "Waking backend..." : "Start backend"}
        </button>
        <p className={`backend-gate-status ${status === "error" ? "backend-gate-status-error" : ""}`} role="status" aria-live="polite">
          {isWaking
            ? "Waking up. Keep this tab open."
            : status === "error"
              ? (error ?? "The backend did not start.")
              : "The app continues automatically once it is online."}
        </p>
      </div>
      <footer className="backend-gate-footer">
        <span>Workspace access resumes automatically</span>
        <span>Service status <i className={`backend-gate-dot backend-gate-dot-${status}`} aria-hidden="true" /></span>
      </footer>
    </section>
  );
}
