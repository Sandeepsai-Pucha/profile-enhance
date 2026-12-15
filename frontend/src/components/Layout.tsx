// src/components/Layout.tsx

import { useState, useCallback, useEffect, useRef } from 'react'
import { Outlet, NavLink, useNavigate } from 'react-router-dom'
import { Home, LayoutDashboard, FileText, Cpu, LogOut, ChevronRight, Database, FileEdit, Menu } from 'lucide-react'
import { useAuth } from '../context/AuthContext'
import { useIdleTimeout } from '../hooks/useIdleTimeout'
import IdleWarningModal from './IdleWarningModal'
import clsx from 'clsx'

const IDLE_TIMEOUT_MS = 15 * 60 * 1000
const WARN_AFTER_MS = 13 * 60 * 1000
const WARNING_SECS = 120
const SIDEBAR_KEY = 'skillify.sidebarCollapsed'

const NAV_ITEMS = [
  { to: '/app/home',      icon: Home,            label: 'Home'             },
  { to: '/app/dashboard', icon: LayoutDashboard, label: 'Dashboard'        },
  { to: '/app/jobs',      icon: FileText,        label: 'Job Descriptions' },
  { to: '/app/indexing',  icon: Database,        label: 'Index Resumes'    },
  { to: '/app/pipeline',  icon: Cpu,             label: 'Run Pipeline'     },
  { to: '/app/format-resume', icon: FileEdit,    label: 'Format Resume'    },
]

export default function Layout() {
  const { user, logout } = useAuth()
  const navigate = useNavigate()

  // Sidebar expand/collapse — remembered per browser
  const [collapsed, setCollapsed] = useState<boolean>(() => {
    try { return localStorage.getItem(SIDEBAR_KEY) === '1' } catch { return false }
  })
  const toggleSidebar = () => {
    setCollapsed((c) => {
      try { localStorage.setItem(SIDEBAR_KEY, c ? '0' : '1') } catch { /* storage unavailable */ }
      return !c
    })
  }

  const [showWarning, setShowWarning] = useState(false)
  const [secondsLeft, setSecondsLeft] = useState(WARNING_SECS)
  const countdownRef = useRef<ReturnType<typeof setInterval> | null>(null)

  const stopCountdown = () => {
    if (countdownRef.current) { clearInterval(countdownRef.current); countdownRef.current = null }
  }

  const startCountdown = useCallback(() => {
    setSecondsLeft(WARNING_SECS)
    setShowWarning(true)
    stopCountdown()
    countdownRef.current = setInterval(() => {
      setSecondsLeft((s) => { if (s <= 1) { stopCountdown(); return 0 } return s - 1 })
    }, 1000)
  }, [])

  const handleTimeout = useCallback(() => {
    stopCountdown(); setShowWarning(false); logout(); navigate('/')
  }, [logout, navigate])

  const { resetTimers } = useIdleTimeout({
    timeoutMs: IDLE_TIMEOUT_MS, warnAfterMs: WARN_AFTER_MS,
    onWarn: startCountdown, onTimeout: handleTimeout, enabled: !!user,
  })

  const handleStay = useCallback(() => {
    stopCountdown(); setShowWarning(false); setSecondsLeft(WARNING_SECS); resetTimers()
  }, [resetTimers])

  const handleLogout = () => { stopCountdown(); logout(); navigate('/') }

  useEffect(() => () => stopCountdown(), [])

  return (
    <>
      <IdleWarningModal visible={showWarning} secondsLeft={secondsLeft}
        onStay={handleStay} onSignOut={handleLogout} />

      <div className="flex h-screen bg-slate-50 overflow-hidden">

        {/* ── Sidebar ──────────────────────────────────────── */}
        <aside className={clsx(
          'bg-[#0F172A] flex flex-col shadow-xl shrink-0 transition-[width] duration-200',
          collapsed ? 'w-16' : 'w-52',
        )}>

          {/* Logo + hamburger */}
          <div className={clsx(
            'flex items-center border-b border-slate-700 py-5',
            collapsed ? 'justify-center px-2' : 'gap-3 px-4',
          )}>
            {!collapsed && (
              <>
                <div className="w-9 h-9 bg-cyan-400 rounded-lg flex items-center justify-center shrink-0">
                  <span className="text-[#0F172A] font-black text-lg">S</span>
                </div>
                <div className="min-w-0">
                  <p className="text-white font-bold text-lg leading-none">Skillify</p>
                  <p className="text-sky-300 text-xs whitespace-nowrap">AI Talent Engine</p>
                </div>
              </>
            )}
            <button
              type="button"
              onClick={toggleSidebar}
              title={collapsed ? 'Expand menu' : 'Collapse menu'}
              aria-label={collapsed ? 'Expand menu' : 'Collapse menu'}
              aria-expanded={!collapsed}
              className={clsx(
                'w-9 h-9 flex items-center justify-center rounded-lg text-slate-300',
                'hover:bg-slate-700 hover:text-white transition-colors shrink-0',
                !collapsed && 'ml-auto',
              )}
            >
              <Menu size={20} />
            </button>
          </div>

          {/* Nav */}
          <nav className={clsx('flex-1 py-4 space-y-1', collapsed ? 'px-2' : 'px-3')}>
            {NAV_ITEMS.map(({ to, icon: Icon, label }) => (
              <NavLink key={to} to={to}
                title={collapsed ? label : undefined}
                aria-label={collapsed ? label : undefined}
                className={({ isActive }) =>
                  clsx(
                    'flex items-center rounded-lg text-sm font-medium transition-colors py-2.5',
                    collapsed ? 'justify-center px-0' : 'gap-3 px-3',
                    isActive ? 'bg-blue-900 text-white shadow' : 'text-slate-300 hover:bg-slate-700',
                  )
                }
              >
                <Icon size={18} className="shrink-0" />
                {!collapsed && (
                  <>
                    <span className="whitespace-nowrap">{label}</span>
                    <ChevronRight size={14} className="ml-auto opacity-50" />
                  </>
                )}
              </NavLink>
            ))}
          </nav>

          {/* User */}
          <div className={clsx('border-t border-slate-700', collapsed ? 'p-2' : 'p-4')}>
            <div className={clsx('flex items-center mb-3', collapsed ? 'justify-center' : 'gap-3')}
              title={collapsed ? `${user?.name ?? ''} · ${user?.email ?? ''}` : undefined}>
              {user?.avatar_url ? (
                <img src={user.avatar_url} alt={user.name || 'User'}
                  className="w-9 h-9 rounded-full object-cover border-2 border-cyan-400" />
              ) : (
                <div className="w-9 h-9 rounded-full bg-sky-500 flex items-center justify-center text-white font-bold">
                  {user?.name?.[0] ?? 'U'}
                </div>
              )}
              {!collapsed && (
                <div className="min-w-0">
                  <p className="text-white text-sm font-semibold truncate">{user?.name}</p>
                  <p className="text-sky-300 text-xs truncate">{user?.email}</p>
                </div>
              )}
            </div>
            <button onClick={handleLogout}
              title={collapsed ? 'Sign out' : undefined}
              aria-label="Sign out"
              className={clsx(
                'w-full flex items-center py-2 rounded-lg text-slate-400 hover:bg-slate-700 text-sm transition-colors',
                collapsed ? 'justify-center' : 'gap-2 px-3',
              )}>
              <LogOut size={16} />{!collapsed && ' Sign out'}
            </button>
          </div>
        </aside>

        {/* ── Main content ─────────────────────────────────── */}
        <main className="flex-1 overflow-y-auto">
          <header className="sticky top-0 z-10 bg-white border-b border-slate-200 px-12 py-4
                             flex items-center justify-between shadow-sm">
            <h1 className="text-slate-700 font-semibold text-base">
              AI-Based Profile Matching & Interview Preparation
            </h1>
            <div className="flex items-center gap-4">
              <span className="text-xs text-slate-400 hidden sm:block">
                Auto sign-out after 15 min inactivity
              </span>
              <div className="flex items-center gap-2 text-sm text-slate-500">
                <span className="w-2 h-2 rounded-full bg-green-400 animate-pulse" />
                System Online
              </div>
            </div>
          </header>

          <div className="py-8 px-12">
            <Outlet />
          </div>
        </main>
      </div>
    </>
  )
}
