/**
 * Digit diff for NumberRoll. A formatted price string is split into cells;
 * digit cells roll (translateY) to their new value, other characters
 * (sign, comma, dot, currency, %) stay put. Cells are keyed from the right
 * so "$99.50" -> "$100.25" keeps the decimal places aligned and only adds
 * one cell at the left.
 */

export interface RollCell {
  /** Stable key: position counted from the right end of the string. */
  key: string
  char: string
  isDigit: boolean
  /** Digit value 0-9 for digit cells, -1 otherwise. */
  digit: number
  /** True when this cell differs from the previous string at the same key. */
  changed: boolean
}

const isDigitChar = (c: string) => c >= '0' && c <= '9'

export function rollCells(next: string, prev?: string | null): RollCell[] {
  const chars = Array.from(next)
  const prevChars = prev ? Array.from(prev) : []
  const n = chars.length
  const p = prevChars.length
  return chars.map((char, i) => {
    const fromRight = n - 1 - i
    const prevChar = prevChars[p - 1 - fromRight]
    const isDigit = isDigitChar(char)
    return {
      key: `r${fromRight}`,
      char,
      isDigit,
      digit: isDigit ? char.charCodeAt(0) - 48 : -1,
      changed: prev != null && prevChar !== char,
    }
  })
}

/**
 * Direction of a price move for flash/roll styling. Returns 0 when either
 * side is missing or the move is below `epsilon`.
 */
export function moveDirection(
  next: number | null | undefined,
  prev: number | null | undefined,
  epsilon = 1e-9,
): -1 | 0 | 1 {
  if (typeof next !== 'number' || typeof prev !== 'number') return 0
  if (!Number.isFinite(next) || !Number.isFinite(prev)) return 0
  const d = next - prev
  if (Math.abs(d) <= epsilon) return 0
  return d > 0 ? 1 : -1
}
