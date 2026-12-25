import { useEffect, useRef, useState } from 'react'
import { useStore } from '../store'
import { useModalPresence } from './useModalPresence'
import { api, ApiError, ProfileValidationMessage } from '../api'
import { rewriteFrontmatterName } from './ProfileCreateModal'
import { ValidationFindings } from './ValidationFindings'
import { ProfileParamsEditor } from './ProfileParamsEditor'
import {
  TEXT_ONLY_REASONS,
  bodyAfterFrontmatter,
  hasParamRowErrors,
  readParamsState,
  sameParamRows,
  spliceParamsBlock,
  type ParamRow,
  type TextOnlyReason,
} from './profileParams'
import { useGeneration } from '../hooks/useGeneration'
import { AlertTriangle, FilePen, Loader2, X } from 'lucide-react'

/** How long the text must be still before the Params section reads it again. */
export const PARAMS_READ_DEBOUNCE_MS = 500

/**
 * What the Params section can do with the text.
 *
 * - `reading`: a read is pending. The rows are disabled.
 * - `editable`: the rows are the text's params block, or none when it has none.
 * - `text-only`: the text has a params block the form can't change safely.
 * - `cant-read`: the read failed (400 or network).
 */
type ParamsView =
  | { kind: 'reading' }
  | { kind: 'editable' }
  | { kind: 'text-only'; reason: TextOnlyReason; findings: ProfileValidationMessage[] }
  | { kind: 'cant-read' }

const PARAMS_NOTE = 'Changing a param here rewrites the params block in the text below. Comments inside that block are not kept.'

interface ProfileEditorModalProps {
  open: boolean
  /**
   * edit: PUT back to the same local-store profile; the name is fixed.
   * clone: POST a copy under a new name — the path for built-in, provider,
   * and custom profiles, which the write routes deliberately 404
   * (they resolve only inside the local store).
   */
  mode: 'edit' | 'clone'
  /** The profile whose source is loaded. */
  name: string
  onClose: () => void
  onSaved: (name: string, warnings: ProfileValidationMessage[]) => void
}

const inputClass =
  'w-full px-3 py-2 bg-gray-900 border border-gray-700 rounded-lg text-sm text-gray-200 placeholder-gray-600 focus:outline-hidden focus:border-emerald-600'

/**
 * Raw document editor over `GET /agents/profiles/{name}/source`. Deliberately
 * NOT the schema form: an edit must round-trip the exact stored bytes
 * (placeholders intact, key order preserved, comments untouched), which a
 * parse-and-regenerate form cannot guarantee. Authoring-by-form is the create
 * modal's job; editing is the document's.
 *
 * The Params section above the text is the one exception, and it is bounded:
 * it reads the params through POST /agents/profiles/validate, and a row change
 * rewrites only the params block (spliceParamsBlock). Every other byte stays
 * as stored. If the rows are never touched, Save sends the text exactly as
 * loaded or typed.
 */
export function ProfileEditorModal({ open, mode, name, onClose, onSaved }: ProfileEditorModalProps) {
  useModalPresence(open)
  const [content, setContent] = useState('')
  const [cloneName, setCloneName] = useState('')
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)

  // The Params section. The text stays the source of truth: each read is of
  // one exact text, and it applies only if the text has not changed since the
  // read began. readBase is the text and rows of the last read that applied, so
  // a row change splices into exactly the text that was read, and putting the
  // rows back as they were restores that text byte for byte.
  const [paramsView, setParamsView] = useState<ParamsView>({ kind: 'reading' })
  const [paramRows, setParamRows] = useState<ParamRow[]>([])
  const readBase = useRef<{ text: string; rows: ParamRow[] } | null>(null)
  const contentRef = useRef('')
  const readGen = useGeneration()
  const readTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  const updateContent = (text: string) => {
    contentRef.current = text
    setContent(text)
  }

  const cancelRead = () => {
    readGen.invalidate()
    if (readTimer.current) {
      clearTimeout(readTimer.current)
      readTimer.current = null
    }
  }
  useEffect(() => cancelRead, [])

  const readParams = (text: string) => {
    cancelRead()
    const token = readGen.begin()
    setParamsView({ kind: 'reading' })
    api.validateProfile(text)
      .then(res => {
        if (!token.isCurrent() || contentRef.current !== text) return
        const state = readParamsState(text, res)
        if (state.kind === 'editable') {
          readBase.current = { text, rows: state.rows }
          setParamRows(state.rows)
          setParamsView({ kind: 'editable' })
        } else {
          readBase.current = null
          setParamRows([])
          setParamsView(state)
        }
      })
      .catch(() => {
        if (!token.isCurrent() || contentRef.current !== text) return
        readBase.current = null
        setParamRows([])
        setParamsView({ kind: 'cant-read' })
      })
  }

  // Typing in the text makes the rows stale at once. The text is read again
  // once it has been still for PARAMS_READ_DEBOUNCE_MS.
  const scheduleRead = (text: string) => {
    cancelRead()
    setParamsView({ kind: 'reading' })
    readTimer.current = setTimeout(() => {
      readTimer.current = null
      readParams(text)
    }, PARAMS_READ_DEBOUNCE_MS)
  }

  // Hold the app-level navigation lock for exactly the lifetime of a save
  // (covers the deferred pre-save validation too, since `saving` is set
  // before it). Effect-based acquire/release is leak-proof: whether the save
  // resolves, rejects, throws, or the modal unmounts mid-flight, the cleanup
  // releases the lock (#692 review round 7: Alt+digit tab changes unmounted
  // an in-flight save, discarding the draft and its failure feedback).
  const acquireNavLock = useStore(s => s.acquireNavLock)
  const releaseNavLock = useStore(s => s.releaseNavLock)
  useEffect(() => {
    if (!saving) return
    acquireNavLock()
    return () => releaseNavLock()
  }, [saving])
  const [saveError, setSaveError] = useState<string | null>(null)
  const [findings, setFindings] = useState<ProfileValidationMessage[]>([])
  // Closes the double-submit window: state updates are async, a ref is not.
  const saveGuard = useRef(false)

  useEffect(() => {
    if (!open) return
    updateContent('')
    setCloneName(mode === 'clone' ? `${name}-copy` : '')
    setLoading(true)
    setLoadError(null)
    setSaveError(null)
    setFindings([])
    cancelRead()
    readBase.current = null
    setParamRows([])
    setParamsView({ kind: 'reading' })
    api.getProfileSource(name)
      .then(res => {
        updateContent(res.content)
        readParams(res.content)
      })
      .catch((e: ApiError) => setLoadError(e?.detail || e?.message || 'Failed to load profile source'))
      .finally(() => setLoading(false))
  }, [open, mode, name])

  if (!open) return null

  const targetName = mode === 'edit' ? name : cloneName.trim()
  const rowsBlockSave = paramsView.kind === 'editable' && hasParamRowErrors(paramRows)
  const canSave = !saving && !loading && !loadError && content.trim() !== '' && targetName !== '' && !rowsBlockSave

  // A row change rewrites only the params block, in the text the last read
  // applied to. It starts no read. While a row has an error the text keeps its
  // last good block, and Save is blocked.
  const changeParamRows = (rows: ParamRow[]) => {
    const base = readBase.current
    if (paramsView.kind !== 'editable' || !base) return
    setParamRows(rows)
    if (hasParamRowErrors(rows)) return
    const next = sameParamRows(rows, base.rows) ? { ok: true as const, text: base.text } : spliceParamsBlock(base.text, rows)
    if (!next.ok) {
      readBase.current = null
      setParamRows([])
      setParamsView({ kind: 'text-only', reason: next.reason, findings: [] })
      return
    }
    if (next.text === contentRef.current) return
    updateContent(next.text)
    // The document changed, so feedback about the previous one is stale.
    if (findings.length > 0) setFindings([])
    if (saveError) setSaveError(null)
  }

  const paramsStatus = (() => {
    const line = (text: string) => <p className="text-xs text-gray-500" data-testid="params-status">{text}</p>
    switch (paramsView.kind) {
      case 'reading':
        return line('Reading the params from the text...')
      case 'editable':
        return line(PARAMS_NOTE)
      case 'cant-read':
        return line('Fix the frontmatter to edit params here.')
      case 'text-only':
        return (
          <>
            {line(`Text only. ${TEXT_ONLY_REASONS[paramsView.reason]} Edit the params in the text below.`)}
            <ValidationFindings findings={paramsView.findings} />
          </>
        )
    }
  })()

  const handleSave = async () => {
    // Ref-based guard: two synchronous clicks before the re-render both
    // observe saving === false, opening a double-submit window that state
    // alone cannot close (#692 review).
    if (saveGuard.current) return
    saveGuard.current = true
    setSaving(true)
    setSaveError(null)
    setFindings([])
    try {
      const document = mode === 'edit' ? content : rewriteFrontmatterName(content, targetName)
      // Validate before every save (#510 stage 5): errors block, warnings
      // render but allow. Validation runs on the exact document being
      // persisted — for a clone that includes the rewritten frontmatter name.
      try {
        const check = await api.validateProfile(document)
        setFindings(check.messages ?? [])
        if (!check.valid) {
          setSaveError('Validation failed — fix the errors below before saving.')
          return
        }
      } catch (ve: any) {
        const status = (ve as ApiError)?.status
        if (typeof status === 'number' && status < 500) {
          setSaveError((ve as ApiError)?.detail || ve?.message || 'Validation failed')
          return
        }
        // Transport failure or server error on the pre-save check: this gate
        // is UX only -- the write route re-validates authoritatively -- so
        // fall through to the save instead of hard-blocking behind a
        // phantom 'Validation failed'.
      }
      const res = mode === 'edit'
        ? await api.replaceProfile(name, document)
        : await api.createProfile(targetName, document)
      onSaved(res.name, res.warnings ?? [])
      onClose()
    } catch (e: any) {
      const err = e as ApiError
      if (err.status === 409) {
        setSaveError(err.detail || `A profile named '${targetName}' already exists.`)
      } else if (err.status === 404) {
        setSaveError(err.detail || `Profile '${name}' is not editable: only local-store profiles can be replaced.`)
      } else {
        setSaveError(err.detail || err.message || 'Failed to save profile')
        // Same {severity, message, path} shape as validate findings — render
        // through the findings panel rather than a separate flat list.
        const meta = err.detailMeta as { errors?: ProfileValidationMessage[] } | undefined
        if (meta?.errors?.length) setFindings(meta.errors)
      }
    } finally {
      saveGuard.current = false
      setSaving(false)
    }
  }

  return (
    <div className="fixed inset-0 z-60 flex items-center justify-center" role="dialog" aria-label={mode === 'edit' ? 'Edit profile' : 'Clone profile'}>
      {/* Backdrop close is gated on !saving: Cancel is already disabled
          during a save, and an overlay click mid-flight would unmount the
          modal while the request resolves — success snackbar with no modal,
          setState on an unmounted tree. */}
      <div className="absolute inset-0 bg-black/60 backdrop-blur-xs" onClick={saving ? undefined : onClose} />
      <div className="relative bg-gray-900 border border-gray-700/50 rounded-2xl shadow-2xl w-full max-w-3xl mx-4 max-h-[85vh] flex flex-col overflow-hidden">
        {/* Header */}
        <div className="flex items-center gap-3 p-5 pb-3 border-b border-gray-800">
          <div className="w-9 h-9 rounded-xl bg-blue-900/50 flex items-center justify-center">
            <FilePen size={18} className="text-blue-400" />
          </div>
          <h3 className="text-base font-semibold text-white flex-1">
            {mode === 'edit' ? <>Edit <span className="font-mono">{name}</span></> : <>Clone <span className="font-mono">{name}</span></>}
          </h3>
          {/* Gated like Cancel and the backdrop: closing mid-save unmounts
              the modal, so a late 400 rejection lands nowhere and the user
              believes the save succeeded (#692 review). */}
          <button onClick={saving ? undefined : onClose} disabled={saving} aria-label="Close" className="p-1 text-gray-500 hover:text-white rounded-sm transition-colors disabled:opacity-50">
            <X size={16} />
          </button>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto p-5 space-y-4">
          {mode === 'clone' && (
            <div>
              <label className="block text-xs text-gray-400 mb-1" htmlFor="clone-name">
                <span className="text-gray-300">New profile name</span>
                <span className="text-red-400 ml-0.5">*</span>
                <span className="block text-gray-600 mt-0.5">
                  The copy is created in the local store; the frontmatter name is updated to match.
                </span>
              </label>
              <input
                id="clone-name"
                aria-label="New profile name"
                type="text"
                value={cloneName}
                onChange={e => setCloneName(e.target.value)}
                className={inputClass}
              />
            </div>
          )}

          {loading && (
            <div className="flex items-center gap-2 text-sm text-gray-500" data-testid="source-loading">
              <Loader2 size={14} className="animate-spin" /> Loading source…
            </div>
          )}

          {loadError && (
            <div className="flex items-start gap-2 p-3 rounded-lg bg-red-900/20 border border-red-700/40 text-red-300 text-xs" role="alert">
              <AlertTriangle size={14} className="mt-0.5 shrink-0" />
              <span className="whitespace-pre-line">{loadError}</span>
            </div>
          )}

          {!loading && !loadError && (
            <ProfileParamsEditor
              rows={paramRows}
              onChange={changeParamRows}
              suggestFrom={bodyAfterFrontmatter(content)}
              disabled={paramsView.kind === 'reading'}
              hideRows={paramsView.kind === 'text-only' || paramsView.kind === 'cant-read'}
              status={paramsStatus}
            />
          )}

          {!loading && !loadError && (
            <textarea
              aria-label="Profile source"
              value={content}
              onChange={e => {
                updateContent(e.target.value)
                // Stale feedback: findings and the red boundary describe the
                // PREVIOUS document; keeping them while the user edits is
                // misleading (#692 review). The next save re-validates.
                if (findings.length > 0) setFindings([])
                if (saveError) setSaveError(null)
                scheduleRead(e.target.value)
              }}
              rows={18}
              spellCheck={false}
              className={`${inputClass} font-mono text-xs leading-relaxed${
                findings.some(f => f.severity === 'error') ? ' border-2 border-red-500! ring-2 ring-red-500/30' : ''
              }`}
            />
          )}

          <ValidationFindings findings={findings} />

          {saveError && (
            <div className="flex items-start gap-2 p-3 rounded-lg bg-red-900/20 border border-red-700/40 text-red-300 text-xs" role="alert">
              <AlertTriangle size={14} className="mt-0.5 shrink-0" />
              <div className="whitespace-pre-line">{saveError}</div>
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="flex items-center justify-end gap-3 px-5 py-4 bg-gray-800/30 border-t border-gray-700/30">
          <button
            onClick={onClose}
            disabled={saving}
            className="px-4 py-2 text-sm font-medium text-gray-300 bg-gray-800 hover:bg-gray-700 rounded-lg transition-colors"
          >
            Cancel
          </button>
          <button
            onClick={handleSave}
            disabled={!canSave}
            className="px-4 py-2 text-sm font-medium text-white bg-emerald-600 hover:bg-emerald-500 rounded-lg transition-all disabled:opacity-50 flex items-center gap-2"
          >
            {saving && <Loader2 size={14} className="animate-spin" />}
            {saving ? 'Saving…' : mode === 'edit' ? 'Save changes' : 'Create copy'}
          </button>
        </div>
      </div>
    </div>
  )
}
