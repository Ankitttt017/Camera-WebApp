/** Analytics page: placeholder for now; charts and reports will be added here. */
export function AnalyticsPage({ onBack }: { onBack?: () => void }) {
  return (
    <div className="st-page">
      <header className="st-head">
        <div className="st-head-title">
          {onBack && (
            <button type="button" className="er-btn er-btn-secondary" onClick={onBack}>← Back to Live</button>
          )}
          <div>
            <h1>Analytics</h1>
            <p>Downtime trends and reports across machines.</p>
          </div>
        </div>
      </header>

      <div className="st-body">
        <section className="st-section">
          <div className="st-card">
            <h3>Coming soon</h3>
            <p>This section is being built. Analytics will appear here.</p>
          </div>
        </section>
      </div>
    </div>
  );
}
