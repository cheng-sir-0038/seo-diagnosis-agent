import { CheckOutlined } from '@ant-design/icons'
import { Button, Select, type RefSelectProps } from 'antd'
import { useEffect, useId, useRef, useState } from 'react'

import { cachedProviderModels, listProviderModels } from '../services/workspaceApi'
import type { ModelDirectoryFailure, ProviderModelList, TextModelStatus } from '../types/workspace'

const failureMessages: Record<ModelDirectoryFailure, string> = {
  invalid_base_url: '服务地址无效，请检查后端的 API 地址配置。',
  authentication: '服务拒绝了当前 API Key（401）。请检查 Key，保存后重启后端。',
  forbidden: '服务拒绝读取模型列表（403）。请检查 API Key 权限或网络访问限制。',
  endpoint: '当前服务地址未提供模型列表。请检查 API 地址是否支持 /models。',
  rate_limit: '模型列表请求太频繁，请稍后重试。',
  timeout: '读取模型列表超时，请检查网络或代理后重试。',
  connection: '无法连接模型服务，请检查网络、代理或证书配置。',
  invalid_response: '模型服务返回的列表格式有误，请检查 API 地址。',
  upstream: '模型服务暂时无法提供列表，请稍后重试。',
  workspace: '工作台的模型列表接口无响应或返回异常。请确认后端已启动并更新。',
}

function directoryHint(directory?: ProviderModelList) {
  if (directory?.status === 'missing_key') return '后端尚未加载 API Key。配置 Key 后重启后端。'
  if (directory?.status === 'unavailable') {
    const message = directory.reason && failureMessages[directory.reason]
    return typeof message === 'string' ? message : failureMessages.upstream
  }
  if (directory?.status === 'loaded' && !directory.models.length) return '该服务暂未返回可选的文本模型。'
}

interface TextModelSelectProps {
  provider: TextModelStatus['provider']
  label: string
  statusLabel?: string
  value: string
  disabled?: boolean
  onChange: (value: string) => void
}

export function TextModelSelect({ provider, label, statusLabel, value, disabled, onChange }: TextModelSelectProps) {
  const id = useId()
  const select = useRef<RefSelectProps>(null)
  const [open, setOpen] = useState(false)
  const [directory, setDirectory] = useState<ProviderModelList>()

  useEffect(() => {
    if (!open || directory) return
    let active = true
    const receive = (result: ProviderModelList) => {
      if (!active) return
      setDirectory(result)
      if (result.status !== 'loaded' || !result.models.length) setOpen(false)
    }
    listProviderModels(provider).then(receive).catch(() => {
      receive({ status: 'unavailable', reason: 'workspace', models: [] })
    })
    return () => { active = false }
  }, [open, provider, directory])

  const models = directory?.status === 'loaded' ? directory.models : []
  const listed = models.includes(value)
  const choices = listed ? [value, ...models.filter(model => model !== value)] : models
  const hint = directoryHint(directory)
  const hintId = `${id}-directory`
  const openDirectory = () => {
    setDirectory(cachedProviderModels(provider))
    setOpen(true)
  }

  return (
    <div className="workspace-model-select">
      <label htmlFor={id}>
        <span>{label}{statusLabel && <> <small>{statusLabel}</small></>}
          {value && directory?.status === 'loaded' && !listed && <> <small>当前列表不可选</small></>}
        </span>
      </label>
      <Select id={id} ref={select} aria-label={label} aria-describedby={hint ? hintId : undefined}
        disabled={disabled} open={open} loading={open && !directory}
        showSearch={{ filterOption: (query, option) => Boolean(option?.label.toLowerCase().includes(query.trim().toLowerCase())) }}
        placeholder="选择模型" value={value || undefined}
        notFoundContent={directory ? '没有匹配的模型' : '正在读取模型列表…'}
        menuItemSelectedIcon={<CheckOutlined aria-hidden="true" />}
        options={choices.map(model => ({ value: model, label: model }))}
        onOpenChange={next => {
          if (!next) setOpen(false)
          else if (!hint) openDirectory()
        }}
        onChange={onChange}
      />
      {hint && (
        <div className="workspace-model-directory-status">
          <small id={hintId} className="workspace-resource-hint" role="status">{hint}</small>
          <Button type="link" size="small" disabled={disabled} onClick={() => {
            select.current?.focus()
            openDirectory()
          }}>重试</Button>
        </div>
      )}
    </div>
  )
}
