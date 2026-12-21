export function resolveDetectionLabel(status) {
  if (status === 'live') return 'Ao vivo'
  if (status === 'offline') return 'Offline confirmado'
  if (status === 'unknown') return 'Verificação inconclusiva'
  if (status === 'unavailable') return 'Contas indisponíveis'
  return 'Aguardando verificação'
}

export function resolvePollingModeLabel(mode) {
  const normalized = String(mode || '').toLowerCase().trim()
  if (normalized === 'normal') return 'Verificações regulares'
  if (normalized === 'protected') return 'Uma conta · 10 min'
  if (normalized === 'disabled') return 'Somente avisos de live (sem consultas)'
  const fallbackInterval = normalized.match(/^fallback_(\d+)_min$/)
  if (fallbackInterval) return `Verificação de segurança a cada ${fallbackInterval[1]} min`
  if (normalized.startsWith('fallback')) return 'Verificação de segurança'
  return mode || 'Modo não informado'
}

export function resolveQualityLabel(value) {
  const normalized = String(value || '').toLowerCase().trim()
  if (normalized === 'ok' || normalized === 'healthy' || normalized === 'validada') return 'Validada'
  if (normalized === 'suspeita' || normalized === 'suspect') return 'Revisar'
  if (!normalized || normalized.includes('aguardando')) return 'Aguardando arquivo finalizado'
  if (/[_:]/.test(normalized)) return 'Consulte o relatório de qualidade'
  return value
}

export function resolveOperationalReason(reason) {
  const raw = String(reason || '').trim()
  if (!raw) return 'Aguardando detalhes da verificação'
  const normalized = raw.toLowerCase()

  if (normalized === 'story_api_error') {
    return 'O Instagram retornou um erro na consulta. Pausa de 30 minutos para proteger a conta.'
  }
  if (normalized === 'story_inconclusive') {
    return 'Resposta inconclusiva. Nova consulta após a pausa de 30 minutos.'
  }

  if (normalized.includes('web_http_401_unclassified') || normalized.includes('http 401')) {
    return 'A consulta foi recusada (HTTP 401); isso, sozinho, não confirma que a sessão expirou.'
  }
  if (normalized.includes('private_api_disabled_no_safe_web_detector')) {
    return 'A verificação autenticada está desativada e não há alternativa segura disponível.'
  }
  if (normalized.includes('user_info_unavailable') || normalized.includes('story_feed_indisponivel')) {
    return 'O Instagram não confirmou se o perfil está ao vivo ou offline nesta rodada.'
  }
  if (normalized.includes('web_no_live_signal')) {
    return 'Perfil acessível; nenhuma live foi sinalizada nesta consulta.'
  }
  if (normalized.includes('rate_limit')) {
    return 'O Instagram limitou as consultas; a conta entrou em pausa de proteção.'
  }
  if (normalized.includes('auth_failed') || normalized.includes('auth_rejected') || normalized.includes('login_required')) {
    return 'O Instagram não aceitou esta sessão; confira a conta antes de tentar novamente.'
  }
  if (normalized.includes('challenge') || normalized.includes('checkpoint')) {
    return 'O Instagram pediu uma verificação de segurança para esta conta.'
  }
  if (normalized.includes('timeout') || normalized.includes('timed out')) {
    return 'A consulta excedeu o tempo limite; o estado da live não foi confirmado.'
  }
  if (/^[a-z0-9_:. -]+$/i.test(raw) && /[_:]/.test(raw)) {
    return 'Confira os eventos recentes para ver o detalhe técnico desta verificação.'
  }
  return raw
}

export function resolveFbnsReason(reason) {
  const raw = String(reason || '').trim()
  const normalized = raw.toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, '')
  const map = {
    'push conectado': 'Conectado; notificações disponíveis.',
    'heartbeat ausente': 'Sem sinal recente do listener de notificações.',
    'mqtt conectado, mas registro de push sem confirmacao': 'Conectado, mas sem confirmação de notificações.',
    'credencial fbns nao configurada': 'Credencial de notificações não configurada.',
    'sessao da conta de notificacoes rejeitada': 'A sessão da conta de notificações foi recusada.',
    'cliente privado rejeitou a sessao': 'O cliente do listener recusou a sessão. Isso não confirma que o cookie do navegador expirou.',
    'cliente privado rejeitou o registro de push': 'O listener não conseguiu registrar notificações.',
    'servidor fbns rejeitou as credenciais de notificacao': 'O serviço de notificações recusou as credenciais configuradas.',
    'registro fbns sem confirmacao; sem nova tentativa automatica': 'O registro de notificações não foi confirmado; nenhuma tentativa automática será feita.',
    'estado mqtt passivo ausente ou incerto; login/registro automatico desativado': 'Não foi possível confirmar o estado das notificações; o login automático está desativado.',
    'conexao fbns indisponivel': 'Conexão do listener indisponível.',
    connecting: 'Conectando ao serviço de notificações.',
    connection_failed: 'Conexão do listener indisponível.',
  }
  if (map[normalized]) return map[normalized]
  if (normalized.startsWith('heartbeat invalido')) return 'O listener enviou um estado inválido. Consulte os eventos recentes.'
  if (/^[a-z0-9_:. -]+$/i.test(raw) && /[_:]/.test(raw)) {
    return 'Estado técnico do listener; consulte os eventos recentes para detalhes.'
  }
  return raw || 'Sem detalhes informados pelo listener.'
}

export function resolveFbnsLabel(status) {
  const normalized = String(status || '').toLowerCase().replace(/_/g, ' ').trim()
  if (normalized === 'ativo') return 'Ativo'
  if (normalized === 'nao configurado') return 'Não configurado'
  return 'Degradado'
}

export function resolveAccountStatusLabel(status) {
  const labels = {
    configured: 'Configurada',
    healthy: 'Disponível',
    unknown: 'Verificação inconclusiva',
    blocked: 'Ação necessária',
    cooldown: 'Em pausa',
    missing: 'Sem sessão',
    disabled: 'Desativada',
  }
  return labels[status] || (status ? 'Estado não reconhecido' : 'Aguardando verificação')
}

export function accountReasonLabel(reason) {
  const labels = {
    private_api: 'Conexão autenticada respondeu normalmente.',
    web_fallback: 'Verificação alternativa concluída.',
    web_no_live_signal: 'Perfil acessível; nenhuma live foi sinalizada.',
    timeout: 'A consulta excedeu o tempo limite; o estado não foi confirmado.',
    request_error: 'Falha temporária de conexão.',
    rate_limit: 'O Instagram limitou as consultas; a conta está em pausa de proteção.',
    auth_failed: 'O Instagram não aceitou esta sessão; confira a conta antes de tentar novamente.',
    login_required: 'O Instagram pediu um novo login para esta sessão.',
    auth_rejected: 'O Instagram recusou esta sessão.',
    challenge: 'O Instagram pediu uma verificação de segurança.',
    user_info_unavailable: 'O Instagram não confirmou se o perfil está ao vivo ou offline.',
    private_api_disabled_no_safe_web_detector: 'Verificação autenticada desativada; sem alternativa segura disponível.',
    web_http_401_unclassified: 'Consulta recusada (HTTP 401); isso não confirma que a sessão expirou.',
  }
  const raw = String(reason || '').trim()
  return labels[raw] || resolveOperationalReason(raw)
}
