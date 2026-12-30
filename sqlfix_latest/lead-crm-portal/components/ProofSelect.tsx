/** Proven or verified leads. Unset lets the server pick what the plan is for. */
export const requireNeed = (value: string) => (value ? value === "yes" : undefined);

export function ProofSelect({ id, value, onChange }: { id: string; value: string; onChange: (value: string) => void }) {
  return (
    <div>
      <label className="field-label" htmlFor={id}>Proof of need</label>
      <select id={id} className="select" value={value} onChange={(e) => onChange(e.target.value)} aria-describedby={`${id}-hint`}>
        <option value="">What my plan is for</option>
        <option value="yes">Only with proof (uses proven leads)</option>
        <option value="no">Not needed (uses verified leads)</option>
      </select>
      <p id={`${id}-hint`} className="field-hint">Proof needs a choice under “What you sell”.</p>
    </div>
  );
}
