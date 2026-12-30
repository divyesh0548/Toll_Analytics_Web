import { Link, NavLink, Outlet, useNavigate } from 'react-router-dom'
import { LogOut, Moon, Sun } from 'lucide-react'
import { useAuth } from '@/components/auth-provider'
import { useTheme } from '@/components/theme-provider'
import { ChangePasswordPrompt } from '@/components/change-password-prompt'
import { Button } from '@/components/ui/button'

export function AppShell() {
  const { user, logout, isSiteAdmin, developmentExceptions } = useAuth()
  const { theme, toggleTheme } = useTheme()
  const navigate = useNavigate()

  function handleLogout() {
    logout()
    navigate('/', { replace: true })
  }

  return (
    <div className="min-h-screen">
      <header className="sticky top-0 z-40 border-b border-border/80 bg-card/95 backdrop-blur">
        <div className="content-shell flex h-16 items-center justify-between gap-4">
          <Link to={isSiteAdmin ? '/admin/users' : '/portfolio'} className="font-semibold tracking-tight">
            Toll Analytics
          </Link>
          <nav className="flex items-center gap-1" aria-label="Primary navigation">
            {!isSiteAdmin ? (
              <>
                <NavLink
                  to="/portfolio"
                  className={({ isActive }) =>
                    `rounded-sm px-3 py-2 text-body ${isActive ? 'bg-muted text-foreground' : 'text-muted-foreground hover:text-foreground'}`
                  }
                >
                  Portfolio
                </NavLink>
                {developmentExceptions ? (
                  <NavLink
                    to="/exceptions/uploads"
                    className={({ isActive }) =>
                      `rounded-sm px-3 py-2 text-body ${isActive ? 'bg-muted text-foreground' : 'text-muted-foreground hover:text-foreground'}`
                    }
                  >
                    Exceptions
                  </NavLink>
                ) : null}
              </>
            ) : (
              <NavLink
                to="/admin/users"
                className={({ isActive }) =>
                  `rounded-sm px-3 py-2 text-body ${isActive ? 'bg-muted text-foreground' : 'text-muted-foreground hover:text-foreground'}`
                }
              >
                Users
              </NavLink>
            )}
          </nav>
          <div className="flex items-center gap-2">
            <span className="hidden max-w-40 truncate text-small text-muted-foreground sm:block">
              {user?.email || user?.name || ''}
            </span>
            <Button type="button" variant="ghost" size="icon" onClick={toggleTheme} aria-label="Toggle theme">
              {theme === 'dark' ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
            </Button>
            <Button type="button" variant="ghost" size="icon" onClick={handleLogout} aria-label="Log out">
              <LogOut className="h-4 w-4" />
            </Button>
          </div>
        </div>
      </header>
      <main className="content-shell py-6">
        <Outlet />
      </main>
      <ChangePasswordPrompt />
    </div>
  )
}
