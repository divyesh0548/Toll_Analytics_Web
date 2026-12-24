export function E15MatchHoursInput({ value, onChange, disabled }) {
  return (
    <label className="block max-w-xl space-y-1">
      <span className="block text-small">E15 maximum time difference (hours)</span>
      <input
        type="number"
        min="0"
        step="any"
        placeholder="2"
        value={value}
        onChange={(event) => onChange(event.target.value)}
        disabled={disabled}
        className="h-10 w-full rounded-sm border border-input bg-background px-3 text-body"
      />
      <span className="block text-small text-muted-foreground">Leave blank to use 2 hours.</span>
    </label>
  )
}
