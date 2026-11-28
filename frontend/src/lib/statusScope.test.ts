import { describe, expect, it } from 'vitest'
import type { ServiceStatus, SystemStatus } from '@/lib/systemStatus'
import { relevantIssues, routeDependencies, shouldEscalateStatus } from '@/lib/statusScope'

function svc(id: string, status: ServiceStatus['status'], critical = false): ServiceStatus {
  return {
    id,
    name: id,
    group: 'market_data',
    critical,
    status,
    latency_ms: 10,
    last_ok_at: null,
    last_checked_at: null,
    detail: '',
    quota: null,
  }
}

function snapshot(...services: ServiceStatus[]): SystemStatus {
  return {
    generated_at: '2026-11-28T00:00:00Z',
    overall: services.some((s) => s.status !== 'ok') ? 'degraded' : 'ok',
    services,
  }
}

const fmpOut = snapshot(svc('api', 'ok', true), svc('postgres', 'ok', true), svc('fmp', 'degraded'))

describe('routeDependencies', () => {
  it('content pages only depend on core', () => {
    for (const p of ['/glossary', '/glossary/beta', '/methodology', '/about', '/pricing', '/stocks', '/legal']) {
      expect(routeDependencies(p)).toEqual(['api', 'postgres'])
    }
  })

  it('ticker pages depend on quotes and fundamentals; the /stocks index does not', () => {
    expect(routeDependencies('/stocks/NVDA')).toContain('fmp')
    expect(routeDependencies('/stocks')).not.toContain('fmp')
  })

  it('home is an exact match and ignores query strings', () => {
    expect(routeDependencies('/')).toContain('news_worker')
    expect(routeDependencies('/research?symbol=NVDA')).toContain('forecast')
  })

  it('does not match on a shared prefix without a path boundary', () => {
    // '/statusboard' is not '/status'
    expect(routeDependencies('/statusboard')).toEqual(['api', 'postgres'])
    expect(routeDependencies('/status')).toBe('*')
  })
})

describe('shouldEscalateStatus', () => {
  it('does not escalate an FMP quota issue on /glossary', () => {
    expect(shouldEscalateStatus(fmpOut, false, '/glossary')).toBe(false)
  })

  it('escalates the same issue on a page built from FMP data', () => {
    expect(shouldEscalateStatus(fmpOut, false, '/dividends')).toBe(true)
    expect(relevantIssues(fmpOut, '/dividends').map((s) => s.id)).toEqual(['fmp'])
  })

  it('escalates everywhere when a critical service is down', () => {
    const dbDown = snapshot(svc('postgres', 'ok', true), svc('quote_pipeline', 'down', true))
    expect(shouldEscalateStatus(dbDown, false, '/glossary')).toBe(true)
  })

  it('escalates when the status API itself is unreachable', () => {
    expect(shouldEscalateStatus(undefined, true, '/glossary')).toBe(true)
    expect(shouldEscalateStatus(undefined, false, '/glossary')).toBe(false)
  })

  it('the /status page shows every issue', () => {
    expect(shouldEscalateStatus(fmpOut, false, '/status')).toBe(true)
  })
})
