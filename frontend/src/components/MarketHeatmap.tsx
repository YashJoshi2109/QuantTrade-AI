'use client'

import { useState, useMemo } from 'react'
import { SectorPerformance, StockPerformance } from '@/lib/api'
import { useStockSnapshot } from '@/context/StockSnapshotContext'
import { computeBreadth, FLAT_THRESHOLD_PCT } from '@/lib/marketBreadth'

interface MarketHeatmapProps {
  sectors?: SectorPerformance[] | null
  className?: string
}

function getColorForChange(change: number): string {
  if (change >= 3) return 'bg-green-600'
  if (change >= 2) return 'bg-green-500'
  if (change >= 1) return 'bg-green-500/80'
  if (change >= 0.5) return 'bg-green-500/60'
  if (change > FLAT_THRESHOLD_PCT) return 'bg-green-500/40'
  if (change >= -FLAT_THRESHOLD_PCT) return 'bg-slate-600/50'   // flat → neutral gray
  if (change >= -0.5) return 'bg-red-500/40'
  if (change >= -1) return 'bg-red-500/60'
  if (change >= -2) return 'bg-red-500/80'
  if (change >= -3) return 'bg-red-500'
  return 'bg-red-600'
}

function getTextColorForChange(change: number): string {
  if (Math.abs(change) >= 1) return 'text-white'
  // Pale tints (< 1%) sit on the page background: dark text on light, white on dark.
  return 'text-slate-900 dark:text-white/90'
}

function StockTile({ stock }: { stock: StockPerformance }) {
  const { openSnapshot } = useStockSnapshot()
  const bgColor = getColorForChange(stock.change_percent)
  const textColor = getTextColorForChange(stock.change_percent)
  
  return (
    <button
      onClick={() => openSnapshot({ symbol: stock.symbol, name: stock.name, price: stock.price, change_percent: stock.change_percent, change: (stock.price * stock.change_percent) / 100 })}
      className={`${bgColor} p-1 flex flex-col items-center justify-center transition-all hover:brightness-110 hover:scale-[1.02] cursor-pointer border border-line-subtle w-full min-h-[44px]`}
      title={`${stock.name}\n$${stock.price.toFixed(2)}\n${stock.change_percent >= 0 ? '+' : ''}${stock.change_percent.toFixed(2)}%`}
    >
      {/* Phones get 4 columns so labels stay >= 11px (was 6 columns of 8px text) */}
      <span className={`font-bold text-[11px] md:text-[10px] ${textColor} truncate w-full px-0.5 text-center leading-tight`}>{stock.symbol.replace(/\.(JO|SR|L|DE|PA|AS|SW|T|HK|SS|NS|KS|SI|AX|TO|SA|NZ)$/i, '')}</span>
      <span className={`text-[11px] md:text-[9px] ${textColor} font-mono mt-0.5`}>
        {stock.change_percent >= 0 ? '+' : ''}{stock.change_percent.toFixed(1)}%
      </span>
    </button>
  )
}

export default function MarketHeatmap({ sectors, className = '' }: MarketHeatmapProps) {
  const [selectedSector, setSelectedSector] = useState<string | null>(null)
  const safeSectors = Array.isArray(sectors) ? sectors : []
  const hasData = safeSectors.length > 0
  
  // Filter sectors based on selection
  const displaySectors = useMemo(() => {
    if (selectedSector) {
      return safeSectors.filter(s => s && s.sector === selectedSector)
    }
    return safeSectors
  }, [safeSectors, selectedSector])
  
  // Calculate total market stats
  const marketStats = useMemo(() => {
    const { total, gainers, losers, flat } = computeBreadth(safeSectors)
    return { gainers, losers, unchanged: flat, total }
  }, [safeSectors])

  return (
    <div className={`${className}`}>
      {!hasData && (
        <div className="text-center py-12">
          <p className="text-fg-secondary text-sm">No market data available</p>
        </div>
      )}
      {/* Legend & Stats */}
      <div className="flex items-center justify-between mb-4 flex-wrap gap-2 sm:gap-4">
        {/* Sector Filter */}
        <div className="-mx-1 flex w-full min-w-0 items-center gap-1.5 overflow-x-auto px-1 pb-1 scrollbar-hide sm:mx-0 sm:w-auto sm:flex-wrap sm:gap-2 sm:overflow-visible sm:px-0 sm:pb-0">
          <button
            onClick={() => setSelectedSector(null)}
            className={`shrink-0 whitespace-nowrap min-h-[44px] md:min-h-0 px-3 py-1.5 text-xs rounded-lg transition-all ${
              !selectedSector 
                ? 'bg-blue-500/15 text-blue-700 dark:text-blue-400 border border-blue-500/30' 
                : 'text-fg-secondary hover:bg-surface-hover'
            }`}
          >
            All Sectors
          </button>
          {sectors?.slice(0, 6).map(sector => (
            <button
              key={sector.sector}
              onClick={() => setSelectedSector(selectedSector === sector.sector ? null : sector.sector)}
              className={`shrink-0 whitespace-nowrap min-h-[44px] md:min-h-0 px-3 py-1.5 text-xs rounded-lg transition-all ${
                selectedSector === sector.sector 
                  ? 'bg-blue-500/15 text-blue-700 dark:text-blue-400 border border-blue-500/30' 
                  : 'text-fg-secondary hover:bg-surface-hover'
              }`}
            >
              {sector.sector}
            </button>
          ))}
        </div>
        
        {/* Stats */}
        <div className="flex items-center gap-4 text-xs">
          <div className="flex items-center gap-2">
            <span className="w-3 h-3 bg-green-500 rounded-sm" />
            <span className="tabular-nums text-emerald-700 dark:text-green-400">{marketStats.gainers} Up</span>
          </div>
          <div className="flex items-center gap-2">
            <span className="w-3 h-3 bg-red-500 rounded-sm" />
            <span className="tabular-nums text-red-600 dark:text-red-400">{marketStats.losers} Down</span>
          </div>
          <div className="flex items-center gap-2">
            <span className="w-3 h-3 bg-surface-raised rounded-sm" />
            <span className="text-fg-secondary">{marketStats.unchanged} Flat</span>
          </div>
        </div>
      </div>
      
      {/* Color Legend */}
      <div className="flex items-center justify-center gap-1 mb-4">
        <span className="text-[10px] text-fg-muted">-3%</span>
        <div className="flex">
          <div className="w-6 h-3 bg-red-600" />
          <div className="w-6 h-3 bg-red-500" />
          <div className="w-6 h-3 bg-red-500/80" />
          <div className="w-6 h-3 bg-red-500/60" />
          <div className="w-6 h-3 bg-red-500/40" />
          <div className="w-6 h-3 bg-line-default" />
          <div className="w-6 h-3 bg-green-500/40" />
          <div className="w-6 h-3 bg-green-500/60" />
          <div className="w-6 h-3 bg-green-500/80" />
          <div className="w-6 h-3 bg-green-500" />
          <div className="w-6 h-3 bg-green-600" />
        </div>
        <span className="text-[10px] text-fg-muted">+3%</span>
      </div>
      
      {/* Heatmap Grid */}
      <div className="space-y-4">
        {displaySectors.map(sector => (
          <div key={sector.sector} className="border border-line-subtle rounded-lg overflow-hidden">
            {/* Sector Header */}
            <div className={`px-3 py-1.5 flex items-center justify-between ${
              sector.change_percent >= 0 ? 'bg-green-500/10' : 'bg-red-500/10'
            }`}>
              <div className="flex items-center gap-1.5">
                <span className="font-bold text-fg-primary text-xs sm:text-sm">{sector.sector.toUpperCase()}</span>
                <span className="text-[11px] text-fg-secondary">({sector.stocks.length})</span>
              </div>
              <span className={`text-xs font-bold font-mono ${
                sector.change_percent >= 0 ? 'text-emerald-700 dark:text-green-400' : 'text-red-600 dark:text-red-400'
              }`}>
                {sector.change_percent >= 0 ? '+' : ''}{sector.change_percent.toFixed(2)}%
              </span>
            </div>
            
            {/* Stocks Grid */}
            <div className="keep-cols grid grid-cols-4 sm:grid-cols-6 md:grid-cols-10 lg:grid-cols-12 xl:grid-cols-14 2xl:grid-cols-[repeat(15,minmax(0,1fr))] gap-px bg-surface-base p-px">
              {Array.from(new Map(sector.stocks.map(s => [s.symbol, s])).values()).map((stock, idx) => (
                <StockTile key={`${sector.sector}-${stock.symbol}-${idx}`} stock={stock} />
              ))}
            </div>
          </div>
        ))}
      </div>
      
      {/* Instructions */}
      <div className="mt-4 text-center text-[10px] text-fg-muted">
        Click on any stock to view detailed analysis • Hover for quick info
      </div>
    </div>
  )
}
