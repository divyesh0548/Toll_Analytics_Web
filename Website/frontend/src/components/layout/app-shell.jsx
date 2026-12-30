import { Outlet } from 'react-router-dom'
import { ChangePasswordPrompt } from '@/components/change-password-prompt'

export function AppShell() {
  return (
    <>
      <Outlet />
      <ChangePasswordPrompt />
    </>
  )
}
