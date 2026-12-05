export interface DocumentSummary {
  id: string
  name: string
  size_bytes: number
  text_chars: number
  uploaded_at: string
  in_library: boolean
  excerpt?: { location: string, text: string }
}

export interface KnowledgeReference {
  title: string
  source_url: string
  section: string
  quote: string
}

export interface WorkspaceLibrary {
  documents: DocumentSummary[]
  references: KnowledgeReference[]
}

export interface SourceField {
  id: string
  label: string
  kind: 'secret' | 'text' | 'switch' | 'choice'
  required: boolean
  editable: boolean
  configured: boolean
  effective_configured?: boolean
  restart_required?: boolean
  options?: { value: string, label: string }[]
  value?: string | null
}

export interface TextModelStatus {
  provider: 'openai' | 'deepseek'
  model: string | null
  configured: boolean
}

export type ModelDirectoryFailure = 'invalid_base_url' | 'authentication' | 'forbidden' | 'endpoint'
  | 'rate_limit' | 'timeout' | 'connection' | 'invalid_response' | 'upstream' | 'workspace'

export interface ProviderModelList {
  status: 'loaded' | 'missing_key' | 'unavailable'
  models: string[]
  reason?: ModelDirectoryFailure
}

export interface WorkspaceSource {
  id: string
  name: string
  group: string
  description: string
  mode: string
  restart_required: boolean
  fields: SourceField[]
  text_model?: TextModelStatus | null
  pending_text_model?: TextModelStatus | null
  model_missing?: ('api_key' | 'model' | 'base_url')[]
  model_assignment?: {
    editable: boolean
    inherited: boolean
    pending_inherited: boolean
    saved_provider: TextModelStatus['provider'] | null
    saved_model: string | null
  }
}
