import '@testing-library/jest-dom/vitest'
import { cleanup } from '@testing-library/react'
import { afterEach } from 'vitest'

class MemoryStorage {
  private m = new Map<string, string>()
  get length() { return this.m.size }
  key(i: number) { return [...this.m.keys()][i] ?? null }
  getItem(k: string) { return this.m.has(k) ? (this.m.get(k) as string) : null }
  setItem(k: string, v: string) { this.m.set(k, String(v)) }
  removeItem(k: string) { this.m.delete(k) }
  clear() { this.m.clear() }
}
Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: new MemoryStorage() })
Object.defineProperty(window, 'localStorage', { configurable: true, value: (globalThis as Record<string, unknown>).localStorage })

afterEach(() => {
  cleanup()
  localStorage.clear()
})
