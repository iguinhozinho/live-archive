import { Component, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import {
  Eye,
  EyeOff,
  LoaderCircle,
  LogOut,
  RefreshCw,
  Search,
  X,
} from 'lucide-react'
import {
  accountReasonLabel,
  resolveAccountStatusLabel,
  resolveDetectionLabel,
  resolveFbnsLabel,
  resolveFbnsReason,
  resolveOperationalReason,
  resolvePollingModeLabel,
  resolveQualityLabel,
} from './status_labels.js'
import './style.css'

const DEFAULT_REFRESH_INTERVAL = 10_000

// ============================================================================
// SAFE NUMERIC, DATE & CLIPBOARD HELPERS
// ============================================================================
function toNumber(val, fallback = 0) {
  if (typeof val === 'number') return Number.isFinite(val) ? val : fallback
  if (typeof val === 'string') {
    const cleaned = val.trim().replace(',', '.')
    const parsed = Number.parseFloat(cleaned)
    return Number.isFinite(parsed) ? parsed : fallback
  }
  return fallback
}

function formatDecimal(val, digits = 1, fallback = '--') {
  const num = toNumber(val, NaN)
  if (!Number.isFinite(num)) return fallback
  return num.toFixed(digits)
}

function formatGigabytes(val) {
  const formatted = formatDecimal(val, 1, '')
  if (!formatted) return '--'
  return `${formatted} GB`
}

function getRecordingMegabytes(item) {
  if (!item || typeof item !== 'object') return 0
  const bytes = toNumber(item.size_bytes, NaN)
  if (Number.isFinite(bytes) && bytes > 0) {
    return bytes / (1024 * 1024)
  }
  return toNumber(item.size_mb, 0)
}

function formatRecordingSize(item) {
  if (!item) return '--'
  const mb = getRecordingMegabytes(item)
  if (mb <= 0 && item.size_mb === 'N/A') return 'N/A'
  if (mb >= 1024) return `${formatDecimal(mb / 1024, 2, '0.00')} GB`
  return `${formatDecimal(mb, 2, '0.00')} MB`
}

function parsePtBrDate(str) {
  if (!str || typeof str !== 'string') return 0
  const match = str.trim().match(/^(\d{2})\/(\d{2})\/(\d{4})(?:\s+(\d{2}):(\d{2})(?::(\d{2}))?)?/)
  if (match) {
    const [, dd, mm, yyyy, hh = '0', min = '0', ss = '0'] = match
    return Date.UTC(Number(yyyy), Number(mm) - 1, Number(dd), Number(hh), Number(min), Number(ss))
  }
  const ts = Date.parse(str)
  return Number.isFinite(ts) ? ts : 0
}

function formatTimestamp(val, fallback = 'Aguardando ciclo') {
  if (!val) return fallback
  if (typeof val === 'number' && Number.isFinite(val)) {
    const ms = val < 1e12 ? val * 1000 : val
    const d = new Date(ms)
    if (!Number.isNaN(d.getTime())) {
      return d.toLocaleString('pt-BR', {
        day: '2-digit',
        month: '2-digit',
        year: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
      })
    }
  }
  if (typeof val === 'string' && val.trim()) return val.trim()
  return fallback
}

async function copyTextSafe(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      /* fallback below */
    }
  }
  try {
    const textarea = document.createElement('textarea')
    textarea.value = text
    textarea.style.position = 'fixed'
    textarea.style.opacity = '0'
    document.body.appendChild(textarea)
    textarea.focus()
    textarea.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(textarea)
    return ok
  } catch {
    return false
  }
}

const LOG_LINE_RE = /^\[([^\]]+)\]\s+(INFO|WARNING|WARN|ERROR|CRITICAL|DEBUG)\s+([^\s-]+)\s*-\s*(.*)$/i

function parseLogLine(rawLine) {
  const text = String(rawLine ?? '')
  const match = text.match(LOG_LINE_RE)
  if (!match) {
    const lower = text.toLowerCase()
    const level =
      lower.includes('error') || lower.includes('exception') || lower.includes('critical')
        ? 'ERROR'
        : lower.includes('warn')
          ? 'WARNING'
          : lower.includes('info')
            ? 'INFO'
            : 'RAW'
    return { raw: text, ts: '', level, mod: '', msg: text }
  }
  const [, ts, rawLvl, mod, msg] = match
  const up = rawLvl.toUpperCase()
  const level = up === 'WARN' ? 'WARNING' : up === 'CRITICAL' ? 'ERROR' : up
  return { raw: text, ts, level, mod, msg }
}

// Helper HTTP JSON fetcher
async function requestJson(url, options = {}) {
  const response = await fetch(url, { cache: 'no-store', ...options })
  let payload = {}
  try {
    payload = await response.json()
  } catch {
    /* empty */
  }
  if (!response.ok) {
    throw new Error(payload.error || `Falha na requisição (${response.status})`)
  }
  return payload
}

// ============================================================================
// URL ROUTING HOOK
// ============================================================================
function routeToTab(pathname) {
  const clean = String(pathname || '/').toLowerCase()
  if (clean.startsWith('/settings') || clean.startsWith('/accounts') || clean.startsWith('/contas')) {
    return 'accounts'
  }
  if (clean.startsWith('/recordings') || clean.startsWith('/archive') || clean.startsWith('/gravacoes')) {
    return 'recordings'
  }
  if (clean.startsWith('/logs')) {
    return 'logs'
  }
  return 'overview'
}

function tabToRoute(tab) {
  if (tab === 'accounts') return '/settings'
  if (tab === 'recordings') return '/recordings'
  if (tab === 'logs') return '/logs'
  return '/console'
}

function useActiveTab() {
  const [tab, setTabState] = useState(() => routeToTab(window.location.pathname))

  useEffect(() => {
    const onPopState = () => setTabState(routeToTab(window.location.pathname))
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])

  const setTab = useCallback((nextTab) => {
    setTabState(nextTab)
    const nextPath = tabToRoute(nextTab)
    if (window.location.pathname !== nextPath) {
      window.history.pushState({}, '', nextPath)
    }
  }, [])

  return [tab, setTab]
}

// ============================================================================
// AUTH & TELEMETRY HOOKS
// ============================================================================
function useAuth() {
  const [state, setState] = useState({ checked: false, authenticated: false, configured: false })
  const [error, setError] = useState('')

  async function check() {
    try {
      const payload = await requestJson('/api/auth/session')
      setState({
        checked: true,
        authenticated: Boolean(payload.authenticated),
        configured: Boolean(payload.configured),
      })
    } catch (err) {
      setError(err.message)
      setState((prev) => ({ ...prev, checked: true }))
    }
  }

  async function login(password) {
    try {
      await requestJson('/api/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password }),
      })
      setError('')
      setState((prev) => ({ ...prev, authenticated: true }))
      return true
    } catch (err) {
      setError(err.message)
      return false
    }
  }

  const logout = useCallback(async () => {
    try {
      await fetch('/api/auth/logout', { method: 'POST' })
    } finally {
      setState((prev) => ({ ...prev, authenticated: false }))
    }
  }, [])

  useEffect(() => {
    void check()
  }, [])

  return { ...state, error, login, logout }
}

function useDashboardData(enabled = true, onUnauthorized) {
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [updatedAt, setUpdatedAt] = useState(null)
  const [autoRefresh, setAutoRefresh] = useState(true)

  const refresh = useCallback(
    async (isManual = false) => {
      if (isManual) setLoading(true)
      try {
        const res = await fetch('/api/data', { cache: 'no-store' })
        if (res.status === 401) {
          onUnauthorized?.()
          return
        }
        if (!res.ok) throw new Error(`Status ${res.status}`)
        const payload = await res.json()
        setData(payload)
        setError('')
        setUpdatedAt(new Date())
      } catch {
        setError('Telemetria temporariamente indisponível. O motor de captura continua em operação no host.')
      } finally {
        setLoading(false)
      }
    },
    [onUnauthorized]
  )

  useEffect(() => {
    if (!enabled) {
      setData(null)
      setLoading(false)
      return undefined
    }
    void refresh()
    if (!autoRefresh) return undefined

    const timer = window.setInterval(() => {
      void refresh()
    }, DEFAULT_REFRESH_INTERVAL)
    return () => window.clearInterval(timer)
  }, [enabled, autoRefresh, refresh])

  return { data, error, loading, updatedAt, autoRefresh, setAutoRefresh, refresh }
}

// ============================================================================
// STATUS TONE & LABEL MAPPERS
// ============================================================================
function resolveDetectionTone(status) {
  if (status === 'live') return 'good'
  if (status === 'offline') return 'cyan'
  if (status === 'unknown') return 'warn'
  if (status === 'unavailable') return 'bad'
  return 'neutral'
}

function resolveServiceTone(color) {
  if (color === 'green') return 'good'
  if (color === 'orange') return 'warn'
  if (color === 'red') return 'bad'
  return 'neutral'
}

function resolveAccountTone(status) {
  if (status === 'healthy' || status === 'configured') return 'good'
  if (status === 'cooldown' || status === 'unknown') return 'warn'
  if (status === 'blocked' || status === 'missing') return 'bad'
  return 'neutral'
}

function isActionRequiredLog(entry) {
  if (entry.level === 'ERROR') return true
  return /sess[aã]o|auth|login|required|challenge|checkpoint|credencial|configura[cç][aã]o pendente|falha critica|upload.*falhou|todas as contas/i.test(entry.msg)
}

// ============================================================================
// ERROR BOUNDARY (PREVENTS BLANK SCREEN ON UNEXPECTED DATA)
// ============================================================================
class ErrorBoundary extends Component {
  constructor(props) {
    super(props)
    this.state = { hasError: false, message: '' }
  }

  static getDerivedStateFromError(error) {
    return { hasError: true, message: error?.message || 'Erro inesperado de renderização.' }
  }

  render() {
    if (this.state.hasError) {
      return (
        <main className="auth-gate" aria-labelledby="error-title">
          <div className="auth-card">
            <div className="auth-card__header">
              <h1 id="error-title" className="auth-card__title">O painel encontrou um erro</h1>
              <div className="auth-card__sub">{this.state.message}</div>
            </div>
            <div className="auth-card__body">
              <button
                type="button"
                className="btn-action btn-action--primary"
                style={{ width: '100%', justifyContent: 'center' }}
                onClick={() => window.location.reload()}
              >
                <span>Recarregar Painel</span>
              </button>
            </div>
          </div>
        </main>
      )
    }
    return this.props.children
  }
}

// ============================================================================
// PRIVATE DASHBOARD LOGIN
// ============================================================================
function LoginGate({ configured, error, onLogin }) {
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [submitting, setSubmitting] = useState(false)

  async function handleSubmit(e) {
    e.preventDefault()
    if (!password) return
    setSubmitting(true)
    await onLogin(password)
    setSubmitting(false)
  }

  return (
    <main className="auth-gate" aria-labelledby="login-title">
      <div className="auth-card">
        <div className="auth-card__header">
          <div>
            <h1 id="login-title" className="auth-card__title">Live Archive</h1>
          </div>
        </div>

        <div className="auth-card__body">
          {!configured && (
            <div className="noc-notice noc-notice--warn">
              <span>A senha do painel ainda não foi configurada no servidor.</span>
            </div>
          )}

          {error && (
            <div className="noc-notice noc-notice--error">
              <span>{error}</span>
            </div>
          )}

          <form onSubmit={handleSubmit} style={{ display: 'flex', flexDirection: 'column', gap: '14px' }}>
            <div className="form-group">
              <label className="form-label" htmlFor="noc-password-input">
                Senha do painel
              </label>
              <div className="auth-input-group">
                <input
                  id="noc-password-input"
                  type={showPassword ? 'text' : 'password'}
                  placeholder="Digite sua senha"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  autoComplete="current-password"
                  autoFocus
                  disabled={!configured || submitting}
                />
                <button
                  type="button"
                  className="auth-input-toggle"
                  onClick={() => setShowPassword(!showPassword)}
                  aria-label={showPassword ? 'Ocultar senha' : 'Mostrar senha'}
                  aria-pressed={showPassword}
                  title={showPassword ? 'Ocultar senha' : 'Mostrar senha'}
                >
                  {showPassword ? <EyeOff size={17} aria-hidden="true" /> : <Eye size={17} aria-hidden="true" />}
                </button>
              </div>
            </div>

            <button
              type="submit"
              className="btn-action btn-action--primary"
              style={{ width: '100%', justifyContent: 'center', height: '38px' }}
              disabled={!configured || submitting || !password}
            >
              {submitting && <LoaderCircle size={15} className="spin" />}
              <span>{submitting ? 'Acessando…' : 'Acessar painel'}</span>
            </button>
          </form>
        </div>
      </div>
    </main>
  )
}

// ============================================================================
// HEADER TELEMETRY & NAVIGATION BAR
// ============================================================================
function NocHeader({
  activeTab,
  onSelectTab,
  data,
  loading,
  updatedAt,
  autoRefresh,
  setAutoRefresh,
  onRefresh,
  onLogout,
}) {
  const runtime = data?.runtime || {}
  const target = (Array.isArray(data?.targets) && data.targets[0]) || ''

  const brokerStatus = data?.status === 'ativo' ? 'Disponível' : 'Indisponível'
  const brokerTone = resolveServiceTone(data?.status_color)

  const timeString = updatedAt
    ? updatedAt.toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
    : '--:--:--'

  return (
    <div className="noc-header-wrap">
      <header className="noc-header">
        <button
          type="button"
          className="noc-brand"
          onClick={() => onSelectTab('overview')}
          aria-label="Voltar ao resumo"
        >
          <div className="noc-brand__title">
            <div className="noc-brand__name">
              LIVE ARCHIVE
            </div>
          </div>
        </button>

        {/* Primary Navigation Tabs */}
        <nav className="noc-nav" aria-label="Módulos do painel">
          <button
            type="button"
            className={`noc-nav__tab ${activeTab === 'overview' ? 'is-active' : ''}`}
            onClick={() => onSelectTab('overview')}
          >
            <span>Resumo</span>
          </button>

          <button
            type="button"
            className={`noc-nav__tab ${activeTab === 'accounts' ? 'is-active' : ''}`}
            onClick={() => onSelectTab('accounts')}
          >
            <span>Contas</span>
          </button>

          <button
            type="button"
            className={`noc-nav__tab ${activeTab === 'recordings' ? 'is-active' : ''}`}
            onClick={() => onSelectTab('recordings')}
          >
            <span>Gravações</span>
          </button>

          <button
            type="button"
            className={`noc-nav__tab ${activeTab === 'logs' ? 'is-active' : ''}`}
            onClick={() => onSelectTab('logs')}
          >
            <span>Atividade</span>
          </button>
        </nav>

        <div className="header-actions">
          {/* Auto Refresh Toggle */}
          <button
            type="button"
            className={`btn-action header-auto-refresh ${autoRefresh ? '' : 'btn-action--danger'}`}
            onClick={() => setAutoRefresh(!autoRefresh)}
            title={autoRefresh ? 'Pausar atualização' : 'Retomar atualização'}
            aria-pressed={autoRefresh}
          >
            <span>{autoRefresh ? 'Atualização ativa' : 'Pausada'}</span>
          </button>

          {/* Manual Refresh Button */}
          <button
            type="button"
            className="btn-action header-refresh"
            onClick={() => onRefresh(true)}
            title="Atualizar agora"
            aria-label={`Atualizar dados. Última atualização: ${timeString}`}
          >
            <RefreshCw size={13} className={loading ? 'spin' : ''} />
            <span>{timeString}</span>
          </button>

          {/* Logout */}
          <button type="button" className="btn-icon" onClick={onLogout} title="Sair" aria-label="Sair">
            <LogOut size={14} />
          </button>
        </div>
      </header>

      {/* Target and recording queue */}
      <div className="telemetry-subbar">
        <div className="telemetry-strip">
          {target ? <a
            href={`https://www.instagram.com/${target}/`}
            target="_blank"
            rel="noreferrer"
            className="telemetry-chip telemetry-chip--highlight telemetry-chip--link"
            aria-label={`Perfil monitorado: @${target}`}
          >
            <span className="telemetry-chip__label">Perfil</span>
            <span className="telemetry-chip__val">@{target}</span>
          </a> : <span className="telemetry-chip">Perfil não configurado</span>}

          <div className="telemetry-chip">
            <span className={`live-dot live-dot--${brokerTone}`} />
            <span className="telemetry-chip__label">Fila</span>
            <span className="telemetry-chip__val">{brokerStatus}</span>
          </div>
        </div>
      </div>
    </div>
  )
}

// ============================================================================
// TOP TELEMETRY GRID CARDS
// ============================================================================
function TelemetryGrid({ data }) {
  const runtime = data?.runtime || {}
  const disk = data?.disk || {}
  const protectedPoll = runtime.polling_mode === 'protected'
  const stale = protectedPoll && Date.now() / 1000 > Number(runtime.next_story_check || 0) + 90
  const lastRound = stale ? 'unavailable' : runtime.last_round_status || 'waiting'
  const pushOnly = data?.push_only
  const pushReady = data?.fbns_status === 'ativo'
  const detectionTone = pushOnly ? (pushReady ? 'good' : 'warn') : resolveDetectionTone(lastRound)

  const fbnsTone = resolveServiceTone(data?.fbns_color)
  const fbnsText = resolveFbnsLabel(data?.fbns_status)

  const accountCounts = data?.account_counts || { healthy: 0, total: 0, attention: 0, disabled: 0, capture: 0 }
  const captureCount = toNumber(accountCounts.capture, 0)
  const healthyCaptureCount = toNumber(accountCounts.healthy, 0)
  const attentionCount = toNumber(accountCounts.attention, 0)
  const accountTone = captureCount === 0 ? 'neutral' : attentionCount > 0 ? 'warn' : 'good'

  const diskPercentValue = toNumber(disk.percent ?? disk.percent_used, NaN)
  const hasDiskData = Number.isFinite(diskPercentValue)
  const diskPercent = hasDiskData ? diskPercentValue : 0
  const diskTone = hasDiskData ? resolveServiceTone(disk.color) : 'neutral'

  return (
    <div className="telemetry-grid">
      {/* 1. Detecção & Polling */}
      <div className={`telemetry-card telemetry-card--${detectionTone}`}>
        <div className="telemetry-card__header">
          <span className="telemetry-card__title">
            Monitoramento de Lives
          </span>
          <span className={`live-dot live-dot--${detectionTone}`} />
        </div>
        <div className="telemetry-card__body">
          <span className="telemetry-card__val">{pushOnly ? (pushReady ? 'Aguardando aviso' : 'Detecção parada') : resolveDetectionLabel(lastRound)}</span>
          <span className="telemetry-card__meta">
            {pushOnly ? 'Somente notificações' : resolvePollingModeLabel(runtime.polling_mode || 'normal')}
          </span>
        </div>
        {runtime.last_round_reason && (
          <div className="telemetry-card__meta" style={{ fontSize: '10px', color: 'var(--text-muted)' }}>
            {stale ? 'Verificação atrasada' : protectedPoll && runtime.last_round_reason === 'story_feed'
              ? 'Story Feed · ' + formatTimestamp(runtime.last_round_at)
              : resolveOperationalReason(runtime.last_round_reason)}
          </div>
        )}
        {runtime.last_dispatch_failure_at && (
          <div className="telemetry-card__meta">
            Última falha ao enviar à fila: @{runtime.last_dispatch_failure_target || 'desconhecido'}
            {' · '}{formatTimestamp(runtime.last_dispatch_failure_at)}
          </div>
        )}
      </div>

      {/* 2. Listener FBNS */}
      <div className={`telemetry-card telemetry-card--${fbnsTone}`}>
        <div className="telemetry-card__header">
          <span className="telemetry-card__title">
            Notificações push (FBNS)
          </span>
          <span className={`live-dot live-dot--${fbnsTone}`} />
        </div>
        <div className="telemetry-card__body">
          <span className="telemetry-card__val">{fbnsText}</span>
        </div>
        {data?.fbns_reason && (
          <div className="telemetry-card__meta" style={{ fontSize: '10px', color: 'var(--text-muted)' }}>
            {resolveFbnsReason(data.fbns_reason)}
            {data.realtime_summary && <div>{data.realtime_summary}</div>}
          </div>
        )}
      </div>

      {/* 3. Pool de Contas */}
      <div
        className={`telemetry-card telemetry-card--${accountTone}`}
      >
        <div className="telemetry-card__header">
          <span className="telemetry-card__title">
            Contas de captura
          </span>
        </div>
        <div className="telemetry-card__body">
          <span className="telemetry-card__val">
            {captureCount === 0 ? '0' : `${healthyCaptureCount} / ${captureCount}`}
          </span>
          {attentionCount > 0 && (
            <span className="telemetry-card__meta" style={{ color: 'var(--neon-amber)' }}>
              {attentionCount} requer atenção
            </span>
          )}
        </div>
        {accountCounts.disabled > 0 && (
          <div className="telemetry-card__meta" style={{ fontSize: '10px', color: 'var(--text-muted)' }}>
            {accountCounts.disabled} desativadas
          </div>
        )}
      </div>

      {/* 4. Armazenamento e Disco */}
      <div className={`telemetry-card telemetry-card--${diskTone === 'neutral' ? 'cyan' : diskTone}`}>
        <div className="telemetry-card__header">
          <span className="telemetry-card__title">
            Armazenamento Local
          </span>
          {hasDiskData && <span className="telemetry-card__meta">{formatGigabytes(disk.free_gb)} livres</span>}
        </div>
        <div className="telemetry-card__body">
          <span className="telemetry-card__val">
            {hasDiskData ? `${formatDecimal(diskPercent, 1)}% usado` : 'Sem dados'}
          </span>
          {hasDiskData && (
            <span className="telemetry-card__meta">
              {formatGigabytes(disk.used_gb)} / {formatGigabytes(disk.total_gb)}
            </span>
          )}
        </div>
        {hasDiskData && (
          <div className="telemetry-card__bar">
            <div
              className={`telemetry-card__bar-fill telemetry-card__bar-fill--${diskTone}`}
              style={{ width: `${Math.min(Math.max(diskPercent, 0), 100)}%` }}
            />
          </div>
        )}
      </div>
    </div>
  )
}

// ============================================================================
// OPERATIONAL STATUS RIBBON
// ============================================================================
function OperationalRibbon({ runtime }) {
  const lastUpload = runtime?.last_upload || runtime?.capture_file
  const lastQuality = runtime?.last_quality_status || runtime?.capture_quality
  const lastCheck = runtime?.last_round_at || runtime?.last_poll_at
  const items = [
    lastUpload && { key: 'upload', label: 'Último arquivo', value: String(lastUpload), accent: true },
    lastQuality && { key: 'quality', label: 'Qualidade', value: resolveQualityLabel(lastQuality) },
    lastCheck && { key: 'check', label: 'Última verificação', value: formatTimestamp(lastCheck, '') },
  ].filter(Boolean)

  if (items.length === 0) return null

  return (
    <section className="operational-ribbon">
      {items.map((item) => (
        <div key={item.key} className={`ribbon-item${item.accent ? ' ribbon-item--accent' : ''}`}>
          <span className="ribbon-item__label">{item.label}</span>
          <span className="ribbon-item__value" title={item.value}>{item.value}</span>
        </div>
      ))}
    </section>
  )
}

// ============================================================================
// QUICK ACCOUNT POOL STRIP (VISIBLE RIGHT ON MAIN OVERVIEW)
// ============================================================================
function QuickAccountsStrip({ accounts = [], onEditAccount, onAddAccount, onOpenFullView }) {
  return (
    <section className="accounts-strip-panel">
      <div className="accounts-strip-header">
        <div className="noc-panel__title">
          <span>Contas monitoradas</span>
        </div>
        <div style={{ display: 'flex', gap: '6px', flexWrap: 'wrap' }}>
          <button type="button" className="btn-action btn-action--primary" onClick={onAddAccount}>
            <span>Adicionar conta</span>
          </button>
          <button type="button" className="btn-action" onClick={onOpenFullView}>
            <span>Gerenciar contas</span>
          </button>
        </div>
      </div>

      {accounts.length > 0 ? (
        <div className="accounts-strip-grid">
          {accounts.map((acc) => {
            const status = acc.health?.status || 'unknown'
            const tone = resolveAccountTone(status)
            return (
              <button
                key={acc.label}
                type="button"
                className="acc-card"
                onClick={() => onEditAccount(acc)}
              >
                <div className="acc-card__top">
                  <div className="acc-card__identity">
                    <span className={`live-dot live-dot--${tone}`} />
                    <span className="acc-card__label">{acc.label}</span>
                    <span className="acc-card__username">@{acc.username || 'sem-usuario'}</span>
                  </div>
                  <span
                    className="acc-tag"
                    style={{
                      color:
                        tone === 'good'
                          ? 'var(--neon-emerald)'
                          : tone === 'bad'
                            ? 'var(--neon-rose)'
                            : 'var(--neon-amber)',
                    }}
                  >
                    {resolveAccountStatusLabel(status)}
                  </span>
                </div>
                <div className="acc-card__reason">{accountReasonLabel(acc.health?.reason)}</div>
                <div className="acc-card__tags">
                  <span className="acc-tag">
                    {acc.role === 'notification_only' ? 'Recebe avisos' : 'Captura'}
                  </span>
                  <span className="acc-tag">{sessionLabel(acc.session_kind)}</span>
                </div>
              </button>
            )
          })}
        </div>
      ) : (
        <div className="empty-box" style={{ padding: '18px' }}>
          <p>Nenhuma conta cadastrada.</p>
        </div>
      )}
    </section>
  )
}

// ============================================================================
// RECORDINGS & MEDIA PANEL
// ============================================================================
function RecordingsPanel({ recordings = [] }) {
  const [search, setSearch] = useState('')
  const [formatFilter, setFormatFilter] = useState('ALL')
  const [sortKey, setSortKey] = useState('newest')
  const [selectedFile, setSelectedFile] = useState(null)
  const [copiedUrl, setCopiedUrl] = useState(false)

  const safeRecordings = useMemo(() => (Array.isArray(recordings) ? recordings : []), [recordings])

  // Filtered & Sorted list with safe numeric & date comparators
  const filtered = useMemo(() => {
    return safeRecordings
      .filter((item) => {
        const name = String(item?.name || '').toLowerCase()
        const matchesSearch = !search || name.includes(search.toLowerCase())
        if (!matchesSearch) return false
        if (formatFilter === 'MKV') return name.endsWith('.mkv')
        if (formatFilter === 'MP4') return name.endsWith('.mp4')
        if (formatFilter === 'WEBM') return name.endsWith('.webm')
        return true
      })
      .sort((a, b) => {
        if (sortKey === 'largest') {
          return getRecordingMegabytes(b) - getRecordingMegabytes(a)
        }
        const timeA = parsePtBrDate(a?.mtime)
        const timeB = parsePtBrDate(b?.mtime)
        if (sortKey === 'oldest') return timeA - timeB
        return timeB - timeA
      })
  }, [safeRecordings, search, formatFilter, sortKey])

  // Current active recording
  const activeRecording = useMemo(() => {
    if (selectedFile) {
      const found = safeRecordings.find((r) => r?.name === selectedFile)
      if (found) return found
    }
    return filtered[0] || null
  }, [selectedFile, safeRecordings, filtered])

  // Safe numeric total size in MB
  const totalSizeMb = useMemo(() => {
    return safeRecordings.reduce((acc, curr) => acc + getRecordingMegabytes(curr), 0)
  }, [safeRecordings])

  const totalSizeText =
    totalSizeMb >= 1024
      ? `${formatDecimal(totalSizeMb / 1024, 2, '0.00')} GB`
      : `${formatDecimal(totalSizeMb, 1, '0.0')} MB`

  const canPlayNative = Boolean(activeRecording?.name && /\.(mp4|webm)$/i.test(activeRecording.name))

  async function handleCopyStreamUrl(filename) {
    const url = `${window.location.origin}/downloads/${encodeURIComponent(filename)}`
    const ok = await copyTextSafe(url)
    if (ok) {
      setCopiedUrl(true)
      setTimeout(() => setCopiedUrl(false), 2500)
    }
  }

  return (
    <div className="noc-panel">
      <div className="noc-panel__header">
        <div className="noc-panel__title">
          <span>Gravações locais</span>
        </div>
        <div className="noc-panel__actions">
          {safeRecordings.length > 0 && (
            <span className="noc-panel__badge">
              {safeRecordings.length} {safeRecordings.length === 1 ? 'arquivo' : 'arquivos'} · {totalSizeText}
            </span>
          )}
        </div>
      </div>

      {safeRecordings.length > 0 ? (
        <>
          <div className="recordings-controls">
            <div className="search-field">
              <Search size={13} />
              <input
                type="text"
                placeholder="Buscar gravação"
                aria-label="Buscar gravação"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
              />
            </div>

            <div className="format-pills">
              {['ALL', 'MKV', 'MP4', 'WEBM'].map((fmt) => (
                <button
                  key={fmt}
                  type="button"
                  className={`pill-btn ${formatFilter === fmt ? 'is-active' : ''}`}
                  onClick={() => setFormatFilter(fmt)}
                >
                  {fmt === 'ALL' ? 'Todos' : fmt}
                </button>
              ))}
            </div>

            <select
              value={sortKey}
              onChange={(e) => setSortKey(e.target.value)}
              className="form-select"
              aria-label="Ordenar gravações"
              style={{ padding: '4px 8px', fontSize: '10px', minHeight: '28px' }}
            >
              <option value="newest">Mais recentes</option>
              <option value="oldest">Mais antigas</option>
              <option value="largest">Maior tamanho</option>
            </select>
          </div>

          <div className="recordings-table-wrap">
            {filtered.length > 0 ? (
              <table className="recordings-table">
            <thead>
              <tr>
                <th>Arquivo</th>
                <th>Formato</th>
                <th>Data / Hora</th>
                <th>Tamanho</th>
                <th style={{ textAlign: 'right' }}>Ações</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((item) => {
                const name = String(item?.name || '')
                const lower = name.toLowerCase()
                const isMkv = lower.endsWith('.mkv')
                const isMp4 = lower.endsWith('.mp4')
                const isWebm = lower.endsWith('.webm')
                const isSelected = activeRecording?.name === name

                return (
                  <tr
                    key={name}
                    className={isSelected ? 'is-selected' : ''}
                    tabIndex={0}
                    aria-selected={isSelected}
                    onClick={() => setSelectedFile(name)}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault()
                        setSelectedFile(name)
                      }
                    }}
                    style={{ cursor: 'pointer' }}
                  >
                    <td>
                      <span className="recording-title" title={name}>
                        {name.replace(/\.(mkv|mp4|webm)$/i, '')}
                      </span>
                    </td>
                    <td>
                      <span className={`format-tag format-tag--${isMkv ? 'mkv' : isMp4 ? 'mp4' : 'webm'}`}>
                        {isMkv ? 'MKV' : isMp4 ? 'MP4' : isWebm ? 'WEBM' : 'RAW'}
                      </span>
                    </td>
                    <td style={{ color: 'var(--text-muted)' }}>{item?.mtime || '--'}</td>
                    <td style={{ color: 'var(--text-secondary)' }}>{formatRecordingSize(item)}</td>
                    <td>
                      <div className="recording-actions">
                        <a
                          href={`/downloads/${encodeURIComponent(name)}`}
                          download
                          className="btn-table-action btn-table-action--download"
                          onClick={(e) => e.stopPropagation()}
                        >
                          <span>Baixar</span>
                        </a>
                      </div>
                    </td>
                  </tr>
                )
              })}
            </tbody>
              </table>
            ) : (
              <div className="empty-box">
                <p>Nenhuma gravação corresponde aos filtros.</p>
              </div>
            )}
          </div>
        </>
      ) : (
        <div className="empty-box">
          <p>Nenhuma gravação local.</p>
        </div>
      )}

      {/* Embedded Player Dock */}
      {activeRecording && (
        <div className="player-dock">
          <div className="player-dock__header">
            <span className="player-dock__name" title={activeRecording.name}>
              {activeRecording.name}
            </span>
            <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
              <span style={{ color: 'var(--text-muted)', fontFamily: 'var(--font-mono)' }}>
                {formatRecordingSize(activeRecording)}
              </span>
              <a
                href={`/downloads/${encodeURIComponent(activeRecording.name)}`}
                download
                className="btn-action btn-action--primary"
                style={{ padding: '4px 10px', fontSize: '10px', minHeight: '26px' }}
              >
                <span>Baixar</span>
              </a>
            </div>
          </div>

          {canPlayNative ? (
            <video
              key={activeRecording.name}
              controls
              preload="metadata"
              className="player-video"
              src={`/media/${encodeURIComponent(activeRecording.name)}`}
            >
              <track kind="captions" />
            </video>
          ) : (
            <div className="player-mkv-notice">
              <div className="player-mkv-notice__top">
                <span>Arquivo MKV</span>
              </div>
              <p>
                Este formato pode não tocar no navegador. Baixe e abra no VLC ou mpv.
              </p>
              <div style={{ display: 'flex', gap: '8px', marginTop: '4px', flexWrap: 'wrap' }}>
                <a
                  href={`/downloads/${encodeURIComponent(activeRecording.name)}`}
                  download
                  className="btn-action btn-action--primary"
                >
                  <span>Baixar .MKV ({formatRecordingSize(activeRecording)})</span>
                </a>
                <button
                  type="button"
                  className="btn-action"
                  onClick={() => handleCopyStreamUrl(activeRecording.name)}
                >
                  <span>{copiedUrl ? 'Link Copiado!' : 'Copiar Link de Download'}</span>
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// ============================================================================
// TERMINAL LOG STREAM CONSOLE
// ============================================================================
function TerminalLogConsole({ logLines = [], tall = false }) {
  const [levelFilter, setLevelFilter] = useState('ALL')
  const [search, setSearch] = useState('')
  const [autoScroll, setAutoScroll] = useState(true)
  const [copied, setCopied] = useState(false)
  const viewportRef = useRef(null)

  const parsedLogs = useMemo(() => {
    const safeLines = Array.isArray(logLines) ? logLines : []
    return safeLines.map((line) => parseLogLine(line))
  }, [logLines])

  const filteredLogs = useMemo(() => {
    return parsedLogs.filter((entry) => {
      if (search && !entry.raw.toLowerCase().includes(search.toLowerCase())) return false
      if (levelFilter === 'ACTION' && !isActionRequiredLog(entry)) return false
      if (levelFilter === 'INFO' && entry.level !== 'INFO') return false
      if (levelFilter === 'WARN' && entry.level !== 'WARNING') return false
      if (levelFilter === 'ERROR' && entry.level !== 'ERROR') return false
      return true
    })
  }, [parsedLogs, search, levelFilter])

  useEffect(() => {
    if (autoScroll && viewportRef.current) {
      viewportRef.current.scrollTop = viewportRef.current.scrollHeight
    }
  }, [filteredLogs, autoScroll])

  async function handleCopyLogs() {
    const text = filteredLogs.map((item) => item.raw).join('\n')
    const ok = await copyTextSafe(text)
    if (ok) {
      setCopied(true)
      setTimeout(() => setCopied(false), 2000)
    }
  }

  return (
    <div className="noc-panel">
      <div className="noc-panel__header">
        <div className="noc-panel__title">
          <span>Eventos do Sistema</span>
        </div>
        <div className="noc-panel__actions">
          {parsedLogs.length > 0 && <button
            type="button"
            className={`btn-action ${autoScroll ? 'btn-action--primary' : ''}`}
            onClick={() => setAutoScroll(!autoScroll)}
            style={{ padding: '3px 8px', fontSize: '10px', minHeight: '26px' }}
            title={autoScroll ? 'Pausar acompanhamento' : 'Retomar acompanhamento'}
            aria-pressed={autoScroll}
          >
            <span>Acompanhar</span>
          </button>}
          {parsedLogs.length > 0 && <button
            type="button"
            className="btn-action"
            onClick={handleCopyLogs}
            style={{ padding: '3px 8px', fontSize: '10px', minHeight: '26px' }}
          >
            <span>{copied ? 'Copiado!' : 'Copiar eventos'}</span>
          </button>}
        </div>
      </div>

      {/* Terminal Toolbar */}
      {parsedLogs.length > 0 && <div className="terminal-bar">
        <div className="terminal-filters">
          {[
            { id: 'ALL', label: 'TODOS' },
            { id: 'ACTION', label: 'AÇÃO NECESSÁRIA' },
            { id: 'INFO', label: 'INFO' },
            { id: 'WARN', label: 'AVISOS' },
            { id: 'ERROR', label: 'ERROS' },
          ].map((lvl) => (
            <button
              key={lvl.id}
              type="button"
              className={`level-tag ${levelFilter === lvl.id ? `is-active level-tag--${lvl.id.toLowerCase()}` : ''}`}
              onClick={() => setLevelFilter(lvl.id)}
            >
              {lvl.label}
            </button>
          ))}
        </div>

        <div className="terminal-search">
          <input
            type="text"
            placeholder="Filtrar eventos (ex: primary, live, fallback, 401)..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        </div>

        {search && (
          <button
            type="button"
            className="btn-icon"
            style={{ width: '24px', height: '24px' }}
            onClick={() => setSearch('')}
            title="Limpar filtro"
            aria-label="Limpar filtro"
          >
            <X size={12} />
          </button>
        )}
      </div>}

      {/* Monospace Log Lines Viewport */}
      <div className={`terminal-viewport ${tall ? 'terminal-viewport--tall' : ''}`} ref={viewportRef}>
        {filteredLogs.length > 0 ? (
          filteredLogs.map((entry, idx) => {
            const isError = entry.level === 'ERROR'
            const isWarn = entry.level === 'WARNING'

            let lineClass = 'terminal-line'
            if (isError) lineClass += ' terminal-line--error'
            else if (isWarn) lineClass += ' terminal-line--warn'

            const lvlClass = isError
              ? 'terminal-line__lvl--error'
              : isWarn
                ? 'terminal-line__lvl--warn'
                : 'terminal-line__lvl--info'

            return (
              <div key={`${idx}-${entry.ts}`} className={lineClass}>
                <span className="terminal-line__num">{idx + 1}</span>
                {entry.ts ? (
                  <>
                    <span className="terminal-line__ts">{entry.ts}</span>
                    <span className={`terminal-line__lvl ${lvlClass}`}>{entry.level}</span>
                    {entry.mod && <span className="terminal-line__mod">{entry.mod}</span>}
                    <span className="terminal-line__content">{entry.msg}</span>
                  </>
                ) : (
                  <span className="terminal-line__content">{entry.raw}</span>
                )}
              </div>
            )
          })
        ) : (
          <div className="empty-box">
            <p>{parsedLogs.length === 0 ? 'Nenhum evento registrado.' : 'Nenhum evento corresponde aos filtros.'}</p>
          </div>
        )}
      </div>

      {parsedLogs.length > 0 && <div className="terminal-footer">
        <span>
          {filteredLogs.length} de {parsedLogs.length} eventos
        </span>
      </div>}
    </div>
  )
}

// ============================================================================
// REUSABLE ACCOUNT MANAGER (USED IN BOTH FULL VIEW AND SLIDE-OVER DRAWER)
// ============================================================================
const EMPTY_ACCOUNT = {
  label: '',
  username: '',
  session_id: '',
  enabled: true,
  private_api_enabled: false,
  role: 'capture',
  clear_session: false,
  confirm_challenge_resolved: false,
}

function useAccountManager(initialAccounts = [], initialSelectedLabel = '', onRefreshTelemetry) {
  const [accounts, setAccounts] = useState(initialAccounts)
  const [form, setForm] = useState(EMPTY_ACCOUNT)
  const [editing, setEditing] = useState(false)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  useEffect(() => {
    if (Array.isArray(initialAccounts) && initialAccounts.length > 0 && accounts.length === 0) {
      setAccounts(initialAccounts)
    }
  }, [initialAccounts, accounts.length])

  const fetchAccounts = useCallback(async () => {
    try {
      setLoading(true)
      const res = await requestJson('/api/admin/accounts')
      setAccounts(Array.isArray(res.accounts) ? res.accounts : [])
      setError('')
    } catch (err) {
      setError(err.message)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void fetchAccounts()
  }, [fetchAccounts])

  const selectForEdit = useCallback((acc) => {
    if (!acc) return
    setEditing(true)
    setNotice('')
    setError('')
    setForm({
      ...EMPTY_ACCOUNT,
      label: acc.label || '',
      username: acc.username || '',
      enabled: Boolean(acc.enabled),
      private_api_enabled: Boolean(acc.private_api_enabled),
      role: acc.role || 'capture',
    })
  }, [])

  useEffect(() => {
    if (initialSelectedLabel && accounts.length > 0) {
      const targetAcc = accounts.find((a) => a.label === initialSelectedLabel)
      if (targetAcc) selectForEdit(targetAcc)
    }
  }, [initialSelectedLabel, accounts, selectForEdit])

  function startNew() {
    setEditing(false)
    setNotice('')
    setError('')
    setForm(EMPTY_ACCOUNT)
  }

  function handleFieldChange(e) {
    const { name, value, type, checked } = e.target
    setForm((prev) => ({
      ...prev,
      [name]: type === 'checkbox' ? checked : value,
    }))
  }

  async function handleSave(e) {
    e.preventDefault()
    setSaving(true)
    setError('')
    setNotice('')
    try {
      await requestJson('/api/admin/accounts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(form),
      })
      setNotice(`Conta '${form.label}' salva. O monitor usará a configuração na próxima rodada.`)
      await fetchAccounts()
      onRefreshTelemetry?.()
      setEditing(true)
      setForm((prev) => ({
        ...prev,
        session_id: '',
        clear_session: false,
        confirm_challenge_resolved: false,
      }))
    } catch (err) {
      setError(err.message)
    } finally {
      setSaving(false)
    }
  }

  async function handleDelete(label) {
    if (!label) return
    if (!window.confirm(`Remover '${label}' do rodízio? O arquivo de sessão será preservado no disco.`)) return
    try {
      await requestJson(`/api/admin/accounts/${encodeURIComponent(label)}`, { method: 'DELETE' })
      setNotice(`Conta '${label}' removida do rodízio.`)
      startNew()
      await fetchAccounts()
      onRefreshTelemetry?.()
    } catch (err) {
      setError(err.message)
    }
  }

  return {
    accounts,
    form,
    editing,
    loading,
    saving,
    error,
    notice,
    fetchAccounts,
    selectForEdit,
    startNew,
    handleFieldChange,
    handleSave,
    handleDelete,
  }
}

function AccountFormBlock({ manager }) {
  const { form, editing, saving, startNew, handleFieldChange, handleSave, handleDelete } = manager
  const formId = useId()
  const [showSessionId, setShowSessionId] = useState(false)

  useEffect(() => {
    setShowSessionId(false)
  }, [form.label, editing])

  return (
    <form className="account-form-panel" onSubmit={handleSave}>
      <div className="account-form-panel__title">
        <span>{editing ? `Editar conta: ${form.label}` : 'Adicionar conta'}</span>
        {editing && (
          <button
            type="button"
            className="btn-action"
            onClick={startNew}
            style={{ padding: '3px 8px', fontSize: '10px', minHeight: '24px' }}
          >
            <span>Nova conta</span>
          </button>
        )}
      </div>

      <div className="drawer-grid-2">
        <div className="form-group">
          <label className="form-label" htmlFor={`${formId}-label`}>Nome da conta</label>
          <input
            id={`${formId}-label`}
            name="label"
            className="form-input"
            placeholder="Ex.: conta-reserva"
            pattern="[A-Za-z0-9][A-Za-z0-9_-]{0,31}"
            required
            value={form.label}
            onChange={handleFieldChange}
            disabled={editing}
          />
        </div>

        <div className="form-group">
          <label className="form-label" htmlFor={`${formId}-username`}>Usuário do Instagram</label>
          <input
            id={`${formId}-username`}
            name="username"
            className="form-input"
            placeholder="Ex.: nome de usuário"
            autoComplete="off"
            value={form.username}
            onChange={handleFieldChange}
          />
        </div>
      </div>

      <div className="form-group">
        <label className="form-label" htmlFor={`${formId}-session`}>
          <span>Cookie de sessão do Instagram</span>
          <span style={{ fontSize: '10px', color: 'var(--neon-cyan)' }}>
            {form.role === 'notification_only' ? 'necessário para receber avisos' : 'necessário para monitorar'}
          </span>
        </label>
        <div className="session-input-group">
          <input
            id={`${formId}-session`}
            name="session_id"
            type={showSessionId ? 'text' : 'password'}
            className="form-input session-input-group__field"
            placeholder={editing ? 'Vazio mantém o cookie atual' : 'Cole o cookie sessionid'}
            autoComplete="off"
            value={form.session_id}
            onChange={handleFieldChange}
          />
          <button
            type="button"
            className="session-input-toggle"
            onClick={() => setShowSessionId((visible) => !visible)}
            aria-label={showSessionId ? 'Ocultar cookie de sessão' : 'Mostrar cookie de sessão'}
            aria-controls={`${formId}-session`}
            aria-pressed={showSessionId}
            title={showSessionId ? 'Ocultar cookie de sessão' : 'Mostrar cookie de sessão'}
          >
            {showSessionId ? <EyeOff size={17} aria-hidden="true" /> : <Eye size={17} aria-hidden="true" />}
          </button>
        </div>
        <small className="form-hint">
          Use o cookie <code>sessionid</code>, não a senha. Conclua qualquer verificação no Instagram antes de renovar.
        </small>
      </div>

      <div className="form-group">
        <label className="form-label" htmlFor={`${formId}-role`}>Uso da conta</label>
        <select id={`${formId}-role`} name="role" className="form-select" value={form.role} onChange={handleFieldChange}>
          <option value="capture">Monitoramento e captura</option>
          <option value="notification_only">Receber avisos</option>
        </select>
      </div>

      <div className="form-checks">
        <label className="check-label">
          <input name="enabled" type="checkbox" checked={form.enabled} onChange={handleFieldChange} />
          <span>
            {form.role === 'notification_only'
              ? 'Habilitar recebimento de avisos'
              : 'Habilitar conta de captura'}
          </span>
        </label>

        <label className="check-label">
          <input
            name="confirm_challenge_resolved"
            type="checkbox"
            checked={form.confirm_challenge_resolved}
            onChange={handleFieldChange}
          />
          <span>Confirme que o desafio do Instagram já foi concluído.</span>
        </label>

        {editing && (
          <>
            <label className="check-label" style={{ color: 'var(--neon-rose)' }}>
              <input
                name="clear_session"
                type="checkbox"
                checked={form.clear_session}
                onChange={handleFieldChange}
              />
              <span>Apagar cookie de sessão salvo</span>
            </label>
          </>
        )}
      </div>

      <div className="form-actions">
        <button type="submit" className="btn-action btn-action--primary" disabled={saving}>
          {saving && <LoaderCircle size={14} className="spin" />}
          <span>{saving ? 'Salvando…' : editing ? 'Salvar' : 'Cadastrar'}</span>
        </button>

        {editing && (
          <button
            type="button"
            className="btn-action btn-action--danger"
            onClick={() => handleDelete(form.label)}
            style={{ marginLeft: 'auto' }}
          >
            <span>Remover conta</span>
          </button>
        )}
      </div>
    </form>
  )
}

function AccountListBlock({ manager }) {
  const { accounts, form, loading, fetchAccounts, selectForEdit, startNew } = manager

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
        <span
          style={{
            fontSize: '11px',
            fontWeight: '700',
            fontFamily: 'var(--font-mono)',
            color: 'var(--text-muted)',
            textTransform: 'uppercase',
          }}
        >
          Contas cadastradas ({accounts.length})
        </span>
        <div style={{ display: 'flex', gap: '6px' }}>
          <button
            type="button"
            className="btn-action"
            onClick={startNew}
            style={{ padding: '3px 8px', fontSize: '10px', minHeight: '26px' }}
          >
            <span>Adicionar conta</span>
          </button>
          <button
            type="button"
            className="btn-icon"
            onClick={fetchAccounts}
            title="Atualizar contas"
            aria-label="Atualizar lista de contas"
            style={{ width: '26px', height: '26px' }}
          >
            <RefreshCw size={12} className={loading ? 'spin' : ''} />
          </button>
        </div>
      </div>

      <div className="account-cards-list">
        {accounts.map((acc) => {
          const healthStatus = acc.health?.status || 'unknown'
          const tone = resolveAccountTone(healthStatus)
          const isSelected = form.label === acc.label

          return (
            <button
              key={acc.label}
              type="button"
              className={`acc-card ${isSelected ? 'is-active' : ''}`}
              onClick={() => selectForEdit(acc)}
            >
              <div className="acc-card__top">
                <div className="acc-card__identity">
                  <span className={`live-dot live-dot--${tone}`} />
                  <span className="acc-card__label">{acc.label}</span>
                  <span className="acc-card__username">@{acc.username || 'usuário não definido'}</span>
                </div>
                <span
                  className="acc-tag"
                  style={{
                    textTransform: 'uppercase',
                    color:
                      tone === 'good'
                        ? 'var(--neon-emerald)'
                        : tone === 'bad'
                          ? 'var(--neon-rose)'
                          : 'var(--neon-amber)',
                  }}
                >
                  {resolveAccountStatusLabel(healthStatus)}
                </span>
              </div>

              <div className="acc-card__reason">{accountReasonLabel(acc.health?.reason)}</div>

              <div className="acc-card__tags">
                <span className="acc-tag">
                  {acc.role === 'notification_only' ? 'Recebe avisos' : 'Captura'}
                </span>
                <span className="acc-tag">{sessionLabel(acc.session_kind)}</span>
                {!acc.enabled && (
                  <span className="acc-tag" style={{ color: 'var(--neon-rose)' }}>
                    Desativada
                  </span>
                )}
              </div>
            </button>
          )
        })}

        {!loading && accounts.length === 0 && (
          <div className="empty-box">
            <p>Nenhuma conta cadastrada.</p>
          </div>
        )}
      </div>
    </div>
  )
}

// Dedicated Full-Page Account Desk View
function DirectControl({ state, refresh }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [confirmed, setConfirmed] = useState('')
  const enabled = state.active || state.forward
  const candidate = state.online && !enabled && state.candidate
  const identity = [state.target, candidate, state.seen].join(':')

  async function save() {
    setBusy(true)
    setError('')
    try {
      await requestJson('/api/admin/direct', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ target: state.target, tag: candidate, seen: state.seen, forward: !enabled }),
      })
      setConfirmed('')
      await refresh()
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="noc-panel direct-control" aria-label="Direct">
      <strong>Direct · @{state.target}</strong>
      <span>{!state.online ? 'Observador indisponível ou sem suporte ao painel'
        : state.active ? 'Encaminhamento ativo' : state.forward ? 'Aguardando aplicação' : 'Em observação'}</span>
      {candidate && <label>
        <input type="checkbox" checked={confirmed === identity}
          onChange={e => setConfirmed(e.target.checked ? identity : '')} />
        Confirmo que o link recebido em {new Date(state.seen * 1000).toLocaleString('pt-BR')} veio do canal correto ({candidate}).
      </label>}
      {state.online && !enabled && !candidate && <span>Aguardando um link de live com ID da transmissão.</span>}
      {(enabled || candidate) && <button type="button" className="btn-action" onClick={save}
        disabled={busy || (!enabled && confirmed !== identity)}>
        {enabled ? 'Desativar encaminhamento' : 'Gravar próximas lives deste canal'}
      </button>}
      {error && <span role="alert">{error}</span>}
    </section>
  )
}

function AccountsDeskView({ initialAccounts, selectedLabel, onRefreshTelemetry, direct }) {
  const manager = useAccountManager(initialAccounts, selectedLabel, onRefreshTelemetry)

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '14px' }}>
      {manager.notice && (
        <div className="noc-notice noc-notice--good">
          <span>{manager.notice}</span>
        </div>
      )}

      {manager.error && (
        <div className="noc-notice noc-notice--error">
          <span>{manager.error}</span>
        </div>
      )}

      <div className="accounts-desk-grid">
        <div className="noc-panel" style={{ padding: '14px' }}>
          <AccountListBlock manager={manager} />
        </div>
        <div>
          <AccountFormBlock manager={manager} />
        </div>
      </div>
      {direct && <DirectControl state={direct} refresh={onRefreshTelemetry} />}
    </div>
  )
}

// Slide-Over Drawer for Quick Account Edits from Overview
function AccountDrawer({ isOpen, onClose, initialAccounts, selectedLabel, onRefreshTelemetry }) {
  const manager = useAccountManager(initialAccounts, selectedLabel, onRefreshTelemetry)

  useEffect(() => {
    function handleKeyDown(e) {
      if (e.key === 'Escape' && isOpen) onClose()
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [isOpen, onClose])

  if (!isOpen) return null

  return (
    <>
      <div className="drawer-backdrop" onClick={onClose} />
      <aside className="account-drawer" role="dialog" aria-modal="true">
        <div className="account-drawer__header">
          <div className="account-drawer__title">
            <span>Gerenciar contas</span>
          </div>
          <button type="button" className="btn-icon" onClick={onClose} title="Fechar" aria-label="Fechar">
            <X size={15} />
          </button>
        </div>

        <div className="account-drawer__body">
          {manager.notice && (
            <div className="noc-notice noc-notice--good">
              <span>{manager.notice}</span>
            </div>
          )}

          {manager.error && (
            <div className="noc-notice noc-notice--error">
              <span>{manager.error}</span>
            </div>
          )}

          <AccountFormBlock manager={manager} />
          <AccountListBlock manager={manager} />
        </div>
      </aside>
    </>
  )
}

// ============================================================================
// MAIN APP COMPONENT
// ============================================================================
function App() {
  const [activeTab, setActiveTab] = useActiveTab()
  const auth = useAuth()
  const dashboard = useDashboardData(auth.authenticated, auth.logout)
  const [drawerState, setDrawerState] = useState({ open: false, selectedLabel: '' })

  if (!auth.checked) {
    return (
      <main className="auth-gate" aria-label="Carregamento do painel">
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: '10px',
            color: 'var(--text-muted)',
            fontFamily: 'var(--font-mono)',
          }}
        >
          <LoaderCircle size={20} className="spin" />
          <span>Verificando acesso ao painel...</span>
        </div>
      </main>
    )
  }

  if (!auth.authenticated) {
    return <LoginGate configured={auth.configured} error={auth.error} onLogin={auth.login} />
  }

  const accounts = dashboard.data?.accounts || []
  const recordings = dashboard.data?.downloads || []
  const logs = dashboard.data?.log_lines || []

  function openDrawerForAccount(acc) {
    setDrawerState({ open: true, selectedLabel: acc?.label || '' })
  }

  return (
    <div className="app-container">
      {/* Header Telemetry & Navigation Bar */}
      <NocHeader
        activeTab={activeTab}
        onSelectTab={setActiveTab}
        data={dashboard.data}
        loading={dashboard.loading}
        updatedAt={dashboard.updatedAt}
        autoRefresh={dashboard.autoRefresh}
        setAutoRefresh={dashboard.setAutoRefresh}
        onRefresh={dashboard.refresh}
        onLogout={auth.logout}
      />

      {/* Main Workspace */}
      <main className="noc-workspace">
        {dashboard.error && (
          <div className="noc-notice noc-notice--warn">
            <span>{dashboard.error}</span>
          </div>
        )}

        {/* Resumo operacional */}
        {activeTab === 'overview' && (
          <>
            <TelemetryGrid data={dashboard.data} />
            <OperationalRibbon runtime={dashboard.data?.runtime} />
            <QuickAccountsStrip
              accounts={accounts}
              onEditAccount={openDrawerForAccount}
              onAddAccount={() => setDrawerState({ open: true, selectedLabel: '' })}
              onOpenFullView={() => setActiveTab('accounts')}
            />
            <div className="noc-split-view">
              <RecordingsPanel recordings={recordings} />
              <TerminalLogConsole logLines={logs} />
            </div>
          </>
        )}

        {/* TAB 2: FULL ACCOUNTS & ROTATION DESK */}
        {activeTab === 'accounts' && (
          <AccountsDeskView
            direct={dashboard.data?.direct_control}
            initialAccounts={accounts}
            selectedLabel={drawerState.selectedLabel}
            onRefreshTelemetry={() => dashboard.refresh(true)}
          />
        )}

        {/* TAB 3: DEDICATED RECORDINGS & PLAYER */}
        {activeTab === 'recordings' && <RecordingsPanel recordings={recordings} />}

        {/* TAB 4: DEDICATED FULL-SCREEN SYSTEM LOGS */}
        {activeTab === 'logs' && <TerminalLogConsole logLines={logs} tall />}
      </main>

      {/* Slide-Over Accounts Drawer */}
      <AccountDrawer
        isOpen={drawerState.open}
        onClose={() => setDrawerState({ open: false, selectedLabel: '' })}
        initialAccounts={accounts}
        selectedLabel={drawerState.selectedLabel}
        onRefreshTelemetry={() => dashboard.refresh(true)}
      />
    </div>
  )
}

createRoot(document.getElementById('root')).render(
  <ErrorBoundary>
    <App />
  </ErrorBoundary>
)

function sessionLabel(kind) {
  return ({ cookie: 'Só cookie, sem dispositivo salvo', device: 'Sessão e dispositivo salvos', invalid: 'Revisar arquivo de sessão' })[kind] || 'Sem sessão local'
}
