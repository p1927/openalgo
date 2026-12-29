import {
  ArrowLeft,
  CircleAlert,
  Eye,
  EyeOff,
  Github,
  Info,
  LogIn,
  MessageCircle,
  ShieldCheck,
} from 'lucide-react'
import { useEffect, useEffectEvent, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router'
import { API_BASE_URL } from '@/api/basePath'
import { CentredSignInFrame, PlateTitle } from '@/components/sign-in/SignInFrame'
import {
  ACTION,
  FIELD,
  FIELD_STACK,
  FORM_STACK,
  LEAD,
  PANEL_TITLE,
  RULE,
} from '@/components/sign-in/signInStyles'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Spinner } from '@/components/ui/page-loader'
import { takeDeviceReturn } from '@/lib/deviceReturn'
import { readJsonReply } from '@/lib/jsonReply'
import { cn } from '@/lib/utils'
import { useAuthStore } from '@/stores/authStore'
import { showToast } from '@/utils/toast'

export default function Login() {
  const navigate = useNavigate()
  const { login: setLogin } = useAuthStore()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [totpCode, setTotpCode] = useState('')
  const [step, setStep] = useState<'password' | 'totp'>('password')
  const [showPassword, setShowPassword] = useState(false)
  const [isLoading, setIsLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // Set once the user types, so the dev-autofill auto-submit never submits over real input.
  const hasUserEditedRef = useRef(false)
  const autoSubmitAttemptedRef = useRef(false)

  // Check if setup is required or already logged in on page load
  // react-doctor-disable-next-line react-doctor/no-fetch-in-effect -- the cleanup cancels a superseded or unmounted run before it navigates or sets state
  useEffect(() => {
    // Set when this run is superseded or the page goes, so a stale check
    // neither navigates nor touches state.
    let cancelled = false
    const checkSetup = async () => {
      try {
        // First check if setup is needed
        const setupResponse = await fetch(`${API_BASE_URL}/auth/check-setup`, {
          credentials: 'include',
        })
        const setupData = await readJsonReply(setupResponse)
        if (cancelled) return
        if (setupData.needs_setup) {
          navigate('/setup', { replace: true })
          return
        }

        // Check if already logged in
        const sessionResponse = await fetch(`${API_BASE_URL}/auth/session-status`, {
          credentials: 'include',
        })

        // Only process if response is successful (not 401 etc.)
        if (sessionResponse.ok) {
          const sessionData = await sessionResponse.json()
          if (cancelled) return

          if (sessionData.status === 'success' && sessionData.logged_in && sessionData.broker) {
            // Already fully logged in with broker, go to dashboard
            navigate('/dashboard', { replace: true })
            return
          } else if (
            sessionData.status === 'success' &&
            sessionData.authenticated &&
            !sessionData.logged_in
          ) {
            // Logged in but no broker, go to broker selection
            navigate('/broker', { replace: true })
            return
          }
        }
        // If session check fails (401, etc.), just stay on login page
      } catch (_err) {
        // Stay on the login page. The form is not gated on this check, so it is in the
        // DOM at first paint for the browser's password autofill.
      }
    }
    checkSetup()
    return () => {
      cancelled = true
    }
  }, [navigate])

  // Takes explicit credentials so the dev auto-submit does not wait on state.
  const performLogin = async (loginUsername: string, loginPassword: string) => {
    setIsLoading(true)
    setError(null)

    try {
      // First, fetch CSRF token
      const csrfResponse = await fetch(`${API_BASE_URL}/auth/csrf-token`, {
        credentials: 'include',
      })

      if (!csrfResponse.ok) {
        setError('Failed to initialize login. Please refresh the page.')
        setIsLoading(false)
        return
      }

      const csrfData = await csrfResponse.json()

      // Create form data with CSRF token (matches original Flask template approach)
      const formData = new FormData()
      formData.append('username', loginUsername)
      formData.append('password', loginPassword)
      formData.append('csrf_token', csrfData.csrf_token)

      // Use native fetch like the original template
      const response = await fetch(`${API_BASE_URL}/auth/login`, {
        method: 'POST',
        body: formData,
        credentials: 'include',
      })

      // Check content type before parsing
      const contentType = response.headers.get('content-type')
      if (!contentType || !contentType.includes('application/json')) {
        // If redirected to setup page, inform user
        if (response.url.includes('/setup')) {
          setError('Please complete initial setup first.')
          navigate('/setup')
        } else {
          setError('Login failed. Please try again.')
        }
        setIsLoading(false)
        return
      }

      const data = await response.json()

      if (!response.ok || data.status === 'error') {
        setError(data.message || 'Login failed. Please try again.')
        if (data.redirect) {
          navigate(data.redirect)
        }
      } else if (data.status === 'totp_required') {
        // Server has accepted the password but won't issue a session
        // until TOTP verifies. Switch to the second-factor step.
        setStep('totp')
        setError(null)
      } else {
        // Set login state (broker from response if session was resumed, empty otherwise)
        setLogin(loginUsername, data.broker || '')
        showToast.success('Login successful', 'system')
        // Back to the device approval page when a signed-out visit sent us
        // here; otherwise the redirect from the response, else broker login.
        navigate(takeDeviceReturn() || data.redirect || '/broker')
      }
    } catch (_err) {
      setError('Login failed. Please try again.')
    } finally {
      setIsLoading(false)
    }
  }

  // Local-dev convenience: the backend hands out OPENALGO_USERNAME/OPENALGO_PASSWORD
  // (loopback-only, opt-in; a remote deployment answers available: false).
  const autoSubmit = useEffectEvent(performLogin)

  // react-doctor-disable-next-line react-doctor/no-fetch-in-effect -- mount-only and guarded by autoSubmitAttemptedRef, so it can neither race nor fire twice
  useEffect(() => {
    // Checked and set before any await: StrictMode runs effects twice in dev,
    // and two concurrent logins corrupt the session.
    if (autoSubmitAttemptedRef.current) return
    autoSubmitAttemptedRef.current = true

    const tryDevAutofill = async () => {
      try {
        const response = await fetch(`${API_BASE_URL}/auth/dev-autofill-credentials`, {
          credentials: 'include',
        })
        if (!response.ok) return
        const data = await response.json()
        if (!data.available) return
        setUsername((current) => current || data.username)
        setPassword((current) => current || data.password)
        if (!hasUserEditedRef.current) await autoSubmit(data.username, data.password)
      } catch (_err) {
        // Convenience only.
      }
    }
    tryDevAutofill()
  }, [])

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    await performLogin(username, password)
  }

  const handleTotpSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setIsLoading(true)
    setError(null)

    try {
      const csrfResponse = await fetch(`${API_BASE_URL}/auth/csrf-token`, {
        credentials: 'include',
      })
      if (!csrfResponse.ok) {
        setError('Failed to verify TOTP. Please refresh the page.')
        setIsLoading(false)
        return
      }
      const { csrf_token } = await csrfResponse.json()

      const response = await fetch(`${API_BASE_URL}/auth/login/totp`, {
        method: 'POST',
        credentials: 'include',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': csrf_token,
        },
        body: JSON.stringify({ totp_code: totpCode }),
      })

      const data = await response.json()

      if (response.status === 401 && data.message?.toLowerCase().includes('expired')) {
        // Pending login window timed out — bounce back to password step.
        setError(data.message)
        setStep('password')
        setTotpCode('')
        return
      }

      if (!response.ok || data.status === 'error') {
        setError(data.message || 'Invalid TOTP code.')
        setTotpCode('')
        return
      }

      setLogin(username, data.broker || '')
      showToast.success('Login successful', 'system')
      navigate(takeDeviceReturn() || data.redirect || '/broker')
    } catch (_err) {
      setError('Failed to verify TOTP. Please try again.')
    } finally {
      setIsLoading(false)
    }
  }

  const handleBackToPassword = () => {
    setStep('password')
    setTotpCode('')
    setError(null)
  }

  return (
    <CentredSignInFrame>
      {/* The form comes first in the page, so it leads on a phone and takes the
          first Tab; from 1024 it sits at the right of the welcome. */}
      <div className="flex w-full max-w-6xl flex-col items-center gap-8 lg:flex-row-reverse lg:justify-between lg:gap-16">
        <section
          aria-label="Sign in"
          className={cn(
            'w-full max-w-md border border-line bg-surface px-4 py-6 md:px-8 md:py-8',
            RULE
          )}
        >
          <div className={FORM_STACK}>
            <div className="flex flex-col items-center gap-1 text-center">
              <img
                src={`${import.meta.env.BASE_URL}logo.png`}
                alt="OpenAlgo"
                className="mb-3 size-16"
              />
              <div className={cn(PANEL_TITLE, 'text-foreground')}>Welcome Back</div>
              <div className="text-sm leading-5 text-text-2">Sign in to your OpenAlgo account</div>
            </div>
            {step === 'password' ? (
              <form onSubmit={handleSubmit} className={FORM_STACK}>
                <div className={FIELD_STACK}>
                  <Label htmlFor="username">Username</Label>
                  <Input
                    id="username"
                    type="text"
                    placeholder="Enter your username"
                    value={username}
                    onChange={(e) => {
                      hasUserEditedRef.current = true
                      setUsername(e.target.value)
                    }}
                    required
                    disabled={isLoading}
                    autoComplete="username"
                    className={FIELD}
                  />
                </div>

                <div className={FIELD_STACK}>
                  <Label htmlFor="password">Password</Label>
                  <div className="relative">
                    <Input
                      id="password"
                      type={showPassword ? 'text' : 'password'}
                      placeholder="Enter your password"
                      value={password}
                      onChange={(e) => {
                        hasUserEditedRef.current = true
                        setPassword(e.target.value)
                      }}
                      required
                      disabled={isLoading}
                      autoComplete="current-password"
                      className={cn(FIELD, 'pr-11 lg:pr-9')}
                    />
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      className="absolute top-0 right-0 size-11 text-text-2 hover:bg-transparent lg:size-9"
                      onClick={() => setShowPassword(!showPassword)}
                      aria-label={showPassword ? 'Hide password' : 'Show password'}
                    >
                      {showPassword ? <EyeOff /> : <Eye />}
                    </Button>
                  </div>
                  <div className="text-right">
                    <Link
                      to="/reset-password"
                      className="inline-flex h-11 items-center rounded-sm text-sm leading-5 text-text-2 lg:h-auto hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
                    >
                      Forgot password?
                    </Link>
                  </div>
                </div>

                {error && (
                  <Alert variant="destructive">
                    <CircleAlert aria-hidden="true" />
                    <AlertDescription>{error}</AlertDescription>
                  </Alert>
                )}

                <Button type="submit" className={cn(ACTION, 'w-full')} disabled={isLoading}>
                  {isLoading ? (
                    <>
                      <Spinner />
                      Signing in...
                    </>
                  ) : (
                    <>
                      <LogIn />
                      Sign in
                    </>
                  )}
                </Button>
              </form>
            ) : (
              <form onSubmit={handleTotpSubmit} className={FORM_STACK}>
                <Alert>
                  <ShieldCheck />
                  <AlertTitle>Two-factor authentication</AlertTitle>
                  <AlertDescription className="text-text-2">
                    Enter the 6-digit code from your authenticator app to complete sign-in.
                  </AlertDescription>
                </Alert>

                <div className={FIELD_STACK}>
                  <Label htmlFor="totp_code">Authentication code</Label>
                  <Input
                    id="totp_code"
                    inputMode="numeric"
                    autoComplete="one-time-code"
                    pattern="[0-9]{6}"
                    maxLength={6}
                    placeholder="123456"
                    value={totpCode}
                    onChange={(e) => setTotpCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
                    disabled={isLoading}
                    autoFocus
                    required
                    className="h-11 text-center font-mono text-lg tracking-[0.3em] md:text-lg"
                  />
                </div>

                {error && (
                  <Alert variant="destructive">
                    <CircleAlert aria-hidden="true" />
                    <AlertDescription>{error}</AlertDescription>
                  </Alert>
                )}

                <div className="flex gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    className={ACTION}
                    onClick={handleBackToPassword}
                    disabled={isLoading}
                  >
                    <ArrowLeft />
                    Back
                  </Button>
                  <Button
                    type="submit"
                    className={cn(ACTION, 'flex-1')}
                    disabled={isLoading || totpCode.length !== 6}
                  >
                    {isLoading ? (
                      <>
                        <Spinner />
                        Verifying...
                      </>
                    ) : (
                      'Verify code'
                    )}
                  </Button>
                </div>
              </form>
            )}
          </div>
        </section>

        <div className="flex max-w-xl flex-1 flex-col items-center gap-6 text-center lg:items-start lg:text-left">
          <div className="flex flex-col gap-3 lg:gap-4">
            <PlateTitle className="text-text-2">
              Welcome to <span className="text-foreground">OpenAlgo</span>
            </PlateTitle>
            <p className={LEAD}>
              Your complete trading ecosystem. Chart, analyze, trade and automate, all in one place.
            </p>
          </div>
          <div className="flex w-full flex-col items-center gap-6 lg:items-start">
            <Alert className="text-left">
              <Info />
              <AlertTitle>First Time User?</AlertTitle>
              <AlertDescription className="text-text-2">
                Contact your administrator to set up your account.
              </AlertDescription>
            </Alert>

            <div className="grid w-full grid-cols-2 gap-2 md:flex md:w-auto">
              <Button variant="outline" className={ACTION} asChild>
                <a
                  href="https://github.com/marketcalls/openalgo"
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  <Github />
                  GitHub
                </a>
              </Button>
              <Button variant="outline" className={ACTION} asChild>
                <a href="https://openalgo.in/discord" target="_blank" rel="noopener noreferrer">
                  <MessageCircle />
                  Discord
                </a>
              </Button>
            </div>
          </div>
        </div>
      </div>
    </CentredSignInFrame>
  )
}
