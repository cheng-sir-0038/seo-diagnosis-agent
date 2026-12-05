import { workspaceHeaders } from '../state/workspaceAccess'
import type { DocumentSummary, ProviderModelList, TextModelStatus, WorkspaceLibrary, WorkspaceSource } from '../types/workspace'
import { agentApiUrl } from './agentApi'

const DOCUMENTS = '/api/v1/workspace/documents'
const SOURCES = '/api/v1/workspace/sources'
const PROVIDER_MODELS_TTL = 5 * 60 * 1000
export const WORKSPACE_FILE_ACCEPT = '.txt,.md,.csv,.json,.pdf'
export const MAX_DOCUMENTS_PER_TURN = 4

type TextProvider = TextModelStatus['provider']

interface ProviderModelCacheEntry {
  request: Promise<ProviderModelList>
  expiresAt: number
  directory?: ProviderModelList
}

const modelDirectories = new Map<TextProvider, ProviderModelCacheEntry>()

async function workspaceRequest(path: string, init: RequestInit = {}) {
  const response = await fetch(agentApiUrl(path), { ...init, cache: 'no-store' })
  if (!response.ok) {
    const data = await response.json().catch(() => ({}))
    if (response.status === 413) throw new Error('单个文件最多 1 MB。')
    throw new Error(typeof data.detail === 'string' ? data.detail : `操作失败（${response.status}）`)
  }
  return response
}

export async function uploadDocument(file: File, conversationId?: string): Promise<DocumentSummary> {
  if (file.size > 1024 * 1024) throw new Error('单个文件最多 1 MB。')
  const query = conversationId ? `?${new URLSearchParams({ conversation_id: conversationId })}` : ''
  const response = await workspaceRequest(DOCUMENTS + query, {
    method: 'POST',
    headers: { ...workspaceHeaders(true), 'X-Workspace-File': encodeURIComponent(file.name), 'Content-Type': 'application/octet-stream' },
    body: file,
  })
  return response.json()
}

export async function listLibrary(query: string, references: boolean, signal?: AbortSignal): Promise<WorkspaceLibrary> {
  const params = new URLSearchParams({ q: query, include_references: String(references) })
  const response = await workspaceRequest(`${DOCUMENTS}?${params}`, { headers: workspaceHeaders(true), signal })
  return response.json()
}

export async function downloadDocument(document: DocumentSummary) {
  const response = await workspaceRequest(`${DOCUMENTS}/${document.id}/download`, { headers: workspaceHeaders() })
  const href = URL.createObjectURL(await response.blob())
  const link = window.document.createElement('a')
  link.href = href
  link.download = document.name
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(href), 1000)
}

export async function deleteLibraryDocument(id: string) {
  await workspaceRequest(`${DOCUMENTS}/${id}`, { method: 'DELETE', headers: workspaceHeaders() })
}

export async function listWorkspaceSources(signal?: AbortSignal): Promise<WorkspaceSource[]> {
  const response = await workspaceRequest(SOURCES, { signal })
  return response.json()
}

function freshModelEntry(provider: TextProvider) {
  const entry = modelDirectories.get(provider)
  return entry && entry.expiresAt > Date.now() ? entry : undefined
}

export function cachedProviderModels(provider: TextProvider) {
  return freshModelEntry(provider)?.directory
}

export function clearProviderModelCache(provider?: TextProvider) {
  if (provider) modelDirectories.delete(provider)
  else modelDirectories.clear()
}

async function fetchProviderModels(provider: TextProvider): Promise<ProviderModelList> {
  const response = await workspaceRequest(`${SOURCES}/${provider}/models`, { signal: AbortSignal.timeout(20_000) })
  const directory: ProviderModelList = await response.json()
  if (!['loaded', 'missing_key', 'unavailable'].includes(directory?.status) || !Array.isArray(directory.models)
    || directory.models.some(model => typeof model !== 'string')) {
    throw new Error('模型列表响应格式无效。')
  }
  return directory
}

export function listProviderModels(provider: TextProvider): Promise<ProviderModelList> {
  const cached = freshModelEntry(provider)
  if (cached) return cached.request
  const entry: ProviderModelCacheEntry = {
    request: fetchProviderModels(provider),
    expiresAt: Infinity,
  }
  modelDirectories.set(provider, entry)
  const discard = () => {
    if (modelDirectories.get(provider) === entry) modelDirectories.delete(provider)
  }
  void entry.request.then(directory => {
    if (directory.status !== 'loaded' || !directory.models.length) {
      discard()
      return
    }
    entry.directory = directory
    entry.expiresAt = Date.now() + PROVIDER_MODELS_TTL
  }, discard)
  return entry.request
}

export async function saveWorkspaceSource(id: string, fields: Record<string, string | boolean>): Promise<WorkspaceSource[]> {
  const response = await workspaceRequest(`${SOURCES}/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(fields),
  })
  return response.json()
}
