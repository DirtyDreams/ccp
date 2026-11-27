/**
 * DirtyProxy — chip w pasku stanu i okno stanu Command Code proxy (ccp).
 *
 * Jeden plik ESM: tylko `@hermes/plugin-sdk` + `react*` (loader odrzuca każdy
 * inny specyfikator). Czyste funkcje mapowania payloadu na to, co widać, są
 * eksportowane — `node --test` importuje ten plik z podstawionym SDK i sprawdza
 * je bez aplikacji.
 *
 * Backend: `/api/plugins/ccp/*` (patrz `dashboard/plugin_api.py`). Tokenów nie
 * dotykamy: limity liczy backend, klucz konta nigdy nie wraca do renderera.
 */

import {
  Badge,
  Button,
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
  EmptyState,
  ErrorState,
  Input,
  ScrollArea,
  Separator,
  Skeleton,
  StatusDot
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useCallback, useEffect, useState } from 'react'


const ID = 'ccp'
// Nazwa widoczna dla człowieka. Identyfikator zostaje `ccp`: trzymają go katalog
// wtyczki, trasa `/api/plugins/ccp/...` i wpisy w config.yaml.
const NAME = 'DirtyProxy'
const POLL_MS = 10_000
const AUTH_POLL_MS = 2_000

/** Etykiety stanów — jedyne miejsce, w którym stan ma polskie słowo. */
export const STATE_LABELS = {
  running: 'działa',
  stopped: 'zatrzymane',
  starting: 'uruchamiam…',
  stopping: 'zatrzymuję…',
  error: 'błąd',
  unavailable: 'niedostępne',
  unknown: '?'
}

/** Kolor kropki: ton `StatusDot` z rdzenia (good / warn / bad / muted). */
const STATE_TONES = {
  running: 'good',
  stopped: 'muted',
  starting: 'warn',
  stopping: 'warn',
  error: 'bad',
  unavailable: 'bad',
  unknown: 'muted'
}

const STATE_ACTIONS = {
  running: ['stop', 'restart'],
  stopped: ['start'],
  error: ['start', 'restart'],
  starting: [],
  stopping: [],
  unavailable: [],
  unknown: []
}

export const ACTION_LABELS = {
  start: 'Uruchom',
  stop: 'Zatrzymaj',
  restart: 'Restart'
}

/** Ścieżka backendu dla każdej akcji — jedna mapa dla przycisku i dla testu. */
export const ACTION_PATHS = {
  start: '/start',
  stop: '/stop',
  restart: '/restart'
}

/**
 * Ile czekać na odpowiedź akcji. Backend sam czeka ≤5 s na port przy starcie
 * i ≤10 s na `inactive` przy stopie, reszta to zapas na `systemctl`.
 */
export const ACTION_TIMEOUTS = {
  start: 15000,
  stop: 20000,
  restart: 30000
}

/** Ścieżki kont i autoryzacji — używane przez przyciski i przez testy. */
export const ACCOUNT_PATHS = {
  list: '/accounts',
  switch: '/accounts/switch',
  start: '/auth/start',
  status: '/auth/status',
  code: '/auth/code',
  cancel: '/auth/cancel'
}

/**
 * Wywołanie akcji w backendzie. Przyciski panelu idą tą jedną drogą, więc
 * `node --test` sprawdza dokładnie to, co robi klik, a nie kopię w teście.
 */
export async function callAction(ctx, action, { timeoutMs } = {}) {
  const path = ACTION_PATHS[action]
  if (!path) throw new Error(`nieznana akcja: ${action}`)
  return ctx.rest(path, { method: 'POST', timeoutMs: timeoutMs || ACTION_TIMEOUTS[action] || 20000 })
}

/** Przycisk „Uruchom” — `POST /start`, odpowiedź `{ok, status}`. */
export function startProxy(ctx) {
  return callAction(ctx, 'start')
}

/** Przycisk „Zatrzymaj” — `POST /stop`, odpowiedź `{ok, status}`. */
export function stopProxy(ctx) {
  return callAction(ctx, 'stop')
}

/** Przycisk „Restart” — `POST /restart` (stop+start w backendzie), `{ok, status}`. */
export function restartProxy(ctx) {
  return callAction(ctx, 'restart')
}

/** Jedna mapa akcja → funkcja, z której korzysta przycisk panelu (`run`). */
export const ACTION_CALLS = {
  start: startProxy,
  stop: stopProxy,
  restart: restartProxy
}

// --------------------------------------------------------------------------- //
// Konta: jedna droga na akcję, eksportowana, żeby test sprawdzał klik
// --------------------------------------------------------------------------- //

export function loadAccounts(ctx) {
  return ctx.rest(ACCOUNT_PATHS.list, { timeoutMs: 8000 })
}

export function switchAccount(ctx, userId) {
  return ctx.rest(ACCOUNT_PATHS.switch, { method: 'POST', body: { userId }, timeoutMs: 40000 })
}

export function startAuth(ctx) {
  return ctx.rest(ACCOUNT_PATHS.start, { method: 'POST', body: {}, timeoutMs: 10000 })
}

export function pollAuth(ctx, state) {
  return ctx.rest(`${ACCOUNT_PATHS.status}?state=${encodeURIComponent(state)}`, { timeoutMs: 8000 })
}

export function submitCode(ctx, code) {
  return ctx.rest(ACCOUNT_PATHS.code, { method: 'POST', body: { code }, timeoutMs: 30000 })
}

export function cancelAuth(ctx, state) {
  return ctx.rest(ACCOUNT_PATHS.cancel, { method: 'POST', body: { state }, timeoutMs: 8000 })
}

/**
 * Drugi klik w trakcie przejścia wraca z backendu jako 409. Most IPC gubi
 * własności błędu i zostawia `"<kod>: <treść>"` w `message`, więc czytamy oba.
 */
export function isBusyError(error) {
  if (!error || typeof error !== 'object') return false
  if (error.statusCode === 409) return true
  const message = typeof error.message === 'string' ? error.message : ''
  return /^\s*409\b/.test(message) || /\b409\b/.test(message)
}

/** Co panel mówi, gdy druga akcja dostała 409 — nie gasimy przy tym znanego stanu. */
export const BUSY_NOTE = 'inna akcja w toku — czekam na stan'

/** Etykieta powodu w panelu: przy `unavailable` to nie „ostatni błąd”, tylko powód. */
export function reasonLabel(state) {
  return state === 'unavailable' ? 'powód' : 'ostatni błąd'
}

const ACTION_VERBS = {
  start: 'uruchamiam…',
  stop: 'zatrzymuję…',
  restart: 'restartuję…'
}

const EMPTY = { state: 'unknown', label: STATE_LABELS.unknown, tone: 'muted', actions: [], chip: `${NAME} · ?` }

export function stateTone(state) {
  return STATE_TONES[state] || STATE_TONES.unknown
}

export function stateActions(state, advertised) {
  const allowed = STATE_ACTIONS[state] || []
  if (Array.isArray(advertised)) {
    // Backend mówi, co jest możliwe; stan mówi, co ma sens. Część wspólna —
    // kontrakt, który sam sobie przeczy, nie daje przycisku, który kłamie.
    return allowed.filter(action => advertised.includes(action))
  }
  return allowed
}

export function stateChip(state) {
  if (state === 'error') return `${NAME} · błąd`
  if (state === 'unknown') return `${NAME} · ?`
  if (state === 'unavailable') return `${NAME} · brak`
  return NAME
}

export function formatUptime(seconds) {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return null
  const total = Math.floor(seconds)
  const days = Math.floor(total / 86400)
  const hours = Math.floor((total % 86400) / 3600)
  const minutes = Math.floor((total % 3600) / 60)
  const secs = total % 60
  if (days > 0) return `${days} d ${String(hours).padStart(2, '0')} h`
  if (hours > 0) return `${hours} h ${String(minutes).padStart(2, '0')} min`
  if (minutes > 0) return `${minutes} min ${String(secs).padStart(2, '0')} s`
  return `${secs} s`
}

/**
 * Payload `/status` (albo błąd transportu) → to, co rysuje chip i okno.
 * `unknown` znaczy „nie wiem”, nigdy „działa”.
 */
export function statusView(payload, transportError) {
  if (transportError || !payload || typeof payload !== 'object') return { ...EMPTY }

  const state = STATE_LABELS[payload.state] ? payload.state : 'unknown'
  const port = payload.port
  const unitState = payload.unit_state || null
  const outsideService = state === 'running' && unitState !== null && unitState !== 'active'
  const label = outsideService ? 'działa (poza usługą)' : STATE_LABELS[state]

  return {
    state,
    label,
    tone: stateTone(state),
    actions: state === 'unknown' ? [] : stateActions(state, payload.actions),
    chip: stateChip(state),
    unit: payload.unit || 'ccp.service',
    port: typeof port === 'number' ? port : null,
    pid: typeof payload.pid === 'number' ? payload.pid : null,
    uptime: formatUptime(payload.uptime_seconds),
    unitState: payload.unit_state || null,
    enabled: payload.enabled === true,
    restarts: typeof payload.restarts === 'number' ? payload.restarts : 0,
    lastError: payload.last_error || null,
    outsideService,
    repoDir: payload.repo_dir || null,
    checkedAt: payload.checked_at || null,
    limits: payload.limits || null,
    limitsError: payload.limits_error || null,
    limitsCached: payload.limits_cached === true,
    speed: payload.speed || null,
    warnings: Array.isArray(payload.warnings) ? payload.warnings : []
  }
}

// --------------------------------------------------------------------------- //
// Czytanie danych: prędkość, limity, konta, komunikaty
// --------------------------------------------------------------------------- //

function number(value) {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

/** Milisekundy bez fałszywej precyzji: 0–9 ms to „<10 ms”, nie „3,4 ms”. */
export function formatLatency(ms) {
  const value = number(ms)
  if (value === null || value < 0) return null
  // Pętla lokalna odpowiada w mniej niż milisekundę; „0 ms" czytałoby się jak brak pomiaru.
  if (value === 0) return '<1 ms'
  if (value < 10) return `${value} ms`
  if (value < 1000) return `${Math.round(value)} ms`
  return `${(value / 1000).toFixed(1)} s`
}

export function formatRate(rate) {
  const value = number(rate)
  if (value === null || value < 0) return null
  if (value >= 100) return `${Math.round(value)} tok/s`
  return `${value.toFixed(1)} tok/s`
}

/** „za 2 h 05 min” / „za 3 dni” / „wygasło” — na podstawie ISO z backendu. */
export function formatResetIn(iso, now = Date.now()) {
  if (typeof iso !== 'string' || !iso) return null
  const target = Date.parse(iso)
  if (!Number.isFinite(target)) return null
  const delta = target - now
  if (delta <= 0) return 'reset za chwilę'
  const minutes = Math.round(delta / 60000)
  const days = Math.floor(minutes / 1440)
  const hours = Math.floor((minutes % 1440) / 60)
  const mins = minutes % 60
  if (days > 0) return `za ${days} d ${String(hours).padStart(2, '0')} h`
  if (hours > 0) return `za ${hours} h ${String(mins).padStart(2, '0')} min`
  return `za ${mins} min`
}

/** „12 s temu” — znacznik, po którym widać, czy okno nie pokazuje starego stanu. */
export function formatAgo(iso, now = Date.now()) {
  if (typeof iso !== 'string' || !iso) return null
  const target = Date.parse(iso)
  if (!Number.isFinite(target)) return null
  const seconds = Math.max(0, Math.round((now - target) / 1000))
  if (seconds < 60) return `${seconds} s temu`
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return `${minutes} min temu`
  const hours = Math.round(minutes / 60)
  return `${hours} h temu`
}

export function formatCredits(value) {
  const amount = number(value)
  if (amount === null) return null
  return amount >= 100 ? amount.toFixed(0) : amount.toFixed(2)
}

function windowView(window) {
  if (!window || typeof window !== 'object') return null
  const used = number(window.used)
  const cap = number(window.cap)
  const percent = number(window.percent)
  return {
    used,
    cap,
    percent,
    barPercent: percent === null ? 0 : Math.max(0, Math.min(100, percent)),
    usedText: used === null ? '—' : formatCredits(used),
    capText: cap === null ? '—' : formatCredits(cap),
    percentText: percent === null ? '—' : `${Math.round(percent)}%`,
    resetText: formatResetIn(window.reset_at),
    exceeded: window.exceeded === true
  }
}

/**
 * Sekcja „Limity”. Brak danych to `available: false` z powodem — nigdy zera,
 * które wyglądają jak pełny zapas.
 */
export function limitsView(payload) {
  const limits = payload && typeof payload === 'object' ? payload.limits : null
  const error = payload && payload.limits_error ? String(payload.limits_error) : null
  if (!limits || typeof limits !== 'object') {
    return { available: false, error, fiveHour: null, weekly: null, creditsText: null, planText: null, tokensText: null }
  }

  const credits = limits.credits && typeof limits.credits === 'object' ? limits.credits : null
  const plan = limits.plan && typeof limits.plan === 'object' ? limits.plan : null
  const tokens = limits.tokens && typeof limits.tokens === 'object' ? limits.tokens : null

  const remaining = credits ? formatCredits(credits.remaining) : null
  const monthly = credits ? formatCredits(credits.monthly) : null
  const purchased = credits ? number(credits.purchased) : null

  const planBits = []
  if (plan && plan.id) planBits.push(String(plan.id))
  if (plan && plan.status && plan.status !== 'active') planBits.push(String(plan.status))
  if (plan && plan.cancel_at_period_end) planBits.push('kończy się z okresem')

  const tokensText = tokens && number(tokens.out) !== null ? `${formatCredits(tokens.out)} tok. wyj.` : null

  return {
    available: true,
    error,
    fiveHour: windowView(limits.five_hour),
    weekly: windowView(limits.weekly),
    credits: credits ? { remaining, monthly, purchased } : null,
    creditsText: remaining === null ? null : `${remaining} kr.`,
    planText: planBits.length ? planBits.join(' · ') : null,
    tokensText,
    // Koniec okresu jest w przyszłości, więc liczymy „za …”, nie „… temu”.
    periodEnd: plan && plan.period_end ? formatResetIn(plan.period_end) : null,
    periodEndIso: plan && plan.period_end ? plan.period_end : null
  }
}

/** Sekcja „Prędkość”: opóźnienie sondy i przepływność ostatnich tur. */
export function speedView(payload) {
  const speed = payload && typeof payload === 'object' ? payload.speed : null
  if (!speed || typeof speed !== 'object') {
    return { hasData: false, latencyText: null, rateText: null, ttftText: null, tokensText: null, lastTurnText: null, samples: 0 }
  }
  const rate = number(speed.tokens_per_second)
  const lastRate = number(speed.last_tokens_per_second)
  return {
    hasData: rate !== null || number(speed.latency_ms) !== null,
    latencyText: formatLatency(speed.latency_ms),
    rateText: formatRate(rate),
    lastRateText: formatRate(lastRate),
    ttftText: formatLatency(speed.ttft_ms),
    tokensText: number(speed.tokens_out) === null ? null : `${Math.round(speed.tokens_out)} tok.`,
    lastTurnText: formatAgo(speed.last_turn_at),
    samples: number(speed.samples) || 0,
    history: Array.isArray(speed.history) ? speed.history.slice(-10) : []
  }
}

/** Lista kont bez kluczy — tytuł, podtytuł, znacznik aktywnego. */
export function accountsView(payload) {
  const raw = payload && typeof payload === 'object' && Array.isArray(payload.accounts) ? payload.accounts : []
  const activeId = payload && payload.active ? payload.active : null
  const list = raw.map(account => {
    const title = account.userName || account.name || account.email || 'konto'
    const bits = []
    if (account.name && account.name !== title) bits.push(account.name)
    if (account.email && account.email !== title) bits.push(account.email)
    if (account.keyName) bits.push(account.keyName)
    return {
      userId: account.userId,
      title,
      subtitle: bits.join(' · '),
      active: account.userId === activeId,
      authenticatedAt: account.authenticatedAt || null
    }
  })
  return {
    activeId,
    count: list.length,
    list,
    hasActive: list.some(item => item.active)
  }
}

/** Ostrzeżenia + ostatni błąd w jednej liście, którą rysuje sekcja „Problemy”. */
export function warningsView(status) {
  const view = status || {}
  const items = []
  for (const warning of Array.isArray(view.warnings) ? view.warnings : []) {
    if (!warning || !warning.message) continue
    items.push({ kind: warning.kind === 'error' ? 'error' : 'warn', message: String(warning.message) })
  }
  if (view.lastError) items.push({ kind: 'error', message: String(view.lastError), label: reasonLabel(view.state) })
  if (view.outsideService) {
    items.push({ kind: 'warn', message: 'port żyje, ale usługa stoi — proxy uruchomione poza systemd' })
  }
  // Backend dokłada ostrzeżenie „limity niedostępne: …”; nie dublujemy go tutaj.
  const hasLimitsWarning = items.some(item => item.message.startsWith('limity niedostępne'))
  if (!view.limits && view.limitsError && !hasLimitsWarning) {
    items.push({ kind: 'info', message: `limity: ${view.limitsError}` })
  }
  return items
}

const AUTH_MESSAGES = {
  idle: null,
  starting: 'otwieram stronę logowania…',
  waiting: 'czekam na logowanie w przeglądarce…',
  submitting: 'sprawdzam kod…',
  done: 'konto dodane',
  error: 'nie udało się autoryzować konta'
}

/** Stan pola kodu: czy blokować przycisk, co pokazać pod polem. */
export function authView(auth) {
  const phase = auth && AUTH_MESSAGES[auth.phase] !== undefined ? auth.phase : 'idle'
  const busy = phase === 'starting' || phase === 'waiting' || phase === 'submitting'
  return {
    phase,
    busy,
    canSubmit: phase !== 'starting' && phase !== 'submitting',
    tone: phase === 'error' ? 'bad' : phase === 'done' ? 'good' : 'muted',
    message: (auth && auth.message) || AUTH_MESSAGES[phase],
    waiting: phase === 'waiting',
    hasError: phase === 'error'
  }
}

// --------------------------------------------------------------------------- //
// Styl: tylko zmienne motywu, żadnych kolorów z palca
// --------------------------------------------------------------------------- //

const CHIP_STYLE = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: '5px',
  height: '100%',
  padding: '0 6px',
  border: 0,
  borderRadius: 0,
  background: 'transparent',
  color: 'var(--ui-text-tertiary)',
  font: 'inherit',
  fontSize: '0.6875rem',
  lineHeight: 1,
  cursor: 'pointer'
}

const DIALOG_STYLE = {
  width: 'min(92vw, 40rem)',
  maxWidth: '40rem',
  maxHeight: '85vh',
  display: 'flex',
  flexDirection: 'column',
  gap: '10px',
  overflow: 'hidden'
}

const SECTION_STYLE = {
  display: 'flex',
  flexDirection: 'column',
  gap: '6px',
  padding: '10px 2px'
}

const SECTION_TITLE_STYLE = {
  color: 'var(--ui-text-tertiary)',
  fontSize: '0.6875rem',
  textTransform: 'uppercase',
  letterSpacing: '0.04em'
}

const GRID_STYLE = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit, minmax(9rem, 1fr))',
  gap: '8px'
}

const CARD_STYLE = {
  display: 'flex',
  flexDirection: 'column',
  gap: '2px',
  padding: '8px 10px',
  border: '1px solid var(--ui-stroke-secondary)',
  borderRadius: '6px'
}

const METRIC_STYLE = {
  color: 'var(--ui-text-primary)',
  fontSize: '1.05rem',
  fontVariantNumeric: 'tabular-nums',
  lineHeight: 1.2
}

const HINT_STYLE = { color: 'var(--ui-text-tertiary)', fontSize: '0.6875rem', lineHeight: 1.4 }
const VALUE_STYLE = { color: 'var(--ui-text-primary)', fontVariantNumeric: 'tabular-nums', textAlign: 'right' }
const LABEL_STYLE = { color: 'var(--ui-text-tertiary)' }
const ROW_STYLE = { display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', gap: '10px', fontSize: '0.75rem' }
const ERROR_STYLE = {
  color: 'var(--ui-text-secondary)',
  fontSize: '0.75rem',
  lineHeight: 1.4,
  whiteSpace: 'pre-wrap',
  overflowWrap: 'anywhere'
}

const BAR_TRACK_STYLE = {
  height: '6px',
  borderRadius: '3px',
  background: 'var(--ui-stroke-secondary)',
  overflow: 'hidden'
}

function barFillStyle(percent, exceeded) {
  return {
    height: '100%',
    width: `${Math.max(2, Math.min(100, percent))}%`,
    background: exceeded ? 'var(--ui-text-primary)' : 'var(--ui-accent)',
    opacity: exceeded ? 0.6 : 1
  }
}

function Row({ label, value }) {
  if (value === null || value === undefined || value === '') return null
  return jsxs('div', {
    style: ROW_STYLE,
    children: [jsx('span', { style: LABEL_STYLE, children: label }), jsx('span', { style: VALUE_STYLE, children: value })]
  })
}

function Section({ title, children, aside }) {
  return jsxs('div', {
    style: SECTION_STYLE,
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', gap: '8px' },
        children: [
          jsx('span', { style: SECTION_TITLE_STYLE, children: title }),
          aside ? jsx('span', { style: HINT_STYLE, children: aside }) : null
        ]
      }),
      children
    ]
  })
}

function Metric({ label, value, hint }) {
  return jsxs('div', {
    style: CARD_STYLE,
    children: [
      jsx('span', { style: HINT_STYLE, children: label }),
      jsx('span', { style: METRIC_STYLE, children: value }),
      hint ? jsx('span', { style: HINT_STYLE, children: hint }) : null
    ]
  })
}

function LimitBar({ label, window, hint }) {
  if (!window) return null
  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: '4px' },
    children: [
      jsxs('div', {
        style: ROW_STYLE,
        children: [
          jsx('span', { style: LABEL_STYLE, children: label }),
          jsx('span', {
            style: VALUE_STYLE,
            children: `${window.usedText} / ${window.capText} · ${window.percentText}`
          })
        ]
      }),
      jsx('div', {
        style: BAR_TRACK_STYLE,
        // Bez znanego procentu nie ma paska postępu: `aria-valuenow: 0`
        // czytałoby się jak „pełny zapas”, czyli odwrotnie niż tekst obok.
        ...(window.percent === null
          ? { role: 'img', 'aria-label': `${label}: brak danych o limicie` }
          : {
              role: 'progressbar',
              'aria-valuenow': Math.round(window.barPercent),
              'aria-valuemin': 0,
              'aria-valuemax': 100,
              'aria-label': label
            }),
        children: jsx('div', {
          style: window.percent === null ? { height: '100%', width: '0%' } : barFillStyle(window.barPercent, window.exceeded)
        })
      }),
      hint ? jsx('span', { style: HINT_STYLE, children: hint }) : null
    ]
  })
}

function StatusSection({ view }) {
  const rows = [
    ['stan', view.label],
    ['unit', view.unitState ? `${view.unit} · ${view.unitState}` : view.unit],
    ['PID', view.pid ? String(view.pid) : null],
    ['port', view.port ? String(view.port) : null],
    ['działa od', view.uptime],
    ['restarty', view.restarts > 0 ? `${view.restarts} (auto)` : null],
    ['sprawdzone', formatAgo(view.checkedAt)]
  ]
  return jsx(Section, {
    title: 'Stan proxy',
    children: rows.map(([label, value], index) => jsx(Row, { key: `${label}-${index}`, label, value }))
  })
}

function SpeedSection({ view }) {
  if (!view.hasData) {
    return jsx(Section, {
      title: 'Prędkość',
      children: jsx('span', { style: HINT_STYLE, children: 'brak danych — proxy nie odpowiedziało na próbkę' })
    })
  }
  const hint = view.samples ? `mediana z ${view.samples} tur` : null
  return jsx(Section, {
    title: 'Prędkość',
    aside: view.lastTurnText ? `ostatnia tura ${view.lastTurnText}` : null,
    children: jsxs('div', {
      style: GRID_STYLE,
      children: [
        jsx(Metric, { key: 'lat', label: 'opóźnienie', value: view.latencyText || '—', hint: 'próbka TCP' }),
        jsx(Metric, {
          key: 'rate',
          label: 'przepływność',
          value: view.rateText || 'brak danych',
          hint: hint || 'log bez pomiaru tokenów'
        }),
        jsx(Metric, { key: 'ttft', label: 'pierwszy token', value: view.ttftText || '—' }),
        jsx(Metric, { key: 'tok', label: 'ostatnia tura', value: view.tokensText || '—', hint: view.lastRateText })
      ]
    })
  })
}

function LimitsSection({ view, accountTitle }) {
  // Limity należą do konta — bez tej etykiety nie widać, czy liczby dotyczą
  // aktywnego konta, czy poprzedniego.
  const asideBits = [view.planText, accountTitle ? `konto ${accountTitle}` : null].filter(Boolean)
  if (!view.available) {
    return jsx(Section, {
      title: 'Limity',
      aside: asideBits.length ? asideBits.join(' · ') : 'niedostępne',
      children: jsx('span', {
        style: HINT_STYLE,
        children: view.error ? `nie udało się odczytać limitów: ${view.error}` : 'usługa nie zwróciła limitów'
      })
    })
  }
  return jsxs(Section, {
    title: 'Limity',
    aside: asideBits.join(' · '),
    children: [
      jsxs('div', {
        style: { display: 'flex', flexDirection: 'column', gap: '8px' },
        children: [
          jsx(LimitBar, { key: '5h', label: 'okno 5 h', window: view.fiveHour, hint: view.fiveHour && view.fiveHour.resetText }),
          jsx(LimitBar, {
            key: 'week',
            label: 'okno tygodniowe',
            window: view.weekly,
            hint: view.weekly && view.weekly.resetText
          })
        ]
      }),
      jsx(Separator, {}),
      jsxs('div', {
        style: GRID_STYLE,
        children: [
          jsx(Metric, { key: 'credits', label: 'kredyty', value: view.creditsText || '—', hint: 'miesięczne + kupione' }),
          jsx(Metric, { key: 'daily', label: 'zużycie', value: view.tokensText || '—', hint: 'tokeny wyjściowe' })
        ]
      })
    ]
  })
}

function AccountRow({ account, onUse, busy }) {
  return jsxs('div', {
    style: { ...CARD_STYLE, gap: '4px' },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px' },
        children: [
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '6px', minWidth: 0 },
            children: [
              account.active ? jsx(Badge, { children: 'aktywne' }) : null,
              jsx('span', {
                style: { color: 'var(--ui-text-primary)', fontSize: '0.8125rem', overflow: 'hidden', textOverflow: 'ellipsis' },
                children: account.title
              })
            ]
          }),
          account.active
            ? null
            : jsx(Button, {
                size: 'sm',
                variant: 'outline',
                disabled: busy,
                'aria-label': `Użyj konta ${account.title}`,
                onClick: () => onUse(account.userId),
                children: 'Użyj'
              })
        ]
      }),
      account.subtitle ? jsx('span', { style: HINT_STYLE, children: account.subtitle }) : null
    ]
  })
}

function AccountSection({ accounts, auth, code, onCode, onSubmit, onStart, onCancel, onUse, onOpenDocs, busy }) {
  return jsxs(Section, {
    title: 'Konto',
    aside: accounts.count ? `${accounts.count} w magazynie` : 'brak kont w magazynie',
    children: [
      accounts.count
        ? jsx('div', {
            style: { display: 'flex', flexDirection: 'column', gap: '6px' },
            children: accounts.list.map(account =>
              jsx(AccountRow, { key: account.userId, account, onUse, busy })
            )
          })
        : jsx('span', { style: HINT_STYLE, children: 'Żadne konto nie jest jeszcze zapisane — dodaj pierwsze kodem z przeglądarki.' }),
      jsx(Separator, {}),
      jsxs('div', {
        style: { display: 'flex', flexDirection: 'column', gap: '6px' },
        children: [
          jsx('span', { style: HINT_STYLE, children: 'Autoryzacja innego konta' }),
          jsx('span', {
            style: HINT_STYLE,
            children: '1. Otwórz stronę logowania Command Code. 2. Zaloguj się na wybrane konto. 3. Wklej tutaj kod lub cały adres, na który przekieruje przeglądarka.'
          }),
          jsxs('div', {
            style: { display: 'flex', gap: '6px', flexWrap: 'wrap', alignItems: 'center' },
            children: [
              jsx(Button, {
                size: 'sm',
                variant: 'secondary',
                // `busy` to akcje proxy; `auth.busy` blokuje wielokrotne
                // otwieranie sesji (każda wiązała własny listener i wątek).
                disabled: busy || auth.busy,
                onClick: onStart,
                // W trakcie oczekiwania przycisk jest zablokowany, więc etykieta
                // mówi, na co czekamy — „Otwórz ponownie” sugerowałoby klik.
                children: auth.waiting ? 'Czekam na logowanie…' : 'Otwórz stronę logowania'
              }),
              jsx(Button, { size: 'sm', variant: 'ghost', onClick: onOpenDocs, children: 'Zasady i bezpieczeństwo' })
            ]
          }),
          jsxs('div', {
            style: { display: 'flex', gap: '6px', alignItems: 'center', flexWrap: 'wrap' },
            children: [
              jsx('div', {
                style: { flex: '1 1 12rem', minWidth: '10rem' },
                children: jsx(Input, {
                  value: code,
                  placeholder: 'wklej kod lub adres z przeglądarki',
                  'aria-label': 'kod autoryzacji konta',
                  autoComplete: 'off',
                  spellCheck: false,
                  onChange: event => onCode(event && event.target ? event.target.value : ''),
                  onKeyDown: event => {
                    if (auth.waiting) return
                    if (event && event.key === 'Enter') onSubmit()
                  }
                })
              }),
              jsx(Button, { size: 'sm', disabled: !auth.canSubmit || busy, onClick: onSubmit, children: 'Autoryzuj' }),
              auth.waiting
                ? jsx(Button, { size: 'sm', variant: 'ghost', onClick: onCancel, children: 'Anuluj' })
                : null
            ]
          }),
          auth.message
            ? jsx('span', {
                style: {
                  fontSize: '0.75rem',
                  color: auth.hasError ? 'var(--ui-text-primary)' : 'var(--ui-text-tertiary)',
                  lineHeight: 1.4
                },
                children: auth.message
              })
            : null,
          jsx('span', {
            style: HINT_STYLE,
            children: 'Klucz jest sprawdzany w Command Code i zapisywany lokalnie (0600). Nie trafia do logów ani do tego okna.'
          })
        ]
      })
    ]
  })
}

function ProblemsSection({ items }) {
  if (!items.length) {
    return jsx(Section, {
      title: 'Problemy',
      children: jsx('span', { style: HINT_STYLE, children: 'brak ostrzeżeń' })
    })
  }
  return jsx(Section, {
    title: 'Problemy',
    children: jsx('div', {
      style: { display: 'flex', flexDirection: 'column', gap: '4px' },
      children: items.map((item, index) =>
        jsxs(
          'div',
          {
            style: { display: 'flex', gap: '6px', alignItems: 'baseline' },
            children: [
              jsx(StatusDot, { tone: item.kind === 'error' ? 'bad' : item.kind === 'warn' ? 'warn' : 'muted' }),
              jsx('span', { style: ERROR_STYLE, children: item.label ? `${item.label}: ${item.message}` : item.message })
            ]
          },
          `${item.kind}-${index}`
        )
      )
    })
  })
}

function Chip({ ctx, embedded = false }) {
  const [view, setView] = useState(EMPTY)
  const [open, setOpen] = useState(false)
  const [pending, setPending] = useState(null)
  const [note, setNote] = useState(null)
  const [accounts, setAccounts] = useState({ count: 0, list: [], hasActive: false, activeId: null })
  const [accountsError, setAccountsError] = useState(null)
  const [auth, setAuth] = useState({ phase: 'idle' })
  const [code, setCode] = useState('')
  const [loading, setLoading] = useState(true)
  const [offline, setOffline] = useState(false)

  const load = useCallback(async () => {
    try {
      const payload = await ctx.rest('/status', { timeoutMs: 15000 })
      setView(statusView(payload, false))
      setOffline(false)
      // Dowód, że kontrolka naprawdę renderuje się w działającej aplikacji.
      ctx.rest('/beat', { method: 'POST', body: { state: payload && payload.state } }).catch(() => {})
    } catch (error) {
      // Stan, który znamy, zostaje na ekranie jako „nieaktualny” — pełne
      // wyczyszczenie okna ukryłoby przed użytkownikiem ostatni znany obraz.
      setView(previous => ({ ...previous, stale: true }))
      setOffline(true)
    } finally {
      setLoading(false)
    }
    try {
      const payload = await loadAccounts(ctx)
      setAccounts(accountsView(payload))
      setAccountsError(null)
    } catch (error) {
      setAccountsError(error && error.message ? error.message : String(error))
    }
  }, [ctx])

  useEffect(() => {
    load()
    return ctx.setInterval(() => {
      if (typeof document !== 'undefined' && document.visibilityState === 'visible') load()
    }, POLL_MS)
  }, [load, ctx])

  // Sesja logowania: pytamy o jej stan tylko wtedy, gdy naprawdę czekamy.
  useEffect(() => {
    if (auth.phase !== 'waiting' || !auth.state) return undefined
    return ctx.setInterval(async () => {
      try {
        const result = await pollAuth(ctx, auth.state)
        if (result && result.status === 'authorized') {
          setAuth({ phase: 'done', message: 'konto dodane — lista poniżej' })
          setCode('')
          load()
        } else if (result && (result.status === 'expired' || result.status === 'error')) {
          setAuth({ phase: 'error', message: result.error || 'sesja logowania wygasła' })
        }
      } catch (error) {
        setAuth({ phase: 'error', message: error && error.message ? error.message : 'nie widzę sesji logowania' })
      }
    }, AUTH_POLL_MS)
  }, [auth.phase, auth.state, ctx, load])

  const run = useCallback(
    async action => {
      setPending(action)
      setNote(ACTION_VERBS[action] || action)
      try {
        const result = await ACTION_CALLS[action](ctx)
        const payload = result && result.status
        if (payload) setView(statusView(payload, false))
        setNote(result && result.ok === false ? (payload && payload.last_error) || 'akcja nie powiodła się' : null)
      } catch (error) {
        if (isBusyError(error)) {
          // 409: druga akcja trzyma blokadę. Nie gasimy znanego stanu do `?` —
          // notatka mówi, co się dzieje, a dogrywka w `finally` przyniesie stan.
          setNote(BUSY_NOTE)
        } else {
          const message = error && error.message ? error.message : String(error)
          setNote(message)
          setView(statusView(null, true))
        }
      } finally {
        setPending(null)
        load()
      }
    },
    [ctx, load]
  )

  const useAccount = useCallback(
    async userId => {
      setPending('switch')
      setNote('przełączam konto…')
      try {
        const result = await switchAccount(ctx, userId)
        if (result && result.status) setView(statusView(result.status, false))
        setNote(result && result.ok === false ? result.error || 'nie udało się przełączyć konta' : null)
      } catch (error) {
        setNote(error && error.message ? error.message : String(error))
      } finally {
        setPending(null)
        load()
      }
    },
    [ctx, load]
  )

  const openLoginPage = useCallback(async () => {
    setAuth({ phase: 'starting', message: AUTH_MESSAGES.starting })
    try {
      const session = await startAuth(ctx)
      setAuth({ phase: 'waiting', state: session.state, message: AUTH_MESSAGES.waiting })
      if (session && session.url) {
        const opened = await ctx.os.openExternal(session.url)
        if (opened === false) {
          setAuth({
            phase: 'waiting',
            state: session.state,
            message: `nie udało się otworzyć przeglądarki — otwórz ręcznie: ${session.url}`
          })
        }
      }
    } catch (error) {
      setAuth({ phase: 'error', message: error && error.message ? error.message : 'nie udało się zacząć logowania' })
    }
  }, [ctx])

  const submitCodeValue = useCallback(async () => {
    setAuth(previous => ({ ...previous, phase: 'submitting', message: AUTH_MESSAGES.submitting }))
    try {
      const result = await submitCode(ctx, code)
      const account = result && result.account
      setAuth({ phase: 'done', message: account ? `autoryzowano ${account.userName || account.name || 'konto'}` : 'konto dodane' })
      setCode('')
      load()
    } catch (error) {
      setAuth({ phase: 'error', message: error && error.message ? error.message : 'kod odrzucony' })
    }
  }, [code, ctx, load])

  const cancelLogin = useCallback(async () => {
    if (!auth.state) return
    try {
      await cancelAuth(ctx, auth.state)
    } finally {
      setAuth({ phase: 'idle' })
    }
  }, [auth.state, ctx])

  const actions = view.actions || []
  const busy = pending !== null
  const activeAccount = (accounts.list || []).find(account => account.active)
  const accountTitle = activeAccount ? activeAccount.title : null
  const limits = limitsView(view)
  const speed = speedView(view)
  const problems = warningsView(view)

  // Gdy backend nie odpowiada, pasek nie może dalej wyglądać na świeży odczyt:
  // ostatni znany stan zostaje w oknie, ale chip mówi wprost „?”.
  const chipTone = offline ? 'muted' : view.tone
  const chipText = offline ? `${NAME} · ?` : view.chip
  const chipTitle = offline ? `${NAME} — brak połączenia z backendem` : `${NAME} — ${view.label}`

  const trigger = jsx('button', {
    type: 'button',
    title: chipTitle,
    'aria-label': chipTitle,
    style: CHIP_STYLE,
    children: jsxs('span', {
      style: { display: 'inline-flex', alignItems: 'center', gap: '5px' },
      children: [jsx(StatusDot, { tone: chipTone }), jsx('span', { children: chipText })]
    })
  })

  const body = loading
    ? jsxs('div', {
        style: { display: 'flex', flexDirection: 'column', gap: '8px', padding: '8px 2px' },
        children: [
          jsx(Skeleton, { style: { height: '1.4rem', width: '40%' } }),
          jsx(Skeleton, { style: { height: '3.2rem' } }),
          jsx(Skeleton, { style: { height: '3.2rem' } }),
          jsx(Skeleton, { style: { height: '2.4rem' } })
        ]
      })
    : jsxs('div', {
        style: { display: 'flex', flexDirection: 'column', gap: '4px', padding: '0 2px' },
        children: [
          jsx(StatusSection, { view }),
          jsx(Separator, {}),
          jsx(SpeedSection, { view: speed }),
          jsx(Separator, {}),
          jsx(LimitsSection, { view: limits, accountTitle }),
          jsx(Separator, {}),
          jsx(AccountSection, {
            accounts,
            auth: authView(auth),
            code,
            onCode: setCode,
            onSubmit: submitCodeValue,
            onStart: openLoginPage,
            onCancel: cancelLogin,
            onUse: useAccount,
            onOpenDocs: () => ctx.os.openExternal('https://commandcode.ai/docs'),
            busy
          }),
          accountsError
            ? jsx('span', { style: ERROR_STYLE, children: `konta: ${accountsError}` })
            : null,
          jsx(Separator, {}),
          jsx(ProblemsSection, { items: problems }),
          note
            ? jsx('div', {
                key: 'note',
                style: { ...ERROR_STYLE, color: 'var(--ui-text-tertiary)' },
                children: note
              })
            : null
        ]
      })

  const panel = jsxs(DialogContent, {
    style: DIALOG_STYLE,
    children: [
      jsxs(DialogHeader, {
        children: [
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '8px', justifyContent: 'space-between' },
            children: [
              jsxs('div', {
                style: { display: 'flex', alignItems: 'center', gap: '8px' },
                children: [
                  jsx(StatusDot, { tone: view.tone }),
                  jsx(DialogTitle, { children: NAME }),
                  jsx(Badge, { children: view.label })
                ]
              }),
              offline
                ? jsx('span', { style: HINT_STYLE, children: 'brak połączenia z backendem' })
                : jsx('span', { style: HINT_STYLE, children: formatAgo(view.checkedAt) || '' })
            ]
          }),
          jsx(DialogDescription, {
            children: 'Stan proxy Command Code, limity konta i autoryzacja kolejnych kont.'
          })
        ]
      }),
      offline && !loading
        ? jsx(ErrorState, {
            title: 'Brak połączenia z backendem',
            description: 'Ostatni znany stan jest nieaktualny. Sprawdź, czy gateway Hermesa działa.',
            children: jsx(Button, { size: 'sm', variant: 'outline', onClick: load, children: 'Spróbuj ponownie' })
          })
        : null,
      jsx(ScrollArea, {
        style: { maxHeight: '60vh', paddingRight: '4px' },
        children: body
      }),
      jsx(Separator, {}),
      jsxs('div', {
        style: { display: 'flex', gap: '6px', flexWrap: 'wrap', alignItems: 'center' },
        children: [
          actions.map(action =>
            jsx(
              Button,
              {
                disabled: busy || pending === action,
                onClick: () => run(action),
                size: 'sm',
                variant: action === 'restart' ? 'secondary' : 'outline',
                children: pending === action ? ACTION_VERBS[action] : ACTION_LABELS[action]
              },
              action
            )
          ),
          jsx(Button, { size: 'sm', variant: 'ghost', onClick: load, disabled: busy, children: 'Odśwież' }),
          view.repoDir
            ? jsx(
                Button,
                {
                  size: 'sm',
                  variant: 'ghost',
                  onClick: () => ctx.os.revealPath(view.repoDir),
                  children: 'Pokaż katalog proxy'
                },
                'reveal'
              )
            : null
        ]
      })
    ]
  })

  // W panelu zakładki nie ma czego otwierać: treść jest już na ekranie, a Dialog
  // wstawiłby drugi modal. Ładujemy od razu i zwracamy samą treść.
  useEffect(() => {
    if (embedded) load()
  }, [embedded, load])

  if (embedded) {
    return jsx(ScrollArea, {
      style: { height: '100%', padding: '10px 12px' },
      children: body
    })
  }

  return jsx(Dialog, {
    open,
    onOpenChange: next => {
      setOpen(next)
      if (next) load()
    },
    children: [
      jsx(DialogTrigger, { key: 'trigger', asChild: true, children: trigger }),
      panel
    ]
  })
}

/** Treść okna stanu, bez `<Dialog>` — panel zakładki rysuje ją bezpośrednio. */
export function DirtyProxyPanel({ ctx }) {
  return jsx(Chip, { ctx, embedded: true })
}


// --------------------------------------------------------------------------- //
// Zakładka „Antigravity" — w tym samym pliku, bo runtime loader dopuszcza tylko
// `@hermes/plugin-sdk` i `react*`; import względny wywala całą wtyczkę.
// --------------------------------------------------------------------------- //
const PATH = '/antigravity/status'
const REFRESH_PATH = '/antigravity/refresh'
const REFRESH_TIMEOUT_MS = 30000
const DEFAULT_POLL_MS = 60_000
// Poniżej tych progów pasek dostaje ostrzeżenie/błąd — te same progi co w pozostałych sekcjach.
const WARN_BELOW = 0.25
const BAD_BELOW = 0.1

const AG_HINT_STYLE = { color: 'var(--ui-text-tertiary)', fontSize: '0.6875rem', lineHeight: 1.4 }
const AG_ROW_STYLE = { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px' }
const AG_CARD_STYLE = {
  border: '1px solid var(--ui-border)',
  borderRadius: '8px',
  padding: '8px 10px',
  display: 'flex',
  flexDirection: 'column',
  gap: '6px'
}

/** Pozostało → etykieta + ton kropki + kolor paska. */
export function quotaTone(remaining) {
  if (typeof remaining !== 'number' || !Number.isFinite(remaining)) return { tone: 'muted', label: '?' }
  const pct = Math.round(Math.max(0, Math.min(1, remaining)) * 100)
  const tone = remaining < BAD_BELOW ? 'bad' : remaining < WARN_BELOW ? 'warn' : 'good'
  return { tone, label: `${pct}%` }
}

/** ISO → „za 2 d 18 h" / „za 14 min" / „teraz". Czysta, testowalna. */
export function resetLabel(resetAt, now = Date.now()) {
  const at = resetAt instanceof Date ? resetAt.getTime() : Date.parse(String(resetAt || ''))
  if (!Number.isFinite(at)) return ''
  const seconds = Math.round((at - now) / 1000)
  if (seconds <= 0) return 'teraz'
  const days = Math.floor(seconds / 86400)
  const hours = Math.floor((seconds % 86400) / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  if (days > 0) return `za ${days} d ${hours} h`
  if (hours > 0) return `za ${hours} h ${minutes} min`
  return `za ${minutes} min`
}

/** Payload trasy → to, co rysuje zakładka. Nigdy nie rzuca. */
export function quotaView(payload, transportError) {
  if (transportError) {
    return { kind: 'offline', message: String(transportError.message || transportError), windows: [], pollMs: DEFAULT_POLL_MS }
  }
  if (!payload || typeof payload !== 'object') return { kind: 'loading', windows: [], pollMs: DEFAULT_POLL_MS }
  const pollMs = Number(payload.pollMs) > 0 ? Number(payload.pollMs) : DEFAULT_POLL_MS
  if (payload.ok === false) {
    return {
      kind: 'error',
      message: payload.error || 'nie udało się odczytać limitów',
      code: payload.errorCode || 'unknown',
      signedIn: payload.signedIn !== false,
      sessionKnown: payload.sessionKnown !== false,
      windows: [],
      pollMs
    }
  }
  const windows = (payload.windows || []).map((window, index) => ({
    // Indeks w kluczu: dwa okna bez etykiety w jednej grupie mają identyczny
    // „grupa|okno", a powtórzony key psuje rekompozycję listy Reacta.
    key: `${window.groupRaw || window.group}|${window.window}|${index}`,
    group: window.group || 'Modele',
    window: window.window || '',
    ...quotaTone(window.remaining),
    reset: resetLabel(window.resetAt),
    detail: window.detail || null
  }))
  return {
    kind: windows.length ? 'ready' : 'empty',
    signedIn: payload.signedIn !== false,
    windows,
    cached: Boolean(payload.cached),
    sampledAt: payload.sampledAt || null,
    durationMs: payload.durationMs,
    binary: payload.binary || 'agy',
    pollMs
  }
}

function WindowRow({ window }) {
  return jsxs('div', {
    style: AG_CARD_STYLE,
    children: [
      jsxs('div', {
        style: AG_ROW_STYLE,
        children: [
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '6px' },
            children: [
              jsx(StatusDot, { tone: window.tone }),
              jsx('span', { style: { fontSize: '0.8125rem' }, children: window.group }),
              window.window ? jsx(Badge, { children: window.window }) : null
            ]
          }),
          jsx('span', { style: { fontSize: '0.8125rem', fontVariantNumeric: 'tabular-nums' }, children: window.label })
        ]
      }),
      jsx('div', {
        'aria-hidden': 'true',
        style: { height: '4px', borderRadius: '2px', background: 'var(--ui-border)', overflow: 'hidden' },
        children: jsx('div', {
          style: {
            width: window.label === '?' ? '0%' : window.label,
            height: '100%',
            background: window.tone === 'bad' ? 'var(--ui-danger, #d64545)'
              : window.tone === 'warn' ? 'var(--ui-warning, #d8a02a)'
              : 'var(--ui-success, #2f9e5f)'
          }
        })
      }),
      window.reset ? jsx('span', { style: AG_HINT_STYLE, children: `reset ${window.reset}` }) : null
    ]
  })
}

function AntigravityPanel({ ctx }) {
  const [payload, setPayload] = useState(null)
  const [error, setError] = useState(null)
  const [pending, setPending] = useState(false)

  const load = useCallback(async (force = false) => {
    try {
      const next = force
        ? await ctx.rest(REFRESH_PATH, { method: 'POST', timeoutMs: REFRESH_TIMEOUT_MS })
        : await ctx.rest(PATH, { timeoutMs: REFRESH_TIMEOUT_MS })
      setPayload(next)
      setError(null)
    } catch (failure) {
      setError(failure)
    }
  }, [ctx])

  // Poll tylko gdy zakładka jest widoczna: `agy` to proces, nie tanie HTTP.
  useEffect(() => {
    load(false)
    return undefined
  }, [load])

  useEffect(() => {
    const view = quotaView(payload, error)
    if (!view.pollMs) return undefined
    // Panel renderuje się tylko gdy jego zakładka jest aktywna, więc timer żyje
    // dokładnie tyle, ile widok — sprzątanie w return jest całym „tylko gdy widoczne".
    // Zależność WYŁĄCZNIE od pollMs: `payload` zmienia się po każdym pollu, więc
    // wciągnięcie go tutaj kasowałoby timer przed odpaleniem i polling by nie działał.
    const timer = setInterval(() => load(false), view.pollMs)
    return () => clearInterval(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [quotaView(payload, error).pollMs, load])

  const view = quotaView(payload, error)
  const busy = pending

  const refresh = useCallback(async () => {
    setPending(true)
    try {
      await load(true)
    } finally {
      setPending(false)
    }
  }, [load])

  const reveal = useCallback(() => {
    ctx.os.revealPath(`${ctx.home || '~'}/.gemini/antigravity-cli/log`)
  }, [ctx])

  const header = jsxs('div', {
    style: { ...AG_ROW_STYLE, marginBottom: '8px' },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: '6px' },
        children: [
          jsx(StatusDot, { tone: view.kind === 'ready' ? 'good' : view.kind === 'error' || view.kind === 'offline' ? 'bad' : 'muted' }),
          jsx('strong', { style: { fontSize: '0.8125rem' }, children: 'Antigravity' }),
          jsx(Badge, {
            children: view.sessionKnown === false ? 'brak agy'
              : view.signedIn === false ? 'niezalogowany'
              : 'subskrypcja'
          })
        ]
      }),
      view.sampledAt
        ? jsx('span', { style: AG_HINT_STYLE, children: `sonda ${view.durationMs || '?'} ms` })
        : null
    ]
  })

  let body
  if (view.kind === 'loading') {
    body = jsxs('div', {
      style: { display: 'flex', flexDirection: 'column', gap: '8px', paddingTop: '6px' },
      children: [
        jsx(Skeleton, { style: { height: '1.2rem', width: '45%' } }),
        jsx(Skeleton, { style: { height: '2.4rem' } }),
        jsx(Skeleton, { style: { height: '2.4rem' } })
      ]
    })
  } else if (view.kind === 'offline') {
    body = jsx(ErrorState, {
      title: 'Brak połączenia z backendem',
      description: view.message,
      children: jsx(Button, { size: 'sm', variant: 'outline', onClick: () => load(false), children: 'Spróbuj ponownie' })
    })
  } else if (view.kind === 'error') {
    body = jsx(ErrorState, {
      title: 'Nie udało się odczytać limitów',
      description: view.message,
      children: jsx(Button, { size: 'sm', variant: 'outline', onClick: refresh, children: 'Odśwież' })
    })
  } else if (view.kind === 'empty') {
    body = jsx(EmptyState, { title: 'Brak okien limitów', description: 'agy nie zwrócił żadnego okna.' })
  } else {
    body = jsx('div', {
      style: { display: 'flex', flexDirection: 'column', gap: '6px' },
      children: view.windows.map(window => jsx(WindowRow, { window }, window.key))
    })
  }

  return jsxs(ScrollArea, {
    style: { height: '100%', padding: '10px 12px' },
    children: [
      header,
      body,
      jsx(Separator, { style: { margin: '10px 0 8px' } }),
      jsxs('div', {
        style: { display: 'flex', gap: '6px', flexWrap: 'wrap' },
        children: [
          jsx(Button, { size: 'sm', variant: 'outline', onClick: refresh, disabled: busy, children: busy ? 'odświeżam…' : 'Odśwież' }),
          jsx(Button, { size: 'sm', variant: 'ghost', onClick: reveal, children: 'Pokaż log agy' })
        ]
      }),
      jsx('p', {
        style: { ...AG_HINT_STYLE, marginTop: '8px' },
        children: `Źródło: ${view.binary || 'agy'} -p=/quota. Limity liczy subskrypcja; to okno nic nie wysyła.`
      })
    ]
  })
}

export default {
  id: ID,
  name: 'DirtyProxy',
  register(ctx) {
    ctx.register({
      id: 'chip',
      area: 'statusBar.right',
      order: 90,
      render: () => jsx(Chip, { ctx })
    })
    // Panele o tym samym `placement` układają się jako zakładki (SDK: „Panes"), więc
    // druga zakładka to drugi wpis, nie własny komponent z zakładkami.
    ctx.register({
      id: 'dirtyproxy-pane',
      area: 'panes',
      title: NAME,
      data: { placement: 'right', width: '420px' },
      render: () => jsx(DirtyProxyPanel, { ctx })
    })
    ctx.register({
      id: 'antigravity-pane',
      area: 'panes',
      title: 'Antigravity',
      data: { placement: 'right', width: '420px' },
      render: () => jsx(AntigravityPanel, { ctx })
    })
  }
}
