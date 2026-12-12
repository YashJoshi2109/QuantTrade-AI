/** @type {import('tailwindcss').Config} */
module.exports = {
  darkMode: 'class',
  content: [
    './src/pages/**/*.{js,ts,jsx,tsx,mdx}',
    './src/components/**/*.{js,ts,jsx,tsx,mdx}',
    './src/app/**/*.{js,ts,jsx,tsx,mdx}',
    // Class strings shared by desktop + mobile live in lib/ (e.g. lib/toneClasses.ts).
    './src/lib/**/*.{js,ts,jsx,tsx}',
  ],
  // Hover styles only on devices that can hover, so a tap on a phone never
  // leaves a button stuck in its hover state (Jakob's law: behave like native).
  future: { hoverOnlyWhenSupported: true },
  theme: {
    extend: {
      // Motion tokens (src/lib/motion.ts, --motion-* / --ease-* in globals.css).
      // The bare `transition` / `duration-*`-less classes now ease in and out on
      // the shared curve, and every token drops to 0 under reduced motion.
      transitionTimingFunction: {
        DEFAULT: 'var(--ease-standard)',
        standard: 'var(--ease-standard)',
        exit: 'var(--ease-exit)',
        emphasized: 'var(--ease-emphasized)',
      },
      transitionDuration: {
        DEFAULT: 'var(--motion-fast)',
        instant: 'var(--motion-instant)',
        fast: 'var(--motion-fast)',
        base: 'var(--motion-base)',
        slow: 'var(--motion-slow)',
      },
      fontFamily: {
        sans: ['var(--font-inter)', 'Inter', 'system-ui', 'sans-serif'],
        display: ['var(--font-manrope)', 'Manrope', 'system-ui', 'sans-serif'],
        mono: ['SF Mono', 'Monaco', 'Inconsolata', 'Roboto Mono', 'monospace'],
      },
      colors: {
        brand: {
          primary: '#007AFF',
          'primary-hover': '#0066CC',
          'primary-muted': 'rgba(0,122,255,0.15)',
          secondary: '#101928',
          tertiary: '#0D1117',
          neutral: '#0B0E14',
        },
        primary: {
          bg: '#0B0E14',
          secondary: '#101928',
          card: '#0D1117',
          50: '#f0f9ff',
          100: '#e0f2fe',
          200: '#bae6fd',
          300: '#7dd3fc',
          400: '#38bdf8',
          500: '#0ea5e9',
          600: '#0284c7',
          700: '#0369a1',
          800: '#075985',
          900: '#0c4a6e',
        },
        accent: '#007AFF',
        success: '#00FF88',
        error: '#FF4757',
        sidebar: {
          DEFAULT: 'rgb(var(--sidebar) / <alpha-value>)',
          foreground: 'rgb(var(--sidebar-foreground) / <alpha-value>)',
          border: 'rgb(var(--sidebar-border))',
          accent: 'rgb(var(--sidebar-accent))',
          'accent-foreground': 'rgb(var(--sidebar-accent-foreground) / <alpha-value>)',
          ring: 'rgb(var(--sidebar-ring))',
          primary: 'rgb(var(--sidebar-primary) / <alpha-value>)',
          'primary-foreground': 'rgb(var(--sidebar-primary-foreground) / <alpha-value>)',
        },
        qa: {
          bg:     'var(--qa-bg)',
          accent: 'var(--qa-accent)',
          border: 'var(--qa-border)',
        },
        // Opaque chrome for sticky headers, sheets, tooltips and the bottom nav.
        // Channel triplet so opacity modifiers work: bg-chrome/90.
        // Never use bg-surface-base/NN: surface-base is an rgba() var, so the
        // modifier generates nothing (see src/lib/chromeTokens.test.ts).
        chrome: 'rgb(var(--surface-chrome) / <alpha-value>)',
        // Coral accent (forecast median, highlights). Darker in light mode for contrast.
        coral: 'rgb(var(--accent-coral) / <alpha-value>)',
        surface: {
          base:    'var(--surface-base)',
          raised:  'var(--surface-raised)',
          overlay: 'var(--surface-overlay)',
          glass:   'var(--surface-glass)',
          hover:   'var(--surface-hover)',
          active:  'var(--surface-active)',
        },
        fg: {
          primary:   'var(--text-primary)',
          secondary: 'var(--text-secondary)',
          muted:     'var(--text-muted)',
          inverted:  'var(--text-inverted)',
        },
        line: {
          subtle:  'var(--border-subtle)',
          default: 'var(--border-default)',
          strong:  'var(--border-strong)',
        },
      },
      spacing: {
        safe: 'env(safe-area-inset-bottom)',
      },
      keyframes: {
        // Transform-only drift (compositor), not background-position (repaints every frame).
        researchFlow: {
          '0%, 100%': { transform: 'translate3d(-12%, 0, 0)' },
          '50%': { transform: 'translate3d(12%, 0, 0)' },
        },
        researchSheen: {
          '0%': { transform: 'translateX(-100%) skewX(-12deg)' },
          '100%': { transform: 'translateX(200%) skewX(-12deg)' },
        },
        newsArrive: {
          '0%': { opacity: '0', transform: 'translateY(-6px)', boxShadow: '0 0 0 1px rgba(56,189,248,0.55), 0 0 24px -6px rgba(56,189,248,0.45)' },
          '15%': { opacity: '1', transform: 'translateY(0)' },
          '100%': { boxShadow: '0 0 0 1px rgba(56,189,248,0), 0 0 0 0 rgba(56,189,248,0)' },
        },
      },
      animation: {
        'fade-in': 'fadeIn 0.3s ease-out',
        'slide-up': 'slideUp 0.4s ease-out',
        'research-flow': 'researchFlow 16s ease-in-out infinite',
        'research-sheen': 'researchSheen 4.5s ease-in-out infinite',
        'news-arrive': 'newsArrive 6s ease-out both',
      },
    },
  },
  plugins: [],
}
