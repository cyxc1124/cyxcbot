import { useState, type FormEvent } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { ApiClientError } from '../api/client'
import { useAuth } from '../contexts/AuthContext'
import { AuthShell } from '../components/AuthShell'
import { PasswordInput } from '../components/PasswordInput'
import { Icon } from '../components/Icon'
import { ValidatedForm, ValidatedInput } from '../components/ValidatedForm'
import {
  getLoginPasswordValidationError,
  MIN_PASSWORD_LENGTH,
} from '../utils/password'

export function LoginPage() {
  const { login, initialized } = useAuth()
  const navigate = useNavigate()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    setError('')

    const passwordError = getLoginPasswordValidationError(password)
    if (passwordError) {
      setError(passwordError)
      return
    }

    setLoading(true)
    try {
      await login({ username, password })
      navigate('/', { replace: true })
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : '登录失败，请重试')
    } finally {
      setLoading(false)
    }
  }

  return (
    <AuthShell subtitle="登录 Web 管理面板">
      <ValidatedForm onSubmit={handleSubmit} className="space-y-4" aria-busy={loading}>
        <div>
          <label className="label" htmlFor="username">
            用户名
          </label>
          <div className="relative">
            <span className="pointer-events-none absolute top-0 left-3 flex h-11 items-center text-icon-muted">
              <Icon name="user" className="size-4" />
            </span>
            <ValidatedInput
              id="username"
              name="username"
              className="input h-11 pl-9 text-sm"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              required
              minLength={3}
              maxLength={64}
              autoComplete="username"
              placeholder="请输入用户名"
            />
          </div>
        </div>
        <div>
          <label className="label" htmlFor="password">
            密码
          </label>
          <PasswordInput
            id="password"
            name="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
            minLength={MIN_PASSWORD_LENGTH}
            autoComplete="current-password"
            placeholder="请输入密码"
          />
        </div>

        {error && (
          <p role="alert" className="rounded-lg bg-[var(--status-danger-bg)] px-3 py-2 text-sm text-[var(--status-danger-fg)]">
            {error}
          </p>
        )}

        <button type="submit" className="btn-primary mt-2 h-11 w-full text-sm font-semibold" disabled={loading}>
          {loading ? '登录中…' : '登录'}
          {!loading && <Icon name="arrow-right" className="size-4" />}
        </button>
      </ValidatedForm>

      {initialized === false && (
        <p className="mt-6 text-center text-xs text-muted-foreground">
          首次使用？{' '}
          <Link to="/setup" className="link-inline">
            前往初始化
          </Link>
        </p>
      )}
    </AuthShell>
  )
}
