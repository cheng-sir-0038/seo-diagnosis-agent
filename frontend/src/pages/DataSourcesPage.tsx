import {
  BarChartOutlined, DatabaseOutlined, MedicineBoxOutlined, ReloadOutlined, RobotOutlined,
  SendOutlined, SettingOutlined, ShoppingCartOutlined,
} from '@ant-design/icons'
import { Alert, Button, Input, Modal, Popconfirm, Select, Switch } from 'antd'
import { createElement, useEffect, useState } from 'react'

import { PageHeader } from '../components/PageHeader'
import { TextModelSelect } from '../components/TextModelSelect'
import { clearProviderModelCache, listWorkspaceSources, saveWorkspaceSource } from '../services/workspaceApi'
import type { SourceField, TextModelStatus, WorkspaceSource } from '../types/workspace'

const modelOptions = [
  { value: 'inherit', label: '继承默认模型' },
  { value: 'openai', label: 'OpenAI' },
  { value: 'deepseek', label: 'DeepSeek' },
]

type ModelDraft = { provider: 'inherit' | TextModelStatus['provider'], model: string }

function savedAssignment(assignment: NonNullable<WorkspaceSource['model_assignment']>): ModelDraft {
  return { provider: assignment.saved_provider ?? 'inherit', model: assignment.saved_model ?? '' }
}

function fieldStatus(field: SourceField) {
  if (field.kind === 'secret' && field.effective_configured !== undefined) {
    const current = field.effective_configured ? '当前已加载' : '当前未加载'
    if (field.restart_required) return `${current} · ${field.configured ? '已保存，待重启' : '已保存清空，待重启'}`
    return field.editable ? current : `${current} · 由服务器管理`
  }
  return field.editable ? field.configured ? '已保存' : '待填写' : '由服务器管理'
}

function modelLabel(model: TextModelStatus | null, showProvider: boolean) {
  if (!model) return '未选择服务'
  const provider = model.provider === 'openai' ? 'OpenAI' : 'DeepSeek'
  return `${showProvider ? `${provider} / ` : ''}${model.model ?? '未设置模型'}`
}

const sourceGroupIcons = new Map<string, typeof DatabaseOutlined>([
  ['模型', RobotOutlined],
  ['专员模型', RobotOutlined],
  ['SEO / GEO', BarChartOutlined],
  ['商旅行程', SendOutlined],
  ['购物采购', ShoppingCartOutlined],
  ['医疗健康', MedicineBoxOutlined],
])

const modeLabels: Record<string, { text: string, tone: string }> = {
  live: { text: '客户端就绪', tone: 'success' },
  configured: { text: '已配置', tone: 'running' },
  local: { text: '本地规则', tone: 'neutral' },
  builtin: { text: '内置来源', tone: 'success' },
  pseudo: { text: '兼容模式', tone: 'neutral' },
  disabled: { text: '已关闭', tone: 'neutral' },
  unconfigured: { text: '待配置', tone: 'waiting' },
  unavailable: { text: '当前不可用', tone: 'waiting' },
  missing_client: { text: '缺少客户端', tone: 'waiting' },
}

export default function DataSourcesPage() {
  const [sources, setSources] = useState<WorkspaceSource[]>([])
  const [attempt, setAttempt] = useState(0)
  const [loaded, setLoaded] = useState<number>()
  const [error, setError] = useState<string>()
  const [notice, setNotice] = useState<string>()
  const [editing, setEditing] = useState<WorkspaceSource>()
  const [changes, setChanges] = useState<Record<string, string | boolean | null>>({})
  const [modelDraft, setModelDraft] = useState<ModelDraft>()
  const [saving, setSaving] = useState(false)
  const [formError, setFormError] = useState<string>()

  useEffect(() => {
    const controller = new AbortController()
    listWorkspaceSources(controller.signal).then(result => {
      if (controller.signal.aborted) return
      setSources(result)
      setError(undefined)
      setLoaded(attempt)
    }).catch((cause: Error) => {
      if (controller.signal.aborted) return
      setError(cause.message)
      setLoaded(attempt)
    })
    return () => controller.abort()
  }, [attempt])

  const startEdit = (source: WorkspaceSource) => {
    setChanges({})
    setFormError(undefined)
    setNotice(undefined)
    setModelDraft(source.model_assignment ? savedAssignment(source.model_assignment) : undefined)
    setEditing(source)
  }

  const save = async (values: Record<string, string | boolean>) => {
    if (!editing || !Object.keys(values).length) return
    setFormError(undefined)
    setSaving(true)
    try {
      const next = await saveWorkspaceSource(editing.id, values)
      if ((editing.id === 'openai' || editing.id === 'deepseek') && `${editing.id}_api_key` in values) {
        clearProviderModelCache(editing.id)
      }
      setSources(next)
      const after = next.find(source => source.id === editing.id)
      setNotice(after?.restart_required ? '配置已保存，重启后端后生效。' : '配置已保存。')
      setEditing(undefined)
      setChanges({})
      setModelDraft(undefined)
    } catch (cause) {
      setFormError((cause as Error).message)
    } finally {
      setSaving(false)
    }
  }

  const clearable = editing?.fields.filter(field => field.editable && field.configured && (
    field.kind === 'secret' || (field.kind === 'text' && editing.group !== '模型')
  )) ?? []
  const editableChanges: Record<string, string | boolean> = {}
  for (const [id, value] of Object.entries(changes)) {
    if (typeof value === 'boolean') editableChanges[id] = value
    else if (value === null || value.trim()) editableChanges[id] = value?.trim() ?? ''
  }
  const assignment = editing?.model_assignment
  if (modelDraft && assignment) {
    const saved = savedAssignment(assignment)
    const model = modelDraft.model.trim()
    if (modelDraft.provider === 'inherit' && !assignment.pending_inherited) {
      editableChanges.model = ''
    } else if (modelDraft.provider !== 'inherit' && model && (
      modelDraft.provider !== saved.provider || model !== saved.model
    )) {
      editableChanges.model = `${modelDraft.provider}/${model}`
    }
  }

  return (
    <div className="page-content workspace-resources workspace-sources">
      <PageHeader title="数据源管理" description="查看生效的本地配置。外部权限、模型可用性和额度以实际调用为准。"
        actions={<Button icon={<ReloadOutlined />} loading={loaded !== attempt} onClick={() => {
          clearProviderModelCache()
          setAttempt(number => number + 1)
        }}>刷新状态</Button>} />
      {error && <Alert type="error" showIcon title={error} />}
      {notice && <Alert type="success" showIcon title={notice} />}
      {sources.some(source => source.restart_required) && (
        <Alert type="warning" showIcon title="有已保存的配置待重启生效。" />
      )}
      {loaded !== attempt && sources.length === 0 && <p role="status" className="workbench-empty">正在读取数据源…</p>}
      {Array.from(new Set(sources.map(source => source.group))).map(group => (
        <section className="workbench-panel workspace-source-group" key={group} aria-label={group}>
          <h2>{createElement(sourceGroupIcons.get(group) ?? DatabaseOutlined, { 'aria-hidden': true })}{group}</h2>
          {group === '专员模型' && (
            <p className="workspace-resource-hint">保存并重启后，新任务会采用该设置，续跑时沿用启动时的模型。</p>
          )}
          <ul>
            {sources.filter(source => source.group === group).map(source => {
              const mode = modeLabels[source.mode] ?? { text: source.mode, tone: 'neutral' }
              const assignment = source.model_assignment
              const providerSource = source.id === 'openai' || source.id === 'deepseek'
              const keyField = providerSource ? source.fields.find(field => field.kind === 'secret') : undefined
              const showProvider = source.id === 'agent_model' || Boolean(assignment)
              const showPending = source.pending_text_model !== undefined || (
                assignment && assignment.inherited !== assignment.pending_inherited
              )
              const pendingModel = source.pending_text_model === undefined ? source.text_model : source.pending_text_model
              const missing = source.model_missing?.flatMap(field => {
                if (field === 'api_key') return keyField ? [] : ['API Key']
                return [field === 'model' ? '模型名称' : '服务地址']
              }) ?? []
              const editable = assignment?.editable || source.fields.some(field => field.editable)
              return (
                <li key={source.id}>
                  <div className="workspace-source-copy">
                    <strong>{source.name}</strong>
                    {source.text_model !== undefined && (
                      <small className="workspace-source-model">
                        {assignment?.inherited ? '继承默认：' : '当前模型：'}
                        {modelLabel(source.text_model, showProvider)}
                      </small>
                    )}
                    {keyField && (
                      <small>API Key {(keyField.effective_configured ?? keyField.configured) ? '已加载' : '未加载'}
                        {keyField.restart_required && (keyField.configured ? ' · 已保存变更' : ' · 已保存清空')}
                      </small>
                    )}
                    {missing.length > 0 && <small>待配置：{missing.join('、')}</small>}
                    {showPending && (
                      <small>重启后：{assignment?.pending_inherited && '继承默认 · '}
                        {modelLabel(pendingModel ?? null, showProvider)}
                        {pendingModel && !pendingModel.configured && '（待配置）'}
                      </small>
                    )}
                    {source.description && <small>{source.description}</small>}
                  </div>
                  <span className={`workspace-state workspace-state-${mode.tone}`}>{mode.text}</span>
                  {source.restart_required && <span className="workspace-state workspace-state-waiting">待重启</span>}
                  {editable ? (
                    <Button size="small" icon={<SettingOutlined />} onClick={() => startEdit(source)}
                      aria-label={`配置 ${source.name}${assignment ? ' 模型' : ''}`}>
                      {assignment ? '配置模型' : '配置'}
                    </Button>
                  ) : (assignment || source.fields.length > 0) ? <small>由服务器管理</small> : null}
                </li>
              )
            })}
          </ul>
        </section>
      ))}

      <Modal title={editing ? `配置 ${editing.name}${assignment ? ' 模型' : ''}` : '数据源配置'} open={Boolean(editing)}
        onCancel={() => { if (!saving) { setEditing(undefined); setChanges({}); setModelDraft(undefined) } }}
        onOk={() => void save(editableChanges)} okText="保存配置" cancelText="取消"
        confirmLoading={saving} okButtonProps={{ disabled: !Object.keys(editableChanges).length }}
      >
        {formError && <Alert type="error" showIcon title={formError} />}
        <div className="workspace-source-form">
          {modelDraft && assignment && (
            <>
              <label>
                <span>模型服务</span>
                <Select aria-label="模型服务" value={modelDraft.provider} options={modelOptions} disabled={saving}
                  onChange={(provider: ModelDraft['provider']) => setModelDraft({
                    provider, model: provider === assignment.saved_provider ? assignment.saved_model ?? '' : '',
                  })} />
              </label>
              {modelDraft.provider !== 'inherit' && (
                <TextModelSelect key={modelDraft.provider} provider={modelDraft.provider} label="模型名称"
                  disabled={saving} value={modelDraft.model}
                  onChange={model => setModelDraft({ ...modelDraft, model })} />
              )}
            </>
          )}
          {editing?.fields.map(field => {
            const value = changes[field.id]
            if (field.kind === 'switch') {
              return (
                <label key={field.id}>{field.label}<Switch aria-label={field.label} disabled={!field.editable || saving}
                  checked={typeof value === 'boolean' ? value : field.configured}
                  onChange={checked => setChanges(current => ({ ...current, [field.id]: checked }))} /></label>
              )
            }
            if (field.kind === 'choice') {
              return (
                <label key={field.id}>
                  <span>{field.label} {!field.editable && <small>由服务器管理</small>}</span>
                  <Select aria-label={field.label} disabled={!field.editable || saving}
                    value={typeof value === 'string' ? value : field.value ?? undefined} options={field.options}
                    onChange={selected => setChanges(current => ({ ...current, [field.id]: selected }))} />
                </label>
              )
            }
            const provider = editing.id
            if ((provider === 'openai' || provider === 'deepseek') && field.id === `${provider}_model`) {
              return <TextModelSelect key={field.id} provider={provider} label={field.label}
                statusLabel={field.editable && !field.configured ? '待选择' : fieldStatus(field)}
                disabled={!field.editable || saving} value={typeof value === 'string' ? value : field.value ?? ''}
                onChange={model => setChanges(current => {
                  const next = { ...current }
                  if (model === field.value) delete next[field.id]
                  else next[field.id] = model
                  return next
                })} />
            }
            const Field = field.kind === 'secret' ? Input.Password : Input
            const clearing = value === null
            return (
              <div key={field.id} className="workspace-source-field">
                <label>
                  <span>{field.label} <small>{clearing ? '保存后清空' : fieldStatus(field)}</small></span>
                  <Field aria-label={field.label} disabled={!field.editable || saving}
                    value={typeof value === 'string' ? value : field.value ?? ''}
                    placeholder={field.configured && !clearing ? '留空保留已保存的配置' : '输入配置值…'} autoComplete="off"
                    onChange={event => setChanges(current => ({ ...current, [field.id]: event.target.value }))} />
                </label>
                {field.required === false && field.editable && field.configured && (
                  <Button type="link" disabled={saving} aria-label={`${clearing ? '撤销清空' : '清空'} ${field.label}`}
                    onClick={() => setChanges(current => {
                      if (current[field.id] !== null) return { ...current, [field.id]: null }
                      const next = { ...current }
                      delete next[field.id]
                      return next
                    })}>
                    {clearing ? '撤销清空' : '清空'}
                  </Button>
                )}
              </div>
            )
          })}
        </div>
        {clearable.length > 0 && (
          <Popconfirm title="清空此数据源的可编辑凭据？" description="重启后端后，客户端读取空凭据。" okText="清空" cancelText="取消"
            onConfirm={() => save(Object.fromEntries(clearable.map(field => [field.id, ''])))}>
            <Button type="link" danger disabled={saving}>清空凭据</Button>
          </Popconfirm>
        )}
        <p className="workspace-resource-hint">
          {assignment ? '同一服务的专员共用该服务的 API Key。' : '外部权限和额度以实际调用为准。'}
        </p>
      </Modal>
    </div>
  )
}
