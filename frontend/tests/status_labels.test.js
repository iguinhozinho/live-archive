import assert from 'node:assert/strict'
import test from 'node:test'
import {
  accountReasonLabel,
  resolveAccountStatusLabel,
  resolveDetectionLabel,
  resolveFbnsReason,
  resolvePollingModeLabel,
  resolveQualityLabel,
} from '../src/status_labels.js'

test('estado desconhecido nunca aparece como offline', () => {
  assert.equal(resolveDetectionLabel('unknown'), 'Verificação inconclusiva')
  assert.notEqual(resolveDetectionLabel('unknown'), resolveDetectionLabel('offline'))
})

test('modo fallback mostra o intervalo em linguagem simples', () => {
  assert.equal(resolvePollingModeLabel('fallback_5_min'), 'Verificação de segurança a cada 5 min')
})

test('HTTP 401 não é apresentado como prova de sessão expirada', () => {
  assert.match(accountReasonLabel('web_http_401_unclassified'), /não confirma que a sessão expirou/)
})

test('motivos técnicos conhecidos são traduzidos sem expor o código cru', () => {
  assert.match(accountReasonLabel('private_api_disabled_no_safe_web_detector'), /sem alternativa segura/)
  assert.match(resolveFbnsReason('connecting'), /Conectando/)
})

test('qualidade suspeita pede revisão e desafio exige ação clara', () => {
  assert.equal(resolveQualityLabel('suspeita'), 'Revisar')
  assert.equal(resolveAccountStatusLabel('blocked'), 'Ação necessária')
})
