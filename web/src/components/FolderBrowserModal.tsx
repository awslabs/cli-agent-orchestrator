import { useEffect, useRef, useState } from 'react'
import { AlertTriangle, CornerLeftUp, Folder, FolderOpen, Home, Loader2, X } from 'lucide-react'
import { api, ApiError, DirectoryListing, errorDetailText } from '../api'
import { useGeneration } from '../hooks/useGeneration'
import { useModalPresence } from './useModalPresence'

export function joinChildPath(dirPath: string, child: string): string {
  const sep = dirPath.includes('\\') && !dirPath.includes('/') ? '\\' : '/'
  return dirPath.endsWith(sep) ? `${dirPath}${child}` : `${dirPath}${sep}${child}`
}

export function normalizeDirForCompare(dirPath: string): string {
  const trimmed = dirPath.trim()
  if (!trimmed) return ''
  if (/^[A-Za-z]:[\\/]+$/.test(trimmed)) return trimmed.slice(0, 3)
  return trimmed.replace(/[\\/]+$/, '') || trimmed[0]
}

interface FolderBrowserModalProps {
  open: boolean
  initialPath?: string
  existingDirs?: string[]
  onSelect: (path: string) => void
  onClose: () => void
}

export function FolderBrowserModal({
  open,
  initialPath,
  existingDirs,
  onSelect,
  onClose,
}: FolderBrowserModalProps) {
  useModalPresence(open)
  const loadGen = useGeneration()
  const closeBtnRef = useRef<HTMLButtonElement>(null)
  const initialPathRef = useRef(initialPath)
  initialPathRef.current = initialPath

  const [listing, setListing] = useState<DirectoryListing | null>(null)
  const [requestedPath, setRequestedPath] = useState<string | undefined>(undefined)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const loadDir = async (targetPath?: string) => {
    const normalized = targetPath?.trim() || undefined
    const token = loadGen.begin()
    setRequestedPath(normalized)
    setLoading(true)
    setError(null)
    try {
      const res = await api.listDirs(normalized)
      if (!token.isCurrent()) return
      setListing(res)
    } catch (e: unknown) {
      if (!token.isCurrent()) return
      const apiErr = e as ApiError | undefined
      setError(errorDetailText(apiErr) || apiErr?.message || 'Failed to list folders')
    } finally {
      if (token.isCurrent()) setLoading(false)
    }
  }

  useEffect(() => {
    if (!open) {
      loadGen.invalidate()
      setLoading(false)
      return
    }
    setListing(null)
    setError(null)
    closeBtnRef.current?.focus()
    void loadDir(initialPathRef.current)
    return () => {
      loadGen.invalidate()
    }
  }, [open])

  useEffect(() => {
    if (!open) return
    const handler = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        onClose()
      }
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [open, onClose])

  if (!open) return null

  const alreadyAdded =
    listing !== null &&
    (existingDirs ?? []).some(
      d => normalizeDirForCompare(d) === normalizeDirForCompare(listing.path),
    )

  return (
    <div className="fixed inset-0 z-60 flex items-center justify-center">
      <div className="absolute inset-0 bg-black/60 backdrop-blur-xs" onClick={onClose} />
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="folder-browser-title"
        data-testid="folder-browser-modal"
        className="relative bg-gray-900 border border-gray-700/50 rounded-2xl shadow-2xl w-full max-w-lg mx-4 max-h-[80vh] flex flex-col overflow-hidden"
      >
        <div className="flex items-center gap-3 px-5 py-4 border-b border-gray-800">
          <div className="w-9 h-9 rounded-xl bg-emerald-900/40 flex items-center justify-center shrink-0">
            <FolderOpen size={18} className="text-emerald-400" aria-hidden="true" />
          </div>
          <h3 id="folder-browser-title" className="text-base font-semibold text-white flex-1">
            Browse Server Folders
          </h3>
          <button
            ref={closeBtnRef}
            type="button"
            onClick={onClose}
            aria-label="Close"
            className="shrink-0 p-1 text-gray-500 hover:text-white rounded-sm transition-colors"
          >
            <X size={16} />
          </button>
        </div>

        <div className="flex items-center gap-2 px-5 py-3 bg-gray-950/60 border-b border-gray-800">
          <span
            data-testid="folder-browser-path"
            title={listing ? listing.path : (requestedPath || '~')}
            className="flex-1 text-xs font-mono text-gray-300 truncate"
          >
            {listing ? listing.path : (requestedPath || '~')}
          </span>
          {loading && listing && (
            <Loader2 size={14} className="animate-spin text-gray-400 shrink-0" aria-label="Loading" />
          )}
          <button
            type="button"
            aria-label="Go to home directory"
            onClick={() => void loadDir(undefined)}
            className="p-1.5 text-gray-400 hover:text-white hover:bg-gray-800 rounded-md transition-colors shrink-0"
          >
            <Home size={14} />
          </button>
        </div>

        {error && (
          <div
            role="alert"
            data-testid="folder-browser-error"
            className="mx-5 mt-4 flex items-start gap-2 rounded-lg border border-red-700/40 bg-red-900/20 p-3 text-xs text-red-300"
          >
            <AlertTriangle size={14} className="mt-0.5 shrink-0" aria-hidden="true" />
            <div className="flex-1 min-w-0">
              <p className="break-words">{error}</p>
              {!listing && (
                <div className="mt-2 flex items-center gap-2">
                  {requestedPath && (
                    <button
                      type="button"
                      onClick={() => void loadDir(undefined)}
                      className="rounded-md bg-gray-800 hover:bg-gray-700 px-2.5 py-1 text-xs font-medium text-gray-200 transition-colors"
                    >
                      Go to Home
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => void loadDir(requestedPath)}
                    className="rounded-md bg-gray-800 hover:bg-gray-700 px-2.5 py-1 text-xs font-medium text-gray-200 transition-colors"
                  >
                    Retry
                  </button>
                </div>
              )}
            </div>
          </div>
        )}

        <div className="flex-1 overflow-y-auto p-3 min-h-[220px]">
          {loading && !listing && (
            <div
              data-testid="folder-browser-loading"
              className="flex items-center justify-center gap-2 py-12 text-sm text-gray-400"
            >
              <Loader2 size={16} className="animate-spin" />
              Loading folders...
            </div>
          )}

          {listing && (
            <div className="space-y-1">
              {listing.parent !== null && (
                <button
                  type="button"
                  data-testid="folder-browser-up"
                  title={listing.parent}
                  onClick={() => void loadDir(listing.parent!)}
                  className="w-full flex items-center gap-2.5 rounded-lg px-3 py-2 text-left text-sm font-mono text-gray-300 hover:bg-gray-800 transition-colors"
                >
                  <CornerLeftUp size={14} className="text-gray-400 shrink-0" aria-hidden="true" />
                  <span>..</span>
                </button>
              )}

              {listing.dirs.length === 0 ? (
                <p
                  data-testid="folder-browser-empty"
                  className="py-8 text-center text-sm text-gray-500"
                >
                  No subfolders in this directory.
                </p>
              ) : (
                listing.dirs.map(name => {
                  const hidden = name.startsWith('.')
                  return (
                    <button
                      key={name}
                      type="button"
                      onClick={() => void loadDir(joinChildPath(listing.path, name))}
                      className={`w-full flex items-center gap-2.5 rounded-lg px-3 py-2 text-left text-sm font-mono hover:bg-gray-800 transition-colors ${
                        hidden ? 'text-gray-400' : 'text-gray-200'
                      }`}
                    >
                      <Folder
                        size={14}
                        className={hidden ? 'text-gray-500 shrink-0' : 'text-emerald-500 shrink-0'}
                        aria-hidden="true"
                      />
                      <span className="truncate">{name}</span>
                    </button>
                  )
                })
              )}
            </div>
          )}
        </div>

        <div className="flex items-center justify-between gap-3 px-5 py-4 bg-gray-800/30 border-t border-gray-700/30">
          <div className="min-w-0">
            {alreadyAdded && (
              <span
                data-testid="folder-browser-already-added"
                className="text-xs text-amber-400/90"
              >
                Already in profile directories
              </span>
            )}
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              onClick={onClose}
              className="px-4 py-2 text-sm font-medium text-gray-300 bg-gray-800 hover:bg-gray-700 rounded-lg transition-colors"
            >
              Cancel
            </button>
            <button
              type="button"
              data-testid="folder-browser-select"
              disabled={!listing || loading || alreadyAdded}
              onClick={() => {
                if (listing && !loading && !alreadyAdded) onSelect(listing.path)
              }}
              className="px-4 py-2 text-sm font-medium text-white bg-emerald-600 hover:bg-emerald-500 disabled:opacity-40 rounded-lg transition-colors"
            >
              Select this folder
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
