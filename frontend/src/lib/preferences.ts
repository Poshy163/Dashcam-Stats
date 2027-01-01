type Preference = 'dashcam-theme' | 'dashcam-recordings-view'

// Browser policies can block the localStorage getter itself. Keep changes in
// this tab across route changes even when reading or saving a preference fails.
const unsaved = new Map<Preference, string>()

export function readPreference(key: Preference): string | null {
  const current = unsaved.get(key)
  if (current !== undefined) return current
  try {
    return localStorage.getItem(key)
  } catch {
    return null
  }
}

export function savePreference(key: Preference, value: string) {
  try {
    localStorage.setItem(key, value)
    unsaved.delete(key)
  } catch {
    unsaved.set(key, value)
  }
}
