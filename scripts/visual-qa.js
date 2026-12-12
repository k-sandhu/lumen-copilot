async (page) => {
  // Run in a fresh, disposable Playwright CLI session. No real auth or file reads.
  const origin = 'http://127.0.0.1:47180'
  if (page.url() !== 'about:blank') throw Error('Open a new blank QA session')
  if ((await page.context().cookies()).length || page.context().pages().length !== 1)
    throw Error('Use a fresh browser context without cookies or other tabs')
  const preflight = async (path, status) => {
    const response = await page.request.get(origin + path, { maxRedirects: 0, timeout: 8000 })
    if (response.status() !== status) throw Error('Live preflight failed for ' + path)
    return response
  }
  await preflight('/_frontend_health', 200)
  await preflight('/health', 200)
  await preflight('/health/ready', 200)
  await preflight('/api/v1/preferences', 401)
  const html = await (await preflight('/', 200)).text()
  const asset = html.match(/src="(\/assets\/[^"]+\.js)"/)?.[1]
  if (!asset || !html.includes('<title>Lumen Copilot</title>')) throw Error('Unexpected build')
  const states = []
  const errors = []
  const created = '2026-12-01T12:00:00Z'
  const screen = [
    [1440, 900],
    [1280, 800],
    [390, 844],
  ]
  let role = 'member'
  let auditRequests = 0
  const endpoint = (url) => new URL(url).pathname.split('/').slice(0, 4).join('/')
  page.on('console', (msg) => {
    if (
      msg.type() === 'error' ||
      (msg.type() === 'warning' && /React|hydration|unique.*key/i.test(msg.text()))
    ) {
      errors.push('console ' + msg.type())
    }
  })
  page.on('pageerror', (error) => errors.push('exception ' + error.name))
  page.on('response', (r) => {
    if (r.status() >= 400) errors.push(r.status() + ' ' + endpoint(r.url()))
  })
  page.on('requestfailed', (req) => {
    if (!req.failure()?.errorText.includes('ERR_ABORTED'))
      errors.push('network ' + endpoint(req.url()))
  })
  await page.routeWebSocket('**/*', (socket) => socket.close())
  await page.route('**/*', async (route) => {
    const req = route.request()
    const url = new URL(req.url())
    const path = url.pathname
    if (url.origin !== origin || (req.method() !== 'GET' && path !== '/api/v1/auth/refresh')) {
      errors.push('unexpected request')
      return route.abort()
    }
    if (/^\/(documents|audit|favicon\.(ico|svg)|assets\/[\w.-]+)$/.test(path))
      return route.continue()
    if (
      !/^\/api\/v1\/(auth\/(refresh|me)|audit|preferences|collections|documents|run-deliveries)$/.test(
        path,
      )
    ) {
      errors.push('unmapped route ' + endpoint(req.url()))
      return route.abort()
    }
    const json = (value) => route.fulfill({ json: value })
    if (path.endsWith('/auth/refresh'))
      return json({ access_token: 'synthetic', token_type: 'bearer', expires_in: 900 })
    if (path.endsWith('/auth/me'))
      return json({
        id: 'qa-' + role,
        tenant_id: 'qa',
        tenant_name: 'Sample team',
        email: role + '@example.test',
        roles: [role],
        created_at: created,
      })
    if (path.endsWith('/preferences'))
      return json({ default_model_id: null, custom_instructions: null, updated_at: null })
    if (path.endsWith('/collections'))
      return json({
        items: ['Operations', 'Procurement'].map((name, i) => ({
          id: 'space-' + i,
          name,
          owner_id: 'qa-' + role,
          document_count: 1,
          created_at: created,
          updated_at: created,
        })),
        next_cursor: null,
      })
    if (path.endsWith('/documents'))
      return json({
        items: [
          {
            id: 'doc-1',
            filename: 'Vendor onboarding guide.pdf',
            mime_type: 'application/pdf',
            size_bytes: 4096,
            collection_id: 'space-0',
            owner_id: 'qa-' + role,
            status: 'ready',
            chunk_count: 2,
            created_at: created,
            updated_at: created,
          },
        ],
        next_cursor: null,
      })
    if (path.endsWith('/audit')) auditRequests++
    return json({ items: [], next_cursor: null })
  })
  const go = async (view, mode, width) => {
    const count = errors.length
    const before = auditRequests
    const start = Date.now()
    const id = [view, role, mode, width].join('-')
    const state = { id, ...page.viewportSize(), failures: [], stage: 'load' }
    states.push(state)
    try {
      await page.goto(origin + '/' + view, { timeout: 20000 })
      state.stage = 'fixture'
      const content =
        view === 'documents'
          ? page.getByText('Vendor onboarding guide.pdf', { exact: true }).first()
          : role === 'member'
            ? page.getByRole('heading', { name: /you don.t have access to the audit log/i })
            : page.getByRole('button', { name: /export csv/i })
      await content.waitFor({ state: 'visible', timeout: 5000 })
      state.visibleMs = Date.now() - start
      state.stage = 'access'
      if (view === 'audit') {
        if (
          role === 'member' &&
          (auditRequests !== before ||
            (await page.getByRole('button', { name: /export csv/i }).count()))
        ) {
          throw Error('member audit disclosure')
        }
        if (role !== 'member' && auditRequests === before) {
          await page.waitForResponse((r) => new URL(r.url()).pathname.endsWith('/audit'), {
            timeout: 2500,
          })
        }
      }
      if (width === 390 && view === 'documents') {
        state.stage = 'keyboard'
        const picker = page.getByRole('button', { name: /choose space/i })
        await picker.focus({ timeout: 2000 })
        await page.keyboard.press('Enter')
        await page
          .getByText('Procurement', { exact: true })
          .first()
          .waitFor({ state: 'visible', timeout: 2500 })
        await page.keyboard.press('Escape')
        if (!(await picker.evaluate((el) => document.activeElement === el)))
          state.failures.push('lost keyboard focus')
      }
      await page.evaluate(async () => {
        await document.fonts.ready
        await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      })
      state.stage = 'layout'
      const layout = await page.evaluate(() => ({
        actualMode: document.documentElement.dataset.mode,
        overflow: Math.max(0, document.documentElement.scrollWidth - innerWidth),
        broken: [...document.images].filter((img) => img.complete && !img.naturalWidth).length,
      }))
      if (layout.actualMode !== mode || layout.overflow || layout.broken)
        state.failures.push(layout)
      state.stage = 'capture'
      if (
        page.url() !== origin + '/' + view ||
        !(await content.isVisible()) ||
        errors.length !== count ||
        (await page.locator('script[src="' + asset + '"]').count()) !== 1
      )
        throw Error('unsafe screenshot')
      const file = 'output/playwright/' + id + '.png'
      await page.screenshot({ path: file, animations: 'disabled', timeout: 10000 })
      state.file = file
      if (!state.failures.length) state.stage = 'done'
    } catch (error) {
      state.failures.push(error.name + ' during ' + view)
    }
    state.failures.push(...errors.slice(count))
  }
  for (const [width, height] of screen) {
    await page.setViewportSize({ width, height })
    for (const mode of ['light', 'dark']) {
      await page.emulateMedia({ colorScheme: mode, reducedMotion: 'reduce' })
      for (role of ['member', 'admin', 'security']) {
        for (const view of ['documents', 'audit']) await go(view, mode, width)
      }
    }
  }
  const failed = states.filter((s) => s.failures.length)
  const timings = states
    .map((s) => s.visibleMs)
    .filter(Number.isFinite)
    .sort((a, b) => a - b)
  const summary = {
    asset,
    coverage: 'Synthetic Documents and Audit roles. Live health and unauthenticated denial only.',
    pending: [
      'Home layouts',
      'authenticated live journeys',
      'account switch',
      'contrast and visual review',
    ],
    attempted: states.length,
    passed: states.length - failed.length,
    unrun: 36 - states.length,
    failed: failed.length,
    states,
    timings: timings.length,
    p50: timings[Math.ceil(timings.length / 2) - 1],
    p95: timings[Math.ceil(timings.length * 0.95) - 1],
  }
  if (failed.length || states.length !== 36 || errors.length) throw Error(JSON.stringify(summary))
  return summary
}
